/**
 * Building a benchmark in the app: a new bench, then arms and cases added to it and
 * dispatched, from Updraft's catalog (what it can run).
 *
 * Every picker is filled from the catalog, so what can be chosen is what Updraft will
 * accept. The server keeps the rules a resumed run keeps: an arm's agent and a case's
 * grading never change once added, so this only ever adds.
 */

import { useEffect, useState, type FormEvent, type ReactNode } from 'react'
import {
  Alert,
  Button,
  Card,
  CardBody,
  CardHeader,
  Input,
  Select,
  StatusBadge
} from '@readysetcloud/ui'
import type {
  BenchCase,
  BenchmarkCatalog,
  BenchPreflight,
  BenchValidation,
  CatalogAgent,
  StoredBench
} from '../../api'
import { useBenchmarkStore } from '../../stores'

/** Where hidden tests usually live and how they run, offered as a starting point. */
export const DEFAULT_HIDDEN_PATHS = 'tests/hidden/'
export const DEFAULT_HIDDEN_COMMAND = 'sh tests/hidden/run.sh'

export function agentLabel(agent: CatalogAgent): string {
  return [agent.name, agent.model, agent.effort && `${agent.effort} effort`]
    .filter(Boolean)
    .join(' · ')
}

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
function useCatalog(): { catalog: BenchmarkCatalog | null; problem: ReactNode } {
  const catalog = useBenchmarkStore(state => state.catalog)
  const loading = useBenchmarkStore(state => state.catalogLoading)
  const error = useBenchmarkStore(state => state.catalogError)
  const loadCatalog = useBenchmarkStore(state => state.loadCatalog)
  useEffect(() => {
    if (!catalog && !loading && !error) void loadCatalog()
  }, [catalog, loading, error, loadCatalog])
  const problem = error ? (
    <Alert variant="error" data-testid="catalog-error">
      {error.code === 'updraft_unavailable'
        ? 'This Nimbus stack is not connected to the software factory, so it can show results but not build benchmarks. Deploy it with UPDRAFT_API_ID set.'
        : `The software factory's catalog could not be read: ${error.message}`}
    </Alert>
  ) : null
  return { catalog, problem }
}

