/**
 * OptimizePanel: choosing a suite and dates, previewing what can be compared and why the rest
 * cannot, and setting two arms side by side. The API is stubbed; the store is the real one.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { CompatibleHistory, HistoryExclusion } from '../../../api'
import { compatible, history, historyCase, paired } from './optimizeFixtures'

const optimizeMock = vi.fn()
const suitesMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: {
        ...actual.api.evaluations,
        optimize: optimizeMock,
        optimizeSuites: suitesMock
      }
    }
  }
})

const OptimizePanel = (await import('../OptimizePanel')).default
const { INITIAL_OPTIMIZE_STATE, useOptimizeStore } = await import('../../../stores')

const SUITES = {
  items: [
    { name: 'support', evaluations: 3 },
    { name: 'billing', evaluations: 1 }
  ],
  truncated: false
}

beforeEach(() => {
  optimizeMock.mockReset()
  suitesMock.mockReset()
  suitesMock.mockResolvedValue(SUITES)
  useOptimizeStore.setState(INITIAL_OPTIMIZE_STATE)
})

const button = (name: string | RegExp) => screen.getByRole('button', { name })
const choose = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } })

/** Open the panel with its suites listed. */
async function opened() {
  render(<OptimizePanel open onToggle={vi.fn()} />)
  await screen.findByRole('option', { name: 'support (3 evaluations)' })
}

/** Preview `support`, answered with `answer`. */
async function previewed(answer: CompatibleHistory = history()) {
  optimizeMock.mockResolvedValueOnce(answer)
  await opened()
  choose('Source suite', 'support')
  fireEvent.click(button('Preview evaluations'))
  await screen.findByTestId('optimize-preview')
}

/** Then choose both arms, answered with `answer`. */
async function compared(answer: CompatibleHistory = history({ paired: paired() })) {
  await previewed(history({ compatible: answer.compatible }))
  optimizeMock.mockResolvedValueOnce(answer)
  choose('Reference arm', 'primary')
  choose('Candidate arm', 'fallback')
  await screen.findByTestId('optimize-paired')
}

function excluded(reason: string, id: string | null = reason): HistoryExclusion {
  return { evaluation_id: id, reason, message: `why ${reason}` }
}

describe('OptimizePanel', () => {
  it('is a closed card that asks for nothing until it is opened', () => {
    const onToggle = vi.fn()
    render(<OptimizePanel open={false} onToggle={onToggle} />)

    const toggle = button('Optimize')
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByTestId('optimize-form')).not.toBeInTheDocument()
    expect(suitesMock).not.toHaveBeenCalled()

    fireEvent.click(toggle)
    expect(onToggle).toHaveBeenCalledWith(true)
  })

  it('can be hidden again once open', async () => {
    const onToggle = vi.fn()
    render(<OptimizePanel open onToggle={onToggle} />)
    await screen.findByRole('option', { name: /support/ })

    expect(button('Hide')).toHaveAttribute('aria-expanded', 'true')
    fireEvent.click(button('Hide'))
    expect(onToggle).toHaveBeenCalledWith(false)
  })
})

