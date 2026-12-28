import { expect, test, type APIRequestContext } from '@playwright/test'
import { gotoTab } from './helpers'

const API = 'http://localhost:8000/api/v1'

/**
 * Runs a two-case suite as one arm and waits for it, as `nimbus eval --all-arms` would.
 *
 * No judge: the fake model names the model it was asked for in its answer, so
 * `names-the-model` passes on a "strong" model and fails on any other.
 */
async function evaluate(
  request: APIRequestContext,
  suite: string,
  arm: string,
  modelId: string,
  question = 'Say hello in exactly one sentence.'
): Promise<string> {
  const created = await request.post(`${API}/evaluations`, {
    data: {
      kind: 'suite',
      arm: { name: arm },
      suite: {
        name: suite,
        run_config: { model_id: modelId },
        cases: [
          {
            id: 'names-the-model',
            input: 'Which model are you?',
            judge: false,
            assert: [{ contains: 'strong' }]
          },
          { id: 'answers', input: question, judge: false, assert: [{ contains: 'fake-model' }] }
        ]
      }
    }
  })
  const { id } = (await created.json()) as { id: string }
  await expect
    .poll(async () => {
      const detail = await request.get(`${API}/evaluations/${id}`)
      return ((await detail.json()) as { status: string }).status
    })
    .toBe('completed')
  return id
}

/**
 * Three evaluations that really ran: two arms of one suite, and one from before a case was
 * reworded. Optimize lines up the two, says why the third is left out, and shows how each
 * case came out in both arms -- still there after following a link out and coming back.
 */
test('compares two arms of a suite from the evaluations that already ran', async ({
  page,
  request
}) => {
  // Unique per attempt: a retry must not find the first attempt's evaluations.
  const suite = `e2e-optimize-${Date.now()}`
  const reworded = await evaluate(request, suite, 'primary', 'fake.strong', 'An earlier wording.')
  const primary = await evaluate(request, suite, 'primary', 'fake.strong')
  const fallback = await evaluate(request, suite, 'fallback', 'fake.weak')

  await page.goto('/')
  await gotoTab(page, 'Evals')
  await page.getByRole('button', { name: 'Optimize', exact: true }).click()
  await expect(page).toHaveURL(/#\/evals\/optimize$/)

  await page.getByLabel('Source suite').selectOption(suite)
  await page.getByRole('button', { name: 'Preview evaluations' }).click()

  await expect(page.getByTestId('optimize-summary')).toHaveText(
    `2 evaluations of ${suite} can be compared; 1 left out.`
  )
  await expect(page.getByTestId(`optimize-compatible-${primary}`)).toContainText('primary')
  await expect(page.getByTestId(`optimize-compatible-${fallback}`)).toContainText('fallback')
  await expect(page.getByTestId(`optimize-exclusion-${reworded}`)).toContainText('changed answers')

  await page.getByLabel('Reference arm').selectOption('primary')
  await page.getByLabel('Candidate arm').selectOption('fallback')

  const summary = page.getByTestId('optimize-paired-summary')
  await expect(summary).toHaveText('2 of 2 cases paired.')
  const cells = page.getByTestId('optimize-case-names-the-model').getByRole('cell')
  await expect(cells.nth(0)).toContainText('Pass')
  await expect(cells.nth(1)).toContainText('Fail')

  // The wide tables scroll inside themselves: a phone's page never scrolls sideways.
  await page.setViewportSize({ width: 390, height: 844 })
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth
  )
  expect(overflow).toBe(0)

  await page.getByTestId(`optimize-compatible-${fallback}`).getByRole('link').click()
  await expect(page.getByTestId('eval-detail')).toBeVisible()
  await page.goBack()
  await expect(summary).toHaveText('2 of 2 cases paired.')
})
