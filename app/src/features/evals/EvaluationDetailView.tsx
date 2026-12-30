/**
 * Everything recorded about one evaluation, below its headline result: where
 * it came from, what exactly was run, each suite case's verdict, and a link to
 * every run it made.
 *
 * `EvalResultView` stays the compact grade/score/metrics card; this is the
 * full-width page body for the same evaluation, so a suite's case table has
 * room to be read. Everything here comes from the `EvaluationDetail` row
 * (`config` is the request as it was stored), so an evaluation started from
 * the CLI shows exactly as one started here.
 */

import { useEffect } from 'react'
import { Alert, Badge, Button, Card, CardBody, CardHeader, StatusBadge } from '@readysetcloud/ui'
import { useNotify } from '../../components/notify'
import { statusTone } from '../../components/status'
import type {
  AssertionVerdict,
  EvaluationDetail,
  EvaluationResult,
  EvaluationStoredConfig,
  RunRequest,
  StoredSuite,
  SuiteAssertion,
  SuiteCaseResult
} from '../../api'
import { evaluationHref, runHref } from '../../routing'
import { useMcpServerStore } from '../../stores'
import { CategoryBadge } from './CategoryBreakdown'
import EvaluationCost from './EvaluationCost'
import EvaluationTags from './EvaluationTags'

const SOURCE_LABELS: Record<string, string> = { cli: 'CLI', ui: 'Web UI', api: 'API' }

export function sourceLabel(source: string | null | undefined): string | null {
  if (!source) return null
  return SOURCE_LABELS[source] ?? source
}

const CASE_STATUS_LABELS: Record<string, string> = {
  passed: 'Pass',
  failed: 'Fail',
  error: 'Error',
  judge_error: 'Not judged'
}

export function caseStatus(status: string) {
  // A case that errored did not fail its criteria -- it never got judged on
  // them -- so it reads as needing attention, not as a failure.
  const tone = status === 'error' ? 'warning' : statusTone(status)
  return { label: CASE_STATUS_LABELS[status] ?? status, tone }
}

export function formatScore(value: number | null | undefined): string {
  return value === null || value === undefined ? '—' : value.toFixed(2)
}

function errorText(error: Record<string, unknown> | null): string | null {
  if (!error) return null
  if (typeof error.message === 'string' && error.message !== '') return error.message
  if (typeof error.code === 'string' && error.code !== '') return error.code
  return 'unknown error'
}

/** The absolute URL of this evaluation's page, for sharing. */
function shareableLink(evaluationId: string): string {
  const { origin, pathname } = window.location
  return `${origin}${pathname}${evaluationHref(evaluationId)}`
}

function CopyLinkButton({ evaluationId }: { evaluationId: string }) {
  const notify = useNotify()
  if (!navigator.clipboard) return null
  return (
    <Button
      variant="secondary"
      size="sm"
      data-testid="eval-copy-link"
      onClick={() => {
        navigator.clipboard.writeText(shareableLink(evaluationId)).then(
          () => notify('Link copied', { variant: 'success' }),
          () => notify('Could not copy the link', { variant: 'error' })
        )
      }}
    >
      Copy link
    </Button>
  )
}

/** One numbered run: a link when its run was recorded, red when it failed. */
interface RunSlot {
  label: string
  runId: string | null
  failed: boolean
  /** Shown when there is no run to open. */
  missing: string
}

function RunSlots({ slots }: { slots: RunSlot[] }) {
  return (
    <span className="flex flex-wrap gap-1">
      {slots.map((slot, index) => {
        const className = `px-1.5 py-0.5 rounded text-xs ${
          slot.failed ? 'bg-error-50 text-error-700' : 'bg-muted text-primary-700'
        }`
        if (!slot.runId) {
          return (
            <span key={index} className={`${className} opacity-60`} title={slot.missing}>
              {slot.label}
            </span>
          )
        }
        return (
          <a
            key={slot.runId}
            href={runHref(slot.runId)}
            className={`${className} hover:bg-primary-50`}
            title={`${slot.failed ? 'Failed run' : 'Run'} ${slot.runId} — open in History`}
          >
            {slot.label}
          </a>
        )
      })}
    </span>
  )
}

function successfulSlots(runIds: string[], label: (index: number) => string): RunSlot[] {
  return runIds.map((runId, index) => ({
    label: label(index),
    runId,
    failed: false,
    missing: ''
  }))
}

/**
 * A case's runs, one per repeat and labelled by repeat: a failed repeat keeps
 * its number (and its link, when its run was recorded) rather than the
 * successful ones being renumbered around it. Results stored before `repeats`
 * existed only know their successful runs, so those are listed in order.
 */