describe('OptimizePanel: the question', () => {
  it('offers the suites there is history of, once they are known', async () => {
    render(<OptimizePanel open onToggle={vi.fn()} />)
    expect(screen.getByLabelText('Source suite')).toBeDisabled()
    expect(screen.getByRole('option', { name: 'Loading suites…' })).toBeInTheDocument()
    expect(screen.queryByTestId('optimize-no-suites')).not.toBeInTheDocument()

    await screen.findByRole('option', { name: 'support (3 evaluations)' })
    expect(screen.getByRole('option', { name: 'billing (1 evaluation)' })).toBeInTheDocument()
    expect(screen.getByLabelText('Source suite')).toBeEnabled()
    expect(button('Preview evaluations')).toBeDisabled()
  })

  it('says how to get history when there is none', async () => {
    suitesMock.mockResolvedValue({ items: [], truncated: false })
    render(<OptimizePanel open onToggle={vi.fn()} />)

    expect(await screen.findByTestId('optimize-no-suites')).toHaveTextContent('nimbus eval --suite')
    expect(screen.getByLabelText('Source suite')).toBeDisabled()
  })

  it('says when an older suite may be missing from the list', async () => {
    suitesMock.mockResolvedValue({ ...SUITES, truncated: true })
    render(<OptimizePanel open onToggle={vi.fn()} />)

    expect(await screen.findByText(/Only the newest evaluations were read/)).toBeInTheDocument()
  })

  it('says why the suites could not be listed, and tries again', async () => {
    suitesMock.mockRejectedValueOnce(new Error('Network down'))
    render(<OptimizePanel open onToggle={vi.fn()} />)

    expect(await screen.findByText('Network down')).toBeInTheDocument()
    expect(screen.queryByTestId('optimize-no-suites')).not.toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'Loading suites…' })).not.toBeInTheDocument()
    fireEvent.click(button('Try again'))

    await screen.findByRole('option', { name: 'support (3 evaluations)' })
    expect(screen.queryByText('Network down')).not.toBeInTheDocument()
  })

  it('previews the suite over the days and times picked', async () => {
    optimizeMock.mockResolvedValue(history())
    await opened()
    expect(screen.getByLabelText('From time')).toBeDisabled()
    expect(screen.getByLabelText('To time')).toBeDisabled()

    choose('Source suite', 'support')
    choose('From', '2026-08-01')
    choose('From time', '09:30')
    choose('To', '2026-08-31')
    choose('To time', '17:45')
    fireEvent.click(button('Preview evaluations'))
    await screen.findByTestId('optimize-preview')

    expect(optimizeMock.mock.calls[0][0]).toEqual({
      suite: 'support',
      since: new Date(2026, 7, 1, 9, 30).toISOString(),
      until: new Date(2026, 7, 31, 17, 45, 59, 999).toISOString()
    })
  })

  it('will not ask about dates that end before they start', async () => {
    await opened()
    choose('Source suite', 'support')
    choose('From', '2026-08-02')
    choose('To', '2026-08-01')

    expect(screen.getByLabelText('To')).toHaveAccessibleDescription('This is before the start.')
    expect(button('Preview evaluations')).toBeDisabled()
    fireEvent.submit(screen.getByTestId('optimize-form'))
    expect(optimizeMock).not.toHaveBeenCalled()

    choose('To', '2026-08-02')
    expect(button('Preview evaluations')).toBeEnabled()
  })

  it('reads the cloud lane when asked to', async () => {
    await opened()
    suitesMock.mockResolvedValue({ items: [{ name: 'cloudy', evaluations: 2 }], truncated: false })

    fireEvent.click(screen.getByLabelText('Cloud'))

    await screen.findByRole('option', { name: 'cloudy (2 evaluations)' })
    expect(suitesMock.mock.calls.at(-1)?.[0]).toEqual({ execution: 'cloud' })
  })

  it('shows it is working, and why it could not answer', async () => {
    let fail!: (error: Error) => void
    optimizeMock.mockReturnValue(new Promise((_, reject) => (fail = reject)))
    await opened()
    choose('Source suite', 'support')
    fireEvent.click(button('Preview evaluations'))

    expect(screen.getByTestId('optimize-loading')).toHaveTextContent('Reading past evaluations…')
    expect(button('Previewing…')).toBeDisabled()

    fail(new Error('It broke'))
    expect(await screen.findByTestId('optimize-error')).toHaveTextContent(
      'Could not preview: It broke'
    )
    expect(screen.queryByTestId('optimize-loading')).not.toBeInTheDocument()
  })

  it('takes the preview away when the question changes', async () => {
    await previewed()

    choose('Source suite', 'billing')

    expect(screen.queryByTestId('optimize-preview')).not.toBeInTheDocument()
  })
})

