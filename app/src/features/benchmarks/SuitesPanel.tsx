/**
 * Suite versions (#96): save a bench's tasks as an immutable, content-hashed version;
 * clone it, revise it, export and import it; launch new benchmarks from it; and ask
 * whether two benchmarks compare.
 *
 * A version is never changed: every save is a new revision, or -- when the tasks are
 * exactly the latest revision's -- no save at all, which the notice says. Whether two
 * benchmarks compare is decided from what their jobs ran (`GET
 * /agent-jobs/benchmark-comparison`): the same tasks on the same base commit and issue
 * text, under one reviewer.
 */

import { useEffect, useState, type FormEvent } from 'react'
import {
  Alert,
  Button,
  Card,
  CardBody,
  CardHeader,
  Input,
  Select,
  TextArea
} from '@readysetcloud/ui'
import type { BenchmarkCatalog, StoredBench, SuiteVersion } from '../../api'
import { useBenchmarkStore, useSuiteStore } from '../../stores'
import { updraftKeyProblem } from './updraftProblem'
import { parseTeams, slug } from './BenchBuilder'

/** `sha256:abcdef…` -> `abcdef012345`. */
export function shortHash(hash: string | null | undefined): string {
  return (hash ?? '-').replace(/^sha256:/, '').slice(0, 12)
}

/** The export document as a `data:` link, so it downloads without a round trip. */
export function exportHref(version: SuiteVersion): string {
  // `created` describes the save that returned it, not the version.
  const document: Partial<SuiteVersion> = { ...version }
  delete document.created
  return `data:application/json;charset=utf-8,${encodeURIComponent(JSON.stringify(document, null, 2))}`
}

export function SuitesPanel({
  bench,
  onLaunched
}: {
  /** The open benchmark's stored bench, offered for a snapshot. */
  bench: StoredBench | null
  onLaunched: (benchmarkId: string) => void
}) {
  const [open, setOpen] = useState(false)
  return (
    <Card data-testid="suites-panel">
      <CardHeader>
        <div className="flex items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-semibold">Suite versions</h3>
            <p className="text-xs text-muted-foreground">
              Immutable snapshots of tasks. Launch repeatable benchmarks from them, and check
              whether two benchmarks compare.
            </p>
          </div>
          <Button variant="secondary" onClick={() => setOpen(!open)} data-testid="suites-toggle">
            {open ? 'Hide' : 'Suites'}
          </Button>
        </div>
      </CardHeader>
      {open && <PanelBody bench={bench} onLaunched={onLaunched} />}
    </Card>
  )
}

function PanelBody({
  bench,
  onLaunched
}: {
  bench: StoredBench | null
  onLaunched: (benchmarkId: string) => void
}) {
  const loaded = useSuiteStore(state => state.loaded)
  const loading = useSuiteStore(state => state.loading)
  const load = useSuiteStore(state => state.load)
  const error = useSuiteStore(state => state.error)
  const notice = useSuiteStore(state => state.notice)
  const version = useSuiteStore(state => state.version)
  useEffect(() => {
    if (!loaded && !loading) void load()
  }, [loaded, loading, load])
  return (
    <CardBody className="space-y-4">
      {error && (
        <Alert variant="error" data-testid="suite-error">
          {error.message}
        </Alert>
      )}
      {notice && (
        <Alert variant="success" data-testid="suite-notice">
          {notice}
        </Alert>
      )}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {bench && !bench.suite ? <SnapshotForm bench={bench} /> : <div />}
        <ImportForm />
      </div>
      <SuiteList />
      {version && <VersionView version={version} onLaunched={onLaunched} />}
      <CompareForm />
    </CardBody>
  )
}

function SnapshotForm({ bench }: { bench: StoredBench }) {
  const save = useSuiteStore(state => state.save)
  const saving = useSuiteStore(state => state.saving)
  const [suiteId, setSuiteId] = useState('')

  function submit(event: FormEvent) {
    event.preventDefault()
    void save({
      suite_id: slug(suiteId) || slug(bench.benchmark_id),
      bench: bench.benchmark_id
    })
  }

  return (
    <form className="space-y-2" onSubmit={submit} data-testid="suite-snapshot">
      <p className="text-xs text-muted-foreground">
        Save the tasks of <span className="font-medium">{bench.benchmark_id}</span> as a suite
        version.
      </p>
      <Input
        label="Suite id"
        value={suiteId}
        placeholder={slug(bench.benchmark_id)}
        onChange={event => setSuiteId(event.target.value)}
        data-testid="suite-snapshot-id"
      />
      <Button type="submit" disabled={saving} data-testid="suite-snapshot-save">
        Save as suite version
      </Button>
    </form>
  )
}

