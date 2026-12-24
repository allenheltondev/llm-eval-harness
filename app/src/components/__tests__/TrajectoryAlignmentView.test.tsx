/**
 * TrajectoryAlignmentView: synchronized lanes with independent scrolling,
 * jump buttons, keyboard-accessible event detail and a stacked narrow
 * view (#125).
 */

import { describe, expect, it } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import type { TrajectoryAlignment, TrajectoryAlignmentRow } from '../../api'
import TrajectoryAlignmentView from '../TrajectoryAlignmentView'

function row(overrides: Partial<TrajectoryAlignmentRow> = {}): TrajectoryAlignmentRow {
  return {
    left: null,
    right: null,
    match: 'matched',
    key: ['read', 'a.py'],
    ambiguous: false,
    explanation: 'matched on read a.py',
    left_index: 0,
    right_index: 0,
    ...overrides
  }
}

function alignment(overrides: Partial<TrajectoryAlignment> = {}): TrajectoryAlignment {
  return {
    rows: [],
    first_divergence_index: null,
    jumps: { first_divergence: null, failures: [], retries: [] },
    lanes: { left: { total: 0, matched: 0 }, right: { total: 0, matched: 0 } },
    summary_only: false,
    bounded: { truncated: false, limit: 500, left_total: 0, right_total: 0 },
    explanation: 'no events',
    ...overrides
  }
}

function fixture(): TrajectoryAlignment {
  return alignment({
    rows: [
      row({
        left: { id: 'e1', type: 'read', path: 'a.py' },
        right: { id: 'e2', type: 'read', path: 'a.py' }
      }),
      row({
        left: {
          id: 'e3',
          type: 'write',
          path: 'b.py',
          status: 'failed',
          error: { code: 'boom' },
          duration_ms: 12,
          timestamp: 't1'
        },
        right: null,
        match: 'left_only',
        key: ['write', 'b.py'],
        explanation: 'no right counterpart for write b.py',
        left_index: 1,
        right_index: null
      }),
      row({
        left: null,
        right: { id: 'e4', kind: 'review' },
        match: 'right_only',
        key: ['review', null],
        explanation: 'no left counterpart for review',
        left_index: null,
        right_index: 2
      }),
      row({
        left: { id: 'e5', type: 'read', path: 'a.py' },
        right: { id: 'e6', type: 'read', path: 'a.py' },
        ambiguous: true,
        explanation: 'repeated key read a.py paired in occurrence order',
        left_index: 3,
        right_index: 3
      })
    ],
    first_divergence_index: 1,
    jumps: { first_divergence: 1, failures: [1], retries: [2] },
    lanes: { left: { total: 3, matched: 2 }, right: { total: 3, matched: 2 } },
    bounded: { truncated: false, limit: 500, left_total: 3, right_total: 3 },
    explanation: 'Aligned 4 rows; first divergence at row 1.'
  })
}

