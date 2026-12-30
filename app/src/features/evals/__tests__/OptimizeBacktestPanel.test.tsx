/**
 * OptimizeBacktestPanel: split the paired history, show what each side covers,
 * and what the cases chosen before the split caught, missed and left out after
 * it, all labelled as an estimate (#118).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { OptimizeBacktest } from '../../../api'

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

const OptimizeBacktestPanel = (await import('../OptimizeBacktestPanel')).default

const HISTORY = { suite_name: 'support', reference_arm: 'primary', candidate_arm: 'fallback' }
const TIMES = [
  '2026-11-01T10:00:00+00:00',
  '2026-11-08T10:00:00+00:00',
  '2026-11-15T10:00:00+00:00',
  '2026-11-22T10:00:00+00:00'
]

const local = (iso: string) => new Date(iso).toLocaleString()

function backtest(overrides: Partial<OptimizeBacktest> = {}): OptimizeBacktest {
  return {
    label: 'historical estimate',
    is_estimate: true,
    split_at: '2026-11-15T10:00:00+00:00',
    training: {
      count: 2,
      comparison_ids: ['eval-1', 'eval-2'],
      from: '2026-11-01T10:00:00+00:00',
      to: '2026-11-08T10:00:00+00:00',
      regressions: 1
    },
    heldout: {
      count: 3,
      comparison_ids: ['eval-3', 'eval-4', 'eval-5'],
      from: '2026-11-15T10:00:00+00:00',
      to: '2026-11-22T10:00:00+00:00',
      regressions: 2
    },
    feasible: true,
    reasons: [],
    selection: {
      selected_ids: ['refund', 'greeting'],
      selected: [],
      omitted: [{ id: 'hours', reason: 'no_marginal_detection' }],
      totals: { case_count: 2, cost_usd: 0.0123, runtime_s: 2.4 }
    },
    constraints: {
      max_cases: null,
      max_cost_usd: null,
      max_runtime_s: null,
      pinned_ids: [],
      required_tags: []
    },
    selection_inputs: ['refund', 'greeting', 'hours'].map(id => ({
      id,
      tags: [],
      detections: [],
      cost_usd: null,
      runtime_s: null
    })),
    exclusions: [],
    heldout_results: {
      regressions_total: 2,
      detected: 1,
      missed: 1,
      detection_rate: 0.5,
      detected_comparison_ids: ['eval-3'],
      missed_comparison_ids: ['eval-4'],
      detected_links: [
        {
          evaluation_id: 'eval-3',
          link: '#/evals/eval-3',
          compare_link: '#/evals/compare/ref-3,eval-3',
          ts: '2026-11-15T10:00:00+00:00',
          caught_by: ['hours', 'refund'],
          detected_by: ['refund'],
          novel: false
        }
      ],
      missed_links: [
        {
          evaluation_id: 'eval-4',
          link: '#/evals/eval-4',
          compare_link: null,
          ts: '2026-11-22T10:00:00+00:00',
          caught_by: ['hours'],
          detected_by: [],
          novel: true
        }
      ]
    },
    source: null,
    reference_arm: 'primary',
    candidate_arm: 'fallback',
    truncated: false,
    ...overrides
  }
}

function nothingScored(): OptimizeBacktest['heldout_results'] {
  return {
    regressions_total: 0,
    detected: 0,
    missed: 0,
    detection_rate: null,
    detected_comparison_ids: [],
    missed_comparison_ids: [],
    detected_links: [],
    missed_links: []
  }
}

/** Render the panel and run a backtest that answers with `result`. */
async function run(result: OptimizeBacktest = backtest()) {
  backtestMock.mockResolvedValue(result)
  render(<OptimizeBacktestPanel history={HISTORY} candidateTimes={TIMES} />)
  fireEvent.click(screen.getByTestId('backtest-run'))
  await screen.findByTestId('backtest-result')
}

function type(testId: string, value: string) {
  fireEvent.change(screen.getByTestId(testId), { target: { value } })
}

beforeEach(() => {
  backtestMock.mockReset()
})