function ImportForm() {
  const save = useSuiteStore(state => state.save)
  const saving = useSuiteStore(state => state.saving)
  const [suiteId, setSuiteId] = useState('')
  const [text, setText] = useState('')
  const [problem, setProblem] = useState<string | null>(null)

  function submit(event: FormEvent) {
    event.preventDefault()
    let document: unknown
    try {
      document = JSON.parse(text)
    } catch {
      setProblem('That is not JSON: paste an exported suite version.')
      return
    }
    setProblem(null)
    void save({ suite_id: slug(suiteId), document })
  }

  return (
    <form className="space-y-2" onSubmit={submit} data-testid="suite-import">
      <TextArea
        label="Import an exported version (JSON)"
        rows={3}
        className="font-mono text-xs"
        value={text}
        onChange={event => setText(event.target.value)}
        data-testid="suite-import-text"
      />
      {problem && (
        <Alert variant="error" data-testid="suite-import-problem">
          {problem}
        </Alert>
      )}
      <Input
        label="Suite id"
        value={suiteId}
        onChange={event => setSuiteId(event.target.value)}
        data-testid="suite-import-id"
      />
      <Button
        type="submit"
        variant="secondary"
        disabled={saving || !slug(suiteId) || !text.trim()}
        data-testid="suite-import-save"
      >
        Import
      </Button>
    </form>
  )
}

