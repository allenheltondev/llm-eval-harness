import { expect, test } from '@playwright/test'
import { readFile } from 'node:fs/promises'
import { gotoTab } from './helpers'

/**
 * Optimizer workflow verification (#121), against the local fake-model stack
 * only — the fixture is deterministic and built in process on the server, so
 * no live provider is ever called. The expected totals and case ids below are
 * the disclosed constants, asserted independently of the implementation.
 *
 * The panel lives on the Evals tab and loads on a button click (like the
 * Optimize panel), so each test drives it explicitly.
 */

const EXPORT_KIND = 'nimbus-optimizer-workflow-export'

async function runVerification(page: import('@playwright/test').Page) {
  await page.goto('/')
  await gotoTab(page, 'Evals')
  await page.getByTestId('optimize-workflow-load').click()
  await expect(page.getByTestId('optimize-workflow-result')).toBeVisible({ timeout: 20000 })
}

test('verifies selection, constraints, curve and missed cases against the fixture', async ({
  page
}) => {
  await runVerification(page)

  // Selection and totals — the disclosed constants.
  await expect(page.getByTestId('optimize-workflow-selected-ids')).toHaveText(
    'alpha, flaky, protected'
  )
  await expect(page.getByTestId('optimize-workflow-training-regressions')).toHaveText('2')
  await expect(page.getByTestId('optimize-workflow-heldout-regressions')).toHaveText('1')
  await expect(page.getByTestId('optimize-workflow-heldout-detected')).toHaveText('0 / 1')
  await expect(page.getByTestId('optimize-workflow-full-suite-cases')).toHaveText('5')

  // All seven checks pass on the disclosed fixture.
  for (const key of [
    'totals_match_expected',
    'redundant_pair_present',
    'flaky_present',
    'protected_tag_present',
    'holdout_unique_present',
    'constraints_feasible',
    'no_live_providers'
  ]) {
    await expect(page.getByTestId(`optimize-workflow-check-${key}`)).toContainText('Pass')
  }

  // Constraints, the infeasible example and the missing-data state.
  await expect(page.getByTestId('optimize-workflow-constraints')).toContainText('Budget 3')
  await expect(page.getByTestId('optimize-workflow-constraints')).toContainText('protected')
  await expect(page.getByTestId('optimize-workflow-constraints')).toContainText('critical')
  await expect(page.getByTestId('optimize-workflow-infeasible')).toContainText('pins_exceed_max_cases')
  await expect(page.getByTestId('optimize-workflow-infeasible')).toContainText('infeasible')
  await expect(page.getByTestId('optimize-workflow-missing-data')).toContainText('alpha')
  await expect(page.getByTestId('optimize-workflow-missing-data')).toContainText('unknown_cost')

  // The curve: one row per budget 0..5, with the disclosed selections.
  const curve = page.getByTestId('optimize-workflow-curve')
  await expect(curve).toBeVisible()
  await expect(page.getByTestId('optimize-workflow-curve-row-0')).toContainText('protected')
  await expect(page.getByTestId('optimize-workflow-curve-row-0')).toContainText('no')
  await expect(page.getByTestId('optimize-workflow-curve-row-1')).toContainText('protected')
  await expect(page.getByTestId('optimize-workflow-curve-row-2')).toContainText('alpha, protected')
  await expect(page.getByTestId('optimize-workflow-curve-row-3')).toContainText(
    'alpha, flaky, protected'
  )
  await expect(page.getByTestId('optimize-workflow-curve-row-3')).toContainText('2 / 2')
  // Budgets 4 and 5 do not pad the selection past the point of zero gain.
  await expect(page.getByTestId('optimize-workflow-curve-row-4')).toContainText(
    'alpha, flaky, protected'
  )
  await expect(page.getByTestId('optimize-workflow-curve-row-5')).toContainText(
    'alpha, flaky, protected'
  )

  // Missed-case inspection: the holdout-only regression and the case that catches it.
  await expect(page.getByTestId('optimize-workflow-missed-training')).toContainText('none')
  await expect(page.getByTestId('optimize-workflow-missed-heldout')).toContainText('hold-1')
  await expect(page.getByTestId('optimize-workflow-missed-cases')).toContainText('holdout-unique')
})

