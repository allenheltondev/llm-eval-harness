/** Suite versions (#96): snapshot, import, open, export, clone, launch, compare. */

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

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return { ...actual, api: { ...actual.api, suites, benches } }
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
    configVersion: 7,
    workflows: [
      {
        id: 'build',
        builders: [
          { name: 'flash', adapter: 'vibe', model: 'mistral-flash' },
          { name: 'sonnet', adapter: 'claude', model: 'sonnet' }
        ],
        judges: [{ name: 'judge', adapter: 'codex', model: 'gpt' }],
        actors: ['allen']
      },
      { id: 'fix', builders: [], judges: [], actors: ['allen'] }
    ],
    issues: [],
    issuesTruncated: false,
    hiddenRefs: [],
    hiddenRefsTruncated: false
  }
}

function version(overrides: Partial<SuiteVersion> = {}): SuiteVersion {
  return {
    format: 'nimbus.suite/v1',
    suite_id: 'core',
    revision: 2,
    hash: HASH,
    repository: 'acme/sandbox',
    parent: { suite_id: 'core', revision: 1, hash: 'sha256:0' },
    source: 'clone',
    source_ref: 'core@1',
    description: 'harder',
    created_at: 'c',
    cases: [
      {
        id: 'retry',
        issue: 17,
        issue_title: 'Retry backoff',
        issue_fingerprint: 'sha256:f',
        base_sha: 'c'.repeat(40),
        hidden_tests: {
          ref: 'refs/updraft/hidden/retry',
          sha: 'a'.repeat(40),
          paths: ['tests/hidden/'],
          command: 'sh run.sh',
          expectedTotal: 8
        },
        validation: {
          id: 'val_AAAAAAAAAAAAAAAA',
          base: 'c'.repeat(40),
          reference: 'e'.repeat(40),
          result: { status: 'valid' },
          checked_at: null
        },
        tags: ['ui'],
        difficulty: 'hard'
      },
      {
        id: 'docs',
        issue: 18,
        issue_title: null,
        issue_fingerprint: 'sha256:g',
        base_sha: 'd'.repeat(40),
        hidden_tests: null,
        validation: null,
        tags: [],
        difficulty: null
      }
    ],
    ...overrides
  }
}

function run(runId: string, grading: string | null): SuiteRun {
  return {
    run_id: runId,
    created_at: 'c',
    suite: { suite_id: 'core', revision: 2, hash: HASH },
    manifest_hash: 'sha256:m',
    grading: grading
      ? {
          suite_hash: HASH,
          workflow: 'build',
          judge: null,
          rubric_version: 1,
          hash: grading
        }
      : null,
    arms: { a: { name: 'flash', model: 'mistral-flash' }, b: { name: 'sonnet' } },
    config_version: 7,
    trials: 1,
    issue_drift: [],
    task_unverified: {}
  }
}

