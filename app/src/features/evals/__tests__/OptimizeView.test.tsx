/**
 * OptimizeView: a suite and a window in, the evaluations that can be read together out, with
 * every one left out accounted for and two arms paired. The store behind it is the real one;
 * only the API is not.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type {
  CaseOutcome,
  CompatibleEvaluation,
  HistoryExclusion,
  OptimizeParams,
  OptimizePreview,
  PairedCase
} from '../../../api'

const suitesMock = vi.fn()
const optimizeMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: { ...actual.api.evaluations, suites: suitesMock, optimize: optimizeMock }
    }
  }
})

const { ApiError } = await import('../../../api')
const { INITIAL_OPTIMIZE_STATE, useOptimizeStore, windowBound } = await import('../../../stores')
const { formatTs } = await import('../optimizeFormat')
const OptimizeView = (await import('../OptimizeView')).default

const ts = (day: number) => `2026-08-0${day}T12:00:00+00:00`

function compatible(
  id: string,
  day: number,
  arm: string | null,
  counts: Partial<Record<CaseOutcome, number>> = { passed: 2 }
): CompatibleEvaluation {
  return {
    evaluation_id: id,
    ts: ts(day),
    arm,
    status: 'completed',
    repeats: 1,
    cases: [],
    counts: { passed: 0, failed: 0, error: 0, missing: 0, ...counts }
  }
}

function preview(overrides: Partial<OptimizePreview> = {}): OptimizePreview {
  return {
    source: {
      suite_name: 'support',
      definition_fingerprint: 'cases-print',
      case_ids: ['refund', 'hours'],
      pass_threshold: 0.7,
      rubric_fingerprint: 'rubric-print',
      canonical_evaluation_id: 'e2'
    },
    window: { since: null, until: null },
    compatible: [compatible('e1', 1, 'primary'), compatible('e2', 2, 'fallback')],
    exclusions: [],
    arms: [
      { arm: 'primary', evaluations: ['e1'], count: 1 },
      { arm: 'fallback', evaluations: ['e2'], count: 1 }
    ],
    truncated: false,
    ...overrides
  }
}

function side(evaluationId: string, outcome: CaseOutcome, overrides = {}) {
  return {
    evaluation_id: evaluationId,
    id: 'c',
    outcome,
    status: outcome === 'missing' ? null : outcome,
    score: null,
    scores: [],
    repeats: [],
    run_ids: [],
    ...overrides
  }
}

const PAIRS: PairedCase[] = [
  {
    id: 'refund',
    reference: [side('e1', 'passed', { scores: [1, 0.9] })],
    candidate: [side('e2', 'failed', { scores: [0.2, 0.4] })],
    paired: true
  },
  {
    id: 'hours',
    reference: [side('e1', 'passed', { scores: [1, 1] })],
    candidate: [side('e2', 'error', { error: { message: 'model unavailable' } })],
    paired: false
  }
]

/** Answer as the API does: `paired` only when both arms are asked for. */
function answering(answer: OptimizePreview, cases = PAIRS) {
  optimizeMock.mockImplementation((params: OptimizeParams) => {
    if (!params.reference_arm || !params.candidate_arm) return Promise.resolve(answer)
    const ran = (name?: string) => answer.arms.find(({ arm }) => arm === name)?.evaluations ?? []
    return Promise.resolve({
      ...answer,
      paired: {
        reference_arm: params.reference_arm,
        candidate_arm: params.candidate_arm,
        reference_evaluations: ran(params.reference_arm),
        candidate_evaluations: ran(params.candidate_arm),
        cases,
        paired_cases: cases.filter(({ paired }) => paired).length
      }
    })
  })
}

const pick = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } })

/** Open the panel and choose the suite. */
async function chosen(answer: OptimizePreview = preview(), cases?: PairedCase[]) {
  answering(answer, cases)
  const view = render(<OptimizeView />)
  await screen.findByLabelText('Source suite')
  pick('Source suite', 'support')
  await waitFor(() => expect(screen.getByTestId('optimize-status')).toHaveTextContent('left out'))
  return view
}

beforeEach(async () => {
  suitesMock.mockReset().mockResolvedValue({
    items: [
      { name: 'support', evaluations: 3, first_ts: ts(1), last_ts: ts(3) },
      { name: 'billing', evaluations: 1, first_ts: ts(1), last_ts: ts(1) }
    ],
    truncated: false
  })
  optimizeMock.mockReset()
  await useOptimizeStore.getState().choose({ suite: null })
  useOptimizeStore.setState({ ...INITIAL_OPTIMIZE_STATE })
})

