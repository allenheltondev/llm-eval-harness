/**
 * OptimizeBacktestPanel: the split control, both sides' dates, what the
 * held-out side caught, missed and excluded (each with its link), and that
 * every figure reads as an estimate (#118).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { OptimizeBacktest, OptimizeHistoryPreview } from '../../../api'

const backtestMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: { ...actual.api.evaluations, optimizeBacktest: backtestMock }
    }
  }
})

const { default: OptimizeBacktestPanel, defaultSplit } = await import('../OptimizeBacktestPanel')

function entry(evaluation_id: string, ts: string, arm = 'candidate') {
  return {
    evaluation_id,
    ts,
    arm,
    status: 'completed',
    repeats: 1,
    cases: [],
    counts: { passed: 1, failed: 1, error: 0, missing: 0 }
  }
}

function history(overrides: Partial<OptimizeHistoryPreview> = {}): OptimizeHistoryPreview {
  return {
    source: {
      suite_name: 'support',
      definition_fingerprint: 'abc',
      case_ids: ['hours', 'refund'],
      pass_threshold: 0.7,
      rubric_fingerprint: 'def',
      canonical_evaluation_id: 'cand-3'
    },
    window: { since: null, until: null },
    compatible: [
      entry('ref-1', '2026-11-01T09:00:00Z', 'reference'),
      entry('cand-1', '2026-11-01T10:00:00Z'),
      entry('cand-2', '2026-11-10T10:00:00Z'),
      entry('ref-2', '2026-11-20T09:00:00Z', 'reference'),
      entry('cand-3', '2026-11-20T10:00:00Z')
    ],
    exclusions: [],
    arms: [],
    truncated: false,
    ...overrides
  }
}

function backtest(overrides: Partial<OptimizeBacktest> = {}): OptimizeBacktest {
  return {
    suite_name: 'support',
    reference_arm: 'reference',
    candidate_arm: 'candidate',
    split_at: '2026-11-15T00:00:00+00:00',
    training: {
      count: 1,
      comparison_ids: ['cand-1'],
      from: '2026-11-01T10:00:00+00:00',
      to: '2026-11-01T10:00:00+00:00'
    },
    heldout: {
      count: 3,
      comparison_ids: ['cand-7', 'cand-8', 'cand-9'],
      from: '2026-11-16T10:00:00+00:00',
      to: '2026-11-20T10:00:00+00:00'
    },
    feasible: true,
    reasons: [],
    selection: {
      selected_ids: ['refund'],
      selected: [
        {
          id: 'refund',
          reason: 'distinct_regression_detection',
          tags: [],
          cost_usd: 0.04,
          runtime_s: 5
        }
      ],
      omitted: [{ id: 'hours', reason: 'no_marginal_detection' }],
      totals: { case_count: 1, cost_usd: 0.04, runtime_s: 5 }
    },
    exclusions: [],
    heldout_results: {
      regressions_total: 2,
      detected: 1,
      missed: 1,
      detection_rate: 0.5,
      detected_comparison_ids: ['cand-7'],
      missed_comparison_ids: ['cand-9'],
      missed_links: [{ evaluation_id: 'cand-9', link: '#/evals/cand-9' }],
      regressions: [
        {
          evaluation_id: 'cand-7',
          link: '#/evals/cand-7',
          reference_evaluation_id: 'ref-7',
          reference_link: '#/evals/ref-7',
          ts: '2026-11-16T10:00:00+00:00',
          regressed_case_ids: ['hours', 'refund'],
          detected_by: ['refund']
        },
        {
          evaluation_id: 'cand-9',
          link: '#/evals/cand-9',
          reference_evaluation_id: null,
          reference_link: null,
          ts: '2026-11-20T10:00:00+00:00',
          regressed_case_ids: ['hours'],
          detected_by: []
        }
      ]
    },
    label: 'historical estimate',
    is_estimate: true,
    truncated: false,
    ...overrides
  }
}

function show(preview = history(), execution?: 'cloud') {
  return render(
    <OptimizeBacktestPanel
      suiteName="support"
      preview={preview}
      referenceArm="reference"
      candidateArm="candidate"
      execution={execution}
    />
  )
}

/** Renders the panel and runs the backtest, which answers with `value`. */
async function shown(value: OptimizeBacktest) {
  backtestMock.mockResolvedValue(value)
  show()
  fireEvent.click(screen.getByTestId('optimize-backtest-run'))
  await screen.findByTestId('optimize-backtest-result')
}

