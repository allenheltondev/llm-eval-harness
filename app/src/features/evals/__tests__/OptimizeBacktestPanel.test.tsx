/**
 * OptimizeBacktestPanel: choose a split, run the backtest, and read what was
 * detected, missed and left out, always labelled as an estimate (#118).
 */

import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { OptimizeBacktest, OptimizeHistoryPreview, OptimizeSelection } from '../../../api'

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

// CI runs in UTC, where a UTC timestamp misread as local time looks right.
beforeAll(() => {
  vi.stubEnv('TZ', 'America/Chicago')
})

afterAll(() => {
  vi.unstubAllEnvs()
})

/** How the app writes a moment, whatever this machine's locale is. */
const shown = (ts: string) => new Date(ts).toLocaleString()

function entry(evaluation_id: string, arm: string, ts: string) {
  return {
    evaluation_id,
    arm,
    ts,
    status: 'completed',
    repeats: 1,
    cases: [],
    counts: { passed: 1, failed: 0, error: 0, missing: 0 }
  }
}

const preview: OptimizeHistoryPreview = {
  source: {
    suite_name: 'support',
    definition_fingerprint: 'abc',
    case_ids: ['hours', 'refund'],
    pass_threshold: 0.7,
    rubric_fingerprint: 'def',
    canonical_evaluation_id: 'cand-3'
  },
  window: { since: '2026-10-01T00:00:00+00:00', until: null },
  compatible: [
    entry('ref-1', 'sonnet', '2026-11-01T00:00:00'),
    // Local history: UTC, but served without saying so. Not in date order.
    entry('cand-3', 'haiku', '2026-12-05T10:20:30.123456'),
    entry('cand-1', 'haiku', '2026-11-02T00:00:00'),
    entry('cand-2', 'haiku', '2026-11-20T00:00:00')
  ],
  exclusions: [],
  arms: [
    { arm: 'haiku', evaluations: ['cand-1', 'cand-2', 'cand-3'], count: 3 },
    { arm: 'sonnet', evaluations: ['ref-1'], count: 1 }
  ],
  truncated: false
}

const constraints: OptimizeSelection['constraints'] = {
  max_cases: null,
  max_cost_usd: null,
  max_runtime_s: null,
  pinned_ids: [],
  required_tags: []
}

const selection: OptimizeSelection = {
  feasible: true,
  selected_ids: ['refund'],
  selected: [
    {
      id: 'refund',
      reason: 'distinct_regression_detection',
      tags: ['data'],
      cost_usd: 0.02,
      runtime_s: 1.5
    }
  ],
  omitted: [{ id: 'hours', reason: 'no_marginal_detection' }],
  reasons: [],
  constraints,
  totals: { case_count: 1, cost_usd: 0.02, runtime_s: 1.5, detections: 1 },
  heuristic: 'Pinned cases first; then greedy.'
}

function backtest(overrides: Partial<OptimizeBacktest> = {}): OptimizeBacktest {
  return {
    suite_name: 'support',
    reference_arm: 'sonnet',
    candidate_arm: 'haiku',
    split_at: '2026-12-01T00:00:00+00:00',
    training: {
      count: 2,
      comparison_ids: ['cand-1', 'cand-2'],
      from: '2026-11-02T00:00:00+00:00',
      to: '2026-11-20T00:00:00+00:00'
    },
    heldout: {
      count: 1,
      comparison_ids: ['cand-3'],
      from: '2026-12-05T10:20:30+00:00',
      to: '2026-12-05T10:20:30+00:00'
    },
    feasible: true,
    selection,
    reasons: [],
    constraints,
    exclusions: [],
    heldout_results: {
      regressions_total: 3,
      detected: 1,
      missed: 2,
      detection_rate: 1 / 3,
      detected_comparison_ids: ['held-1'],
      missed_comparison_ids: ['held 2', 'held-3'],
      detected_links: [
        {
          evaluation_id: 'held-1',
          link: '#/evals/held-1',
          reference_evaluation_id: 'ref-2',
          ts: '2026-12-06T00:00:00+00:00',
          regressed_cases: ['hours', 'refund'],
          caught_by: ['refund']
        }
      ],
      missed_links: [
        {
          evaluation_id: 'held 2',
          link: '#/evals/held%202',
          reference_evaluation_id: 'ref-2',
          ts: '2026-12-07T00:00:00+00:00',
          regressed_cases: ['hours'],
          caught_by: []
        },
        {
          evaluation_id: 'held-3',
          link: '#/evals/held-3',
          reference_evaluation_id: null,
          ts: '2026-12-08T00:00:00+00:00',
          regressed_cases: ['hours', 'returns'],
          caught_by: []
        }
      ]
    },
    label: 'historical estimate',
    is_estimate: true,
    truncated: false,
    ...overrides
  }
}

