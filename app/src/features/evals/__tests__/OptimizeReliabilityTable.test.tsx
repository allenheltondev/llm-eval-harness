/**
 * OptimizeReliabilityTable: sortable case table, row detail with failure
 * patterns and unique regressions, overlap with denominators, and the
 * missing-not-zero rules for cost and duration (#116).
 */

import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import type { OptimizeCaseReliability, OptimizeReliability } from '../../../api'
import OptimizeReliabilityTable, { formatDelta, formatRate } from '../OptimizeReliabilityTable'

function caseRow(
  overrides: Partial<OptimizeCaseReliability> & { id: string }
): OptimizeCaseReliability {
  return {
    tags: [],
    category: null,
    critical: false,
    evidence: {
      comparisons: 4,
      paired: 4,
      reference: 4,
      candidate: 4,
      errors: 0,
      missing: 0,
      low_evidence: false
    },
    pass_rate: {
      reference: { passed: 4, denominator: 4, rate: 1 },
      candidate: { passed: 2, denominator: 4, rate: 0.5 }
    },
    arm_difference: -0.5,
    repeat_disagreement: { disagreements: 0, observations: 0, rate: null },
    cost: { total: null, mean: null, denominator: 0, missing: 4 },
    duration: { total: null, mean: null, denominator: 0, missing: 4 },
    regressions: { caught: 0, unique: 0, comparison_ids: [], unique_comparison_ids: [] },
    failure_patterns: [],
    ...overrides
  }
}

function summary(overrides: Partial<OptimizeReliability> = {}): OptimizeReliability {
  const refund = caseRow({
    id: 'refund',
    category: 'billing',
    critical: true,
    tags: ['billing'],
    regressions: {
      caught: 2,
      unique: 1,
      comparison_ids: ['ref-1 vs cand-1', 'ref-1 vs cand-2'],
      unique_comparison_ids: ['ref-1 vs cand-2']
    },
    failure_patterns: [
      {
        pattern: 'api_key=[redacted] rejected the answer',
        count: 2,
        comparison_ids: ['ref-1 vs cand-1', 'ref-1 vs cand-2']
      }
    ],
    repeat_disagreement: { disagreements: 1, observations: 4, rate: 0.25 },
    cost: { total: 0.04, mean: 0.02, denominator: 2, missing: 2 }
  })
  const hours = caseRow({
    id: 'hours',
    evidence: {
      comparisons: 2,
      paired: 2,
      reference: 2,
      candidate: 2,
      errors: 0,
      missing: 0,
      low_evidence: true
    },
    pass_rate: {
      reference: { passed: 2, denominator: 2, rate: 1 },
      candidate: { passed: 1, denominator: 2, rate: 0.5 }
    },
    arm_difference: -0.5,
    regressions: {
      caught: 1,
      unique: 0,
      comparison_ids: ['ref-1 vs cand-1'],
      unique_comparison_ids: []
    }
  })
  return {
    cases: [refund, hours],
    overlap: [
      {
        left: 'hours',
        right: 'refund',
        shared_denominator: 2,
        both_caught: 1,
        only_left: 0,
        only_right: 1,
        jaccard: 0.5
      }
    ],
    exclusions: [{ evaluation_id: null, reason: 'restricted', message: 'hidden' }],
    sort: { by: 'id', descending: false },
    totals: { cases: 2, comparisons: 4, excluded: 1, regressions: 3 },
    source: null,
    reference_arm: 'reference',
    candidate_arm: 'candidate',
    truncated: false,
    ...overrides
  }
}

function renderTable(data = summary()) {
  const onSort = vi.fn()
  render(<OptimizeReliabilityTable summary={data} onSort={onSort} />)
  return { onSort }
}

describe('formatting', () => {
  it('shows rates as whole percentages and a dash without a verdict', () => {
    expect(formatRate(0.5)).toBe('50%')
    expect(formatRate(2 / 3)).toBe('67%')
    expect(formatRate(null)).toBe('—')
  })

  it('signs a difference in points and keeps zero unsigned', () => {
    expect(formatDelta(-0.25)).toBe('-25 pts')
    expect(formatDelta(0.1)).toBe('+10 pts')
    expect(formatDelta(0)).toBe('0 pts')
    expect(formatDelta(null)).toBe('—')
  })
})

