import { expect, test } from '@playwright/test'
import type { Page } from '@playwright/test'
import { configureWorkbench, gotoTab } from './helpers'

/**
 * Trajectory comparison journeys (#127): native transcripts vs summary-only
 * Updraft jobs, synthetic trace attach, divergence, recovery, filter, swap,
 * export, invalid attachments, keyboard controls and narrow layouts.
 *
 * All data is synthetic. Two kinds of journey run here:
 *
 * - Against the real fake-model server: two Workbench runs compared from
 *   History. The fake model records usage but no tool transcript, so native
 *   runs normalize to `aggregate` evidence.
 * - Against a stubbed `GET /api/v1/agent-jobs/trajectory-compare`: the E2E
 *   server has no agent-job table (no live services), so no Updraft job can
 *   be stored. The stub returns the payload the comparison engine produces
 *   for the synthetic scenario in
 *   `server/nimbus/agentjobs/trajectory_verification.py` — a detailed native
 *   attempt against a step-summary Updraft job — so the panel's rendering of
 *   a native-vs-Updraft pair is exercised without a live Updraft.
 *
 * The sentinel secret appears only inside the raw trace file attached in the
 * browser; these journeys assert it is never rendered. Each journey uses its
 * own model id so its two runs stay isolated in the shared History.
 */

const SENTINEL = 's3nt1nel-4f8b2c7d9e1a'
const COMPARE_API = '**/api/v1/agent-jobs/trajectory-compare**'

/**
 * The comparison engine's output for the synthetic scenario (native detailed
 * vs Updraft step_summary, same task, native side with no starting revision).
 * Mirrors `compare_attempts` over `synthetic_scenario()`; sentinel-free, as
 * the engine's output must be.
 */
const SYNTHETIC_COMPARISON = {
  attempts: [
    {
      source: 'native_run',
      evidence_level: 'detailed',
      identity: {
        attempt_id: 'run-verify-1',
        task_id: 'case-127',
        benchmark_id: null,
        arm: 'fake.model-verify',
        trial: null,
        repository: null,
        issue: null,
        kind: null
      },
      starting_revision: null,
      task_fingerprint: '1314e294abb957e9',
      task_fingerprint_kind: 'prompt',
      outcome: {
        status: 'completed',
        outcome_class: 'success',
        verification_passed: null,
        error: null
      },
      credited_step: null,
      steps: [
        { index: 0, kind: 'tool_call', source_id: 'tu-1', name: 'read_file', credited: false, missing_fields: ['error'] },
        { index: 1, kind: 'tool_call', source_id: 'tu-2', name: 'edit_file', credited: false, missing_fields: ['output', 'error'] },
        { index: 2, kind: 'tool_call', source_id: 'tu-3', name: 'run_tests', credited: false, missing_fields: ['error'] },
        { index: 3, kind: 'tool_call', source_id: 'tu-4', name: 'lint', credited: false, missing_fields: ['output', 'error'] }
      ],
      usage: { input_tokens: 100, output_tokens: 20, cost_usd: 0.01 },
      missing_fields: ['starting_revision']
    },
    {
      source: 'updraft_job',
      evidence_level: 'step_summary',
      identity: {
        attempt_id: 'verify-stack#job-verify-1',
        task_id: 'case-127',
        benchmark_id: 'bench-verify',
        arm: 'kiro-ergo',
        trial: 1,
        repository: 'owner/repo',
        issue: 127,
        kind: 'implement'
      },
      starting_revision: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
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
        index: 0,
        source_id: 'step-impl',
        kind: 'implement',
        agent: 'coder',
        model: 'ergo',
        effort: 'high'
      },
      steps: [
        { index: 0, kind: 'implement', source_id: 'step-impl', agent: 'coder', model: 'ergo', credited: true, missing_fields: ['publication', 'review'] },
        { index: 1, kind: 'review', source_id: 'step-review', agent: 'reviewer', model: 'review-model', credited: false, missing_fields: ['effort', 'model_source', 'verification_passed', 'publication', 'review'] },
        { index: 2, kind: 'verify', source_id: 'step-verify', agent: 'verifier', model: 'ergo', credited: false, missing_fields: ['effort', 'model_source', 'verification_passed', 'publication', 'review'] }
      ],
      usage: { input_tokens: 1200, output_tokens: 300, cost_usd: 0.52 },
      missing_fields: []
    }
  ],
  flags: [
    {
      code: 'unverifiable_starting_revision',
      severity: 'unverifiable',
      message: 'A starting revision is missing, so the attempts may not have started from the same code.'
    },
    {
      code: 'mixed_evidence_levels',
      severity: 'unverifiable',
      message:
        'Evidence differs (detailed vs step_summary): outcomes can be compared, step-by-step behaviour cannot.'
    }
  ],
  paired_conclusion: {
    level: 'none',
    allowed: false,
    reasons: [
      'A starting revision is missing, so the attempts may not have started from the same code.',
      'Evidence differs (detailed vs step_summary): outcomes can be compared, step-by-step behaviour cannot.'
    ]
  }
}

