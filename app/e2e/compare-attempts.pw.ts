import { expect, test } from '@playwright/test'
import { configureWorkbench, gotoTab } from './helpers'

const MODEL_IDS = ['fake.model-v1-cmp-a', 'fake.model-v1-cmp-b']

/**
 * Two models' runs of one prompt, picked in History and compared as two
 * attempts at one task. The fake model calls no tools, so each run recorded
 * totals alone: enough to set their outcomes side by side, and no more.
 *
 * The model filter takes one id at a time, and a checked run stays checked when
 * the filter changes, so each run is found under its own model id (unique to
 * this spec, like the other specs' in this shared history) and checked in turn.
 */
test('two runs of one prompt compare as two attempts at one task', async ({ page }) => {
  for (const modelId of MODEL_IDS) {
    await page.goto('/')
    await configureWorkbench(page, { modelId, userPrompt: 'One prompt, put to two models.' })
    await page.getByRole('button', { name: 'Run' }).click()
    await expect(page.getByTestId('run-status-badge')).toHaveText('Completed', { timeout: 15000 })
  }

  await gotoTab(page, 'History')
  for (const modelId of MODEL_IDS) {
    await page.getByTestId('history-filter-model').fill(modelId)
    const row = page.getByTestId('history-row').filter({ hasText: modelId })
    await expect(row).toHaveCount(1)
    await row.getByTestId('history-compare-checkbox').check()
  }

  const comparison = page.getByTestId('attempt-comparison')
  await expect(comparison.getByTestId('attempt-verdict')).toContainText('Only the outcomes compare')
  const facts = comparison.getByTestId('attempt-facts')
  for (const modelId of MODEL_IDS) await expect(facts).toContainText(modelId)
  await expect(facts).toContainText('Totals only')
  await expect(comparison.getByTestId('trajectory-left')).toContainText(
    'No tool calls were recorded'
  )
})
