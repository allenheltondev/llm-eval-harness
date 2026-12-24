import { expect, test } from '@playwright/test'
import type { Locator, Page } from '@playwright/test'

/**
 * Trajectory comparison journeys (#127), driven entirely by synthetic data.
 *
 * Nothing here reaches a live service: the run list and the trajectory
 * comparison endpoint are answered with `page.route` fixtures whose counts are
 * known, and trace files are built in memory. `SENTINEL_SECRET` is planted in
 * the raw fields of the attached traces; no screen may ever show it. The same
 * scenario, with the same sentinel, backs the server check in
 * `server/nimbus/agentjobs/trajectory_verification.py`.
 */

const SENTINEL_SECRET = 'sentinel-secret-5e1c0d7a'
const NATIVE_RUN = 'native-run-1'
const UPDRAFT_RUN = 'synthetic-stack#job-7'

const ok = (body: unknown) => ({
  status: 200,
  contentType: 'application/json',
  body: JSON.stringify(body)
})

function attempt(overrides: Record<string, unknown>, steps: unknown[]) {
  return {
    identity: {
      attempt_id: null,
      task_id: 'synthetic-task-1',
      benchmark_id: null,
      arm: 'synthetic-model',
      trial: null,
      repository: null,
      issue: null,
      kind: null
    },
    starting_revision: null,
    task_fingerprint: null,
    outcome: {
      status: 'completed',
      outcome_class: 'success',
      verification_passed: null,
      error: null
    },
    credited_step: null,
    steps,
    usage: null,
    missing_fields: [],
    ...overrides
  }
}

const nativeAttempt = attempt(
  {
    source: 'native_run',
    evidence_level: 'detailed',
    identity: {
      attempt_id: NATIVE_RUN,
      task_id: 'synthetic-task-1',
      arm: 'synthetic-model',
      trial: null
    }
  },
  ['read_file', 'edit', 'edit', 'pytest', 'pytest'].map((name, index) => ({
    index,
    kind: 'tool_call',
    name,
    source_id: `t${index}`,
    credited: false,
    missing_fields: []
  }))
)

const updraftAttempt = attempt(
  {
    source: 'updraft_job',
    evidence_level: 'step_summary',
    identity: {
      attempt_id: UPDRAFT_RUN,
      task_id: 'synthetic-task-1',
      arm: 'synthetic-team',
      trial: 1
    },
    starting_revision: 'b'.repeat(40),
    credited_step: {
      index: 1,
      source_id: 'step-1',
      kind: 'implement',
      agent: 'synthetic',
      model: 'synthetic-model',
      effort: null
    }
  },
  ['plan', 'implement', 'verify'].map((kind, index) => ({
    index,
    kind,
    source_id: `step-${index}`,
    model: 'synthetic-model',
    credited: kind === 'implement',
    missing_fields: ['usage']
  }))
)

const comparison = {
  attempts: [nativeAttempt, updraftAttempt],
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

/** A valid synthetic trace; the sentinel sits in fields the validator drops or redacts. */
function traceFile(name = 'left-trace.json') {
  const events = [
    { id: 'e1', type: 'read', path: 'src/app.py', status: 'success' },
    {
      id: 'e2',
      type: 'edit',
      path: 'src/app.py',
      status: 'failed',
      input: { api_key: SENTINEL_SECRET },
      raw: `password=${SENTINEL_SECRET}`,
      summary: `token=${SENTINEL_SECRET}`
    },
    { id: 'e3', type: 'edit', path: 'src/app.py', status: 'success' }
  ]
  const body = {
    format: 'nimbus.trajectory-trace',
    version: 1,
    attempt: { case_id: 'synthetic-task-1' },
    events
  }
  return { name, mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(body)) }
}