describe('the split control', () => {
  it('starts with the latest comparisons held out and asks for the moment it shows', async () => {
    await run()
    // Four evaluations: two to choose from, two held out.
    const split = screen.getByTestId<HTMLInputElement>('backtest-split')
    expect(new Date(split.value).toISOString()).toBe('2026-11-15T10:00:00.000Z')
    expect(backtestMock).toHaveBeenCalledWith({
      ...HISTORY,
      split_at: '2026-11-15T10:00:00.000Z',
      pinned_ids: [],
      required_tags: []
    })
  })

  it('splits where the reader puts it, on their own clock', async () => {
    backtestMock.mockResolvedValue(backtest())
    render(<OptimizeBacktestPanel history={HISTORY} candidateTimes={TIMES} />)
    type('backtest-split', '2026-11-08T09:30:00')
    fireEvent.click(screen.getByTestId('backtest-run'))
    await screen.findByTestId('backtest-result')
    expect(backtestMock.mock.calls[0][0].split_at).toBe(
      new Date(2026, 10, 8, 9, 30, 0).toISOString()
    )
  })

  it('reads a time with no zone as UTC, as local history stores it', () => {
    render(
      <OptimizeBacktestPanel
        history={HISTORY}
        candidateTimes={['2026-11-08T10:00:00.123456', '2026-11-01T10:00:00']}
      />
    )
    const split = screen.getByTestId<HTMLInputElement>('backtest-split')
    expect(new Date(split.value).toISOString()).toBe('2026-11-08T10:00:00.000Z')
    expect(screen.getByText(/2 candidate evaluations ran from/)).toHaveTextContent(
      `from ${local('2026-11-01T10:00:00Z')} to ${local('2026-11-08T10:00:00Z')}`
    )
  })

  it('cannot run without a split', () => {
    render(<OptimizeBacktestPanel history={HISTORY} candidateTimes={TIMES} />)
    type('backtest-split', '')
    expect(screen.getByTestId('backtest-run')).toBeDisabled()
  })

  it('says so when there are too few evaluations to split at all', () => {
    render(<OptimizeBacktestPanel history={HISTORY} candidateTimes={TIMES.slice(0, 1)} />)
    expect(screen.getByTestId('backtest-too-short')).toHaveTextContent('at least two')
    expect(screen.queryByTestId('backtest-run')).not.toBeInTheDocument()
  })
})

describe('the limits', () => {
  it('sends the limits, pins and tags that were filled in', async () => {
    backtestMock.mockResolvedValue(backtest())
    render(<OptimizeBacktestPanel history={HISTORY} candidateTimes={TIMES} />)
    type('backtest-cases', '5')
    type('backtest-cost', '0.25')
    type('backtest-runtime', '30')
    type('backtest-pinned', ' refund, hours ,')
    type('backtest-tags', 'billing')
    fireEvent.click(screen.getByTestId('backtest-run'))
    await screen.findByTestId('backtest-result')
    expect(backtestMock).toHaveBeenCalledWith({
      ...HISTORY,
      split_at: '2026-11-15T10:00:00.000Z',
      max_cases: 5,
      max_cost_usd: 0.25,
      max_runtime_s: 30,
      pinned_ids: ['refund', 'hours'],
      required_tags: ['billing']
    })
  })
})

