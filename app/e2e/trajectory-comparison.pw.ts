import { expect, test, type Page } from '@playwright/test'

/**
 * Trajectory comparison journeys (#127), synthetic data only.
 *
 * No live services: the run list and `/agent-jobs/trajectory-compare` are
 * answered by `page.route`, and the traces are built in memory and attached
 * with `setInputFiles`. The server's own checks of the same scenario live in
 * `server/nimbus/agentjobs/trajectory_verification.py`.
 *
 * `SENTINEL` is planted in raw trace fields only. It must never be rendered.
 *
 * Journeys that need behaviour the UI does not have yet (aligned lanes with a
 * divergence jump, recovered-error counts, working filter/swap/export buttons
 * and a trace preview of validated events) are `test.fixme`, so they show up as
 * skipped rather than passing on a stub.
 */
const SENTINEL = 'SENTINEL-SECRET-9f2c41d7'
const NATIVE_ID = 'run-native-1'
const UPDRAFT_ID = 'run-updraft-1'

const LEFT_ROWS: Array<[string, string, string]> = [
  ['read', 'src/app.py', 'success'],
  ['edit', 'src/app.py', 'success'],
  ['test', 'tests/test_app.py', 'failed'],
  ['edit', 'src/app.py', 'success'],
  ['test', 'tests/test_app.py', 'success']
]

function trace(jobId: string, rows: Array<[string, string, string]>) {
  return {
    format: 'nimbus.trajectory-trace',
    version: 1,
    attempt: { job_id: jobId },
    events: rows.map(([type, path, status], i) => ({
      id: `${jobId}-e${i + 1}`,
      type,
      path,
      status,
      timestamp: `2026-01-01T00:00:${String(i * 5).padStart(2, '0')}Z`,
      duration_ms: 10 + i,
      summary: `${type} ${path}`,
      raw: `payload ${SENTINEL}`,
      input: { note: SENTINEL },
      output: `out ${SENTINEL}`
    }))
  }
}

function attempt(
  source: 'native_run' | 'updraft_job',
  id: string,
  evidence: 'detailed' | 'step_summary'
) {
  const steps =
    evidence === 'detailed'
      ? LEFT_ROWS.map(([, path], i) => ({
          index: i,
          kind: 'tool_call',
          source_id: `t${i + 1}`,
          name: i % 2 ? 'str_replace_editor' : 'read_file',
          credited: false,
          missing_fields: [],
          model: null,
          path
        }))
      : ['implement', 'review', 'verify'].map((kind, i) => ({
          index: i,
          kind,
          source_id: `r${i}`,
          name: null,
          model: 'model-b',
          credited: i === 0,
          missing_fields: []
        }))
  return {
    source,
    evidence_level: evidence,
    identity: {
      attempt_id: id,
      task_id: 'synthetic-task',
      benchmark_id: null,
      arm: source === 'native_run' ? 'model-a' : 'arm-b',
      trial: null,
      repository: null,
      issue: null,
      kind: null
    },
    starting_revision: source === 'updraft_job' ? 'b'.repeat(40) : null,
    task_fingerprint: null,
    outcome: {
      status: 'completed',
      outcome_class: 'success',
      verification_passed: null,
      error: null
    },
    credited_step: null,
    steps,
    missing_fields: [],
    usage: null
  }
}

const COMPARISON = {
  attempts: [
    attempt('native_run', NATIVE_ID, 'detailed'),
    attempt('updraft_job', UPDRAFT_ID, 'step_summary')
  ],
  flags: [
    {
      code: 'mixed_evidence_levels',
      severity: 'unverifiable',
      message:
        'Evidence differs (detailed vs step_summary): outcomes can be compared, step-by-step behaviour cannot.'
    }
  ],
  paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] }
}

