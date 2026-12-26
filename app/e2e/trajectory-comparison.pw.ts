import { execFileSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { expect, test, type Locator, type Page } from '@playwright/test'
import { E2E_DB_PATH } from './env'

/**
 * Trajectory comparison end to end (#127), on synthetic evidence only.
 *
 * Native journeys run for real: two runs with recorded transcripts are written
 * to the server's own history, then compared and analyzed by the server. The
 * fake-model stack has no agent-job table and no signed-in viewer, so the
 * comparison of two Updraft jobs and the access refusal are answered here in
 * its place; their analysis (traces, lanes, metrics) is still the server's.
 */

const MODEL = 'fake.trajectory'
const JOB_A = 'prod#synthetic-job'
const JOB_B = 'prod#synthetic-job-2'

interface Trace {
  attempt: Record<string, unknown>
}

interface Seed {
  runs: [string, string]
  scenario: {
    sentinel_secret: string
    updraft_attempt: { identity: Record<string, unknown> }
    left_trace: Trace
    right_trace: Trace
  }
}

const SEED = `
import json
from nimbus.agentjobs.trajectory_verification import synthetic_scenario
from nimbus.config import Settings
from nimbus.store.repo import get_history_repo

repo = get_history_repo(Settings(_env_file=None))
scenario = synthetic_scenario()
runs = []
for _ in range(2):
    run = repo.create_run(
        model_id="${MODEL}",
        system_prompt="Synthetic system prompt.",
        user_prompt="Synthetic task: fix the example.",
        config={"provider": "bedrock"},
        status="running",
    )
    repo.update_run(
        run.id,
        output="Done.",
        tool_transcript=[
            {"tool_use_id": s["source_id"], "name": s["name"], "input": s["input"],
             "output": s["output"], "duration_ms": s["duration_ms"], "error": s["error"]}
            for s in scenario["native_attempt"]["steps"]
        ],
        metrics={"input_tokens": 400, "output_tokens": 80},
        status="completed",
    )
    runs.append(run.id)
print(json.dumps({"runs": runs, "scenario": scenario}))
`

let seed: Seed

test.beforeAll(() => {
  const out = execFileSync('uv', ['run', 'python', '-c', SEED], {
    cwd: fileURLToPath(new URL('../../server', import.meta.url)),
    env: { ...process.env, NIMBUS_DB_PATH: E2E_DB_PATH },
    encoding: 'utf8'
  })
  seed = JSON.parse(out) as Seed
})

/** A synthetic trace as a file, naming the attempt it is attached to. */
function traceFile(trace: Trace, attemptId: string, name = 'trace.json') {
  return {
    name,
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify({ ...trace, attempt: { job_id: attemptId } }))
  }
}

const panel = (page: Page) => page.getByRole('region', { name: 'Compare attempts' })
const region = (page: Page, name: string) => panel(page).getByRole('region', { name })
const attachTo = (page: Page, side: 'left' | 'right') =>
  region(page, `Attach trace to ${side} attempt`)
const metric = (page: Page, name: string): Locator =>
  panel(page).getByTestId(`trajectory-metric-${name}`).getByRole('cell')

/** History with the two seeded runs ticked, which opens the comparison. */
async function openPanel(page: Page) {
  await page.goto('/#/history')
  await page.getByTestId('history-filter-model').fill(MODEL)
  for (const id of seed.runs) await page.getByLabel(`Compare run ${id}`).check()
  await expect(panel(page)).toBeVisible()
}

async function compareRuns(page: Page) {
  await openPanel(page)
  await panel(page).getByTestId('trajectory-compare-btn').click()
  await expect(region(page, 'Timeline lanes')).toBeVisible()
}

async function attachBoth(page: Page, ids: [string, string]) {
  await attachTo(page, 'left')
    .getByLabel('Trace file')
    .setInputFiles(traceFile(seed.scenario.left_trace, ids[0], 'left.json'))
  await expect(attachTo(page, 'left')).toContainText('left.json: 4 events, user-supplied')
  await attachTo(page, 'right')
    .getByLabel('Trace file')
    .setInputFiles(traceFile(seed.scenario.right_trace, ids[1], 'right.json'))
  await expect(attachTo(page, 'right')).toContainText('right.json: 3 events, user-supplied')
}

