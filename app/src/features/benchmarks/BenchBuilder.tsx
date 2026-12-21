/**
 * Building a benchmark in the app: a new bench, then Updraft teams and tasks added to it and
 * dispatched, from Updraft's catalog (what it can run).
 *
 * A team is an Updraft pool (a "team" in its console), and each team is an arm of the
 * report. A team is named in free text, and the server refuses one that Updraft's catalog
 * has no pool for or whose agents are all disabled, when it is added and again on dispatch. A task's issue never changes once added, so this only ever adds. Each job
 * is tagged with its benchmark, task, team and trial; whether arms compare is decided after
 * the run, from what each job reports it ran.
 */

import { useEffect, useState, type FormEvent, type ReactNode } from 'react'
import { Alert, Button, Card, CardBody, CardHeader, Input, Select } from '@readysetcloud/ui'
import type { BenchmarkCatalog, BenchPreflight, StoredBench } from '../../api'
import { useBenchmarkStore } from '../../stores'
import { catalogProblem, updraftKeyProblem } from './updraftProblem'

/** An id Updraft accepts, made from free text: `Flash (low)` -> `flash-low`. */
export function slug(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9_.-]+/g, '-')
    .replace(/^[^a-z0-9]+|-+$/g, '')
    .slice(0, 64)
}

/** Comma- or space-separated tags, each made an id, duplicates dropped. */
export function parseTags(text: string): string[] {
  return [
    ...new Set(
      text
        .split(/[\s,]+/)
        .map(slug)
        .filter(Boolean)
    )
  ]
}

/** The catalog, loaded once; why it cannot be read when it cannot. */
function useCatalog(repository?: string): { catalog: BenchmarkCatalog | null; problem: ReactNode } {
  const catalog = useBenchmarkStore(state => state.catalog)
  const loading = useBenchmarkStore(state => state.catalogLoading)
  const error = useBenchmarkStore(state => state.catalogError)
  const loadCatalog = useBenchmarkStore(state => state.loadCatalog)
  useEffect(() => {
    if (loading || error) return
    // The catalog describes one repository: read it again when another one is wanted.
    if (!catalog || (repository && catalog.repository !== repository)) void loadCatalog(repository)
  }, [catalog, loading, error, loadCatalog, repository])
  const problem = error ? (
    <Alert variant="error" data-testid="catalog-error">
      {catalogProblem(error)}
    </Alert>
  ) : null
  return { catalog, problem }
}

function EditError() {
  const error = useBenchmarkStore(state => state.editError)
  if (!error) return null
  return (
    <Alert variant="error" data-testid="bench-edit-error">
      {updraftKeyProblem(error) ?? error.message}
    </Alert>
  )
}

/* -------------------------------------------------------------------------- */
/* A new bench                                                                */
/* -------------------------------------------------------------------------- */

