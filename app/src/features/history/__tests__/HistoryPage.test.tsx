/**
 * HistoryPage against a directly-stubbed `historyStore`/`modelStore` —
 * paging, filter merging and the detail cache are the stores' job (see
 * `stores/__tests__/historyStore.test.ts`); what's asserted here is the wiring:
 * the list renders store state, controls call the right actions, and the
 * detail/compare panels track row selection correctly.
 *
 * `api.runs.exportAll` is mocked directly (the NDJSON export button bypasses
 * the store and calls the API client itself).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { ToastProvider } from '@readysetcloud/ui'
import type { RunDetail, RunSummary } from '../../../api'
import { comparison, nativeAttempt } from '../../trajectory/__tests__/fixtures'

const exportAllMock = vi.fn()
const runsListMock = vi.fn()
const compareMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      runs: { ...actual.api.runs, exportAll: exportAllMock, list: runsListMock },
      trajectories: { compare: compareMock }
    }
  }
})

const HistoryPage = (await import('../HistoryPage')).default
const { INITIAL_HISTORY_STATE, INITIAL_MODEL_STATE, useHistoryStore, useModelStore } =
  await import('../../../stores')

function summary(id: string, overrides: Partial<RunSummary> = {}): RunSummary {
  return {
    id,
    ts: '2026-08-11T18:00:00Z',
    model_id: 'anthropic.claude-3-sonnet',
    status: 'completed',
    metrics: { total_tokens: 100 },
    ...overrides
  }
}

function detail(id: string, overrides: Partial<RunDetail> = {}): RunDetail {
  return {
    id,
    ts: '2026-08-11T18:00:00Z',
    model_id: 'anthropic.claude-3-sonnet',
    system_prompt: '',
    user_prompt: 'hi',
    config: {
      inference: {},
      toolset: null,
      max_tool_iterations: 10,
      guardrail: null,
      stream: false
    },
    output: 'the output',
    tool_transcript: [],
    metrics: {
      total_tokens: 100,
      input_tokens: 40,
      output_tokens: 60,
      latency_ms: 200,
      cycle_count: 1
    },
    guardrail_trace: null,
    status: 'completed',
    error: null,
    ...overrides
  }
}

const setFilters = vi.fn().mockResolvedValue(undefined)
const loadFirstPage = vi.fn().mockResolvedValue(undefined)
const loadMore = vi.fn().mockResolvedValue(undefined)
const remove = vi.fn().mockResolvedValue(undefined)
const getRunDetail = vi.fn().mockResolvedValue(null)

beforeEach(() => {
  exportAllMock.mockReset()
  compareMock.mockReset()
  // Still comparing, unless a test answers: most only look at what is around it.
  compareMock.mockReturnValue(new Promise(() => {}))
  runsListMock.mockReset()
  runsListMock.mockResolvedValue({ items: [], next_cursor: null })
  setFilters.mockClear()
  loadFirstPage.mockClear()
  loadMore.mockClear()
  remove.mockClear()
  getRunDetail.mockClear()

  useHistoryStore.setState({
    ...INITIAL_HISTORY_STATE,
    items: [
      summary('r1'),
      summary('r2', {
        status: 'error',
        model_id: 'amazon.nova-pro-v1:0',
        metrics: { total_tokens: 250 }
      })
    ],
    details: {
      r1: detail('r1'),
      r2: detail('r2', { status: 'error', model_id: 'amazon.nova-pro-v1:0' })
    },
    loaded: true,
    setFilters,
    loadFirstPage,
    loadMore,
    remove,
    getRunDetail
  })

  useModelStore.setState({
    ...INITIAL_MODEL_STATE,
    models: [],
    modelsLoaded: false,
    loadModels: vi.fn().mockResolvedValue(undefined)
  })
})

describe('HistoryPage: list rendering', () => {
  it('renders one row per item from the store', () => {
    render(<HistoryPage />)

    const rows = screen.getAllByTestId('history-row')
    expect(rows).toHaveLength(2)
    expect(rows[0]).toHaveTextContent('anthropic.claude-3-sonnet')
    expect(rows[0]).toHaveTextContent('completed')
    expect(rows[0]).toHaveTextContent('100')
    expect(rows[1]).toHaveTextContent('amazon.nova-pro-v1:0')
    expect(rows[1]).toHaveTextContent('error')
    expect(rows[1]).toHaveTextContent('250')
  })

  it('shows each run’s estimated cost, unknown for an unpriced model', () => {
    useHistoryStore.setState({
      items: [
        summary('r1', { metrics: { total_tokens: 100, cost_usd: 1.5 } }),
        summary('r2', { metrics: { total_tokens: 100, cost_usd: null } }),
        summary('r3', { metrics: null })
      ]
    })
    render(<HistoryPage />)

    const costs = screen.getAllByTestId('history-run-cost').map(cell => cell.textContent)
    expect(costs).toEqual(['$1.50', 'unknown', '—'])
  })

  it('shows the empty state when loaded with no matches', () => {
    useHistoryStore.setState({ items: [] })
    render(<HistoryPage />)
    expect(screen.getByTestId('history-empty')).toBeInTheDocument()
  })

  it('loads the first page on mount when the store needs a refresh', () => {
    useHistoryStore.setState({ loaded: false, items: [] })
    render(<HistoryPage />)
    expect(loadFirstPage).toHaveBeenCalled()
  })

  it('does not auto-load again once already loaded', () => {
    render(<HistoryPage />)
    expect(loadFirstPage).not.toHaveBeenCalled()
  })

  it('the refresh button calls loadFirstPage', () => {
    render(<HistoryPage />)
    fireEvent.click(screen.getByTestId('history-refresh-btn'))
    expect(loadFirstPage).toHaveBeenCalledTimes(1)
  })
})

describe('HistoryPage: filters', () => {
  it('a free-text model filter calls setFilters when models are not loaded', () => {
    render(<HistoryPage />)

    const modelFilter = screen.getByTestId('history-filter-model')
    expect(modelFilter.tagName).toBe('INPUT')
    fireEvent.change(modelFilter, { target: { value: 'nova' } })
    expect(setFilters).toHaveBeenCalledWith({ model_id: 'nova' })
  })

  it('renders a model select once the catalog is loaded, wired to setFilters', () => {
    useModelStore.setState({
      modelsLoaded: true,
      models: [
        {
          model_id: 'm1',
          name: 'Model One',
          provider: 'Amazon',
          supports_streaming: true,
          kind: 'foundation-model',
          source: 'bedrock'
        }
      ]
    })
    render(<HistoryPage />)

    const modelFilter = screen.getByTestId('history-filter-model')
    expect(modelFilter.tagName).toBe('SELECT')
    fireEvent.change(modelFilter, { target: { value: 'm1' } })
    expect(setFilters).toHaveBeenCalledWith({ model_id: 'm1' })
  })

  it('labels the filter controls', () => {
    render(<HistoryPage />)
    expect(screen.getByLabelText('Model')).toBe(screen.getByTestId('history-filter-model'))
    expect(screen.getByLabelText('Status')).toBe(screen.getByTestId('history-filter-status'))
  })

  it('offers no scenario filter or column', () => {
    render(<HistoryPage />)
    expect(screen.queryByTestId('history-filter-scenario')).not.toBeInTheDocument()
    expect(screen.queryByRole('columnheader', { name: 'Scenario' })).not.toBeInTheDocument()
  })

  it('the status filter calls setFilters, and clearing it sends null', () => {
    render(<HistoryPage />)
    fireEvent.change(screen.getByTestId('history-filter-status'), { target: { value: 'error' } })
    expect(setFilters).toHaveBeenLastCalledWith({ status: 'error' })

    fireEvent.change(screen.getByTestId('history-filter-status'), { target: { value: '' } })
    expect(setFilters).toHaveBeenLastCalledWith({ status: null })
  })
})

describe('HistoryPage: paging', () => {
  it('hides Load more without a next_cursor', () => {
    render(<HistoryPage />)
    expect(screen.queryByTestId('history-load-more-btn')).not.toBeInTheDocument()
  })

  it('shows Load more with a next_cursor and calls loadMore', () => {
    useHistoryStore.setState({ next_cursor: 'cursor-1' })
    render(<HistoryPage />)

    const button = screen.getByTestId('history-load-more-btn')
    fireEvent.click(button)
    expect(loadMore).toHaveBeenCalledTimes(1)
  })
})

describe('HistoryPage: delete', () => {
  it('asks for confirmation, then calls remove on confirm', async () => {
    render(<HistoryPage />)
    const row = screen.getAllByTestId('history-row')[0]

    fireEvent.click(within(row).getByTestId('history-delete-btn'))
    expect(within(row).getByTestId('history-delete-confirm')).toBeInTheDocument()

    await act(async () => {
      fireEvent.click(within(row).getByTestId('history-delete-confirm'))
    })
    expect(remove).toHaveBeenCalledWith('r1')
  })

  it('toasts once the run is gone, but not when the delete failed', async () => {
    remove.mockImplementationOnce(async (id: string) => {
      useHistoryStore.setState(state => ({ items: state.items.filter(item => item.id !== id) }))
    })
    render(
      <ToastProvider>
        <HistoryPage />
      </ToastProvider>
    )
    let row = screen.getAllByTestId('history-row')[0]
    fireEvent.click(within(row).getByTestId('history-delete-btn'))
    await act(async () => {
      fireEvent.click(within(row).getByTestId('history-delete-confirm'))
    })
    expect(screen.getByText('Run deleted')).toBeInTheDocument()
    expect(screen.getAllByTestId('history-row')).toHaveLength(1)

    // The default mock leaves the row in place, i.e. the store reported a failure.
    row = screen.getAllByTestId('history-row')[0]
    fireEvent.click(within(row).getByTestId('history-delete-btn'))
    await act(async () => {
      fireEvent.click(within(row).getByTestId('history-delete-confirm'))
    })
    expect(screen.getAllByText('Run deleted')).toHaveLength(1)
  })

  it('cancel backs out without calling remove', () => {
    render(<HistoryPage />)
    const row = screen.getAllByTestId('history-row')[0]

    fireEvent.click(within(row).getByTestId('history-delete-btn'))
    fireEvent.click(within(row).getByTestId('history-delete-cancel'))

    expect(screen.queryByTestId('history-delete-confirm')).not.toBeInTheDocument()
    expect(remove).not.toHaveBeenCalled()
  })
})

describe('HistoryPage: row click detail panel', () => {
  it('opens the detail view for the clicked run, and closes it on a second click', () => {
    render(<HistoryPage />)
    const rows = screen.getAllByTestId('history-row')

    expect(screen.queryByTestId('run-detail-view')).not.toBeInTheDocument()

    fireEvent.click(rows[0])
    expect(screen.getByTestId('run-detail-view')).toHaveAttribute('data-run-id', 'r1')

    fireEvent.click(rows[0])
    expect(screen.queryByTestId('run-detail-view')).not.toBeInTheDocument()
  })

  it('opens a linked run on arrival, even one not on the loaded page', () => {
    render(<HistoryPage runId="run-from-an-evaluation" />)

    // Not in the store's page, so the panel opens and fetches it by id.
    expect(screen.getByTestId('run-detail-view')).toBeInTheDocument()
    expect(getRunDetail).toHaveBeenCalledWith('run-from-an-evaluation')
  })

  it('reports the open run, and its closing, so the address bar can follow', () => {
    const onSelectRun = vi.fn()
    render(<HistoryPage onSelectRun={onSelectRun} />)
    const rows = screen.getAllByTestId('history-row')

    fireEvent.click(rows[0])
    fireEvent.click(rows[0])

    expect(onSelectRun.mock.calls).toEqual([['r1'], [null]])
  })

  it('follows a new run link while already on the page', () => {
    const { rerender } = render(<HistoryPage runId={null} />)

    rerender(<HistoryPage runId="r2" />)

    expect(screen.getByTestId('run-detail-view')).toHaveAttribute('data-run-id', 'r2')
  })
})

describe('HistoryPage: compare', () => {
  it('enables compare only once exactly two rows are checked, and renders both details', () => {
    render(<HistoryPage />)

    expect(screen.queryByTestId('compare-view')).not.toBeInTheDocument()

    const checkboxes = screen.getAllByTestId('history-compare-checkbox')
    fireEvent.click(checkboxes[0])
    expect(screen.queryByTestId('compare-view')).not.toBeInTheDocument()

    fireEvent.click(checkboxes[1])

    const compareView = screen.getByTestId('compare-view')
    const runDetails = within(compareView).getAllByTestId('run-detail-view')
    expect(runDetails.map(el => el.getAttribute('data-run-id'))).toEqual(['r1', 'r2'])

    // model_id and status differ between r1 and r2, so both sides ring them.
    const modelIds = within(compareView).getAllByTestId('run-detail-model-id')
    expect(modelIds[0]).toHaveAttribute('data-highlighted', 'true')
    expect(modelIds[1]).toHaveAttribute('data-highlighted', 'true')
    const statuses = within(compareView).getAllByTestId('run-detail-status-badge')
    expect(statuses[0]).toHaveAttribute('data-highlighted', 'true')
    expect(statuses[1]).toHaveAttribute('data-highlighted', 'true')
  })

  it('closing compare returns to no panel', () => {
    render(<HistoryPage />)
    const checkboxes = screen.getAllByTestId('history-compare-checkbox')
    fireEvent.click(checkboxes[0])
    fireEvent.click(checkboxes[1])

    fireEvent.click(screen.getByTestId('compare-close-btn'))
    expect(screen.queryByTestId('compare-view')).not.toBeInTheDocument()
  })

  it('unchecking a selected row drops it from the compare set instead of toggling the other one', () => {
    render(<HistoryPage />)
    const checkboxes = screen.getAllByTestId('history-compare-checkbox')

    fireEvent.click(checkboxes[0])
    fireEvent.click(checkboxes[0]) // uncheck it again
    expect(checkboxes[0]).not.toBeChecked()

    // Still only one selected overall, so compare stays closed.
    fireEvent.click(checkboxes[1])
    expect(screen.queryByTestId('compare-view')).not.toBeInTheDocument()
  })

  it('a third selection bumps the oldest one out, keeping the compare set at two', () => {
    useHistoryStore.setState({
      items: [summary('r1'), summary('r2'), summary('r3')],
      details: { r1: detail('r1'), r2: detail('r2'), r3: detail('r3') }
    })
    render(<HistoryPage />)
    const checkboxes = screen.getAllByTestId('history-compare-checkbox')

    fireEvent.click(checkboxes[0])
    fireEvent.click(checkboxes[1])
    fireEvent.click(checkboxes[2])

    // r1 (index 0) was bumped; r2 and r3 remain selected.
    expect(checkboxes[0]).not.toBeChecked()
    expect(checkboxes[1]).toBeChecked()
    expect(checkboxes[2]).toBeChecked()
    const compareView = screen.getByTestId('compare-view')
    const runDetails = within(compareView).getAllByTestId('run-detail-view')
    expect(runDetails.map(el => el.getAttribute('data-run-id'))).toEqual(['r2', 'r3'])
  })
})

describe('HistoryPage: attempts at a case', () => {
  it('names the case of a suite’s run beside its model', () => {
    useHistoryStore.setState({ items: [summary('r1', { case_id: 'refund-1' }), summary('r2')] })
    render(<HistoryPage />)

    const rows = screen.getAllByTestId('history-row')
    expect(within(rows[0]).getByTestId('history-run-case')).toHaveTextContent('case refund-1')
    expect(within(rows[1]).queryByTestId('history-run-case')).not.toBeInTheDocument()
  })

  it('says what to do next while attempts are being picked', () => {
    render(<HistoryPage />)
    const hint = screen.getByTestId('history-compare-hint')
    const checkboxes = screen.getAllByTestId('history-compare-checkbox')
    expect(hint).toHaveTextContent('Check two runs to compare them')
    expect(screen.queryByTestId('history-compare-clear')).not.toBeInTheDocument()
    fireEvent.click(checkboxes[0])
    expect(hint).toHaveTextContent('Run r1 picked. Check a second run')
    fireEvent.click(checkboxes[1])
    expect(hint).toHaveTextContent('Two attempts picked: their comparison is below')
  })

  it('clears a pick that no list shows any longer', () => {
    render(<HistoryPage />)
    fireEvent.click(screen.getAllByTestId('history-compare-checkbox')[0])
    // A filter now leaves it out: there is no checkbox of its own to uncheck.
    act(() => useHistoryStore.setState({ items: [summary('r2')] }))
    expect(screen.getByTestId('history-compare-hint')).toHaveTextContent('Run r1 picked')
    fireEvent.click(screen.getByTestId('history-compare-clear'))
    expect(screen.getByTestId('history-compare-hint')).toHaveTextContent('Check two runs')
  })

  it('does not keep a deleted run picked', async () => {
    remove.mockImplementationOnce(async (id: string) => {
      useHistoryStore.setState(state => ({ items: state.items.filter(item => item.id !== id) }))
    })
    render(<HistoryPage />)
    const row = screen.getAllByTestId('history-row')[0]
    fireEvent.click(within(row).getByTestId('history-compare-checkbox'))
    fireEvent.click(within(row).getByTestId('history-delete-btn'))
    await act(async () => {
      fireEvent.click(within(row).getByTestId('history-delete-confirm'))
    })
    expect(screen.getByTestId('history-compare-hint')).toHaveTextContent('Check two runs')
  })

  it('compares the evidence of the two runs above both in full', async () => {
    compareMock.mockResolvedValueOnce(comparison([nativeAttempt('r1'), nativeAttempt('r2')]))
    render(<HistoryPage />)
    const checkboxes = screen.getAllByTestId('history-compare-checkbox')
    fireEvent.click(checkboxes[0])
    expect(compareMock).not.toHaveBeenCalled()
    fireEvent.click(checkboxes[1])

    const view = screen.getByTestId('compare-view')
    const evidence = await within(view).findByTestId('attempt-comparison')
    expect(compareMock.mock.calls[0].slice(0, 2)).toEqual([
      { source: 'native_run', id: 'r1' },
      { source: 'native_run', id: 'r2' }
    ])
    const [first] = within(view).getAllByTestId('run-detail-view')
    expect(evidence.compareDocumentPosition(first)).toBe(Node.DOCUMENT_POSITION_FOLLOWING)
  })

  it('compares a run in the list with one of the cloud lane’s', async () => {
    runsListMock.mockResolvedValueOnce({
      items: [summary('cloud-1', { case_id: 'refund-1' }), summary('cloud-2')],
      next_cursor: null
    })
    render(<HistoryPage />)
    fireEvent.click(screen.getByTestId('history-cloud-filter'))
    const [first, second] = await screen.findAllByTestId('cloud-compare-checkbox')
    expect(screen.getAllByTestId('cloud-run-row')[0]).toHaveTextContent('case refund-1')

    fireEvent.click(screen.getAllByTestId('history-compare-checkbox')[0])
    fireEvent.click(first)

    expect(compareMock.mock.calls[0].slice(0, 2)).toEqual([
      { source: 'native_run', id: 'r1' },
      { source: 'native_run', id: 'cloud-1' }
    ])
    // Two are picked: the rest wait for one to be put back, in either list.
    expect(second).toBeDisabled()
    expect(screen.getAllByTestId('history-compare-checkbox')[1]).toBeDisabled()
    fireEvent.click(first)
    expect(second).toBeEnabled()
    expect(screen.queryByTestId('compare-view')).not.toBeInTheDocument()
  })
})

describe('HistoryPage: list load error', () => {
  it('renders the store error message inline', () => {
    useHistoryStore.setState({ error: { code: 'internal_error', message: 'database is locked' } })
    render(<HistoryPage />)
    expect(screen.getByRole('alert')).toHaveTextContent('database is locked')
  })

  it('offers a retry that reloads the first page', () => {
    useHistoryStore.setState({ error: { code: 'internal_error', message: 'database is locked' } })
    render(<HistoryPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(loadFirstPage).toHaveBeenCalledTimes(1)
  })

  it('shows skeleton rows while the first page loads', () => {
    useHistoryStore.setState({ items: [], loading: true, loaded: false })
    render(<HistoryPage />)
    expect(screen.getByTestId('history-loading')).toHaveTextContent('Loading runs…')
    expect(screen.queryByTestId('history-empty')).not.toBeInTheDocument()
  })
})

describe('HistoryPage: NDJSON export', () => {
  it('accumulates the exported stream into a Blob and triggers a download', async () => {
    const createObjectURL = vi.fn<(blob: Blob) => string>(() => 'blob:mock-url')
    const revokeObjectURL = vi.fn()
    window.URL.createObjectURL = createObjectURL as unknown as typeof URL.createObjectURL
    window.URL.revokeObjectURL = revokeObjectURL as unknown as typeof URL.revokeObjectURL
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => undefined)

    exportAllMock.mockImplementation(
      async (_filters: unknown, options: { onEvent: (run: RunDetail) => void }) => {
        options.onEvent(detail('r1'))
        options.onEvent(detail('r2'))
      }
    )

    render(<HistoryPage />)
    await act(async () => {
      fireEvent.click(screen.getByTestId('history-export-btn'))
    })

    expect(exportAllMock).toHaveBeenCalledTimes(1)
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    const blob = createObjectURL.mock.calls[0][0] as Blob
    expect(blob).toBeInstanceOf(Blob)
    expect(blob.type).toBe('application/x-ndjson')
    expect(clickSpy).toHaveBeenCalledTimes(1)
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:mock-url')

    clickSpy.mockRestore()
  })

  it('confirms a finished export with a toast', async () => {
    window.URL.createObjectURL = vi.fn(
      () => 'blob:mock-url'
    ) as unknown as typeof URL.createObjectURL
    window.URL.revokeObjectURL = vi.fn() as unknown as typeof URL.revokeObjectURL
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => undefined)
    exportAllMock.mockImplementation(
      async (_filters: unknown, options: { onEvent: (run: RunDetail) => void }) => {
        options.onEvent(detail('r1'))
        options.onEvent(detail('r2'))
      }
    )

    render(
      <ToastProvider>
        <HistoryPage />
      </ToastProvider>
    )
    await act(async () => {
      fireEvent.click(screen.getByTestId('history-export-btn'))
    })

    expect(screen.getByText('Exported 2 runs')).toBeInTheDocument()
    clickSpy.mockRestore()
  })

  it('surfaces an export failure instead of throwing', async () => {
    exportAllMock.mockRejectedValueOnce(new Error('network down'))

    render(<HistoryPage />)
    await act(async () => {
      fireEvent.click(screen.getByTestId('history-export-btn'))
    })

    expect(screen.getByText('network down')).toBeInTheDocument()
  })
})

describe('HistoryPage: Cloud runs filter', () => {
  it('is off by default and fetches nothing', () => {
    render(<HistoryPage />)
    expect(screen.queryByTestId('cloud-runs-panel')).not.toBeInTheDocument()
    expect(runsListMock).not.toHaveBeenCalled()
  })

  it('checking it calls api.runs.list with execution:"cloud" and shows the panel with a note', async () => {
    runsListMock.mockResolvedValueOnce({
      items: [summary('cr1', { model_id: 'anthropic.claude-3-sonnet' })],
      next_cursor: null
    })

    render(<HistoryPage />)
    fireEvent.click(screen.getByTestId('history-cloud-filter'))

    await waitFor(() => expect(runsListMock).toHaveBeenCalledWith({ execution: 'cloud' }))
    expect(screen.getByTestId('cloud-runs-panel')).toBeInTheDocument()
    expect(screen.getByTestId('cloud-runs-note')).toHaveTextContent(/cloud-lane evaluation runs/i)
    expect(await screen.findByTestId('cloud-run-row')).toBeInTheDocument()
  })

  it('carries the existing model/status filters onto the cloud query', async () => {
    useHistoryStore.setState({ filters: { model_id: 'nova', status: 'completed' } })
    render(<HistoryPage />)

    fireEvent.click(screen.getByTestId('history-cloud-filter'))

    await waitFor(() =>
      expect(runsListMock).toHaveBeenCalledWith({
        model_id: 'nova',
        status: 'completed',
        execution: 'cloud'
      })
    )
  })

  it('unchecking it hides the panel again', async () => {
    render(<HistoryPage />)
    fireEvent.click(screen.getByTestId('history-cloud-filter'))
    await waitFor(() => expect(screen.getByTestId('cloud-runs-panel')).toBeInTheDocument())

    fireEvent.click(screen.getByTestId('history-cloud-filter'))
    expect(screen.queryByTestId('cloud-runs-panel')).not.toBeInTheDocument()
  })

  it('surfaces a fetch failure instead of throwing', async () => {
    runsListMock.mockRejectedValueOnce(new Error('cloud unreachable'))

    render(<HistoryPage />)
    fireEvent.click(screen.getByTestId('history-cloud-filter'))

    expect(await screen.findByText('cloud unreachable')).toBeInTheDocument()
  })

  it('retrying a failed first cloud page fetches it again', async () => {
    runsListMock.mockRejectedValueOnce(new Error('cloud unreachable'))
    render(<HistoryPage />)
    fireEvent.click(screen.getByTestId('history-cloud-filter'))
    await screen.findByText('cloud unreachable')

    runsListMock.mockResolvedValueOnce({ items: [summary('cr1')], next_cursor: null })
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))

    expect(await screen.findByTestId('cloud-run-row')).toHaveTextContent('—')
    expect(runsListMock).toHaveBeenCalledTimes(2)
    expect(screen.queryByText('cloud unreachable')).not.toBeInTheDocument()
  })

  it('shows Load more with a cursor, appends the next page on click, and surfaces a load-more failure', async () => {
    runsListMock.mockResolvedValueOnce({
      items: [summary('cr1')],
      next_cursor: 'cursor-1'
    })

    render(<HistoryPage />)
    fireEvent.click(screen.getByTestId('history-cloud-filter'))

    const loadMore = await screen.findByTestId('cloud-runs-load-more-btn')
    expect(loadMore).toHaveTextContent('Load more')

    runsListMock.mockResolvedValueOnce({ items: [summary('cr2')], next_cursor: null })
    fireEvent.click(loadMore)

    await waitFor(() =>
      expect(runsListMock).toHaveBeenLastCalledWith({
        execution: 'cloud',
        cursor: 'cursor-1'
      })
    )
    expect(await screen.findAllByTestId('cloud-run-row')).toHaveLength(2)
    // Cursor exhausted: the button disappears.
    expect(screen.queryByTestId('cloud-runs-load-more-btn')).not.toBeInTheDocument()
  })

  it('surfaces a load-more failure without losing the already-loaded rows', async () => {
    runsListMock.mockResolvedValueOnce({ items: [summary('cr1')], next_cursor: 'cursor-1' })
    render(<HistoryPage />)
    fireEvent.click(screen.getByTestId('history-cloud-filter'))
    const loadMore = await screen.findByTestId('cloud-runs-load-more-btn')

    runsListMock.mockRejectedValueOnce(new Error('page 2 unreachable'))
    fireEvent.click(loadMore)

    expect(await screen.findByText('page 2 unreachable')).toBeInTheDocument()
    expect(screen.getAllByTestId('cloud-run-row')).toHaveLength(1)
  })
})