async function exportText(page: Page, button: 'Export JSON' | 'Export HTML') {
  const download = page.waitForEvent('download')
  await panel(page).getByRole('button', { name: button }).click()
  return readFileSync(await (await download).path(), 'utf8')
}

test('native transcripts: attach, diverge, recover, filter, swap, link and export', async ({
  page
}) => {
  await compareRuns(page)
  await expect(panel(page).getByTestId('trajectory-conclusion')).toContainText('detailed')
  // Recorded calls alone already support action metrics.
  await expect(metric(page, 'tool_calls').nth(1)).toHaveText('4')

  await attachBoth(page, seed.runs)
  const lanes = region(page, 'Timeline lanes')
  const detail = panel(page).getByTestId('trajectory-event-detail')

  await lanes.getByRole('button', { name: 'Jump to first divergence' }).click()
  await expect(detail).toContainText('No comparable right event')
  await expect(detail).toContainText('Left: test · tests/test_example.py · failed')

  await lanes.getByRole('button', { name: 'Next retry' }).click()
  await expect(detail).toContainText('Left: test · tests/test_example.py · success')
  await expect(metric(page, 'recovered_errors').nth(1)).toHaveText('1')
  await expect(metric(page, 'recovered_errors').nth(2)).toHaveText('0')

  const tools = region(page, 'Filter share and export')
  const counts = panel(page).getByTestId('trajectory-counts')
  await tools.getByLabel('Errors only').check()
  await tools.getByRole('button', { name: 'Apply filter' }).click()
  await expect(counts).toHaveText('Showing 1 of 4 left events and 0 of 3 right events.')
  await tools.getByRole('button', { name: 'Reset filter' }).click()
  await expect(counts).toHaveText('Showing 4 of 4 left events and 3 of 3 right events.')

  await tools.getByRole('button', { name: 'Swap sides' }).click()
  await expect(counts).toHaveText('Showing 3 of 3 left events and 4 of 4 right events.')
  await expect(panel(page).getByTestId('trajectory-left-id')).toHaveValue(seed.runs[1])
  await expect(metric(page, 'recovered_errors').nth(2)).toHaveText('1')

  const secret = seed.scenario.sentinel_secret
  await expect(page.locator('body')).not.toContainText(secret)
  const json = await exportText(page, 'Export JSON')
  expect(json).toContain('user_supplied_evidence')
  expect(json).not.toContain(secret)
  const html = await exportText(page, 'Export HTML')
  expect(html).toContain('<h1>Trajectory comparison</h1>')
  expect(html).not.toContain(secret)
  expect(html).not.toMatch(/https?:\/\//)

  await tools.getByRole('button', { name: 'Copy link' }).click()
  const link = await tools.getByLabel('Link to the stored attempts').inputValue()
  await expect(tools).toContainText('Attached traces are not in the link')
  expect(link).not.toContain('test_example')
  await page.goto('about:blank')
  await page.goto(link)
  await expect(panel(page).getByTestId('trajectory-left-id')).toHaveValue(seed.runs[1])
  await expect(panel(page).getByTestId('trajectory-right-id')).toHaveValue(seed.runs[0])
})

test('summary-only Updraft jobs: unknown is not zero until a trace is attached', async ({
  page
}) => {
  const job = seed.scenario.updraft_attempt
  await page.route(/\/agent-jobs\/trajectory-compare\?.*left_source=job/, route =>
    route.fulfill({
      headers: { 'access-control-allow-origin': '*' },
      json: {
        attempts: [
          job,
          { ...job, identity: { ...job.identity, attempt_id: JOB_B, arm: 'synthetic-other' } }
        ],
        flags: [],
        paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] }
      }
    })
  )
  await openPanel(page)
  for (const [side, id] of [
    ['left', JOB_A],
    ['right', JOB_B]
  ]) {
    await panel(page).getByTestId(`trajectory-${side}-source`).selectOption('job')
    await panel(page).getByTestId(`trajectory-${side}-id`).fill(id)
  }
  await panel(page).getByTestId('trajectory-compare-btn').click()

  const lanes = region(page, 'Timeline lanes')
  await expect(panel(page).getByTestId('trajectory-conclusion')).toContainText('outcome only')
  await expect(panel(page).getByText('step summary', { exact: true })).toHaveCount(2)
  await expect(lanes).toContainText('no action sequence is inferred')
  await expect(lanes.getByRole('button', { name: 'Jump to first divergence' })).toBeDisabled()
  await expect(metric(page, 'tool_errors').nth(1)).toHaveText('unavailable')
  await expect(metric(page, 'tool_errors').nth(2)).toHaveText('unavailable')

  await attachTo(page, 'right')
    .getByLabel('Trace file')
    .setInputFiles(traceFile(seed.scenario.right_trace, JOB_B))
  await expect(metric(page, 'tool_errors').nth(2)).toHaveText('0')
  await expect(metric(page, 'tool_errors').nth(1)).toHaveText('unavailable')
  await expect(metric(page, 'tool_errors').nth(3)).toHaveText('unavailable')
})