export function NewBenchForm({
  onCreated,
  onCancel
}: {
  onCreated: (benchmarkId: string) => void
  onCancel: () => void
}) {
  const [repository, setRepository] = useState('')
  const { catalog, problem } = useCatalog(repository || undefined)
  const createBench = useBenchmarkStore(state => state.createBench)
  const saving = useBenchmarkStore(state => state.saving)
  const [name, setName] = useState('')
  const [workflowId, setWorkflowId] = useState('')
  const [actor, setActor] = useState('')
  const [trials, setTrials] = useState('1')

  const workflows = catalog?.workflows ?? []
  // Updraft with several repositories lists them until one is picked.
  const repositories = catalog?.repositories ?? []
  const workflow = workflows.find(w => w.id === workflowId) ?? workflows[0] ?? null
  const actors = workflow?.actors ?? []
  // With exactly one login allowed, it is the one; with several, the reader picks.
  const chosenActor = actors.length === 1 ? actors[0] : actors.includes(actor) ? actor : ''

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!workflow || !chosenActor) return
    const benchmarkId = await createBench({
      ...(name.trim() ? { benchmark_id: slug(name) } : {}),
      ...(catalog?.repository ? { repository: catalog.repository } : {}),
      workflow: workflow.id,
      actor: chosenActor,
      trials: Number(trials)
    })
    if (benchmarkId) onCreated(benchmarkId)
  }

  return (
    <Card data-testid="new-bench">
      <CardHeader>
        <h3 className="text-sm font-semibold">New benchmark</h3>
        <p className="text-xs text-muted-foreground">
          Pick what every team is run through and who dispatches it. Teams and tasks are added next,
          and more can be added any time.
        </p>
      </CardHeader>
      <CardBody className="space-y-3">
        {problem}
        {catalog && repositories.length > 1 && (
          <Select
            label="Repository"
            hint="Where the issues live and the teams open their pull requests"
            value={catalog.repository ?? ''}
            onChange={event => setRepository(event.target.value)}
            data-testid="new-bench-repository"
          >
            {!catalog.repository && <option value="">Pick a repository</option>}
            {repositories.map(r => (
              <option key={r.repository} value={r.repository}>
                {r.repository}
              </option>
            ))}
          </Select>
        )}
        {catalog?.repository && workflows.length === 0 && (
          <Alert variant="info">
            The software factory has no workflow triggered by the <code>updraft:team-run</code>{' '}
            label in {catalog.repository}.
          </Alert>
        )}
        {catalog && workflow && (
          <form className="grid grid-cols-1 gap-3 sm:grid-cols-2" onSubmit={submit}>
            <Input
              label="Name"
              placeholder="mistral-5 (optional)"
              hint={name.trim() ? `Benchmark id: ${slug(name)}` : 'Leave empty for a generated id'}
              value={name}
              onChange={event => setName(event.target.value)}
              data-testid="new-bench-name"
            />
            <Select
              label="Workflow"
              value={workflow.id}
              onChange={event => setWorkflowId(event.target.value)}
              data-testid="new-bench-workflow"
            >
              {workflows.map(w => (
                <option key={w.id} value={w.id}>
                  {w.id}
                </option>
              ))}
            </Select>
            <Select
              label="Dispatch as"
              hint="A login allowed to dispatch this workflow"
              value={chosenActor}
              disabled={actors.length <= 1}
              onChange={event => setActor(event.target.value)}
              data-testid="new-bench-actor"
            >
              {actors.length !== 1 && <option value="">Pick a login</option>}
              {actors.map(login => (
                <option key={login} value={login}>
                  {login}
                </option>
              ))}
            </Select>
            <Input
              label="Trials per task"
              type="number"
              min={1}
              max={10}
              hint="1 is right for comparing teams; repeat only to measure consistency"
              value={trials}
              onChange={event => setTrials(event.target.value)}
              data-testid="new-bench-trials"
            />
            <p className="text-xs text-muted-foreground sm:col-span-2">{catalog.repository}</p>
            <div className="sm:col-span-2">
              <EditError />
            </div>
            <div className="flex gap-2 sm:col-span-2">
              <Button
                type="submit"
                loading={saving}
                disabled={!chosenActor}
                data-testid="new-bench-create"
              >
                Create
              </Button>
              <Button type="button" variant="ghost" onClick={onCancel}>
                Cancel
              </Button>
            </div>
          </form>
        )}
      </CardBody>
    </Card>
  )
}

/* -------------------------------------------------------------------------- */
/* Appending to a bench                                                       */
/* -------------------------------------------------------------------------- */

export function BenchEditor({ bench }: { bench: StoredBench }) {
  const { catalog: read, problem } = useCatalog(bench.repository)
  // Issues of another repository are not this benchmark's to add.
  const catalog = read?.repository === bench.repository ? read : null
  // A benchmark launched from a suite version runs exactly its tasks: nothing is added (#96).
  const frozen = Boolean(bench.suite)
  return (
    <Card data-testid="bench-editor">
      <CardHeader>
        <h3 className="text-sm font-semibold">Build this benchmark</h3>
        <p className="text-xs text-muted-foreground">
          {bench.repository} · {bench.workflow} · dispatched as {bench.actor} · {bench.trials}{' '}
          {bench.trials === 1 ? 'trial' : 'trials'} per task. A new team runs every task; a new task
          runs on every team.
        </p>
      </CardHeader>
      <CardBody className="space-y-4">
        {problem}
        <EditError />
        {bench.suite && (
          <Alert variant="info" data-testid="bench-frozen">
            Launched from suite {bench.suite.suite_id}@{bench.suite.revision}: it runs exactly that
            version&apos;s tasks, so teams and tasks cannot be added. Run resumes whatever was not
            dispatched.
          </Alert>
        )}
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <TeamsSection bench={bench} ready={!frozen} />
          <TasksSection bench={bench} catalog={frozen ? null : catalog} />
        </div>
        <RunSection bench={bench} />
      </CardBody>
    </Card>
  )
}

/** A team id as Updraft names its pools (case kept): 1-64 letters, digits, `_`, `.` or `-`. */
export const TEAM_ID = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/