/** Serves two history rows and the comparison, and refuses anything else. */
async function mockServices(
  page: Page,
  compare: { status: number; body: unknown } = {
    status: 200,
    body: COMPARISON
  }
) {
  const row = (id: string, model: string) => ({
    id,
    ts: '2026-01-01T00:00:00Z',
    model_id: model,
    status: 'completed',
    metrics: null
  })
  await page.route('**/api/v1/runs?**', route =>
    route.fulfill({
      json: { items: [row(NATIVE_ID, 'model-a'), row(UPDRAFT_ID, 'model-b')], next_cursor: null }
    })
  )
  await page.route('**/api/v1/runs/*', route =>
    route.fulfill({ status: 404, json: { detail: 'synthetic' } })
  )
  await page.route('**/api/v1/agent-jobs/trajectory-compare**', route =>
    route.fulfill({ status: compare.status, json: compare.body })
  )
}

async function openComparison(page: Page) {
  await page.goto('/#/history')
  await page.getByLabel(`Compare run ${NATIVE_ID}`).check()
  await page.getByLabel(`Compare run ${UPDRAFT_ID}`).check()
  await page.getByTestId('trajectory-compare-btn').click()
  await expect(page.getByTestId('trajectory-result')).toBeVisible()
}

function traceFile(name: string, payload: unknown) {
  return {
    name,
    mimeType: 'application/json',
    buffer: Buffer.from(typeof payload === 'string' ? payload : JSON.stringify(payload))
  }
}

