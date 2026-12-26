/**
 * Compare two attempts at the same task (#122): pick each side as a native
 * run, an Updraft job, or a benchmark case/arm/trial, and see identity,
 * starting revision, outcome and evidence level on each side. Mismatched or
 * unverifiable inputs are flagged by the server and no paired conclusion is
 * offered for them.
 */

import { useEffect, useRef, useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader } from '@readysetcloud/ui'
import { api } from '../api'
import type {
  TrajectoryAnalysis,
  TrajectoryAnalyzeRequest,
  TrajectoryAttempt,
  TrajectoryComparison,
  TrajectoryFilters,
  TrajectorySource
} from '../api'
import TrajectoryTraceAttach from './TrajectoryTraceAttach'
import TrajectoryMetricsTable from './TrajectoryMetricsTable'
import TrajectoryLanes from './TrajectoryLanes'
import TrajectoryFilterExport, { NO_FILTERS } from './TrajectoryFilterExport'

export interface TrajectorySideSelection {
  source: TrajectorySource
  id?: string
  benchmarkId?: string
  caseId?: string
  arm?: string
  trial?: string
}

export interface TrajectoryComparePanelProps {
  initialLeft?: TrajectorySideSelection
  initialRight?: TrajectorySideSelection
}

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm w-full'

type Side = 'left' | 'right'
type Attachment = { name: string; text: string } | null
type Traces = Record<Side, Attachment>

/** One compared pair and what the user has done with it since. */
interface Session {
  /** A fresh compare, which resets the filter form; a swap keeps it. */
  compared: number
  /** Changes when the lanes' events do, so a row selection never outlives them. */
  events: number
  left: TrajectorySideSelection
  right: TrajectorySideSelection
  comparison: TrajectoryComparison
  traces: Traces
  filters: TrajectoryFilters
  analysis: TrajectoryAnalysis | null
  share: TrajectoryAnalysis['share']
  copied: boolean
}

const NO_TRACES: Traces = { left: null, right: null }
const NO_PROBLEMS: Record<Side, string[]> = { left: [], right: [] }

function analysisRequest(
  { comparison, traces, filters }: Pick<Session, 'comparison' | 'traces' | 'filters'>,
  extra: Pick<TrajectoryAnalyzeRequest, 'share_base_url' | 'export'> = {}
): TrajectoryAnalyzeRequest {
  const attempts = comparison.attempts.map(attempt => ({
    ...attempt,
    // Tool output can be large and the analysis never reads it.
    steps: attempt.steps.map(step => ({ ...step, output: undefined }))
  })) as unknown as TrajectoryComparison['attempts']
  return {
    attempts,
    flags: comparison.flags,
    paired_conclusion: comparison.paired_conclusion,
    traces: { left: traces.left?.text ?? null, right: traces.right?.text ?? null },
    filters,
    ...extra
  }
}

