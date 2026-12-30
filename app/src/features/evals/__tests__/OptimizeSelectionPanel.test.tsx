/**
 * OptimizeSelectionPanel: the constraints a smaller suite is built under, and
 * the preview of what they select and omit, with reasons and totals (#117).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { OptimizeSelection } from '../../../api'

const selectMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: { ...actual.api.evaluations, optimizeSelection: selectMock }
    }
  }
})

const OptimizeSelectionPanel = (await import('../OptimizeSelectionPanel')).default

const HISTORY = {
  suite_name: 'support',
  since: '2026-11-01T00:00:00.000Z',
  reference_arm: 'primary',
  candidate_arm: 'fallback',
  execution: 'cloud' as const
}
const CASES = [
  { id: 'hours', tags: ['ui'], critical: false },
  { id: 'refund', tags: ['api'], critical: true },
  { id: 'tone', tags: [], critical: false }
]

function selection(overrides: Partial<OptimizeSelection> = {}): OptimizeSelection {
  return {
    feasible: true,
    selected_ids: ['refund'],
    selected: [
      {
        id: 'refund',
        reason: 'pinned',
        message: 'Pinned.',
        tags: ['api', 'slow'],
        cost_usd: 0.0123,
        runtime_s: 12.5,
        new_detections: ['eval-1']
      }
    ],
    omitted: [
      {
        id: 'hours',
        reason: 'exceeds_max_cases',
        message: 'It would catch 1 more regression, but takes 1 case.',
        tags: ['ui'],
        cost_usd: 0.004,
        runtime_s: 0.6
      },
      {
        id: 'tone',
        reason: 'unknown_cost',
        message: 'Its cost is unknown, so it cannot be shown to fit.',
        tags: [],
        cost_usd: null,
        runtime_s: null
      }
    ],
    reasons: [],
    constraints: {
      max_cases: 1,
      max_cost_usd: 0.05,
      max_runtime_s: 60,
      pinned_ids: ['refund'],
      required_tags: []
    },
    totals: {
      cases: 1,
      cost_usd: 0.0123,
      known_cost_usd: 0.0123,
      unknown_cost_count: 0,
      runtime_s: 12.5,
      known_runtime_s: 12.5,
      unknown_runtime_count: 0,
      detections: 1,
      detections_available: 2
    },
    covered_tags: ['api', 'slow'],
    heuristic: 'Greedy: ties go to the lower cost.',
    comparisons: [
      { id: 'eval-1', reference_evaluation_id: 'eval-0' },
      { id: 'eval-3', reference_evaluation_id: 'eval-2' },
      { id: 'eval-5', reference_evaluation_id: 'eval-4' }
    ],
    repeats: 2,
    truncated: false,
    ...overrides
  }
}

const NO_LIMITS: OptimizeSelection['constraints'] = {
  max_cases: null,
  max_cost_usd: null,
  max_runtime_s: null,
  pinned_ids: [],
  required_tags: []
}

function type(label: RegExp, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } })
}

/** Ask for a preview and wait for the answer to be on screen. */
async function preview(expected = 'optimize-selection-preview') {
  fireEvent.click(screen.getByRole('button', { name: 'Preview selection' }))
  await waitFor(() => expect(screen.getByTestId(expected)).toBeInTheDocument())
}

/** A table's body, a string per row. */
function rows(testId: string): string[] {
  const [, ...body] = within(screen.getByTestId(testId)).getAllByRole('row')
  return body.map(row => [...row.children].map(cell => cell.textContent).join(' | '))
}

beforeEach(() => {
  selectMock.mockReset()
  selectMock.mockResolvedValue(selection())
})