async function openComparison(page: Page, compareResponse: unknown = ok(comparison)) {
  const runs = [NATIVE_RUN, 'native-run-2'].map(id => ({
    id,
    ts: '2026-01-01T00:00:00Z',
    model_id: 'synthetic-model',
    status: 'completed',
    metrics: null
  }))
  await page.route(/\/api\/v1\/runs(\?.*)?$/, route =>
    route.fulfill(ok({ items: runs, next_cursor: null }))
  )
  // The run-to-run diff beneath the panel is out of scope here.
  await page.route(/\/api\/v1\/runs\/[^?]+$/, route =>
    route.fulfill({
      status: 404,
      contentType: 'application/json',
      body: JSON.stringify({ error: { code: 'not_found', message: 'synthetic: no run detail' } })
    })
  )
  await page.route('**/api/v1/agent-jobs/trajectory-compare**', route =>
    route.fulfill(compareResponse as Parameters<typeof route.fulfill>[0])
  )
  await page.goto('/#/history')
  for (const id of runs.map(run => run.id)) {
    await page.getByLabel(`Compare run ${id}`).check()
  }
  const panel = page.getByRole('region', { name: 'Compare attempts' })
  await expect(panel).toBeVisible()
  return panel
}

async function compare(panel: Locator) {
  await panel.getByTestId('trajectory-compare-btn').click()
  await expect(panel.getByTestId('trajectory-result')).toBeVisible()
}

test('native detailed vs summary-only Updraft: evidence levels, flags and credited step', async ({
  page
}) => {
  const panel = await openComparison(page)
  await compare(panel)

  await expect(panel.getByTestId(`trajectory-attempt-${NATIVE_RUN}`)).toContainText('detailed')
  const job = panel.getByTestId(`trajectory-attempt-${UPDRAFT_RUN}`)
  await expect(job).toContainText('step summary')
  await expect(job).toContainText('implement · synthetic-model')
  await expect(job.getByText('credited', { exact: true })).toHaveCount(1)
  await expect(panel).toContainText('Evidence differs (detailed vs step_summary)')
  await expect(panel.getByTestId('trajectory-conclusion')).toHaveText(
    'Paired conclusion supported: outcome only.'
  )
  // Five native calls and three Updraft steps, as in the synthetic scenario.
  await expect(
    panel.getByTestId(`trajectory-attempt-${NATIVE_RUN}`).getByRole('listitem')
  ).toHaveCount(5)
  await expect(job.getByRole('listitem')).toHaveCount(3)
  // A field the job did not record is named, never filled in.
  await expect(job).toContainText('missing: usage')
  await expect(page.locator('body')).not.toContainText(SENTINEL_SECRET)
})

test('attach a synthetic trace, replace it and remove it; the sentinel never renders', async ({
  page
}) => {
  const panel = await openComparison(page)
  await compare(panel)

  const left = panel.getByRole('region', { name: 'Attach trace to left attempt' })
  await expect(left).toContainText('User-supplied evidence')
  await left.locator('input[type="file"]').first().setInputFiles(traceFile())
  await expect(left).toContainText('left-trace.json')
  await expect(left).toContainText('preview validated events')

  await left.getByLabel('Replace').setInputFiles(traceFile('replacement-trace.json'))
  await expect(left).toContainText('replacement-trace.json')

  await left.getByRole('button', { name: 'Remove' }).click()
  await expect(left).not.toContainText('replacement-trace.json')
  await expect(left.getByRole('link', { name: 'Download example trace' })).toBeVisible()
  await expect(page.locator('body')).not.toContainText(SENTINEL_SECRET)
})

test('an invalid attachment is refused with a message and nothing is attached', async ({
  page
}) => {
  const panel = await openComparison(page)
  await compare(panel)

  const right = panel.getByRole('region', { name: 'Attach trace to right attempt' })
  await right
    .locator('input[type="file"]')
    .first()
    .setInputFiles({
      name: 'notes.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from(`not a trace ${SENTINEL_SECRET}`)
    })
  await expect(right.getByRole('alert')).toHaveText('Choose a .json trace file.')
  await expect(right.getByRole('button', { name: 'Remove' })).toHaveCount(0)
  await expect(page.locator('body')).not.toContainText(SENTINEL_SECRET)
})

