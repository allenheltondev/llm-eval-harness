/**
 * TrajectoryAlignmentLanes: synchronized lanes with an independent-scrolling
 * toggle, jump-to-divergence/failure/retry highlighting, keyboard-accessible
 * event detail and a stacked narrow-screen view (#125).
 */

import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import TrajectoryAlignmentLanes from '../TrajectoryAlignmentLanes'
import type { TimelineAlignment } from '../TrajectoryAlignmentLanes'

function alignment(overrides: Partial<TimelineAlignment> = {}): TimelineAlignment {
  return {
    rows: [
      {
        left: { id: 'l1', type: 'read', target: 'a.py', status: 'success' },
        right: { id: 'r1', type: 'read', target: 'a.py', status: 'success' },
        match: 'matched',
        key: ['read', 'a.py'],
        ambiguous: false,
        explanation: 'Matched on normalized type+target; the pairing is unambiguous.'
      },
      {
        left: { id: 'l2', type: 'edit', target: 'b.py', status: 'failed', error: 'boom' },
        right: null,
        match: 'left_only',
        key: ['edit', 'b.py'],
        ambiguous: false,
        explanation: 'Left only: no unpaired right event carries normalized key.'
      },
      {
        left: { id: 'l3', type: 'test', target: 'c.py', status: 'retry' },
        right: { id: 'r3', type: 'test', target: 'c.py', status: 'retry' },
        match: 'matched',
        key: ['test', 'c.py'],
        ambiguous: true,
        explanation: 'Ambiguous match on normalized type+target; occurrences pair in order.'
      }
    ],
    first_divergence_index: 1,
    jumps: { first_divergence: 1, failures: [1], retries: [2] },
    lanes: {
      left: { total: 3, matched: 2 },
      right: { total: 2, matched: 2 }
    },
    summary_only: false,
    bounded: { truncated: false, limit: 500, left_total: 3, right_total: 2 },
    explanation: 'Aligned 3 left and 2 right events into 3 rows.',
    ...overrides
  }
}