describe('OptimizePanel: the preview', () => {
  it('lists what can be compared, and the terms it was held to', async () => {
    await previewed(
      history({
        compatible: [
          compatible('eval-p', 'primary', { repeats: 3 }),
          compatible('eval-x', null, {
            repeats: null,
            counts: { passed: 1, failed: 2, error: 3, missing: 4 }
          })
        ]
      })
    )

    expect(screen.getByTestId('optimize-summary')).toHaveTextContent(
      '2 evaluations of support can be compared.'
    )
    expect(screen.getByTestId('optimize-terms')).toHaveTextContent('Each has the 2 cases')
    expect(screen.getByTestId('optimize-terms')).toHaveTextContent('threshold (0.7)')
    const cells = (id: string) =>
      within(screen.getByTestId(`optimize-compatible-${id}`))
        .getAllByRole('cell')
        .map(cell => cell.textContent)
    expect(cells('eval-p')).toEqual(['primary', '3', '2', '0', '0', '0'])
    expect(cells('eval-x')).toEqual(['No arm', '—', '1', '2', '3', '4'])
    expect(
      within(screen.getByTestId('optimize-compatible-eval-p')).getByRole('link')
    ).toHaveAttribute('href', '#/evals/eval-p')
    expect(screen.queryByTestId('optimize-exclusions')).not.toBeInTheDocument()
    expect(screen.queryByTestId('optimize-truncated')).not.toBeInTheDocument()
  })

  it('says which evaluations were left out, and why', async () => {
    await previewed(
      history({
        exclusions: [
          excluded('incompatible_case_definition', 'reworded'),
          excluded('incomplete', 'running'),
          excluded('different_suite', 'elsewhere')
        ]
      })
    )

    expect(screen.getByTestId('optimize-summary')).toHaveTextContent('can be compared; 2 left out.')
    const cases = screen.getByTestId('optimize-excluded-incompatible_case_definition')
    expect(cases).toHaveTextContent('Different cases (1)')
    const reworded = screen.getByTestId('optimize-exclusion-reworded')
    expect(reworded).toHaveTextContent('why incompatible_case_definition')
    expect(within(reworded).getByRole('link', { name: 'reworded' })).toHaveAttribute(
      'href',
      '#/evals/reworded'
    )
    // What ran another suite is there to look at, but not in the way.
    expect(cases.querySelector('details')).toHaveAttribute('open')
    const elsewhere = screen.getByTestId('optimize-excluded-different_suite')
    expect(elsewhere.querySelector('details')).not.toHaveAttribute('open')
    expect(elsewhere).toHaveTextContent('why different_suite')
  })

  it('counts someone else’s evaluations without naming them', async () => {
    await previewed(
      history({ exclusions: [excluded('restricted', null), excluded('restricted', null)] })
    )

    const restricted = screen.getByTestId('optimize-excluded-restricted')
    expect(restricted).toHaveTextContent("Someone else's (2)")
    expect(within(restricted).queryByRole('link')).not.toBeInTheDocument()
    expect(restricted.querySelector('details')).toBeNull()
  })

  it('says there is nothing to compare, and still says why', async () => {
    await previewed(history({ compatible: [], exclusions: [excluded('incomplete', 'running')] }))

    expect(screen.getByText('Nothing to compare')).toBeInTheDocument()
    expect(screen.getByText(/The reasons are below/)).toBeInTheDocument()
    expect(screen.getByTestId('optimize-excluded-incomplete')).toBeInTheDocument()
    expect(screen.queryByTestId('optimize-arms')).not.toBeInTheDocument()
    expect(screen.queryByTestId('optimize-terms')).not.toBeInTheDocument()
  })

  it('does not point at reasons when nothing of the suite was found', async () => {
    await previewed(history({ compatible: [], exclusions: [excluded('different_suite')] }))

    expect(screen.getByText('There is no past evaluation of this suite here.')).toBeInTheDocument()
  })

  it('says when the history is longer than what was read', async () => {
    await previewed(history({ truncated: true }))

    expect(screen.getByTestId('optimize-truncated')).toHaveTextContent(
      'Only its newest evaluations were looked at'
    )
  })
})

