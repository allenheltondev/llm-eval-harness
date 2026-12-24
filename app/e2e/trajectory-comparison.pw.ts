import { expect, test, type Page } from '@playwright/test'
import { configureWorkbench, gotoTab } from './helpers'

/**
 * Trajectory comparison journeys (#127): native runs compared end to end in
 * History, user-supplied synthetic trace attach (valid and invalid), the
 * filter/share/export and timeline-lanes surfaces, a summary-only Updraft
 * side (mixed evidence), keyboard controls and the narrow layout.
 *
 * Everything runs against the fake-model stack (NIMBUS_FAKE_MODEL=1, throwaway
 * sqlite) — no live services. Model ids are unique per test so the History
 * model filter isolates exactly this test's two runs from whatever other
 * specs wrote to the shared store.
 *
 * Scope note: the panel currently renders the lanes with `rows={[]}` and the
 * metrics table with a single hardcoded outcome row, and of the
 * filter/share/export buttons only "Copy link" is wired. This spec therefore
 * asserts the behaviour that actually exists (side pickers, compare, flags,
 * conclusion, attempt views, trace attach/remove, copy-link feedback, error
 * surfacing, keyboard reachability, narrow stacking) and the presence of the
 * stub surfaces. Engine-level divergence, recovery, filter, swap and export
 * behaviour is covered by `server/tests/test_trajectory_verification.py`
 * (pytest, no live services) — see docs/trajectory-comparison.md.
 *
 * The summary-only Updraft journey stubs the compare response with
 * `page.route`: the E2E stack has no agent-job table, so a real Updraft job
 * cannot be served locally (the server answers 400 `agent_jobs_unavailable`,
 * which the second test asserts). The stub exercises the panel's rendering
 * of a mixed-evidence comparison with synthetic data only.
 */

const PROMPT = 'Fix the synthetic bug in src/app.py.'

/** A synthetic trace: sentinel secret in raw fields only, mirroring the
 * server scenario in `nimbus/agentjobs/trajectory_verification.py`. */
const SYNTHETIC_TRACE = {
  format: 'nimbus.trajectory-trace',
  version: 1,
  attempt: { job_id: 'run-synthetic-127-left', case_id: 'synthetic-case-127' },
  events: [
    {
      id: 'le-1',
      type: 'read',
      path: 'src/app.py',
      status: 'success',
      timestamp: '2026-01-01T00:00:00Z',
      duration_ms: 12,
      summary: 'Read src/app.py'
    },
    {
      id: 'le-2',
      type: 'command',
      target: 'pytest tests/test_app.py',
      status: 'failed',
      timestamp: '2026-01-01T00:00:09Z',
      duration_ms: 400,
      summary: 'Tests failed; token=sk-sentinel-127-9f4e2a',
      output: 'token=sk-sentinel-127-9f4e2a'
    }
  ]
}

/** A mixed-evidence comparison (native detailed vs Updraft step summary)
 * with synthetic identifiers only, served by the stubbed route. */
