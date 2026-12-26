/**
 * What can be done with a compared pair (#127): attach traces, read lanes and
 * metrics, filter, swap, copy a link and export.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type {
  TrajectoryAnalysis,
  TrajectoryAnalyzeRequest,
  TrajectoryAttempt,
  TrajectoryComparison,
  TrajectoryEvent
} from '../../api'

const compareMock = vi.fn()
const analyzeMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: {
        ...actual.api.benchmarks,
        trajectoryCompare: compareMock,
        trajectoryAnalyze: analyzeMock
      }
    }
  }
})

const TrajectoryComparePanel = (await import('../TrajectoryComparePanel')).default

function attempt(id: string): TrajectoryAttempt {
  return {
    source: 'native_run',
    evidence_level: 'detailed',
    identity: {
      attempt_id: id,
      task_id: null,
      benchmark_id: null,
      arm: 'model',
      trial: null,
      repository: null,
      issue: null,
      kind: null
    },
    starting_revision: null,
    task_fingerprint: 'abc',
    outcome: {
      status: 'completed',
      outcome_class: 'success',
      verification_passed: null,
      error: null
    },
    credited_step: null,
    steps: [
      {
        index: 0,
        kind: 'tool_call',
        source_id: `${id}-t1`,
        name: 'bash',
        credited: false,
        missing_fields: [],
        ...{ output: 'a large output' }
      }
    ],
    usage: null,
    missing_fields: []
  }
}

function comparison(left: string, right: string): TrajectoryComparison {
  return {
    attempts: [attempt(left), attempt(right)],
    flags: [],
    paired_conclusion: { level: 'detailed', allowed: true, reasons: [] }
  }
}

const event = (id: string, status: string, summary?: string): TrajectoryEvent => ({
  id,
  type: 'test',
  path: 'tests/test_example.py',
  status,
  summary,
  duration_ms: 5
})

function analysis(body: TrajectoryAnalyzeRequest): TrajectoryAnalysis {
  const verdict = (text: string | null) => {
    if (text === null) return null
    const ok = !text.includes('bad')
    return {
      ok,
      errors: ok ? [] : [{ code: 'malformed_json', message: 'trace is not valid JSON' }],
      warnings: ok ? [{ code: 'unverifiable_identifier', message: 'cannot check stack' }] : [],
      event_count: ok ? 2 : 0,
      evidence_label: 'user-supplied'
    }
  }
  const filtered = body.filters.errors_only
  return {
    traces: { left: verdict(body.traces.left), right: verdict(body.traces.right) },
    alignment: {
      rows: [
        {
          left: event('a', 'failed', 'one failed'),
          right: event('b', 'success'),
          match: 'matched',
          ambiguous: false,
          explanation: 'Same test on both sides.'
        },
        {
          left: null,
          right: event('c', 'success'),
          match: 'right_only',
          ambiguous: false,
          explanation: 'Only on the right.'
        },
        {
          left: event('d', 'success'),
          right: null,
          match: 'left_only',
          ambiguous: false,
          explanation: 'Only on the left.'
        }
      ],
      first_divergence_index: 1,
      jumps: { first_divergence: 1, failures: [0], retries: [2] },
      summary_only: false,
      explanation: 'Aligned by type and target.'
    },
    visible_rows: filtered ? [0] : [0, 1, 2],
    counts: {
      left: { filtered: filtered ? 1 : 2, total: 2 },
      right: { filtered: filtered ? 0 : 2, total: 2 }
    },
    metrics: [
      {
        metric: 'tool_errors',
        unit: 'errors',
        left: 1,
        right: 0,
        delta: -1,
        coverage: { left: 'partial', right: 'full' },
        explanation: 'Right minus left.'
      },
      {
        metric: 'cost_usd',
        unit: 'USD',
        left: null,
        right: null,
        delta: null,
        explanation: 'Unavailable.'
      }
    ],
    share: body.share_base_url
      ? {
          ok: true,
          url: `${body.share_base_url}?left_id=one&right_id=two`,
          requires_reattachment: body.traces.left !== null,
          errors: []
        }
      : null,
    export: body.export ? { format: body.export, content: 'exported' } : null
  }
}

async function compared() {
  render(
    <TrajectoryComparePanel
      initialLeft={{ source: 'run', id: 'one' }}
      initialRight={{ source: 'run', id: 'two' }}
    />
  )
  fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
  await screen.findByRole('region', { name: 'Timeline lanes' })
}

const region = (name: string) => within(screen.getByRole('region', { name }))

function choose(side: 'left' | 'right', name: string, text: string) {
  const input = region(`Attach trace to ${side} attempt`).getByLabelText(/trace file/i)
  fireEvent.change(input, { target: { files: [new File([text], name)] } })
}

const lastRequest = () => analyzeMock.mock.lastCall?.[0] as TrajectoryAnalyzeRequest

beforeEach(() => {
  compareMock.mockReset()
  compareMock.mockImplementation(async (params: { left_id: string; right_id: string }) =>
    comparison(params.left_id, params.right_id)
  )
  analyzeMock.mockReset()
  analyzeMock.mockImplementation(async (body: TrajectoryAnalyzeRequest) => analysis(body))
})

describe('TrajectoryComparePanel tools', () => {
  it('jumps to divergence, failures and retries and shows the event detail', async () => {
    await compared()
    expect(lastRequest().attempts[0].steps[0]).not.toHaveProperty('output', 'a large output')
    const lanes = region('Timeline lanes')
    const detail = () => screen.getByTestId('trajectory-event-detail')
    fireEvent.click(lanes.getByRole('button', { name: 'Jump to first divergence' }))
    expect(detail()).toHaveTextContent('Only on the right.')
    expect(detail()).toHaveTextContent('no matching event')
    fireEvent.click(lanes.getByRole('button', { name: 'Next retry' }))
    expect(detail()).toHaveTextContent('Only on the left.')
    // Past the last failure, the jump wraps to the first.
    fireEvent.click(lanes.getByRole('button', { name: 'Next failure' }))
    expect(detail()).toHaveTextContent('one failed (5 ms)')
    fireEvent.click(lanes.getByRole('checkbox', { name: 'Independent scrolling' }))
    expect(lanes.getAllByTestId('trajectory-left-event')).toHaveLength(2)
    fireEvent.click(lanes.getAllByTestId('trajectory-right-event')[0])
    expect(detail()).toHaveTextContent('Same test on both sides.')
    expect(screen.getByTestId('trajectory-metric-tool_errors')).toHaveTextContent('1 (partial)0-1')
    expect(screen.getByTestId('trajectory-metric-cost_usd')).toHaveTextContent(
      'unavailableunavailableunavailable'
    )
  })

  it('attaches, keeps the attachment when a replacement is refused, and removes', async () => {
    await compared()
    const left = () => region('Attach trace to left attempt')

    choose('left', 'trace.txt', '{}')
    expect(await left().findByRole('alert')).toHaveTextContent('Choose a .json trace file.')
    choose('left', 'big.json', ' '.repeat(1_048_577))
    expect(await left().findByText('The trace file is larger than 1 MiB.')).toBeInTheDocument()

    choose('left', 'good.json', '{"good":true}')
    expect(await left().findByText(/good\.json: 2 events, user-supplied/)).toBeInTheDocument()
    expect(left().getByText('Warning: cannot check stack')).toBeInTheDocument()

    choose('left', 'broken.json', 'bad')
    expect(await left().findByText(/malformed_json/)).toBeInTheDocument()
    expect(left().getByText(/good\.json/)).toBeInTheDocument()

    fireEvent.click(left().getByRole('button', { name: 'Remove' }))
    await waitFor(() => expect(left().queryByText(/good\.json/)).not.toBeInTheDocument())
    expect(lastRequest().traces.left).toBeNull()
  })

  it('filters, resets, and carries traces and filters through a swap', async () => {
    await compared()
    choose('left', 'good.json', '{"good":true}')
    await screen.findByText(/good\.json/)
    const tools = () => region('Filter share and export')

    fireEvent.change(tools().getByLabelText('Filter by action type'), {
      target: { value: 'test, edit' }
    })
    fireEvent.change(tools().getByLabelText('Filter by file'), { target: { value: 'a.py' } })
    fireEvent.click(tools().getByLabelText('Errors only'))
    fireEvent.click(tools().getByRole('button', { name: 'Apply filter' }))
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-counts')).toHaveTextContent('1 of 2 left events')
    )
    expect(lastRequest().filters).toEqual({
      action_types: ['test', 'edit'],
      file: 'a.py',
      errors_only: true
    })
    expect(screen.getByRole('button', { name: 'Jump to first divergence' })).toBeDisabled()

    fireEvent.click(tools().getByRole('button', { name: 'Swap sides' }))
    await waitFor(() => expect(compareMock).toHaveBeenCalledTimes(2))
    expect(
      await region('Attach trace to right attempt').findByText(/good\.json/)
    ).toBeInTheDocument()
    expect(compareMock.mock.lastCall?.[0]).toMatchObject({ left_id: 'two', right_id: 'one' })
    expect(lastRequest().traces).toEqual({ left: null, right: '{"good":true}' })
    expect(lastRequest().filters.errors_only).toBe(true)
    expect(screen.getByTestId('trajectory-left-id')).toHaveValue('two')

    fireEvent.click(tools().getByRole('button', { name: 'Reset filter' }))
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-counts')).toHaveTextContent('2 of 2 left events')
    )
    expect(tools().getByLabelText('Filter by file')).toHaveValue('')
  })

  it('copies a link to the stored attempts and downloads exports', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    const createObjectURL = vi.fn(() => 'blob:x')
    Object.assign(URL, { createObjectURL, revokeObjectURL: vi.fn() })
    const clicked = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    await compared()
    choose('left', 'good.json', '{"good":true}')
    await screen.findByText(/good\.json/)
    fireEvent.click(screen.getByRole('button', { name: 'Copy link' }))
    expect(await screen.findByText('Link copied.')).toBeInTheDocument()
    const link = screen.getByLabelText('Link to the stored attempts') as HTMLInputElement
    expect(link.value).toMatch(/\?left_id=one&right_id=two#\/history$/)
    expect(writeText).toHaveBeenCalledWith(link.value)
    expect(screen.getByText(/reattach them/)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Export JSON' }))
    fireEvent.click(screen.getByRole('button', { name: 'Export HTML' }))
    await waitFor(() => expect(clicked).toHaveBeenCalledTimes(2))
    expect(createObjectURL).toHaveBeenCalledTimes(2)

    // A denied clipboard leaves the link to copy by hand and claims nothing.
    writeText.mockRejectedValue(new Error('denied'))
    fireEvent.click(screen.getByRole('button', { name: 'Copy link' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.queryByText('Link copied.')).not.toBeInTheDocument())
    clicked.mockRestore()
  })

  it('says when the analysis fails and keeps the comparison', async () => {
    analyzeMock.mockRejectedValueOnce(new Error('analysis down'))
    render(<TrajectoryComparePanel />)
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    expect(await screen.findByTestId('trajectory-analysis-error')).toHaveTextContent(
      'analysis down'
    )
    expect(screen.getByTestId('trajectory-conclusion')).toBeInTheDocument()
  })
})
