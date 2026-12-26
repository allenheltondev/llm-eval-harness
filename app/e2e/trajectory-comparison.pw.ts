import { readFile } from 'node:fs/promises'
import { expect, test, type Locator, type Page } from '@playwright/test'
import { gotoTab } from './helpers'

/**
 * Trajectory comparison end to end (#127), on synthetic evidence only: two native
 * transcripts (from History) and two summary-only Updraft jobs (from a
 * benchmark), both seeded by server/tests/e2e_server.py.
 */

const SENTINEL = 'sk-synthetic-sentinel-do-not-leak'

type Call = [type: string, where: string, status: string]

// The calls of the seeded left and right native runs.
const RECOVERING: Call[] = [
  ['read', 'src/calc.py', 'success'],
  ['test', 'tests/test_calc.py', 'failed'],
  ['edit', 'src/calc.py', 'success'],
  ['test', 'tests/test_calc.py', 'success']
]
const DIRECT: Call[] = [
  ['read', 'src/calc.py', 'success'],
  ['edit', 'src/calc.py', 'success'],
  ['test', 'tests/test_calc.py', 'success']
]

/** A trace file carrying the sentinel where the server must drop or redact it. */
function traceFile(name: string, calls: Call[], attempt: Record<string, unknown> = {}) {
  const events = calls.map(([type, where, status], index) => ({
    id: `e${index + 1}`,
    type,
    [type === 'test' ? 'target' : 'path']: where,
    status,
    duration_ms: 100,
    summary: `Synthetic ${type} with token=${SENTINEL}`,
    arguments: { api_key: SENTINEL },
    output: `raw output ${SENTINEL}`
  }))
  return {
    name,
    mimeType: 'application/json',
    buffer: Buffer.from(
      JSON.stringify({ format: 'nimbus.trajectory-trace', version: 1, attempt, events })
    )
  }
}

async function openNativeComparison(page: Page) {
  await page.goto('/')
  await gotoTab(page, 'History')
  // Ticked oldest first, so the recovering run is the first attempt.
  for (const model of ['synthetic.trajectory-native-left', 'synthetic.trajectory-native-right']) {
    await page.getByTestId('history-filter-model').fill(model)
    const row = page.getByTestId('history-row').filter({ hasText: model })
    await expect(row).toHaveCount(1)
    await row.getByRole('checkbox').check()
  }
  await page.getByTestId('trajectory-compare-btn').click()
  await expect(page.getByTestId('trajectory-result')).toBeVisible()
}

async function openUpdraftComparison(page: Page) {
  await page.goto('/#/benchmarks/trajectory-bench')
  for (const [side, arm] of [
    ['left', 'synthetic-team'],
    ['right', 'other-team']
  ]) {
    await page.getByTestId(`trajectory-${side}-caseId`).fill('case-calc')
    await page.getByTestId(`trajectory-${side}-arm`).fill(arm!)
    await page.getByTestId(`trajectory-${side}-trial`).fill('1')
  }
  await page.getByTestId('trajectory-compare-btn').click()
  await expect(page.getByTestId('trajectory-result')).toBeVisible()
}

const metric = (page: Page, name: string): Locator =>
  page.getByTestId(`trajectory-metric-${name}`).getByRole('cell')

async function exported(page: Page, format: 'JSON' | 'HTML'): Promise<string> {
  const download = page.waitForEvent('download')
  await page.getByRole('button', { name: `Export ${format}` }).click()
  return readFile(await (await download).path(), 'utf8')
}