function download(format: 'json' | 'html', content: string) {
  const type = format === 'json' ? 'application/json' : 'text/html'
  const url = URL.createObjectURL(new Blob([content], { type }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `trajectory-comparison.${format}`
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}

function message(caught: unknown): string {
  return caught instanceof Error ? caught.message : String(caught)
}

function SidePicker({
  label,
  side,
  value,
  onChange
}: {
  label: string
  side: 'left' | 'right'
  value: TrajectorySideSelection
  onChange: (value: TrajectorySideSelection) => void
}) {
  const set = (patch: Partial<TrajectorySideSelection>) => onChange({ ...value, ...patch })
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium">{label}</legend>
      <label className="flex flex-col gap-1 text-sm">
        <span>Source</span>
        <select
          className={inputClass}
          data-testid={`trajectory-${side}-source`}
          value={value.source}
          onChange={event => set({ source: event.target.value as TrajectorySource })}
        >
          <option value="run">Native run</option>
          <option value="job">Updraft job</option>
          <option value="benchmark">Benchmark case / arm / trial</option>
        </select>
      </label>
      {value.source !== 'benchmark' ? (
        <label className="flex flex-col gap-1 text-sm">
          <span>{value.source === 'run' ? 'Run id' : 'Job id (stack#jobId)'}</span>
          <input
            className={inputClass}
            data-testid={`trajectory-${side}-id`}
            value={value.id ?? ''}
            onChange={event => set({ id: event.target.value })}
          />
        </label>
      ) : (
        <>
          {(
            [
              ['Benchmark id', 'benchmarkId'],
              ['Case id', 'caseId'],
              ['Arm', 'arm'],
              ['Trial', 'trial']
            ] as const
          ).map(([fieldLabel, field]) => (
            <label key={field} className="flex flex-col gap-1 text-sm">
              <span>{fieldLabel}</span>
              <input
                className={inputClass}
                data-testid={`trajectory-${side}-${field}`}
                inputMode={field === 'trial' ? 'numeric' : undefined}
                value={value[field] ?? ''}
                onChange={event => set({ [field]: event.target.value })}
              />
            </label>
          ))}
        </>
      )}
    </fieldset>
  )
}

function AttemptView({ attempt }: { attempt: TrajectoryAttempt }) {
  const identity = attempt.identity
  return (
    <div
      className="min-w-0 space-y-2 text-sm"
      data-testid={`trajectory-attempt-${identity.attempt_id}`}
    >
      <p className="break-all font-mono text-xs">{identity.attempt_id ?? 'unknown attempt'}</p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
        <dt className="text-muted-foreground">Task</dt>
        <dd>{identity.task_id ?? 'not recorded'}</dd>
        <dt className="text-muted-foreground">Arm</dt>
        <dd>
          {identity.arm ?? 'not recorded'}
          {identity.trial !== null ? ` · trial ${identity.trial}` : ''}
        </dd>
        <dt className="text-muted-foreground">Starting revision</dt>
        <dd className="break-all font-mono text-xs">
          {attempt.starting_revision ?? 'not recorded'}
        </dd>
        <dt className="text-muted-foreground">Outcome</dt>
        <dd>{attempt.outcome.outcome_class}</dd>
        <dt className="text-muted-foreground">Evidence</dt>
        <dd>{attempt.evidence_level.replace('_', ' ')}</dd>
        {attempt.credited_step && (
          <>
            <dt className="text-muted-foreground">Credited step</dt>
            <dd>
              {attempt.credited_step.kind} · {attempt.credited_step.model ?? 'model not recorded'}
            </dd>
          </>
        )}
      </dl>
      {attempt.steps.length > 0 ? (
        <ol className="space-y-1">
          {attempt.steps.map(step => (
            <li key={step.index} className="flex flex-wrap gap-2">
              <span className="text-muted-foreground">{step.index + 1}.</span>
              <span>{step.name ?? step.kind ?? 'step'}</span>
              {step.model && <span className="text-muted-foreground">{step.model}</span>}
              {step.credited && <span className="font-medium">credited</span>}
              {step.source_id && (
                <span className="break-all font-mono text-xs text-muted-foreground">
                  {step.source_id}
                </span>
              )}
              {step.missing_fields.length > 0 && (
                <span className="text-xs text-muted-foreground">
                  missing: {step.missing_fields.join(', ')}
                </span>
              )}
            </li>
          ))}
        </ol>
      ) : (
        <p className="text-muted-foreground">No recorded steps or calls for this attempt.</p>
      )}
      {attempt.missing_fields.length > 0 && (
        <p className="text-xs text-muted-foreground">
          Not recorded: {attempt.missing_fields.join(', ')}
        </p>
      )}
    </div>
  )
}

export default function TrajectoryComparePanel({
  initialLeft = { source: 'run' },
  initialRight = { source: 'run' }
}: TrajectoryComparePanelProps) {
  const [left, setLeft] = useState<TrajectorySideSelection>(initialLeft)
  const [right, setRight] = useState<TrajectorySideSelection>(initialRight)
  const [view, setView] = useState<Session | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [analysisError, setAnalysisError] = useState<string | null>(null)
  const [problems, setProblems] = useState(NO_PROBLEMS)

  // Actions run one at a time, each on what the one before it left.
  const session = useRef<Session | null>(null)
  const queue = useRef(Promise.resolve())

  function commit(next: Session | null) {
    session.current = next
    setView(next)
  }

  function enqueue(action: (current: Session) => Promise<void>) {
    queue.current = queue.current.then(async () => {
      if (!session.current) return
      setAnalysisError(null)
      try {
        await action(session.current)
      } catch (caught) {
        setAnalysisError(message(caught))
      }
    })
  }

  const analyze = (next: Session, extra?: Parameters<typeof analysisRequest>[1]) =>
    api.benchmarks.trajectoryAnalyze(analysisRequest(next, extra))

  // A new prefilled selection (two runs ticked in History) replaces the old.
  const initialKey = JSON.stringify([initialLeft, initialRight])
  useEffect(() => {
    const [nextLeft, nextRight] = JSON.parse(initialKey) as [
      TrajectorySideSelection,
      TrajectorySideSelection
    ]
    setLeft(nextLeft)
    setRight(nextRight)
  }, [initialKey])

  function params(side: 'left' | 'right', value: TrajectorySideSelection) {
    const trial = value.trial ? Number(value.trial) : undefined
    return {
      [`${side}_source`]: value.source,
      ...(value.source === 'benchmark'
        ? {
            [`${side}_benchmark_id`]: value.benchmarkId || undefined,
            [`${side}_case_id`]: value.caseId || undefined,
            [`${side}_arm`]: value.arm || undefined,
            [`${side}_trial`]: Number.isNaN(trial) ? undefined : trial
          }
        : { [`${side}_id`]: value.id || undefined })
    }
  }

  /** Fetch a pair and analyze it. `keep` carries traces and filters through a swap. */
  function compare(
    nextLeft: TrajectorySideSelection,
    nextRight: TrajectorySideSelection,
    keep?: Pick<Session, 'compared' | 'traces' | 'filters'>
  ) {
    setLoading(true)
    queue.current = queue.current.then(async () => {
      setError(null)
      setAnalysisError(null)
      setProblems(NO_PROBLEMS)
      const previous = session.current
      let next: Session
      try {
        const comparison = await api.benchmarks.trajectoryCompare({
          ...params('left', nextLeft),
          ...params('right', nextRight)
        } as unknown as Parameters<typeof api.benchmarks.trajectoryCompare>[0])
        next = {
          compared: keep?.compared ?? (previous?.compared ?? 0) + 1,
          events: (previous?.events ?? 0) + 1,
          left: nextLeft,
          right: nextRight,
          comparison,
          traces: keep?.traces ?? NO_TRACES,
          filters: keep?.filters ?? NO_FILTERS,
          analysis: null,
          share: null,
          copied: false
        }
      } catch (caught) {
        commit(null)
        setError(message(caught))
        setLoading(false)
        return
      }
      try {
        next = { ...next, analysis: await analyze(next) }
      } catch (caught) {
        setAnalysisError(message(caught))
      }
      commit(next)
      setLoading(false)
    })
  }

  function attach(side: Side, attachment: Attachment) {
    enqueue(async current => {
      const next = {
        ...current,
        events: current.events + 1,
        traces: { ...current.traces, [side]: attachment }
      }
      const analysis = await analyze(next)
      const verdict = analysis.traces[side]
      // A refused file leaves what was attached before in place.
      const refused = verdict !== null && !verdict.ok
      setProblems(all => ({
        ...all,
        [side]: refused ? verdict.errors.map(e => `${e.code}: ${e.message}`) : []
      }))
      if (!refused) commit({ ...next, analysis, share: null })
    })
  }

  function filter(filters: TrajectoryFilters) {
    enqueue(async current => {
      const next = { ...current, filters, share: null }
      commit({ ...next, analysis: await analyze(next) })
    })
  }

  function swap() {
    const current = session.current
    if (!current) return
    setLeft(current.right)
    setRight(current.left)
    compare(current.right, current.left, {
      compared: current.compared,
      traces: { left: current.traces.right, right: current.traces.left },
      filters: current.filters
    })
  }

  function copyLink() {
    enqueue(async current => {
      const { share } = await analyze(current, {
        share_base_url: window.location.origin + window.location.pathname
      })
      const linked = share?.url ? { ...share, url: `${share.url}#/history` } : share
      let copied = false
      if (linked?.url && navigator.clipboard) {
        // A denied clipboard leaves the link on screen to be copied by hand.
        copied = await navigator.clipboard.writeText(linked.url).then(
          () => true,
          () => false
        )
      }
      commit({ ...current, share: linked, copied })
    })
  }

  function exportAs(format: 'json' | 'html') {
    enqueue(async current => {
      const analysis = await analyze(current, { export: format })
      if (analysis.export) download(format, analysis.export.content)
    })
  }

  const result = view?.comparison ?? null
  const analysis = view?.analysis ?? null

  function attachment(side: Side) {
    const attached = view?.traces[side]
    const verdict = analysis?.traces[side]
    return attached && verdict ? { name: attached.name, result: verdict } : null
  }

  return (
    <Card role="region" aria-labelledby="trajectory-compare-heading">
      <CardHeader>
        <h2 id="trajectory-compare-heading" className="card-title">
          Compare attempts
        </h2>
      </CardHeader>
      <CardBody className="space-y-4">
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <SidePicker label="First attempt" side="left" value={left} onChange={setLeft} />
          <SidePicker label="Second attempt" side="right" value={right} onChange={setRight} />
        </div>
        <Button
          variant="secondary"
          size="sm"
          loading={loading}
          loadingLabel="Loading…"
          data-testid="trajectory-compare-btn"
          onClick={() => compare(left, right)}
        >
          Compare
        </Button>
        {error && (
          <Alert variant="error" data-testid="trajectory-error">
            {error}
          </Alert>
        )}
        {result && (
          <div className="space-y-4" data-testid="trajectory-result">
            {result.flags.map(flag => (
              <Alert
                key={flag.code + flag.message}
                variant={flag.severity === 'mismatch' ? 'error' : 'info'}
              >
                {flag.message}
              </Alert>
            ))}
            <p className="text-sm" data-testid="trajectory-conclusion">
              {result.paired_conclusion.allowed
                ? `Paired conclusion supported: ${result.paired_conclusion.level.replace('_', ' ')}.`
                : 'No paired conclusion is supported for this pair.'}
            </p>
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              <AttemptView attempt={result.attempts[0]} />
              <AttemptView attempt={result.attempts[1]} />
              {(['left', 'right'] as const).map(side => (
                <TrajectoryTraceAttach
                  key={`${view?.compared}-${side}`}
                  side={side}
                  attached={attachment(side)}
                  problems={problems[side]}
                  onAttach={(name, text) => attach(side, { name, text })}
                  onRemove={() => attach(side, null)}
                />
              ))}
            </div>
            {analysisError && (
              <Alert variant="error" data-testid="trajectory-analysis-error">
                {analysisError}
              </Alert>
            )}
            {view && analysis && (
              <>
                <TrajectoryFilterExport
                  key={`tools-${view.compared}`}
                  counts={analysis.counts}
                  share={view.share}
                  onFilter={filter}
                  onSwap={swap}
                  onCopyLink={copyLink}
                  onExport={exportAs}
                />
                {view.copied && view.share && <p className="text-sm">Link copied.</p>}
                <TrajectoryLanes
                  key={`lanes-${view.events}`}
                  alignment={analysis.alignment}
                  visibleRows={analysis.visible_rows}
                />
                <TrajectoryMetricsTable rows={analysis.metrics} />
              </>
            )}
          </div>
        )}
      </CardBody>
    </Card>
  )
}