const MIXED_COMPARISON = {
  attempts: [
    {
      source: 'native_run',
      evidence_level: 'detailed',
      identity: {
        attempt_id: 'run-synthetic-127-left',
        task_id: 'synthetic-case-127',
        benchmark_id: null,
        arm: 'synthetic-model-a',
        trial: null,
        repository: null,
        issue: null,
        kind: null
      },
      starting_revision: null,
      task_fingerprint: 'abc123',
      task_fingerprint_kind: 'prompt',
      outcome: {
        status: 'completed',
        outcome_class: 'success',
        verification_passed: null,
        error: null
      },
      credited_step: null,
      steps: [
        {
          index: 0,
          kind: 'tool_call',
          source_id: 'call-1',
          name: 'read_file',
          credited: false,
          missing_fields: []
        }
      ],
      usage: { input_tokens: 120 },
      missing_fields: ['starting_revision']
    },
    {
      source: 'updraft_job',
      evidence_level: 'step_summary',
      identity: {
        attempt_id: 'dev#job-127',
        task_id: 'synthetic-case-127',
        benchmark_id: 'synthetic-bench',
        arm: 'synthetic-arm',
        trial: 1,
        repository: 'synthetic-owner/synthetic-repo',
        issue: 127,
        kind: 'implement'
      },
      starting_revision: 'a'.repeat(40),
      task_fingerprint: '0123456789abcdef',
      task_fingerprint_kind: 'issue',
      outcome: {
        status: 'finished',
        outcome: 'succeeded',
        updraft_outcome: 'succeeded',
        outcome_class: 'success',
        verification_passed: true,
        error: null
      },
      credited_step: {
        index: 1,
        source_id: 'step-impl-127',
        kind: 'implement',
        agent: 'coder',
        model: 'synthetic-model-b',
        effort: 'high'
      },
      steps: [
        {
          index: 0,
          kind: 'review',
          source_id: 'step-review-127',
          agent: 'reviewer',
          model: 'review-model',
          credited: false,
          missing_fields: ['effort']
        },
        {
          index: 1,
          kind: 'implement',
          source_id: 'step-impl-127',
          agent: 'coder',
          model: 'synthetic-model-b',
          credited: true,
          missing_fields: []
        }
      ],
      usage: { input_tokens: 1000 },
      missing_fields: []
    }
  ],
  flags: [
    {
      code: 'mixed_evidence_levels',
      severity: 'unverifiable',
      message:
        'Evidence differs (detailed vs step_summary): outcomes can be compared, step-by-step behaviour cannot.'
    },
    {
      code: 'unverifiable_starting_revision',
      severity: 'unverifiable',
      message:
        'A starting revision is missing, so the attempts may not have started from the same code.'
    }
  ],
  paired_conclusion: {
    level: 'none',
    allowed: false,
    reasons: ['Evidence differs (detailed vs step_summary): outcomes can be compared, step-by-step behaviour cannot.']
  }
}

/** Runs the same prompt twice against the fake model with a model id unique
 * to the calling test. */
async function createTwoRuns(page: Page, modelId: string): Promise<void> {
  await page.goto('/')
  for (let run = 0; run < 2; run++) {
    await configureWorkbench(page, { modelId, userPrompt: PROMPT })
    await page.getByRole('button', { name: 'Run' }).click()
    await expect(page.getByTestId('run-status-badge')).toHaveText('Completed', {
      timeout: 15000
    })
  }
}

/** Ticks this test's two runs in History and waits for the compare panel. */
async function openComparePanel(page: Page, modelId: string): Promise<void> {
  await gotoTab(page, 'History')
  await page.getByTestId('history-filter-model').fill(modelId)
  const rows = page.getByTestId('history-row')
  await expect(rows).toHaveCount(2)
  // Both runs must have finished before they are compared.
  await expect(rows.filter({ hasText: 'completed' })).toHaveCount(2)
  await rows.nth(0).getByTestId('history-compare-checkbox').check()
  await rows.nth(1).getByTestId('history-compare-checkbox').check()
  await expect(page.getByRole('region', { name: 'Compare attempts' })).toBeVisible()
}

/** Tabs forward from the compare button until the focused element's text
 * matches, then returns; fails after `maxTabs` presses. */
async function tabToButton(page: Page, text: string, maxTabs = 40): Promise<void> {
  await page.getByTestId('trajectory-compare-btn').focus()
  for (let press = 0; press < maxTabs; press++) {
    await page.keyboard.press('Tab')
    const focused = await page.evaluate(() => {
      const el = document.activeElement
      return el ? (el.textContent ?? '').trim() : ''
    })
    if (focused === text) return
  }
  throw new Error(`never tabbed to a control labelled "${text}"`)
}