function EditError() {
  const error = useBenchmarkStore(state => state.editError)
  if (!error) return null
  return (
    <Alert variant="error" data-testid="bench-edit-error">
      {error.message}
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
  onCreated: (runId: string) => void
  onCancel: () => void
}) {
  const { catalog, problem } = useCatalog()
  const createBench = useBenchmarkStore(state => state.createBench)
  const saving = useBenchmarkStore(state => state.saving)
  const [name, setName] = useState('')
  const [workflowId, setWorkflowId] = useState('')
  const [judge, setJudge] = useState('')
  const [actor, setActor] = useState('')
  const [trials, setTrials] = useState('1')

  const workflow =
    catalog?.workflows.find(w => w.id === workflowId) ?? catalog?.workflows[0] ?? null

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!workflow) return
    const runId = await createBench({
      ...(name.trim() ? { run_id: slug(name) } : {}),
      workflow: workflow.id,
      ...(actor || workflow.actors.length === 1 ? { actor: actor || workflow.actors[0] } : {}),
      trials: Number(trials),
      judge: judge || null
    })
    if (runId) onCreated(runId)
  }

  return (
    <Card data-testid="new-bench">
      <CardHeader>
        <h3 className="text-sm font-semibold">New benchmark</h3>
        <p className="text-xs text-muted-foreground">
          Pick what every arm is run through. Arms and cases are added next, and more can be added
          any time.
        </p>
      </CardHeader>
      <CardBody className="space-y-3">
        {problem}
        {catalog && catalog.workflows.length === 0 && (
          <Alert variant="info">
            The software factory has no workflow triggered by the <code>updraft:benchmark</code>{' '}
            label in {catalog.repository}.
          </Alert>
        )}
        {catalog && workflow && (
          <form className="grid grid-cols-1 gap-3 sm:grid-cols-2" onSubmit={submit}>
            <Input
              label="Name"
              placeholder="mistral-5 (optional)"
              hint={name.trim() ? `Run id: ${slug(name)}` : 'Leave empty for a generated id'}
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
              {catalog.workflows.map(w => (
                <option key={w.id} value={w.id}>
                  {w.id}
                </option>
              ))}
            </Select>
            <Select
              label="Judge"
              hint="Reviews every arm's change once against the issue's criteria"
              value={judge}
              onChange={event => setJudge(event.target.value)}
              data-testid="new-bench-judge"
            >
              <option value="">No judge</option>
              {workflow.judges.map(agent => (
                <option key={agent.name} value={agent.name}>
                  {agentLabel(agent)}
                </option>
              ))}
            </Select>
            <Input
              label="Trials per case"
              type="number"
              min={1}
              max={10}
              hint="1 is right for comparing arms; repeat only to measure consistency"
              value={trials}
              onChange={event => setTrials(event.target.value)}
              data-testid="new-bench-trials"
            />
            {workflow.actors.length > 1 && (
              <Select
                label="Dispatch as"
                hint="The login that applied the benchmark label to the issues"
                value={actor}
                onChange={event => setActor(event.target.value)}
                data-testid="new-bench-actor"
              >
                <option value="">Pick a login</option>
                {workflow.actors.map(login => (
                  <option key={login} value={login}>
                    {login}
                  </option>
                ))}
              </Select>
            )}
            <p className="text-xs text-muted-foreground sm:col-span-2">
              {catalog.repository} · config version {catalog.configVersion} (pinned for every arm)
            </p>
            <div className="sm:col-span-2">
              <EditError />
            </div>
            <div className="flex gap-2 sm:col-span-2">
              <Button type="submit" loading={saving} data-testid="new-bench-create">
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
  const { catalog, problem } = useCatalog()
  const workflow = catalog?.workflows.find(w => w.id === bench.workflow) ?? null
  // A run launched from a suite version has its plan frozen: nothing can be added (#96).
  const frozen = Boolean(bench.suite)
  return (
    <Card data-testid="bench-editor">
      <CardHeader>
        <h3 className="text-sm font-semibold">Build this benchmark</h3>
        <p className="text-xs text-muted-foreground">
          {bench.repository} · {bench.workflow} · config v{bench.config_version} ·{' '}
          {bench.judge ? `judged by ${bench.judge}` : 'no judge'} · {bench.trials}{' '}
          {bench.trials === 1 ? 'trial' : 'trials'} per case. A new arm runs every case; a new case
          runs on every arm.
        </p>
      </CardHeader>
      <CardBody className="space-y-4">
        {problem}
        <EditError />
        {bench.suite && (
          <Alert variant="info" data-testid="bench-frozen">
            Launched from suite {bench.suite.suite_id}@{bench.suite.revision} with manifest{' '}
            <code>{bench.manifest?.hash.replace(/^sha256:/, '').slice(0, 12)}</code>: its plan is
            frozen, so arms and cases cannot be added. Run resumes whatever was not dispatched.
            {bench.issue_drift?.length
              ? ` It ran issues that changed since capture (${bench.issue_drift.map(d => d.case).join(', ')}), so it compares with no other run.`
              : ''}
            {Object.keys(bench.task_unverified ?? {}).length
              ? ` Task text unverified for ${Object.keys(bench.task_unverified ?? {}).length} case(s) (${Object.keys(
                  bench.task_unverified ?? {}
                )
                  .sort()
                  .join(', ')}): descriptive only.`
              : ''}
          </Alert>
        )}
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <ArmsSection
            bench={bench}
            builders={workflow?.builders ?? []}
            ready={Boolean(catalog) && !frozen}
          />
          <CasesSection bench={bench} catalog={frozen ? null : catalog} />
        </div>
        <RunSection bench={bench} />
      </CardBody>
    </Card>
  )
}

function ArmsSection({
  bench,
  builders,
  ready
}: {
  bench: StoredBench
  builders: CatalogAgent[]
  ready: boolean
}) {
  const addArm = useBenchmarkStore(state => state.addArm)
  const saving = useBenchmarkStore(state => state.saving)
  const [agent, setAgent] = useState('')
  const [name, setName] = useState('')
  const chosen = builders.find(b => b.name === agent) ?? builders[0]
  const suggested = chosen
    ? slug(chosen.effort ? `${chosen.name}-${chosen.effort}` : chosen.name)
    : ''

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!chosen) return
    if (await addArm(slug(name) || suggested, chosen.name)) setName('')
  }

  return (
    <section aria-labelledby="arms-heading" className="space-y-2">
      <h4
        id="arms-heading"
        className="text-xs font-semibold uppercase tracking-wide text-muted-foreground"
      >
        Arms ({Object.keys(bench.arms).length})
      </h4>
      <ul className="space-y-1 text-sm" data-testid="bench-arms">
        {Object.entries(bench.arms).map(([arm, agentName]) => {
          const known = builders.find(b => b.name === agentName)
          return (
            <li key={arm}>
              <span className="font-medium">{arm}</span>{' '}
              <span className="text-muted-foreground">
                — {known ? agentLabel(known) : agentName}
              </span>
            </li>
          )
        })}
      </ul>
      {ready && builders.length > 0 && (
        <form
          className="grid grid-cols-1 gap-2 sm:grid-cols-[2fr_1fr_auto] sm:items-end"
          onSubmit={submit}
        >
          <Select
            label="Agent"
            value={chosen?.name ?? ''}
            onChange={event => setAgent(event.target.value)}
            data-testid="add-arm-agent"
          >
            {builders.map(b => (
              <option key={b.name} value={b.name}>
                {agentLabel(b)}
              </option>
            ))}
          </Select>
          <Input
            label="Arm name"
            placeholder={suggested}
            value={name}
            onChange={event => setName(event.target.value)}
            data-testid="add-arm-name"
          />
          <Button type="submit" variant="secondary" loading={saving} data-testid="add-arm">
            Add arm
          </Button>
        </form>
      )}
    </section>
  )
}