/** Comma- or space-separated team ids, as typed (case kept), once each; `null` if one is not an id. */
export function parseTeams(text: string): string[] | null {
  const teams = [...new Set(text.split(/[\s,]+/).filter(Boolean))]
  return teams.every(team => TEAM_ID.test(team)) ? teams : null
}

function TeamsSection({ bench, ready }: { bench: StoredBench; ready: boolean }) {
  const addTeam = useBenchmarkStore(state => state.addTeam)
  const saving = useBenchmarkStore(state => state.saving)
  const [name, setName] = useState('')
  const team = name.trim()
  const valid = TEAM_ID.test(team)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!valid) return
    if (await addTeam(team)) setName('')
  }

  return (
    <section aria-labelledby="teams-heading" className="space-y-2">
      <h4
        id="teams-heading"
        className="text-xs font-semibold uppercase tracking-wide text-muted-foreground"
      >
        Teams ({bench.teams.length})
      </h4>
      <ul className="space-y-1 text-sm" data-testid="bench-teams">
        {bench.teams.map(team => (
          <li key={team} className="font-medium">
            {team}
          </li>
        ))}
      </ul>
      {ready && (
        <form
          className="grid grid-cols-1 gap-2 sm:grid-cols-[1fr_auto] sm:items-end"
          onSubmit={submit}
        >
          <Input
            label="Team"
            placeholder="claude-opus"
            hint="An Updraft team (pool) id. A one-agent team is a fixed model. It needs at least one enabled agent."
            value={name}
            onChange={event => setName(event.target.value)}
            error={team && !valid ? "Letters, digits, '_', '.' or '-'" : undefined}
            data-testid="add-team-name"
          />
          <Button
            type="submit"
            variant="secondary"
            loading={saving}
            disabled={!valid}
            data-testid="add-team"
          >
            Add team
          </Button>
        </form>
      )}
    </section>
  )
}

function TasksSection({
  bench,
  catalog
}: {
  bench: StoredBench
  catalog: BenchmarkCatalog | null
}) {
  const addTask = useBenchmarkStore(state => state.addTask)
  const saving = useBenchmarkStore(state => state.saving)
  const used = new Set(bench.tasks.map(t => t.issue))
  const issues = (catalog?.issues ?? []).filter(issue => !used.has(issue.number))
  const [issue, setIssue] = useState('')
  const [taskId, setTaskId] = useState('')
  const [tags, setTags] = useState('')
  const chosen = issues.find(i => String(i.number) === issue) ?? issues[0]
  const suggested = chosen ? `issue-${chosen.number}` : ''

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!chosen) return
    const added = await addTask({
      id: slug(taskId) || suggested,
      issue: chosen.number,
      tags: parseTags(tags)
    })
    if (added) {
      setTaskId('')
      setIssue('')
      setTags('')
    }
  }

  return (
    <section aria-labelledby="tasks-heading-build" className="space-y-2">
      <h4
        id="tasks-heading-build"
        className="text-xs font-semibold uppercase tracking-wide text-muted-foreground"
      >
        Tasks ({bench.tasks.length})
      </h4>
      {bench.tasks.length > 0 && (
        <ul className="max-h-80 space-y-1 overflow-auto text-sm" data-testid="bench-tasks">
          {bench.tasks.map(t => (
            <li key={t.id} data-testid={`bench-task-${t.id}`}>
              <span className="font-medium">{t.id}</span>{' '}
              <span className="text-muted-foreground">
                — #{t.issue}
                {t.tags.length > 0 ? ` · ${t.tags.join(', ')}` : ''}
              </span>
            </li>
          ))}
        </ul>
      )}
      {catalog && issues.length === 0 && (
        <p className="text-xs text-muted-foreground">
          Every open issue labeled <code>updraft:team-run</code> in {catalog.repository} is already
          a task. Label another to add it.
        </p>
      )}
      {catalog && chosen && (
        <form className="grid grid-cols-1 gap-2 sm:grid-cols-2" onSubmit={submit}>
          <Select
            label="Issue"
            value={String(chosen.number)}
            onChange={event => setIssue(event.target.value)}
            data-testid="add-task-issue"
          >
            {issues.map(i => (
              <option key={i.number} value={i.number}>
                #{i.number} {i.title}
              </option>
            ))}
          </Select>
          <Input
            label="Task id"
            placeholder={suggested}
            value={taskId}
            onChange={event => setTaskId(event.target.value)}
            data-testid="add-task-id"
          />
          <Input
            label="Tags"
            placeholder="payments, long-context"
            hint="Group tasks in the report: domain, size, anything you want a rate for"
            value={tags}
            onChange={event => setTags(event.target.value)}
            data-testid="add-task-tags"
          />
          <div className="flex items-end">
            <Button type="submit" variant="secondary" loading={saving} data-testid="add-task">
              Add task
            </Button>
          </div>
        </form>
      )}
    </section>
  )
}