function SuiteList() {
  const suites = useSuiteStore(state => state.suites)
  const loaded = useSuiteStore(state => state.loaded)
  const loadError = useSuiteStore(state => state.loadError)
  const openVersion = useSuiteStore(state => state.open)
  if (loadError) {
    return (
      <Alert variant="error" data-testid="suite-load-error">
        Suites could not be loaded: {loadError.message}
      </Alert>
    )
  }
  if (!loaded) return null
  if (suites.length === 0) {
    return (
      <p className="text-xs text-muted-foreground" data-testid="suite-none">
        No suite versions yet. Save a benchmark&apos;s tasks as one, or import an export.
      </p>
    )
  }
  return (
    <table className="w-full text-left text-sm" data-testid="suite-list">
      <thead className="text-xs text-muted-foreground">
        <tr>
          <th>Suite</th>
          <th>Revisions</th>
          <th>Tasks</th>
          <th>Repository</th>
          <th>Hash</th>
          <th />
        </tr>
      </thead>
      <tbody>
        {suites.map(s => (
          <tr key={s.suite_id}>
            <td className="font-medium">
              {s.suite_id}@{s.revision}
            </td>
            <td>{s.revisions ?? 1}</td>
            <td>{s.task_count}</td>
            <td>{s.repository}</td>
            <td className="font-mono text-xs">{shortHash(s.hash)}</td>
            <td>
              <Button
                variant="secondary"
                size="sm"
                onClick={() => void openVersion(s.suite_id, s.revision)}
                data-testid={`suite-open-${s.suite_id}`}
              >
                Open
              </Button>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function VersionView({
  version,
  onLaunched
}: {
  version: SuiteVersion
  onLaunched: (benchmarkId: string) => void
}) {
  const save = useSuiteStore(state => state.save)
  const openVersion = useSuiteStore(state => state.open)
  const saving = useSuiteStore(state => state.saving)
  const [cloneId, setCloneId] = useState('')
  const ref = `${version.suite_id}@${version.revision}`

  function clone(event: FormEvent) {
    event.preventDefault()
    void save({
      suite_id: slug(cloneId),
      from: { suite_id: version.suite_id, revision: version.revision }
    })
  }

  return (
    <section className="space-y-3" data-testid="suite-version">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h4 className="text-sm font-semibold">
          {ref} · {version.repository}
        </h4>
        <span className="font-mono text-xs text-muted-foreground" title={version.hash}>
          {shortHash(version.hash)}
        </span>
      </div>
      <p className="text-xs text-muted-foreground">
        From {version.source}
        {version.source_ref ? ` ${version.source_ref}` : ''}
        {version.parent && (
          <>
            {' '}
            · revises{' '}
            <button
              type="button"
              className="underline"
              onClick={() => void openVersion(version.suite_id, version.parent!.revision)}
              data-testid="suite-parent"
            >
              @{version.parent.revision}
            </button>
          </>
        )}
        {version.description ? ` · ${version.description}` : ''}
      </p>
      <div className="overflow-auto">
        <table className="w-full text-left text-xs" data-testid="suite-tasks">
          <thead className="text-muted-foreground">
            <tr>
              <th>Task</th>
              <th>Issue</th>
              <th>Difficulty</th>
              <th>Tags</th>
            </tr>
          </thead>
          <tbody>
            {version.tasks.map(t => (
              <tr key={t.id}>
                <td className="font-medium">{t.id}</td>
                <td>
                  #{t.issue}
                  {t.issue_title ? ` ${t.issue_title}` : ''}
                </td>
                <td>{t.difficulty ?? '-'}</td>
                <td>{t.tags.join(', ') || '-'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="flex flex-wrap items-end gap-2">
        <a
          className="text-sm underline"
          href={exportHref(version)}
          download={`${version.suite_id}@${version.revision}.json`}
          data-testid="suite-export"
        >
          Export JSON
        </a>
        <form className="flex items-end gap-2" onSubmit={clone}>
          <Input
            label="Clone or revise as"
            value={cloneId}
            placeholder={version.suite_id}
            onChange={event => setCloneId(event.target.value)}
            data-testid="suite-clone-id"
          />
          <Button
            type="submit"
            variant="secondary"
            disabled={saving || !slug(cloneId)}
            data-testid="suite-clone"
          >
            Clone
          </Button>
        </form>
      </div>
      <LaunchForm repository={version.repository} onLaunched={onLaunched} />
      <RunsList />
    </section>
  )
}

function LaunchForm({
  repository,
  onLaunched
}: {
  repository: string
  onLaunched: (benchmarkId: string) => void
}) {
  const catalog = useBenchmarkStore(state => state.catalog)
  const catalogLoading = useBenchmarkStore(state => state.catalogLoading)
  const catalogError = useBenchmarkStore(state => state.catalogError)
  const loadCatalog = useBenchmarkStore(state => state.loadCatalog)
  useEffect(() => {
    if (catalogLoading || catalogError) return
    // A version runs in its own repository: that is the one whose workflows are offered.
    if (catalog?.repository !== repository) void loadCatalog(repository)
  }, [catalog, catalogLoading, catalogError, loadCatalog, repository])
  if (catalogError) {
    return (
      <Alert variant="info" data-testid="suite-launch-unavailable">
        Benchmarks are launched through the software factory, and its catalog could not be read:{' '}
        {updraftKeyProblem(catalogError) ?? catalogError.message}
      </Alert>
    )
  }
  const workflows = catalog?.repository === repository ? (catalog.workflows ?? []) : []
  if (workflows.length === 0) return null
  return <LaunchFields workflows={workflows} onLaunched={onLaunched} />
}

function LaunchFields({
  workflows,
  onLaunched
}: {
  workflows: NonNullable<BenchmarkCatalog['workflows']>
  onLaunched: (benchmarkId: string) => void
}) {
  const launch = useSuiteStore(state => state.launch)
  const saving = useSuiteStore(state => state.saving)
  const [workflowId, setWorkflowId] = useState('')
  const [trials, setTrials] = useState('1')
  const [benchmarkId, setBenchmarkId] = useState('')
  const [actor, setActor] = useState('')
  const [teamText, setTeamText] = useState('')
  const workflow = workflows.find(w => w.id === workflowId) ?? workflows[0]
  const actors = workflow.actors
  const chosenActor = actors.length === 1 ? actors[0] : actors.includes(actor) ? actor : ''
  const teams = parseTeams(teamText)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!teams || teams.length === 0 || !chosenActor) return
    const launched = await launch({
      ...(slug(benchmarkId) ? { benchmark_id: slug(benchmarkId) } : {}),
      workflow: workflow.id,
      actor: chosenActor,
      trials: Number(trials),
      teams
    })
    if (launched) onLaunched(launched)
  }

  return (
    <form className="space-y-2" onSubmit={submit} data-testid="suite-launch">
      <h5 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Launch a benchmark of this version
      </h5>
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-4">
        <Select
          label="Workflow"
          value={workflow.id}
          onChange={event => setWorkflowId(event.target.value)}
          data-testid="suite-launch-workflow"
        >
          {workflows.map(w => (
            <option key={w.id} value={w.id}>
              {w.id}
            </option>
          ))}
        </Select>
        <Select
          label="Dispatch as"
          value={chosenActor}
          disabled={actors.length <= 1}
          onChange={event => setActor(event.target.value)}
          data-testid="suite-launch-actor"
        >
          {actors.length !== 1 && <option value="">Pick a login</option>}
          {actors.map(login => (
            <option key={login} value={login}>
              {login}
            </option>
          ))}
        </Select>
        <Input
          label="Trials"
          type="number"
          min={1}
          max={10}
          value={trials}
          onChange={event => setTrials(event.target.value)}
          data-testid="suite-launch-trials"
        />
        <Input
          label="Benchmark id (optional)"
          value={benchmarkId}
          onChange={event => setBenchmarkId(event.target.value)}
          data-testid="suite-launch-benchmark-id"
        />
      </div>
      <Input
        label="Teams"
        placeholder="claude-opus, codex"
        hint="Updraft teams (pools), comma-separated: each is an arm. Updraft checks the names when it dispatches."
        value={teamText}
        onChange={event => setTeamText(event.target.value)}
        error={teams ? undefined : "Team ids: letters, digits, '_', '.' or '-'"}
        data-testid="suite-launch-teams"
      />
      <Button
        type="submit"
        disabled={saving || !teams || teams.length === 0 || !chosenActor}
        data-testid="suite-launch-go"
      >
        Launch
      </Button>
    </form>
  )
}

function RunsList() {
  const runs = useSuiteStore(state => state.runs)
  if (runs.length === 0) {
    return (
      <p className="text-xs text-muted-foreground">No benchmarks launched from these tasks yet.</p>
    )
  }
  return (
    <section className="space-y-1" data-testid="suite-runs">
      <h5 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Benchmarks of these tasks
      </h5>
      <ul className="text-sm">
        {runs.map(r => (
          <li key={r.benchmark_id}>
            <span className="font-medium">{r.benchmark_id}</span>{' '}
            <span className="text-muted-foreground">
              — {r.teams.join(', ')} · {r.workflow}
            </span>
          </li>
        ))}
      </ul>
    </section>
  )
}

/** Two benchmarks, and whether they compare: the same tasks, base, issue text and reviewer. */
function CompareForm() {
  const benchmarks = useBenchmarkStore(state => state.benchmarks)
  const compare = useBenchmarkStore(state => state.compare)
  const comparison = useBenchmarkStore(state => state.comparison)
  const comparing = useBenchmarkStore(state => state.comparing)
  const error = useBenchmarkStore(state => state.comparisonError)
  const [first, setFirst] = useState('')
  const [second, setSecond] = useState('')
  const ids = benchmarks.map(b => b.benchmark_id)
  if (ids.length < 2) return null
  const a = first || ids[0]
  const b = second || ids[1]

  function submit(event: FormEvent) {
    event.preventDefault()
    void compare([a, b])
  }

  return (
    <section className="space-y-2" data-testid="benchmark-compare">
      <h5 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Do two benchmarks compare?
      </h5>
      <form className="flex flex-wrap items-end gap-2" onSubmit={submit}>
        {[
          { label: 'Benchmark', value: a, set: setFirst, testid: 'compare-a' },
          { label: 'Against', value: b, set: setSecond, testid: 'compare-b' }
        ].map(field => (
          <Select
            key={field.testid}
            label={field.label}
            value={field.value}
            onChange={event => field.set(event.target.value)}
            data-testid={field.testid}
          >
            {ids.map(id => (
              <option key={id} value={id}>
                {id}
              </option>
            ))}
          </Select>
        ))}
        <Button
          type="submit"
          variant="secondary"
          loading={comparing}
          disabled={a === b}
          data-testid="compare-go"
        >
          Compare
        </Button>
      </form>
      {error && (
        <Alert variant="error" data-testid="compare-error">
          {error.message}
        </Alert>
      )}
      {comparison && (
        <Alert variant={comparison.comparable ? 'success' : 'info'} data-testid="compare-result">
          <p className="font-medium">
            {comparison.benchmarks.map(x => x.benchmark_id).join(' and ')}{' '}
            {comparison.comparable ? 'compare.' : 'do not compare.'}
          </p>
          {comparison.reasons.length > 0 && (
            <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm">
              {comparison.reasons.map(reason => (
                <li key={reason}>{reason}</li>
              ))}
            </ul>
          )}
        </Alert>
      )}
    </section>
  )
}