function CasesSection({
  bench,
  catalog
}: {
  bench: StoredBench
  catalog: BenchmarkCatalog | null
}) {
  const addCase = useBenchmarkStore(state => state.addCase)
  const refreshValidations = useBenchmarkStore(state => state.refreshValidations)
  const saving = useBenchmarkStore(state => state.saving)
  const used = new Set(bench.cases.map(c => c.issue))
  const validating = bench.cases.some(c => c.validation?.state === 'pending')
  // A validation takes minutes: look again now and then while one runs.
  useEffect(() => {
    if (!validating) return
    const timer = setInterval(() => void refreshValidations(), VALIDATION_POLL_MS)
    return () => clearInterval(timer)
  }, [validating, refreshValidations])
  const issues = (catalog?.issues ?? []).filter(issue => !used.has(issue.number))
  const [issue, setIssue] = useState('')
  const [caseId, setCaseId] = useState('')
  const [ref, setRef] = useState('')
  const [paths, setPaths] = useState(DEFAULT_HIDDEN_PATHS)
  const [command, setCommand] = useState(DEFAULT_HIDDEN_COMMAND)
  const [expected, setExpected] = useState('')
  const [tags, setTags] = useState('')
  const [baseSha, setBaseSha] = useState('')
  const baseOk = baseSha === '' || FULL_SHA.test(baseSha.trim())
  const chosen = issues.find(i => String(i.number) === issue) ?? issues[0]
  const suggested = chosen ? `issue-${chosen.number}` : ''

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!chosen) return
    const added = await addCase({
      id: slug(caseId) || suggested,
      issue: chosen.number,
      hidden_tests: ref
        ? {
            ref,
            paths: paths.split(/[\s,]+/).filter(Boolean),
            command,
            ...(expected ? { expectedTotal: Number(expected) } : {})
          }
        : null,
      tags: parseTags(tags),
      ...(baseSha.trim() ? { base_sha: baseSha.trim() } : {})
    })
    if (added) {
      setCaseId('')
      setIssue('')
      setRef('')
      setExpected('')
      setTags('')
      setBaseSha('')
    }
  }

  return (
    <section aria-labelledby="cases-heading-build" className="space-y-2">
      <h4
        id="cases-heading-build"
        className="text-xs font-semibold uppercase tracking-wide text-muted-foreground"
      >
        Cases ({bench.cases.length})
      </h4>
      {bench.cases.length > 0 && (
        <ul className="max-h-80 space-y-2 overflow-auto text-sm" data-testid="bench-cases">
          {bench.cases.map(c => (
            <li key={c.id} data-testid={`bench-case-${c.id}`}>
              <span className="font-medium">{c.id}</span>{' '}
              <span className="text-muted-foreground">
                — #{c.issue}
                {c.hidden_tests
                  ? ` · ${c.hidden_tests.ref.replace('refs/updraft/hidden/', '')}`
                  : ' · no hidden tests'}
                {c.hidden_tests?.expectedTotal ? ` (${c.hidden_tests.expectedTotal} tests)` : ''}
                {c.tags.length > 0 ? ` · ${c.tags.join(', ')}` : ''}
              </span>
              <CaseStart benchCase={c} />
              {c.hidden_tests?.expectedTotal ? <CaseValidation benchCase={c} /> : null}
            </li>
          ))}
        </ul>
      )}
      {catalog && issues.length === 0 && (
        <p className="text-xs text-muted-foreground">
          Every open issue labeled <code>updraft:benchmark</code> in {catalog.repository} is already
          a case. Label another to add it.
        </p>
      )}
      {catalog && chosen && (
        <form className="grid grid-cols-1 gap-2 sm:grid-cols-2" onSubmit={submit}>
          <Select
            label="Issue"
            value={String(chosen.number)}
            onChange={event => setIssue(event.target.value)}
            data-testid="add-case-issue"
          >
            {issues.map(i => (
              <option key={i.number} value={i.number}>
                #{i.number} {i.title}
              </option>
            ))}
          </Select>
          <Input
            label="Case id"
            placeholder={suggested}
            value={caseId}
            onChange={event => setCaseId(event.target.value)}
            data-testid="add-case-id"
          />
          <Select
            label="Hidden tests"
            hint={
              catalog.private
                ? 'A ref under refs/updraft/hidden/, pinned to its current commit'
                : 'The benchmark repository is public: hidden tests are refused'
            }
            value={ref}
            onChange={event => setRef(event.target.value)}
            data-testid="add-case-ref"
          >
            <option value="">None</option>
            {catalog.hiddenRefs.map(r => (
              <option key={r.ref} value={r.ref}>
                {r.ref.replace('refs/updraft/hidden/', '')} ({r.sha.slice(0, 7)})
              </option>
            ))}
          </Select>
          <Input
            label="Expected tests"
            type="number"
            min={1}
            hint="How many tests the suite has; needed to rank on hidden tests"
            value={expected}
            disabled={!ref}
            onChange={event => setExpected(event.target.value)}
            data-testid="add-case-expected"
          />
          {ref && (
            <>
              <Input
                label="Test paths"
                value={paths}
                onChange={event => setPaths(event.target.value)}
                data-testid="add-case-paths"
              />
              <Input
                label="Test command"
                value={command}
                onChange={event => setCommand(event.target.value)}
                data-testid="add-case-command"
              />
            </>
          )}
          <Input
            label="Base commit"
            placeholder="Optional: a full 40-character SHA"
            hint="Where every arm starts. Leave it empty to pin it when the case validates."
            value={baseSha}
            onChange={event => setBaseSha(event.target.value)}
            error={baseOk ? undefined : 'A full commit SHA: 40 hex characters'}
            data-testid="add-case-base"
          />
          <Input
            label="Tags"
            placeholder="payments, long-context"
            hint="Group cases in the report: domain, size, anything you want a rate for"
            value={tags}
            onChange={event => setTags(event.target.value)}
            data-testid="add-case-tags"
          />
          <div className="flex items-end">
            <Button
              type="submit"
              variant="secondary"
              loading={saving}
              disabled={!baseOk}
              data-testid="add-case"
            >
              Add case
            </Button>
          </div>
        </form>
      )}
    </section>
  )
}