describe('OptimizePanel: two arms', () => {
  it('shows how each case came out in both', async () => {
    await compared()

    expect(optimizeMock.mock.calls[1][0]).toEqual({
      suite: 'support',
      reference_arm: 'primary',
      candidate_arm: 'fallback'
    })
    expect(screen.getByTestId('optimize-paired-summary')).toHaveTextContent('1 of 2 cases paired.')
    const row = (id: string) =>
      within(screen.getByTestId(`optimize-case-${id}`))
        .getAllByRole('cell')
        .map(cell => cell.textContent)
    expect(row('refund')).toEqual(['Pass1.00', 'Fail0.20', 'Yes'])
    expect(row('hours')).toEqual(['Pass1.00', 'Missing', 'No'])
    expect(
      within(screen.getByTestId('optimize-paired-cases'))
        .getAllByRole('columnheader')
        .map(cell => cell.textContent)
    ).toEqual(['Case', 'primary (reference)', 'fallback (candidate)', 'Paired'])
    expect(screen.queryByTestId('optimize-several')).not.toBeInTheDocument()
  })

  it('says why a case that errored has no verdict', async () => {
    const errored = paired()
    errored.cases[0].candidate = [
      {
        evaluation_id: 'eval-f',
        ...historyCase('refund', 'error', { error: { code: 'run_timeout', message: 'Timed out' } })
      }
    ]
    errored.cases[1].candidate = [
      {
        evaluation_id: 'eval-f',
        ...historyCase('hours', 'error', { status: 'judge_error', error: { code: 'judge_error' } })
      }
    ]
    await compared(history({ paired: errored }))

    expect(screen.getByTestId('optimize-case-refund')).toHaveTextContent('ErrorTimed out')
    expect(screen.getByTestId('optimize-case-hours')).toHaveTextContent('Not judgedjudge_error')
  })

  it('lists an arm’s evaluations apart when it has several, and says how to choose', async () => {
    const evaluations = [
      compatible('eval-p', 'primary'),
      compatible('eval-p2', 'primary', { ts: '2026-08-12T12:00:00+00:00' }),
      compatible('eval-f', 'fallback')
    ]
    const several = paired({ reference_evaluations: ['eval-p', 'eval-p2'], paired_cases: 0 })
    several.cases[0] = {
      ...several.cases[0],
      paired: false,
      reference: [
        { evaluation_id: 'eval-p', ...historyCase('refund') },
        { evaluation_id: 'eval-p2', ...historyCase('refund', 'failed') }
      ]
    }
    await compared(history({ compatible: evaluations, paired: several }))

    expect(screen.getByTestId('optimize-several')).toHaveTextContent(
      'primary has 2 evaluations here. Their results are listed apart, never pooled'
    )
    const [reference, candidate] = within(screen.getByTestId('optimize-case-refund')).getAllByRole(
      'cell'
    )
    const outcomes = within(reference).getAllByRole('listitem')
    expect(outcomes).toHaveLength(2)
    // Each is dated and linked, so the two can be told apart.
    expect(within(outcomes[1]).getByRole('link')).toHaveTextContent(
      new Date('2026-08-12T12:00:00Z').toLocaleString()
    )
    expect(within(outcomes[1]).getByRole('link')).toHaveAttribute('href', '#/evals/eval-p2')
    expect(within(candidate).queryByRole('link')).not.toBeInTheDocument()
  })

  it('will not offer one arm on both sides', async () => {
    await previewed()
    choose('Reference arm', 'primary')

    const option = (label: string, name: string) =>
      within(screen.getByLabelText(label)).getByRole('option', { name })
    expect(option('Candidate arm', 'primary (1 evaluation)')).toBeDisabled()
    expect(option('Candidate arm', 'fallback (1 evaluation)')).toBeEnabled()
    expect(option('Reference arm', 'primary (1 evaluation)')).toBeEnabled()
  })

  it('shows it is working, and why two arms could not be compared', async () => {
    await previewed()
    let fail!: (error: Error) => void
    optimizeMock.mockReturnValueOnce(new Promise((_, reject) => (fail = reject)))
    choose('Reference arm', 'primary')
    choose('Candidate arm', 'fallback')

    expect(screen.getByTestId('optimize-pairing')).toBeInTheDocument()
    expect(screen.getByTestId('optimize-compatible')).toBeInTheDocument()

    fail(new Error('Gone'))
    expect(await screen.findByTestId('optimize-error')).toHaveTextContent(
      'Could not compare these arms: Gone'
    )
    expect(screen.getByTestId('optimize-compatible')).toBeInTheDocument()
  })

  it('says it takes two arms when there are fewer', async () => {
    await previewed(history({ compatible: [compatible('eval-p', 'primary')] }))

    expect(screen.getByTestId('optimize-too-few-arms')).toHaveTextContent('only primary')
    expect(screen.queryByLabelText('Reference arm')).not.toBeInTheDocument()
  })

  it.each([
    [1, '1 evaluation above was not run as an arm, so it cannot be chosen.'],
    [2, '2 evaluations above were not run as an arm, so they cannot be chosen.']
  ])('says why %i evaluation(s) without an arm cannot be chosen', async (count, text) => {
    const untagged = Array.from({ length: count }, (_, index) => compatible(`u${index}`, null))
    await previewed(history({ compatible: untagged }))

    expect(screen.getByTestId('optimize-untagged')).toHaveTextContent(text)
    expect(screen.getByTestId('optimize-too-few-arms')).toHaveTextContent('none can be compared')
  })

  it('compares the same arms again when the dates are narrowed', async () => {
    await compared()
    optimizeMock.mockResolvedValue(history({ paired: paired() }))

    choose('From', '2026-08-10')
    expect(screen.queryByTestId('optimize-paired')).not.toBeInTheDocument()
    fireEvent.click(button('Preview evaluations'))

    await waitFor(() => expect(screen.getByTestId('optimize-paired')).toBeInTheDocument())
    expect(screen.getByLabelText('Reference arm')).toHaveValue('primary')
    expect(screen.getByLabelText('Candidate arm')).toHaveValue('fallback')
  })
})
