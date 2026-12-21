/** Suite versions (#96): snapshot, import, open, export, clone, launch; comparing benchmarks. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { BenchmarkCatalog, StoredBench, SuiteRun, SuiteVersion } from '../../../api'

const suites = {
  list: vi.fn(),
  get: vi.fn(),
  save: vi.fn(),
  runs: vi.fn(),
  launch: vi.fn()
}
const benches = { catalog: vi.fn(), get: vi.fn() }
const benchmarks = { list: vi.fn(), get: vi.fn(), compare: vi.fn() }

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return { ...actual, api: { ...actual.api, suites, benches, benchmarks } }
})

const { ApiError } = await import('../../../api')
const { SuitesPanel, exportHref, shortHash } = await import('../SuitesPanel')
const { useBenchmarkStore, useSuiteStore, INITIAL_SUITE_STATE, INITIAL_BENCHMARK_STATE } =
  await import('../../../stores')

const HASH = `sha256:${'1'.repeat(64)}`

function catalog(): BenchmarkCatalog {
  return {
    repository: 'acme/sandbox',
    private: true,
    workflows: [
      {
        id: 'build',
        builders: [
          { name: 'flash', adapter: 'vibe', model: 'mistral-flash' },
          { name: 'sonnet', adapter: 'claude', model: 'sonnet' }
        ],
        actors: ['allen']
      },
      { id: 'fix', builders: [], actors: ['allen', 'mallory'] }
    ],
    issues: [],
    issuesTruncated: false
  }
}

function version(overrides: Partial<SuiteVersion> = {}): SuiteVersion {
  return {
    format: 'nimbus.suite/v2',
    suite_id: 'core',
    revision: 2,
    hash: HASH,
    repository: 'acme/sandbox',
    parent: { suite_id: 'core', revision: 1, hash: 'sha256:0' },
    source: 'clone',
    source_ref: 'core@1',
    description: 'harder',
    created_at: 'c',
    tasks: [
      { id: 'retry', issue: 17, issue_title: 'Retry backoff', tags: ['ui'], difficulty: 'hard' },
      { id: 'docs', issue: 18, issue_title: null, tags: [], difficulty: null }
    ],
    ...overrides
  }
}

function run(benchmarkId: string): SuiteRun {
  return {
    benchmark_id: benchmarkId,
    suite: { suite_id: 'core', revision: 2, hash: HASH },
    workflow: 'build',
    teams: ['flash', 'opus'],
    trials: 1,
    created_at: 'c'
  }
}

function bench(overrides: Partial<StoredBench> = {}): StoredBench {
  return {
    benchmark_id: 'pilot',
    repository: 'acme/sandbox',
    workflow: 'build',
    actor: 'allen',
    trials: 1,
    teams: [],
    tasks: [
      { id: 'retry', issue: 17, tags: [] },
      { id: 'new', issue: 19, tags: [] }
    ],
    created_at: 'c',
    updated_at: 'u',
    version: 0,
    progress: { dispatched: 0, refused: 0, unsent: 0 },
    ...overrides
  }
}

function summary() {
  const listed: Partial<SuiteVersion> = version()
  delete listed.tasks
  return { ...listed, task_count: 2, revisions: 2 }
}

beforeEach(() => {
  vi.clearAllMocks()
  useSuiteStore.setState({ ...INITIAL_SUITE_STATE })
  useBenchmarkStore.setState({ ...INITIAL_BENCHMARK_STATE })
  suites.list.mockResolvedValue({ items: [summary()] })
  suites.get.mockResolvedValue(version())
  suites.runs.mockResolvedValue({ hash: HASH, items: [run('bench-a')] })
  suites.save.mockResolvedValue({ ...version({ revision: 3 }), created: true })
  suites.launch.mockResolvedValue(bench({ benchmark_id: 'bench-new' }))
  benches.catalog.mockResolvedValue(catalog())
})

function open(props: { bench?: StoredBench | null; onLaunched?: (id: string) => void } = {}) {
  const onLaunched = props.onLaunched ?? vi.fn()
  render(<SuitesPanel bench={props.bench ?? null} onLaunched={onLaunched} />)
  fireEvent.click(screen.getByTestId('suites-toggle'))
  return onLaunched
}

async function openVersion() {
  fireEvent.click(await screen.findByTestId('suite-open-core'))
  return screen.findByTestId('suite-version')
}

describe('helpers', () => {
  it('shortens a hash and exports a version without the save flag', () => {
    expect(shortHash(HASH)).toBe('111111111111')
    expect(shortHash(null)).toBe('-')
    const href = exportHref({ ...version(), created: true })
    const document = JSON.parse(decodeURIComponent(href.split(',').slice(1).join(',')))
    expect(document.hash).toBe(HASH)
    expect('created' in document).toBe(false)
  })
})

describe('SuitesPanel', () => {
  it('stays closed, with no requests, until opened; hides again', async () => {
    render(<SuitesPanel bench={null} onLaunched={vi.fn()} />)
    expect(suites.list).not.toHaveBeenCalled()
    fireEvent.click(screen.getByTestId('suites-toggle'))
    expect(await screen.findByTestId('suite-list')).toBeInTheDocument()
    expect(screen.queryByTestId('suite-snapshot')).toBeNull()
    fireEvent.click(screen.getByTestId('suites-toggle'))
    expect(screen.queryByTestId('suite-list')).toBeNull()
  })

  it('says when there are no suites, or when they cannot be read', async () => {
    suites.list.mockResolvedValueOnce({ items: [] })
    open()
    expect(await screen.findByTestId('suite-none')).toBeInTheDocument()
    act(() => useSuiteStore.setState({ ...INITIAL_SUITE_STATE, loading: true }))
    suites.list.mockRejectedValueOnce(new ApiError('boom', { code: 'internal', status: 500 }))
    await act(() => useSuiteStore.getState().load())
    expect(await screen.findByTestId('suite-load-error')).toHaveTextContent('boom')
  })

  it("snapshots the open bench's tasks, defaulting the suite id to the benchmark id", async () => {
    open({ bench: bench() })
    const form = await screen.findByTestId('suite-snapshot')
    expect(form).toHaveTextContent('Save the tasks of pilot')
    fireEvent.click(within(form).getByTestId('suite-snapshot-save'))
    await waitFor(() =>
      expect(suites.save).toHaveBeenCalledWith({ suite_id: 'pilot', bench: 'pilot' })
    )
    expect(await screen.findByTestId('suite-notice')).toHaveTextContent('Saved core@3.')
    fireEvent.change(screen.getByTestId('suite-snapshot-id'), { target: { value: 'My Core' } })
    suites.save.mockResolvedValueOnce({ ...version(), created: false })
    fireEvent.click(screen.getByTestId('suite-snapshot-save'))
    await waitFor(() =>
      expect(suites.save).toHaveBeenLastCalledWith({ suite_id: 'my-core', bench: 'pilot' })
    )
    expect(await screen.findByText(/already holds exactly these tasks/)).toBeInTheDocument()
  })

  it('offers no snapshot of a benchmark launched from a suite (its tasks already are one)', async () => {
    open({ bench: bench({ suite: { suite_id: 'core', revision: 2, hash: HASH } }) })
    await screen.findByTestId('suite-list')
    expect(screen.queryByTestId('suite-snapshot')).toBeNull()
  })

  it('imports an exported version, and refuses what is not JSON', async () => {
    open()
    await screen.findByTestId('suite-list')
    const go = screen.getByTestId('suite-import-save')
    expect(go).toBeDisabled()
    fireEvent.change(screen.getByTestId('suite-import-text'), { target: { value: '{nope' } })
    fireEvent.change(screen.getByTestId('suite-import-id'), { target: { value: 'again' } })
    fireEvent.click(go)
    expect(await screen.findByTestId('suite-import-problem')).toBeInTheDocument()
    expect(suites.save).not.toHaveBeenCalled()
    fireEvent.change(screen.getByTestId('suite-import-text'), {
      target: { value: JSON.stringify({ repository: 'acme/sandbox', tasks: [] }) }
    })
    fireEvent.click(go)
    await waitFor(() =>
      expect(suites.save).toHaveBeenCalledWith({
        suite_id: 'again',
        document: { repository: 'acme/sandbox', tasks: [] }
      })
    )
    expect(screen.queryByTestId('suite-import-problem')).toBeNull()
  })

  it('shows a refused save', async () => {
    suites.save.mockRejectedValueOnce(
      new ApiError('changed after export', { code: 'bad_request', status: 400 })
    )
    open()
    await screen.findByTestId('suite-list')
    fireEvent.change(screen.getByTestId('suite-import-text'), { target: { value: '{}' } })
    fireEvent.change(screen.getByTestId('suite-import-id'), { target: { value: 'x' } })
    fireEvent.click(screen.getByTestId('suite-import-save'))
    expect(await screen.findByTestId('suite-error')).toHaveTextContent('changed after export')
  })

  it('opens a version: its tasks, lineage, export, and the benchmarks launched from it', async () => {
    open()
    const view = await openVersion()
    expect(suites.get).toHaveBeenCalledWith('core', 2)
    expect(suites.runs).toHaveBeenCalledWith('core', 2)
    expect(view).toHaveTextContent('core@2 · acme/sandbox')
    expect(view).toHaveTextContent('From clone core@1')
    expect(view).toHaveTextContent('harder')
    const tasks = within(view).getByTestId('suite-tasks')
    expect(tasks).toHaveTextContent('#17 Retry backoff')
    expect(tasks).toHaveTextContent('hard')
    expect(tasks).toHaveTextContent('ui')
    expect(within(view).getByTestId('suite-export')).toHaveAttribute('download', 'core@2.json')
    expect(screen.getByTestId('suite-runs')).toHaveTextContent('bench-a — flash, opus · build')

    suites.get.mockResolvedValueOnce(
      version({ revision: 1, parent: null, source: 'bench', source_ref: null, description: null })
    )
    suites.runs.mockResolvedValueOnce({ hash: HASH, items: [] })
    fireEvent.click(within(view).getByTestId('suite-parent'))
    await waitFor(() => expect(suites.get).toHaveBeenLastCalledWith('core', 1))
    expect(
      await screen.findByText('No benchmarks launched from these tasks yet.')
    ).toBeInTheDocument()
    expect(screen.getByTestId('suite-version')).toHaveTextContent('From bench')
  })

  it('says when a version cannot be opened', async () => {
    suites.get.mockRejectedValueOnce(
      new ApiError('No such suite version', { code: 'not_found', status: 404 })
    )
    open()
    fireEvent.click(await screen.findByTestId('suite-open-core'))
    expect(await screen.findByTestId('suite-error')).toHaveTextContent('No such suite version')
  })

  it('clones or revises the open version under the id given', async () => {
    open()
    await openVersion()
    const clone = screen.getByTestId('suite-clone')
    expect(clone).toBeDisabled()
    fireEvent.change(screen.getByTestId('suite-clone-id'), { target: { value: 'Copy' } })
    fireEvent.click(clone)
    await waitFor(() =>
      expect(suites.save).toHaveBeenCalledWith({
        suite_id: 'copy',
        from: { suite_id: 'core', revision: 2 }
      })
    )
  })

  it('launches a benchmark of the version on the teams typed, and opens it', async () => {
    const onLaunched = open()
    await openVersion()
    const form = await screen.findByTestId('suite-launch')
    const go = within(form).getByTestId('suite-launch-go')
    expect(go).toBeDisabled()
    expect(within(form).getByTestId('suite-launch-actor')).toHaveValue('allen')
    fireEvent.change(within(form).getByTestId('suite-launch-teams'), {
      target: { value: 'not/a team' }
    })
    expect(go).toBeDisabled()
    fireEvent.change(within(form).getByTestId('suite-launch-teams'), {
      target: { value: 'flash, Opus flash' }
    })
    fireEvent.change(within(form).getByTestId('suite-launch-trials'), { target: { value: '3' } })
    fireEvent.change(within(form).getByTestId('suite-launch-benchmark-id'), {
      target: { value: 'Bench A' }
    })
    fireEvent.click(go)
    await waitFor(() => expect(onLaunched).toHaveBeenCalledWith('bench-new'))
    expect(suites.launch).toHaveBeenCalledWith('core', 2, {
      benchmark_id: 'bench-a',
      workflow: 'build',
      actor: 'allen',
      trials: 3,
      teams: ['flash', 'Opus']
    })
  })

  it('launches on another workflow, as the login picked, without a benchmark id', async () => {
    open()
    await openVersion()
    const form = await screen.findByTestId('suite-launch')
    fireEvent.change(within(form).getByTestId('suite-launch-teams'), {
      target: { value: 'flash' }
    })
    fireEvent.change(within(form).getByTestId('suite-launch-workflow'), {
      target: { value: 'fix' }
    })
    // Two logins may dispatch it: one must be picked.
    expect(within(form).getByTestId('suite-launch-go')).toBeDisabled()
    fireEvent.change(within(form).getByTestId('suite-launch-actor'), {
      target: { value: 'mallory' }
    })
    fireEvent.click(within(form).getByTestId('suite-launch-go'))
    await waitFor(() =>
      expect(suites.launch).toHaveBeenCalledWith('core', 2, {
        workflow: 'fix',
        actor: 'mallory',
        trials: 1,
        teams: ['flash']
      })
    )
  })

  it('shows a refused launch and does not open anything', async () => {
    suites.launch.mockRejectedValueOnce(
      new ApiError('another repository', { code: 'conflict', status: 409 })
    )
    const onLaunched = open()
    await openVersion()
    const form = await screen.findByTestId('suite-launch')
    fireEvent.change(within(form).getByTestId('suite-launch-teams'), {
      target: { value: 'flash' }
    })
    fireEvent.click(within(form).getByTestId('suite-launch-go'))
    expect(await screen.findByTestId('suite-error')).toHaveTextContent('another repository')
    expect(onLaunched).not.toHaveBeenCalled()
  })

  it('says why benchmarks cannot be launched without the software factory', async () => {
    benches.catalog.mockRejectedValue(
      new ApiError('not connected', { code: 'updraft_unavailable', status: 400 })
    )
    open()
    await openVersion()
    expect(await screen.findByTestId('suite-launch-unavailable')).toHaveTextContent('not connected')
  })
})

describe('comparing two benchmarks', () => {
  const listed = (...ids: string[]) =>
    ids.map(benchmark_id => ({
      benchmark_id,
      arms: ['a'],
      task_count: 1,
      trials: 1,
      jobs: 1,
      first_finished_at: null,
      last_finished_at: null
    }))

  it('needs two benchmarks to offer it', async () => {
    useBenchmarkStore.setState({ benchmarks: listed('only') })
    open()
    await screen.findByTestId('suite-list')
    expect(screen.queryByTestId('benchmark-compare')).toBeNull()
  })

  it('asks whether the two picked compare, and says why not', async () => {
    useBenchmarkStore.setState({ benchmarks: listed('a', 'b', 'c') })
    benchmarks.compare.mockResolvedValueOnce({
      comparable: false,
      reasons: ['The benchmarks do not cover the same tasks.'],
      benchmarks: [
        { benchmark_id: 'a', tasks: {}, reviewer: 'rev', complete: true },
        { benchmark_id: 'c', tasks: {}, reviewer: 'rev', complete: true }
      ]
    })
    open()
    const form = await screen.findByTestId('benchmark-compare')
    fireEvent.change(within(form).getByTestId('compare-b'), { target: { value: 'c' } })
    fireEvent.click(within(form).getByTestId('compare-go'))
    await waitFor(() => expect(benchmarks.compare).toHaveBeenCalledWith(['a', 'c']))
    const result = await screen.findByTestId('compare-result')
    expect(result).toHaveTextContent('a and c do not compare.')
    expect(result).toHaveTextContent('do not cover the same tasks')

    benchmarks.compare.mockResolvedValueOnce({
      comparable: true,
      reasons: [],
      benchmarks: [
        { benchmark_id: 'a', tasks: {}, reviewer: 'rev', complete: true },
        { benchmark_id: 'b', tasks: {}, reviewer: 'rev', complete: true }
      ]
    })
    fireEvent.change(within(form).getByTestId('compare-b'), { target: { value: 'b' } })
    fireEvent.click(within(form).getByTestId('compare-go'))
    expect(await screen.findByText('a and b compare.')).toBeInTheDocument()
  })

  it('cannot compare a benchmark with itself, and shows a failure', async () => {
    useBenchmarkStore.setState({ benchmarks: listed('a', 'b') })
    benchmarks.compare.mockRejectedValueOnce(new ApiError('down', { code: 'internal_error' }))
    open()
    const form = await screen.findByTestId('benchmark-compare')
    fireEvent.change(within(form).getByTestId('compare-b'), { target: { value: 'a' } })
    expect(within(form).getByTestId('compare-go')).toBeDisabled()
    fireEvent.change(within(form).getByTestId('compare-b'), { target: { value: 'b' } })
    fireEvent.click(within(form).getByTestId('compare-go'))
    expect(await screen.findByTestId('compare-error')).toHaveTextContent('down')
  })
})

describe('useSuiteStore', () => {
  it('launches nothing with no version open, and close forgets the version', async () => {
    expect(await useSuiteStore.getState().launch({ workflow: 'build', teams: [] })).toBeNull()
    expect(suites.launch).not.toHaveBeenCalled()
    await useSuiteStore.getState().open('core', 'latest')
    expect(useSuiteStore.getState().version?.revision).toBe(2)
    useSuiteStore.getState().close()
    expect(useSuiteStore.getState().version).toBeNull()
    expect(useSuiteStore.getState().runs).toEqual([])
  })
})