/** How often a pending validation is read again. */
export const VALIDATION_POLL_MS = 15_000

const shortRef = (ref: string | null) => (ref && /^[0-9a-f]{40}$/.test(ref) ? ref.slice(0, 7) : ref)

/** What a case's validation says, in words, and the tone to show it in. */
export function validationText(
  validation: BenchValidation,
  expectedTotal: number
): { tone: 'success' | 'warning' | 'error' | 'neutral'; text: string } {
  if (validation.state === 'pending') return { tone: 'neutral', text: 'Validating…' }
  const result = validation.result
  if (!result) return { tone: 'error', text: 'Finished with no result' }
  if (!('reference' in result)) return { tone: 'error', text: `Could not run (${result.reason})` }
  const ref = result.reference
  switch (result.status) {
    case 'valid':
      return {
        tone: 'success',
        text: `Valid at base ${shortRef(validation.base)}: fails there, passes all ${expectedTotal} on the reference`
      }
    case 'passes_on_base':
      return { tone: 'error', text: 'Passes on the base already, so it grades nothing' }
    case 'fails_on_reference':
      return {
        tone: 'error',
        text: `Fails on the reference${ref.total !== undefined ? ` (${ref.passed ?? 0} of ${ref.total} passed)` : ''}`
      }
    case 'count_mismatch':
      return {
        tone: 'warning',
        text: `The reference ran ${ref.total} tests, not the expected ${expectedTotal}`
      }
    default:
      return { tone: 'error', text: 'Could not run the hidden tests; see the job log' }
  }
}

