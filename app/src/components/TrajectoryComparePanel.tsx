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
  TrajectoryAttempt,
  TrajectoryCompareParams,
  TrajectoryComparison,
  TrajectorySide,
  TrajectorySource
} from '../api'
import TrajectoryTraceAttach from './TrajectoryTraceAttach'
import TrajectoryMetricsTable from './TrajectoryMetricsTable'
import TrajectoryLanes from './TrajectoryLanes'
import TrajectoryFilterExport, {
  NO_FILTERS,
  type TrajectoryFilters
} from './TrajectoryFilterExport'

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

interface AttachedTrace {
  name: string
  text: string
}
type Traces = Partial<Record<TrajectorySide, AttachedTrace>>
/** What the lanes and metrics on screen were computed from. */
interface View {
  traces: Traces
  filters: TrajectoryFilters
}
type Selections = Record<TrajectorySide, TrajectorySideSelection>

const message = (caught: unknown) => (caught instanceof Error ? caught.message : String(caught))

function params(side: TrajectorySide, value: TrajectorySideSelection) {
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

const selectionParams = (selections: Selections) =>
  ({
    ...params('left', selections.left),
    ...params('right', selections.right)
  }) as unknown as TrajectoryCompareParams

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
      className="min-w-0 space-y-2 break-words text-sm"
      data-testid={`trajectory-attempt-${identity.attempt_id}`}
    >
      <p className="font-mono text-xs">{identity.attempt_id ?? 'unknown attempt'}</p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
        <dt className="text-muted-foreground">Task</dt>
        <dd>{identity.task_id ?? 'not recorded'}</dd>
        <dt className="text-muted-foreground">Arm</dt>
        <dd>
          {identity.arm ?? 'not recorded'}
          {identity.trial !== null ? ` · trial ${identity.trial}` : ''}
        </dd>
        <dt className="text-muted-foreground">Starting revision</dt>
        <dd className="font-mono text-xs">{attempt.starting_revision ?? 'not recorded'}</dd>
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
                <span className="font-mono text-xs text-muted-foreground">{step.source_id}</span>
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
  const [result, setResult] = useState<TrajectoryComparison | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // What is on screen: the selections it came from, which the pickers may since have left.
  const [compared, setCompared] = useState<Selections | null>(null)
  const [analysis, setAnalysis] = useState<TrajectoryAnalysis | null>(null)
  const [analysisError, setAnalysisError] = useState<string | null>(null)
  const [traces, setTraces] = useState<Traces>({})
  const [problems, setProblems] = useState<Partial<Record<TrajectorySide, string[]>>>({})
  /** Which comparison the filter controls belong to; a new one starts them afresh. */
  const [generation, setGeneration] = useState(0)
  // Answers for an earlier comparison are dropped. Changes to one comparison run in
  // turn, each on the last accepted view, so none overwrites another still in flight.
  const latest = useRef(0)
  const view = useRef<View>({ traces: {}, filters: NO_FILTERS })
  const queue = useRef(Promise.resolve())

  // A new prefilled selection (two runs ticked in History) replaces the old, and
  // drops what was shown and attached for it.
  const initialKey = JSON.stringify([initialLeft, initialRight])
  useEffect(() => {
    const [nextLeft, nextRight] = JSON.parse(initialKey) as [
      TrajectorySideSelection,
      TrajectorySideSelection
    ]
    setLeft(nextLeft)
    setRight(nextRight)
    latest.current += 1
    setResult(null)
    setError(null)
    setLoading(false)
  }, [initialKey])

  /**
   * Lanes, metrics and exports for a changed view. State changes only when the
   * server accepts it: a refused trace keeps whatever was shown before.
   */
  function analyze(
    selections: Selections,
    change: (current: View) => View,
    attaching?: TrajectorySide
  ) {
    const comparison = latest.current
    queue.current = queue.current.then(async () => {
      if (comparison !== latest.current) return
      const next = change(view.current)
      setAnalysisError(null)
      try {
        const answer = await api.benchmarks.trajectoryAnalyze({
          ...selectionParams(selections),
          left_trace: next.traces.left?.text,
          right_trace: next.traces.right?.text,
          action_types: next.filters.actionType ? [next.filters.actionType] : undefined,
          file: next.filters.file || undefined,
          errors_only: next.filters.errorsOnly
        })
        if (comparison !== latest.current) return
        if (attaching) {
          const refused = answer.attachments[attaching]?.errors ?? []
          setProblems(current => ({
            ...current,
            [attaching]: refused.map(e => `${e.code}: ${e.message}`)
          }))
          if (refused.length > 0) return
        }
        view.current = next
        setTraces(next.traces)
        setAnalysis(answer)
      } catch (caught) {
        if (comparison === latest.current) setAnalysisError(message(caught))
      }
    })
  }

  /** A fresh comparison, or (`keep`) the same one with its sides swapped. */
  async function compare(selections: Selections, keep?: View) {
    const comparison = ++latest.current
    setLoading(true)
    setError(null)
    try {
      const next = await api.benchmarks.trajectoryCompare(selectionParams(selections))
      if (comparison !== latest.current) return
      view.current = keep ?? { traces: {}, filters: NO_FILTERS }
      setResult(next)
      setCompared(selections)
      setAnalysis(null)
      setAnalysisError(null)
      setProblems({})
      setTraces(view.current.traces)
      if (!keep) setGeneration(current => current + 1)
      analyze(selections, current => current)
    } catch (caught) {
      if (comparison !== latest.current) return
      setResult(null)
      setError(message(caught))
    } finally {
      if (comparison === latest.current) setLoading(false)
    }
  }

  function swap() {
    if (!compared) return
    const swapped = { left: compared.right, right: compared.left }
    setLeft(swapped.left)
    setRight(swapped.right)
    // After any change still in flight, so that it is swapped too.
    queue.current = queue.current.then(() => {
      const { traces, filters } = view.current
      void compare(swapped, { traces: { left: traces.right, right: traces.left }, filters })
    })
  }

  async function attach(side: TrajectorySide, file: File) {
    if (!compared) return
    try {
      const trace = { name: file.name, text: await file.text() }
      analyze(
        compared,
        current => ({ ...current, traces: { ...current.traces, [side]: trace } }),
        side
      )
    } catch (caught) {
      setProblems(current => ({ ...current, [side]: [message(caught)] }))
    }
  }

  function remove(side: TrajectorySide) {
    if (!compared) return
    setProblems(current => ({ ...current, [side]: [] }))
    analyze(compared, current => ({
      ...current,
      traces: { ...current.traces, [side]: undefined }
    }))
  }

  const attachProps = (side: TrajectorySide) => ({
    side,
    name: traces[side]?.name ?? null,
    attachment: analysis?.attachments[side] ?? null,
    problems: problems[side] ?? [],
    onAttach: (file: File) => void attach(side, file),
    onProblem: (problem: string) => setProblems(current => ({ ...current, [side]: [problem] })),
    onRemove: () => remove(side)
  })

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
          onClick={() => void compare({ left, right })}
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
              <TrajectoryTraceAttach {...attachProps('left')} />
              <TrajectoryTraceAttach {...attachProps('right')} />
            </div>
            {analysisError && (
              <Alert variant="error" data-testid="trajectory-analysis-error">
                {analysisError}
              </Alert>
            )}
            {analysis && (
              <>
                <TrajectoryFilterExport
                  key={generation}
                  actionTypes={analysis.action_types}
                  counts={analysis.counts}
                  exports={analysis.exports}
                  onFilter={filters =>
                    compared && analyze(compared, current => ({ ...current, filters }))
                  }
                  onSwap={swap}
                />
                <TrajectoryLanes lanes={analysis.lanes} />
                <TrajectoryMetricsTable rows={analysis.metrics} />
              </>
            )}
          </div>
        )}
      </CardBody>
    </Card>
  )
}