describe('TrajectoryAlignmentLanes', () => {
  it('renders synchronized lanes, stacked on narrow screens, with unmatched sides empty', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)

    const lanes = screen.getByTestId('alignment-lanes')
    expect(lanes.className).toContain('overflow-y-auto')

    // One row grid per aligned pair: single column (stacked) until md, then two.
    const row = screen.getByTestId('alignment-row-0')
    expect(row.className).toContain('grid-cols-1')
    expect(row.className).toContain('md:grid-cols-2')

    expect(screen.getByTestId('alignment-event-left-0')).toBeInTheDocument()
    expect(screen.getByTestId('alignment-event-right-0')).toBeInTheDocument()
    // The unmatched side is an empty placeholder, never a fabricated event.
    expect(screen.getByTestId('alignment-empty-right-1')).toBeInTheDocument()
    expect(screen.queryByTestId('alignment-event-right-1')).not.toBeInTheDocument()
    expect(screen.getByTestId('alignment-lanes-summary')).toHaveTextContent('Left: 2/3 matched')
  })

  it('switches between synchronized and independent per-lane scrolling', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)

    const toggle = screen.getByTestId('alignment-scroll-toggle')
    expect(toggle).toHaveAttribute('aria-pressed', 'false')
    expect(screen.queryByTestId('lane-left')).not.toBeInTheDocument()

    fireEvent.click(toggle)
    expect(toggle).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByTestId('alignment-lanes')).not.toBeInTheDocument()
    const leftLane = screen.getByTestId('lane-left')
    const rightLane = screen.getByTestId('lane-right')
    expect(leftLane.className).toContain('overflow-y-auto')
    expect(rightLane.className).toContain('overflow-y-auto')
    expect(screen.getByTestId('alignment-event-left-0')).toBeInTheDocument()
    expect(screen.getByTestId('alignment-event-right-0')).toBeInTheDocument()

    // Jumps still highlight the row in independent mode.
    fireEvent.click(screen.getByTestId('alignment-jump-divergence'))
    expect(screen.getByTestId('alignment-cell-left-1')).toHaveAttribute('data-active', 'true')
    expect(screen.getByTestId('alignment-cell-right-1')).toHaveAttribute('data-active', 'true')

    fireEvent.click(toggle)
    expect(toggle).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByTestId('alignment-lanes')).toBeInTheDocument()
  })

  it('jumps to the first divergence and highlights only that row', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)

    expect(screen.getByTestId('alignment-row-1')).toHaveAttribute('data-active', 'false')
    fireEvent.click(screen.getByTestId('alignment-jump-divergence'))
    expect(screen.getByTestId('alignment-row-1')).toHaveAttribute('data-active', 'true')
    expect(screen.getByTestId('alignment-row-1')).toHaveAttribute('aria-current', 'true')
    expect(screen.getByTestId('alignment-row-0')).toHaveAttribute('data-active', 'false')
    expect(screen.getByTestId('alignment-row-2')).toHaveAttribute('data-active', 'false')
  })

  it('jumps to failures and retries', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)

    fireEvent.click(screen.getByTestId('alignment-jump-failures'))
    expect(screen.getByTestId('alignment-row-1')).toHaveAttribute('data-active', 'true')

    fireEvent.click(screen.getByTestId('alignment-jump-retries'))
    expect(screen.getByTestId('alignment-row-2')).toHaveAttribute('data-active', 'true')
    expect(screen.getByTestId('alignment-row-1')).toHaveAttribute('data-active', 'false')
  })

  it('scrolls the jumped-to row into view when the browser supports it', () => {
    // jsdom has no scrollIntoView; stub it to verify the jump scrolls.
    const scrollIntoView = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoView
    try {
      render(<TrajectoryAlignmentLanes alignment={alignment()} />)
      fireEvent.click(screen.getByTestId('alignment-jump-divergence'))
      expect(scrollIntoView).toHaveBeenCalledWith({ block: 'nearest' })
    } finally {
      Reflect.deleteProperty(Element.prototype, 'scrollIntoView')
    }
  })

  it('disables jump buttons when there is nothing to jump to', () => {
    render(
      <TrajectoryAlignmentLanes
        alignment={alignment({
          first_divergence_index: null,
          jumps: { first_divergence: null, failures: [], retries: [] }
        })}
      />
    )

    expect(screen.getByTestId('alignment-jump-divergence')).toBeDisabled()
    expect(screen.getByTestId('alignment-jump-failures')).toBeDisabled()
    expect(screen.getByTestId('alignment-jump-retries')).toBeDisabled()
  })

  it('expands keyboard-accessible event detail on click and closes it again', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)

    const button = screen.getByTestId('alignment-event-left-1')
    // A native button: focusable and activatable with Enter/Space.
    expect(button.tagName).toBe('BUTTON')
    expect(button).toHaveAttribute('type', 'button')
    expect(button).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByTestId('alignment-detail-left-1')).not.toBeInTheDocument()

    fireEvent.click(button)
    expect(screen.getByTestId('alignment-event-left-1')).toHaveAttribute('aria-expanded', 'true')
    const detail = screen.getByTestId('alignment-detail-left-1')
    expect(detail).toHaveTextContent('boom')
    expect(detail).toHaveTextContent('b.py')
    expect(detail).toHaveTextContent('failed')
    expect(screen.getByTestId('alignment-event-left-1')).toHaveAttribute(
      'aria-controls',
      'alignment-detail-left-1'
    )

    fireEvent.click(screen.getByTestId('alignment-event-left-1'))
    expect(screen.getByTestId('alignment-event-left-1')).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByTestId('alignment-detail-left-1')).not.toBeInTheDocument()
  })

  it('shows explanations for unmatched and ambiguous rows only', () => {
    render(<TrajectoryAlignmentLanes alignment={alignment()} />)

    expect(screen.getByTestId('alignment-row-explanation-1')).toHaveTextContent('Left only')
    expect(screen.getByTestId('alignment-row-explanation-2')).toHaveTextContent('Ambiguous')
    expect(screen.queryByTestId('alignment-row-explanation-0')).not.toBeInTheDocument()
    expect(screen.getByTestId('alignment-explanation')).toHaveTextContent('Aligned 3 left')
  })

  it('shows summary-only and bounded notes when present', () => {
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
    expect(screen.getByTestId('alignment-bounded-note')).toHaveTextContent('900')
    expect(screen.getByTestId('alignment-bounded-note')).toHaveTextContent('800')
  })
})