describe('TrajectoryAlignmentView', () => {
  it('renders the explanation, lane summaries and labels, stacked on narrow screens', () => {
    render(<TrajectoryAlignmentView alignment={fixture()} />)

    expect(screen.getByTestId('alignment-explanation')).toHaveTextContent(
      'Aligned 4 rows; first divergence at row 1.'
    )
    expect(screen.getByTestId('alignment-lane-left-summary')).toHaveTextContent(
      'Left lane: 3 events, 2 matched'
    )
    expect(screen.getByTestId('alignment-lane-right-summary')).toHaveTextContent(
      'Right lane: 3 events, 2 matched'
    )
    expect(screen.getByTestId('alignment-event-left-0')).toHaveTextContent('read a.py')
    expect(screen.getByTestId('alignment-event-right-0')).toHaveTextContent('read a.py')
    expect(screen.getByRole('region', { name: 'left lane' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'right lane' })).toBeInTheDocument()
    // Stacked narrow view: one column by default, two from md up.
    expect(screen.getByTestId('alignment-lanes')).toHaveClass('grid-cols-1', 'md:grid-cols-2')
    // Notices stay hidden unless the alignment calls for them.
    expect(screen.queryByTestId('alignment-summary-only')).not.toBeInTheDocument()
    expect(screen.queryByTestId('alignment-bounded')).not.toBeInTheDocument()
  })

  it('preserves unmatched events with a placeholder on the other lane', () => {
    render(<TrajectoryAlignmentView alignment={fixture()} />)

    expect(screen.getByTestId('alignment-event-left-1')).toHaveTextContent('left only')
    expect(screen.getByTestId('alignment-empty-right-1')).toHaveTextContent('no right event')
    expect(screen.queryByTestId('alignment-event-right-1')).not.toBeInTheDocument()
    expect(screen.getByTestId('alignment-empty-left-2')).toHaveTextContent('no left event')
    expect(screen.getByTestId('alignment-event-right-2')).toHaveTextContent('right only')
    expect(screen.getByTestId('alignment-event-right-2')).toHaveTextContent('review')
  })

  it('marks repeated matched keys as ambiguous with an explanation', () => {
    render(<TrajectoryAlignmentView alignment={fixture()} />)

    expect(
      within(screen.getByTestId('alignment-event-left-3')).getByText('ambiguous')
    ).toBeInTheDocument()
    expect(screen.getByTestId('alignment-meta-left-3')).toHaveTextContent(
      'ambiguous: repeated key, paired in occurrence order'
    )
    expect(screen.getByTestId('alignment-meta-left-0')).not.toHaveTextContent('ambiguous')
  })

  it('jumps to the first divergence, failures and retries, moving focus and the current row', () => {
    render(<TrajectoryAlignmentView alignment={fixture()} />)

    const divergence = screen.getByTestId('alignment-jump-divergence')
    expect(divergence).toBeEnabled()
    fireEvent.click(divergence)
    expect(screen.getByTestId('alignment-row-left-1')).toHaveAttribute('aria-current', 'true')
    expect(screen.getByTestId('alignment-row-right-1')).toHaveAttribute('aria-current', 'true')
    expect(screen.getByTestId('alignment-row-left-0')).not.toHaveAttribute('aria-current')
    expect(screen.getByTestId('alignment-event-left-1')).toHaveFocus()

    const failures = screen.getByTestId('alignment-jump-failures')
    expect(failures).toHaveTextContent('Failures (1)')
    fireEvent.click(failures)
    expect(screen.getByTestId('alignment-row-left-1')).toHaveAttribute('aria-current', 'true')

    // Row 2 is right-only: the jump focuses the right lane's button.
    const retries = screen.getByTestId('alignment-jump-retries')
    expect(retries).toHaveTextContent('Retries (1)')
    fireEvent.click(retries)
    expect(screen.getByTestId('alignment-row-left-2')).toHaveAttribute('aria-current', 'true')
    expect(screen.getByTestId('alignment-row-left-1')).not.toHaveAttribute('aria-current')
    expect(screen.getByTestId('alignment-event-right-2')).toHaveFocus()
  })

  it('disables jump buttons with nothing to jump to and ignores clicks on them', () => {
    const empty: TrajectoryAlignment = {
      ...fixture(),
      first_divergence_index: null,
      jumps: { first_divergence: null, failures: [], retries: [] }
    }
    const { container } = render(<TrajectoryAlignmentView alignment={empty} />)

    const divergence = screen.getByTestId('alignment-jump-divergence')
    const failures = screen.getByTestId('alignment-jump-failures')
    const retries = screen.getByTestId('alignment-jump-retries')
    expect(divergence).toBeDisabled()
    expect(failures).toBeDisabled()
    expect(retries).toBeDisabled()
    expect(failures).toHaveTextContent('Failures (0)')
    expect(retries).toHaveTextContent('Retries (0)')

    fireEvent.click(divergence)
    fireEvent.click(failures)
    fireEvent.click(retries)
    expect(container.querySelector('[aria-current="true"]')).toBeNull()
  })

  it('toggles event detail by click and keeps only one detail open', () => {
    render(<TrajectoryAlignmentView alignment={fixture()} />)

    const leftButton = screen.getByTestId('alignment-event-left-0')
    const leftDetail = screen.getByTestId('alignment-detail-left-0')
    const rightDetail = screen.getByTestId('alignment-detail-right-0')
    expect(leftDetail).toHaveAttribute('hidden')
    expect(leftButton).toHaveAttribute('aria-expanded', 'false')

    fireEvent.click(leftButton)
    expect(leftDetail).not.toHaveAttribute('hidden')
    expect(leftButton).toHaveAttribute('aria-expanded', 'true')

    // Opening another cell closes the first (single expanded cell).
    fireEvent.click(screen.getByTestId('alignment-event-right-0'))
    expect(leftDetail).toHaveAttribute('hidden')
    expect(rightDetail).not.toHaveAttribute('hidden')

    fireEvent.click(screen.getByTestId('alignment-event-right-0'))
    expect(rightDetail).toHaveAttribute('hidden')
  })

  it('toggles event detail from the keyboard with Enter and Space', () => {
    render(<TrajectoryAlignmentView alignment={fixture()} />)

    const button = screen.getByTestId('alignment-event-left-0')
    const detail = screen.getByTestId('alignment-detail-left-0')

    fireEvent.keyDown(button, { key: 'Enter' })
    expect(detail).not.toHaveAttribute('hidden')
    expect(button).toHaveAttribute('aria-expanded', 'true')

    fireEvent.keyDown(button, { key: ' ' })
    expect(detail).toHaveAttribute('hidden')

    fireEvent.keyDown(button, { key: 'Enter' })
    expect(detail).not.toHaveAttribute('hidden')
  })

  it('moves focus between rows with the arrow keys and stops at the edges', () => {
    render(<TrajectoryAlignmentView alignment={fixture()} />)

    const first = screen.getByTestId('alignment-event-left-0')
    const second = screen.getByTestId('alignment-event-left-1')
    first.focus()
    expect(first).toHaveFocus()

    fireEvent.keyDown(first, { key: 'ArrowDown' })
    expect(second).toHaveFocus()

    fireEvent.keyDown(second, { key: 'ArrowUp' })
    expect(first).toHaveFocus()

    // ArrowUp on the first row and ArrowDown on the last row are no-ops.
    fireEvent.keyDown(first, { key: 'ArrowUp' })
    expect(first).toHaveFocus()
    const last = screen.getByTestId('alignment-event-left-3')
    last.focus()
    fireEvent.keyDown(last, { key: 'ArrowDown' })
    expect(last).toHaveFocus()

    // Unrelated keys do nothing.
    fireEvent.keyDown(last, { key: 'a' })
    expect(last).toHaveFocus()
  })

  it('does not move focus into a placeholder cell', () => {
    render(<TrajectoryAlignmentView alignment={fixture()} />)

    // Row 1 is left-only, so the right lane has no button there.
    const rightFirst = screen.getByTestId('alignment-event-right-0')
    rightFirst.focus()
    fireEvent.keyDown(rightFirst, { key: 'ArrowDown' })
    expect(rightFirst).toHaveFocus()
  })

  it('synchronizes lane scrolling unless independent scrolling is enabled', () => {
    render(<TrajectoryAlignmentView alignment={fixture()} />)

    const leftLane = screen.getByTestId('alignment-lane-left')
    const rightLane = screen.getByTestId('alignment-lane-right')

    leftLane.scrollTop = 42
    fireEvent.scroll(leftLane)
    expect(rightLane.scrollTop).toBe(42)

    rightLane.scrollTop = 7
    fireEvent.scroll(rightLane)
    expect(leftLane.scrollTop).toBe(7)

    const toggle = screen.getByTestId('alignment-independent-scroll')
    expect(toggle).not.toBeChecked()
    fireEvent.click(toggle)
    expect(toggle).toBeChecked()

    leftLane.scrollTop = 99
    fireEvent.scroll(leftLane)
    expect(rightLane.scrollTop).toBe(7)
  })

  it('shows the summary-only and bounded notices when the alignment calls for them', () => {
    const noticed: TrajectoryAlignment = {
      ...fixture(),
      summary_only: true,
      bounded: { truncated: true, limit: 3, left_total: 5, right_total: 4 }
    }
    render(<TrajectoryAlignmentView alignment={noticed} />)

    expect(screen.getByTestId('alignment-summary-only')).toHaveTextContent(
      'no action sequence is inferred from counts'
    )
    expect(screen.getByTestId('alignment-bounded')).toHaveTextContent(
      'Showing the first 3 events of each lane (5 left, 4 right in total).'
    )
  })

  it('renders an empty message when there are no rows', () => {
    render(<TrajectoryAlignmentView alignment={alignment({ explanation: 'both lanes empty' })} />)

    expect(screen.getByTestId('alignment-empty')).toHaveTextContent('No events to align.')
    expect(screen.queryByTestId('alignment-lanes')).not.toBeInTheDocument()
  })

  it('falls back to id or a generic label when type and target are missing', () => {
    const events: Array<Record<string, unknown>> = [
      { id: 'only-id' },
      {},
      { id: 'num', type: 42 },
      { id: 'ws', type: ' ' },
      { action: 'write', file: 'b.py' },
      { kind: 'review' },
      { name: 'tool_x' }
    ]
    const expected = ['only-id', 'event', 'num', 'ws', 'write b.py', 'review', 'tool_x']
    const labeled = alignment({
      rows: events.map((event, index) =>
        row({
          left: event,
          right: null,
          match: 'left_only',
          key: ['k', null],
          explanation: `row ${index}`,
          left_index: index,
          right_index: null
        })
      )
    })
    render(<TrajectoryAlignmentView alignment={labeled} />)

    expected.forEach((label, index) => {
      expect(screen.getByTestId(`alignment-event-left-${index}`)).toHaveTextContent(label)
    })
  })

  it('renders event fields in the detail, stringifying non-strings and skipping missing ones', () => {
    render(<TrajectoryAlignmentView alignment={fixture()} />)

    const failed = within(screen.getByTestId('alignment-detail-left-1'))
    expect(failed.getByText('e3')).toBeInTheDocument()
    expect(failed.getByText('write')).toBeInTheDocument()
    expect(failed.getByText('b.py')).toBeInTheDocument()
    expect(failed.getByText('failed')).toBeInTheDocument()
    expect(failed.getByText('t1')).toBeInTheDocument()
    expect(failed.getByText('12')).toBeInTheDocument()
    expect(failed.getByText('{"code":"boom"}')).toBeInTheDocument()
    expect(screen.getByTestId('alignment-explanation-left-1')).toHaveTextContent(
      'no right counterpart for write b.py'
    )
    expect(screen.getByTestId('alignment-meta-left-1')).toHaveTextContent('match: left_only')

    // Fields the event does not carry are omitted from the detail.
    const plain = within(screen.getByTestId('alignment-detail-left-0'))
    expect(plain.getByText('a.py')).toBeInTheDocument()
    expect(plain.queryByText('status')).not.toBeInTheDocument()
    expect(plain.queryByText('error')).not.toBeInTheDocument()
  })
})