test('an invalid attachment is refused and the earlier one kept', async ({ page }) => {
  await compareRuns(page)
  await attachBoth(page, seed.runs)
  const left = attachTo(page, 'left')
  const input = left.getByLabel('Replace trace file')

  await input.setInputFiles({
    name: 'broken.json',
    mimeType: 'application/json',
    buffer: Buffer.from('not json')
  })
  await expect(left.getByRole('alert')).toContainText('malformed_json')
  await input.setInputFiles(traceFile(seed.scenario.left_trace, 'another-attempt'))
  await expect(left.getByRole('alert')).toContainText('identity_mismatch')
  await expect(left).toContainText('left.json: 4 events')

  await left.getByRole('button', { name: 'Remove' }).click()
  await expect(left).not.toContainText('left.json')
  await expect(attachTo(page, 'right')).toContainText('right.json')
})

test('keyboard controls work and the lanes stack on a narrow screen', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await compareRuns(page)
  await attachBoth(page, seed.runs)

  const lanes = region(page, 'Timeline lanes')
  const detail = panel(page).getByTestId('trajectory-event-detail')
  await lanes.getByRole('button', { name: 'Jump to first divergence' }).press('Enter')
  await expect(detail).toContainText('No comparable right event')
  // The jump moves focus to the row, so the next Tab is its other side.
  await expect(lanes.locator(':focus')).toHaveAccessibleName(/^Event detail row 2, left/)
  await page.keyboard.press('Tab')
  await page.keyboard.press('Tab')
  await expect(lanes.locator(':focus')).toHaveAccessibleName(/^Event detail row 3, left/)
  await page.keyboard.press('Enter')
  await expect(detail).toContainText('Same normalized type and target')

  await lanes.getByLabel('Independent scrolling').press('Space')
  await expect(lanes.getByLabel('Independent scrolling')).toBeChecked()
  await lanes.getByLabel('Independent scrolling').press('Space')

  const left = await lanes.getByTestId('trajectory-left-event').first().boundingBox()
  const right = await lanes.getByTestId('trajectory-right-event').first().boundingBox()
  expect(right!.y).toBeGreaterThan(left!.y)
  expect(await panel(page).evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
})

test('an attempt the viewer may not see is refused without its details', async ({ page }) => {
  await page.route(/\/agent-jobs\/trajectory-compare\?/, route =>
    route.fulfill({
      status: 403,
      headers: { 'access-control-allow-origin': '*' },
      json: {
        error: {
          code: 'trajectory_restricted',
          message: 'The left attempt is not available to you'
        }
      }
    })
  )
  await openPanel(page)
  await panel(page).getByTestId('trajectory-compare-btn').click()
  await expect(panel(page).getByTestId('trajectory-error')).toContainText(
    'The left attempt is not available to you'
  )
  await expect(panel(page).getByTestId('trajectory-result')).toHaveCount(0)
})