test('native transcripts: divergence, recovery, attach, filter, swap and export', async ({
  page
}) => {
  await openNativeComparison(page)

  await expect(page.getByTestId('trajectory-divergence')).toHaveText('First divergence at row 2.')
  await expect(metric(page, 'recovered_errors').nth(1)).toHaveText('1')
  await expect(metric(page, 'recovered_errors').nth(2)).toHaveText('0')

  // Recovery: the failure, then the call that retried it.
  await page.getByRole('button', { name: 'Jump to next failure' }).click()
  await expect(page.getByTestId('trajectory-event-detail')).toContainText('failed')
  await page.getByRole('button', { name: 'Jump to next retry' }).click()
  await expect(page.getByRole('button', { name: /^Event detail row 4:/ })).toBeFocused()
  await expect(page.getByTestId('trajectory-event-detail')).toContainText('success')

  await page.getByTestId('trajectory-left-trace').setInputFiles(traceFile('left.json', RECOVERING))
  await expect(page.getByTestId('trajectory-left-attach')).toContainText(
    '4 validated events, user-supplied'
  )
  await expect(page.locator('body')).not.toContainText(SENTINEL)

  await page.getByRole('checkbox', { name: 'Errors only' }).check()
  await page.getByRole('button', { name: 'Apply filter' }).click()
  await expect(page.getByTestId('trajectory-counts')).toContainText('Left: showing 1 of 4')
  await expect(page.getByTestId('trajectory-counts')).toContainText('Right: showing 0 of 3')
  await page.getByRole('button', { name: 'Reset filter' }).click()
  await expect(page.getByTestId('trajectory-counts')).toContainText('Left: showing 4 of 4')

  await page.getByRole('button', { name: 'Swap sides' }).click()
  await expect(metric(page, 'tool_calls').nth(1)).toHaveText('3')
  await expect(metric(page, 'tool_calls').nth(2)).toHaveText('4')
  // The trace moved with its attempt.
  await expect(page.getByTestId('trajectory-right-attach')).toContainText('left.json')

  const json = await exported(page, 'JSON')
  const html = await exported(page, 'HTML')
  expect(json).toContain('"user-supplied"')
  expect(html).toContain('user-supplied trace')
  for (const document of [json, html]) {
    expect(document).not.toContain(SENTINEL)
    expect(document).not.toMatch(/https?:\/\//)
  }
})

test('summary-only Updraft jobs: unknown is not zero until a trace is attached', async ({
  page
}) => {
  await openUpdraftComparison(page)

  await expect(page.getByText('Step-level summary view', { exact: false })).toBeVisible()
  await expect(metric(page, 'tool_calls').nth(1)).toHaveText('unavailable')
  await expect(metric(page, 'recovered_errors').nth(2)).toHaveText('unavailable')

  const leftJob = { job_id: 'updraft-synthetic#trajectory-job' }
  const rightJob = { job_id: 'updraft-synthetic#other-job' }
  await page
    .getByTestId('trajectory-left-trace')
    .setInputFiles(traceFile('recovering.json', RECOVERING, leftJob))
  await page
    .getByTestId('trajectory-right-trace')
    .setInputFiles(traceFile('direct.json', DIRECT, rightJob))

  await expect(page.getByTestId('trajectory-divergence')).toHaveText('First divergence at row 2.')
  await expect(metric(page, 'recovered_errors').nth(1)).toHaveText('1')
  // A measured zero, not unknown.
  await expect(metric(page, 'recovered_errors').nth(2)).toHaveText('0')

  await page.getByRole('button', { name: 'Jump to first divergence' }).click()
  await expect(page.getByRole('button', { name: 'Event detail row 2: left_only' })).toBeFocused()

  await page.getByRole('button', { name: 'Remove trace' }).first().click()
  await expect(metric(page, 'recovered_errors').nth(1)).toHaveText('unavailable')
  await expect(page.locator('body')).not.toContainText(SENTINEL)
})

test('an invalid attachment is refused and the earlier one kept', async ({ page }) => {
  await openNativeComparison(page)
  const input = page.getByTestId('trajectory-left-trace')
  const attach = page.getByTestId('trajectory-left-attach')
  await input.setInputFiles(traceFile('good.json', RECOVERING))
  await expect(attach).toContainText('good.json')

  await input.setInputFiles({
    name: 'broken.json',
    mimeType: 'application/json',
    buffer: Buffer.from('{not json')
  })
  await expect(attach.getByRole('alert')).toContainText('malformed_json')
  await expect(attach).toContainText('good.json')

  await input.setInputFiles(traceFile('other.json', DIRECT, { job_id: 'another-attempt' }))
  await expect(attach.getByRole('alert')).toContainText('identity_mismatch')
  await expect(attach).toContainText('good.json')
})

test('a restricted attempt is refused without detail', async ({ page }) => {
  await openNativeComparison(page)
  await page.getByTestId('trajectory-right-source').selectOption('job')
  await page.getByTestId('trajectory-right-id').fill('nimbus-smoke-e2e#restricted-job')
  await page.getByTestId('trajectory-compare-btn').click()

  const error = page.getByTestId('trajectory-error')
  await expect(error).toContainText('The right attempt is not available to you')
  await expect(error).not.toContainText('restricted-job')
  await expect(page.getByTestId('trajectory-result')).toBeHidden()
})

test('the lanes work from the keyboard', async ({ page }) => {
  await openNativeComparison(page)

  await page.getByRole('button', { name: 'Jump to first divergence' }).focus()
  await page.keyboard.press('Enter')
  const second = page.getByRole('button', { name: /^Event detail row 2:/ })
  await expect(second).toBeFocused()
  await page.keyboard.press('Tab')
  await page.keyboard.press('Enter')
  await expect(page.getByTestId('trajectory-event-detail')).toContainText('Row 3:')

  await page.getByRole('checkbox', { name: 'Independent scrolling' }).focus()
  await page.keyboard.press('Space')
  await expect(page.getByRole('list', { name: 'Left lane' })).toBeVisible()
  await expect(page.getByRole('list', { name: 'Right lane' })).toBeVisible()
})

test.describe('narrow screens', () => {
  test.use({ viewport: { width: 390, height: 844 } })

  test('the lanes stack and nothing widens the page', async ({ page }) => {
    await page.goto('/#/benchmarks/trajectory-bench')
    for (const [side, job] of [
      ['left', 'trajectory-job'],
      ['right', 'other-job']
    ]) {
      await page.getByTestId(`trajectory-${side}-source`).selectOption('job')
      await page.getByTestId(`trajectory-${side}-id`).fill(`updraft-synthetic#${job}`)
    }
    await page.getByTestId('trajectory-compare-btn').click()

    const row = page.getByRole('button', { name: /^Event detail row 1:/ })
    const left = await row.getByText(/^Left:/).boundingBox()
    const right = await row.getByText(/^Right:/).boundingBox()
    expect(right!.y).toBeGreaterThan(left!.y)

    const overflow = await page
      .getByRole('region', { name: 'Compare attempts' })
      .evaluate(element => element.scrollWidth - element.clientWidth)
    expect(overflow).toBeLessThanOrEqual(0)
  })
})
