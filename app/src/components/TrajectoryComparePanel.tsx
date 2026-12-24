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
import type { TrajectoryAttempt, TrajectoryComparison, TrajectorySource } from '../api'
import {
  EVIDENCE_LABEL,
  MAX_TRACE_BYTES,
  exampleTrace,
  validateTrace,
  type TraceAttempt,
  type TraceIssue,
  type TraceValidation
} from '../lib/trajectoryTrace'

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

function attemptIdentifiers(attempt: TrajectoryAttempt | undefined): TraceAttempt {
  if (!attempt) return {}
  const id = attempt.identity.attempt_id ?? ''
  const [stack, jobId] = id.includes('#') ? id.split('#', 2) : [undefined, id || undefined]
  return {
    job_id: jobId,
    stack,
    case_id: attempt.identity.task_id ?? undefined,
    trial: attempt.identity.trial ?? undefined,
    revision: attempt.starting_revision ?? undefined
  }
}

function downloadExample() {
  const blob = new Blob([JSON.stringify(exampleTrace(), null, 2)], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = 'example-trajectory-trace.json'
  link.click()
  URL.revokeObjectURL(url)
}

function TraceAttachment({
  side,
  attempt,
  attachment,
  onChange
}: {
  side: 'left' | 'right'
  attempt: TrajectoryAttempt | undefined
  attachment: TraceValidation | null
  onChange: (value: TraceValidation | null) => void
}) {
  const [errors, setErrors] = useState<TraceIssue[]>([])

  async function onFile(file: File | undefined) {
    if (!file) return
    // Oversized files are refused without being read into memory.
    const result =
      file.size > MAX_TRACE_BYTES
        ? validateTrace('', { maxBytes: -1 })
        : validateTrace(await file.text(), { attempt: attemptIdentifiers(attempt) })
    if (result.ok) {
      setErrors([])
      onChange(result)
    } else {
      // An invalid file leaves any existing attachment untouched.
      setErrors(result.errors)
    }
  }

  return (
    <div className="space-y-2 text-sm" data-testid={`trace-${side}`}>
      <label className="flex flex-col gap-1">
        <span>{attachment ? 'Replace coding trace' : 'Attach coding trace (JSON)'}</span>
        <input
          type="file"
          accept="application/json,.json"
          data-testid={`trace-${side}-file`}
          onChange={event => {
            void onFile(event.target.files?.[0])
            event.target.value = ''
          }}
        />
      </label>
      {errors.length > 0 && (
        <Alert variant="error" data-testid={`trace-${side}-errors`}>
          <ul>
            {errors.map(error => (
              <li key={error.code + (error.path ?? '') + error.message}>
                {error.message}
                {error.path ? ` (${error.path})` : ''}
              </li>
            ))}
          </ul>
        </Alert>
      )}
      {attachment?.trace && (
        <div data-testid={`trace-${side}-preview`} className="space-y-1">
          <p className="font-medium">
            Trace attached · {attachment.event_count} events ·{' '}
            <span data-testid={`trace-${side}-label`}>{EVIDENCE_LABEL}</span> evidence
          </p>
          {attachment.warnings.map(warning => (
            <p key={warning.path} className="text-xs text-muted-foreground">
              {warning.message}
            </p>
          ))}
          <ol className="space-y-1">
            {attachment.trace.events.slice(0, 50).map((event, index) => (
              <li key={index} className="flex flex-wrap gap-2">
                <span className="text-muted-foreground">{index + 1}.</span>
                <span>{event.type ?? event.action}</span>
                {(event.path ?? event.target) && (
                  <span className="font-mono text-xs">{event.path ?? event.target}</span>
                )}
                {event.status && <span>{event.status}</span>}
                {event.duration_ms !== undefined && <span>{event.duration_ms} ms</span>}
                {event.summary && <span className="text-muted-foreground">{event.summary}</span>}
              </li>
            ))}
          </ol>
          {attachment.event_count > 50 && (
            <p className="text-xs text-muted-foreground">Showing the first 50 events.</p>
          )}
          <Button
            variant="secondary"
            size="sm"
            data-testid={`trace-${side}-remove`}
            onClick={() => {
              setErrors([])
              onChange(null)
            }}
          >
            Remove trace
          </Button>
        </div>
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
  const [traces, setTraces] = useState<{
    left: TraceValidation | null
    right: TraceValidation | null
  }>({ left: null, right: null })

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

  async function compare() {
    setLoading(true)
    setError(null)
    try {
      setResult(
        await api.benchmarks.trajectoryCompare({
          ...params('left', left),
          ...params('right', right)
        } as unknown as Parameters<typeof api.benchmarks.trajectoryCompare>[0])
      )
    } catch (caught) {
      setResult(null)
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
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
              {([0, 1] as const).map(index => {
                const side = index === 0 ? 'left' : 'right'
                return (
                  <div key={side} className="space-y-3">
                    <AttemptView attempt={result.attempts[index]} />
                    <TraceAttachment
                      side={side}
                      attempt={result.attempts[index]}
                      attachment={traces[side]}
                      onChange={value => setTraces(current => ({ ...current, [side]: value }))}
                    />
                  </div>
                )
              })}
            </div>
            <Button
              variant="secondary"
              size="sm"
              data-testid="trace-example-download"
              onClick={downloadExample}
            >
              Download example trace
            </Button>
          </div>
        )}
      </CardBody>
    </Card>
  )
}