const local = (ts: string) => new Date(ts).toLocaleString()

beforeEach(() => {
  backtestMock.mockReset()
})

describe('defaultSplit', () => {
  const candidates = (...dates: string[]) =>
    history({ compatible: dates.map((ts, index) => entry(`cand-${index}`, ts)) })
  const at = (split: string) => new Date(split).toISOString()

  it("holds out the latest third of the candidate's evaluations", () => {
    expect(at(defaultSplit(history(), 'candidate'))).toBe('2026-11-20T10:00:00.000Z')
  })

  it('leaves one on each side of two, and has something to show for one', () => {
    const two = candidates('2026-11-01T10:00:00Z', '2026-11-02T10:00:00Z')
    expect(at(defaultSplit(two, 'candidate'))).toBe('2026-11-02T10:00:00.000Z')
    const one = candidates('2026-11-01T10:00:00Z')
    expect(at(defaultSplit(one, 'candidate'))).toBe('2026-11-01T10:00:00.000Z')
    expect(defaultSplit(one, 'nobody')).toBe('')
  })

  it('reads a timestamp without an offset as UTC, as local history stores it', () => {
    const naive = candidates('2026-11-01T10:00:00', '2026-11-02T10:00:00.123456')
    expect(at(defaultSplit(naive, 'candidate'))).toBe('2026-11-02T10:00:00.000Z')
    const offset = candidates('2026-11-01T10:00:00+00:00', '2026-11-02T10:00:00-06:00')
    expect(at(defaultSplit(offset, 'candidate'))).toBe('2026-11-02T16:00:00.000Z')
  })
})