describe('OptimizeView: picking a source', () => {
  it('offers the suites in the history, and previews none until one is picked', async () => {
    render(<OptimizeView />)

    expect(screen.getByTestId('optimize-suites-loading')).toBeInTheDocument()
    const select = await screen.findByLabelText('Source suite')
    expect(
      within(select)
        .getAllByRole('option')
        .map(option => option.textContent)
    ).toEqual(['Choose a suite…', 'support', 'billing'])
    expect(optimizeMock).not.toHaveBeenCalled()
    expect(screen.queryByTestId('optimize-status')).not.toBeInTheDocument()
  })

  it('takes the reader to it as it opens', () => {
    suitesMock.mockReturnValue(new Promise(() => {}))
    render(<OptimizeView />)

    expect(screen.getByRole('heading', { name: 'Optimize' })).toHaveFocus()
  })

  it('says how much history the chosen suite has', async () => {
    await chosen()

    expect(screen.getByLabelText('Source suite')).toHaveAccessibleDescription(
      `3 evaluations, from ${formatTs(ts(1))} to ${formatTs(ts(3))}`
    )
  })

  it('reads the cloud history when that is the one on show', async () => {
    const { rerender } = render(<OptimizeView />)
    await screen.findByLabelText('Source suite')
    expect(suitesMock).toHaveBeenLastCalledWith({ execution: undefined }, expect.anything())

    rerender(<OptimizeView execution="cloud" />)

    await waitFor(() =>
      expect(suitesMock).toHaveBeenLastCalledWith({ execution: 'cloud' }, expect.anything())
    )
    expect(screen.getByTestId('optimize')).toHaveTextContent('This reads cloud evaluations')
  })

  it('says so when there is no suite to pick', async () => {
    suitesMock.mockResolvedValue({ items: [], truncated: false })
    render(<OptimizeView />)

    expect(await screen.findByText('No suites to choose from yet')).toBeInTheDocument()
    expect(screen.queryByLabelText('Source suite')).not.toBeInTheDocument()
  })

  it('reports suites that could not be loaded, and tries again', async () => {
    suitesMock.mockRejectedValueOnce(new ApiError('Network down'))
    render(<OptimizeView />)

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Could not load the suites')
    expect(alert).toHaveTextContent('Network down')

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByLabelText('Source suite')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('says when the list of suites is only of the newest history', async () => {
    suitesMock.mockResolvedValue({
      items: [{ name: 'support', evaluations: 3, first_ts: ts(1), last_ts: ts(3) }],
      truncated: true
    })
    render(<OptimizeView />)

    expect(await screen.findByTestId('optimize-truncated')).toHaveTextContent(
      'only its newest evaluations were read'
    )
  })

  it('closes when told to, and has no way to when nobody is listening', () => {
    suitesMock.mockReturnValue(new Promise(() => {}))
    const onClose = vi.fn()
    const { unmount } = render(<OptimizeView onClose={onClose} />)
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    expect(onClose).toHaveBeenCalledTimes(1)
    unmount()

    render(<OptimizeView />)
    expect(screen.queryByRole('button', { name: 'Close' })).not.toBeInTheDocument()
  })
})

describe('OptimizeView: the window', () => {
  it('asks about the times chosen, in this browser’s time', async () => {
    await chosen()

    pick('From', '2026-08-01T09:30')
    pick('To', '2026-08-02T09:30')

    expect(optimizeMock.mock.lastCall?.[0]).toMatchObject({
      suite: 'support',
      since: windowBound('2026-08-01T09:30', 'since'),
      until: windowBound('2026-08-02T09:30', 'until')
    })
    await waitFor(() => expect(screen.getByLabelText('To')).toHaveValue('2026-08-02T09:30'))
  })

  it('shows a window that ends before it starts on the field, not as a failure', async () => {
    await chosen()
    optimizeMock.mockRejectedValue(
      new ApiError('The window ends before it starts', { code: 'optimize_window_inverted' })
    )

    pick('To', '2020-01-01T00:00')

    await waitFor(() => expect(screen.getByLabelText('To')).toBeInvalid())
    expect(screen.getByLabelText('To')).toHaveAccessibleDescription(
      'The window ends before it starts.'
    )
    expect(screen.queryByText('Could not read the history')).not.toBeInTheDocument()
    expect(screen.queryByTestId('optimize-compatible')).not.toBeInTheDocument()
  })
})

describe('OptimizeView: the preview', () => {
  it('counts each evaluation’s passes, failures, errors and missing results apart', async () => {
    await chosen(
      preview({
        compatible: [
          compatible('e1', 1, 'primary', { passed: 4, failed: 3, error: 2, missing: 1 }),
          { ...compatible('e2', 2, null), repeats: null }
        ]
      })
    )

    const table = screen.getByTestId('optimize-compatible-table')
    expect(
      within(table)
        .getAllByRole('columnheader')
        .map(cell => cell.textContent)
    ).toEqual(['Evaluated', 'Arm', 'Repeats', 'Pass', 'Fail', 'Error', 'No result'])
    const cells = (id: string) =>
      within(screen.getByTestId(`optimize-compatible-${id}`))
        .getAllByRole('cell')
        .map(cell => cell.textContent)
    expect(cells('e1')).toEqual(['primary', '1', '4', '3', '2', '1'])
    expect(cells('e2')).toEqual(['none', '—', '2', '0', '0', '0'])
    expect(within(table).getByRole('link', { name: formatTs(ts(1)) })).toHaveAttribute(
      'href',
      '#/evals/e1'
    )
  })

  it('says what the evaluations were matched against', async () => {
    await chosen()

    const source = screen.getByTestId('optimize-source')
    expect(source).toHaveTextContent(
      `Matched against the newest completed evaluation, ${formatTs(ts(2))}: 2 cases, passing at 0.7.`
    )
    expect(source).toHaveTextContent('cases cases-print · rubric rubric-print')
    expect(within(source).getByRole('link')).toHaveAttribute('href', '#/evals/e2')
  })

  it('accounts for every evaluation left out, with the reason and what differed', async () => {
    const exclusion = (id: string, reason: string, message: string): HistoryExclusion => ({
      evaluation_id: id,
      reason,
      message,
      detail: { ts: ts(3), arm: 'primary' }
    })
    await chosen(
      preview({
        exclusions: [
          exclusion('x1', 'incompatible_case_definition', 'Its cases differ: changed refund.'),
          exclusion('x2', 'incompatible_rubric', 'It was graded with a different rubric.'),
          exclusion('x3', 'incompatible_threshold', 'Its cases pass at 0.9.'),
          exclusion('x4', 'incomplete', 'It did not complete (status: running).'),
          exclusion('x5', 'malformed', 'Its suite has no cases.'),
          exclusion('x6', 'outside_window', 'It ran outside the window.'),
          exclusion('x7', 'different_suite', 'It ran the suite billing.'),
          exclusion('x8', 'not_suite', 'It is a determinism evaluation.')
        ]
      })
    )

    expect(screen.getByTestId('optimize-status')).toHaveTextContent(
      '2 compatible evaluations, 8 left out.'
    )
    const group = (reason: string) => screen.getByTestId(`optimize-exclusion-${reason}`)
    for (const [reason, label, message, id] of [
      ['incompatible_case_definition', 'Different cases (1)', 'changed refund', 'x1'],
      ['incompatible_rubric', 'Judged differently (1)', 'a different rubric', 'x2'],
      ['incompatible_threshold', 'Different pass threshold (1)', 'pass at 0.9', 'x3'],
      ['incomplete', 'Not finished (1)', 'status: running', 'x4'],
      ['malformed', 'Cannot be read (1)', 'no cases', 'x5'],
      ['outside_window', 'Outside the window (1)', 'outside the window', 'x6'],
      ['different_suite', 'Other suites (1)', 'the suite billing', 'x7'],
      ['not_suite', 'Not suites (1)', 'a determinism evaluation', 'x8']
    ]) {
      expect(group(reason)).toHaveTextContent(label)
      expect(group(reason)).toHaveTextContent(message)
      expect(within(group(reason)).getByText(formatTs(ts(3)))).toHaveAttribute(
        'href',
        `#/evals/${id}`
      )
    }
    // What is about this suite is open to read; the rest is counted, a click away.
    expect(group('incompatible_rubric').querySelector('details')).toHaveAttribute('open')
    expect(group('different_suite').querySelector('details')).not.toHaveAttribute('open')
  })

  it('says only how many evaluations belong to other users', async () => {
    const theirs = { evaluation_id: null, reason: 'restricted', message: 'It belongs to another…' }
    await chosen(preview({ exclusions: [theirs, theirs] }))

    const group = screen.getByTestId('optimize-exclusion-restricted')
    expect(group).toHaveTextContent('Restricted (2) Belongs to another user')
    expect(within(group).queryByRole('link')).not.toBeInTheDocument()
    expect(within(group).queryByRole('listitem')).not.toBeInTheDocument()
  })

  it('names an evaluation by its id when it does not say when it ran', async () => {
    const undated = {
      evaluation_id: 'x9',
      reason: 'malformed',
      message: 'Its time cannot be read.',
      detail: { ts: null, arm: null }
    }
    await chosen(preview({ exclusions: [undated] }))

    expect(screen.getByRole('link', { name: 'x9' })).toHaveAttribute('href', '#/evals/x9')
  })

  it('with nothing compatible, says so and why, and offers no arms', async () => {
    await chosen(
      preview({
        source: null,
        compatible: [],
        arms: [],
        exclusions: [
          { evaluation_id: 'x', reason: 'outside_window', message: 'It ran outside the window.' }
        ]
      })
    )

    expect(screen.getByText('Nothing to compare here')).toBeInTheDocument()
    expect(screen.getByTestId('optimize-exclusion-outside_window')).toBeInTheDocument()
    expect(screen.queryByTestId('optimize-source')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Reference arm')).not.toBeInTheDocument()
  })

  it('has nothing to list as left out when nothing was', async () => {
    await chosen()

    expect(screen.getByTestId('optimize-status')).toHaveTextContent('0 left out')
    expect(screen.queryByTestId('optimize-exclusions')).not.toBeInTheDocument()
  })

  it('says when only the newest of the history was read', async () => {
    await chosen(preview({ truncated: true }))

    expect(screen.getByTestId('optimize-truncated')).toBeInTheDocument()
  })

  it('says it is reading, and keeps what is on show until the answer', async () => {
    await chosen()
    let answer!: (value: OptimizePreview) => void
    optimizeMock.mockReturnValue(new Promise(resolve => (answer = resolve)))

    pick('From', '2026-08-01T09:30')

    expect(screen.getByTestId('optimize-status')).toHaveTextContent('Reading the history…')
    expect(screen.getByTestId('optimize-compatible-e1')).toBeInTheDocument()
    await act(async () => answer(preview({ compatible: [compatible('e2', 2, 'fallback')] })))
    expect(screen.getByTestId('optimize-status')).toHaveTextContent('1 compatible evaluation,')
    expect(screen.queryByTestId('optimize-compatible-e1')).not.toBeInTheDocument()
  })

  it('reports a history that could not be read, and tries again', async () => {
    await chosen()
    optimizeMock.mockRejectedValueOnce(new ApiError('Network down'))
    pick('From', '2026-08-01T09:30')

    expect(await screen.findByText('Could not read the history')).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent('Network down')
    expect(screen.queryByTestId('optimize-compatible')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByTestId('optimize-compatible')).toBeInTheDocument()
  })
})

describe('OptimizeView: pairing two arms', () => {
  async function paired(answer?: OptimizePreview, cases?: PairedCase[]) {
    await chosen(answer, cases)
    pick('Reference arm', 'primary')
    pick('Candidate arm', 'fallback')
    await screen.findByTestId('optimize-paired-table')
  }

  it('offers the named arms, and never one arm for both sides', async () => {
    const answer = preview()
    await chosen({
      ...answer,
      arms: [...answer.arms, { arm: null, evaluations: ['e3', 'e4'], count: 2 }]
    })
    const options = (label: string) =>
      within(screen.getByLabelText(label)).getAllByRole<HTMLOptionElement>('option')

    expect(options('Reference arm').map(option => option.textContent)).toEqual([
      'Choose an arm…',
      'primary (1 evaluation)',
      'fallback (1 evaluation)'
    ])

    pick('Reference arm', 'primary')
    await waitFor(() => expect(screen.getByLabelText('Reference arm')).toHaveValue('primary'))
    expect(
      options('Candidate arm')
        .filter(option => option.disabled)
        .map(option => option.value)
    ).toEqual(['primary'])
    // One arm is not a pair, so nothing is asked for yet.
    expect(optimizeMock.mock.lastCall?.[0]).not.toHaveProperty('reference_arm')
    expect(screen.queryByTestId('optimize-paired-table')).not.toBeInTheDocument()
  })

  it('shows every case on both arms, and what the candidate changed', async () => {
    await paired()

    expect(optimizeMock.mock.lastCall?.[0]).toMatchObject({
      reference_arm: 'primary',
      candidate_arm: 'fallback'
    })
    const [refund, hours] = ['refund', 'hours'].map(id =>
      within(screen.getByTestId(`optimize-pair-${id}`))
        .getAllByRole('cell')
        .map(cell => cell.textContent)
    )
    expect(refund).toEqual(['Pass1.00 · 0.90', 'Fail0.20 · 0.40', 'The candidate breaks it'])
    expect(hours).toEqual([
      'Pass1.00 · 1.00',
      'Errormodel unavailable',
      'Not paired: the candidate has no verdict'
    ])
    expect(screen.getByTestId('optimize-pair-summary')).toHaveTextContent(
      '1 of 2 cases paired. fallback fixes 0 and breaks 1.'
    )
    const heading = screen.getByRole('columnheader', { name: /primary \(reference\)/ })
    expect(within(heading).getByRole('link')).toHaveAttribute('href', '#/evals/e1')
  })

  it('keeps an arm’s evaluations apart, and says why nothing is paired', async () => {
    const answer = preview({
      compatible: [
        compatible('e1', 1, 'primary'),
        compatible('e2', 2, 'fallback'),
        compatible('e3', 3, 'primary')
      ],
      arms: [
        { arm: 'primary', evaluations: ['e1', 'e3'], count: 2 },
        { arm: 'fallback', evaluations: ['e2'], count: 1 }
      ]
    })
    const twice: PairedCase = {
      id: 'refund',
      reference: [side('e1', 'passed', { scores: [1] }), side('e3', 'failed', { scores: [0.1] })],
      candidate: [side('e2', 'passed', { scores: [1] })],
      paired: false
    }

    await paired(answer, [twice])

    const [reference, candidate] = within(screen.getByTestId('optimize-pair-refund')).getAllByRole(
      'cell'
    )
    expect(
      within(reference)
        .getAllByRole('listitem')
        .map(item => item.textContent)
    ).toEqual([`Pass1.00${formatTs(ts(1))}`, `Fail0.10${formatTs(ts(3))}`])
    expect(within(reference).getAllByRole('link')[1]).toHaveAttribute('href', '#/evals/e3')
    expect(within(candidate).queryByRole('link')).not.toBeInTheDocument()
    expect(screen.getByTestId('optimize-pair-summary')).toHaveTextContent(
      'primary has 2 in this window. Narrow the window to one run of each.'
    )
  })

  it('keeps an arm chosen when the window leaves it behind, and says it is', async () => {
    await paired()
    const without = preview({ arms: [{ arm: 'primary', evaluations: ['e1'], count: 1 }] })
    optimizeMock.mockImplementation((params: OptimizeParams) =>
      params.candidate_arm
        ? Promise.reject(new ApiError('none', { code: 'optimize_unknown_arm' }))
        : Promise.resolve(without)
    )

    pick('To', '2026-08-01T23:00')

    const candidate = await screen.findByLabelText('Candidate arm')
    await waitFor(() => expect(candidate).toBeInvalid())
    expect(candidate).toHaveValue('fallback')
    expect(candidate).toHaveAccessibleDescription(
      'No compatible evaluation of fallback in this window.'
    )
    expect(screen.getByLabelText('Reference arm')).toBeValid()
    expect(screen.queryByTestId('optimize-paired-table')).not.toBeInTheDocument()
  })

  it('says how to get two named arms when there are not two to choose from', async () => {
    await chosen(preview({ arms: [{ arm: null, evaluations: ['e1', 'e2'], count: 2 }] }))

    expect(screen.getByTestId('optimize-too-few-arms')).toHaveTextContent('--all-arms')
  })

  it('un-choosing an arm takes the pairing away', async () => {
    await paired()

    pick('Candidate arm', '')

    await waitFor(() =>
      expect(screen.queryByTestId('optimize-paired-table')).not.toBeInTheDocument()
    )
    expect(screen.queryByTestId('optimize-too-few-arms')).not.toBeInTheDocument()
  })
})
