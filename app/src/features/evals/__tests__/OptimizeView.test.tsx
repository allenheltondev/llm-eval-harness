/**
 * OptimizeView: asking about a suite's history, what it says is compatible and what is left
 * out and why, and two arms paired. Runs on the real store; only the API is mocked.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type {
  CompatibleEvaluation,
  HistoryCase,
  HistoryExclusion,
  HistoryPreview,
  PairedHistory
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
const { useOptimizeStore } = await import('../../../stores')
const { default: OptimizeView } = await import('../OptimizeView')

const TS = { base: '2026-08-10T12:00:00Z', cand: '2026-08-12T09:00:00Z' }
const local = (ts: string) => new Date(ts).toLocaleString()

function historyCase(id: string, overrides: Partial<HistoryCase> = {}): HistoryCase {
  return {
    id,
    outcome: 'passed',
    status: 'passed',
    score: 1,
    scores: [1],
    repeats: [{ run_id: `run-${id}`, ran: true, score: 1 }],
    run_ids: [`run-${id}`],
    ...overrides
  }
}

const failed: Partial<HistoryCase> = {
  outcome: 'failed',
  status: 'failed',
  score: 0.2,
  scores: [0.2]
}
const missing: Partial<HistoryCase> = {
  outcome: 'missing',
  status: null,
  score: null,
  scores: []
}

function compatible(
  id: string,
  arm: string | null,
  overrides: Partial<CompatibleEvaluation> = {}
): CompatibleEvaluation {
  return {
    evaluation_id: id,
    ts: TS.base,
    arm,
    status: 'completed',
    repeats: 1,
    cases: [],
    counts: { passed: 2, failed: 0, error: 0, missing: 0 },
    ...overrides
  }
}

function excluded(
  reason: string,
  id: string | null,
  message = `Because of ${reason}`
): HistoryExclusion {
  return { evaluation_id: id, reason: reason as HistoryExclusion['reason'], message }
}

/** `primary` then `fallback`, one evaluation each; the latest is the fallback's. */
function preview(overrides: Partial<HistoryPreview> = {}): HistoryPreview {
  return {
    source: {
      suite_name: 'support',
      definition_fingerprint: 'abc',
      case_ids: ['refund', 'hours'],
      pass_threshold: 0.7,
      rubric_fingerprint: 'def',
      canonical_evaluation_id: 'eval-cand'
    },
    window: { since: null, until: null },
    compatible: [
      compatible('eval-base', 'primary', {
        repeats: 3,
        counts: { passed: 11, failed: 12, error: 13, missing: 14 }
      }),
      compatible('eval-cand', 'fallback', { ts: TS.cand })
    ],
    exclusions: [],
    arms: [
      { arm: 'primary', evaluations: ['eval-base'], count: 1 },
      { arm: 'fallback', evaluations: ['eval-cand'], count: 1 }
    ],
    truncated: false,
    ...overrides
  }
}

function paired(overrides: Partial<PairedHistory> = {}): PairedHistory {
  return {
    reference_arm: 'primary',
    candidate_arm: 'fallback',
    reference_evaluations: ['eval-base'],
    candidate_evaluations: ['eval-cand'],
    cases: [],
    paired_cases: 0,
    ...overrides
  }
}

/** A case row with one result a side. */
function row(
  id: string,
  reference: Partial<HistoryCase>,
  candidate: Partial<HistoryCase>,
  isPaired = true
): PairedHistory['cases'][number] {
  return {
    id,
    reference: [{ evaluation_id: 'eval-base', ...historyCase(id, reference) }],
    candidate: [{ evaluation_id: 'eval-cand', ...historyCase(id, candidate) }],
    paired: isPaired
  }
}

const suiteSelect = () => screen.getByLabelText('Source suite')
const previewButton = () => screen.getByRole('button', { name: 'Preview history' })

/** Open the panel and wait for its suites. */
async function open() {
  const view = render(<OptimizeView />)
  await screen.findByRole('option', { name: /^support/ })
  return view
}