/** A raw trace payload as a user would attach it: valid format, with the
 * sentinel planted only in fields the validator must omit or redact
 * (`output` is not allowlisted; `token=...` inside `summary` is a
 * secret-shaped string). */
function syntheticTrace(jobId: string): Record<string, unknown> {
  return {
    format: 'nimbus.trajectory-trace',
    version: 1,
    attempt: { job_id: jobId, case_id: 'case-127' },
    events: [
      {
        id: 'e1',
        type: 'read',
        path: 'src/a.py',
        status: 'success',
        timestamp: '2026-01-01T00:00:00Z',
        duration_ms: 12,
        summary: 'Read the module',
        output: `file contents echoing ${SENTINEL}`
      },
      {
        id: 'e2',
        type: 'test',
        target: 'tests/test_a.py',
        status: 'failed',
        timestamp: '2026-01-01T00:00:09Z',
        duration_ms: 400,
        summary: `Tests failed with token=${SENTINEL}`
      },
      {
        id: 'e3',
        type: 'test',
        target: 'tests/test_a.py',
        status: 'success',
        timestamp: '2026-01-01T00:00:20Z',
        duration_ms: 350,
        summary: 'Retried; tests passed'
      }
    ]
  }
}

/** Runs one prompt against the fake model and waits for its canned reply. */
async function createRun(page: Page, modelId: string, prompt: string): Promise<void> {
  await gotoTab(page, 'Workbench')
  await configureWorkbench(page, { modelId, userPrompt: prompt })
  await page.getByRole('button', { name: 'Run' }).click()
  // The canned reply echoes the prompt length, so this text can only appear
  // once this run — not an earlier one — has finished.
  await expect(page.getByTestId('output-text')).toContainText(
    `echoing ${prompt.length} prompt characters`,
    { timeout: 15000 }
  )
  await expect(page.getByTestId('run-status-badge')).toHaveText('Completed', { timeout: 15000 })
}

/** Creates two runs under `modelId` and opens the compare panel from History
 * with both ticked, so the panel's side pickers are prefilled with the two
 * run ids. */
async function openComparePanel(page: Page, modelId: string): Promise<void> {
  await page.goto('/')
  await createRun(page, modelId, 'First synthetic prompt for the trajectory comparison.')
  await createRun(page, modelId, 'Second synthetic prompt, longer than the first one.')

  await gotoTab(page, 'History')
  await page.getByTestId('history-filter-model').fill(modelId)
  const rows = page.getByTestId('history-row').filter({ hasText: modelId })
  await expect(rows).toHaveCount(2, { timeout: 10000 })
  const checkboxes = rows.getByTestId('history-compare-checkbox')
  await checkboxes.nth(0).check()
  await checkboxes.nth(1).check()

  await expect(page.getByRole('heading', { name: 'Compare attempts' })).toBeVisible()
}

/** Stubs the compare endpoint with the synthetic native-vs-Updraft payload. */
async function stubCompareApi(page: Page): Promise<void> {
  await page.route(COMPARE_API, route =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      // The app calls the API cross-origin from :3000 to :8000.
      headers: { 'access-control-allow-origin': '*' },
      body: JSON.stringify(SYNTHETIC_COMPARISON)
    })
  )
}