describe('OptimizeReliabilityTable', () => {
  it('shows one row per case with evidence, rates and regressions', () => {
    renderTable()
    const refund = screen.getByTestId('reliability-row-refund')
    expect(within(refund).getByText('critical')).toBeInTheDocument()
    expect(within(refund).getByText('billing', { selector: 'span' })).toBeInTheDocument()
    expect(within(refund).getByText('4 paired / 4')).toBeInTheDocument()
    expect(within(refund).getByTestId('reliability-candidate-rate-refund')).toHaveTextContent(
      '50% (2/4)'
    )
    expect(within(refund).getByText('2')).toBeInTheDocument()
    expect(within(refund).getByText('1 unique')).toBeInTheDocument()
    expect(within(refund).getByText('-50 pts')).toBeInTheDocument()
    expect(within(refund).getByText('1 of 4')).toBeInTheDocument()
  })

  it('marks sparse evidence instead of hiding it', () => {
    renderTable()
    expect(screen.getByTestId('reliability-low-hours')).toHaveTextContent('low evidence')
    expect(screen.queryByTestId('reliability-low-refund')).not.toBeInTheDocument()
  })

  it('shows missing cost as a dash with its missing count, never as zero or free', () => {
    renderTable()
    const hours = screen.getByTestId('reliability-row-hours')
    expect(within(hours).getAllByText('—').length).toBeGreaterThan(0)
    // Cost and duration are each missing for all four comparisons.
    expect(within(hours).getAllByText('4 missing')).toHaveLength(2)
    expect(within(hours).queryByText('$0.0000')).not.toBeInTheDocument()
    expect(
      within(screen.getByTestId('reliability-row-refund')).getByText('$0.0200')
    ).toBeInTheDocument()
  })

  it('asks the server to sort when a header is pressed, with the direction to run', () => {
    // The summary's own sort is id ascending, so pressing Case again flips it,
    // and pressing another column starts it highest first.
    const { onSort } = renderTable()
    fireEvent.click(screen.getByTestId('reliability-sort-regressions_caught'))
    expect(onSort).toHaveBeenLastCalledWith('regressions_caught', true)
    fireEvent.click(screen.getByTestId('reliability-sort-id'))
    expect(onSort).toHaveBeenLastCalledWith('id', true)
  })

  it('reports the active sort with aria-sort and an arrow', () => {
    renderTable(summary({ sort: { by: 'candidate_pass_rate', descending: true } }))
    const header = screen.getByTestId('reliability-sort-candidate_pass_rate').closest('th')
    expect(header).toHaveAttribute('aria-sort', 'descending')
    expect(screen.getByTestId('reliability-sort-candidate_pass_rate')).toHaveTextContent('↓')
    expect(screen.getByTestId('reliability-sort-id').closest('th')).toHaveAttribute(
      'aria-sort',
      'none'
    )
  })

  it('opens a row to show failure patterns and the regressions only it catches', () => {
    renderTable()
    const open = screen.getByTestId('reliability-open-refund')
    expect(open).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(open)
    expect(open).toHaveAttribute('aria-expanded', 'true')
    const detail = screen.getByTestId('reliability-detail-refund')
    expect(within(detail).getByTestId('reliability-unique-refund')).toHaveTextContent(
      'ref-1 vs cand-2'
    )
    expect(within(detail).getByTestId('reliability-patterns-refund')).toHaveTextContent(
      'api_key=[redacted] rejected the answer'
    )
    expect(within(detail).getByText('× 2')).toBeInTheDocument()
    fireEvent.click(open)
    expect(screen.queryByTestId('reliability-detail-refund')).not.toBeInTheDocument()
  })

  it('shows what the row overlaps with, with its denominators', () => {
    renderTable()
    fireEvent.click(screen.getByTestId('reliability-open-hours'))
    const detail = screen.getByTestId('reliability-detail-hours')
    expect(within(detail).getByTestId('reliability-case-overlap-hours')).toHaveTextContent(
      'refund: shared 2 · both 1 · only this 0 · only other 1 · Jaccard 0.50'
    )
  })

  it('shows the overlap table only for pairs that catch something, with denominators', () => {
    renderTable()
    const table = screen.getByTestId('reliability-overlap')
    expect(table).toHaveTextContent('hours × refund')
    expect(table).toHaveTextContent('0.50')
    expect(screen.queryByTestId('reliability-overlap-empty')).not.toBeInTheDocument()
  })

  it('says so when no regressions means there is no overlap', () => {
    const quiet = caseRow({ id: 'a' })
    renderTable(
      summary({
        cases: [quiet, caseRow({ id: 'b' })],
        overlap: [
          {
            left: 'a',
            right: 'b',
            shared_denominator: 4,
            both_caught: 0,
            only_left: 0,
            only_right: 0,
            jaccard: null
          }
        ],
        exclusions: [],
        totals: { cases: 2, comparisons: 4, excluded: 0, regressions: 0 }
      })
    )
    expect(screen.getByTestId('reliability-overlap-empty')).toBeInTheDocument()
    expect(screen.queryByTestId('reliability-overlap')).not.toBeInTheDocument()
    expect(screen.getByTestId('reliability-summary')).toHaveTextContent(
      '4 comparisons · 0 regressions · 2 cases'
    )
    fireEvent.click(screen.getByTestId('reliability-open-a'))
    expect(screen.getByText('No regressions caught.')).toBeInTheDocument()
    expect(
      screen.getByText("No failure reasons recorded for this case's failures.")
    ).toBeInTheDocument()
  })

  it('names the comparisons excluded and why, without their ids', () => {
    renderTable(
      summary({
        exclusions: [
          { evaluation_id: null, reason: 'restricted', message: 'hidden' },
          { evaluation_id: null, reason: 'restricted', message: 'hidden' }
        ],
        totals: { cases: 2, comparisons: 4, excluded: 2, regressions: 3 }
      })
    )
    expect(screen.getByTestId('reliability-summary')).toHaveTextContent(
      '2 comparisons excluded (2 restricted)'
    )
  })

  it('renders an empty state when the suite has no cases', () => {
    renderTable(summary({ cases: [], overlap: [] }))
    expect(screen.getByText('No cases')).toBeInTheDocument()
    expect(screen.queryByTestId('reliability-table')).not.toBeInTheDocument()
  })
})