/** A cost in dollars, or what is not known about it. */
export function usd(value: number | null): string {
  return value === null ? 'unknown' : `$${value.toFixed(2)}`
}

function minutes(ms: number | null): string {
  return ms === null ? '–' : `${Math.round(ms / 60000)} min`
}

/**
 * What a dispatch now would send and what it may cost, shown before anything is sent. It
 * informs: what it finds is for the reader, and Updraft refuses what it cannot run.
 */
function PreflightPanel({ preflight }: { preflight: BenchPreflight }) {
  const dispatch = useBenchmarkStore(state => state.dispatch)
  const dismiss = useBenchmarkStore(state => state.dismissPreflight)
  const saving = useBenchmarkStore(state => state.saving)
  const { cells, sample, estimates, blockers, warnings } = preflight
  const total = estimates.total
  const notes = [...blockers, ...warnings]
  return (
    <div className="space-y-2 rounded border border-border p-3" data-testid="bench-preflight">
      <p className="text-sm font-medium">Before dispatching</p>
      <p className="text-sm" data-testid="preflight-summary">
        {cells.to_send} of {cells.total} {cells.total === 1 ? 'job' : 'jobs'} to send
        {cells.dispatched > 0 && ` (${cells.dispatched} already dispatched)`} · {sample.tasks}{' '}
        {sample.tasks === 1 ? 'task' : 'tasks'} × {sample.teams}{' '}
        {sample.teams === 1 ? 'team' : 'teams'}
        {sample.trials > 1 && ` × ${sample.trials} trials`}
      </p>
      <table className="w-full text-left text-sm" data-testid="preflight-estimates">
        <thead className="text-xs text-muted-foreground">
          <tr>
            <th className="pr-3 font-normal">Team</th>
            <th className="pr-3 font-normal">Jobs</th>
            <th className="pr-3 font-normal">Est. cost</th>
            <th className="pr-3 font-normal">From</th>
            <th className="font-normal">Time p50 / p90</th>
          </tr>
        </thead>
        <tbody>
          {Object.entries(estimates.per_team).map(([team, row]) => (
            <tr key={team} data-testid={`preflight-team-${team}`}>
              <td className="pr-3">{team}</td>
              <td className="pr-3">{row.cells}</td>
              <td className="pr-3">
                {usd(row.cost_usd)}
                {row.interval && (
                  <span className="text-xs text-muted-foreground">
                    {' '}
                    ({usd(row.interval[0])}–{usd(row.interval[1])})
                  </span>
                )}
              </td>
              <td className="pr-3 text-xs text-muted-foreground">
                {row.coverage.costed} of {row.coverage.jobs} costed jobs
              </td>
              <td className="text-xs text-muted-foreground">
                {minutes(row.duration_ms_p50)} / {minutes(row.duration_ms_p90)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="text-sm" data-testid="preflight-total">
        {total.cost_usd !== null ? (
          <>
            Estimated total: <span className="font-medium">{usd(total.cost_usd)}</span>
            {total.interval && ` (95%: ${usd(total.interval[0])}–${usd(total.interval[1])})`}
          </>
        ) : (
          <>
            Total not known: {usd(total.known_cost_usd)} estimated, no cost history for{' '}
            {total.unknown_teams.join(', ')}
          </>
        )}
        <span className="text-xs text-muted-foreground">
          {' '}
          · from the last {estimates.history_days} days of stored jobs
        </span>
      </p>
      {notes.length > 0 && (
        <Alert variant={blockers.length > 0 ? 'error' : 'info'} data-testid="preflight-notes">
          <ul className="list-disc space-y-0.5 pl-5 text-sm">
            {notes.map(issue => (
              <li key={issue.code}>{issue.message}</li>
            ))}
          </ul>
        </Alert>
      )}
      <div className="flex gap-2">
        <Button
          size="sm"
          loading={saving}
          disabled={cells.to_send === 0 || saving}
          onClick={() => void dispatch()}
          data-testid="preflight-dispatch"
        >
          Dispatch {cells.to_send} {cells.to_send === 1 ? 'job' : 'jobs'}
        </Button>
        <Button variant="ghost" size="sm" onClick={dismiss} data-testid="preflight-cancel">
          Cancel
        </Button>
      </div>
    </div>
  )
}

function RunSection({ bench }: { bench: StoredBench }) {
  const checkPreflight = useBenchmarkStore(state => state.checkPreflight)
  const preflight = useBenchmarkStore(state => state.preflight)
  const preflightLoading = useBenchmarkStore(state => state.preflightLoading)
  const saving = useBenchmarkStore(state => state.saving)
  const refused = useBenchmarkStore(state => state.refused)
  const blocked = useBenchmarkStore(state => state.blocked)
  const unfinished = useBenchmarkStore(state => state.unfinished)
  const { dispatched, refused: refusedCount, unsent } = bench.progress
  const toSend = unsent + refusedCount
  // One line per reason: a disabled team holds back every one of its cells for the same one.
  const blockedReasons = [...new Set(blocked.flatMap(cell => cell.reasons.map(r => r.message)))]
  const ready = bench.teams.length > 0 && bench.tasks.length > 0
  return (
    <section aria-label="Run" className="space-y-2 border-t border-border pt-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm" data-testid="bench-progress">
          <span className="font-medium">{dispatched}</span> dispatched
          {refusedCount > 0 && (
            <>
              {' '}
              · <span className="font-medium">{refusedCount}</span> refused
            </>
          )}{' '}
          · <span className="font-medium">{unsent}</span> not sent yet
        </p>
        <Button
          onClick={() => void checkPreflight()}
          loading={saving || preflightLoading}
          disabled={!ready || toSend === 0 || preflight !== null}
          data-testid="bench-run"
        >
          {toSend === 0
            ? 'Nothing new to run'
            : `Run ${toSend} new ${toSend === 1 ? 'job' : 'jobs'}`}
        </Button>
      </div>
      {!ready && (
        <p className="text-xs text-muted-foreground">Add at least one team and one task to run.</p>
      )}
      {preflight && preflight.benchmark_id === bench.benchmark_id && (
        <PreflightPanel preflight={preflight} />
      )}
      {unfinished > 0 && (
        <Alert variant="info" data-testid="bench-unfinished">
          Stopped with {unfinished} {unfinished === 1 ? 'job' : 'jobs'} still to try. Run again to
          continue: jobs already sent are not sent twice.
        </Alert>
      )}
      {blocked.length > 0 && (
        <Alert variant="error" data-testid="bench-blocked">
          <p className="font-medium">
            {blocked.length} {blocked.length === 1 ? 'job was' : 'jobs were'} not sent:
          </p>
          <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm">
            {blockedReasons.map(message => (
              <li key={message}>{message}</li>
            ))}
          </ul>
          <p className="mt-1 text-sm">
            Fix the cause, then run again; use a new benchmark where the other teams have started.
          </p>
        </Alert>
      )}
      {refused.length > 0 && (
        <Alert variant="error" data-testid="bench-refused">
          <p className="font-medium">The software factory refused {refused.length}:</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm">
            {refused.slice(0, 10).map(cell => (
              <li key={`${cell.task_id}/${cell.team}/${cell.trial ?? 1}`}>
                {cell.task_id} × {cell.team}:{' '}
                {refusalText(cell.disposition, cell.status, cell.message)}
              </li>
            ))}
          </ul>
          {refused.length > 10 && <p className="text-sm">…and {refused.length - 10} more.</p>}
          <p className="mt-1 text-sm">
            Fix what it says, then run again: refused jobs are retried. One that needs a new
            benchmark is refused again here.
          </p>
        </Alert>
      )}
    </section>
  )
}

/** What a refusal means, for the ones a person can fix. */
export function refusalText(
  disposition: string | null,
  status: number | null,
  message?: string | null
): string {
  const known: Record<string, string> = {
    issue_needs_team_run_label: 'the issue is closed or not labeled updraft:team-run',
    // Many causes: no such pool, no enabled agent, or one this workflow cannot run.
    invalid_team: 'Updraft cannot run this team in this workflow',
    invalid_team_run: 'Updraft refused the request as malformed',
    actor_not_allowed: 'the dispatching login is not allowed for this workflow',
    benchmark_workflow_not_found: 'the workflow is not a benchmark workflow in Updraft',
    base_unavailable: 'the commit the task started from is no longer available',
    unreachable: 'the software factory could not be reached'
  }
  const text =
    known[disposition ?? ''] ?? `${disposition ?? 'refused'}${status ? ` (${status})` : ''}`
  return message ? `${text}: ${message}` : text
}
