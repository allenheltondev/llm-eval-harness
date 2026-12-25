import { expect, test, type APIRequestContext } from '@playwright/test'
import { gotoTab } from './helpers'

const API = 'http://localhost:8000/api/v1'
const SUITE = 'optimize-e2e'

/**
 * Runs the suite as one arm and waits for it. The fake model answers with its
 * own model id, so a case that asks for a name passes on one arm and fails on
 * the other, with no judge involved.
 */
async function runArm(request: APIRequestContext, arm: string, question: string): Promise<string> {
  const accepted = await request.post(`${API}/evaluations`, {
    data: {
      kind: 'suite',
      arm: { name: arm },
      suite: {
        name: SUITE,
        repeats: 2,
        run_config: { model_id: `fake.${arm}` },
        cases: [
          { id: 'answers', input: question, judge: false, assert: [{ contains: 'fake' }] },
          { id: 'is-primary', input: 'Who?', judge: false, assert: [{ contains: 'primary' }] }
        ]
      }
    }
  })
  expect(accepted.status()).toBe(202)
  const { id } = await accepted.json()
  await expect
    .poll(async () => (await (await request.get(`${API}/evaluations/${id}`)).json()).status, {
      timeout: 15000
    })
    .toBe('completed')
  return id
}

/**
 * From a suite's history to two arms paired: an evaluation of the suite as it
 * used to be is left out with the reason, the two of the suite as it is are
 * compatible, and pairing their arms shows the case the candidate breaks. The
 * choices are still there after following a link out and coming back.
 */
test('finds the evaluations of a suite that can be read together and pairs two arms', async ({
  page,
  request
}) => {
  const outdated = await runArm(request, 'primary', 'A question asked differently?')
  const primary = await runArm(request, 'primary', 'A question?')
  const fallback = await runArm(request, 'fallback', 'A question?')

  await page.goto('/')
  await gotoTab(page, 'Evals')
  await page.getByRole('button', { name: 'Optimize' }).click()
  await expect(page).toHaveURL(/#\/evals\/optimize$/)

  const panel = page.getByRole('region', { name: 'Optimize' })
  await panel.getByLabel('Source suite').selectOption(SUITE)

  await expect(panel.getByTestId('optimize-status')).toHaveText(/^2 compatible evaluations/)
  for (const id of [primary, fallback]) {
    await expect(panel.getByTestId(`optimize-compatible-${id}`)).toBeVisible()
  }
  await expect(panel.getByTestId(`optimize-compatible-${outdated}`)).toHaveCount(0)
  const changed = panel.getByTestId('optimize-exclusion-incompatible_case_definition')
  await expect(changed).toContainText('Different cases (1)')
  await expect(changed).toContainText('changed answers')

  await panel.getByLabel('Reference arm').selectOption('primary')
  await panel.getByLabel('Candidate arm').selectOption('fallback')
  await expect(panel.getByTestId('optimize-pair-answers')).toContainText('Both pass')
  await expect(panel.getByTestId('optimize-pair-is-primary')).toContainText(
    'The candidate breaks it'
  )

  await panel.getByTestId(`optimize-compatible-${fallback}`).getByRole('link').click()
  await expect(page.getByTestId('eval-detail')).toContainText(fallback)
  await page.goBack()
  await expect(panel.getByLabel('Source suite')).toHaveValue(SUITE)
  await expect(panel.getByTestId('optimize-pair-is-primary')).toBeVisible()

  await panel.getByRole('button', { name: 'Close' }).click()
  await expect(page).toHaveURL(/#\/evals$/)
  await expect(panel).toHaveCount(0)
})