test('two native runs compare side by side from History', async ({ page }) => {
  const modelId = 'fake.model-v1-trajectory-native'
  await openComparePanel(page, modelId)

  // The pickers come prefilled with the two ticked run ids.
  await expect(page.getByTestId('trajectory-left-id')).not.toHaveValue('')
  await expect(page.getByTestId('trajectory-right-id')).not.toHaveValue('')

  // Keyboard controls: reach the Compare button by keyboard and activate it
  // with Enter rather than clicking.
  const compareButton = page.getByTestId('trajectory-compare-btn')
  await compareButton.focus()
  await page.keyboard.press('Enter')

  const result = page.getByTestId('trajectory-result')
  await expect(result).toBeVisible({ timeout: 10000 })

  // Both attempts render with their outcome; the fake model records usage but
  // no tool transcript, so both sides are aggregate evidence.
  const attempts = page.getByTestId(/^trajectory-attempt-/)
  await expect(attempts).toHaveCount(2)
  for (const attempt of await attempts.all()) {
    await expect(attempt).toContainText('success')
    await expect(attempt).toContainText('aggregate')
  }

  // The two runs were given different prompts, so their task fingerprints
  // differ and no paired conclusion is offered.
  await expect(page.getByTestId('trajectory-conclusion')).toContainText(
    'No paired conclusion is supported for this pair.'
  )
  await expect(result).toContainText('The attempts are not of the same task.')
})

test('native detailed transcript vs summary-only Updraft job', async ({ page }) => {
  await openComparePanel(page, 'fake.model-v1-trajectory-updraft')
  await stubCompareApi(page)

  // Pick the Updraft job source on the right side, as a user would.
  await page.getByTestId('trajectory-right-source').selectOption('job')
  await page.getByTestId('trajectory-right-id').fill('verify-stack#job-verify-1')
  await page.getByTestId('trajectory-compare-btn').click()

  const result = page.getByTestId('trajectory-result')
  await expect(result).toBeVisible({ timeout: 10000 })

  // Left: a native run with a detailed tool transcript. Right: an Updraft job
  // with only a step summary, its credited step marked.
  const left = page.getByTestId('trajectory-attempt-run-verify-1')
  await expect(left).toContainText('detailed')
  await expect(left).toContainText('read_file')
  const right = page.getByTestId('trajectory-attempt-verify-stack#job-verify-1')
  await expect(right).toContainText('step summary')
  await expect(right).toContainText('credited')
  await expect(right).toContainText('implement')

  // Mixed evidence is flagged and no step-by-step conclusion is offered.
  await expect(result).toContainText('Evidence differs (detailed vs step_summary)')
  await expect(result).toContainText('A starting revision is missing')
  await expect(page.getByTestId('trajectory-conclusion')).toContainText(
    'No paired conclusion is supported for this pair.'
  )

  // The sentinel never appears: the engine's output is redacted.
  await expect(page.locator('body')).not.toContainText(SENTINEL)
})

test('attach a synthetic trace, reject an invalid attachment, never render the sentinel', async ({
  page
}) => {
  await openComparePanel(page, 'fake.model-v1-trajectory-attach')
  await stubCompareApi(page)
  await page.getByTestId('trajectory-compare-btn').click()
  await expect(page.getByTestId('trajectory-result')).toBeVisible({ timeout: 10000 })

  const attach = page.locator('section[aria-label="Attach trace to left attempt"]')
  await expect(attach).toContainText('User-supplied evidence')
  const fileInput = attach.locator('input[type="file"]').first()

  // Invalid attachment: not a .json file, refused with an alert.
  await fileInput.setInputFiles({
    name: 'notes.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('not a trace')
  })
  await expect(attach.getByRole('alert')).toContainText('Choose a .json trace file.')

  // Valid synthetic trace: previewed by name, labelled user-supplied, and the
  // alert clears. The raw payload carries the sentinel in fields the
  // validator omits or redacts; the UI must never render it.
  await fileInput.setInputFiles({
    name: 'synthetic-left-trace.json',
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(syntheticTrace('run-verify-1')))
  })
  await expect(attach.getByRole('alert')).toHaveCount(0)
  await expect(attach).toContainText('synthetic-left-trace.json')
  await expect(attach).toContainText('preview validated events before comparing')
  await expect(page.locator('body')).not.toContainText(SENTINEL)

  // Removing the attachment clears the preview.
  await attach.getByRole('button', { name: 'Remove' }).click()
  await expect(attach).not.toContainText('synthetic-left-trace.json')
  await expect(page.locator('body')).not.toContainText(SENTINEL)
})