const nothingRegressed: OptimizeBacktest['heldout_results'] = {
  regressions_total: 0,
  detected: 0,
  missed: 0,
  detection_rate: null,
  detected_comparison_ids: [],
  missed_comparison_ids: [],
  detected_links: [],
  missed_links: []
}

function renderPanel(props: Partial<Parameters<typeof OptimizeBacktestPanel>[0]> = {}) {
  return render(
    <OptimizeBacktestPanel
      suiteName="support"
      preview={preview}
      referenceArm="sonnet"
      candidateArm="haiku"
      {...props}
    />
  )
}

async function runWith(result: OptimizeBacktest) {
  backtestMock.mockResolvedValue(result)
  renderPanel()
  fireEvent.click(screen.getByTestId('backtest-run-btn'))
  return screen.findByTestId('backtest-result')
}

function change(testId: string, value: string) {
  fireEvent.change(screen.getByTestId(testId), { target: { value } })
}

beforeEach(() => {
  backtestMock.mockReset()
})

describe('choosing the split', () => {
  it('starts by holding out the most recent third, reading zoneless timestamps as UTC', async () => {
    await runWith(backtest())
    expect(backtestMock).toHaveBeenCalledTimes(1)
    // cand-3 ran at 10:20:30 UTC, whatever this browser's zone makes of that.
    expect(backtestMock.mock.calls[0][0]).toEqual({
      suite_name: 'support',
      reference_arm: 'sonnet',
      candidate_arm: 'haiku',
      split_at: '2026-12-05T10:20:30.000Z',
      since: '2026-10-01T00:00:00+00:00',
      pinned_ids: [],
      required_tags: []
    })
  })

  it('says which evaluations fall on each side as the split moves', () => {
    renderPanel()
    const split = screen.getByLabelText('Split at')
    expect(split).toHaveAccessibleDescription('2 haiku evaluations before it, 1 from it on.')
    change('backtest-split', '2026-11-10T00:00')
    expect(split).toHaveAccessibleDescription('1 haiku evaluation before it, 2 from it on.')
  })

  it('sends the chosen split and every limit, in this browser’s time', async () => {
    backtestMock.mockResolvedValue(backtest())
    renderPanel({
      execution: 'cloud',
      preview: { ...preview, window: { since: null, until: '2026-12-31T00:00:00+00:00' } }
    })
    change('backtest-split', '2026-11-15T08:30')
    change('backtest-max_cases', '3')
    change('backtest-max_cost_usd', '0.5')
    change('backtest-max_runtime_s', '90')
    change('backtest-pinned_ids', ' refund, ,hours ')
    change('backtest-required_tags', 'data')
    fireEvent.click(screen.getByTestId('backtest-run-btn'))
    await screen.findByTestId('backtest-result')
    expect(backtestMock).toHaveBeenCalledWith({
      suite_name: 'support',
      reference_arm: 'sonnet',
      candidate_arm: 'haiku',
      split_at: new Date('2026-11-15T08:30').toISOString(),
      until: '2026-12-31T00:00:00+00:00',
      max_cases: 3,
      max_cost_usd: 0.5,
      max_runtime_s: 90,
      pinned_ids: ['refund', 'hours'],
      required_tags: ['data'],
      execution: 'cloud'
    })
  })

  it('cannot run without a split', () => {
    renderPanel()
    change('backtest-split', '')
    expect(screen.getByTestId('backtest-run-btn')).toBeDisabled()
    expect(screen.getByLabelText('Split at')).toHaveAccessibleDescription('Pick a date and time.')
    fireEvent.submit(screen.getByTestId('backtest-run-btn').closest('form')!)
    expect(backtestMock).not.toHaveBeenCalled()
  })

  it('leaves the split empty when the candidate has no evaluation to suggest one', () => {
    renderPanel({ candidateArm: 'opus' })
    expect(screen.getByLabelText('Split at')).toHaveValue('')
  })
})