/** A case's validation: its last result, and a form to run one. */
function CaseValidation({ benchCase }: { benchCase: BenchCase }) {
  const validateCase = useBenchmarkStore(state => state.validateCase)
  const saving = useBenchmarkStore(state => state.saving)
  const validation = benchCase.validation
  const [open, setOpen] = useState(false)
  const pinned = benchCase.base_sha ?? null
  const [base, setBase] = useState(
    pinned ?? (validation?.base && !FULL_SHA.test(validation.base) ? validation.base : 'main')
  )
  // A validation holds only for the base and the hidden suite it ran.
  const applies =
    !validation ||
    ((!pinned || validation.base === pinned) &&
      (!validation.hidden_sha || validation.hidden_sha === benchCase.hidden_tests?.sha))
  const [reference, setReference] = useState('')
  const said = !validation
    ? null
    : applies
      ? validationText(validation, benchCase.hidden_tests!.expectedTotal!)
      : ({ tone: 'warning', text: 'For another base or suite: validate again' } as const)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (await validateCase(benchCase.id, base.trim(), reference.trim())) setOpen(false)
  }

  return (
    <div className="mt-1 space-y-1 pl-3" data-testid={`validation-${benchCase.id}`}>
      <div className="flex flex-wrap items-center gap-2">
        {said && (
          <StatusBadge tone={said.tone} data-testid={`validation-status-${benchCase.id}`}>
            {said.text}
          </StatusBadge>
        )}
        {validation && (
          <span className="text-xs text-muted-foreground">
            base {shortRef(validation.base)} · reference {shortRef(validation.reference)}
          </span>
        )}
        {validation?.state !== 'pending' && !open && (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setOpen(true)}
            data-testid={`validate-open-${benchCase.id}`}
          >
            {validation ? 'Validate again' : 'Validate'}
          </Button>
        )}
      </div>
      {validation?.state === 'finished' &&
        validation.result?.status === 'valid' &&
        applies &&
        !pinned && (
          <p
            className="text-xs text-muted-foreground"
            data-testid={`validation-scope-${benchCase.id}`}
          >
            Valid at base {shortRef(validation.base)}, but this case was dispatched before it was
            pinned, so its arms may have started elsewhere. Its results are descriptive only.
          </p>
        )}
      {open && (
        <form className="flex flex-wrap items-end gap-2" onSubmit={submit}>
          <Input
            label="Base"
            value={base}
            onChange={event => setBase(event.target.value)}
            disabled={pinned !== null}
            hint={
              pinned
                ? 'The commit this case is pinned to: every arm starts here'
                : 'Where every arm will start; the tests must fail here'
            }
          />
          <Input
            label="Reference"
            value={reference}
            onChange={event => setReference(event.target.value)}
            placeholder="solution/issue-17"
            hint="A known-good solution; they must pass here"
          />
          <Button
            type="submit"
            size="sm"
            loading={saving}
            disabled={!base.trim() || !reference.trim()}
            data-testid={`validate-run-${benchCase.id}`}
          >
            Run validation
          </Button>
          <Button type="button" variant="ghost" size="sm" onClick={() => setOpen(false)}>
            Cancel
          </Button>
        </form>
      )}
    </div>
  )
}