/** Open, choose `support` and preview it. */
async function ask(answer: HistoryPreview = preview()) {
  optimizeMock.mockResolvedValueOnce(answer)
  const view = await open()
  fireEvent.change(suiteSelect(), { target: { value: 'support' } })
  fireEvent.click(previewButton())
  await screen.findByTestId('optimize-answer')
  return view
}

/** Preview, then choose both arms and get `pairs` back. */
async function pair(pairs: PairedHistory, answer = preview()) {
  await ask(answer)
  optimizeMock.mockResolvedValueOnce({ ...answer, paired: pairs })
  fireEvent.change(screen.getByLabelText('Reference arm'), { target: { value: 'primary' } })
  fireEvent.change(screen.getByLabelText('Candidate arm'), { target: { value: 'fallback' } })
  await screen.findByTestId('optimize-paired')
}

beforeEach(() => {
  suitesMock.mockReset()
  optimizeMock.mockReset()
  useOptimizeStore.getState().clear()
  suitesMock.mockResolvedValue({
    items: [
      { name: 'support', evaluations: 12, last_ts: TS.cand },
      { name: 'billing', evaluations: 1, last_ts: TS.base }
    ],
    truncated: false
  })
})

describe('OptimizeView: asking', () => {
  it('offers the suites there is history for, and asks about the one chosen', async () => {
    await open()
    expect(
      within(suiteSelect())
        .getAllByRole('option')
        .map(option => option.textContent)
    ).toEqual(['Choose a suite…', 'support (12 evaluations)', 'billing (1 evaluation)'])
    expect(previewButton()).toBeDisabled()
    expect(optimizeMock).not.toHaveBeenCalled()

    optimizeMock.mockReturnValueOnce(new Promise(() => {}))
    fireEvent.change(suiteSelect(), { target: { value: 'billing' } })
    fireEvent.click(previewButton())

    expect(optimizeMock).toHaveBeenCalledWith({ suite: 'billing' }, expect.anything())
    expect(screen.getByTestId('optimize-loading')).toHaveTextContent('Reading history…')
  })

  it("sends the window as the reader's own clock has it", async () => {
    await open()
    optimizeMock.mockReturnValueOnce(new Promise(() => {}))
    fireEvent.change(suiteSelect(), { target: { value: 'support' } })
    fireEvent.change(screen.getByLabelText('From'), { target: { value: '2026-08-10T09:30' } })
    fireEvent.change(screen.getByLabelText('To'), { target: { value: '2026-08-10T09:30' } })
    fireEvent.submit(screen.getByTestId('optimize-form'))

    expect(optimizeMock.mock.calls[0][0]).toEqual({
      suite: 'support',
      since: new Date(2026, 7, 10, 9, 30, 0, 0).toISOString(),
      until: new Date(2026, 7, 10, 9, 30, 59, 999).toISOString()
    })
  })

  it('will not ask about a window that ends before it starts', async () => {
    await open()
    fireEvent.change(suiteSelect(), { target: { value: 'support' } })
    fireEvent.change(screen.getByLabelText('From'), { target: { value: '2026-08-10T09:31' } })
    fireEvent.change(screen.getByLabelText('To'), { target: { value: '2026-08-10T09:30' } })

    expect(screen.getByLabelText('To')).toHaveAccessibleDescription(
      /The window ends before it starts/
    )
    expect(previewButton()).toBeDisabled()

    fireEvent.change(screen.getByLabelText('From'), { target: { value: '' } })
    expect(previewButton()).toBeEnabled()
  })

  it("switches to the cloud lane's suites, and asks that lane", async () => {
    await open()
    fireEvent.change(suiteSelect(), { target: { value: 'support' } })
    suitesMock.mockResolvedValueOnce({
      items: [{ name: 'cloud-suite', evaluations: 2, last_ts: TS.base }],
      truncated: true
    })
    fireEvent.click(screen.getByLabelText('Cloud evaluations'))

    expect(await screen.findByRole('option', { name: /cloud-suite/ })).toBeInTheDocument()
    expect(suitesMock).toHaveBeenLastCalledWith({ execution: 'cloud' }, expect.anything())
    expect(suiteSelect()).toHaveValue('')
    expect(suiteSelect()).toHaveAccessibleDescription(/most recent evaluations/)

    optimizeMock.mockReturnValueOnce(new Promise(() => {}))
    fireEvent.change(suiteSelect(), { target: { value: 'cloud-suite' } })
    fireEvent.click(previewButton())
    expect(optimizeMock.mock.calls[0][0]).toEqual({ suite: 'cloud-suite', execution: 'cloud' })
  })

  it('says how to get a suite when none has run', async () => {
    suitesMock.mockReset()
    suitesMock.mockResolvedValue({ items: [], truncated: false })
    render(<OptimizeView />)

    expect(screen.getByRole('option', { name: 'Loading suites…' })).toBeInTheDocument()
    expect(screen.queryByTestId('optimize-no-suites')).not.toBeInTheDocument()
    expect(await screen.findByTestId('optimize-no-suites')).toHaveTextContent('nimbus eval --suite')
  })

  it('reports suites that cannot be loaded, and tries again', async () => {
    suitesMock.mockReset()
    suitesMock.mockRejectedValueOnce(new Error('Network down'))
    render(<OptimizeView />)
    expect(await screen.findByRole('alert')).toHaveTextContent('Network down')

    suitesMock.mockResolvedValueOnce({
      items: [{ name: 'support', evaluations: 1, last_ts: TS.base }],
      truncated: false
    })
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByRole('option', { name: /support/ })).toBeInTheDocument()
  })

  it('can go back from a lane this server does not have', async () => {
    await open()
    suitesMock.mockRejectedValueOnce(
      new ApiError('No cloud lane here', { code: 'cloud_lane_unavailable', status: 400 })
    )
    fireEvent.click(screen.getByLabelText('Cloud evaluations'))
    expect(await screen.findByRole('alert')).toHaveTextContent('No cloud lane here')
    expect(screen.queryByRole('option', { name: /support/ })).not.toBeInTheDocument()
    expect(screen.queryByTestId('optimize-no-suites')).not.toBeInTheDocument()

    fireEvent.click(screen.getByLabelText('Cloud evaluations'))
    expect(await screen.findByRole('option', { name: /^support/ })).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('reports a history that cannot be read', async () => {
    await open()
    optimizeMock.mockRejectedValueOnce(
      new ApiError('The table is gone', { code: 'internal_error', status: 500 })
    )
    fireEvent.change(suiteSelect(), { target: { value: 'support' } })
    fireEvent.click(previewButton())

    expect(await screen.findByTestId('optimize-error')).toHaveTextContent('The table is gone')
    expect(screen.queryByTestId('optimize-loading')).not.toBeInTheDocument()
  })

  it('finds the question and its answer again after leaving to read an evaluation', async () => {
    const { unmount } = await ask()
    unmount()
    // Newer evaluations have since pushed the suite off the list of recent ones.
    suitesMock.mockResolvedValueOnce({
      items: [{ name: 'billing', evaluations: 9, last_ts: TS.cand }],
      truncated: true
    })
    render(<OptimizeView />)
    await screen.findByRole('option', { name: 'billing (9 evaluations)' })

    expect(suiteSelect()).toHaveValue('support')
    expect(screen.getByTestId('optimize-source')).toHaveTextContent('2 compatible evaluations')
    expect(optimizeMock).toHaveBeenCalledTimes(1)
  })
})

describe('OptimizeView: what is compatible', () => {
  it('says what the evaluations share, and which one set it', async () => {
    await ask()

    const source = screen.getByTestId('optimize-source')
    expect(source).toHaveTextContent(
      `support: 2 compatible evaluations of 2 cases, passing at 0.7. The latest (${local(TS.cand)}) sets`
    )
    expect(within(source).getByRole('link', { name: local(TS.cand) })).toHaveAttribute(
      'href',
      '#/evals/eval-cand'
    )
    expect(screen.queryByTestId('optimize-excluded')).not.toBeInTheDocument()
    expect(screen.queryByTestId('optimize-truncated')).not.toBeInTheDocument()
  })

  it('lists each with its own repeats, keeping failures, errors and missing results apart', async () => {
    await ask()

    const table = within(screen.getByTestId('optimize-compatible'))
    expect(table.getAllByRole('columnheader').map(cell => cell.textContent)).toEqual([
      'Evaluation',
      'Arm',
      'Repeats',
      'Passed',
      'Failed',
      'Errors',
      'No result'
    ])
    const base = screen.getByTestId('optimize-evaluation-eval-base')
    expect(
      within(base)
        .getAllByRole('cell')
        .map(cell => cell.textContent)
    ).toEqual(['primary', '3', '11', '12', '13', '14'])
    expect(within(base).getByRole('link')).toHaveAttribute('href', '#/evals/eval-base')
    expect(base).not.toHaveTextContent('Latest')
    expect(screen.getByTestId('optimize-evaluation-eval-cand')).toHaveTextContent('Latest')
  })

  it('groups what is left out by reason, with a link and the reason for each', async () => {
    await ask(
      preview({
        exclusions: [
          excluded('different_suite', 'other-suite'),
          excluded('incomplete', 'still-running-1', 'It did not complete: its status is running'),
          excluded('incompatible_case_definition', 'old-cases-1', 'changed refund (input)'),
          excluded('restricted', null, 'This evaluation belongs to someone else'),
          excluded('incompatible_case_definition', 'old-cases-2', 'missing hours'),
          excluded('restricted', null, 'This evaluation belongs to someone else'),
          excluded('a_later_reason', 'newer-server')
        ]
      })
    )

    const section = screen.getByTestId('optimize-excluded')
    expect(within(section).getByRole('heading')).toHaveTextContent('Left out (7)')
    // The ones worth a look first, whatever order they came in.
    expect(
      Array.from(section.querySelectorAll('[data-testid]'), group =>
        group.getAttribute('data-testid')
      )
    ).toEqual([
      'optimize-excluded-incompatible_case_definition',
      'optimize-excluded-incomplete',
      'optimize-excluded-restricted',
      'optimize-excluded-different_suite',
      'optimize-excluded-a_later_reason'
    ])

    const cases = screen.getByTestId('optimize-excluded-incompatible_case_definition')
    expect(cases).toHaveTextContent('Different cases (2)')
    expect(cases).toHaveTextContent('changed refund (input)')
    expect(cases).toHaveTextContent('missing hours')
    expect(within(cases).getAllByRole('link', { hidden: true })[0]).toHaveAttribute(
      'href',
      '#/evals/old-cases-1'
    )
  })

  it("says how many are someone else's, with nothing to open", async () => {
    await ask(preview({ exclusions: [excluded('restricted', null), excluded('restricted', null)] }))

    const group = screen.getByTestId('optimize-excluded-restricted')
    expect(group).toHaveTextContent("Someone else's (2)")
    expect(group.querySelector('details, a')).toBeNull()
  })

  it.each([
    'incompatible_rubric',
    'incompatible_threshold',
    'malformed',
    'outside_window',
    'not_suite'
  ])('explains %s in words', async reason => {
    await ask(preview({ exclusions: [excluded(reason, 'eval-x')] }))

    const group = screen.getByTestId(`optimize-excluded-${reason}`)
    expect(group.querySelector('summary')?.textContent).not.toContain(reason)
    expect(group).toHaveTextContent('(1)')
  })

  it('still says what was left out when nothing is compatible', async () => {
    await ask(
      preview({
        source: null,
        compatible: [],
        arms: [],
        exclusions: [excluded('incomplete', 'eval-x')]
      })
    )

    expect(screen.getByText('No finished evaluation of support here')).toBeInTheDocument()
    expect(screen.getByTestId('optimize-excluded-incomplete')).toBeInTheDocument()
    expect(screen.queryByTestId('optimize-arms')).not.toBeInTheDocument()
  })

  it('says when the window holds more than was read', async () => {
    await ask(preview({ truncated: true }))

    expect(screen.getByTestId('optimize-truncated')).toHaveTextContent('Narrow the window')
  })
})

describe('OptimizeView: pairing two arms', () => {
  it('offers the arms that have history, each on one side only', async () => {
    await ask()

    const reference = screen.getByLabelText('Reference arm')
    const candidate = screen.getByLabelText('Candidate arm')
    fireEvent.change(reference, { target: { value: 'primary' } })

    expect(optimizeMock).toHaveBeenCalledTimes(1) // one arm pairs nothing
    expect(within(reference).getByRole('option', { name: 'primary (1 evaluation)' })).toBeEnabled()
    expect(within(candidate).getByRole('option', { name: /primary/ })).toBeDisabled()
    expect(within(candidate).getByRole('option', { name: /fallback/ })).toBeEnabled()
  })

  it('pairs them once both are chosen, and says so while it does', async () => {
    await ask()
    optimizeMock.mockReturnValueOnce(new Promise(() => {}))
    fireEvent.change(screen.getByLabelText('Candidate arm'), { target: { value: 'fallback' } })
    fireEvent.change(screen.getByLabelText('Reference arm'), { target: { value: 'primary' } })

    expect(optimizeMock.mock.lastCall?.[0]).toEqual({
      suite: 'support',
      reference_arm: 'primary',
      candidate_arm: 'fallback'
    })
    expect(screen.getByText('Pairing outcomes…')).toBeInTheDocument()
    expect(screen.getByTestId('optimize-compatible')).toBeInTheDocument()
  })

  it('shows how every case came out on each arm, and what that comes to', async () => {
    await pair(
      paired({
        cases: [
          row('same', {}, {}),
          row('broke', { scores: [1, 0.8] }, failed),
          row('fixed', failed, {}),
          row('neither', failed, failed)
        ],
        paired_cases: 4
      })
    )

    const shown = (id: string) =>
      within(screen.getByTestId(`optimize-pair-${id}`))
        .getAllByRole('cell')
        .map(cell => cell.textContent)
    expect(shown('same')).toEqual(['Pass1.00', 'Pass1.00', 'Both pass'])
    // Each repeat's score, under the evaluation that ran it.
    expect(shown('broke')).toEqual(['Pass1.00 · 0.80', 'Fail0.20', 'Candidate broke it'])
    expect(shown('fixed')).toEqual(['Fail0.20', 'Pass1.00', 'Candidate fixed it'])
    expect(shown('neither')).toEqual(['Fail0.20', 'Fail0.20', 'Both fail'])
    expect(screen.getByTestId('optimize-paired-summary')).toHaveTextContent('4 of 4 cases paired.')
    expect(
      within(screen.getByTestId('optimize-paired'))
        .getAllByRole('columnheader')
        .map(cell => cell.textContent)
    ).toEqual(['Case', 'primary (reference)', 'fallback (candidate)', 'Paired outcome'])
  })

  it('does not call an error, an unjudged answer or a missing result a failure', async () => {
    const error = { message: 'model unavailable' }
    await pair(
      paired({
        cases: [
          row('errored', {}, { outcome: 'error', status: 'error', scores: [0], error }, false),
          row('unjudged', { outcome: 'error', status: 'judge_error', scores: [null] }, {}, false),
          row('absent', {}, missing, false),
          row('fine', {}, {})
        ],
        paired_cases: 1
      })
    )

    const pairRow = (id: string) => screen.getByTestId(`optimize-pair-${id}`)
    expect(within(pairRow('errored')).getByText('Error')).toHaveAttribute('title', error.message)
    expect(pairRow('unjudged')).toHaveTextContent('Not judged—')
    expect(pairRow('absent')).toHaveTextContent('No result')
    for (const id of ['errored', 'unjudged', 'absent']) {
      expect(pairRow(id)).toHaveTextContent('Not paired')
      expect(pairRow(id)).not.toHaveTextContent('Fail')
    }
    const summary = screen.getByTestId('optimize-paired-summary')
    expect(summary).toHaveTextContent('1 of 4 cases paired.')
    expect(summary).toHaveTextContent('which is not a failure')
  })

  it("keeps an arm's evaluations apart when it has several, and says how to pair", async () => {
    const twice = compatible('eval-again', 'primary', { ts: '2026-08-11T12:00:00Z' })
    const answer = preview({ compatible: [...preview().compatible, twice] })
    const both = row('refund', {}, {}, false)
    both.reference.push({ evaluation_id: 'eval-again', ...historyCase('refund', failed) })
    await pair(
      paired({ reference_evaluations: ['eval-base', 'eval-again'], cases: [both] }),
      answer
    )

    const [reference, candidate] = within(screen.getByTestId('optimize-pair-refund')).getAllByRole(
      'cell'
    )
    expect(
      within(reference)
        .getAllByRole('listitem')
        .map(item => item.textContent)
    ).toEqual([`Pass1.00${local(TS.base)}`, `Fail0.20${local(twice.ts)}`])
    expect(within(candidate).queryByRole('link')).not.toBeInTheDocument()
    expect(screen.getByTestId('optimize-paired-summary')).toHaveTextContent(
      'primary has 2. Narrow the window'
    )
  })

  it.each([
    [[], 'none'],
    [[{ arm: 'primary', evaluations: ['e'], count: 1 }], 'only primary'],
    [[{ arm: null, evaluations: ['e', 'f'], count: 2 }], 'none']
  ])('says what pairing takes when there are not two named arms', async (arms, has) => {
    await ask(preview({ arms }))

    expect(screen.getByTestId('optimize-too-few-arms')).toHaveTextContent(`this history has ${has}`)
    expect(screen.getByTestId('optimize-too-few-arms')).toHaveTextContent('--all-arms')
    expect(screen.queryByLabelText('Reference arm')).not.toBeInTheDocument()
  })

  it.each([
    [1, '1 evaluation ran without an arm name, so it cannot be chosen.'],
    [2, '2 evaluations ran without an arm name, so they cannot be chosen.']
  ])('shows an evaluation run with no arm, which cannot be chosen (%i)', async (count, says) => {
    const unnamed = compatible('eval-plain', null, { repeats: null })
    await ask(
      preview({
        compatible: [...preview().compatible, unnamed],
        arms: [...preview().arms, { arm: null, evaluations: ['eval-plain'], count }]
      })
    )

    const plain = screen.getByTestId('optimize-evaluation-eval-plain')
    expect(plain).toHaveTextContent('No arm name—')
    expect(screen.getByTestId('optimize-unnamed')).toHaveTextContent(says)
    expect(within(screen.getByLabelText('Reference arm')).getAllByRole('option')).toHaveLength(3)
  })

  it('keeps the arms while the window is narrowed, and says when one has nothing left', async () => {
    await pair(paired({ cases: [row('same', {}, {})], paired_cases: 1 }))
    optimizeMock
      .mockRejectedValueOnce(new ApiError('none', { code: 'optimize_unknown_arm', status: 400 }))
      .mockResolvedValueOnce(preview({ arms: preview().arms.slice(0, 1) }))
    fireEvent.change(screen.getByLabelText('From'), { target: { value: '2026-08-11T09:30' } })
    fireEvent.click(previewButton())

    await waitFor(() =>
      expect(screen.getByTestId('optimize-dropped')).toHaveTextContent('ran as fallback')
    )
    expect(screen.queryByTestId('optimize-error')).not.toBeInTheDocument()
    expect(screen.queryByTestId('optimize-paired')).not.toBeInTheDocument()
  })

  it('clips its scrolling tables, so hidden text in a far column cannot widen the page', async () => {
    await pair(paired({ cases: [row('same', {}, {})], paired_cases: 1 }))

    for (const table of screen.getAllByRole('table')) {
      expect(table.parentElement).toHaveClass('overflow-x-auto', 'relative')
    }
  })
})
