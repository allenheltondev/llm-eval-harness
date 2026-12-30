/**
 * TrajectoryTimeline: two attempts' aligned rows, moving between them, and what each event's
 * detail says (#125).
 *
 * Which events pair, and why, is the server's to decide (test_trajectory_alignment.py); how the
 * lanes really scroll and stack is a browser's (e2e/trajectory-timeline.pw.ts). Here: what is
 * shown, what has focus, and which list is scrolled to which row.
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, within } from '@testing-library/react'
import TrajectoryTimeline from '../TrajectoryTimeline'
import type {
  TrajectoryAlignment,
  TrajectoryAlignmentRow,
  TrajectoryEvent,
  TrajectorySide
} from '../../api'

/** `[type, target, more fields]`, or nothing on that side. */
type Recorded = [type: string, target: string, more?: Partial<TrajectoryEvent>] | null

function row(
  left: Recorded,
  right: Recorded,
  overrides: Partial<TrajectoryAlignmentRow> = {}
): TrajectoryAlignmentRow {
  const event = (recorded: Recorded) =>
    recorded && { type: recorded[0], target: recorded[1], ...recorded[2] }
  const [type, target] = (left ?? right)!
  return {
    left: event(left),
    right: event(right),
    match: left && right ? 'matched' : left ? 'left_only' : 'right_only',
    key: [type, target],
    ambiguous: false,
    failed: [],
    retried: [],
    explanation: 'Why this row is what it is.',
    ...overrides
  }
}

function alignment(
  rows: TrajectoryAlignmentRow[],
  overrides: Partial<TrajectoryAlignment> = {}
): TrajectoryAlignment {
  const rowsWhere = (test: (row: TrajectoryAlignmentRow) => boolean) =>
    rows.flatMap((candidate, at) => (test(candidate) ? [at] : []))
  const first = rowsWhere(({ match }) => match !== 'matched')[0] ?? null
  const matched = rowsWhere(({ match }) => match === 'matched').length
  const total = (side: TrajectorySide) => rowsWhere(candidate => candidate[side] !== null).length
  return {
    rows,
    first_divergence_index: first,
    jumps: {
      first_divergence: first,
      failures: rowsWhere(({ failed }) => failed.length > 0),
      retries: rowsWhere(({ retried }) => retried.length > 0)
    },
    lanes: {
      left: { total: total('left'), matched },
      right: { total: total('right'), matched }
    },
    summary_only: false,
    comparable: true,
    bounded: {
      truncated: false,
      limit: 500,
      left_total: total('left'),
      right_total: total('right')
    },
    explanation: 'How the two were aligned.',
    ...overrides
  }
}

/** Left fails its test, fixes and retries it; right looks something up first. */
const ROWS = [
  row(['read', 'a.py'], ['read', 'a.py']),
  row(null, ['search', 'round']),
  row(['test', 't.py'], ['test', 't.py'], { ambiguous: true, failed: ['left'] }),
  row(['edit', 'a.py'], null),
  row(['test', 't.py'], null, { retried: ['left'] }),
  row(['deploy', 'prod'], ['deploy', 'prod'], { failed: ['right'] })
]

const show = (shown: TrajectoryAlignment) =>
  render(<TrajectoryTimeline alignment={shown} names={{ left: 'kiro', right: 'claude' }} />)

const button = (name: string | RegExp) => screen.getByRole('button', { name })
/** The event a lane holds in a row, by its place. */
const eventAt = (side: TrajectorySide, at: number) =>
  document.querySelector<HTMLElement>(`[data-side="${side}"][data-row="${at}"] > button`)!
const focus = (element: HTMLElement) => act(() => element.focus())
const press = (key: string, init: KeyboardEventInit = {}) =>
  fireEvent.keyDown(document.activeElement!, { key, ...init })

const ROW_HEIGHT = 40
const LIST_HEIGHT = 200