function repeatSlots(result: SuiteCaseResult): RunSlot[] {
  if (!result.repeats) return successfulSlots(result.run_ids, index => `#${index + 1}`)
  return result.repeats.map((repeat, index) => ({
    label: `#${index + 1}`,
    runId: repeat.run_id,
    failed: !repeat.ran,
    missing: `Repeat ${index + 1} failed before a run was recorded`
  }))
}

/**
 * Every run of a non-suite evaluation, numbered by its place in the batch.
 * `run_ids` holds the successful runs in order and each `failed_runs` entry
 * names its own place, so the failures go back where they ran and the
 * successes fill the rest. A failure keeps its link when its run was recorded
 * (older results never stored one).
 */
export function batchSlots(
  runIds: string[],
  failedRuns: EvaluationResult['failed_runs']
): RunSlot[] {
  const total = runIds.length + failedRuns.length
  const failedAt = new Map(failedRuns.map(failure => [failure.index, failure]))
  const placeable =
    failedAt.size === failedRuns.length &&
    failedRuns.every(failure => failure.index >= 0 && failure.index < total)
  const failedSlot = (index: number, runId: string | null | undefined): RunSlot => ({
    label: `Run ${index + 1}`,
    runId: runId ?? null,
    failed: true,
    missing: `Run ${index + 1} failed before it was recorded`
  })
  if (!placeable) {
    return [
      ...successfulSlots(runIds, index => `Run ${index + 1}`),
      ...failedRuns.map(failure => failedSlot(failure.index, failure.run_id))
    ]
  }
  const successes = runIds[Symbol.iterator]()
  return Array.from({ length: total }, (_, index) => {
    const failure = failedAt.get(index)
    if (failure) return failedSlot(index, failure.run_id)
    return {
      label: `Run ${index + 1}`,
      runId: successes.next().value ?? null,
      failed: false,
      missing: ''
    }
  })
}

/** A check as written in the suite: its type, then its fields (`contains {"value":"x"}`). */
export function describeAssertion(check: SuiteAssertion): string {
  const { type, ...fields } = check
  const shown = Object.fromEntries(
    Object.entries(fields).filter(([, value]) => value !== null && value !== undefined)
  )
  return Object.keys(shown).length ? `${type} ${JSON.stringify(shown)}` : type
}

/** One check that failed on at least one repeat, with the repeats it failed on. */
export interface FailedCheck {
  /** The check's place in the case's `assert:` list. */
  position: number
  type: string
  /** 1-based repeat numbers. */
  repeats: number[]
  /** The first failure's detail. */
  detail: string | null
}

/** A case's failed checks, one entry per check (not per repeat), in list order. */
export function failedChecks(result: SuiteCaseResult): FailedCheck[] {
  const byPosition = new Map<number, FailedCheck>()
  ;(result.repeats ?? []).forEach((repeat, repeatIndex) => {
    ;(repeat.assertions ?? []).forEach((verdict, position) => {
      if (verdict.passed) return
      const entry = byPosition.get(position)
      if (entry) entry.repeats.push(repeatIndex + 1)
      else
        byPosition.set(position, {
          position,
          type: verdict.type,
          repeats: [repeatIndex + 1],
          detail: verdict.detail
        })
    })
  })
  return [...byPosition.values()].sort((a, b) => a.position - b.position)
}

function VerdictLine({ verdict }: { verdict: AssertionVerdict }) {
  return (
    <li className={verdict.passed ? 'text-muted-foreground' : 'text-error-700'}>
      <span className="font-medium">{verdict.passed ? 'pass' : 'fail'}</span>{' '}
      <span className="font-mono">{verdict.type}</span>
      {verdict.detail && <span className="break-words"> — {verdict.detail}</span>}
    </li>
  )
}

/**
 * A case's assertion results: the tally, each failed check (with the repeats
 * it failed on), and every verdict of every repeat behind a disclosure.
 */
function Assertions({ result }: { result: SuiteCaseResult }) {
  const tally = result.assertions
  if (!tally) return <span className="text-muted-foreground">—</span>
  const failed = failedChecks(result)
  const repeats = result.repeats ?? []
  return (
    <div className="space-y-1" data-testid={`eval-case-${result.id}-assertions`}>
      <p className={tally.failed ? 'text-error-700' : 'text-muted-foreground'}>
        {tally.passed}/{tally.total} passed
      </p>
      {failed.length > 0 && (
        <ul className="space-y-0.5">
          {failed.map(check => (
            <li key={check.position} className="text-error-700">
              <span className="font-mono">{check.type}</span>
              {repeats.length > 1 && (
                <span>
                  {' '}
                  (repeat{check.repeats.length > 1 ? 's' : ''} {check.repeats.join(', ')} of{' '}
                  {repeats.length})
                </span>
              )}
              {check.detail && <span className="break-words">: {check.detail}</span>}
            </li>
          ))}
        </ul>
      )}
      <details>
        <summary className="cursor-pointer">By repeat</summary>
        <ol className="mt-1 space-y-1">
          {repeats.map((repeat, index) => (
            <li key={index}>
              <span className="font-medium">#{index + 1}</span>
              {repeat.assertions ? (
                <ul className="ml-3">
                  {repeat.assertions.map((verdict, position) => (
                    <VerdictLine key={position} verdict={verdict} />
                  ))}
                </ul>
              ) : (
                <span className="text-muted-foreground"> did not run</span>
              )}
            </li>
          ))}
        </ol>
      </details>
    </div>
  )
}