const FULL_SHA = /^[0-9a-f]{40}$/

/** Where the case's arms start: its pinned commit, or why its results are descriptive. */
function CaseStart({ benchCase }: { benchCase: BenchCase }) {
  return (
    <p
      className={`pl-3 text-xs ${benchCase.base_sha ? 'text-muted-foreground' : 'text-warning-600'}`}
      data-testid={`case-start-${benchCase.id}`}
    >
      {benchCase.base_sha
        ? `Every arm starts from ${benchCase.base_sha.slice(0, 7)}`
        : benchCase.hidden_tests?.expectedTotal
          ? 'Not pinned yet: a valid validation pins it to the base it ran on'
          : 'Not pinned: its results are descriptive only'}
    </p>
  )
}

/** A cost in dollars, or what is not known about it. */
export function usd(value: number | null): string {
  return value === null ? 'unknown' : `$${value.toFixed(2)}`
}

function minutes(ms: number | null): string {
  return ms === null ? '–' : `${Math.round(ms / 60000)} min`
}

const AVAILABILITY_TONE = { available: 'success', missing: 'error', unknown: 'neutral' } as const

/**
 * What a dispatch now would send, what it rests on and what it may cost: confirmed before
 * anything is sent. Blockers stop it; warnings must be confirmed.
 */