function bench(overrides: Partial<StoredBench> = {}): StoredBench {
  return {
    run_id: 'pilot',
    repository: 'acme/sandbox',
    workflow: 'build',
    actor: 'allen',
    config_version: 7,
    trials: 1,
    judge: null,
    arms: {},
    cases: [
      { id: 'retry', issue: 17, hidden_tests: null, base_sha: 'c'.repeat(40), tags: [] },
      { id: 'new', issue: 19, hidden_tests: null, base_sha: null, tags: [] }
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
  delete listed.cases
  return { ...listed, case_count: 2, revisions: 2 }
}

beforeEach(() => {
  vi.clearAllMocks()
  useSuiteStore.setState({ ...INITIAL_SUITE_STATE })
  useBenchmarkStore.setState({ ...INITIAL_BENCHMARK_STATE })
  suites.list.mockResolvedValue({ items: [summary()] })
  suites.get.mockResolvedValue(version())
  suites.runs.mockResolvedValue({ hash: HASH, items: [run('run-a', 'sha256:g1')] })
  suites.save.mockResolvedValue({ ...version({ revision: 3 }), created: true })
  suites.launch.mockResolvedValue({ ...bench({ run_id: 'run-new' }), warnings: [] })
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

  it("snapshots the open bench's cases, defaulting the suite id to the run id", async () => {
    open({ bench: bench() })
    const form = await screen.findByTestId('suite-snapshot')
    expect(form).toHaveTextContent('1 case(s) are not pinned')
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
    expect(await screen.findByText(/already holds exactly these cases/)).toBeInTheDocument()
  })

  it('offers no snapshot of a run launched from a suite (its cases already are one)', async () => {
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
      target: { value: JSON.stringify({ repository: 'acme/sandbox', cases: [] }) }
    })
    fireEvent.click(go)
    await waitFor(() =>
      expect(suites.save).toHaveBeenCalledWith({
        suite_id: 'again',
        document: { repository: 'acme/sandbox', cases: [] }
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

  it('opens a version: its pinned cases, lineage, export, and runs that compare', async () => {
    open()
    const view = await openVersion()
    expect(suites.get).toHaveBeenCalledWith('core', 2)
    expect(suites.runs).toHaveBeenCalledWith('core', 2)
    expect(view).toHaveTextContent('core@2 · acme/sandbox')
    expect(view).toHaveTextContent('From clone core@1')
    expect(view).toHaveTextContent('harder')
    const cases = within(view).getByTestId('suite-cases')
    expect(cases).toHaveTextContent('#17 Retry backoff')
    expect(cases).toHaveTextContent('cccccccccccc')
    expect(cases).toHaveTextContent('valid')
    expect(cases).toHaveTextContent('hard')
    expect(within(view).getByTestId('suite-export')).toHaveAttribute('download', 'core@2.json')
    expect(screen.getByTestId('suite-runs-comparable')).toHaveTextContent('these runs compare')
    expect(screen.getByTestId('suite-runs')).toHaveTextContent('mistral-flash, sonnet')

    suites.get.mockResolvedValueOnce(
      version({ revision: 1, parent: null, source: 'bench', source_ref: null, description: null })
    )
    suites.runs.mockResolvedValueOnce({ hash: HASH, items: [] })
    fireEvent.click(within(view).getByTestId('suite-parent'))
    await waitFor(() => expect(suites.get).toHaveBeenLastCalledWith('core', 1))
    expect(await screen.findByText('No runs launched from these cases yet.')).toBeInTheDocument()
    expect(screen.getByTestId('suite-version')).toHaveTextContent('From bench')
  })

  it('says when runs of a version are graded differently', async () => {
    suites.runs.mockResolvedValueOnce({
      hash: HASH,
      items: [
        run('a', 'sha256:g1'),
        run('b', 'sha256:g2'),
        {
          ...run('c', 'sha256:g1'),
          issue_drift: [
            {
              case: 'retry',
              issue: 17,
              captured_title: 'Retry backoff',
              title: 'Renamed',
              body_changed: false,
              fingerprint: 'sha256:n'
            }
          ]
        },
        { ...run('d', 'sha256:g1'), task_unverified: { retry: 'body not shown' } }
      ]
    })
    open()
    await openVersion()
    const verdict = await screen.findByTestId('suite-runs-comparable')
    expect(verdict).toHaveTextContent('2 grading identities')
    expect(verdict).toHaveTextContent('2 ran changed or unverified task text: descriptive only')
    expect(screen.getByTestId('suite-runs')).toHaveTextContent('issue changed: not comparable')
    expect(screen.getByTestId('suite-runs')).toHaveTextContent(
      'task text unverified for 1 case(s): descriptive only'
    )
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

  it('launches a run of the version with one arm per agent picked, and opens it', async () => {
    const onLaunched = open()
    await openVersion()
    const form = await screen.findByTestId('suite-launch')
    const go = within(form).getByTestId('suite-launch-go')
    expect(go).toBeDisabled()
    fireEvent.click(within(form).getByTestId('suite-launch-arm-flash'))
    fireEvent.click(within(form).getByTestId('suite-launch-arm-sonnet'))
    fireEvent.click(within(form).getByTestId('suite-launch-arm-sonnet'))
    fireEvent.change(within(form).getByTestId('suite-launch-judge'), {
      target: { value: 'judge' }
    })
    fireEvent.change(within(form).getByTestId('suite-launch-trials'), { target: { value: '3' } })
    fireEvent.change(within(form).getByTestId('suite-launch-run-id'), {
      target: { value: 'Run A' }
    })
    fireEvent.click(within(form).getByTestId('suite-launch-accept-drift'))
    fireEvent.click(go)
    await waitFor(() => expect(onLaunched).toHaveBeenCalledWith('run-new'))
    expect(suites.launch).toHaveBeenCalledWith('core', 2, {
      run_id: 'run-a',
      workflow: 'build',
      trials: 3,
      judge: 'judge',
      arms: { flash: 'flash' },
      accept_issue_drift: true
    })
  })

  it('launches on another workflow without a judge or run id, and shows warnings', async () => {
    suites.launch.mockResolvedValueOnce({
      ...bench({ run_id: 'run-x' }),
      warnings: ['retry: issue #17 is now titled "Renamed"']
    })
    open()
    await openVersion()
    const form = await screen.findByTestId('suite-launch')
    fireEvent.click(within(form).getByTestId('suite-launch-arm-flash'))
    fireEvent.change(within(form).getByTestId('suite-launch-workflow'), {
      target: { value: 'fix' }
    })
    fireEvent.click(within(form).getByTestId('suite-launch-go'))
    await waitFor(() =>
      expect(suites.launch).toHaveBeenCalledWith('core', 2, {
        workflow: 'fix',
        trials: 1,
        judge: null,
        arms: { flash: 'flash' }
      })
    )
    expect(await screen.findByTestId('suite-launch-warning')).toHaveTextContent('Renamed')
  })

  it('shows a refused launch and does not open anything', async () => {
    suites.launch.mockRejectedValueOnce(
      new ApiError('another repository', { code: 'conflict', status: 409 })
    )
    const onLaunched = open()
    await openVersion()
    const form = await screen.findByTestId('suite-launch')
    fireEvent.click(within(form).getByTestId('suite-launch-arm-flash'))
    fireEvent.click(within(form).getByTestId('suite-launch-go'))
    expect(await screen.findByTestId('suite-error')).toHaveTextContent('another repository')
    expect(onLaunched).not.toHaveBeenCalled()
  })

  it('says why runs cannot be launched without the software factory', async () => {
    benches.catalog.mockRejectedValue(
      new ApiError('not connected', { code: 'updraft_unavailable', status: 400 })
    )
    open()
    await openVersion()
    expect(await screen.findByTestId('suite-launch-unavailable')).toHaveTextContent('not connected')
  })
})

describe('useSuiteStore', () => {
  it('launches nothing with no version open, and close forgets the version', async () => {
    expect(await useSuiteStore.getState().launch({ workflow: 'build', arms: {} })).toBeNull()
    expect(suites.launch).not.toHaveBeenCalled()
    await useSuiteStore.getState().open('core', 'latest')
    expect(useSuiteStore.getState().version?.revision).toBe(2)
    useSuiteStore.getState().close()
    expect(useSuiteStore.getState().version).toBeNull()
    expect(useSuiteStore.getState().runs).toEqual([])
  })
})