describe('the result', () => {
  it('is labelled as an estimate', async () => {
    await run()
    expect(screen.getByTestId('backtest-label')).toHaveTextContent('historical estimate')
    expect(screen.getByTestId('backtest-rate')).toHaveTextContent(/estimated 50% detection rate/)
    expect(screen.getByText(/estimates from past evaluations, not a forecast/)).toBeInTheDocument()
  })

  it('shows the dates each side covers', async () => {
    await run()
    const training = screen.getByTestId('backtest-training')
    expect(training).toHaveTextContent('2 comparisons, 1 with a regression')
    expect(training).toHaveTextContent(`${local(TIMES[0])} to ${local(TIMES[1])}`)
    const heldout = screen.getByTestId('backtest-heldout')
    expect(heldout).toHaveTextContent('3 comparisons, 2 with a regression')
    expect(heldout).toHaveTextContent(`${local(TIMES[2])} to ${local(TIMES[3])}`)
  })

  it('says what was selected, and what it is estimated to cost', async () => {
    await run()
    const selection = screen.getByTestId('backtest-selection')
    expect(selection).toHaveTextContent(
      'Selected 2 of 3 cases using training alone: refund, greeting.'
    )
    expect(selection).toHaveTextContent('Est. cost $0.0123, est. runtime 2.4 s.')
  })

  it('never shows an unknown cost or runtime as free', async () => {
    const { selection } = backtest()
    const totals = { case_count: 2, cost_usd: null, runtime_s: null }
    await run(backtest({ selection: { ...selection, totals } }))
    expect(screen.getByTestId('backtest-selection')).toHaveTextContent(
      'Est. cost unknown, est. runtime unknown.'
    )
  })

  it('links each missed and detected regression to its evaluation', async () => {
    await run()
    expect(screen.getByTestId('backtest-rate')).toHaveTextContent(
      'would have caught 1 of 2 held-out regressions'
    )
    const missed = screen.getByTestId('backtest-missed')
    expect(within(missed).getByRole('link', { name: 'eval-4' })).toHaveAttribute(
      'href',
      '#/evals/eval-4'
    )
    expect(missed).toHaveTextContent('caught only by hours, not selected')
    // No reference is known for it, so there is nothing to compare it with.
    expect(within(missed).queryByRole('link', { name: 'Compare arms' })).not.toBeInTheDocument()

    const detected = screen.getByTestId('backtest-detected')
    expect(within(detected).getByRole('link', { name: 'eval-3' })).toHaveAttribute(
      'href',
      '#/evals/eval-3'
    )
    expect(within(detected).getByRole('link', { name: 'Compare arms' })).toHaveAttribute(
      'href',
      '#/evals/compare/ref-3,eval-3'
    )
    // Only the selected case is credited with it.
    expect(detected).toHaveTextContent('caught by refund')
    expect(detected).not.toHaveTextContent('hours')
  })

  it('marks a regression nothing in training pointed to', async () => {
    await run()
    expect(screen.getByTestId('backtest-missed')).toHaveTextContent('Novel: no case that caught it')
    expect(screen.getByTestId('backtest-detected')).not.toHaveTextContent('Novel')
  })

  it('has no detection rate when nothing regressed, rather than a perfect one', async () => {
    await run(backtest({ heldout_results: nothingScored() }))
    expect(screen.getByTestId('backtest-rate')).toHaveTextContent(
      'No held-out comparison regressed, so there is no detection rate to estimate.'
    )
    expect(screen.getByTestId('backtest-result')).not.toHaveTextContent('%')
    expect(screen.queryByTestId('backtest-missed')).not.toBeInTheDocument()
    expect(screen.queryByTestId('backtest-detected')).not.toBeInTheDocument()
  })

  it('explains an empty selection', async () => {
    const { selection } = backtest()
    await run(backtest({ selection: { ...selection, selected_ids: [] } }))
    expect(screen.getByTestId('backtest-selection')).toHaveTextContent('No case was selected')
  })

  it('explains insufficient history instead of scoring it', async () => {
    const heldout = { count: 0, comparison_ids: [], from: null, to: null, regressions: 0 }
    const message = 'No usable comparison was made at or after the split.'
    await run(
      backtest({
        heldout,
        feasible: false,
        reasons: [{ code: 'insufficient_history', message }],
        heldout_results: nothingScored()
      })
    )
    expect(screen.getByTestId('backtest-infeasible')).toHaveTextContent(message)
    expect(screen.getByTestId('backtest-heldout')).toHaveTextContent(/^Held-out0 comparisons$/)
    expect(screen.queryByTestId('backtest-rate')).not.toBeInTheDocument()
    expect(screen.queryByTestId('backtest-selection')).not.toBeInTheDocument()
  })

  it('names the case or tags each limit fails on, which the message alone may not', async () => {
    const message = 'pinned case cost is unknown; unknowns are never priced as free'
    await run(
      backtest({
        feasible: false,
        reasons: [
          { code: 'unknown_cost_pin', case_id: 'refund', message },
          { code: 'unknown_cost_pin', case_id: 'hours', message },
          { code: 'uncoverable_tag', tag: 'ui', message: 'no candidate carries it' },
          { code: 'required_coverage_infeasible', tags: ['api', 'data'], message: 'does not fit' }
        ],
        heldout_results: nothingScored()
      })
    )
    const reasons = within(screen.getByTestId('backtest-infeasible')).getAllByRole('listitem')
    expect(reasons.map(reason => reason.textContent)).toEqual([
      `refund: ${message}`,
      `hours: ${message}`,
      'ui: no candidate carries it',
      'api, data: does not fit'
    ])
  })

  it('lists what was left out with links, and only counts other users’ history', async () => {
    const restricted = {
      evaluation_id: null,
      reason: 'restricted',
      message: 'Recorded by another user; its results are not shown.',
      link: null,
      side: null
    }
    await run(
      backtest({
        exclusions: [
          {
            evaluation_id: 'eval-9',
            reason: 'no_paired_outcomes',
            message: 'No case has a verdict from both arms.',
            link: '#/evals/eval-9',
            side: 'heldout'
          },
          {
            evaluation_id: 'eval-0',
            reason: 'undated',
            message: 'Has no readable date.',
            link: '#/evals/eval-0',
            side: null
          },
          restricted,
          restricted
        ]
      })
    )
    const exclusions = screen.getByTestId('backtest-exclusions')
    expect(exclusions).toHaveTextContent('Left out (4)')
    const [unpaired, undated, hidden] = within(exclusions).getAllByRole('listitem')
    expect(unpaired).toHaveTextContent('eval-9 (held-out) No case has a verdict from both arms.')
    expect(within(unpaired).getByRole('link')).toHaveAttribute('href', '#/evals/eval-9')
    expect(undated).toHaveTextContent('eval-0 Has no readable date.')
    expect(hidden).toHaveTextContent('2 evaluations recorded by other users')
    expect(within(hidden).queryByRole('link')).not.toBeInTheDocument()
  })
})