test('downloads the selection export and reopens it without drift', async ({ page }) => {
  await runVerification(page)

  // Download the export and check the file that lands on disk.
  const [download] = await Promise.all([
    page.waitForEvent('download'),
    page.getByTestId('optimize-workflow-download').click()
  ])
  expect(download.suggestedFilename()).toBe('optimize-workflow-export.json')
  const path = await download.path()
  const exported = JSON.parse(await readFile(path, 'utf8'))
  expect(exported.kind).toBe(EXPORT_KIND)
  expect(exported.version).toBe(1)
  expect(exported.selected_ids).toEqual(['alpha', 'flaky', 'protected'])
  expect(exported.split_at).toBe('2026-12-05T00:00:00+00:00')
  expect(exported.constraints).toEqual({
    max_cases: 3,
    pinned_ids: ['protected'],
    required_tags: ['critical']
  })
  expect(exported.totals.training_regressions).toBe(2)
  expect(exported.totals.heldout_missed).toBe(1)

  // The reopen box is prefilled with the current export; reopening it is clean.
  await expect(page.getByTestId('optimize-workflow-reopen-input')).toHaveValue(
    JSON.stringify(exported, null, 2)
  )
  await page.getByTestId('optimize-workflow-reopen-btn').click()
  await expect(page.getByTestId('optimize-workflow-reopen-stale')).toContainText('Not stale')
  await expect(page.getByTestId('optimize-workflow-reopen-refreshed')).toContainText(
    'alpha, flaky, protected'
  )
})

test('reopening a drifted export reports staleness and the refreshed selection', async ({
  page
}) => {
  await runVerification(page)

  // Drift the export: a selected case that no longer exists, and a changed selection.
  const drifted = {
    kind: EXPORT_KIND,
    version: 1,
    selected_ids: ['alpha', 'ghost'],
    constraints: { max_cases: 3, pinned_ids: ['protected'], required_tags: ['critical'] },
    split_at: '2026-12-05T00:00:00+00:00',
    totals: {
      selected_ids: ['alpha', 'ghost'],
      training_regressions: 2,
      heldout_regressions: 1,
      heldout_detected: 0,
      heldout_missed: 1,
      full_suite_cases: 5
    }
  }
  await page.getByTestId('optimize-workflow-reopen-input').fill(JSON.stringify(drifted, null, 2))
  await page.getByTestId('optimize-workflow-reopen-btn').click()

  // Stale, with the reason codes in order and the refreshed selection offered.
  await expect(page.getByTestId('optimize-workflow-reopen-stale')).toContainText('Stale')
  await expect(page.getByTestId('optimize-workflow-reopen-stale')).toContainText('missing_cases')
  await expect(page.getByTestId('optimize-workflow-reopen-stale')).toContainText(
    'lost_required_tags'
  )
  await expect(page.getByTestId('optimize-workflow-reopen-stale')).toContainText(
    'selection_changed'
  )
  await expect(page.getByTestId('optimize-workflow-reopen-result')).toContainText('ghost')
  await expect(page.getByTestId('optimize-workflow-reopen-refreshed')).toContainText(
    'alpha, flaky, protected'
  )
})

test('reopening a malformed export shows an error, not a result', async ({ page }) => {
  await runVerification(page)

  await page
    .getByTestId('optimize-workflow-reopen-input')
    .fill(JSON.stringify({ kind: 'something-else', version: 1, selected_ids: [] }))
  await page.getByTestId('optimize-workflow-reopen-btn').click()

  await expect(page.getByTestId('optimize-workflow-reopen-error')).toBeVisible()
  await expect(page.getByTestId('optimize-workflow-reopen-result')).toHaveCount(0)
})
