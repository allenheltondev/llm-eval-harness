/**
 * Suite versions (#96): save a bench's pinned cases as an immutable, content-hashed
 * version; clone it, revise it, export and import it; launch new runs from it with their
 * experiment plan frozen; and see which runs of it compare (same grading identity).
 *
 * A version is never changed: every save is a new revision, or -- when the cases are
 * exactly the latest revision's -- no save at all, which the notice says.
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
import { agentLabel, slug } from './BenchBuilder'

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
  /** The open run's stored bench, offered for a snapshot. */
  bench: StoredBench | null
  onLaunched: (runId: string) => void
}) {
  const [open, setOpen] = useState(false)
  return (
    <Card data-testid="suites-panel">
      <CardHeader>
        <div className="flex items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-semibold">Suite versions</h3>
            <p className="text-xs text-muted-foreground">
              Immutable snapshots of pinned cases. Launch repeatable runs from them; runs compare
              only when their suite and grading match.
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
  onLaunched: (runId: string) => void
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
    </CardBody>
  )
}

function SnapshotForm({ bench }: { bench: StoredBench }) {
  const save = useSuiteStore(state => state.save)
  const saving = useSuiteStore(state => state.saving)
  const [suiteId, setSuiteId] = useState('')
  const unpinned = bench.cases.filter(c => !c.base_sha).length

  function submit(event: FormEvent) {
    event.preventDefault()
    void save({ suite_id: slug(suiteId) || slug(bench.run_id), bench: bench.run_id })
  }

  return (
    <form className="space-y-2" onSubmit={submit} data-testid="suite-snapshot">
      <p className="text-xs text-muted-foreground">
        Save the cases of <span className="font-medium">{bench.run_id}</span> as a suite version.
        {unpinned > 0 && ` ${unpinned} case(s) are not pinned to a base yet: validate them first.`}
      </p>
      <Input
        label="Suite id"
        value={suiteId}
        placeholder={slug(bench.run_id)}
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
        No suite versions yet. Save a benchmark&apos;s cases as one, or import an export.
      </p>
    )
  }
  return (
    <table className="w-full text-left text-sm" data-testid="suite-list">
      <thead className="text-xs text-muted-foreground">
        <tr>
          <th>Suite</th>
          <th>Revisions</th>
          <th>Cases</th>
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
            <td>{s.case_count}</td>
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
  onLaunched: (runId: string) => void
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
        <table className="w-full text-left text-xs" data-testid="suite-cases">
          <thead className="text-muted-foreground">
            <tr>
              <th>Case</th>
              <th>Issue</th>
              <th>Base</th>
              <th>Hidden tests</th>
              <th>Expected</th>
              <th>Validated</th>
              <th>Difficulty</th>
              <th>Tags</th>
            </tr>
          </thead>
          <tbody>
            {version.cases.map(c => (
              <tr key={c.id}>
                <td className="font-medium">{c.id}</td>
                <td title={c.issue_fingerprint}>
                  #{c.issue}
                  {c.issue_title ? ` ${c.issue_title}` : ''}
                </td>
                <td className="font-mono">{c.base_sha.slice(0, 12)}</td>
                <td className="font-mono">{c.hidden_tests?.sha?.slice(0, 12) ?? '-'}</td>
                <td>{c.hidden_tests?.expectedTotal ?? '-'}</td>
                <td>{c.validation?.result.status ?? '-'}</td>
                <td>{c.difficulty ?? '-'}</td>
                <td>{c.tags.join(', ') || '-'}</td>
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
      <LaunchForm onLaunched={onLaunched} />
      <RunsList />
    </section>
  )
}

function LaunchForm({ onLaunched }: { onLaunched: (runId: string) => void }) {
  const catalog = useBenchmarkStore(state => state.catalog)
  const catalogLoading = useBenchmarkStore(state => state.catalogLoading)
  const catalogError = useBenchmarkStore(state => state.catalogError)
  const loadCatalog = useBenchmarkStore(state => state.loadCatalog)
  useEffect(() => {
    if (!catalog && !catalogLoading && !catalogError) void loadCatalog()
  }, [catalog, catalogLoading, catalogError, loadCatalog])
  if (catalogError) {
    return (
      <Alert variant="info" data-testid="suite-launch-unavailable">
        Runs are launched through the software factory, and its catalog could not be read:{' '}
        {updraftKeyProblem(catalogError) ?? catalogError.message}
      </Alert>
    )
  }
  if (!catalog) return null
  return <LaunchFields catalog={catalog} onLaunched={onLaunched} />
}

function LaunchFields({
  catalog,
  onLaunched
}: {
  catalog: BenchmarkCatalog
  onLaunched: (runId: string) => void
}) {
  const launch = useSuiteStore(state => state.launch)
  const saving = useSuiteStore(state => state.saving)
  const warnings = useSuiteStore(state => state.warnings)
  const [workflowId, setWorkflowId] = useState('')
  const [judge, setJudge] = useState('')
  const [trials, setTrials] = useState('1')
  const [runId, setRunId] = useState('')
  const [agents, setAgents] = useState<string[]>([])
  const [acceptDrift, setAcceptDrift] = useState(false)
  const workflow = catalog.workflows.find(w => w.id === workflowId) ?? catalog.workflows[0]

  function toggle(name: string) {
    setAgents(agents.includes(name) ? agents.filter(a => a !== name) : [...agents, name])
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    const launched = await launch({
      ...(slug(runId) ? { run_id: slug(runId) } : {}),
      workflow: workflow.id,
      trials: Number(trials),
      judge: judge || null,
      arms: Object.fromEntries(agents.map(name => [slug(name), name])),
      ...(acceptDrift ? { accept_issue_drift: true } : {})
    })
    if (launched) onLaunched(launched)
  }

  return (
    <form className="space-y-2" onSubmit={submit} data-testid="suite-launch">
      <h5 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Launch a run of this version
      </h5>
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-4">
        <Select
          label="Workflow"
          value={workflow.id}
          onChange={event => setWorkflowId(event.target.value)}
          data-testid="suite-launch-workflow"
        >
          {catalog.workflows.map(w => (
            <option key={w.id} value={w.id}>
              {w.id}
            </option>
          ))}
        </Select>
        <Select
          label="Judge"
          value={judge}
          onChange={event => setJudge(event.target.value)}
          data-testid="suite-launch-judge"
        >
          <option value="">No judge</option>
          {workflow.judges.map(j => (
            <option key={j.name} value={j.name}>
              {agentLabel(j)}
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
          label="Run id (optional)"
          value={runId}
          onChange={event => setRunId(event.target.value)}
          data-testid="suite-launch-run-id"
        />
      </div>
      <fieldset className="flex flex-wrap gap-3 text-sm">
        <legend className="text-xs text-muted-foreground">Arms: one per agent</legend>
        {workflow.builders.map(b => (
          <label key={b.name} className="flex items-center gap-1">
            <input
              type="checkbox"
              checked={agents.includes(b.name)}
              onChange={() => toggle(b.name)}
              data-testid={`suite-launch-arm-${b.name}`}
            />
            {agentLabel(b)}
          </label>
        ))}
      </fieldset>
      <label className="flex items-center gap-1 text-xs text-muted-foreground">
        <input
          type="checkbox"
          checked={acceptDrift}
          onChange={() => setAcceptDrift(!acceptDrift)}
          data-testid="suite-launch-accept-drift"
        />
        Launch even if an issue changed since its case was captured (the run will not compare)
      </label>
      {warnings.map(w => (
        <Alert key={w} variant="info" data-testid="suite-launch-warning">
          {w}
        </Alert>
      ))}
      <Button type="submit" disabled={saving || agents.length === 0} data-testid="suite-launch-go">
        Launch
      </Button>
    </form>
  )
}

function RunsList() {
  const runs = useSuiteStore(state => state.runs)
  if (runs.length === 0) {
    return <p className="text-xs text-muted-foreground">No runs launched from these cases yet.</p>
  }
  const identities = new Set(runs.map(r => r.grading?.hash))
  const descriptive = runs.filter(
    r => r.issue_drift.length > 0 || Object.keys(r.task_unverified).length > 0
  ).length
  return (
    <section className="space-y-1" data-testid="suite-runs">
      <h5 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Runs of these cases
      </h5>
      <p className="text-xs text-muted-foreground" data-testid="suite-runs-comparable">
        {identities.size === 1
          ? 'All graded the same way: these runs compare.'
          : `${identities.size} grading identities: only runs with the same one compare.`}
        {descriptive > 0 &&
          ` ${descriptive} ran changed or unverified task text: descriptive only, they compare with none.`}
      </p>
      <ul className="text-sm">
        {runs.map(r => (
          <li key={r.run_id}>
            <span className="font-medium">{r.run_id}</span>{' '}
            <span className="text-muted-foreground">
              —{' '}
              {Object.values(r.arms)
                .map(a => a.model ?? a.name)
                .join(', ')}{' '}
              · grading <span className="font-mono">{shortHash(r.grading?.hash)}</span>
              {r.issue_drift.length > 0 && ' · issue changed: not comparable'}
              {Object.keys(r.task_unverified).length > 0 &&
                ` · task text unverified for ${Object.keys(r.task_unverified).length} case(s): descriptive only`}
            </span>
          </li>
        ))}
      </ul>
    </section>
  )
}