describe('when the request fails', () => {
  it('shows why, and takes the previous result away', async () => {
    await run()
    backtestMock.mockRejectedValue(new Error('No compatible evaluation ran as arm'))
    fireEvent.click(screen.getByTestId('backtest-run'))
    expect(await screen.findByTestId('backtest-error')).toHaveTextContent('No compatible')
    expect(screen.queryByTestId('backtest-result')).not.toBeInTheDocument()

    backtestMock.mockResolvedValue(backtest())
    fireEvent.click(screen.getByTestId('backtest-run'))
    await screen.findByTestId('backtest-result')
    expect(screen.queryByTestId('backtest-error')).not.toBeInTheDocument()
  })

  it('shows a refusal that is not an Error too', async () => {
    backtestMock.mockRejectedValue('offline')
    render(<OptimizeBacktestPanel history={HISTORY} candidateTimes={TIMES} />)
    fireEvent.click(screen.getByTestId('backtest-run'))
    expect(await screen.findByTestId('backtest-error')).toHaveTextContent('offline')
  })

  it('does not send a second request while one is running', async () => {
    let answer: (result: OptimizeBacktest) => void = () => {}
    backtestMock.mockReturnValue(new Promise(resolve => (answer = resolve)))
    render(<OptimizeBacktestPanel history={HISTORY} candidateTimes={TIMES} />)
    const button = screen.getByTestId('backtest-run')
    fireEvent.click(button)
    expect(button).toBeDisabled()
    expect(button).toHaveTextContent('Backtesting…')
    fireEvent.click(button)
    expect(backtestMock).toHaveBeenCalledTimes(1)
    answer(backtest())
    await waitFor(() => expect(button).toBeEnabled())
  })
})
