import { expect, test, type Page } from '@playwright/test'
import { configureWorkbench, gotoTab } from './helpers'

/**
 * Trajectory comparison journeys (#127). Everything is synthetic: the two
 * native runs come from the fake model, and the comparison endpoint is
 * answered by `page.route`, so no Updraft table or live service is involved.
 * The sentinel below stands in for a secret that exists only in raw trace
 * fields; no response here carries it, and every journey asserts it never
 * reaches the page.
 *
 * Covered here: native vs summary-only Updraft, trace attachment (valid and
 * invalid), unknown shown as "not recorded", keyboard use and the narrow
 * layout. Divergence, recovery, filter, swap and export are engine
 * behaviour, verified by `server/tests/test_trajectory_verification.py`; the
 * panel only renders their controls so far.
 */
const MODEL_ID = 'fake.model-v1-traj'
const SENTINEL = 'SENTINEL-SECRET-d41d8cd98f00b204'

function attempt(over: Record<string, unknown>) {
  return {
    source: 'native_run',
    evidence_level: 'detailed',
    identity: {
      attempt_id: 'synthetic-run-native', task_id: 'synthetic-case', benchmark_id: null,
      arm: 'synthetic-model', trial: null, repository: null, issue: null, kind: null
    },
    starting_revision: null,
    task_fingerprint: null,
    outcome: { status: 'completed', outcome_class: 'success', verification_passed: null, error: null },
    credited_step: null,
    steps: [0, 1, 2, 3].map(index => ({
      index, kind: 'tool_call', source_id: `t${index + 1}`, name: ['read_file', 'str_replace', 'str_replace', 'pytest'][index],
      credited: false, missing_fields: []
    })),
    missing_fields: ['starting_revision'],
    ...over
  }
}

const summaryUpdraft = attempt({
  source: 'updraft_job',
  evidence_level: 'step_summary',
  identity: {
    attempt_id: 'synthetic-stack#synthetic-job', task_id: 'synthetic-case', benchmark_id: null,
    arm: 'synthetic-team', trial: 1, repository: null, issue: null, kind: 'implement'
  },
  steps: ['plan', 'implement', 'review'].map((kind, index) => ({
    index, kind, source_id: `step-${index + 1}`, credited: kind === 'implement', missing_fields: []
  }))
})

const mixedResult = {
  attempts: [attempt({}), summaryUpdraft],
  flags: [{
    code: 'mixed_evidence_levels', severity: 'unverifiable',
    message: 'Evidence differs (detailed vs step_summary): outcomes can be compared, step-by-step behaviour cannot.'
  }],
  paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] }
}

async function mockCompare(page: Page, body: unknown, status = 200) {
  await page.route('**/api/v1/agent-jobs/trajectory-compare**', route =>
    route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
  )
}

/** Two native runs from the fake model, both ticked in History. */
async function openComparePanel(page: Page) {
  await page.goto('/')
  for (const prompt of ['Synthetic trajectory run one.', 'Synthetic trajectory run two.']) {
    await configureWorkbench(page, { modelId: MODEL_ID, userPrompt: prompt })
    await page.getByRole('button', { name: 'Run' }).click()
    await expect(page.getByTestId('run-status-badge')).toHaveText('Completed', { timeout: 15000 })
  }
  await gotoTab(page, 'History')
  await page.getByTestId('history-filter-model').fill(MODEL_ID)
  const rows = page.getByTestId('history-row').filter({ hasText: MODEL_ID })
  await expect(rows).toHaveCount(2)
  await rows.nth(0).getByTestId('history-compare-checkbox').check()
  await rows.nth(1).getByTestId('history-compare-checkbox').check()
  await expect(page.getByRole('region', { name: 'Compare attempts' })).toBeVisible()
}

