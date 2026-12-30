import { expect, test, type APIRequestContext } from '@playwright/test'
import { gotoTab } from './helpers'

const API = 'http://localhost:8000/api/v1'

/**
 * The fake model's reply names the model it answered as, so the first case passes on one
 * arm and fails on the other with no judge involved; the fake judge passes the second.
 */
const CASES = [
  {
    id: 'names-itself',
    input: 'Which model are you?',
    judge: false,
    assert: [{ contains: 'for fake.primary' }]
  },
  { id: 'greets', input: 'Say hello.', expected: 'Hello' }
]

/** Run a suite as one arm and wait for it to finish; suites are started over the API or CLI. */
async function runSuite(
  request: APIRequestContext,
  name: string,
  arm: string,
  { cases = CASES, repeats = 1 } = {}
): Promise<string> {
  const response = await request.post(`${API}/evaluations`, {
    data: {
      kind: 'suite',
      arm: { name: arm },
      suite: { name, repeats, run_config: { model_id: `fake.${arm}` }, cases }
    }
  })
  expect(response.status(), await response.text()).toBe(202)
  const { id } = await response.json()
  await expect
    .poll(async () => (await (await request.get(`${API}/evaluations/${id}`)).json()).status)
    .toBe('completed')
  return id
}

/**
 * Optimize, over suite evaluations that really ran: the ones that asked the same cases are
 * compatible, an older wording is left out with the reason, and two arms pair case by case.
 */
test("finds a suite's compatible history and pairs two of its arms", async ({ page, request }) => {
  // Its own name every time: the server and its history outlive a retry.
  const suite = `optimize-${Date.now()}`
  const older = [{ ...CASES[0], input: 'What are you called?' }, CASES[1]]
  await runSuite(request, suite, 'primary', { cases: older })
  const primary = await runSuite(request, suite, 'primary', { repeats: 3 })
  const fallback = await runSuite(request, suite, 'fallback')

  await page.goto('/')
  await gotoTab(page, 'Evals')
  await page.getByRole('button', { name: 'Optimize', exact: true }).click()
  await expect(page).toHaveURL(/#\/evals\/optimize$/)

  // A window none of them ran in, then all of time.
  const preview = page.getByRole('button', { name: 'Preview history' })
  await page.getByLabel('Source suite').selectOption(suite)
  await page.getByLabel('From').fill('2099-01-01T09:30')
  await preview.click()
  await expect(page.getByText(`No finished evaluation of ${suite} here`)).toBeVisible()
  await page.getByLabel('From').fill('')
  await preview.click()
  await expect(page.getByTestId('optimize-source')).toContainText('2 compatible evaluations')
  await expect(page.getByTestId(`optimize-evaluation-${fallback}`)).toContainText('Latest')

  const changed = page.getByTestId('optimize-excluded-incompatible_case_definition')
  await changed.getByText('Different cases (1)').click()
  await expect(changed).toContainText('changed names-itself (input)')

  await page.getByLabel('Reference arm').selectOption('primary')
  await page.getByLabel('Candidate arm').selectOption('fallback')
  await expect(page.getByTestId('optimize-paired-summary')).toContainText('2 of 2 cases paired')
  await expect(page.getByTestId('optimize-pair-names-itself')).toContainText('Candidate broke it')
  await expect(page.getByTestId('optimize-pair-names-itself')).toContainText('1.00 · 1.00 · 1.00')
  await expect(page.getByTestId('optimize-pair-greets')).toContainText('Both pass')

  // On a phone the wide tables scroll inside the panel, and the page does not.
  await page.setViewportSize({ width: 390, height: 844 })
  const sideways = await page.evaluate(() => {
    const { scrollWidth, clientWidth } = document.documentElement
    return scrollWidth - clientWidth
  })
  expect(sideways).toBe(0)

  // An evaluation is one click away, and Back finds the preview as it was.
  await page.getByTestId(`optimize-evaluation-${primary}`).getByRole('link').click()
  await expect(page.getByTestId('eval-detail')).toBeVisible()
  await page.goBack()
  await expect(page.getByTestId('optimize-paired-summary')).toContainText('2 of 2 cases paired')
  await expect(page.getByLabel('Source suite')).toHaveValue(suite)
})