test('divergence, filter, swap and export controls are present and idle without lane data', async ({
  page
}) => {
  const panel = await openComparison(page)
  await compare(panel)

  const lanes = panel.getByRole('region', { name: 'Timeline lanes' })
  // Unknown is not a divergence: with no aligned rows there is nothing to jump to.
  await expect(lanes.getByRole('button', { name: 'Jump to first divergence' })).toBeDisabled()

  const tools = panel.getByRole('region', { name: 'Filter share and export' })
  await tools.getByLabel('Filter by action type').fill('edit')
  await tools.getByLabel('Filter by file').fill('src/app.py')
  await tools.getByLabel('Errors only').check()
  for (const name of ['Reset filter', 'Swap sides', 'Export JSON', 'Export HTML']) {
    await expect(tools.getByRole('button', { name })).toBeEnabled()
  }
  await tools.getByRole('button', { name: 'Copy link' }).click()
  await expect(tools).toContainText('Local attachments need reattachment.')

  // Metrics: an outcome row, and the credited-step caveat.
  const metrics = panel.getByRole('region', { name: 'Metric comparison' })
  await expect(metrics.getByRole('row', { name: /outcome/ })).toContainText('success')
  await expect(metrics).toContainText('Credited-step rows describe the credited step only')
  await expect(page.locator('body')).not.toContainText(SENTINEL_SECRET)
})

test('keyboard: compare, attach and filter controls work without a pointer', async ({ page }) => {
  const panel = await openComparison(page)

  const button = panel.getByTestId('trajectory-compare-btn')
  await button.focus()
  await page.keyboard.press('Enter')
  await expect(panel.getByTestId('trajectory-result')).toBeVisible()

  const errorsOnly = panel.getByLabel('Errors only')
  await errorsOnly.focus()
  await page.keyboard.press('Space')
  await expect(errorsOnly).toBeChecked()
  await page.keyboard.press('Space')
  await expect(errorsOnly).not.toBeChecked()

  const copy = panel.getByRole('button', { name: 'Copy link' })
  await copy.focus()
  await expect(copy).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(panel).toContainText('Link copied.')

  const fileInput = panel
    .getByRole('region', { name: 'Attach trace to left attempt' })
    .getByLabel('Trace file')
  await fileInput.focus()
  await expect(fileInput).toBeFocused()
})

test.describe('narrow layout', () => {
  test.use({ viewport: { width: 390, height: 844 } })

  test('the comparison stacks without horizontal scrolling', async ({ page }) => {
    const panel = await openComparison(page)
    await compare(panel)

    const left = await panel.getByTestId(`trajectory-attempt-${NATIVE_RUN}`).boundingBox()
    const right = await panel.getByTestId(`trajectory-attempt-${UPDRAFT_RUN}`).boundingBox()
    expect(left && right).toBeTruthy()
    // One column: the second attempt sits below the first, not beside it.
    expect(right!.y).toBeGreaterThan(left!.y)
    expect(Math.abs(right!.x - left!.x)).toBeLessThan(2)
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth
    )
    expect(overflow).toBeLessThanOrEqual(1)
  })
})

test('a restricted attempt is refused without naming it', async ({ page }) => {
  const panel = await openComparison(page, {
    status: 403,
    contentType: 'application/json',
    body: JSON.stringify({
      error: { code: 'trajectory_restricted', message: 'The right attempt is not available to you' }
    })
  })
  await panel.getByTestId('trajectory-compare-btn').click()

  await expect(panel.getByTestId('trajectory-error')).toHaveText(
    'The right attempt is not available to you'
  )
  await expect(panel.getByTestId('trajectory-result')).toHaveCount(0)
  await expect(panel).not.toContainText(UPDRAFT_RUN)
})
