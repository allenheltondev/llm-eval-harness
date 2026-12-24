/**
 * OptimizeBacktestPanel: the chronological split control, training/held-out
 * dates, detections/misses/exclusions with evaluation links, and the
 * historical-estimate labelling (#118).
 */

import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import type { OptimizeBacktestResult } from '../../../api'

const OptimizeBacktestPanel = (await import('../OptimizeBacktestPanel')).default

function result(overrides: Partial<OptimizeBacktestResult> = {}): OptimizeBacktestResult {
  return {
    split_at: '2026-06-01T00:00:00Z',
    training: {
      count: 2,
      comparison_ids: ['t1', 't2'],
      from: '2026-01-01T00:00:00Z',
      to: '2026-03-01T00:00:00Z'
    },
    heldout: {
      count: 2,
      comparison_ids: ['h1', 'h2'],
      from: '2026-07-01T00:00:00Z',
      to: '2026-08-01T00:00:00Z'
    },
    feasible: true,
    selection: {
      feasible: true,
      selected_ids: ['refund'],
      selected: [
        { id: 'refund', reason: 'distinct_regression_detection', tags: ['billing'], cost_usd: 0.1, runtime_s: 5 }
      ],
      omitted: [{ id: 'hours', reason: 'no_marginal_detection' }],
      reasons: []
    },
    reasons: [],
    constraints: {
      max_cases: null,
      max_cost_usd: null,
      max_runtime_s: null,
      pinned_ids: [],
      required_tags: []
    },
    exclusions: [
      { evaluation_id: 'bad', reason: 'no_paired_outcomes', link: '#/evals/bad' },
      { evaluation_id: null, reason: 'restricted' }
    ],
    heldout_results: {
      regressions_total: 2,
      detected: 1,
      missed: 1,
      detection_rate: 0.5,
      detected_comparison_ids: ['h1'],
      missed_comparison_ids: ['h2'],
      missed_links: [{ evaluation_id: 'h2', link: '#/evals/h2' }],
      detected_links: [{ evaluation_id: 'h1', link: '#/evals/h1' }]
    },
    label: 'historical estimate',
    is_estimate: true,
    ...overrides
  }
}

describe('OptimizeBacktestPanel', () => {
  it('shows an empty state before any result', () => {
    render(<OptimizeBacktestPanel result={null} splitAt="2026-06-01" onSplitAtChange={() => {}} />)
    expect(screen.getByText(/No backtest yet/)).toBeInTheDocument()
  })

  it('reports split changes through the chronological split control', () => {
    const onSplitAtChange = vi.fn()
    render(
      <OptimizeBacktestPanel result={null} splitAt="2026-06-01" onSplitAtChange={onSplitAtChange} />
    )
    fireEvent.change(screen.getByTestId('backtest-split-at'), {
      target: { value: '2026-07-01' }
    })
    expect(onSplitAtChange).toHaveBeenCalledWith('2026-07-01')
  })

  it('shows training and held-out dates with the estimate label', () => {
    render(<OptimizeBacktestPanel result={result()} splitAt="2026-06-01" onSplitAtChange={() => {}} />)
    expect(screen.getByTestId('backtest-training')).toHaveTextContent(
      'Training: 2 comparisons, 2026-01-01T00:00:00Z → 2026-03-01T00:00:00Z'
    )
    expect(screen.getByTestId('backtest-heldout')).toHaveTextContent(
      'Held-out: 2 comparisons, 2026-07-01T00:00:00Z → 2026-08-01T00:00:00Z'
    )
    expect(screen.getByTestId('backtest-estimate')).toHaveTextContent('historical estimate')
    expect(screen.getByTestId('backtest-selection')).toHaveTextContent('refund')
  })

  it('links detections, misses and exclusions to their evaluations', () => {
    render(<OptimizeBacktestPanel result={result()} splitAt="2026-06-01" onSplitAtChange={() => {}} />)
    const detected = screen.getByTestId('backtest-detected')
    expect(detected).toHaveTextContent('h1')
    expect(detected.querySelector('a')).toHaveAttribute('href', '#/evals/h1')

    const missed = screen.getByTestId('backtest-missed')
    expect(missed).toHaveTextContent('h2')
    expect(missed.querySelector('a')).toHaveAttribute('href', '#/evals/h2')

    const exclusions = screen.getByTestId('backtest-exclusions')
    expect(exclusions).toHaveTextContent('no_paired_outcomes')
    expect(exclusions).toHaveTextContent('restricted')
    expect(exclusions.querySelector('a')).toHaveAttribute('href', '#/evals/bad')
    // The restricted row carries no id and no link.
    expect(exclusions.querySelectorAll('a')).toHaveLength(1)

    expect(screen.getByTestId('backtest-heldout-results')).toHaveTextContent(
      'detection rate 50%'
    )
  })

  it('marks a zero denominator as n/a and flags insufficient history', () => {
    const zeroDenominator = result({
      heldout_results: {
        regressions_total: 0,
        detected: 0,
        missed: 0,
        detection_rate: null,
        detected_comparison_ids: [],
        missed_comparison_ids: [],
        missed_links: []
      }
    })
    const { rerender } = render(
      <OptimizeBacktestPanel result={zeroDenominator} splitAt="2026-06-01" onSplitAtChange={() => {}} />
    )
    expect(screen.getByTestId('backtest-heldout-results')).toHaveTextContent(
      'n/a (no held-out regressions)'
    )

    rerender(
      <OptimizeBacktestPanel
        result={result({
          feasible: false,
          reasons: [{ code: 'insufficient_history', message: 'no training' }],
          selection: {
            feasible: false,
            selected_ids: [],
            selected: [],
            omitted: [],
            reasons: [{ code: 'insufficient_history' }]
          }
        })}
        splitAt="2026-06-01"
        onSplitAtChange={() => {}}
      />
    )
    expect(screen.getByTestId('backtest-insufficient')).toBeInTheDocument()
    expect(screen.getByTestId('backtest-selection')).toHaveTextContent('No feasible selection')
  })

  it('shows an error alert when the backtest failed', () => {
    render(
      <OptimizeBacktestPanel
        result={null}
        splitAt="2026-06-01"
        onSplitAtChange={() => {}}
        error="boom"
      />
    )
    expect(screen.getByTestId('backtest-error')).toHaveTextContent('boom')
  })
})
