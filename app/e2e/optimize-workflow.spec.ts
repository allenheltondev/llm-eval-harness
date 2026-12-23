import { readFileSync } from 'node:fs'
import { expect, test } from '@playwright/test'
import { gotoTab } from './helpers'

/**
 * Optimizer workflow (#121) against the local app only. Expected values are
 * the disclosed constants of the deterministic fixture, written out here
 * independently of the implementation.
 */
test('optimizer workflow: select, constrain, curve, missed, download, reopen, refresh', async ({
  page
}) => {
  await page.goto('/')
  await gotoTab(page, 'Evals')

  const region = page.getByRole('region', { name: 'Optimizer workflow' })
  await expect(region.getByText('No optimizer data loaded')).toBeVisible()
  await region.getByTestId('wf-load').click()

  // Selection and totals.
  await expect(region.getByTestId('wf-selected')).toHaveText('alpha, flaky, protected')
  await expect(region.getByTestId('wf-training-regressions')).toHaveText('2')
  await expect(region.getByTestId('wf-heldout-regressions')).toHaveText('1')
  await expect(region.getByTestId('wf-heldout-detected')).toHaveText('0')
  await expect(region.getByTestId('wf-heldout-missed')).toHaveText('1')
  await expect(region.getByTestId('wf-full-suite')).toHaveText('5')
  await expect(region.getByTestId('wf-pinned')).toHaveText('protected')
  await expect(region.getByTestId('wf-feasible')).toBeVisible()

  // Curve, via its accessible table.
  const table = region.getByRole('table')
  await expect(table.getByRole('row')).toHaveCount(7)
  await expect(region.getByTestId('wf-curve-row-0')).toContainText('protected')
  await expect(region.getByTestId('wf-curve-row-0')).toContainText('no')
  await expect(region.getByTestId('wf-curve-row-2')).toContainText('alpha, protected')
  await expect(region.getByTestId('wf-curve-row-2')).toContainText('1/2')
  await expect(region.getByTestId('wf-curve-row-3')).toContainText('2/2')

  // Missed-case inspection.
  await expect(region.getByTestId('wf-missed-cases')).toHaveText('holdout-unique')
  await expect(region.getByTestId('wf-missed-heldout')).toContainText('hold-1')

  // Missing data is never free.
  await expect(region.getByTestId('wf-cost-note')).toContainText('Per-case cost known')

  // Download.
  const downloadPromise = page.waitForEvent('download')
  await region.getByTestId('wf-download').click()
  const download = await downloadPromise
  const path = await download.path()
  const exported = JSON.parse(readFileSync(path, 'utf8'))
  expect(exported.kind).toBe('nimbus-optimizer-workflow-export')
  expect(exported.version).toBe(1)
  expect(exported.selected_ids).toEqual(['alpha', 'flaky', 'protected'])
  expect(exported.totals.heldout_missed).toBe(1)

  // Reopen unchanged export: fresh.
  await region.getByTestId('wf-reopen').setInputFiles(path)
  await expect(region.getByTestId('wf-reopen-status')).toHaveText('Up to date')

  // Infeasible constraints: pins exceed the budget.
  await region.getByTestId('wf-max-cases').fill('0')
  await expect(region.getByTestId('wf-infeasible')).toBeVisible()
  await expect(region.getByTestId('wf-selected')).toHaveText('protected')
  await region.getByTestId('wf-max-cases').fill('3')
  await expect(region.getByTestId('wf-feasible')).toBeVisible()

  // Refresh after the data changes: the export is stale.
  await region.getByTestId('wf-drop-protected').click()
  await region.getByTestId('wf-reopen').setInputFiles(path)
  await expect(region.getByTestId('wf-reopen-status')).toHaveText('Stale')
  await expect(region.getByTestId('wf-reopen-reasons')).toHaveText(
    'missing_cases, lost_required_tags'
  )

  // Malformed file surfaces an error.
  await region.getByTestId('wf-reopen').setInputFiles({
    name: 'bad.json',
    mimeType: 'application/json',
    buffer: Buffer.from('{"kind":"nope"}')
  })
  await expect(region.getByTestId('wf-error')).toBeVisible()
})
