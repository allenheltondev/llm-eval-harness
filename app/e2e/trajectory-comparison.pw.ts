import { execFileSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test, type Locator, type Page } from '@playwright/test'

/**
 * Trajectory comparison end to end (#127), on the synthetic attempts that
 * `server/tests/e2e_app.py` serves: two native transcripts of 4 and 5 calls
 * that diverge at row 3, with one recovered error on the longer one, and a
 * summary-only Updraft job of 2 steps.
 */

const RUN = 'synthetic-native-run'
const RETRY = 'synthetic-native-retry'
const JOB = 'example#synthetic-job'
const RESTRICTED_JOB = 'nimbus-smoke-example#restricted-job'
/** In the sample traces' raw fields; it must never reach a page or a download. */
const SENTINEL = 'SENTINEL-7f3a9c41-must-never-leave'

let directory: string
const traceFile = (side: 'left' | 'right') => join(directory, `${side}-trace.json`)

test.beforeAll(() => {
  directory = mkdtempSync(join(tmpdir(), 'nimbus-traces-'))
  execFileSync(
    'uv',
    ['run', 'python', '-m', 'nimbus.agentjobs.trajectory_verification', '--write', directory],
    { cwd: fileURLToPath(new URL('../../server', import.meta.url)) }
  )
  writeFileSync(join(directory, 'broken.json'), '{not json')
})

test.afterAll(() => {
  rmSync(directory, { recursive: true, force: true })
})

/** Ticks the two synthetic runs in History, which opens the panel on them. */
async function openPanel(page: Page): Promise<Locator> {
  await page.goto('/#/history')
  for (const id of [RUN, RETRY]) {
    await page.getByRole('checkbox', { name: `Compare run ${id}`, exact: true }).check()
  }
  return page.getByRole('region', { name: 'Compare attempts' })
}

async function compareWithJob(panel: Locator, jobId = JOB): Promise<void> {
  await panel.getByTestId('trajectory-right-source').selectOption('job')
  await panel.getByTestId('trajectory-right-id').fill(jobId)
  await panel.getByTestId('trajectory-compare-btn').click()
}

async function attach(panel: Locator, side: 'left' | 'right', file = traceFile(side)) {
  await panel.getByTestId(`trajectory-${side}-trace`).locator('input[type=file]').setInputFiles(file)
}

/** The left, right and delta cells of one metric. */
function metric(panel: Locator, name: string): Locator {
  return panel.getByTestId(`trajectory-metric-${name}`).locator('td:nth-child(-n+4):nth-child(n+2)')
}

async function download(page: Page, button: Locator): Promise<string> {
  const [file] = await Promise.all([page.waitForEvent('download'), button.click()])
  return readFileSync(await file.path(), 'utf8')
}

test('native transcripts: divergence and recovery from recorded calls', async ({ page }) => {
  const panel = await openPanel(page)
  await panel.getByTestId('trajectory-compare-btn').click()

  await expect(panel.getByTestId('trajectory-conclusion')).toContainText('detailed')
  await expect(panel.getByTestId('trajectory-evidence')).toContainText(
    'left detailed; right detailed'
  )
  await expect(panel.getByTestId('trajectory-divergence')).toHaveText('First divergence at row 3.')
  await expect(metric(panel, 'tool_calls')).toHaveText(['4', '5', '1'])
  await expect(metric(panel, 'recovered_errors')).toHaveText(['0', '1', '1'])

  await panel.getByRole('button', { name: 'Jump to first divergence' }).click()
  await expect(panel.getByTestId('trajectory-row-2')).toBeFocused()
  const detail = panel.getByTestId('trajectory-detail')
  await expect(detail).toContainText('No comparable left event')
  await expect(detail).toContainText('test · tests/test_calc.py · failed')

  await panel.getByRole('button', { name: 'Jump to next retry' }).click()
  await expect(panel.getByTestId('trajectory-row-4')).toBeFocused()
  await expect(detail).toContainText('test · tests/test_calc.py · success')
})