test('native runs compare end to end, with trace attach and share controls', async ({
  page
}) => {
  const modelId = 'fake.model-v1-traj-127-a'
  await createTwoRuns(page, modelId)
  await openComparePanel(page, modelId)

  // The side pickers come prefilled with the two ticked run ids.
  await expect(page.getByTestId('trajectory-left-id')).not.toHaveValue('')
  await expect(page.getByTestId('trajectory-right-id')).not.toHaveValue('')

  await page.getByTestId('trajectory-compare-btn').click()

  const result = page.getByTestId('trajectory-result')
  await expect(result).toBeVisible({ timeout: 15000 })
  // Two native runs of the same prompt: the task fingerprint matches and both
  // sides are native, so a paired conclusion is offered.
  await expect(page.getByTestId('trajectory-conclusion')).toContainText(
    'Paired conclusion supported'
  )
  const attempts = page.locator('[data-testid^="trajectory-attempt-"]')
  await expect(attempts).toHaveCount(2)
  await expect(attempts.nth(0)).toContainText('Evidence')
  await expect(attempts.nth(1)).toContainText('Outcome')

  // Attach a synthetic trace to the left side: the filename shows.
  const leftAttach = page.getByRole('region', { name: 'Attach trace to left attempt' })
  await leftAttach.getByLabel('Trace file').setInputFiles({
    name: 'synthetic-trace.json',
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(SYNTHETIC_TRACE))
  })
  await expect(leftAttach).toContainText('synthetic-trace.json')

  // An invalid attachment (not .json) is refused with an alert.
  const rightAttach = page.getByRole('region', { name: 'Attach trace to right attempt' })
  await rightAttach.getByLabel('Trace file').setInputFiles({
    name: 'notes.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('not a trace')
  })
  await expect(rightAttach.getByRole('alert')).toHaveText('Choose a .json trace file.')

  // Filter, share and export surface: inputs and buttons present; only
  // "Copy link" is wired today, and it gives feedback.
  const share = page.getByRole('region', { name: 'Filter share and export' })
  await expect(share.getByLabel('Filter by action type')).toBeVisible()
  await expect(share.getByLabel('Filter by file')).toBeVisible()
  await expect(share.getByRole('checkbox', { name: 'Errors only' })).toBeVisible()
  await expect(share.getByRole('button', { name: 'Reset filter' })).toBeVisible()
  await expect(share.getByRole('button', { name: 'Swap sides' })).toBeVisible()
  await expect(share.getByRole('button', { name: 'Export JSON' })).toBeVisible()
  await expect(share.getByRole('button', { name: 'Export HTML' })).toBeVisible()
  await share.getByRole('button', { name: 'Copy link' }).click()
  await expect(share).toContainText('Link copied. Local attachments need reattachment.')

  // Timeline lanes and metrics surfaces render; with no rows wired the jump
  // button is disabled and says so via its keyboard hint.
  const lanes = page.getByRole('region', { name: 'Timeline lanes' })
  await expect(lanes.getByRole('button', { name: 'Jump to first divergence' })).toBeDisabled()
  await expect(lanes).toContainText('Keyboard: tab to an event and press Enter for detail.')
  await expect(page.getByRole('region', { name: 'Metric comparison' })).toBeVisible()
})

test('an Updraft job side is refused without a job table and the error surfaces', async ({
  page
}) => {
  const modelId = 'fake.model-v1-traj-127-b'
  await createTwoRuns(page, modelId)
  await openComparePanel(page, modelId)

  // The E2E stack has no agent-job table, so a job source is refused with
  // 400 agent_jobs_unavailable — access denial without any live service.
  await page.getByTestId('trajectory-right-source').selectOption('job')
  await page.getByTestId('trajectory-right-id').fill('dev#job-127')
  await page.getByTestId('trajectory-compare-btn').click()

  const error = page.getByTestId('trajectory-error')
  await expect(error).toBeVisible({ timeout: 15000 })
  await expect(error).toContainText(
    'Agent jobs are stored in the deployed table; this server has none configured'
  )
  await expect(page.getByTestId('trajectory-result')).toHaveCount(0)
})

