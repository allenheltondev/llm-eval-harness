/**
 * OptimizeBacktestPanel: chronological split control, training/held-out dates,
 * detections/misses/exclusions with evaluation links, estimate labelling (#118).
 */

import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import type { BacktestResult } from '../OptimizeBacktestPanel'
import { OptimizeBacktestPanel } from '../OptimizeBacktestPanel'

function backtestResult(overrides: Partial<BacktestResult> = {}): BacktestResult {
  return {
    split_at: '2026-12-01T00:00:00+00:00',
    training: {
      count: 2,
      comparison_ids: ['train-1', 'train-2'],
      from: '2026-11-01T00:00:00+00:00',
      to: '2026-11-15T00:00:00+00:00'
    },
    heldout: {
      count: 2,
      comparison_ids: ['held-1', 'held-2'],
      from: '2026-12-10T00:00:00+00:00',
      to: '2026-12-11T00:00:00+00:00'
    },
    feasible: true,
    selection: {
      feasible: true,
      selected_ids: ['a'],
      selected: [{ id: 'a', reason: 'distinct_regression_detection' }],
      omitted: [{ id: 'b', reason: 'no_marginal_detection' }],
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
    exclusions: [],
    heldout_results: {
      regressions_total: 2,
      detected: 1,
      missed: 1,
      detection_rate: 0.5,
      detected_comparison_ids: ['held-1'],
      missed_comparison_ids: ['held-2'],
      missed_links: [{ evaluation_id: 'held-2', link: '#/evals/held-2' }],
      comparisons: [
        {
          evaluation_id: 'held-1',
          link: '#/evals/held-1',
          ts: '2026-12-10T00:00:00+00:00',
          regression_case_ids: ['a'],
          detected_case_ids: ['a'],
          missed_case_ids: [],
          detected: true
        },
        {
          evaluation_id: 'held-2',
          link: '#/evals/held-2',
          ts: '2026-12-11T00:00:00+00:00',
          regression_case_ids: ['b'],
          detected_case_ids: [],
          missed_case_ids: ['b'],
          detected: false
        }
      ]
    },
    selected_ids: ['a'],
    label: 'historical estimate',
    is_estimate: true,
    ...overrides
  }
}

function renderPanel(result: BacktestResult | null, props: Record<string, unknown> = {}) {
  const onSplitAtChange = vi.fn()
  render(
    <OptimizeBacktestPanel
      result={result}
      splitAt="2026-12-01T00:00"
      onSplitAtChange={onSplitAtChange}
      {...props}
    />
  )
  return onSplitAtChange
}

describe('OptimizeBacktestPanel', () => {
  it('shows the split control and reports changes', () => {
    const onSplitAtChange = renderPanel(backtestResult())
    const input = screen.getByTestId('backtest-split-at')
    expect(input).toHaveValue('2026-12-01T00:00')
    fireEvent.change(input, { target: { value: '2026-11-20T00:00' } })
    expect(onSplitAtChange).toHaveBeenCalledWith('2026-11-20T00:00')
  })

  it('shows training and held-out dates', () => {
    renderPanel(backtestResult())
    expect(screen.getByTestId('backtest-training')).toHaveTextContent(
      'Training: 2 comparisons · 2026-11-01T00:00:00+00:00 to 2026-11-15T00:00:00+00:00'
    )
    expect(screen.getByTestId('backtest-heldout')).toHaveTextContent(
      'Held-out: 2 comparisons · 2026-12-10T00:00:00+00:00 to 2026-12-11T00:00:00+00:00'
    )
  })

  it('labels the results as a historical estimate', () => {
    renderPanel(backtestResult())
    expect(screen.getByTestId('backtest-estimate-label')).toHaveTextContent(
      'historical estimate'
    )
  })

  it('shows detections and misses with evaluation links', () => {
    renderPanel(backtestResult())
    expect(screen.getByTestId('backtest-detection-rate')).toHaveTextContent(
      'Detection rate: 0.5'
    )
    const detected = screen.getByTestId('backtest-detected-held-1')
    expect(detected.querySelector('a')).toHaveAttribute('href', '#/evals/held-1')
    const missed = screen.getByTestId('backtest-missed-held-2')
    expect(missed.querySelector('a')).toHaveAttribute('href', '#/evals/held-2')
    expect(screen.getByTestId('backtest-row-held-2')).toHaveTextContent('b')
    expect(screen.getByTestId('backtest-selection')).toHaveTextContent('Selected cases: a')
    expect(screen.getByTestId('backtest-selection')).toHaveTextContent(
      'omitted: b (no_marginal_detection)'
    )
  })

  it('says the detection rate is undefined when there are no held-out regressions', () => {
    const result = backtestResult()
    result.heldout_results = {
      ...result.heldout_results,
      regressions_total: 0,
      detected: 0,
      missed: 0,
      detection_rate: null,
      detected_comparison_ids: [],
      missed_comparison_ids: [],
      missed_links: [],
      comparisons: []
    }
    renderPanel(result)
    expect(screen.getByTestId('backtest-detection-rate')).toHaveTextContent(
      'No held-out regressions'
    )
  })

  it('shows reasons and an empty selection when the backtest is infeasible', () => {
    const result = backtestResult({
      feasible: false,
      selection: {
        feasible: false,
        selected_ids: [],
        selected: [],
        omitted: [],
        reasons: [{ code: 'insufficient_history', message: 'No held-out comparisons.' }]
      },
      reasons: [{ code: 'insufficient_history', message: 'No held-out comparisons.' }],
      selected_ids: []
    })
    result.training = { count: 1, comparison_ids: ['train-1'], from: '2026-11-01T00:00:00+00:00', to: '2026-11-01T00:00:00+00:00' }
    result.heldout = { count: 0, comparison_ids: [], from: null, to: null }
    renderPanel(result)
    expect(screen.getByTestId('backtest-reasons')).toHaveTextContent('insufficient_history')
    expect(screen.getByTestId('backtest-reasons')).toHaveTextContent('No held-out comparisons.')
    expect(screen.getByTestId('backtest-selection')).toHaveTextContent('none')
    expect(screen.getByTestId('backtest-heldout')).toHaveTextContent('no comparisons')
  })

  it('links exclusions but never leaks a restricted comparison identity', () => {
    const result = backtestResult({
      exclusions: [
        { evaluation_id: 'bad', reason: 'no_paired_outcomes', link: '#/evals/bad' },
        { evaluation_id: null, reason: 'restricted' }
      ]
    })
    renderPanel(result)
    const exclusions = screen.getByTestId('backtest-exclusions')
    expect(exclusions.querySelector('a')).toHaveAttribute('href', '#/evals/bad')
    expect(exclusions).toHaveTextContent('no_paired_outcomes')
    expect(exclusions).toHaveTextContent('restricted')
    expect(screen.queryByText('secret')).not.toBeInTheDocument()
  })

  it('shows an empty state, a loading hint and an error', () => {
    const { rerender } = render(
      <OptimizeBacktestPanel
        result={null}
        splitAt="2026-12-01T00:00"
        onSplitAtChange={() => {}}
      />
    )
    expect(screen.getByText(/No backtest yet/)).toBeInTheDocument()

    rerender(
      <OptimizeBacktestPanel
        result={null}
        splitAt="2026-12-01T00:00"
        onSplitAtChange={() => {}}
        loading
      />
    )
    expect(screen.getByTestId('backtest-loading')).toBeInTheDocument()

    rerender(
      <OptimizeBacktestPanel
        result={null}
        splitAt="2026-12-01T00:00"
        onSplitAtChange={() => {}}
        error="boom"
      />
    )
    expect(screen.getByTestId('backtest-error')).toHaveTextContent('boom')
  })
})
