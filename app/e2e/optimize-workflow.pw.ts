import { expect, test } from '@playwright/test'
import { gotoTab } from './helpers'

/**
 * Optimizer workflow (#121): the deterministic fixture exercised end to end in
 * the browser — selection, constraints (including the infeasible example),
 * the detection curve, missed-case inspection, download, reopen and refresh.
 *
 * All expected totals and case ids below are the issue's disclosed constants,
 * asserted independently of the implementation. The fixture is pure and
 * deterministic: no live providers, localhost only.
 *
 * Named .pw.ts (not .spec.ts) per this repo convention: the Playwright config
 * matches .pw.ts files, and the Vitest default glob would otherwise sweep up
 * a .spec.ts file and fail it (no DOM, no Playwright runtime).
 */

test('optimizer workflow: selection, constraints, curve, missed cases, download, reopen', async ({
  page
}) => {
  await page.goto('/')
  await gotoTab(page, 'Evals')

  const panel = page.getByTestId('optimize-workflow')
  await expect(panel).toBeVisible({ timeout: 20000 })

  // --- Fixture checks: all seven disclosed checks pass ---
  const checks = page.getByTestId('optimize-workflow-checks')
  await expect(checks).toBeVisible()
  for (const name of [
    'totals_match_expected',
    'redundant_pair_present',
    'flaky_present',
    'protected_tag_present',
    'holdout_unique_present',
    'constraints_feasible',
    'no_live_providers'
  ]) {
    await expect(page.getByTestId(`optimize-workflow-check-${name}`)).toContainText('PASS')
  }

  // --- Totals: the disclosed constants ---
  await expect(page.getByTestId('optimize-workflow-selected-ids')).toHaveText(
    'alpha, flaky, protected'
  )
  await expect(page.getByTestId('optimize-workflow-training-regressions')).toHaveText('2')
  await expect(page.getByTestId('optimize-workflow-heldout-regressions')).toHaveText('1')
  await expect(page.getByTestId('optimize-workflow-heldout-detected')).toHaveText('0')
  await expect(page.getByTestId('optimize-workflow-heldout-missed')).toHaveText('1')
  await expect(page.getByTestId('optimize-workflow-full-suite-cases')).toHaveText('5')

  // --- Constraints: max_cases 3, pinned [protected], required tags [critical] ---
  const constraints = page.getByTestId('optimize-workflow-constraints')
  await expect(constraints).toContainText('max_cases 3')
  await expect(constraints).toContainText('protected')
  await expect(constraints).toContainText('critical')

  // --- Infeasible example: max_cases 0 with 1 pin ---
  const infeasible = page.getByTestId('optimize-workflow-infeasible')
  await expect(infeasible).toContainText('max_cases 0')
  await expect(infeasible).toContainText('pins_exceed_max_cases')

  // --- Missing-data example: unknown cost is null, never free ---
  const missingData = page.getByTestId('optimize-workflow-missing-data')
  await expect(missingData).toContainText('alpha')
  await expect(missingData).toContainText('unknown_cost')

  // --- Curve: the disclosed table, one row per budget 0..5 ---
  const curve = page.getByTestId('optimize-workflow-curve')
  await expect(curve).toBeVisible()

  // Budget 0: pins exceed the budget -> infeasible, nothing detected.
  const row0 = page.getByTestId('optimize-workflow-curve-row-0')
  await expect(row0).toContainText('protected')
  await expect(row0).toContainText('no')
  await expect(row0).toContainText('0/2')

  // Budget 1: pins fit -> feasible, still nothing detected.
  const row1 = page.getByTestId('optimize-workflow-curve-row-1')
  await expect(row1).toContainText('protected')
  await expect(row1).toContainText('yes')
  await expect(row1).toContainText('0/2')

  // Budget 2: alpha joins (smallest id among equal gain) -> 1/2 training.
  const row2 = page.getByTestId('optimize-workflow-curve-row-2')
  await expect(row2).toContainText('alpha, protected')
  await expect(row2).toContainText('1/2')

  // Budget 3: flaky joins -> 2/2 training, held-out still missed.
  const row3 = page.getByTestId('optimize-workflow-curve-row-3')
  await expect(row3).toContainText('alpha, flaky, protected')
  await expect(row3).toContainText('2/2')

  // Budgets 4 and 5: no positive-gain case remains; selection does not pad.
  for (const budget of [4, 5]) {
    const row = page.getByTestId(`optimize-workflow-curve-row-${budget}`)
    await expect(row).toContainText('alpha, flaky, protected')
    await expect(row).toContainText('2/2')
  }

  // --- Curve interaction: pick a budget and inspect the point ---
  await page.getByTestId('optimize-workflow-budget').fill('2')
  const point = page.getByTestId('optimize-workflow-curve-point')
  await expect(point).toContainText('At budget 2')
  await expect(point).toContainText('alpha, protected')
  await expect(point).toContainText('1/2')

  // --- Missed-case inspection ---
  await expect(page.getByTestId('optimize-workflow-missed-training')).toHaveText('none')
  await expect(page.getByTestId('optimize-workflow-missed-heldout')).toHaveText('hold-1')
  await expect(page.getByTestId('optimize-workflow-missed-cases')).toHaveText('holdout-unique')

  // --- Download: the export payload with the disclosed selection ---
  await page.getByTestId('optimize-workflow-download').click()
  const exportRegion = page.getByTestId('optimize-workflow-export')
  await expect(exportRegion).toBeVisible()
  await expect(exportRegion).toContainText('nimbus-optimizer-workflow-export')
  await expect(page.getByTestId('optimize-workflow-export-selected')).toHaveText(
    'alpha, flaky, protected'
  )

  // --- Reopen: a fresh download against the same fixture is current ---
  await page.getByTestId('optimize-workflow-reopen').click()
  const reopenResult = page.getByTestId('optimize-workflow-reopen-result')
  await expect(reopenResult).toBeVisible()
  await expect(page.getByTestId('optimize-workflow-reopen-stale')).toContainText('Current')
  await expect(page.getByTestId('optimize-workflow-refreshed')).toHaveText(
    'alpha, flaky, protected'
  )
})