function SuiteCases({ cases, suite }: { cases: SuiteCaseResult[]; suite?: StoredSuite }) {
  const definitions = new Map((suite?.cases ?? []).map(definition => [definition.id, definition]))
  const anyAssertions = cases.some(result => result.assertions)
  return (
    <section aria-labelledby="eval-cases-heading" data-testid="eval-cases">
      <h3 id="eval-cases-heading" className="text-sm font-semibold text-foreground mb-2">
        Cases
      </h3>
      <div className="overflow-x-auto">
        <table className="min-w-full text-sm">
          <thead>
            <tr className="text-left text-xs text-muted-foreground border-b border-border">
              <th className="py-2 pr-3">Case</th>
              <th className="py-2 pr-3">Result</th>
              <th className="py-2 pr-3">Score</th>
              <th className="py-2 pr-3">Repeats</th>
              {anyAssertions && <th className="py-2 pr-3">Assertions</th>}
              <th className="py-2 pr-3">Judge</th>
              <th className="py-2">Runs</th>
            </tr>
          </thead>
          <tbody>
            {cases.map(result => {
              const status = caseStatus(result.status)
              const definition = definitions.get(result.id)
              const problem = errorText(result.error)
              return (
                <tr
                  key={result.id}
                  className="border-b border-border align-top"
                  data-testid={`eval-case-${result.id}`}
                >
                  <td className="py-2 pr-3">
                    <span className="font-mono text-xs text-foreground">{result.id}</span>
                    {result.category && (
                      <div className="mt-1">
                        <CategoryBadge category={result.category} source={result.category_source} />
                      </div>
                    )}
                    {definition && (
                      <details className="mt-1 text-xs text-muted-foreground">
                        <summary className="cursor-pointer text-muted-foreground">Case</summary>
                        <dl className="mt-1 space-y-1 max-w-md">
                          <dt className="font-medium">Input</dt>
                          <dd className="whitespace-pre-wrap">{definition.input}</dd>
                          {definition.expected && (
                            <>
                              <dt className="font-medium">Expected</dt>
                              <dd className="whitespace-pre-wrap">{definition.expected}</dd>
                            </>
                          )}
                          {definition.criteria && (
                            <>
                              <dt className="font-medium">Criteria</dt>
                              <dd className="whitespace-pre-wrap">{definition.criteria}</dd>
                            </>
                          )}
                          {definition.assert && definition.assert.length > 0 && (
                            <>
                              <dt className="font-medium">Assertions</dt>
                              <dd>
                                <ul className="font-mono break-words">
                                  {definition.assert.map((check, position) => (
                                    <li key={position}>{describeAssertion(check)}</li>
                                  ))}
                                </ul>
                              </dd>
                            </>
                          )}
                        </dl>
                      </details>
                    )}
                  </td>
                  <td className="py-2 pr-3">
                    <StatusBadge tone={status.tone} role={undefined}>
                      {status.label}
                    </StatusBadge>
                  </td>
                  <td className="py-2 pr-3 font-mono text-xs">{formatScore(result.score)}</td>
                  <td className="py-2 pr-3 font-mono text-xs text-muted-foreground">
                    {result.scores.map(formatScore).join(' · ') || '—'}
                  </td>
                  {anyAssertions && (
                    <td className="py-2 pr-3 text-xs max-w-md">
                      <Assertions result={result} />
                    </td>
                  )}
                  <td className="py-2 pr-3 text-xs text-muted-foreground max-w-md">
                    {result.judged === false && <p>Not judged: scored by its assertions.</p>}
                    {problem && <p className="text-error-700">{problem}</p>}
                    {result.reasoning && <p className="whitespace-pre-wrap">{result.reasoning}</p>}
                  </td>
                  <td className="py-2">
                    <RunSlots slots={repeatSlots(result)} />
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </section>
  )
}

function ConfigRow({ label, value }: { label: string; value: string | null | undefined }) {
  if (value === null || value === undefined || value === '') return null
  return (
    <div className="min-w-0">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="text-sm text-foreground whitespace-pre-wrap break-words">{value}</dd>
    </div>
  )
}

/** A run config's MCP servers by name, falling back to the id (a deleted server). */
function McpServersRow({ ids }: { ids: string[] }) {
  const servers = useMcpServerStore(state => state.servers)
  const loadServers = useMcpServerStore(state => state.loadServers)

  useEffect(() => {
    void loadServers()
  }, [loadServers])

  const names = ids.map(id => servers.find(server => server.id === id)?.name ?? id)
  return <ConfigRow label="MCP servers" value={names.join(', ')} />
}

function inferenceSummary(run: RunRequest): string | null {
  const inference = run.inference
  if (!inference) return null
  const parts = Object.entries(inference)
    .filter(([, value]) => value !== null && value !== undefined)
    .map(([key, value]) => `${key}=${String(value)}`)
  return parts.length ? parts.join(', ') : null
}

function Configuration({ config }: { config: EvaluationStoredConfig }) {
  const run = config.run_config
  const suite = config.suite
  return (
    <section aria-labelledby="eval-config-heading" data-testid="eval-config">
      <h3 id="eval-config-heading" className="text-sm font-semibold text-foreground mb-2">
        Configuration
      </h3>
      <dl className="grid grid-cols-1 md:grid-cols-2 gap-3">
        {run && (
          <>
            <ConfigRow
              label="Model"
              value={`${run.model_id}${run.provider ? ` (${run.provider})` : ''}`}
            />
            <ConfigRow label="Toolset" value={run.toolset ?? null} />
            {run.mcp_servers && run.mcp_servers.length > 0 && (
              <McpServersRow ids={run.mcp_servers} />
            )}
            <ConfigRow label="Inference" value={inferenceSummary(run)} />
            <ConfigRow
              label="Guardrail"
              value={run.guardrail ? `${run.guardrail.id} (${run.guardrail.version})` : null}
            />
            <ConfigRow label="System prompt" value={run.system_prompt ?? null} />
            {!suite && <ConfigRow label="User prompt" value={run.user_prompt} />}
          </>
        )}
        {suite ? (
          <ConfigRow
            label="Suite"
            value={`${suite.name ?? 'Unnamed'} — ${suite.cases.length} cases × ${suite.repeats} repeats, passing at ${suite.pass_threshold}`}
          />
        ) : (
          <ConfigRow label="Runs" value={String(config.n)} />
        )}
        <ConfigRow
          label="Judge"
          value={`${config.grader.model_id}${config.grader.provider ? ` (${config.grader.provider})` : ''}`}
        />
        <ConfigRow label="Judge system prompt" value={config.grader.system_prompt} />
        <ConfigRow label="Rubric" value={config.rubric} />
      </dl>
    </section>
  )
}

interface EvaluationDetailViewProps {
  evaluation: EvaluationDetail
  /** The result to show — the live one while following, else the row's. */
  result: EvaluationResult | null
  /** Told when a tag chip is clicked, to narrow the list to that tag. */
  onSelectTag?: (tag: string) => void
}

export default function EvaluationDetailView({
  evaluation,
  result,
  onSelectTag
}: EvaluationDetailViewProps) {
  const source = sourceLabel(evaluation.source ?? evaluation.config.source)
  const runSlots = result
    ? batchSlots(result.run_ids, result.failed_runs)
    : successfulSlots(evaluation.run_ids, index => `Run ${index + 1}`)
  return (
    <Card role="region" aria-labelledby="eval-detail-heading" data-testid="eval-detail">
      <CardHeader className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <h2 id="eval-detail-heading" className="card-title">
            {evaluation.config.suite?.name ?? `${evaluation.kind} evaluation`}
          </h2>
          {source && (
            <Badge variant="primary" data-testid="eval-detail-source">
              {source}
            </Badge>
          )}
          <EvaluationTags tags={evaluation.tags} testId="eval-detail-tags" onSelect={onSelectTag} />
          <span className="font-mono text-xs text-muted-foreground">{evaluation.id}</span>
        </div>
        <CopyLinkButton evaluationId={evaluation.id} />
      </CardHeader>

      <CardBody className="space-y-5">
        {result?.truncated && (
          <Alert variant="info">
            Some of the judge&apos;s reasoning was shortened to fit the stored result.
          </Alert>
        )}

        {result?.cases && result.cases.length > 0 && (
          <SuiteCases cases={result.cases} suite={evaluation.config.suite} />
        )}

        <EvaluationCost result={result} />

        <Configuration config={evaluation.config} />

        {!result?.cases && runSlots.length > 0 && (
          <section aria-labelledby="eval-runs-heading" data-testid="eval-runs">
            <h3 id="eval-runs-heading" className="text-sm font-semibold text-foreground mb-2">
              Runs
            </h3>
            <RunSlots slots={runSlots} />
          </section>
        )}
      </CardBody>
    </Card>
  )
}