describe('OptimizeSelectionPanel constraints', () => {
  it('asks for the history on screen with no limit it was not given', async () => {
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    type(/case count/i, '  ') // Number('  ') is 0: a blank must not become a limit either.
    await preview()

    expect(selectMock).toHaveBeenCalledTimes(1)
    expect(selectMock).toHaveBeenCalledWith({
      ...HISTORY,
      max_cases: undefined,
      max_cost_usd: undefined,
      max_runtime_s: undefined,
      pinned_ids: [],
      required_tags: []
    })
  })

  it('sends every limit, pin and required tag together', async () => {
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    type(/case count/i, '5')
    type(/estimated spend/i, '0.25')
    type(/serial runtime/i, '90')
    const pins = within(screen.getByRole('group', { name: 'Pinned cases' }))
    fireEvent.click(pins.getByRole('checkbox', { name: /refund/ }))
    fireEvent.click(pins.getByRole('checkbox', { name: 'tone' }))
    fireEvent.click(pins.getByRole('checkbox', { name: 'tone' }))
    const tags = within(screen.getByRole('group', { name: 'Required tags' }))
    expect(tags.getAllByRole('checkbox').map(box => box.parentElement?.textContent)).toEqual([
      'api',
      'ui'
    ])
    fireEvent.click(tags.getByRole('checkbox', { name: 'ui' }))
    await preview()

    expect(selectMock).toHaveBeenCalledWith({
      ...HISTORY,
      max_cases: 5,
      max_cost_usd: 0.25,
      max_runtime_s: 90,
      pinned_ids: ['refund'],
      required_tags: ['ui']
    })
  })

  it('sends a zero as zero, not as no limit', async () => {
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    type(/case count/i, '0')
    type(/estimated spend/i, '0')
    type(/serial runtime/i, ' 0 ')
    await preview()

    expect(selectMock).toHaveBeenCalledWith(
      expect.objectContaining({ max_cases: 0, max_cost_usd: 0, max_runtime_s: 0 })
    )
  })

  it.each([
    [/case count/i, '2.5', /whole number/],
    [/case count/i, '-1', /whole number/],
    [/estimated spend/i, '$5', /number of 0 or more/],
    [/estimated spend/i, '-0.01', /number of 0 or more/],
    [/serial runtime/i, '1m', /number of 0 or more/],
    [/serial runtime/i, 'Infinity', /number of 0 or more/]
  ])('will not preview with %s at %s, rather than dropping the limit', (label, value, message) => {
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    type(label, value)

    expect(screen.getByLabelText(label)).toHaveAccessibleDescription(message)
    expect(screen.getByLabelText(label)).toBeInvalid()
    expect(screen.getByRole('button', { name: 'Preview selection' })).toBeDisabled()

    type(label, '')
    expect(screen.getByRole('button', { name: 'Preview selection' })).toBeEnabled()
  })

  it('marks critical cases, and offers no tags when no case has one', () => {
    render(
      <OptimizeSelectionPanel
        history={HISTORY}
        cases={CASES.map(item => ({ ...item, tags: [] }))}
      />
    )

    expect(screen.getByRole('checkbox', { name: 'refund critical' })).toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'hours' })).toBeInTheDocument()
    expect(screen.queryByRole('group', { name: 'Required tags' })).not.toBeInTheDocument()
  })
})