test('native transcript against a summary-only Updraft job', async ({ page }) => {
  await mockCompare(page, mixedResult)
  await openComparePanel(page)

  await page.getByTestId('trajectory-right-source').selectOption('job')
  await page.getByTestId('trajectory-right-id').fill('synthetic-stack#synthetic-job')
  await page.getByTestId('trajectory-compare-btn').click()

  const result = page.getByTestId('trajectory-result')
  await expect(result).toBeVisible()
  await expect(result).toContainText('Evidence differs (detailed vs step_summary)')
  await expect(page.getByTestId('trajectory-conclusion')).toContainText('outcome only')

  const native = page.getByTestId('trajectory-attempt-synthetic-run-native')
  await expect(native).toContainText('detailed')
  await expect(native.getByRole('listitem')).toHaveCount(4)
  // Unknown is "not recorded", never a made-up value.
  await expect(native).toContainText('Starting revision')
  await expect(native).toContainText('not recorded')

  const updraft = page.getByTestId('trajectory-attempt-synthetic-stack#synthetic-job')
  await expect(updraft).toContainText('step summary')
  await expect(updraft.getByRole('listitem')).toHaveCount(3)
  await expect(updraft).toContainText('credited')

  await expect(page.locator('body')).not.toContainText(SENTINEL)
})

test('attach a synthetic trace, reject an invalid one, and use the controls by keyboard', async ({
  page
}) => {
  await mockCompare(page, mixedResult)
  await openComparePanel(page)
  await page.getByTestId('trajectory-compare-btn').focus()
  await page.keyboard.press('Enter')
  await expect(page.getByTestId('trajectory-result')).toBeVisible()

  const attach = page.getByRole('region', { name: 'Attach trace to left attempt' })
  await expect(attach).toContainText('User-supplied evidence')

  // Invalid attachment: not a .json file.
  await attach.locator('input[type=file]').setInputFiles({
    name: 'trace.txt', mimeType: 'text/plain', buffer: Buffer.from('not a trace')
  })
  await expect(attach.getByRole('alert')).toHaveText('Choose a .json trace file.')

  // Valid synthetic trace: named, removable.
  const trace = {
    format: 'nimbus.trajectory-trace', version: 1, attempt: { job_id: 'synthetic-run-native' },
    events: [{ id: 'l1', type: 'read', path: 'src/app.py', status: 'success' }]
  }
  await attach.locator('input[type=file]').setInputFiles({
    name: 'synthetic-trace.json', mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(trace))
  })
  await expect(attach).toContainText('synthetic-trace.json')
  await expect(attach.getByRole('alert')).toHaveCount(0)
  await attach.getByRole('button', { name: 'Remove' }).press('Enter')
  await expect(attach).not.toContainText('synthetic-trace.json')

  // Filter controls respond to the keyboard.
  const filters = page.getByRole('region', { name: 'Filter share and export' })
  await filters.getByLabel('Filter by action type').fill('edit')
  const errorsOnly = filters.getByLabel('Errors only')
  await errorsOnly.focus()
  await page.keyboard.press('Space')
  await expect(errorsOnly).toBeChecked()
  for (const name of ['Reset filter', 'Swap sides', 'Export JSON', 'Export HTML']) {
    const button = filters.getByRole('button', { name })
    await button.focus()
    await expect(button).toBeFocused()
  }

  const lanes = page.getByRole('region', { name: 'Timeline lanes' })
  await expect(lanes.getByRole('button', { name: 'Jump to first divergence' })).toBeDisabled()

  await expect(page.locator('body')).not.toContainText(SENTINEL)
})

test('a refused comparison shows an error without leaking the attempt', async ({ page }) => {
  await mockCompare(page, { error: { code: 'trajectory_restricted', message: 'The left attempt is not available to you' } }, 403)
  await openComparePanel(page)
  await page.getByTestId('trajectory-compare-btn').click()
  await expect(page.getByTestId('trajectory-error')).toBeVisible()
  await expect(page.getByTestId('trajectory-result')).toHaveCount(0)
  await expect(page.locator('body')).not.toContainText(SENTINEL)
})

test.describe('narrow layout', () => {
  test.use({ viewport: { width: 390, height: 844 } })

  test('the comparison stacks without horizontal scrolling', async ({ page }) => {
    await mockCompare(page, mixedResult)
    await openComparePanel(page)
    await page.getByTestId('trajectory-compare-btn').click()
    await expect(page.getByTestId('trajectory-result')).toBeVisible()

    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth
    )
    expect(overflow).toBeLessThanOrEqual(0)

    const left = await page.getByTestId('trajectory-attempt-synthetic-run-native').boundingBox()
    const right = await page
      .getByTestId('trajectory-attempt-synthetic-stack#synthetic-job')
      .boundingBox()
    expect(left && right && right.y > left.y).toBeTruthy()
  })
})
