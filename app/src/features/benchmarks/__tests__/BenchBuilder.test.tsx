/** Building a benchmark in the app: the forms send what Updraft's catalog allows. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { BenchmarkCatalog, StoredBench } from '../../../api'

const benches = {
  catalog: vi.fn(),
  get: vi.fn(),
  create: vi.fn(),
  addTeam: vi.fn(),
  addTask: vi.fn(),
  dispatch: vi.fn(),
  preflight: vi.fn()
}
const benchmarks = { list: vi.fn(), get: vi.fn() }

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return { ...actual, api: { ...actual.api, benches, benchmarks } }
})

const { ApiError } = await import('../../../api')
const { preflight } = await import('./fixtures')
const { BenchEditor, NewBenchForm, parseTags, parseTeams, refusalText, slug, usd } =
  await import('../BenchBuilder')
const { useBenchmarkStore } = await import('../../../stores')

function catalog(overrides: Partial<BenchmarkCatalog> = {}): BenchmarkCatalog {
  return {
    repository: 'acme/sandbox',
    private: true,
    workflows: [
      {
        id: 'build',
        builders: [
          { name: 'flash', adapter: 'vibe', model: 'mistral-5-0-flash', effort: 'high' },
          { name: 'sonnet', adapter: 'claude', model: 'claude-sonnet-4-5' }
        ],
        actors: ['allen']
      }
    ],
    issues: [
      { number: 41, title: 'Okra upload' },
      { number: 42, title: 'Lineage export' }
    ],
    issuesTruncated: false,
    ...overrides
  }
}

function stored(overrides: Partial<StoredBench> = {}): StoredBench {
  return {
    benchmark_id: 'pilot',
    repository: 'acme/sandbox',
    workflow: 'build',
    actor: 'allen',
    trials: 1,
    teams: [],
    tasks: [],
    created_at: 'c',
    updated_at: 'u',
    version: 0,
    progress: { dispatched: 0, refused: 0, unsent: 0 },
    ...overrides
  }
}

beforeEach(() => {
  for (const mock of [...Object.values(benches), ...Object.values(benchmarks)]) mock.mockReset()
  benches.catalog.mockResolvedValue(catalog())
  benchmarks.list.mockResolvedValue({
    items: [],
    window: { since: 's', until: 'u' },
    truncated: false
  })
  benchmarks.get.mockReturnValue(new Promise(() => {}))
  useBenchmarkStore.getState().clear()
  // The editor appends to the benchmark open in the store.
  useBenchmarkStore.setState({ benchmarkId: 'pilot' })
})

describe('helpers', () => {
  it('makes ids Updraft accepts from free text', () => {
    expect(slug('Flash (low)')).toBe('flash-low')
    expect(slug('  Okra pilot! ')).toBe('okra-pilot')
    expect(slug('--x--')).toBe('x')
    expect(slug('a'.repeat(80))).toHaveLength(64)
    expect(slug('')).toBe('')
  })

  it('reads tags separated by commas or spaces, once each', () => {
    expect(parseTags('Payments, long context,ui ui')).toEqual(['payments', 'long', 'context', 'ui'])
    expect(parseTags('  ')).toEqual([])
  })

  it('reads team ids as typed, once each, and refuses one that is not an id', () => {
    expect(parseTeams('Claude-Opus, codex codex')).toEqual(['Claude-Opus', 'codex'])
    expect(parseTeams('  ')).toEqual([])
    expect(parseTeams('ok, not/ok')).toBeNull()
  })

  it('says what a refusal means, and passes on one it does not know', () => {
    expect(refusalText('issue_needs_team_run_label', 409)).toContain('not labeled updraft:team-run')
    expect(refusalText('invalid_team', 400)).toBe('Updraft cannot run this team in this workflow')
    expect(refusalText('invalid_team', 400, 'its only agent is the only reviewer')).toBe(
      'Updraft cannot run this team in this workflow: its only agent is the only reviewer'
    )
    expect(refusalText('something_new', 418)).toBe('something_new (418)')
    expect(refusalText(null, null)).toBe('refused')
  })
})

describe('NewBenchForm', () => {
  it('creates a bench on the catalog’s workflow, with the name as its benchmark id', async () => {
    benches.create.mockResolvedValueOnce(stored({ benchmark_id: 'okra-pilot' }))
    const onCreated = vi.fn()
    render(<NewBenchForm onCreated={onCreated} onCancel={vi.fn()} />)

    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'Okra pilot' } })
    expect(screen.getByText('Benchmark id: okra-pilot')).toBeInTheDocument()
    // The only login allowed is picked for the reader.
    expect(screen.getByLabelText('Dispatch as')).toHaveValue('allen')
    fireEvent.change(screen.getByLabelText('Trials per task'), { target: { value: '3' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create' }))

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith('okra-pilot'))
    expect(benches.create).toHaveBeenCalledWith({
      benchmark_id: 'okra-pilot',
      repository: 'acme/sandbox',
      workflow: 'build',
      actor: 'allen',
      trials: 3
    })
  })

  it('creates on another workflow when one is picked', async () => {
    const two = catalog()
    two.workflows!.push({ ...two.workflows![0], id: 'fix' })
    benches.catalog.mockResolvedValue(two)
    benches.create.mockResolvedValueOnce(stored())
    render(<NewBenchForm onCreated={vi.fn()} onCancel={vi.fn()} />)
    fireEvent.change(await screen.findByLabelText('Workflow'), { target: { value: 'fix' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create' }))
    await waitFor(() => expect(benches.create).toHaveBeenCalled())
    expect(benches.create.mock.calls[0][0].workflow).toBe('fix')
  })

  it('sends no benchmark id when none is given, and shows a refusal', async () => {
    benches.create.mockRejectedValueOnce(new ApiError('taken', { code: 'conflict', status: 409 }))
    const onCreated = vi.fn()
    render(<NewBenchForm onCreated={onCreated} onCancel={vi.fn()} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Create' }))

    expect(await screen.findByTestId('bench-edit-error')).toHaveTextContent('taken')
    expect(benches.create).toHaveBeenCalledWith({
      repository: 'acme/sandbox',
      workflow: 'build',
      actor: 'allen',
      trials: 1
    })
    expect(onCreated).not.toHaveBeenCalled()
  })

  it('asks which login dispatches when the workflow allows several', async () => {
    const two = catalog()
    two.workflows![0].actors = ['allen', 'mallory']
    benches.catalog.mockResolvedValue(two)
    benches.create.mockResolvedValueOnce(stored())
    render(<NewBenchForm onCreated={vi.fn()} onCancel={vi.fn()} />)

    const create = await screen.findByRole('button', { name: 'Create' })
    expect(create).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Dispatch as'), { target: { value: 'mallory' } })
    fireEvent.click(create)
    await waitFor(() => expect(benches.create).toHaveBeenCalled())
    expect(benches.create.mock.calls[0][0].actor).toBe('mallory')
  })

  it('says when this stack cannot build benchmarks', async () => {
    benches.catalog.mockRejectedValue(
      new ApiError('no', { code: 'updraft_unavailable', status: 400 })
    )
    render(<NewBenchForm onCreated={vi.fn()} onCancel={vi.fn()} />)
    expect(await screen.findByTestId('catalog-error')).toHaveTextContent('not connected')
    expect(screen.queryByRole('button', { name: 'Create' })).not.toBeInTheDocument()
  })

  it('asks which repository when Updraft has several, then creates the bench in it', async () => {
    benches.catalog.mockImplementation(async (repository?: string) =>
      repository
        ? {
            ...catalog({ repository }),
            repositories: [{ repository: 'acme/a' }, { repository: 'acme/b' }]
          }
        : { repositories: [{ repository: 'acme/a' }, { repository: 'acme/b' }] }
    )
    benches.create.mockResolvedValue(stored({ repository: 'acme/b' }))
    render(<NewBenchForm onCreated={vi.fn()} onCancel={vi.fn()} />)
    const picker = await screen.findByTestId('new-bench-repository')
    expect(screen.queryByTestId('new-bench-create')).not.toBeInTheDocument()
    fireEvent.change(picker, { target: { value: 'acme/b' } })
    await waitFor(() => expect(benches.catalog).toHaveBeenLastCalledWith('acme/b'))
    fireEvent.click(await screen.findByTestId('new-bench-create'))
    await waitFor(() =>
      expect(benches.create).toHaveBeenCalledWith(expect.objectContaining({ repository: 'acme/b' }))
    )
  })

  it('reads the catalog of the benchmark’s own repository to offer its issues', async () => {
    useBenchmarkStore.setState({ catalog: catalog({ repository: 'acme/other' }) })
    render(<BenchEditor bench={stored()} />)
    await waitFor(() => expect(benches.catalog).toHaveBeenCalledWith('acme/sandbox'))
  })

  it('says when the catalog cannot be read for another reason', async () => {
    benches.catalog.mockRejectedValue(new ApiError('timeout', { code: 'updraft_error' }))
    render(<NewBenchForm onCreated={vi.fn()} onCancel={vi.fn()} />)
    expect(await screen.findByTestId('catalog-error')).toHaveTextContent('timeout')
  })

  it('says when no workflow can be benchmarked', async () => {
    benches.catalog.mockResolvedValue(catalog({ workflows: [] }))
    render(<NewBenchForm onCreated={vi.fn()} onCancel={vi.fn()} />)
    expect(await screen.findByText(/has no workflow triggered/)).toBeInTheDocument()
  })

  it('cancels', async () => {
    const onCancel = vi.fn()
    render(<NewBenchForm onCreated={vi.fn()} onCancel={onCancel} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }))
    expect(onCancel).toHaveBeenCalled()
  })
})

describe('BenchEditor', () => {
  it('adds nothing to a benchmark launched from a suite version', async () => {
    render(
      <BenchEditor
        bench={stored({
          teams: ['flash'],
          tasks: [{ id: 'issue-41', issue: 41, tags: [] }],
          suite: { suite_id: 'core', revision: 2, hash: 'sha256:s' }
        })}
      />
    )
    expect(await screen.findByTestId('bench-frozen')).toHaveTextContent(
      'Launched from suite core@2'
    )
    await waitFor(() => expect(benches.catalog).toHaveBeenCalled())
    expect(screen.queryByTestId('add-team')).toBeNull()
    expect(screen.queryByLabelText('Issue')).toBeNull()
  })

  it('adds a team by the id typed, and refuses one that is not an id', async () => {
    benches.addTeam.mockResolvedValue(stored({ teams: ['Claude-Opus'] }))
    render(<BenchEditor bench={stored()} />)

    const add = await screen.findByTestId('add-team')
    expect(add).toBeDisabled()
    expect(screen.getByTestId('bench-editor')).toHaveTextContent(
      'It needs at least one enabled agent'
    )
    fireEvent.change(screen.getByLabelText('Team'), { target: { value: 'not a team' } })
    expect(add).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Team'), { target: { value: ' Claude-Opus ' } })
    fireEvent.click(add)
    await waitFor(() =>
      expect(benches.addTeam).toHaveBeenCalledWith('pilot', { name: 'Claude-Opus' })
    )
  })

  it('adds a task with its tags, offering only issues not yet used', async () => {
    benches.addTask.mockResolvedValue(stored())
    render(<BenchEditor bench={stored({ tasks: [{ id: 'issue-41', issue: 41, tags: [] }] })} />)

    const issue = await screen.findByLabelText('Issue')
    expect(
      within(issue)
        .getAllByRole('option')
        .map(o => o.textContent)
    ).toEqual(['#42 Lineage export'])
    fireEvent.change(screen.getByLabelText('Tags'), { target: { value: 'UI, payments' } })
    fireEvent.click(screen.getByTestId('add-task'))
    await waitFor(() =>
      expect(benches.addTask).toHaveBeenCalledWith('pilot', {
        id: 'issue-42',
        issue: 42,
        tags: ['ui', 'payments']
      })
    )
  })

  it('adds a task under the id given', async () => {
    benches.addTask.mockResolvedValue(stored())
    render(<BenchEditor bench={stored()} />)
    fireEvent.change(await screen.findByLabelText('Task id'), { target: { value: 'Okra Upload' } })
    fireEvent.click(screen.getByTestId('add-task'))
    await waitFor(() =>
      expect(benches.addTask).toHaveBeenCalledWith('pilot', {
        id: 'okra-upload',
        issue: 41,
        tags: []
      })
    )
  })

  it('says when every labeled issue is already a task', async () => {
    benches.catalog.mockResolvedValue(catalog({ issues: [{ number: 41, title: 'x' }] }))
    render(<BenchEditor bench={stored({ tasks: [{ id: 'a', issue: 41, tags: [] }] })} />)
    expect(await screen.findByText(/already a task/)).toBeInTheDocument()
  })

  it('lists its teams, its tasks and who dispatches it', async () => {
    render(
      <BenchEditor
        bench={stored({
          teams: ['flash', 'opus'],
          tasks: [{ id: 'okra', issue: 41, tags: ['ui'] }]
        })}
      />
    )
    const teams = await screen.findByTestId('bench-teams')
    expect(teams).toHaveTextContent('flash')
    expect(teams).toHaveTextContent('opus')
    expect(screen.getByTestId('bench-editor')).toHaveTextContent('dispatched as allen')
    expect(screen.getByTestId('bench-tasks')).toHaveTextContent('okra — #41 · ui')
  })

  it('runs only once there are teams and tasks, then shows what was refused', async () => {
    const { rerender } = render(<BenchEditor bench={stored()} />)
    expect(await screen.findByTestId('bench-run')).toBeDisabled()
    expect(screen.getByText(/Add at least one team and one task/)).toBeInTheDocument()

    benches.dispatch.mockResolvedValueOnce({
      benchmark_id: 'pilot',
      sent: [],
      refused: [
        {
          task_id: 'okra',
          team: 'flash',
          trial: null,
          status: 409,
          disposition: 'issue_needs_team_run_label'
        }
      ],
      remaining: 0,
      total: 2
    })
    benches.get.mockResolvedValue(stored())
    const ready = stored({
      teams: ['flash'],
      tasks: [{ id: 'okra', issue: 41, tags: [] }],
      progress: { dispatched: 1, refused: 1, unsent: 1 }
    })
    rerender(<BenchEditor bench={ready} />)
    expect(screen.getByTestId('bench-progress')).toHaveTextContent(
      '1 dispatched · 1 refused · 1 not sent yet'
    )
    const run = screen.getByTestId('bench-run')
    expect(run).toHaveTextContent('Run 2 new jobs')
    benches.preflight.mockResolvedValueOnce(preflight())
    fireEvent.click(run)
    // The preflight first: nothing is sent until Dispatch is pressed.
    fireEvent.click(await screen.findByTestId('preflight-dispatch'))

    expect(await screen.findByTestId('bench-refused')).toHaveTextContent(
      'okra × flash: the issue is closed or not labeled'
    )
    expect(benches.dispatch).toHaveBeenCalledWith('pilot', expect.any(String))
    expect(screen.queryByTestId('bench-preflight')).not.toBeInTheDocument()

    rerender(
      <BenchEditor bench={{ ...ready, progress: { dispatched: 2, refused: 0, unsent: 0 } }} />
    )
    expect(screen.getByTestId('bench-run')).toHaveTextContent('Nothing new to run')
    expect(screen.getByTestId('bench-run')).toBeDisabled()
  })

  describe('the preflight', () => {
    const ready = () =>
      stored({
        teams: ['flash'],
        tasks: [{ id: 'okra', issue: 41, tags: [] }],
        progress: { dispatched: 0, refused: 0, unsent: 2 }
      })

    async function open(answer = preflight()) {
      benches.preflight.mockResolvedValueOnce(answer)
      render(<BenchEditor bench={ready()} />)
      fireEvent.click(await screen.findByTestId('bench-run'))
      return screen.findByTestId('bench-preflight')
    }

    it('shows the cells and estimates before anything is sent', async () => {
      const panel = await open()
      expect(within(panel).getByTestId('preflight-summary')).toHaveTextContent(
        '2 of 2 jobs to send · 2 tasks × 1 team'
      )
      const row = within(panel).getByTestId('preflight-team-flash')
      expect(row).toHaveTextContent('flash')
      expect(row).toHaveTextContent('$3.00 ($2.00–$4.00)')
      expect(row).toHaveTextContent('4 of 5 costed jobs')
      expect(row).toHaveTextContent('10 min / 15 min')
      expect(within(panel).getByTestId('preflight-total')).toHaveTextContent(
        'Estimated total: $3.00 (95%: $2.00–$4.00) · from the last 90 days of stored jobs'
      )
      expect(within(panel).queryByTestId('preflight-notes')).toBeNull()
      expect(screen.getByTestId('bench-run')).toBeDisabled()
      expect(benches.dispatch).not.toHaveBeenCalled()
    })

    it('shows what it found but does not hold the dispatch back', async () => {
      benches.dispatch.mockResolvedValue({
        benchmark_id: 'pilot',
        sent: [],
        refused: [],
        remaining: 0,
        total: 2
      })
      benches.get.mockResolvedValue(ready())
      const base = preflight()
      const panel = await open(
        preflight({
          ready: false,
          blockers: [
            { code: 'actor_not_allowed', message: 'allen may not dispatch', subjects: [] }
          ],
          warnings: [{ code: 'small_sample', message: '2 task(s): too few', subjects: [] }],
          sample: { tasks: 2, teams: 1, trials: 3, trials_per_team: 6 },
          cells: { ...base.cells, dispatched: 1, total: 2, to_send: 1 },
          estimates: {
            ...base.estimates,
            total: { cost_usd: null, known_cost_usd: 0, unknown_teams: ['flash'], interval: null },
            per_team: {
              flash: {
                ...base.estimates.per_team.flash,
                cost_usd: null,
                interval: null,
                duration_ms_p50: null,
                duration_ms_p90: null
              }
            }
          }
        })
      )
      expect(panel).toHaveTextContent('1 of 2 jobs to send (1 already dispatched)')
      expect(panel).toHaveTextContent('× 3 trials')
      const notes = within(panel).getByTestId('preflight-notes')
      expect(notes).toHaveTextContent('allen may not dispatch')
      expect(notes).toHaveTextContent('too few')
      expect(within(panel).getByTestId('preflight-team-flash')).toHaveTextContent('– / –')
      expect(within(panel).getByTestId('preflight-total')).toHaveTextContent(
        'Total not known: $0.00 estimated, no cost history for flash'
      )
      fireEvent.click(within(panel).getByTestId('preflight-dispatch'))
      await waitFor(() =>
        expect(benches.dispatch).toHaveBeenCalledWith('pilot', expect.any(String))
      )
    })

    it('can be cancelled without sending anything', async () => {
      const panel = await open(preflight({ cells: { ...preflight().cells, to_send: 1, total: 1 } }))
      expect(within(panel).getByTestId('preflight-dispatch')).toHaveTextContent('Dispatch 1 job')
      fireEvent.click(within(panel).getByTestId('preflight-cancel'))
      expect(screen.queryByTestId('bench-preflight')).not.toBeInTheDocument()
      expect(benches.dispatch).not.toHaveBeenCalled()
    })

    it('formats costs, and unknown ones as unknown', () => {
      expect(usd(1.5)).toBe('$1.50')
      expect(usd(null)).toBe('unknown')
    })
  })

  it('says when a dispatch stopped before trying every job', async () => {
    useBenchmarkStore.setState({ unfinished: 1 })
    const { rerender } = render(<BenchEditor bench={stored()} />)
    expect(await screen.findByTestId('bench-unfinished')).toHaveTextContent(
      'Stopped with 1 job still to try'
    )
    useBenchmarkStore.setState({ unfinished: 7 })
    rerender(<BenchEditor bench={stored()} />)
    expect(screen.getByTestId('bench-unfinished')).toHaveTextContent('7 jobs')
    useBenchmarkStore.setState({ unfinished: 0 })
    rerender(<BenchEditor bench={stored()} />)
    expect(screen.queryByTestId('bench-unfinished')).not.toBeInTheDocument()
  })

  it('says why jobs were not sent, once per reason', async () => {
    const message = 'off: no enabled agent in Updraft (disabled: a)'
    const cell = { team: 'off', trial: 1, reasons: [{ code: 'team_no_enabled_agent', message }] }
    benches.dispatch.mockResolvedValue({
      benchmark_id: 'pilot',
      sent: [],
      refused: [],
      remaining: 0,
      held: 0,
      total: 2,
      blocked: [
        { ...cell, task_id: 't1' },
        { ...cell, task_id: 't2' }
      ]
    })
    benches.get.mockResolvedValue(stored())
    render(<BenchEditor bench={stored()} />)
    void useBenchmarkStore.getState().dispatch()
    const blocked = await screen.findByTestId('bench-blocked')
    expect(blocked).toHaveTextContent('2 jobs were not sent:')
    expect(within(blocked).getAllByRole('listitem')).toHaveLength(1)
    expect(blocked).toHaveTextContent(message)
  })

  it('shows at most ten refusals and counts the rest', async () => {
    useBenchmarkStore.setState({
      refused: Array.from({ length: 12 }, (_, i) => ({
        task_id: `t${i}`,
        team: 'a',
        trial: null,
        status: 409,
        disposition: 'x'
      }))
    })
    render(<BenchEditor bench={stored()} />)
    const refused = await screen.findByTestId('bench-refused')
    expect(within(refused).getAllByRole('listitem')).toHaveLength(10)
    expect(refused).toHaveTextContent('…and 2 more.')
  })
})
