/** Building a benchmark in the app: the forms send what Updraft's catalog allows. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { BenchmarkCatalog, BenchValidation, StoredBench } from '../../../api'

const benches = {
  catalog: vi.fn(),
  get: vi.fn(),
  create: vi.fn(),
  addArm: vi.fn(),
  addCase: vi.fn(),
  dispatch: vi.fn(),
  preflight: vi.fn(),
  validateCase: vi.fn(),
  refreshValidation: vi.fn()
}
const benchmarks = { list: vi.fn(), get: vi.fn() }

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return { ...actual, api: { ...actual.api, benches, benchmarks } }
})

const { ApiError } = await import('../../../api')
const { preflight } = await import('./fixtures')
const {
  BenchEditor,
  NewBenchForm,
  agentLabel,
  parseTags,
  refusalText,
  slug,
  usd,
  validationText,
  VALIDATION_POLL_MS,
  DEFAULT_HIDDEN_COMMAND,
  DEFAULT_HIDDEN_PATHS
} = await import('../BenchBuilder')
const { useBenchmarkStore } = await import('../../../stores')

function catalog(overrides: Partial<BenchmarkCatalog> = {}): BenchmarkCatalog {
  return {
    repository: 'acme/sandbox',
    private: true,
    configVersion: 12,
    workflows: [
      {
        id: 'build',
        builders: [
          { name: 'flash', adapter: 'vibe', model: 'mistral-5-0-flash', effort: 'high' },
          { name: 'sonnet', adapter: 'claude', model: 'claude-sonnet-4-5' }
        ],
        judges: [{ name: 'judge', adapter: 'codex', model: 'gpt-5-codex' }],
        actors: ['allen']
      }
    ],
    issues: [
      { number: 41, title: 'Okra upload' },
      { number: 42, title: 'Lineage export' }
    ],
    issuesTruncated: false,
    hiddenRefs: [{ ref: 'refs/updraft/hidden/okra', sha: 'b'.repeat(40) }],
    hiddenRefsTruncated: false,
    ...overrides
  }
}

function stored(overrides: Partial<StoredBench> = {}): StoredBench {
  return {
    run_id: 'pilot',
    repository: 'acme/sandbox',
    workflow: 'build',
    actor: 'allen',
    config_version: 12,
    trials: 1,
    judge: 'judge',
    arms: {},
    cases: [],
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
  // The editor appends to the run open in the store.
  useBenchmarkStore.setState({ runId: 'pilot' })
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

  it('names an agent by name, model and effort', () => {
    expect(agentLabel({ name: 'flash', adapter: 'vibe', model: 'm', effort: 'low' })).toBe(
      'flash · m · low effort'
    )
    expect(agentLabel({ name: 'x', adapter: 'claude', model: 'm' })).toBe('x · m')
  })

  it('says what a refusal means, and passes on one it does not know', () => {
    expect(refusalText('issue_needs_benchmark_label', 409)).toContain(
      'not labeled updraft:benchmark'
    )
    expect(refusalText('something_new', 418)).toBe('something_new (418)')
    expect(refusalText(null, null)).toBe('refused')
  })
})

describe('NewBenchForm', () => {
  it('creates a bench on the catalog’s workflow, with the name as its run id', async () => {
    benches.create.mockResolvedValueOnce(stored({ run_id: 'okra-pilot' }))
    const onCreated = vi.fn()
    render(<NewBenchForm onCreated={onCreated} onCancel={vi.fn()} />)

    await screen.findByText(/config version 12/)
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Okra pilot' } })
    expect(screen.getByText('Run id: okra-pilot')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Judge'), { target: { value: 'judge' } })
    fireEvent.change(screen.getByLabelText('Trials per case'), { target: { value: '3' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create' }))

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith('okra-pilot'))
    expect(benches.create).toHaveBeenCalledWith({
      run_id: 'okra-pilot',
      workflow: 'build',
      actor: 'allen',
      trials: 3,
      judge: 'judge'
    })
  })

  it('creates on another workflow when one is picked', async () => {
    const two = catalog()
    two.workflows.push({ ...two.workflows[0], id: 'fix' })
    benches.catalog.mockResolvedValue(two)
    benches.create.mockResolvedValueOnce(stored())
    render(<NewBenchForm onCreated={vi.fn()} onCancel={vi.fn()} />)
    fireEvent.change(await screen.findByLabelText('Workflow'), { target: { value: 'fix' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create' }))
    await waitFor(() => expect(benches.create).toHaveBeenCalled())
    expect(benches.create.mock.calls[0][0].workflow).toBe('fix')
  })

  it('sends no run id or judge when none is given, and shows a refusal', async () => {
    benches.create.mockRejectedValueOnce(new ApiError('taken', { code: 'conflict', status: 409 }))
    const onCreated = vi.fn()
    render(<NewBenchForm onCreated={onCreated} onCancel={vi.fn()} />)
    await screen.findByText(/config version 12/)
    fireEvent.click(screen.getByRole('button', { name: 'Create' }))

    expect(await screen.findByTestId('bench-edit-error')).toHaveTextContent('taken')
    expect(benches.create).toHaveBeenCalledWith({
      workflow: 'build',
      actor: 'allen',
      trials: 1,
      judge: null
    })
    expect(onCreated).not.toHaveBeenCalled()
  })

  it('asks which login dispatches when the workflow allows several', async () => {
    const two = catalog()
    two.workflows[0].actors = ['allen', 'mallory']
    benches.catalog.mockResolvedValue(two)
    benches.create.mockResolvedValueOnce(stored())
    render(<NewBenchForm onCreated={vi.fn()} onCancel={vi.fn()} />)

    fireEvent.change(await screen.findByLabelText('Dispatch as'), { target: { value: 'mallory' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create' }))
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
  it('says nothing of drift for a launched run whose every task was verified', async () => {
    render(
      <BenchEditor
        bench={stored({
          suite: { suite_id: 'core', revision: 1, hash: 'sha256:s' },
          task_unverified: {}
        })}
      />
    )
    const notice = await screen.findByTestId('bench-frozen')
    expect(notice).toHaveTextContent('Launched from suite core@1')
    expect(notice).not.toHaveTextContent('unverified')
    expect(notice).not.toHaveTextContent('changed since capture')
  })

  it('adds nothing to a run launched from a suite version: its plan is frozen', async () => {
    render(
      <BenchEditor
        bench={stored({
          arms: { flash: 'flash' },
          cases: [{ id: 'issue-41', issue: 41, hidden_tests: null, tags: [] }],
          suite: { suite_id: 'core', revision: 2, hash: 'sha256:s' },
          manifest: {
            format: 'nimbus.experiment/v1',
            run_id: 'pilot',
            suite: { suite_id: 'core', revision: 2, hash: 'sha256:s' },
            workflow: 'build',
            config_version: 12,
            rubric_version: 1,
            judge: null,
            arms: { flash: { name: 'flash' } },
            plan: { cases: ['issue-41'], arms: ['flash'], trials: 1, cells: 1 },
            hash: `sha256:${'9'.repeat(64)}`
          },
          issue_drift: [
            {
              case: 'issue-41',
              issue: 41,
              captured_title: 'Okra upload',
              title: 'Okra upload v2',
              body_changed: false,
              fingerprint: 'sha256:n'
            }
          ],
          task_unverified: { 'issue-41': 'body not shown', 'issue-2': 'not listed' }
        })}
      />
    )
    expect(await screen.findByTestId('bench-frozen')).toHaveTextContent(
      'Launched from suite core@2 with manifest 999999999999'
    )
    expect(screen.getByTestId('bench-frozen')).toHaveTextContent(
      'changed since capture (issue-41), so it compares with no other run'
    )
    expect(screen.getByTestId('bench-frozen')).toHaveTextContent(
      'Task text unverified for 2 case(s) (issue-2, issue-41): descriptive only.'
    )
    await waitFor(() => expect(benches.catalog).toHaveBeenCalled())
    expect(screen.queryByTestId('add-arm')).toBeNull()
    expect(screen.queryByLabelText('Issue')).toBeNull()
  })

  it('adds an arm named after its agent and effort unless given a name', async () => {
    benches.addArm.mockResolvedValue(stored({ arms: { 'flash-high': 'flash' } }))
    render(<BenchEditor bench={stored()} />)

    fireEvent.click(await screen.findByTestId('add-arm'))
    await waitFor(() =>
      expect(benches.addArm).toHaveBeenCalledWith('pilot', { name: 'flash-high', agent: 'flash' })
    )
    fireEvent.change(screen.getByLabelText('Agent'), { target: { value: 'sonnet' } })
    fireEvent.change(screen.getByLabelText('Arm name'), { target: { value: 'Baseline' } })
    fireEvent.click(screen.getByTestId('add-arm'))
    await waitFor(() =>
      expect(benches.addArm).toHaveBeenLastCalledWith('pilot', {
        name: 'baseline',
        agent: 'sonnet'
      })
    )
  })

  it('adds a case with its hidden tests and tags, offering only issues not yet used', async () => {
    benches.addCase.mockResolvedValue(stored())
    const bench = stored({
      cases: [{ id: 'issue-41', issue: 41, hidden_tests: null, tags: [] }]
    })
    render(<BenchEditor bench={bench} />)

    const issue = await screen.findByLabelText('Issue')
    expect(
      within(issue)
        .getAllByRole('option')
        .map(o => o.textContent)
    ).toEqual(['#42 Lineage export'])
    expect(screen.getByLabelText('Expected tests')).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Hidden tests'), {
      target: { value: 'refs/updraft/hidden/okra' }
    })
    expect(screen.getByLabelText('Test paths')).toHaveValue(DEFAULT_HIDDEN_PATHS)
    expect(screen.getByLabelText('Test command')).toHaveValue(DEFAULT_HIDDEN_COMMAND)
    fireEvent.change(screen.getByLabelText('Test paths'), {
      target: { value: 'tests/a/, tests/b/' }
    })
    fireEvent.change(screen.getByLabelText('Expected tests'), { target: { value: '8' } })
    fireEvent.change(screen.getByLabelText('Tags'), { target: { value: 'Uploads, ui' } })
    fireEvent.click(screen.getByTestId('add-case'))

    await waitFor(() =>
      expect(benches.addCase).toHaveBeenCalledWith('pilot', {
        id: 'issue-42',
        issue: 42,
        hidden_tests: {
          ref: 'refs/updraft/hidden/okra',
          paths: ['tests/a/', 'tests/b/'],
          command: DEFAULT_HIDDEN_COMMAND,
          expectedTotal: 8
        },
        tags: ['uploads', 'ui']
      })
    )
    // The form is cleared for the next case.
    await waitFor(() => expect(screen.getByLabelText('Hidden tests')).toHaveValue(''))
    expect(screen.getByLabelText('Tags')).toHaveValue('')
  })

  it('adds the issue picked, with the test command given', async () => {
    benches.addCase.mockResolvedValue(stored())
    render(<BenchEditor bench={stored()} />)
    fireEvent.change(await screen.findByLabelText('Issue'), { target: { value: '42' } })
    fireEvent.change(screen.getByLabelText('Hidden tests'), {
      target: { value: 'refs/updraft/hidden/okra' }
    })
    fireEvent.change(screen.getByLabelText('Test command'), { target: { value: 'npm test' } })
    fireEvent.click(screen.getByTestId('add-case'))
    await waitFor(() => expect(benches.addCase).toHaveBeenCalled())
    const [, spec] = benches.addCase.mock.calls[0]
    expect(spec).toMatchObject({ id: 'issue-42', issue: 42, hidden_tests: { command: 'npm test' } })
  })

  it('adds a case with no hidden tests under the id given', async () => {
    benches.addCase.mockResolvedValue(stored())
    render(<BenchEditor bench={stored()} />)
    fireEvent.change(await screen.findByLabelText('Case id'), { target: { value: 'Okra Upload' } })
    fireEvent.click(screen.getByTestId('add-case'))
    await waitFor(() =>
      expect(benches.addCase).toHaveBeenCalledWith('pilot', {
        id: 'okra-upload',
        issue: 41,
        hidden_tests: null,
        tags: []
      })
    )
  })

  it('says when every labeled issue is already a case, and warns of a public repository', async () => {
    benches.catalog.mockResolvedValue(catalog({ issues: [{ number: 41, title: 'x' }] }))
    render(
      <BenchEditor
        bench={stored({ cases: [{ id: 'a', issue: 41, hidden_tests: null, tags: [] }] })}
      />
    )
    expect(await screen.findByText(/already a case/)).toBeInTheDocument()

    useBenchmarkStore.setState({ catalog: catalog({ private: false }) })
    expect(await screen.findByText(/repository is public/)).toBeInTheDocument()
  })

  it('lists its arms and cases with what grades them', async () => {
    render(
      <BenchEditor
        bench={stored({
          arms: { 'flash-high': 'flash', old: 'retired' },
          cases: [
            {
              id: 'okra',
              issue: 41,
              hidden_tests: {
                ref: 'refs/updraft/hidden/okra',
                sha: 'b'.repeat(40),
                paths: ['tests/'],
                command: 'x',
                expectedTotal: 8
              },
              tags: ['ui']
            }
          ]
        })}
      />
    )
    const arms = await screen.findByTestId('bench-arms')
    await waitFor(() => expect(arms).toHaveTextContent('flash · mistral-5-0-flash · high effort'))
    expect(arms).toHaveTextContent('old — retired')
    expect(screen.getByTestId('bench-cases')).toHaveTextContent('#41 · okra (8 tests) · ui')
  })

  it('runs only once there are arms and cases, then shows what was refused', async () => {
    const { rerender } = render(<BenchEditor bench={stored()} />)
    expect(await screen.findByTestId('bench-run')).toBeDisabled()
    expect(screen.getByText(/Add at least one arm and one case/)).toBeInTheDocument()

    benches.dispatch.mockResolvedValueOnce({
      run_id: 'pilot',
      sent: [],
      refused: [
        {
          case_id: 'okra',
          arm: 'flash',
          trial: null,
          status: 409,
          disposition: 'issue_needs_benchmark_label'
        }
      ],
      remaining: 0,
      total: 2
    })
    benches.get.mockResolvedValue(stored())
    const ready = stored({
      arms: { flash: 'flash' },
      cases: [{ id: 'okra', issue: 41, hidden_tests: null, tags: [] }],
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
    // The preflight first: nothing is sent until it is confirmed.
    fireEvent.click(await screen.findByTestId('preflight-dispatch'))

    expect(await screen.findByTestId('bench-refused')).toHaveTextContent(
      'okra × flash: the issue is closed or not labeled'
    )
    expect(benches.dispatch).toHaveBeenCalledWith('pilot', expect.any(String), {
      plan: 'plan-1',
      acknowledge: null
    })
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
        arms: { flash: 'flash' },
        cases: [{ id: 'okra', issue: 41, hidden_tests: null, tags: [] }],
        progress: { dispatched: 0, refused: 0, unsent: 2 }
      })

    async function open(answer = preflight()) {
      benches.preflight.mockResolvedValueOnce(answer)
      render(<BenchEditor bench={ready()} />)
      fireEvent.click(await screen.findByTestId('bench-run'))
      return screen.findByTestId('bench-preflight')
    }

    it('shows the cells, validation, config and estimates before anything is sent', async () => {
      const panel = await open()
      expect(within(panel).getByTestId('preflight-summary')).toHaveTextContent(
        '2 of 2 jobs to send · 2 cases × 1 arm'
      )
      expect(panel).toHaveTextContent('Validation: 1 of 1 cases with hidden tests valid')
      expect(panel).toHaveTextContent('Config: pinned 12, Updraft on 12 · judge available')
      const row = within(panel).getByTestId('preflight-arm-flash')
      expect(row).toHaveTextContent('flash available')
      expect(row).toHaveTextContent('$3.00 ($2.00–$4.00)')
      expect(row).toHaveTextContent('4 of 5 costed jobs')
      expect(row).toHaveTextContent('10 min / 15 min')
      expect(within(panel).getByTestId('preflight-total')).toHaveTextContent(
        'Estimated total: $3.00 (95%: $2.00–$4.00) · from the last 90 days of stored jobs'
      )
      expect(screen.getByTestId('bench-run')).toBeDisabled()
      expect(benches.dispatch).not.toHaveBeenCalled()
    })

    it('needs its warnings confirmed and sends their acknowledgement', async () => {
      benches.dispatch.mockResolvedValue({
        run_id: 'pilot',
        sent: [],
        refused: [],
        remaining: 0,
        total: 2
      })
      benches.get.mockResolvedValue(ready())
      const panel = await open(
        preflight({
          warnings: [{ code: 'small_sample', message: '2 case(s): too few', subjects: [] }],
          acknowledge: 'abc123',
          sample: { cases: 2, arms: 1, trials: 3, trials_per_arm: 6 },
          cells: { ...preflight().cells, dispatched: 1, total: 2, to_send: 1 },
          availability: {
            config_version: { pinned: null, active: null },
            arms: {},
            judge: null
          }
        })
      )
      expect(panel).toHaveTextContent('1 of 2 jobs to send (1 already dispatched)')
      expect(panel).toHaveTextContent('× 3 trials')
      expect(panel).toHaveTextContent('Config: pinned active, Updraft on unknown')
      expect(within(panel).getByTestId('preflight-arm-flash')).toHaveTextContent('unknown')
      expect(within(panel).getByTestId('preflight-warnings')).toHaveTextContent('too few')
      const send = within(panel).getByTestId('preflight-dispatch')
      expect(send).toBeDisabled()
      fireEvent.click(within(panel).getByTestId('preflight-confirm'))
      expect(send).toBeEnabled()
      fireEvent.click(send)
      await waitFor(() =>
        expect(benches.dispatch).toHaveBeenCalledWith('pilot', expect.any(String), {
          plan: 'plan-1',
          acknowledge: 'abc123'
        })
      )
    })

    it('cannot be dispatched with a blocker, and says what the cost does not know', async () => {
      const base = preflight()
      const panel = await open(
        preflight({
          ready: false,
          blockers: [{ code: 'agent_missing', message: 'flash is gone', subjects: ['flash'] }],
          warnings: [{ code: 'unknown_cost', message: 'no cost history', subjects: ['flash'] }],
          acknowledge: 'x',
          availability: { ...base.availability, arms: { flash: 'missing' }, judge: null },
          estimates: {
            ...base.estimates,
            total: { cost_usd: null, known_cost_usd: 0, unknown_arms: ['flash'], interval: null },
            per_arm: {
              flash: {
                ...base.estimates.per_arm.flash,
                cost_usd: null,
                interval: null,
                duration_ms_p50: null,
                duration_ms_p90: null
              }
            }
          }
        })
      )
      expect(within(panel).getByTestId('preflight-blockers')).toHaveTextContent('flash is gone')
      expect(within(panel).queryByTestId('preflight-confirm')).not.toBeInTheDocument()
      expect(within(panel).getByTestId('preflight-dispatch')).toBeDisabled()
      expect(within(panel).getByTestId('preflight-arm-flash')).toHaveTextContent('unknown')
      expect(within(panel).getByTestId('preflight-arm-flash')).toHaveTextContent('– / –')
      expect(within(panel).getByTestId('preflight-total')).toHaveTextContent(
        'Total not known: $0.00 estimated, no cost history for flash'
      )
      expect(panel).not.toHaveTextContent('judge')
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

  it('says when a run stopped before trying every job', async () => {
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

  it('shows at most ten refusals and counts the rest', async () => {
    useBenchmarkStore.setState({
      refused: Array.from({ length: 12 }, (_, i) => ({
        case_id: `c${i}`,
        arm: 'a',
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

describe('validating a case', () => {
  const hidden = {
    ref: 'refs/updraft/hidden/okra',
    sha: 'b'.repeat(40),
    paths: ['tests/'],
    command: 'x',
    expectedTotal: 8
  }
  const pending = {
    id: 'val_AAAAAAAAAAAAAAAA',
    state: 'pending' as const,
    base: 'main',
    reference: 'fix',
    checked_at: 't'
  }
  const finished = (result: unknown): BenchValidation => ({
    ...pending,
    state: 'finished',
    base: 'd'.repeat(40),
    result: result as BenchValidation['result']
  })

  it('says what each result means', () => {
    const run = (status: 'passed' | 'failed' | 'error', passed?: number, total?: number) => ({
      status,
      ...(total === undefined ? {} : { passed, failed: total - (passed ?? 0), total })
    })
    const said = (result: unknown) => validationText(finished(result), 8)
    expect(validationText(pending, 8)).toEqual({ tone: 'neutral', text: 'Validating…' })
    expect(said({ status: 'valid', base: run('failed'), reference: run('passed', 8, 8) })).toEqual({
      tone: 'success',
      text: 'Valid at base ddddddd: fails there, passes all 8 on the reference'
    })
    expect(
      said({ status: 'passes_on_base', base: run('passed', 8, 8), reference: run('passed', 8, 8) })
        .text
    ).toBe('Passes on the base already, so it grades nothing')
    expect(
      said({ status: 'fails_on_reference', base: run('failed'), reference: run('failed', 6, 8) })
        .text
    ).toBe('Fails on the reference (6 of 8 passed)')
    expect(
      said({ status: 'fails_on_reference', base: run('failed'), reference: run('failed') }).text
    ).toBe('Fails on the reference')
    expect(
      said({ status: 'count_mismatch', base: run('failed'), reference: run('error', 7, 7) })
    ).toEqual({
      tone: 'warning',
      text: 'The reference ran 7 tests, not the expected 8'
    })
    expect(said({ status: 'error', base: run('error'), reference: run('error') }).tone).toBe(
      'error'
    )
    expect(said({ status: 'error', reason: 'runner_error' }).text).toBe(
      'Could not run (runner_error)'
    )
    expect(said(undefined).text).toBe('Finished with no result')
  })

  it('validates only cases with counted hidden tests, at the base and reference given', async () => {
    benches.validateCase.mockResolvedValue(stored())
    const bench = stored({
      cases: [
        { id: 'okra', issue: 41, hidden_tests: hidden, tags: [] },
        { id: 'plain', issue: 42, hidden_tests: null, tags: [] }
      ]
    })
    render(<BenchEditor bench={bench} />)
    expect(screen.queryByTestId('validate-open-plain')).not.toBeInTheDocument()
    fireEvent.click(await screen.findByTestId('validate-open-okra'))
    const run = screen.getByTestId('validate-run-okra')
    expect(run).toBeDisabled()
    expect(screen.getByLabelText('Base')).toHaveValue('main')
    fireEvent.change(screen.getByLabelText('Base'), { target: { value: ' develop ' } })
    fireEvent.change(screen.getByLabelText('Reference'), { target: { value: 'solution/okra' } })
    fireEvent.click(run)
    await waitFor(() =>
      expect(benches.validateCase).toHaveBeenCalledWith('pilot', 'okra', {
        base: 'develop',
        reference: 'solution/okra'
      })
    )
    await waitFor(() => expect(screen.queryByTestId('validate-run-okra')).not.toBeInTheDocument())

    // Cancel closes the form without asking.
    fireEvent.click(screen.getByTestId('validate-open-okra'))
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByTestId('validate-run-okra')).not.toBeInTheDocument()
    expect(benches.validateCase).toHaveBeenCalledTimes(1)
  })

  it('shows the last result, short commits, and no button while one runs', async () => {
    const result = {
      status: 'valid' as const,
      base: { status: 'failed' as const },
      reference: { status: 'passed' as const, passed: 8, failed: 0, total: 8 }
    }
    const { rerender } = render(
      <BenchEditor
        bench={stored({
          cases: [
            { id: 'okra', issue: 41, hidden_tests: hidden, tags: [], validation: finished(result) }
          ]
        })}
      />
    )
    expect(await screen.findByTestId('validation-status-okra')).toHaveTextContent(
      'Valid at base ddddddd'
    )
    // Valid, yet unpinned: it was dispatched before it could be pinned.
    expect(screen.getByTestId('validation-scope-okra')).toHaveTextContent(
      'dispatched before it was pinned'
    )
    expect(screen.getByTestId('validation-okra')).toHaveTextContent('base ddddddd · reference fix')
    expect(screen.getByTestId('validate-open-okra')).toHaveTextContent('Validate again')
    rerender(
      <BenchEditor
        bench={stored({
          cases: [{ id: 'okra', issue: 41, hidden_tests: hidden, tags: [], validation: pending }]
        })}
      />
    )
    expect(screen.getByTestId('validation-status-okra')).toHaveTextContent('Validating…')
    expect(screen.queryByTestId('validation-scope-okra')).not.toBeInTheDocument()
    expect(screen.queryByTestId('validate-open-okra')).not.toBeInTheDocument()
  })

  it('reads a pending validation again on a timer, and stops once none is pending', async () => {
    vi.useFakeTimers()
    try {
      const running = stored({
        cases: [{ id: 'okra', issue: 41, hidden_tests: hidden, tags: [], validation: pending }]
      })
      useBenchmarkStore.setState({ bench: running })
      benches.refreshValidation.mockResolvedValue(running)
      const { rerender } = render(<BenchEditor bench={running} />)
      await vi.advanceTimersByTimeAsync(VALIDATION_POLL_MS)
      expect(benches.refreshValidation).toHaveBeenCalledWith('pilot', 'okra')
      const done = stored({ cases: [{ id: 'okra', issue: 41, hidden_tests: hidden, tags: [] }] })
      rerender(<BenchEditor bench={done} />)
      benches.refreshValidation.mockClear()
      await vi.advanceTimersByTimeAsync(VALIDATION_POLL_MS * 2)
      expect(benches.refreshValidation).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('the starting commit (#94)', () => {
  const sha = 'd'.repeat(40)
  const hidden = {
    ref: 'refs/updraft/hidden/okra',
    sha: 'b'.repeat(40),
    paths: ['tests/'],
    command: 'x',
    expectedTotal: 8
  }
  const valid = (base: string, hiddenSha = hidden.sha) => ({
    id: 'val_AAAAAAAAAAAAAAAA',
    state: 'finished' as const,
    base,
    reference: 'c'.repeat(40),
    checked_at: 't',
    hidden_sha: hiddenSha,
    result: {
      status: 'valid' as const,
      base: { status: 'failed' as const },
      reference: { status: 'passed' as const, passed: 8, failed: 0, total: 8 }
    }
  })

  it('says where each case starts, or why it is not pinned', async () => {
    render(
      <BenchEditor
        bench={stored({
          cases: [
            { id: 'pinned', issue: 41, hidden_tests: null, tags: [], base_sha: sha },
            { id: 'counted', issue: 42, hidden_tests: hidden, tags: [], base_sha: null },
            { id: 'plain', issue: 43, hidden_tests: null, tags: [] }
          ]
        })}
      />
    )
    expect(await screen.findByTestId('case-start-pinned')).toHaveTextContent(
      'Every arm starts from ddddddd'
    )
    expect(screen.getByTestId('case-start-counted')).toHaveTextContent('a valid validation pins it')
    expect(screen.getByTestId('case-start-plain')).toHaveTextContent('descriptive only')
  })

  it('adds a case pinned to a full commit, and refuses anything shorter', async () => {
    benches.addCase.mockResolvedValue(stored())
    render(<BenchEditor bench={stored()} />)
    fireEvent.change(await screen.findByLabelText('Base commit'), { target: { value: 'main' } })
    expect(screen.getByTestId('add-case')).toBeDisabled()
    expect(screen.getByText('A full commit SHA: 40 hex characters')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Base commit'), { target: { value: ` ${sha} ` } })
    fireEvent.click(screen.getByTestId('add-case'))
    await waitFor(() => expect(benches.addCase).toHaveBeenCalled())
    expect(benches.addCase.mock.calls[0][1]).toMatchObject({ base_sha: sha })
    await waitFor(() => expect(screen.getByLabelText('Base commit')).toHaveValue(''))
  })

  it('validates a pinned case at its own base only, and keeps a matching result', async () => {
    benches.validateCase.mockResolvedValue(stored())
    render(
      <BenchEditor
        bench={stored({
          cases: [
            {
              id: 'okra',
              issue: 41,
              hidden_tests: hidden,
              tags: [],
              base_sha: sha,
              validation: valid(sha)
            }
          ]
        })}
      />
    )
    expect(await screen.findByTestId('validation-status-okra')).toHaveTextContent('Valid at base')
    // Pinned: the base is settled, so nothing to warn about.
    expect(screen.queryByTestId('validation-scope-okra')).not.toBeInTheDocument()
    fireEvent.click(screen.getByTestId('validate-open-okra'))
    const base = screen.getByLabelText('Base')
    expect(base).toHaveValue(sha)
    expect(base).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Reference'), { target: { value: 'fix' } })
    fireEvent.click(screen.getByTestId('validate-run-okra'))
    await waitFor(() =>
      expect(benches.validateCase).toHaveBeenCalledWith('pilot', 'okra', {
        base: sha,
        reference: 'fix'
      })
    )
  })

  it('does not count a validation of another base or suite', async () => {
    const { rerender } = render(
      <BenchEditor
        bench={stored({
          cases: [
            {
              id: 'okra',
              issue: 41,
              hidden_tests: hidden,
              tags: [],
              base_sha: sha,
              validation: valid('e'.repeat(40))
            }
          ]
        })}
      />
    )
    expect(await screen.findByTestId('validation-status-okra')).toHaveTextContent(
      'For another base or suite: validate again'
    )
    rerender(
      <BenchEditor
        bench={stored({
          cases: [
            {
              id: 'okra',
              issue: 41,
              hidden_tests: hidden,
              tags: [],
              base_sha: sha,
              validation: valid(sha, 'f'.repeat(40))
            }
          ]
        })}
      />
    )
    expect(screen.getByTestId('validation-status-okra')).toHaveTextContent('For another base')
  })
})