describe('the result', () => {
  it('shows both sides’ dates and labels the result an estimate', async () => {
    await runWith(backtest())
    expect(screen.getByTestId('backtest-label')).toHaveTextContent('historical estimate')
    expect(screen.getByTestId('backtest-result')).toHaveTextContent(
      `Split at ${shown('2026-12-01T00:00:00Z')}`
    )
    expect(screen.getByTestId('backtest-training')).toHaveTextContent(
      `2 comparisons · ${shown('2026-11-02T00:00:00Z')} – ${shown('2026-11-20T00:00:00Z')}`
    )
    // One comparison is one date, not a range from itself to itself.
    expect(screen.getByTestId('backtest-heldout')).toHaveTextContent(
      new RegExp(`1 comparison · ${shown('2026-12-05T10:20:30Z').replace(/[/.]/g, '\\$&')}$`)
    )
    expect(screen.queryByTestId('backtest-truncated')).not.toBeInTheDocument()
  })

  it('links every detection and miss to the evaluation and its comparison', async () => {
    await runWith(backtest())
    expect(screen.getByTestId('backtest-summary')).toHaveTextContent(
      'The selected cases would have detected 1 of 3 held-out regressions (33%).'
    )
    const missed = screen.getByTestId('backtest-missed')
    expect(within(missed).getByText('Missed (2)')).toBeInTheDocument()
    expect(within(missed).getByRole('link', { name: 'held 2' })).toHaveAttribute(
      'href',
      '#/evals/held%202'
    )
    expect(missed).toHaveTextContent('regressed on hours')
    expect(missed).toHaveTextContent('regressed on hours, returns')
    expect(
      within(missed).getByRole('link', { name: 'Compare held 2 with its reference' })
    ).toHaveAttribute('href', '#/evals/compare/ref-2,held%202')
    // Nothing to compare with, so no link that would lead nowhere.
    expect(within(missed).queryByRole('link', { name: /Compare held-3/ })).not.toBeInTheDocument()

    const detected = screen.getByTestId('backtest-detected')
    expect(within(detected).getByRole('link', { name: 'held-1' })).toHaveAttribute(
      'href',
      '#/evals/held-1'
    )
    expect(detected).toHaveTextContent('caught by refund')
  })

  it('shows what was selected, why, and what it is estimated to take', async () => {
    await runWith(
      backtest({
        selection: {
          ...selection,
          selected: [
            ...selection.selected,
            { id: 'hours', reason: 'pinned', tags: [], cost_usd: null, runtime_s: null },
            { id: 'odd', reason: 'a_newer_reason', tags: [], cost_usd: 0, runtime_s: 0.25 }
          ],
          totals: { case_count: 3, cost_usd: null, runtime_s: null, detections: 1 }
        }
      })
    )
    const [, refund, hours, odd] = within(screen.getByTestId('backtest-selected')).getAllByRole(
      'row'
    )
    expect(refund).toHaveTextContent('refunddataCaught a training regression')
    expect(refund).toHaveTextContent('$0.02001.5 s')
    // An unknown figure is said to be unknown, not shown as nothing.
    expect(hours).toHaveTextContent('hoursPinnedunknownunknown')
    expect(odd).toHaveTextContent('a_newer_reason$0.0000250 ms')
    expect(screen.getByText('Selected before the split (3 of 4 cases)')).toBeInTheDocument()
    expect(screen.getByTestId('backtest-totals')).toHaveTextContent(
      'est. cost unknown, est. runtime unknown run one after another. Pinned cases first;'
    )
  })

  it('links exclusions and only counts another user’s', async () => {
    const hidden = {
      evaluation_id: null,
      reason: 'restricted',
      message: 'Recorded by another user; its history is not shown.',
      link: null
    }
    await runWith(
      backtest({
        truncated: true,
        exclusions: [
          {
            evaluation_id: 'changed',
            reason: 'incompatible_rubric',
            message: 'Graded under a different rubric or judge.',
            link: '#/evals/changed'
          },
          hidden,
          {
            evaluation_id: 'late',
            reason: 'no_paired_outcomes',
            message: 'No case has a verdict from both arms.',
            link: '#/evals/late',
            side: 'heldout'
          },
          {
            evaluation_id: 'early',
            reason: 'no_paired_outcomes',
            message: 'No case has a verdict from both arms.',
            link: '#/evals/early',
            side: 'training'
          },
          hidden
        ]
      })
    )
    const excluded = screen.getByTestId('backtest-excluded')
    expect(within(excluded).getByText('Excluded (5)')).toBeInTheDocument()
    expect(
      within(excluded)
        .getAllByRole('link')
        .map(link => link.getAttribute('href'))
    ).toEqual(['#/evals/changed', '#/evals/late', '#/evals/early'])
    expect(excluded).toHaveTextContent('Graded under a different rubric or judge.')
    expect(excluded).toHaveTextContent('Held out · No case has a verdict from both arms.')
    expect(excluded).toHaveTextContent('Training · No case has a verdict from both arms.')
    expect(screen.getByTestId('backtest-restricted')).toHaveTextContent(
      '2 evaluations recorded by other users, not shown.'
    )
    expect(screen.getByTestId('backtest-truncated')).toBeInTheDocument()
  })

  it('gives no rate when nothing regressed after the split', async () => {
    await runWith(backtest({ heldout_results: nothingRegressed }))
    const summary = screen.getByTestId('backtest-summary')
    expect(summary).toHaveTextContent('No held-out comparison regressed')
    expect(summary).not.toHaveTextContent('%')
    expect(screen.queryByTestId('backtest-missed')).not.toBeInTheDocument()
    expect(screen.queryByTestId('backtest-detected')).not.toBeInTheDocument()
    expect(screen.queryByTestId('backtest-excluded')).not.toBeInTheDocument()
  })

  it('says so when no case was worth selecting', async () => {
    await runWith(
      backtest({ selection: { ...selection, selected_ids: [], selected: [], omitted: [] } })
    )
    expect(screen.getByTestId('backtest-none-selected')).toBeInTheDocument()
    expect(screen.queryByTestId('backtest-selected')).not.toBeInTheDocument()
  })

  it('explains too little history instead of reporting a rate', async () => {
    await runWith(
      backtest({
        feasible: false,
        training: { count: 0, comparison_ids: [], from: null, to: null },
        reasons: [
          {
            code: 'insufficient_history',
            message: 'No usable comparison is from before the split.'
          }
        ],
        heldout_results: { ...nothingRegressed, regressions_total: 1, missed: 1 }
      })
    )
    expect(screen.getByTestId('backtest-infeasible')).toHaveTextContent(
      'No usable comparison is from before the split.'
    )
    expect(screen.getByTestId('backtest-training')).toHaveTextContent('No usable comparison')
    expect(screen.queryByTestId('backtest-summary')).not.toBeInTheDocument()
    expect(screen.queryByTestId('backtest-selected')).not.toBeInTheDocument()
    // Even with nothing to report, it is never presented as a measurement.
    expect(screen.getByTestId('backtest-label')).toBeInTheDocument()
  })

  it('names the case a constraint failed on, once', async () => {
    await runWith(
      backtest({
        feasible: false,
        reasons: [
          { code: 'unknown_pin', case_id: 'typo', message: 'pinned case typo is not a candidate' },
          { code: 'unknown_cost_pin', case_id: 'hours', message: 'pinned case cost is unknown' }
        ]
      })
    )
    const reasons = within(screen.getByTestId('backtest-infeasible')).getAllByRole('listitem')
    expect(reasons.map(reason => reason.textContent)).toEqual([
      'pinned case typo is not a candidate',
      'hours: pinned case cost is unknown'
    ])
  })

  it('replaces the last result with the error when a backtest fails', async () => {
    await runWith(backtest())
    backtestMock.mockRejectedValueOnce(new Error('No compatible evaluation ran as arm'))
    fireEvent.click(screen.getByTestId('backtest-run-btn'))
    expect(await screen.findByTestId('backtest-error')).toHaveTextContent('No compatible')
    expect(screen.queryByTestId('backtest-result')).not.toBeInTheDocument()
    backtestMock.mockRejectedValueOnce('offline')
    fireEvent.click(screen.getByTestId('backtest-run-btn'))
    await waitFor(() => expect(screen.getByTestId('backtest-error')).toHaveTextContent('offline'))
  })
})
