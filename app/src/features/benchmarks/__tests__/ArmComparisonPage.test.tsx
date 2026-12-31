/** Every arm across a canonical set: what is drawn, what is said of the rest, and tagging. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type {
  ArmComparison,
  ArmPair,
  ArmSummary,
  BenchGroupings,
  BenchSet,
  ComparedArm,
  ComparedCell
} from '../../../api'

const benchGroupings = { get: vi.fn(), compare: vi.fn(), tag: vi.fn(), saveSet: vi.fn() }
const benchmarks = { list: vi.fn() }

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return { ...actual, api: { ...actual.api, benchGroupings, benchmarks } }
})

const { ApiError } = await import('../../../api')
const { default: ArmComparisonPage } = await import('../ArmComparisonPage')
const view = await import('../armComparisonView')
const {
  useArmComparisonStore,
  useBenchmarkStore,
  INITIAL_ARM_COMPARISON_STATE,
  INITIAL_BENCHMARK_STATE
} = await import('../../../stores')

function summary(overrides: Partial<ArmSummary> = {}): ArmSummary {
  return {
    tasks: 2,
    cells: 6,
    states: {
      submitted: 4,
      failed: 1,
      not_run: 1,
      not_attributable: 0,
      unresolved: 0,
      pending: 0
    },
    reasons: { failed: { timed_out: 1 }, not_run: { dispatch_refused: 1 } },
    outcomes: { full_pass: 2, partial: 2, no_submission: 2, ungraded: 0, pending: 0 },
    submitted_mean: { value: 0.75, n: 4 },
    reliability_adjusted: { value: 0.5, n: 6, zero_filled: 2, left_out: 0 },
    attributable_adjusted: { value: 0.6, n: 5, zero_filled: 1, left_out: 1 },
    full_pass: { value: 1 / 3, n: 6, passes: 2, of_submitted: 0.5 },
    cost: { mean_usd: 0.4, total_usd: 2, reported: 5, jobs: 5, coverage: 1 },
    duration: { median_ms: 60000, mean_ms: 60000, reported: 5, jobs: 5 },
    merge_wins: 1,
    ...overrides
  }
}

function arm(id: string, label: string, family: string, more: Partial<ComparedArm> = {}) {
  return {
    ...summary(),
    id,
    label,
    family,
    paired_tier: 'easy' as const,
    teams: { [id]: 'inferred' as const },
    ranking_eligible: true,
    ineligible_reasons: [],
    models: ['m'],
    efforts: ['high'],
    ...more
  }
}

function cell(
  task_id: string,
  id: string,
  family: string,
  trial: number,
  more: Partial<ComparedCell> = {}
): ComparedCell {
  return {
    benchmark_id: 'b6',
    task_id,
    arm: id,
    family,
    team: id,
    trial,
    job: `updraft#${id}-${trial}`,
    state: 'submitted',
    reason: null,
    reported_state: 'submitted',
    attribution: 'reported',
    job_outcomes: ['succeeded'],
    graded: true,
    full_pass: true,
    score: 1,
    tests_passed: 10,
    tests_total: 10,
    cost_usd: 0.4,
    duration_ms: 60000,
    model: 'm',
    effort: 'high',
    pull_request: 7,
    pull_request_url: 'https://github.com/acme/a/pull/7',
    ...more
  }
}

const nothing = { graded: false, full_pass: null, score: null, tests_passed: undefined }

const cells = [
  cell('a-1', 'mistral-nano', 'mistral', 1),
  cell('a-1', 'claude-haiku', 'claude', 1, {
    attribution: 'grade',
    job_outcomes: ['deferred', 'failed']
  }),
  cell('a-1', 'claude-haiku', 'claude', 2, {
    ...nothing,
    state: 'failed',
    reason: 'timed_out',
    reported_state: 'failed',
    job: null,
    pull_request: null,
    pull_request_url: null
  }),
  cell('a-1', 'claude-haiku', 'claude', 3, {
    ...nothing,
    state: 'not_run',
    reason: 'reclassified',
    attribution: 'manual',
    pull_request_url: 'javascript:alert(1)'
  }),
  cell('a-1', 'kiro-ergo', 'kiro', 1, { model: null, effort: null, cost_usd: null }),
  cell('a-2', 'mistral-nano', 'mistral', 1, { full_pass: false, score: 0.9, tests_passed: 9 }),
  cell('a-2', 'kiro-ergo', 'kiro', 1, { ...nothing })
]

function pair(a: string, b: string, more: Partial<ArmPair> = {}): ArmPair {
  const metric = {
    mean_difference: 0.2,
    interval: [0.1, 0.3] as [number, number],
    tasks: 2,
    left_out: 0,
    a_better: 2,
    b_better: 0,
    tied: 0,
    small_sample: true
  }
  return {
    a,
    b,
    shared_tasks: 2,
    not_comparable_tasks: 0,
    ranking_eligible: true,
    metrics: { reliability_adjusted: metric, submitted_mean: metric, full_pass: metric },
    ...more
  }
}

const unpriced = { mean_usd: null, total_usd: null, reported: 0, jobs: 5, coverage: 0 }

function comparison(overrides: Partial<ArmComparison> = {}): ArmComparison {
  const kiro = {
    cost: unpriced,
    merge_wins: 0,
    ranking_eligible: false,
    ineligible_reasons: [{ code: 'model_unreported', cells: 5 }],
    paired_tier: null
  }
  const arms = [
    arm('mistral-nano', 'Mistral Nano', 'mistral'),
    arm('claude-haiku', 'Claude Haiku', 'claude', {
      cost: { mean_usd: 0.6, total_usd: 1.2, reported: 2, jobs: 5, coverage: 0.4 }
    }),
    arm('kiro-ergo', 'Kiro+Ergo', 'kiro', kiro)
  ]
  const families = { mistral: summary(), claude: summary(), kiro: summary(kiro) }
  const slice = { tasks: 2, cells: 18, families }
  return {
    type: 'arm_comparison',
    benchmark_ids: ['b5', 'b6'],
    set: {
      set_id: 'mistral-5',
      label: 'Mistral 5',
      description: null,
      excluded: [{ benchmark_id: 'b-pilot', reason: 'pilot' }]
    },
    totals: { ...summary({ cells: 18 }), all_cells: 24 },
    duplicates: { superseded_cells: 6, superseded: [] },
    arms,
    families: [
      { ...families.mistral, id: 'mistral', label: 'Mistral', arms: [], ranking_eligible: true },
      { ...families.claude, id: 'claude', label: 'Claude', arms: [], ranking_eligible: true },
      { ...families.kiro, id: 'kiro', label: 'Kiro+Ergo', arms: [], ranking_eligible: false }
    ],
    slices: {
      tier: [{ key: 'easy', label: 'easy', ...slice }],
      repo: [{ key: 'acme/a', label: 'acme/a', ...slice }],
      issue_type: [{ key: 'untagged', label: 'untagged', ...slice }]
    },
    merges: {
      tasks: 2,
      merged: 2,
      all_failed: 0,
      undecided: [],
      by_arm: {},
      by_family: {},
      unattributed: []
    },
    pairs: {
      families: [pair('mistral', 'claude'), pair('mistral', 'kiro', { ranking_eligible: false })],
      arms: [pair('mistral-nano', 'claude-haiku'), pair('mistral-nano', 'kiro-ergo')],
      method: 'bootstrap'
    },
    tasks: [
      {
        task_id: 'a-1',
        benchmark_ids: ['b6'],
        issue: 1,
        repo: { value: 'acme/a', source: 'inferred' },
        tier: { value: 'easy', source: 'manual' },
        issue_type: { value: null, source: 'untagged' },
        comparable: true,
        winner: 'mistral-nano'
      },
      {
        task_id: 'a-2',
        benchmark_ids: ['b6'],
        issue: 2,
        repo: { value: null, source: 'untagged' },
        tier: { value: 'easy', source: 'inferred' },
        issue_type: { value: 'ui', source: 'backfill' },
        comparable: false,
        winner: null
      }
    ],
    attribution: { by_grade: [], manual: [], not_applied: [] },
    cells,
    warnings: ['Not eligible for ranking: Kiro+Ergo.'],
    ...overrides
  }
}

function stored(set_id: string, label: string | null): BenchSet {
  return {
    set_id,
    label,
    description: null,
    benchmark_ids: ['b5'],
    supersedes: [],
    excluded: [],
    updated_at: 'u'
  }
}

function groupings(sets = [stored('mistral-5', 'Mistral 5'), stored('other', null)]) {
  const all: BenchGroupings = {
    sets,
    tiers: ['easy', 'medium', 'hard'],
    issue_types: { ui: 'UI', backend: 'Backend / API / persistence' }
  }
  return all
}

const onSelectSet = vi.fn()

async function open(result = comparison()) {
  benchGroupings.compare.mockResolvedValue(result)
  render(<ArmComparisonPage setId="mistral-5" onSelectSet={onSelectSet} />)
  await screen.findByTestId('arm-totals')
}

const card = (id: string) => screen.getByTestId(`card-${id}`)

beforeEach(() => {
  vi.clearAllMocks()
  useArmComparisonStore.setState(INITIAL_ARM_COMPARISON_STATE)
  useBenchmarkStore.setState(INITIAL_BENCHMARK_STATE)
  benchGroupings.get.mockResolvedValue(groupings())
  benchGroupings.tag.mockResolvedValue({})
})

describe('ArmComparisonPage', () => {
  it('says what was counted, superseded and left out', async () => {
    await open()

    const totals = screen.getByTestId('arm-totals')
    expect(totals).toHaveTextContent('2 / 2 / 2')
    expect(totals).toHaveTextContent('6 duplicate cells superseded')
    expect(totals).toHaveTextContent('b-pilot (pilot)')
    expect(screen.getByTestId('arm-warnings')).toHaveTextContent('Kiro+Ergo')
  })

  it('puts n and the cells with no submission on every score row', async () => {
    await open()

    const row = within(card('arm-scores')).getByLabelText(/^Mistral Nano:/)
    expect(row).toHaveTextContent('75% / 50%')
    expect(row).toHaveTextContent('n=6 · 2 without a submission')
    fireEvent.mouseEnter(row)
    expect(screen.getByRole('tooltip')).toHaveTextContent(
      'Reliability-adjusted: 50.0% (n=6, 2 counted as 0)'
    )
    expect(screen.getByRole('tooltip')).toHaveTextContent('1 failed, nothing submitted · 1 not run')
    fireEvent.mouseLeave(row)
    expect(card('arm-scores')).toHaveTextContent('did not report a model')
    for (const field of ['tier', 'repo', 'issue_type']) {
      expect(card(`arm-by-${field}`)).toHaveTextContent('n=6 · 2 without a submission')
      expect(card(`arm-by-${field}`)).toHaveTextContent('2 issues · 18 cells')
    }
  })

  it('names the arm whose cost was not reported rather than drawing it at zero', async () => {
    await open()

    expect(screen.getByTestId('arm-cost-missing')).toHaveTextContent(
      'Kiro+Ergo (0 of 5 jobs priced)'
    )
    const chart = within(card('arm-cost')).getByRole('img')
    expect(chart).toHaveTextContent('Claude Haiku (40% priced)')
    expect(chart).not.toHaveTextContent('Kiro')
  })

  it('says so when no arm reported a cost', async () => {
    await open(comparison({ arms: [arm('kiro-ergo', 'Kiro+Ergo', 'kiro', { cost: unpriced })] }))
    expect(card('arm-cost')).toHaveTextContent('No arm reported its cost.')
  })

  it('accounts for every cell and why it has no submission', async () => {
    await open()

    const rows = within(card('arm-cells')).getAllByRole('row')
    expect(rows.at(-1)).toHaveTextContent('All arms')
    expect(rows[1]).toHaveTextContent('1 timed out, 1 dispatch refused')
  })

  it('names the cells counted on their grade, reclassified, or no longer so', async () => {
    const of = (trial: number) => ({
      benchmark_id: 'b6',
      task_id: 'a-1',
      arm: 'claude-haiku',
      team: 'claude-haiku',
      trial,
      job: 'j',
      job_outcomes: ['deferred', 'failed']
    })
    const change = {
      from: 'submitted' as const,
      to: 'not_run' as const,
      reason: 'Wrong branch.',
      by: 'allen',
      at: '2026-12-31T10:00:00Z'
    }
    await open(
      comparison({
        attribution: {
          by_grade: [of(1)],
          manual: [{ ...of(3), ...change }],
          not_applied: [{ ...of(2), ...change, by: null, why: 'the cell has another job now' }]
        }
      })
    )
    const notes = screen.getByTestId('arm-attribution')
    expect(notes).toHaveTextContent('1 counted as submitted on their grade')
    expect(notes).toHaveTextContent('a-1 Claude Haiku trial 1 (deferred, failed)')
    expect(notes).toHaveTextContent(
      'trial 3: submitted → not run, by allen on 2026-12-31. Wrong branch.'
    )
    expect(notes).toHaveTextContent('not applied, because the cell has another job now')
  })

  it('opens an issue to each cell, with why it has no score', async () => {
    await open()
    const drill = card('arm-drill')
    const row = screen.getByTestId('drill-a-1')
    expect(row).toHaveTextContent('Mistral Nano ★')
    expect(row).toHaveTextContent('✓ 10/10 ‡')
    expect(row).toHaveTextContent('✕ failed')
    expect(row).toHaveTextContent('✕ not run ✎')
    expect(screen.getByTestId('drill-a-2')).toHaveTextContent('9/10')
    expect(screen.getByTestId('drill-a-2')).toHaveTextContent('ungraded')
    expect(within(drill).getByText(/Kiro\+Ergo †/)).toBeInTheDocument()

    const button = within(drill).getByRole('button', { name: 'a-1' })
    fireEvent.click(button)
    expect(button).toHaveAttribute('aria-expanded', 'true')
    expect(drill).toHaveTextContent(
      'submitted · counted on its grade; its job ended deferred, failed'
    )
    expect(drill).toHaveTextContent('failed, nothing submitted · timed out')
    expect(drill).toHaveTextContent('reclassified by hand from submitted')
    expect(drill).toHaveTextContent('not reported')
    // Only a web address is made a link.
    const links = within(drill).getAllByRole('link', { name: '#7' })
    expect(links).toHaveLength(3)
    for (const link of links) {
      expect(link).toHaveAttribute('href', 'https://github.com/acme/a/pull/7')
    }
    fireEvent.click(button)
    expect(within(drill).queryByRole('link')).toBeNull()
  })

  it('filters issues and says how many cells are left', async () => {
    await open()
    const count = screen.getByTestId('arm-drill-count')
    expect(count).toHaveTextContent('2 of 2 issues, 7 of 7 cells.')
    const show = screen.getByLabelText('Show')
    for (const [value, left] of [
      ['missing', '1 of 2 issues, 5 of 7 cells.'],
      ['full', '1 of 2 issues, 5 of 7 cells.'],
      ['none_full', '1 of 2 issues, 2 of 7 cells.']
    ]) {
      fireEvent.change(show, { target: { value } })
      expect(count).toHaveTextContent(left)
    }
    fireEvent.change(show, { target: { value: 'all' } })
    fireEvent.change(screen.getByLabelText('Find an issue'), { target: { value: 'A-2' } })
    expect(count).toHaveTextContent('1 of 2 issues, 2 of 7 cells.')
  })

  it('uses a log scale, and says so, when one arm costs many times another', async () => {
    const cost = { mean_usd: 11, total_usd: 55, reported: 5, jobs: 5, coverage: 1 }
    await open(
      comparison({
        arms: [
          arm('mistral-nano', 'Mistral Nano', 'mistral'),
          arm('claude-opus', 'Claude Opus', 'claude', { cost })
        ]
      })
    )
    const chart = within(card('arm-cost')).getByRole('img')
    expect(chart).toHaveTextContent('(log scale)')
    expect(chart).toHaveTextContent('$1.00')
    expect(chart).toHaveTextContent('$10.00')
    expect(chart).not.toHaveTextContent('$100.00')
  })

  it('counts wins by family with what was not decided or not attributed', async () => {
    const base = comparison()
    await open({
      ...base,
      merges: {
        ...base.merges,
        undecided: ['a-2'],
        unattributed: [{ task_id: 'a-9', arm: null }]
      }
    })
    expect(screen.getByTestId('arm-wins-totals')).toHaveTextContent(
      'Mistral 1 · Claude 1 · Kiro+Ergo 0. Of 2 issues, 2 merged, 0 all failed, 1 undecided, ' +
        'and 1 merged with no known arm'
    )
  })

  it('pairs the families and the arms of one tier', async () => {
    await open()

    const chart = within(card('arm-pairs')).getByRole('img')
    expect(chart).toHaveTextContent('Mistral − Claude')
    expect(chart).toHaveTextContent('Mistral − Kiro+Ergo †')
    expect(chart).toHaveTextContent('Mistral Nano − Claude Haiku')
    expect(chart).not.toHaveTextContent('Mistral Nano − Kiro')
  })

  it('says when no arms share an issue', async () => {
    await open(comparison({ pairs: { families: [], arms: [], method: '' } }))
    expect(card('arm-pairs')).toHaveTextContent('No two arms share an issue.')
  })

  it('has a table behind every chart', async () => {
    const bare = pair('mistral', 'claude')
    bare.metrics.reliability_adjusted = {
      ...bare.metrics.reliability_adjusted,
      mean_difference: null,
      interval: null
    }
    await open(comparison({ pairs: { families: [bare], arms: [], method: '' } }))

    const ids = ['scores', 'cost', 'wins', 'pairs', 'by-tier', 'by-repo', 'by-issue_type']
    for (const id of ids) {
      const region = card(`arm-${id}`)
      fireEvent.click(within(region).getByText('Table'))
      expect(within(region).getByRole('table')).toHaveTextContent('Mistral')
    }
  })

  it('corrects a tag, clears one, and reads the comparison again', async () => {
    await open()

    fireEvent.change(screen.getByLabelText('a-1 type'), { target: { value: 'backend' } })
    await waitFor(() => expect(benchGroupings.compare).toHaveBeenCalledTimes(2))
    expect(benchGroupings.tag).toHaveBeenLastCalledWith([{ task_id: 'a-1', issue_type: 'backend' }])

    await waitFor(() => expect(screen.getByLabelText('a-1 tier')).toBeEnabled())
    fireEvent.change(screen.getByLabelText('a-1 tier'), { target: { value: '' } })
    await waitFor(() => expect(benchGroupings.compare).toHaveBeenCalledTimes(3))
    expect(benchGroupings.tag).toHaveBeenLastCalledWith([{ task_id: 'a-1', clear: ['tier'] }])
  })

  it('shows a cleared type as untagged and counts it', async () => {
    const base = comparison()
    const [first, second] = base.tasks
    await open({
      ...base,
      tasks: [{ ...first, issue_type: { value: null, source: 'manual' } }, second]
    })
    expect(screen.getByLabelText('a-1 type')).toHaveDisplayValue('untagged')
    expect(card('arm-by-issue_type')).toHaveTextContent('1 issues are untagged.')
  })

  it('saves a repository when it changed, and only then', async () => {
    await open()
    const input = screen.getByLabelText('a-2 repository')

    fireEvent.blur(input)
    expect(benchGroupings.tag).not.toHaveBeenCalled()

    input.focus()
    fireEvent.change(input, { target: { value: ' acme/b ' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() =>
      expect(benchGroupings.tag).toHaveBeenCalledWith([{ task_id: 'a-2', repo: 'acme/b' }])
    )
  })

  it('shows why a correction was refused', async () => {
    await open()
    benchGroupings.tag.mockRejectedValue(new ApiError('Not a repo', { status: 422 }))
    fireEvent.change(screen.getByLabelText('a-1 type'), { target: { value: 'ui' } })
    expect(await screen.findByTestId('arm-save-error')).toHaveTextContent('Not a repo')
  })

  it('opens the first set when none is named, and another when it is picked', async () => {
    benchGroupings.compare.mockResolvedValue(comparison())
    render(<ArmComparisonPage setId={null} onSelectSet={onSelectSet} />)
    await screen.findByTestId('arm-totals')
    expect(benchGroupings.compare).toHaveBeenCalledWith('mistral-5')

    fireEvent.change(screen.getByLabelText('Canonical set'), { target: { value: 'other' } })
    expect(onSelectSet).toHaveBeenCalledWith('other')
  })

  it('offers to try again when the groupings or the comparison fail', async () => {
    benchGroupings.get.mockRejectedValueOnce(new ApiError('No table', { status: 503 }))
    benchGroupings.compare.mockRejectedValueOnce(new ApiError('No such set', { status: 404 }))
    render(<ArmComparisonPage setId="mistral-5" onSelectSet={onSelectSet} />)
    expect(await screen.findByText('No table')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('No such set')).toBeInTheDocument()

    benchGroupings.compare.mockResolvedValue(comparison())
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByTestId('arm-totals')).toBeInTheDocument()
  })

  it('creates a set, the pilot left out, and never over one that exists', async () => {
    benchGroupings.get.mockResolvedValue(groupings([stored('old', 'Old')]))
    benchGroupings.compare.mockResolvedValue(comparison())
    benchmarks.list.mockResolvedValue({
      items: ['b5', 'b6', 'b-pilot'].map(benchmark_id => ({ benchmark_id })),
      truncated: false
    })
    render(<ArmComparisonPage setId={null} onSelectSet={onSelectSet} />)
    fireEvent.click(await screen.findByRole('button', { name: 'New set' }))
    fireEvent.change(await screen.findByLabelText('b5'), { target: { value: 'in' } })
    fireEvent.change(screen.getByLabelText('b-pilot'), { target: { value: 'pilot' } })

    fireEvent.change(screen.getByTestId('new-set-id'), { target: { value: 'old' } })
    expect(screen.getByTestId('new-set-save')).toBeDisabled()

    fireEvent.change(screen.getByTestId('new-set-id'), { target: { value: 'mistral-5' } })
    benchGroupings.saveSet.mockRejectedValueOnce(new ApiError('Refused', { status: 400 }))
    fireEvent.click(screen.getByTestId('new-set-save'))
    expect(await screen.findByTestId('arm-save-error')).toHaveTextContent('Refused')
    expect(onSelectSet).not.toHaveBeenCalled()

    benchGroupings.saveSet.mockResolvedValue(stored('mistral-5', null))
    fireEvent.click(screen.getByTestId('new-set-save'))
    await waitFor(() => expect(onSelectSet).toHaveBeenCalledWith('mistral-5'))
    expect(benchGroupings.saveSet).toHaveBeenLastCalledWith({
      set_id: 'mistral-5',
      benchmark_ids: ['b5'],
      excluded: [{ benchmark_id: 'b-pilot', reason: 'pilot' }]
    })
  })

  it('says what to do when there is no set', async () => {
    benchGroupings.get.mockResolvedValue(groupings([]))
    render(<ArmComparisonPage setId={null} onSelectSet={onSelectSet} />)
    expect(await screen.findByText('No canonical set yet')).toBeInTheDocument()
    expect(benchGroupings.compare).not.toHaveBeenCalled()
  })
})

describe('the comparison store', () => {
  it('shows only the set opened last', async () => {
    let answerFirst!: (value: ArmComparison) => void
    benchGroupings.compare
      .mockReturnValueOnce(new Promise(resolve => (answerFirst = resolve)))
      .mockResolvedValueOnce(comparison({ benchmark_ids: ['second'] }))
    const { open: openSet } = useArmComparisonStore.getState()
    const first = openSet('one')
    await openSet('two')
    answerFirst(comparison({ benchmark_ids: ['first'] }))
    await first
    expect(useArmComparisonStore.getState().comparison?.benchmark_ids).toEqual(['second'])
  })
})

describe('the words for a summary', () => {
  it('names pending and ungraded cells, unknown reasons and unknown families', () => {
    const waiting = summary({
      outcomes: { full_pass: 0, partial: 0, no_submission: 0, ungraded: 2, pending: 1 },
      reasons: {}
    })
    waiting.states.pending = 1
    expect(view.shortNote(waiting)).toBe('n=6 · 0 without a submission · 2 ungraded · 1 pending')
    expect(view.coverageNote(waiting)).toBe(
      '4 of 6 submitted · 1 failed, nothing submitted · 1 not run · 1 pending · 2 not graded'
    )
    expect(view.reasonsText(waiting)).toBe('—')
    expect(view.reasonText('microvm_gone')).toBe('microvm gone')
    expect(view.familySlot('else')).toBeNull()
    expect(view.ineligibleText([{ code: 'new_code', cells: 1 }])).toBe('1 cells new_code')
  })
})