test.describe('trajectory comparison', () => {
  test('native detailed run against a summary-only Updraft job', async ({ page }) => {
    await mockServices(page)
    await openComparison(page)

    const native = page.getByTestId(`trajectory-attempt-${NATIVE_ID}`)
    const updraft = page.getByTestId(`trajectory-attempt-${UPDRAFT_ID}`)
    await expect(native).toContainText('detailed')
    await expect(native.getByRole('listitem')).toHaveCount(5)
    await expect(updraft).toContainText('step summary')
    await expect(updraft.getByRole('listitem')).toHaveCount(3)
    await expect(updraft).toContainText('credited')
    await expect(page.getByTestId('trajectory-result')).toContainText('Evidence differs')
    await expect(page.getByTestId('trajectory-conclusion')).toContainText('outcome only')
    await expect(page.locator('body')).not.toContainText(SENTINEL)
  })

  test('attaches a synthetic trace to each side, labelled user-supplied', async ({ page }) => {
    await mockServices(page)
    await openComparison(page)

    const left = page.getByRole('region', { name: 'Attach trace to left attempt' })
    const right = page.getByRole('region', { name: 'Attach trace to right attempt' })
    await expect(left).toContainText('User-supplied evidence')
    await left
      .getByLabel('Trace file')
      .setInputFiles(traceFile('left.json', trace(NATIVE_ID, LEFT_ROWS)))
    await right
      .getByLabel('Trace file')
      .setInputFiles(traceFile('right.json', trace(UPDRAFT_ID, LEFT_ROWS.slice(0, 4))))

    await expect(left).toContainText('left.json')
    await expect(right).toContainText('right.json')
    await expect(page.locator('body')).not.toContainText(SENTINEL)

    await left.getByRole('button', { name: 'Remove' }).click()
    await expect(left).not.toContainText('left.json')
    await expect(right).toContainText('right.json')
  })

  test('refuses an invalid attachment and keeps the page usable', async ({ page }) => {
    await mockServices(page)
    await openComparison(page)

    const left = page.getByRole('region', { name: 'Attach trace to left attempt' })
    await left.getByLabel('Trace file').setInputFiles({
      name: 'notes.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from(`not a trace ${SENTINEL}`)
    })
    await expect(left.getByRole('alert')).toContainText('Choose a .json trace file')
    await expect(left).not.toContainText('notes.txt')
    await expect(page.locator('body')).not.toContainText(SENTINEL)
    await expect(page.getByTestId('trajectory-compare-btn')).toBeEnabled()
  })

  test('shows access denial without naming the attempt', async ({ page }) => {
    await mockServices(page, {
      status: 403,
      body: { code: 'trajectory_restricted', message: 'The left attempt is not available to you' }
    })
    await page.goto('/#/history')
    await page.getByLabel(`Compare run ${NATIVE_ID}`).check()
    await page.getByLabel(`Compare run ${UPDRAFT_ID}`).check()
    await page.getByTestId('trajectory-compare-btn').click()

    await expect(page.getByTestId('trajectory-error')).toBeVisible()
    await expect(page.getByTestId('trajectory-result')).toHaveCount(0)
    await expect(page.getByTestId('trajectory-error')).not.toContainText(SENTINEL)
  })

  test('filter, share and export controls work from the keyboard', async ({ page }) => {
    await mockServices(page)
    await openComparison(page)

    const controls = page.getByRole('region', { name: 'Filter share and export' })
    await controls.getByLabel('Filter by action type').focus()
    await page.keyboard.type('test')
    await page.keyboard.press('Tab')
    await page.keyboard.type('tests/test_app.py')
    await page.keyboard.press('Tab')
    const errorsOnly = controls.getByLabel('Errors only')
    await expect(errorsOnly).toBeFocused()
    await page.keyboard.press('Space')
    await expect(errorsOnly).toBeChecked()

    for (const name of ['Reset filter', 'Swap sides', 'Copy link', 'Export JSON', 'Export HTML']) {
      await page.keyboard.press('Tab')
      await expect(controls.getByRole('button', { name })).toBeFocused()
    }
    await page.keyboard.press('Shift+Tab')
    await page.keyboard.press('Shift+Tab')
    await page.keyboard.press('Enter')
    await expect(controls).toContainText('Link copied')
    await expect(controls).toContainText('Local attachments need reattachment')
  })

  test('timeline lanes are reachable by keyboard', async ({ page }) => {
    await mockServices(page)
    await openComparison(page)

    const lanes = page.getByRole('region', { name: 'Timeline lanes' })
    await expect(lanes).toContainText('Keyboard: tab to an event and press Enter for detail')
    await lanes.getByLabel('Independent scrolling').focus()
    await page.keyboard.press('Space')
    await expect(lanes.getByLabel('Independent scrolling')).toBeChecked()
    // With no aligned rows there is no divergence to jump to.
    await expect(lanes.getByRole('button', { name: 'Jump to first divergence' })).toBeDisabled()
  })

  test('unavailable metrics read as unavailable, never zero', async ({ page }) => {
    await mockServices(page)
    await openComparison(page)

    const metrics = page.getByRole('region', { name: 'Metric comparison' })
    await expect(metrics).toContainText('Credited-step rows describe the credited step only')
    await expect(metrics.getByRole('row', { name: /^outcome/ })).toContainText('success')
    await expect(metrics.getByRole('row', { name: /^outcome/ })).not.toContainText('0')
  })

  test.describe('narrow layout', () => {
    test.use({ viewport: { width: 360, height: 740 } })

    test('stacks without horizontal overflow', async ({ page }) => {
      await mockServices(page)
      await openComparison(page)

      for (const name of [
        'Attach trace to left attempt',
        'Filter share and export',
        'Timeline lanes'
      ]) {
        await expect(page.getByRole('region', { name })).toBeVisible()
      }
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth
      )
      expect(overflow).toBeLessThanOrEqual(0)
    })
  })

  // The UI does not do these yet: the lanes receive no aligned rows, the
  // filter/swap/export buttons have no handlers and attached traces are not
  // validated in the browser. The engines behind them are verified by
  // `pytest server/tests/test_trajectory_verification.py`.
  test.fixme('finds the first divergence between the attached traces', async () => {})
  test.fixme('shows one recovered error on the left and a real zero on the right', async () => {})
  test.fixme('filters to errors only with filtered and total counts', async () => {})
  test.fixme('swaps the sides and their metrics together', async () => {})
  test.fixme('downloads redacted JSON and HTML that omit the sentinel', async () => {})
  test.fixme('refuses a malformed or mismatched .json trace with a coded error', async () => {})
})