describe('OptimizeSelectionPanel preview', () => {
  it('cannot be asked twice while it is choosing', async () => {
    selectMock.mockReturnValue(new Promise(() => {}))
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    fireEvent.click(screen.getByRole('button', { name: 'Preview selection' }))

    expect(await screen.findByRole('button', { name: 'Selecting…' })).toBeDisabled()
  })

  it('lists the selected and omitted cases with reasons, and the totals against the limits', async () => {
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    await preview()

    const headings = within(screen.getByTestId('optimize-selected')).getAllByRole('columnheader')
    expect(headings.map(heading => heading.textContent)).toEqual([
      'Case',
      'Why',
      'Tags',
      'Est. spend',
      'Runtime'
    ])
    expect(rows('optimize-selected')).toEqual(['refund | Pinned. | api, slow | $0.0123 | 12.5 s'])
    expect(rows('optimize-omitted')).toEqual([
      'hours | It would catch 1 more regression, but takes 1 case. | ui | $0.0040 | 600 ms',
      'tone | Its cost is unknown, so it cannot be shown to fit. | — | unknown | unknown'
    ])
    expect(screen.getByTestId('optimize-selection-cases')).toHaveTextContent(
      '1 of 3limit 1; 2 runs each'
    )
    expect(screen.getByTestId('optimize-selection-detections')).toHaveTextContent(
      '1 of 2in 3 comparisons'
    )
    expect(screen.getByTestId('optimize-selection-cost')).toHaveTextContent('$0.0123limit $0.0500')
    expect(screen.getByTestId('optimize-selection-runtime')).toHaveTextContent('12.5 slimit 60.0 s')
    expect(screen.getByRole('status')).toHaveTextContent('1 case selected, 2 omitted.')
    expect(screen.getByTestId('optimize-selection-heuristic')).toHaveTextContent(/ties go to/)
    expect(screen.queryByTestId('optimize-selection-empty')).not.toBeInTheDocument()
  })

  it('shows an unknown total as unknown, with what is known of it', async () => {
    const totals = {
      ...selection().totals,
      cost_usd: null,
      unknown_cost_count: 2,
      runtime_s: null,
      unknown_runtime_count: 1
    }
    selectMock.mockResolvedValue(selection({ totals, constraints: NO_LIMITS }))
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    await preview()

    expect(screen.getByTestId('optimize-selection-cost')).toHaveTextContent(
      'unknownat least $0.0123; 2 cases unknown'
    )
    expect(screen.getByTestId('optimize-selection-runtime')).toHaveTextContent(
      'unknownat least 12.5 s; 1 case unknown'
    )
    expect(screen.getByTestId('optimize-selection-cases')).toHaveTextContent('1 of 32 runs each')
  })

  it('gives every reason constraints cannot be met, and shows no selection', async () => {
    selectMock.mockResolvedValue(
      selection({
        feasible: false,
        selected_ids: [],
        selected: [],
        reasons: [
          { code: 'pins_exceed_limit', message: 'The pins take 2 cases.' },
          { code: 'uncoverable_tag', message: "No candidate carries required tag 'math'." }
        ]
      })
    )
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    await preview('optimize-selection-refused')

    const refusal = within(screen.getByRole('alert'))
    expect(refusal.getAllByRole('listitem').map(item => item.textContent)).toEqual([
      'The pins take 2 cases.',
      "No candidate carries required tag 'math'."
    ])
    expect(screen.queryByTestId('optimize-selected')).not.toBeInTheDocument()
    expect(screen.queryByTestId('optimize-omitted')).not.toBeInTheDocument()
    expect(screen.getByRole('status')).toBeEmptyDOMElement()
  })

  it.each([
    [2, /no case that catches a regression fits these limits/],
    [0, /holds no regression to catch/]
  ])('says why nothing is selected with %i regressions to catch', async (available, message) => {
    selectMock.mockResolvedValue(
      selection({
        selected_ids: [],
        selected: [],
        totals: { ...selection().totals, cases: 0, detections: 0, detections_available: available }
      })
    )
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    await preview()

    expect(screen.getByTestId('optimize-selection-empty')).toHaveTextContent(message)
    expect(screen.queryByTestId('optimize-selected')).not.toBeInTheDocument()
    expect(screen.getByTestId('optimize-omitted')).toBeInTheDocument()
  })

  it('says when the constraints have moved on from the preview', async () => {
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    await preview()
    expect(screen.queryByTestId('optimize-selection-stale')).not.toBeInTheDocument()

    type(/case count/i, '2')
    expect(screen.getByTestId('optimize-selection-stale')).toBeInTheDocument()

    await preview()
    await waitFor(() =>
      expect(screen.queryByTestId('optimize-selection-stale')).not.toBeInTheDocument()
    )
  })

  it('reports a failed request and drops the preview it replaces', async () => {
    render(<OptimizeSelectionPanel history={HISTORY} cases={CASES} />)
    await preview()

    selectMock.mockRejectedValueOnce(new Error('boom'))
    await preview('optimize-selection-error')
    expect(screen.getByTestId('optimize-selection-error')).toHaveTextContent('boom')
    expect(screen.queryByTestId('optimize-selection-preview')).not.toBeInTheDocument()

    selectMock.mockRejectedValueOnce('offline')
    await preview('optimize-selection-error')
    await waitFor(() =>
      expect(screen.getByTestId('optimize-selection-error')).toHaveTextContent('offline')
    )
  })
})
