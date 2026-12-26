/**
 * Compare two attempts at the same task (#122): pick each side as a native
 * run, an Updraft job, or a benchmark case/arm/trial, and see identity,
 * starting revision, outcome and evidence level on each side. Mismatched or
 * unverifiable inputs are flagged by the server and no paired conclusion is
 * offered for them.
 */

import { useEffect, useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader } from '@readysetcloud/ui'
import { api } from '../api'
import type {
  TrajectoryAnalysisRequest,
  TrajectoryAttempt,
  TrajectoryComparison,
  TrajectorySideRef,
  TrajectorySource
} from '../api'
import type { AttachedTrace } from './TrajectoryTraceAttach'
import TrajectoryResult from './TrajectoryResult'
import { NO_FILTERS, type TrajectoryFilters } from './TrajectoryFilterExport'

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
    <div className="space-y-2 text-sm" data-testid={`trajectory-attempt-${identity.attempt_id}`}>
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

/** One side as the API names it: only the fields its source uses, blanks left out. */
function sideRef(value: TrajectorySideSelection): TrajectorySideRef {
  if (value.source !== 'benchmark') return { source: value.source, id: value.id || undefined }
  const trial = value.trial ? Number(value.trial) : undefined
  return {
    source: value.source,
    benchmark_id: value.benchmarkId || undefined,
    case_id: value.caseId || undefined,
    arm: value.arm || undefined,
    trial: Number.isNaN(trial) ? undefined : trial
  }
}

type Sides<T> = { left: T; right: T }

interface Compared {
  refs: Sides<TrajectorySideRef>
  result: TrajectoryComparison
}

const NO_TRACES: Sides<AttachedTrace | null> = { left: null, right: null }

export default function TrajectoryComparePanel({
  initialLeft = { source: 'run' },
  initialRight = { source: 'run' }
}: TrajectoryComparePanelProps) {
  const [left, setLeft] = useState<TrajectorySideSelection>(initialLeft)
  const [right, setRight] = useState<TrajectorySideSelection>(initialRight)
  const [compared, setCompared] = useState<Compared | null>(null)
  const [traces, setTraces] = useState(NO_TRACES)
  const [filters, setFilters] = useState<TrajectoryFilters>(NO_FILTERS)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // A new prefilled selection (two runs ticked in History) replaces the old.
  const initialKey = JSON.stringify([initialLeft, initialRight])
  useEffect(() => {
    const [nextLeft, nextRight] = JSON.parse(initialKey) as [
      TrajectorySideSelection,
      TrajectorySideSelection
    ]
    setLeft(nextLeft)
    setRight(nextRight)
    setCompared(null)
    setTraces(NO_TRACES)
    setFilters(NO_FILTERS)
  }, [initialKey])

  async function compare(nextLeft = left, nextRight = right, nextTraces = traces) {
    const refs = { left: sideRef(nextLeft), right: sideRef(nextRight) }
    // Traces and filters belong to one pair: a different pair starts without them.
    const samePair = compared !== null && JSON.stringify(compared.refs) === JSON.stringify(refs)
    if (nextTraces === traces && !samePair) {
      setTraces(NO_TRACES)
      setFilters(NO_FILTERS)
    } else {
      setTraces(nextTraces)
    }
    setCompared(null)
    setLoading(true)
    setError(null)
    const params = Object.fromEntries(
      (['left', 'right'] as const).flatMap(side =>
        Object.entries(refs[side])
          .filter(([, value]) => value !== undefined)
          .map(([key, value]) => [`${side}_${key}`, value])
      )
    )
    try {
      const result = await api.benchmarks.trajectoryCompare(
        params as unknown as Parameters<typeof api.benchmarks.trajectoryCompare>[0]
      )
      setCompared({ refs, result })
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
  }

  function swap() {
    setLeft(right)
    setRight(left)
    void compare(right, left, { left: traces.right, right: traces.left })
  }

  const result = compared?.result
  const request: TrajectoryAnalysisRequest | null = compared && {
    ...compared.refs,
    left_trace: traces.left?.text,
    right_trace: traces.right?.text,
    action_types: filters.actionType.trim()
      ? filters.actionType.split(',').map(type => type.trim())
      : undefined,
    file: filters.file.trim() || undefined,
    errors_only: filters.errorsOnly || undefined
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
          onClick={() => void compare()}
        >
          Compare
        </Button>
        {error && (
          <Alert variant="error" data-testid="trajectory-error">
            {error}
          </Alert>
        )}
        {result && request && (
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
            </div>
            <TrajectoryResult
              request={request}
              traces={traces}
              filters={filters}
              onTraces={setTraces}
              onFilters={setFilters}
              onSwap={swap}
            />
          </div>
        )}
      </CardBody>
    </Card>
  )
}