test('filter, swap, export and copy-link controls', async ({ page }) => {
  await openComparePanel(page, 'fake.model-v1-trajectory-filter')
  await stubCompareApi(page)
  await page.getByTestId('trajectory-compare-btn').click()
  await expect(page.getByTestId('trajectory-result')).toBeVisible({ timeout: 10000 })

  const controls = page.locator('section[aria-label="Filter share and export"]')
  await expect(controls).toBeVisible()

  // Filter inputs and the errors-only toggle.
  await controls.getByLabel('Filter by action type').fill('test')
  await controls.getByLabel('Filter by file').fill('src/a.py')
  const errorsOnly = controls.getByRole('checkbox', { name: 'Errors only' })
  await errorsOnly.check()
  await expect(errorsOnly).toBeChecked()
  await errorsOnly.uncheck()

  // Swap and export controls are present and operable.
  for (const name of ['Reset filter', 'Swap sides', 'Export JSON', 'Export HTML']) {
    const button = controls.getByRole('button', { name })
    await expect(button).toBeEnabled()
    await button.click()
  }

  // Copy link says local attachments need reattachment.
  await controls.getByRole('button', { name: 'Copy link' }).click()
  await expect(controls).toContainText('Link copied. Local attachments need reattachment.')

  await expect(page.locator('body')).not.toContainText(SENTINEL)
})

test('timeline lanes: divergence and recovery controls, keyboard, narrow layout', async ({
  page
}) => {
  await openComparePanel(page, 'fake.model-v1-trajectory-lanes')
  await stubCompareApi(page)
  await page.getByTestId('trajectory-compare-btn').click()
  await expect(page.getByTestId('trajectory-result')).toBeVisible({ timeout: 10000 })

  const lanes = page.locator('section[aria-label="Timeline lanes"]')
  await expect(lanes).toBeVisible()

  // Divergence jump control renders. The prepared UI renders the lanes
  // without rows (aligned rows come from the #125 engine, whose divergence
  // and recovery counts are verified in
  // server/nimbus/agentjobs/trajectory_verification.py), so with no divergence
  // to jump to the control is disabled rather than misleading.
  await expect(lanes.getByRole('button', { name: 'Jump to first divergence' })).toBeDisabled()
  await expect(lanes).toContainText('Keyboard: tab to an event and press Enter for detail.')

  // Keyboard controls: toggle independent scrolling from the keyboard.
  const independent = lanes.getByRole('checkbox', { name: 'Independent scrolling' })
  await independent.focus()
  await page.keyboard.press('Space')
  await expect(independent).toBeChecked()

  // The metrics table renders beside the lanes; a missing value reads as
  // unavailable, never as zero.
  const metrics = page.locator('section[aria-label="Metric comparison"]')
  await expect(metrics).toBeVisible()
  await expect(metrics).toContainText('unavailable')

  // Narrow layout: below the md breakpoint the two side pickers stack
  // instead of sitting side by side.
  await page.setViewportSize({ width: 480, height: 900 })
  const leftBox = await page.getByTestId('trajectory-left-source').boundingBox()
  const rightBox = await page.getByTestId('trajectory-right-source').boundingBox()
  expect(leftBox).not.toBeNull()
  expect(rightBox).not.toBeNull()
  // Same column, left above right: the grid collapsed to one column.
  expect(Math.abs(leftBox!.x - rightBox!.x)).toBeLessThan(2)
  expect(leftBox!.y).toBeLessThan(rightBox!.y)

  await page.setViewportSize({ width: 1280, height: 720 })
  await expect(page.locator('body')).not.toContainText(SENTINEL)
})