/** jsdom lays nothing out: stack every list's rows 40px each in a 200px window. */
function layOut() {
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(LIST_HEIGHT)
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    const item = this.closest('li')
    const list = item?.parentElement
    const top = list ? [...list.children].indexOf(item!) * ROW_HEIGHT - list.scrollTop : 0
    const height = item ? ROW_HEIGHT : LIST_HEIGHT
    return { top, height, bottom: top + height } as DOMRect
  })
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('TrajectoryTimeline rows', () => {
  it('puts a pair on one row and keeps an unmatched event on its own', () => {
    show(alignment(ROWS))
    const rows = within(screen.getByTestId('timeline-rows')).getAllByRole('listitem')
    expect(rows.map(item => item.dataset.match)).toEqual([
      'matched',
      'right_only',
      'matched',
      'left_only',
      'left_only',
      'matched'
    ])
    // Numbered in their own lane, whatever the row.
    expect(
      within(rows[2])
        .getAllByRole('button')
        .map(item => item.textContent)
    ).toEqual([
      expect.stringMatching(/^Left 2 test t\.py failed\s+ambiguous match/),
      expect.stringMatching(/^Right 3 test t\.py\s+ambiguous match/)
    ])
    expect(within(rows[1]).getAllByRole('button')).toHaveLength(1)
    expect(rows[1]).toHaveTextContent('No match')
    expect(eventAt('right', 1)).toHaveAccessibleName(
      /Right 2 search round right only first divergence/
    )
    expect(eventAt('left', 4)).toHaveAccessibleName(/retry left only$/)
    expect(screen.queryAllByRole('status')).toHaveLength(0)
    expect(screen.getByText('How the two were aligned.')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Left: kiro 3 of 5 matched' })).toBeInTheDocument()
  })

  it('says why there is nothing to show, and offers no controls for it', () => {
    show(alignment([], { summary_only: true, explanation: 'Only totals were recorded.' }))
    expect(screen.getByText('Only totals were recorded.')).toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('names a step by its kind and who ran it, and a call by its tool', () => {
    show(
      alignment([
        {
          ...row(['', ''], null),
          left: { kind: 'implement', agent: 'coder', model: 'ergo' },
          key: ['implement', null]
        },
        {
          ...row(['', ''], null),
          left: { kind: 'tool_call', name: 'read_file' },
          key: ['read', 'x'.repeat(400)]
        },
        { ...row(['', ''], null), left: { action: 'open' }, key: ['open', null] },
        { ...row(['', ''], null), left: {}, key: [null, null] }
      ])
    )
    expect(eventAt('left', 0)).toHaveTextContent('implement coder · ergo')
    // A whole tool input can be the target; the row holds the start of it.
    expect(eventAt('left', 1)).toHaveTextContent(`read_file ${'x'.repeat(160)}…`)
    expect(eventAt('left', 2)).toHaveTextContent('open')
    expect(eventAt('left', 3)).toHaveTextContent('event')
  })

  it('ends a cut lane by saying how much is not shown', () => {
    const cut = { truncated: true, limit: 500, left_total: 620, right_total: 500 }
    show(alignment(ROWS, { bounded: cut }))
    expect(screen.getByTestId('timeline-cut')).toHaveTextContent('Not shown: 120 more on the left.')
    fireEvent.click(button('Scroll independently'))
    expect(screen.getByTestId('timeline-lane-left')).toHaveTextContent('120 more on the left')
    expect(screen.getByTestId('timeline-lane-right')).not.toHaveTextContent('Not shown')
  })
})

describe('TrajectoryTimeline jumps', () => {
  it('goes to the first divergence', () => {
    show(alignment(ROWS))
    expect(document.querySelector('[aria-current]')).toBeNull()
    fireEvent.click(button('First divergence'))
    expect(eventAt('right', 1)).toHaveFocus()
    // Shown by more than the focus ring, which a click with the mouse does not bring.
    expect(eventAt('right', 1)).toHaveAttribute('aria-current', 'true')
    expect(eventAt('right', 1)).toHaveClass('ring-2')
  })

  it('goes through the failures on the side that failed, and around again', () => {
    show(alignment(ROWS))
    const next = button('Next failure (2)')
    fireEvent.click(next)
    expect(eventAt('left', 2)).toHaveFocus()
    fireEvent.click(next)
    expect(eventAt('right', 5)).toHaveFocus()
    fireEvent.click(next)
    expect(eventAt('left', 2)).toHaveFocus()
  })

  it('goes on from the event that was last visited', () => {
    show(alignment(ROWS))
    focus(eventAt('left', 3))
    fireEvent.click(button('Next failure (2)'))
    expect(eventAt('right', 5)).toHaveFocus()
    fireEvent.click(button('Next retry (1)'))
    expect(eventAt('left', 4)).toHaveFocus()
  })

  it('offers no jump to what is not there', () => {
    show(alignment([ROWS[0]]))
    expect(button('First divergence')).toBeDisabled()
    expect(button('Next failure (0)')).toBeDisabled()
    expect(button('Next retry (0)')).toBeDisabled()
  })

  it('claims no divergence between records that cannot be compared', () => {
    show(alignment(ROWS, { comparable: false }))
    expect(button('First divergence')).toBeDisabled()
    expect(screen.queryByText('first divergence')).not.toBeInTheDocument()
  })
})

describe('TrajectoryTimeline scrolling', () => {
  const LONG = Array.from({ length: 30 }, (_, at) =>
    at === 20
      ? row(null, ['read', 'extra.py'], { failed: ['right'] })
      : row(['read', `${at}.py`], ['read', `${at}.py`])
  )

  it('scrolls one list for both lanes, to the middle of which it brings a jump', () => {
    layOut()
    show(alignment(LONG))
    const list = screen.getByTestId('timeline-rows')
    expect(list.scrollTop).toBe(0)
    fireEvent.click(button('First divergence'))
    expect(list.scrollTop).toBe(20 * ROW_HEIGHT - (LIST_HEIGHT - ROW_HEIGHT) / 2)
  })

  it('gives each lane its own list, and still brings a jump to both', () => {
    layOut()
    show(alignment(LONG))
    fireEvent.click(button('Scroll independently'))
    expect(button('Scroll independently')).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByTestId('timeline-rows')).not.toBeInTheDocument()
    const left = screen.getByRole('list', { name: /^Left: kiro/ })
    const right = screen.getByRole('list', { name: /^Right: claude/ })
    // Each lane is its own events only: no gap where the other has one.
    expect(within(left).getAllByRole('listitem')).toHaveLength(29)
    expect(within(right).getAllByRole('listitem')).toHaveLength(30)

    fireEvent.click(button('Next failure (1)'))
    expect(eventAt('right', 20)).toHaveFocus()
    const middle = (item: number) => item * ROW_HEIGHT - (LIST_HEIGHT - ROW_HEIGHT) / 2
    expect(right.scrollTop).toBe(middle(20))
    // The left has nothing in that row: the event before it.
    expect(left.scrollTop).toBe(middle(19))
  })

  it('keeps the row in view when the scrolling is switched', () => {
    layOut()
    show(alignment(LONG))
    screen.getByTestId('timeline-rows').scrollTop = 25 * ROW_HEIGHT
    fireEvent.click(button('Scroll independently'))
    expect(screen.getByTestId('timeline-lane-right').scrollTop).toBe(25 * ROW_HEIGHT)
    // The left's 25th row is its 24th event.
    expect(screen.getByTestId('timeline-lane-left').scrollTop).toBe(24 * ROW_HEIGHT)
    fireEvent.click(button('Scroll together'))
    expect(screen.getByTestId('timeline-rows').scrollTop).toBe(25 * ROW_HEIGHT)
  })

  it('shows an empty lane as empty', () => {
    show(alignment([row(null, ['read', 'a.py'])]))
    expect(eventAt('right', 0)).toHaveAttribute('tabindex', '0')
    fireEvent.click(button('Scroll independently'))
    expect(screen.getByTestId('timeline-lane-left')).toHaveTextContent('No events.')
    fireEvent.click(button('First divergence'))
    expect(eventAt('right', 0)).toHaveFocus()
    press('ArrowLeft')
    expect(eventAt('right', 0)).toHaveFocus()
  })
})

describe('TrajectoryTimeline keyboard', () => {
  it('is one Tab stop, which follows the event last visited', () => {
    const { rerender } = show(alignment(ROWS))
    const stops = () =>
      [...document.querySelectorAll('[data-row] > button')].filter(
        item => item.getAttribute('tabindex') === '0'
      )
    expect(stops()).toEqual([eventAt('left', 0)])
    fireEvent.click(button('First divergence'))
    expect(stops()).toEqual([eventAt('right', 1)])
    // The same pair compared again, with nothing there any more: never none.
    const names = { left: 'kiro', right: 'claude' }
    rerender(<TrajectoryTimeline alignment={alignment([ROWS[0], ROWS[3]])} names={names} />)
    expect(stops()).toEqual([eventAt('left', 0)])
  })

  it('moves along a lane, across to the other, and to the ends', () => {
    show(alignment(ROWS))
    focus(eventAt('left', 0))
    press('ArrowUp')
    expect(eventAt('left', 0)).toHaveFocus()
    press('ArrowDown')
    // The left has nothing in the second row.
    expect(eventAt('left', 2)).toHaveFocus()
    press('ArrowRight')
    expect(eventAt('right', 2)).toHaveFocus()
    press('ArrowRight')
    expect(eventAt('right', 2)).toHaveFocus()
    press('End')
    expect(eventAt('right', 5)).toHaveFocus()
    press('ArrowDown')
    expect(eventAt('right', 5)).toHaveFocus()
    press('ArrowUp')
    press('ArrowLeft')
    expect(eventAt('left', 2)).toHaveFocus()
    press('Home')
    expect(eventAt('left', 0)).toHaveFocus()
  })

  it('leaves the browser its own shortcuts and every other key', () => {
    show(alignment(ROWS))
    focus(eventAt('left', 0))
    expect(press('ArrowDown', { altKey: true })).toBe(true)
    expect(press('a')).toBe(true)
    expect(eventAt('left', 0)).toHaveFocus()
    // Handled ones are not the page's to scroll by.
    expect(press('ArrowDown')).toBe(false)
  })
})

describe('TrajectoryTimeline detail', () => {
  const recorded: Partial<TrajectoryEvent> = {
    index: 3,
    duration_ms: 12,
    verification_passed: false,
    credited: true,
    summary: null,
    input: { path: 'a.py' },
    output: 'one\ntwo',
    missing_fields: ['error', 'source_id']
  }

  it('opens in place with everything recorded and why the row is what it is', () => {
    show(alignment([row(['read', 'a.py', recorded], ['read', 'a.py', { credited: false }])]))
    fireEvent.click(eventAt('left', 0))
    expect(eventAt('left', 0)).toHaveAttribute('aria-expanded', 'true')
    expect(eventAt('right', 0)).toHaveAttribute('aria-expanded', 'false')
    const detail = screen.getByTestId('timeline-detail')
    expect(eventAt('left', 0)).toHaveAttribute('aria-controls', detail.id)
    expect(detail).toHaveTextContent('Why this row is what it is.')
    expect(
      within(detail)
        .getAllByRole('term')
        .map(term => term.textContent)
    ).toEqual(['type', 'target', 'duration ms', 'verification passed', 'credited'])
    expect(
      within(detail)
        .getAllByRole('definition')
        .map(value => value.textContent)
    ).toEqual(['read', 'a.py', '12', 'no', 'yes'])
    // Scrollable, so the keyboard has to reach them.
    const input = within(detail).getByRole('region', { name: 'input' })
    expect(JSON.parse(input.textContent!)).toEqual({ path: 'a.py' })
    expect(within(detail).getByRole('region', { name: 'output' })).toHaveAttribute('tabindex', '0')
    // No error is a call that worked, not a field that is missing.
    expect(detail).toHaveTextContent(/Not recorded: source id$/)

    fireEvent.click(eventAt('right', 0))
    const other = screen.getAllByTestId('timeline-detail')[1]
    expect(other).not.toHaveTextContent('credited')
    expect(other).not.toHaveTextContent('Not recorded')
  })

  it('closes on Escape from anywhere in it, back on its event', () => {
    show(alignment([row(['read', 'a.py', recorded], null), ...ROWS]))
    focus(eventAt('left', 0))
    fireEvent.click(eventAt('left', 0))
    focus(screen.getByRole('region', { name: 'output' }))
    // Inside it the arrows are the output's to scroll.
    expect(press('ArrowDown')).toBe(true)
    expect(screen.getByRole('region', { name: 'output' })).toHaveFocus()
    press('Escape')
    expect(screen.queryByTestId('timeline-detail')).not.toBeInTheDocument()
    expect(eventAt('left', 0)).toHaveFocus()
    // With nothing open there is nothing to close.
    expect(press('Escape')).toBe(true)
  })

  it('stays open when the scrolling is switched, and closes on a second press', () => {
    show(alignment(ROWS))
    fireEvent.click(eventAt('left', 3))
    fireEvent.click(button('Scroll independently'))
    expect(screen.getByTestId('timeline-detail')).toBeInTheDocument()
    fireEvent.click(eventAt('left', 3))
    expect(screen.queryByTestId('timeline-detail')).not.toBeInTheDocument()
  })
})