describe('OptimizeBacktestPanel', () => {
  it('splits the previewed history where the control says, unlimited by default', async () => {
    backtestMock.mockResolvedValue(backtest())
    show(history({ window: { since: '2026-10-01T00:00:00+00:00', until: null } }))

    fireEvent.change(screen.getByLabelText('Split at'), { target: { value: '2026-11-15T08:30' } })
    fireEvent.click(screen.getByRole('button', { name: 'Run backtest' }))

    await screen.findByTestId('optimize-backtest-result')
    expect(backtestMock).toHaveBeenCalledWith({
      suite_name: 'support',
      reference_arm: 'reference',
      candidate_arm: 'candidate',
      split_at: new Date(2026, 10, 15, 8, 30).toISOString(),
      since: '2026-10-01T00:00:00+00:00',
      until: undefined,
      max_cases: undefined,
      max_cost_usd: undefined,
      max_runtime_s: undefined,
      pinned_ids: [],
      required_tags: [],
      execution: undefined
    })
  })

  it('sends the limits, pins and tags to test, and the lane', async () => {
    backtestMock.mockResolvedValue(backtest())
    show(history(), 'cloud')
    for (const [label, value] of [
      ['Case limit', '5'],
      ['Spend limit (USD)', '0.25'],
      ['Runtime limit (seconds)', '90'],
      ['Pinned cases', ' refund, hours ,'],
      ['Required tags', 'ui']
    ]) {
      fireEvent.change(screen.getByLabelText(label), { target: { value } })
    }

    fireEvent.click(screen.getByTestId('optimize-backtest-run'))

    await screen.findByTestId('optimize-backtest-result')
    expect(backtestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        max_cases: 5,
        max_cost_usd: 0.25,
        max_runtime_s: 90,
        pinned_ids: ['refund', 'hours'],
        required_tags: ['ui'],
        execution: 'cloud'
      })
    )
  })

  it('cannot run without a split', () => {
    show()
    fireEvent.change(screen.getByTestId('optimize-backtest-split'), { target: { value: '' } })
    expect(screen.getByTestId('optimize-backtest-run')).toBeDisabled()
  })

  it('labels the detection rate as an estimate, with its counts', async () => {
    await shown(backtest())
    const verdict = screen.getByTestId('optimize-backtest-verdict')
    expect(verdict).toHaveTextContent('historical estimate')
    expect(verdict).toHaveTextContent(
      'Estimated detection rate 50%: this selection would have caught 1 of 2 held-out regressions and missed 1.'
    )
  })

  it("shows both sides' dates, and the arms and split they came from", async () => {
    await shown(backtest())
    const training = screen.getByTestId('optimize-backtest-training')
    expect(training).toHaveTextContent('Training1 comparison')
    expect(training).toHaveTextContent(local('2026-11-01T10:00:00Z'))
    const heldout = screen.getByTestId('optimize-backtest-heldout')
    expect(heldout).toHaveTextContent('Held out3 comparisons')
    expect(heldout).toHaveTextContent(
      `${local('2026-11-16T10:00:00Z')} – ${local('2026-11-20T10:00:00Z')}`
    )
    expect(screen.getByTestId('optimize-backtest-result')).toHaveTextContent(
      `candidate against reference, split at ${local('2026-11-15T00:00:00Z')}`
    )
  })

  it('lists what was detected and by which case, and what was missed, with links', async () => {
    await shown(backtest())
    const detected = screen.getByTestId('optimize-backtest-regression-cand-7')
    expect(detected).toHaveTextContent('hours, refund')
    expect(detected).toHaveTextContent('Detected by refund')
    expect(within(detected).getByRole('link', { name: 'cand-7' })).toHaveAttribute(
      'href',
      '#/evals/cand-7'
    )
    expect(within(detected).getByRole('link', { name: 'ref-7' })).toHaveAttribute(
      'href',
      '#/evals/ref-7'
    )
    const missed = screen.getByTestId('optimize-backtest-regression-cand-9')
    expect(missed).toHaveTextContent('Missed')
    expect(missed).not.toHaveTextContent('Detected')
    expect(within(missed).getAllByRole('link')).toHaveLength(1)
  })

  it('says why each case was selected and what the selection is estimated to cost', async () => {
    await shown(backtest())
    expect(screen.getByTestId('optimize-backtest-cases')).toHaveTextContent(
      'refund · caught a training regression'
    )
    expect(screen.getByTestId('optimize-backtest-totals')).toHaveTextContent(
      'Estimated per run of the selection: $0.0400 spend, 5.0 s runtime.'
    )
  })

  it('shows an unknown cost and runtime as unknown, not as free', async () => {
    const { selection } = backtest()
    await shown(
      backtest({
        selection: {
          ...selection,
          selected: [{ ...selection.selected[0], reason: 'new_reason' }],
          totals: { case_count: 1, cost_usd: null, runtime_s: null }
        }
      })
    )
    expect(screen.getByTestId('optimize-backtest-totals')).toHaveTextContent(
      'unknown spend, unknown runtime'
    )
    expect(screen.getByTestId('optimize-backtest-cases')).toHaveTextContent('refund · new_reason')
  })

  it('has no rate to report when nothing held out regressed', async () => {
    await shown(
      backtest({
        heldout_results: {
          regressions_total: 0,
          detected: 0,
          missed: 0,
          detection_rate: null,
          detected_comparison_ids: [],
          missed_comparison_ids: [],
          missed_links: [],
          regressions: []
        }
      })
    )
    const verdict = screen.getByTestId('optimize-backtest-verdict')
    expect(verdict).toHaveTextContent('there is no detection rate to estimate')
    expect(verdict).not.toHaveTextContent('%')
    expect(screen.queryByTestId('optimize-backtest-regressions')).not.toBeInTheDocument()
  })

  it('says so when training gave it nothing to select', async () => {
    const { selection } = backtest()
    await shown(backtest({ selection: { ...selection, selected_ids: [], selected: [] } }))
    expect(screen.getByTestId('optimize-backtest-none-selected')).toBeInTheDocument()
    expect(screen.queryByTestId('optimize-backtest-totals')).not.toBeInTheDocument()
  })

  it('explains a history too short to split instead of scoring it', async () => {
    await shown(
      backtest({
        feasible: false,
        heldout: { count: 0, comparison_ids: [], from: null, to: null },
        reasons: [{ code: 'insufficient_history', message: 'Nothing to test a selection on.' }]
      })
    )
    expect(screen.getByTestId('optimize-backtest-infeasible')).toHaveTextContent(
      'Nothing to test a selection on.'
    )
    expect(screen.getByTestId('optimize-backtest-heldout')).toHaveTextContent(
      /^Held out0 comparisons$/
    )
    expect(screen.queryByTestId('optimize-backtest-verdict')).not.toBeInTheDocument()
    expect(screen.queryByTestId('optimize-backtest-cases')).not.toBeInTheDocument()
  })

  it('names the case or tags a reason leaves out', async () => {
    await shown(
      backtest({
        feasible: false,
        reasons: [
          { code: 'unknown_pin', message: 'pinned case nope is not a candidate', case_id: 'nope' },
          { code: 'unknown_cost_pin', message: 'pinned case cost is unknown', case_id: 'refund' },
          { code: 'required_coverage_infeasible', message: 'does not fit', tags: ['ui', 'api'] }
        ]
      })
    )
    const reasons = within(screen.getByTestId('optimize-backtest-infeasible')).getAllByRole(
      'listitem'
    )
    expect(reasons.map(reason => reason.textContent)).toEqual([
      'pinned case nope is not a candidate',
      'pinned case cost is unknown (refund)',
      'does not fit (ui, api)'
    ])
  })

  it("links each exclusion to its evaluation, and never another user's", async () => {
    await shown(
      backtest({
        exclusions: [
          {
            evaluation_id: 'cand-4',
            reason: 'no_paired_outcomes',
            message: 'No case passed or failed on both sides.',
            link: '#/evals/cand-4'
          },
          {
            evaluation_id: null,
            reason: 'restricted',
            message: 'Recorded by another user; its history is not shown.',
            link: null
          }
        ]
      })
    )
    const [unpaired, restricted] = within(
      screen.getByTestId('optimize-backtest-exclusions')
    ).getAllByRole('listitem')
    expect(within(unpaired).getByRole('link', { name: 'cand-4' })).toHaveAttribute(
      'href',
      '#/evals/cand-4'
    )
    expect(unpaired).toHaveTextContent('No case passed or failed on both sides.')
    expect(restricted).toHaveTextContent('Recorded by another user')
    expect(within(restricted).queryByRole('link')).not.toBeInTheDocument()
  })

  it('says when older history was not read', async () => {
    await shown(backtest({ truncated: true }))
    expect(screen.getByTestId('optimize-backtest-result')).toHaveTextContent('history truncated')
  })

  it('shows a failure, and drops the result it would otherwise sit beside', async () => {
    await shown(backtest())
    backtestMock.mockRejectedValue(new Error('boom'))
    fireEvent.click(screen.getByTestId('optimize-backtest-run'))
    await waitFor(() =>
      expect(screen.getByTestId('optimize-backtest-error')).toHaveTextContent('boom')
    )
    expect(screen.queryByTestId('optimize-backtest-result')).not.toBeInTheDocument()

    backtestMock.mockRejectedValue('offline')
    fireEvent.click(screen.getByTestId('optimize-backtest-run'))
    await waitFor(() =>
      expect(screen.getByTestId('optimize-backtest-error')).toHaveTextContent('offline')
    )
  })
})