test('a summary-only Updraft side renders mixed-evidence flags and no paired conclusion', async ({
  page
}) => {
  const modelId = 'fake.model-v1-traj-127-c'
  await createTwoRuns(page, modelId)
  await openComparePanel(page, modelId)

  // No local agent-job table exists, so the summary-only Updraft side is
  // served by a stubbed route carrying synthetic data only.
  await page.route('**/api/v1/agent-jobs/trajectory-compare*', route =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(MIXED_COMPARISON)
    })
  )

  await page.getByTestId('trajectory-compare-btn').click()

  const result = page.getByTestId('trajectory-result')
  await expect(result).toBeVisible({ timeout: 15000 })
  await expect(result).toContainText('Evidence differs (detailed vs step_summary)')
  await expect(page.getByTestId('trajectory-conclusion')).toContainText(
    'No paired conclusion is supported for this pair.'
  )

  // The detailed native side and the summary-only Updraft side render their
  // own evidence levels; the Updraft side shows its credited step.
  const native = page.getByTestId('trajectory-attempt-run-synthetic-127-left')
  await expect(native).toContainText('detailed')
  const updraft = page.getByTestId('trajectory-attempt-dev#job-127')
  await expect(updraft).toContainText('step summary')
  await expect(updraft).toContainText('Credited step')
  await expect(updraft).toContainText('credited')
})

test('keyboard controls reach the trace remove and copy-link buttons', async ({ page }) => {
  const modelId = 'fake.model-v1-traj-127-d'
  await createTwoRuns(page, modelId)
  await openComparePanel(page, modelId)
  await page.getByTestId('trajectory-compare-btn').click()
  await expect(page.getByTestId('trajectory-result')).toBeVisible({ timeout: 15000 })

  const leftAttach = page.getByRole('region', { name: 'Attach trace to left attempt' })
  await leftAttach.getByLabel('Trace file').setInputFiles({
    name: 'synthetic-trace.json',
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(SYNTHETIC_TRACE))
  })
  await expect(leftAttach).toContainText('synthetic-trace.json')

  // Tab from the compare button to the Remove button and activate it with
  // Enter: the attachment is cleared without a mouse.
  await tabToButton(page, 'Remove')
  await page.keyboard.press('Enter')
  await expect(leftAttach).not.toContainText('synthetic-trace.json')

  // Tab to "Copy link" and activate it with Enter: feedback appears.
  await tabToButton(page, 'Copy link')
  await page.keyboard.press('Enter')
  await expect(page.getByRole('region', { name: 'Filter share and export' })).toContainText(
    'Link copied.'
  )
})

test.describe('narrow layout', () => {
  test.use({ viewport: { width: 390, height: 844 } })

  test('the comparison works and the attempt views stack', async ({ page }) => {
    const modelId = 'fake.model-v1-traj-127-e'
    await createTwoRuns(page, modelId)

    // Below 641px the nav rail is a collapsible top bar.
    await page.getByRole('button', { name: 'Toggle navigation' }).click()
    await page
      .getByRole('navigation', { name: 'Primary navigation' })
      .getByRole('link', { name: 'History' })
      .click()

    await page.getByTestId('history-filter-model').fill(modelId)
    const rows = page.getByTestId('history-row')
    await expect(rows).toHaveCount(2)
    await rows.nth(0).getByTestId('history-compare-checkbox').check()
    await rows.nth(1).getByTestId('history-compare-checkbox').check()

    await page.getByTestId('trajectory-compare-btn').click()
    await expect(page.getByTestId('trajectory-result')).toBeVisible({ timeout: 15000 })

    // grid-cols-1 below the md breakpoint: the two attempt views stack
    // vertically at the same left edge.
    const attempts = page.locator('[data-testid^="trajectory-attempt-"]')
    await expect(attempts).toHaveCount(2)
    const first = await attempts.nth(0).boundingBox()
    const second = await attempts.nth(1).boundingBox()
    expect(first).not.toBeNull()
    expect(second).not.toBeNull()
    expect(Math.abs(first!.x - second!.x)).toBeLessThanOrEqual(2)
    expect(second!.y).toBeGreaterThan(first!.y)
  })
})