test('native against a summary-only Updraft job, then with attached traces', async ({ page }) => {
  const panel = await openPanel(page)
  await compareWithJob(panel)

  await expect(panel.getByText(/Evidence differs/)).toBeVisible()
  await expect(panel.getByTestId('trajectory-conclusion')).toContainText('No paired conclusion')
  await expect(panel.getByTestId('trajectory-evidence')).toContainText('right step summary')
  await expect(panel.getByTestId('trajectory-divergence')).toContainText('cannot be determined')
  await expect(panel.getByRole('button', { name: 'Jump to first divergence' })).toBeDisabled()
  // A recorded zero on one side, unknown on the other: no delta between them.
  await expect(metric(panel, 'tool_errors')).toHaveText(['0', 'unavailable', 'unavailable'])

  await attach(panel, 'left')
  await attach(panel, 'right')
  await expect(panel.getByText('Attached 4 events (user-supplied).')).toBeVisible()
  await expect(panel.getByText('Attached 5 events (user-supplied).')).toBeVisible()
  await expect(panel.getByTestId('trajectory-divergence')).toHaveText('First divergence at row 3.')
  await expect(metric(panel, 'recovered_errors')).toHaveText(['0', '1', '1'])

  await panel.getByRole('checkbox', { name: 'Errors only' }).check()
  await panel.getByRole('button', { name: 'Apply filter' }).click()
  const counts = panel.getByTestId('trajectory-counts')
  await expect(counts).toContainText('Left: 0 of 4 events. Right: 1 of 5 events.')
  await expect(panel.getByTestId('trajectory-row-2')).toBeVisible()
  await expect(panel.getByTestId('trajectory-row-0')).toHaveCount(0)
  await panel.getByRole('button', { name: 'Reset filter' }).click()
  await panel.getByLabel('Filter by action type').fill('edit')
  await panel.getByRole('button', { name: 'Apply filter' }).click()
  await expect(counts).toContainText('Left: 1 of 4 events. Right: 1 of 5 events.')
  await panel.getByRole('button', { name: 'Reset filter' }).click()
  await panel.getByLabel('Filter by file').fill('tests/test_calc.py')
  await panel.getByRole('button', { name: 'Apply filter' }).click()
  await expect(counts).toContainText('Left: 2 of 4 events. Right: 3 of 5 events.')
  await panel.getByRole('button', { name: 'Reset filter' }).click()
  await expect(counts).toContainText('Left: 4 of 4 events. Right: 5 of 5 events.')

  await panel.getByRole('button', { name: 'Swap sides' }).click()
  await expect(panel.getByTestId('trajectory-left-source')).toHaveValue('job')
  await expect(counts).toContainText('Left: 5 of 5 events. Right: 4 of 4 events.')
  await expect(metric(panel, 'recovered_errors')).toHaveText(['1', '0', '-1'])

  const json = await download(page, panel.getByRole('button', { name: 'Export JSON' }))
  expect(JSON.parse(json).counts.left).toEqual({ filtered: 5, total: 5 })
  const html = await download(page, panel.getByRole('button', { name: 'Export HTML' }))
  expect(html).toContain('user-supplied trace')
  expect(html).not.toMatch(/https?:\/\//)
  for (const content of [json, html, await page.content()]) {
    expect(content).not.toContain(SENTINEL)
  }
})

test('an invalid attachment is refused and recorded evidence stays', async ({ page }) => {
  const panel = await openPanel(page)
  await compareWithJob(panel)

  await attach(panel, 'left', join(directory, 'broken.json'))
  await expect(panel.getByRole('alert').filter({ hasText: 'malformed_json' })).toBeVisible()
  await expect(panel.getByTestId('trajectory-evidence')).toContainText('left detailed')

  // The other side's trace names another attempt.
  await attach(panel, 'right', traceFile('left'))
  await expect(panel.getByRole('alert').filter({ hasText: 'identity_mismatch' })).toBeVisible()
  await expect(panel.getByTestId('trajectory-evidence')).toContainText('right step summary')

  await panel.getByRole('button', { name: 'Remove left trace' }).click()
  await expect(panel.getByRole('alert').filter({ hasText: 'malformed_json' })).toHaveCount(0)
})

test('a restricted attempt is refused without its evidence', async ({ page }) => {
  const panel = await openPanel(page)
  await compareWithJob(panel, RESTRICTED_JOB)

  await expect(panel.getByTestId('trajectory-error')).toContainText('not available to you')
  await expect(panel.getByTestId('trajectory-result')).toHaveCount(0)
})

test('the comparison works from the keyboard', async ({ page }) => {
  const panel = await openPanel(page)
  await panel.getByTestId('trajectory-compare-btn').focus()
  await page.keyboard.press('Enter')

  await panel.getByTestId('trajectory-row-0').focus()
  await page.keyboard.press('Tab')
  await expect(panel.getByTestId('trajectory-row-1')).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(panel.getByTestId('trajectory-detail')).toContainText('tests/test_calc.py')

  await panel.getByRole('button', { name: 'Jump to next failure' }).focus()
  await page.keyboard.press('Enter')
  await expect(panel.getByTestId('trajectory-row-2')).toBeFocused()

  await panel.getByRole('checkbox', { name: 'Errors only' }).focus()
  await page.keyboard.press('Space')
  await panel.getByRole('button', { name: 'Apply filter' }).focus()
  await page.keyboard.press('Enter')
  await expect(panel.getByTestId('trajectory-counts')).toContainText('Right: 1 of 5 events.')
})

test.describe('on a narrow screen', () => {
  test.use({ viewport: { width: 390, height: 844 } })

  test('the sides and lanes stack without the page scrolling sideways', async ({ page }) => {
    const panel = await openPanel(page)
    await panel.getByTestId('trajectory-compare-btn').click()

    const left = await panel.getByTestId('trajectory-left-trace').boundingBox()
    const right = await panel.getByTestId('trajectory-right-trace').boundingBox()
    expect(right!.y).toBeGreaterThanOrEqual(left!.y + left!.height)

    await panel.getByRole('checkbox', { name: 'Independent scrolling' }).check()
    const leftLane = await panel.getByRole('list', { name: 'left lane' }).boundingBox()
    const rightLane = await panel.getByRole('list', { name: 'right lane' }).boundingBox()
    expect(rightLane!.y).toBeGreaterThanOrEqual(leftLane!.y + leftLane!.height)

    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth
    )
    expect(overflow).toBeLessThanOrEqual(0)
  })
})
