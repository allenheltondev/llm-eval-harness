import { expect, test } from '@playwright/test'
import { gotoTab } from './helpers'

const API = 'http://localhost:8000/api/v1'

/**
 * Two runs picked in History are compared as attempts at a task: two models given one prompt
 * are a pair, on their outcomes (the fake model calls no tool, so neither has calls to show);
 * runs given different prompts are not, and the comparison says so.
 *
 * The runs are made through the API: how one is made in the Workbench is
 * `workbench-run.pw.ts`'s to test. They are the newest, so they are on the list's first page.
 */
test('compares two attempts from History, and says when two are not a pair', async ({
  page,
  request
}) => {
  async function run(model: string, prompt: string): Promise<string> {
    const response = await request.post(`${API}/runs`, {
      data: { model_id: model, user_prompt: prompt, stream: false }
    })
    expect(response.ok()).toBe(true)
    return ((await response.json()) as { id: string }).id
  }
  const first = await run('fake.compare-a', 'Where is order 7?')
  const second = await run('fake.compare-b', 'Where is order 7?')
  const unrelated = await run('fake.compare-b', 'Cancel order 8.')

  await page.goto('/')
  await gotoTab(page, 'History')
  await page.getByLabel(`Compare run ${first}`).check()
  await expect(page.getByTestId('history-compare-hint')).toContainText('Check a second run')
  await page.getByLabel(`Compare run ${second}`).check()

  const conclusion = page.getByTestId('attempt-conclusion')
  await expect(conclusion).toContainText('Only the outcomes can be compared')
  await expect(conclusion).toContainText('Both attempts completed.')
  const facts = page.getByTestId('attempt-facts')
  await expect(facts.getByRole('row', { name: /^Arm/ })).toContainText('fake.compare-a')
  await expect(facts.getByRole('row', { name: /^Arm/ })).toContainText('fake.compare-b')
  await expect(facts.getByRole('row', { name: /^Evidence/ })).toContainText('Totals only')
  // Both runs in full are still below it.
  await expect(page.getByTestId('run-detail-view')).toHaveCount(2)

  await page.getByLabel(`Compare run ${second}`).uncheck()
  await expect(page.getByTestId('attempt-comparison')).toHaveCount(0)
  await page.getByLabel(`Compare run ${unrelated}`).check()
  await expect(conclusion).toContainText('These attempts are not a pair')
  await expect(conclusion).toContainText('given different tasks')
})
