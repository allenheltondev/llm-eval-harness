/**
 * TrajectoryAlignmentLanes: synchronized lanes of an aligned pair of
 * timelines, with independent scrolling, jump targets and keyboard-accessible
 * event detail (#125).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import type { TrajectoryAlignment, TrajectoryAlignmentRow } from '../../api'

import TrajectoryAlignmentLanes from '../TrajectoryAlignmentLanes'

function row(overrides: Partial<TrajectoryAlignmentRow> = {}): TrajectoryAlignmentRow {
  return {
    left: { id: 'l1', type: 'read', path: 'src/a.py', status: 'success' },
    right: { id: 'r1', type: 'read', path: 'src/a.py', status: 'success' },
    match: 'matched',
    key: ['read', 'src/a.py'],
    ambiguous: false,
    explanation: 'Matched on normalized type and target.',
    ...overrides
  }
}

function alignment(overrides: Partial<TrajectoryAlignment> = {}): TrajectoryAlignment {
  return {
    rows: [
      row(),
      row({
        left: { id: 'l2', type: 'test', target: 'tests/a.py', status: 'failed' },
        right: null,
        match: 'left_only',
        key: ['test', 'tests/a.py'],
        explanation: 'No event with this normalized type and target on the right lane.'
      }),
      row({
        left: null,
        right: { id: 'r3', type: 'edit', path: 'src/b.py', status: 'success' },
        match: 'right_only',
        key: ['edit', 'src/b.py'],
        explanation: 'No event with this normalized type and target on the left lane.'
      })
    ],
    first_divergence_index: 1,
    jumps: { first_divergence: 1, failures: [1], retries: [2] },
    lanes: {
      left: { total: 2, matched: 1 },
      right: { total: 2, matched: 1 }
    },
    summary_only: false,
    bounded: { truncated: false, limit: 500, left_total: 2, right_total: 2 },
    explanation: 'Lanes are aligned by normalized type+target.',
    ...overrides
  }
}

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn()
})

describe('TrajectoryAlignmentLanes', () => {
  it('renders synchronized lanes with every row and its match status', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)
    expect(screen.getByTestId('alignment-shared-scroll')).toBeInTheDocument()
    expect(screen.getByTestId('alignment-row-0')).toHaveAttribute('data-match', 'matched')
    expect(screen.getByTestId('alignment-row-1')).toHaveAttribute('data-match', 'left_only')
    expect(screen.getByTestId('alignment-row-2')).toHaveAttribute('data-match', 'right_only')
    expect(screen.getByTestId('alignment-event-0-left')).toHaveTextContent('read')
    expect(screen.getByTestId('alignment-event-0-right')).toHaveTextContent('src/a.py')
    // Unmatched sides are preserved as empty cells, not dropped.
    expect(screen.getByTestId('alignment-no-event-1-right')).toBeInTheDocument()
    expect(screen.getByTestId('alignment-no-event-2-left')).toBeInTheDocument()
    expect(screen.getByTestId('alignment-lane-totals')).toHaveTextContent('Left: 1 of 2 matched')
  })

  it('stacks lanes on narrow screens via responsive grid classes', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)
    const shared = screen.getByTestId('alignment-shared-scroll')
    expect(shared.querySelector('.grid-cols-1')).not.toBeNull()
    expect(shared.innerHTML).toContain('md:grid-cols')
  })

  it('toggles independent scrolling into two separately scrolling lanes', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)
    const toggle = screen.getByTestId('alignment-independent-toggle')
    expect(toggle).not.toBeChecked()
    fireEvent.click(toggle)
    expect(toggle).toBeChecked()
    expect(screen.queryByTestId('alignment-shared-scroll')).not.toBeInTheDocument()
    const left = screen.getByTestId('alignment-lane-left')
    const right = screen.getByTestId('alignment-lane-right')
    expect(left.className).toContain('overflow-y-auto')
    expect(right.className).toContain('overflow-y-auto')
    expect(screen.getByTestId('alignment-row-0-left')).toBeInTheDocument()
    expect(screen.getByTestId('alignment-row-0-right')).toBeInTheDocument()
    // Back to synchronized scrolling.
    fireEvent.click(toggle)
    expect(screen.getByTestId('alignment-shared-scroll')).toBeInTheDocument()
  })

  it('jumps to the first divergence, failures and retries', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)
    fireEvent.click(screen.getByTestId('alignment-jump-divergence'))
    expect(screen.getByTestId('alignment-row-1')).toHaveAttribute('data-highlighted', 'true')
    expect(Element.prototype.scrollIntoView).toHaveBeenCalled()

    fireEvent.click(screen.getByTestId('alignment-jump-failures'))
    expect(screen.getByTestId('alignment-row-1')).toHaveAttribute('data-highlighted', 'true')

    fireEvent.click(screen.getByTestId('alignment-jump-retries'))
    expect(screen.getByTestId('alignment-row-2')).toHaveAttribute('data-highlighted', 'true')
  })

  it('disables jump buttons when there is nothing to jump to', () => {
    render(
      <TrajectoryAlignmentLanes
        alignment={alignment({
          rows: [row()],
          first_divergence_index: null,
          jumps: { first_divergence: null, failures: [], retries: [] }
        })}
      />
    )
    expect(screen.getByTestId('alignment-jump-divergence')).toBeDisabled()
    expect(screen.getByTestId('alignment-jump-failures')).toBeDisabled()
    expect(screen.getByTestId('alignment-jump-retries')).toBeDisabled()
  })

  it('opens event detail by click and by keyboard, with aria state', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)
    const button = screen.getByTestId('alignment-event-0-left')
    expect(button).toHaveAttribute('aria-expanded', 'false')

    fireEvent.click(button)
    expect(button).toHaveAttribute('aria-expanded', 'true')
    const detail = screen.getByTestId('alignment-detail')
    expect(detail).toHaveTextContent('l1')
    expect(detail).toHaveTextContent('Matched on normalized type and target.')
    expect(button).toHaveAttribute('aria-controls', detail.id)

    // Keyboard: Enter toggles the detail closed again.
    fireEvent.keyDown(button, { key: 'Enter' })
    expect(button).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByTestId('alignment-detail')).not.toBeInTheDocument()

    // Space opens it again.
    fireEvent.keyDown(button, { key: ' ' })
    expect(button).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByTestId('alignment-detail')).toBeInTheDocument()
  })

  it('shows failure and error detail for a failed event', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)
    fireEvent.click(screen.getByTestId('alignment-event-1-left'))
    const detail = screen.getByTestId('alignment-detail')
    expect(detail).toHaveTextContent('failed')
    expect(detail).toHaveTextContent('left only')
  })

  it('shows the summary-only note and the bounded note when they apply', () => {
    render(
      <TrajectoryAlignmentLanes
        alignment={alignment({
          summary_only: true,
          bounded: { truncated: true, limit: 500, left_total: 900, right_total: 800 }
        })}
      />
    )
    expect(screen.getByTestId('alignment-summary-note')).toHaveTextContent(
      'no action sequence is inferred from counts'
    )
    expect(screen.getByTestId('alignment-bounded-note')).toHaveTextContent('900 left')
    expect(screen.getByTestId('alignment-lane-totals')).toHaveTextContent('(900 recorded)')
  })

  it('renders an empty state when there are no rows', () => {
    render(
      <TrajectoryAlignmentLanes
        alignment={alignment({
          rows: [],
          first_divergence_index: null,
          jumps: { first_divergence: null, failures: [], retries: [] },
          lanes: { left: { total: 0, matched: 0 }, right: { total: 0, matched: 0 } }
        })}
      />
    )
    expect(screen.getByTestId('alignment-empty')).toHaveTextContent('No events to align.')
  })
})
