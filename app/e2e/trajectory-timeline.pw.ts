import { expect, test, type Locator, type Page } from '@playwright/test'

const MODEL_ID = 'fake.model-v1-timeline'
/** The one row the attempts differ in: well below what the list shows at first. */
const DIVERGENCE = 40

const event = (at: number) => ({ type: 'read', path: `src/${at}.py`, status: 'success' })

const ROWS = Array.from({ length: 60 }, (_, at) => ({
  left: at === DIVERGENCE ? null : event(at),
  right: at === DIVERGENCE ? { ...event(at), status: 'failed' } : event(at),
  match: at === DIVERGENCE ? 'right_only' : 'matched',
  key: ['read', `src/${at}.py`],
  ambiguous: false,
  failed: at === DIVERGENCE ? ['right'] : [],
  retried: [],
  explanation: at === DIVERGENCE ? 'Only on the right.' : 'The same action on both sides.'
}))

const ALIGNMENT = {
  rows: ROWS,
  first_divergence_index: DIVERGENCE,
  jumps: { first_divergence: DIVERGENCE, failures: [DIVERGENCE], retries: [] },
  lanes: { left: { total: 59, matched: 59 }, right: { total: 60, matched: 59 } },
  summary_only: false,
  comparable: true,
  bounded: { truncated: false, limit: 500, left_total: 59, right_total: 60 },
  explanation: 'Events are paired by action type and target.'
}

/**
 * Compares two runs from the History tab and returns their timeline.
 *
 * The fake model calls no tools, so its runs have nothing to align: the server's comparison of
 * them is served with ALIGNMENT in place of its own empty one.
 */
async function openTimeline(page: Page): Promise<Locator> {
  await page.route('**/agent-jobs/trajectory-compare?*', async route => {
    const response = await route.fetch()
    await route.fulfill({ response, json: { ...(await response.json()), alignment: ALIGNMENT } })
  })
  for (const attempt of ['first', 'second']) {
    const run = await page.request.post('http://localhost:8000/api/v1/runs', {
      data: { model_id: MODEL_ID, user_prompt: `The ${attempt} attempt.`, stream: false }
    })
    expect(run.ok()).toBe(true)
  }
  await page.goto('/#/history')
  await page.getByTestId('history-filter-model').fill(MODEL_ID)
  const runs = page.getByTestId('history-row').filter({ hasText: MODEL_ID })
  await runs.nth(0).getByTestId('history-compare-checkbox').check()
  await runs.nth(1).getByTestId('history-compare-checkbox').check()
  await page.getByTestId('trajectory-compare-btn').click()
  const timeline = page.getByTestId('trajectory-timeline')
  await expect(timeline).toBeVisible()
  return timeline
}

const eventAt = (timeline: Locator, side: 'left' | 'right', at: number) =>
  timeline.locator(`[data-side="${side}"][data-row="${at}"] > button`)

/**
 * What jsdom, which lays nothing out, cannot show of the aligned timeline (#125): that a pair is
 * level, that the lanes scroll together or alone, and that focus is where the reader is looking.
 */
test('lanes stay level together, scroll alone, and jump to the divergence', async ({ page }) => {
  const timeline = await openTimeline(page)
  const [left, right] = [eventAt(timeline, 'left', 3), eventAt(timeline, 'right', 3)]
  const level = async () => {
    const [a, b] = [(await left.boundingBox())!, (await right.boundingBox())!]
    expect(b.y).toBeCloseTo(a.y, 0)
    expect(b.x).toBeGreaterThan(a.x + a.width)
  }
  await level()
  // Opening one makes its row taller, not the lanes uneven.
  await eventAt(timeline, 'left', 2).click()
  await expect(timeline.getByTestId('timeline-detail')).toContainText('The same action')
  await level()

  const divergence = eventAt(timeline, 'right', DIVERGENCE)
  await expect(divergence).not.toBeInViewport()
  await timeline.getByRole('button', { name: 'First divergence', exact: true }).click()
  await expect(divergence).toBeFocused()
  await expect(divergence).toBeInViewport({ ratio: 1 })

  // Each lane opens where the two were, then goes its own way.
  await timeline.getByRole('button', { name: 'Scroll independently' }).click()
  await expect(divergence).toBeInViewport({ ratio: 1 })
  await expect(eventAt(timeline, 'left', DIVERGENCE - 1)).toBeInViewport({ ratio: 1 })
  await timeline.getByTestId('timeline-lane-left').evaluate(lane => lane.scrollTo({ top: 0 }))
  await expect(eventAt(timeline, 'left', 0)).toBeInViewport({ ratio: 1 })
  await expect(divergence).toBeInViewport({ ratio: 1 })

  // From there the keyboard is enough.
  await divergence.focus()
  await page.keyboard.press('Enter')
  await expect(timeline.getByText('Only on the right.')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(timeline.getByText('Only on the right.')).toBeHidden()
  await page.keyboard.press('ArrowDown')
  await expect(eventAt(timeline, 'right', DIVERGENCE + 1)).toBeFocused()
  await page.keyboard.press('ArrowLeft')
  await expect(eventAt(timeline, 'left', DIVERGENCE + 1)).toBeFocused()
  await expect(eventAt(timeline, 'left', DIVERGENCE + 1)).toBeInViewport({ ratio: 1 })
})

test.describe('on a narrow screen', () => {
  test.use({ viewport: { width: 390, height: 844 } })

  test('each pair is stacked, left over right, without sideways scrolling', async ({ page }) => {
    const timeline = await openTimeline(page)
    const left = eventAt(timeline, 'left', 0)
    const right = eventAt(timeline, 'right', 0)
    await expect(left.getByText('Left')).toBeVisible()
    const [a, b] = [(await left.boundingBox())!, (await right.boundingBox())!]
    expect(b.x).toBeCloseTo(a.x, 0)
    expect(b.y).toBeGreaterThanOrEqual(a.y + a.height)
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)
    ).toBe(true)
  })
})