function PreflightPanel({ preflight }: { preflight: BenchPreflight }) {
  const dispatch = useBenchmarkStore(state => state.dispatch)
  const dismiss = useBenchmarkStore(state => state.dismissPreflight)
  const saving = useBenchmarkStore(state => state.saving)
  const [confirmed, setConfirmed] = useState(false)
  const { cells, sample, validation, availability, estimates, blockers, warnings } = preflight
  const hidden = Object.entries(validation.coverage)
    .filter(([status]) => status !== 'no_hidden_tests')
    .reduce((sum, [, n]) => sum + n, 0)
  const version = availability.config_version
  const total = estimates.total
  const blocked = blockers.length > 0
  const canSend = !blocked && cells.to_send > 0 && (warnings.length === 0 || confirmed) && !saving
  return (
    <div className="space-y-2 rounded border border-border p-3" data-testid="bench-preflight">
      <p className="text-sm font-medium">Before dispatching</p>
      <ul className="space-y-0.5 text-sm" data-testid="preflight-summary">
        <li>
          {cells.to_send} of {cells.total} {cells.total === 1 ? 'job' : 'jobs'} to send
          {cells.dispatched > 0 && ` (${cells.dispatched} already dispatched)`} · {sample.cases}{' '}
          {sample.cases === 1 ? 'case' : 'cases'} × {sample.arms}{' '}
          {sample.arms === 1 ? 'arm' : 'arms'}
          {sample.trials > 1 && ` × ${sample.trials} trials`}
        </li>
        <li>
          Validation: {validation.coverage.valid ?? 0} of {hidden} cases with hidden tests valid
        </li>
        <li>
          Config: pinned {version.pinned ?? 'active'}, Updraft on {version.active ?? 'unknown'}
          {availability.judge && ` · judge ${availability.judge}`}
        </li>
      </ul>
      <table className="w-full text-left text-sm" data-testid="preflight-estimates">
        <thead className="text-xs text-muted-foreground">
          <tr>
            <th className="pr-3 font-normal">Arm</th>
            <th className="pr-3 font-normal">Jobs</th>
            <th className="pr-3 font-normal">Est. cost</th>
            <th className="pr-3 font-normal">From</th>
            <th className="font-normal">Time p50 / p90</th>
          </tr>
        </thead>
        <tbody>
          {Object.entries(estimates.per_arm).map(([arm, row]) => (
            <tr key={arm} data-testid={`preflight-arm-${arm}`}>
              <td className="pr-3">
                {arm}{' '}
                <StatusBadge tone={AVAILABILITY_TONE[availability.arms[arm] ?? 'unknown']}>
                  {availability.arms[arm] ?? 'unknown'}
                </StatusBadge>
              </td>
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
            {total.unknown_arms.join(', ')}
          </>
        )}
        <span className="text-xs text-muted-foreground">
          {' '}
          · from the last {estimates.history_days} days of stored jobs
        </span>
      </p>
      {blocked && (
        <Alert variant="error" data-testid="preflight-blockers">
          <p className="font-medium">Nothing can be dispatched until these are fixed:</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm">
            {blockers.map(issue => (
              <li key={issue.code}>{issue.message}</li>
            ))}
          </ul>
        </Alert>
      )}
      {warnings.length > 0 && (
        <Alert variant="info" data-testid="preflight-warnings">
          <ul className="list-disc space-y-0.5 pl-5 text-sm">
            {warnings.map(issue => (
              <li key={issue.code}>{issue.message}</li>
            ))}
          </ul>
          {!blocked && (
            <label className="mt-2 flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                className="h-4 w-4 rounded border-border text-primary-600"
                checked={confirmed}
                onChange={event => setConfirmed(event.target.checked)}
                data-testid="preflight-confirm"
              />
              I’ve read these warnings and want to dispatch anyway
            </label>
          )}
        </Alert>
      )}
      <div className="flex gap-2">
        <Button
          size="sm"
          loading={saving}
          disabled={!canSend}
          onClick={() =>
            void dispatch({ plan: preflight.plan, acknowledge: preflight.acknowledge })
          }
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
  const unfinished = useBenchmarkStore(state => state.unfinished)
  const { dispatched, refused: refusedCount, unsent } = bench.progress
  const toSend = unsent + refusedCount
  const ready = Object.keys(bench.arms).length > 0 && bench.cases.length > 0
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
        <p className="text-xs text-muted-foreground">Add at least one arm and one case to run.</p>
      )}
      {preflight && preflight.run_id === bench.run_id && (
        <PreflightPanel
          key={`${preflight.plan}/${preflight.acknowledge ?? ''}`}
          preflight={preflight}
        />
      )}
      {unfinished > 0 && (
        <Alert variant="info" data-testid="bench-unfinished">
          Stopped with {unfinished} {unfinished === 1 ? 'job' : 'jobs'} still to try. Run again to
          continue: jobs already sent are not sent twice.
        </Alert>
      )}
      {refused.length > 0 && (
        <Alert variant="error" data-testid="bench-refused">
          <p className="font-medium">The software factory refused {refused.length}:</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm">
            {refused.slice(0, 10).map(cell => (
              <li key={`${cell.case_id}/${cell.arm}/${cell.trial ?? 1}`}>
                {cell.case_id} × {cell.arm}: {refusalText(cell.disposition, cell.status)}
              </li>
            ))}
          </ul>
          {refused.length > 10 && <p className="text-sm">…and {refused.length - 10} more.</p>}
          <p className="mt-1 text-sm">
            Fix what it says, then run again: refused jobs are retried.
          </p>
        </Alert>
      )}
    </section>
  )
}

/** What a refusal means, for the ones a person can fix. */
export function refusalText(disposition: string | null, status: number | null): string {
  const known: Record<string, string> = {
    issue_needs_benchmark_label:
      'the issue is closed or not labeled updraft:benchmark by the dispatching login',
    hidden_tests_need_private_repo: 'the benchmark repository must be private for hidden tests',
    actor_not_allowed: 'the dispatching login is not allowed for this workflow',
    invalid_benchmark_agent: 'that agent can no longer build for this workflow',
    invalid_benchmark_judge: 'the judge can no longer review this workflow',
    benchmark_identity_conflict: 'a job with this id was dispatched differently before',
    no_config: 'the pinned config version is gone',
    unreachable: 'the software factory could not be reached'
  }
  return known[disposition ?? ''] ?? `${disposition ?? 'refused'}${status ? ` (${status})` : ''}`
}
