/**
 * Compare two attempts at the same task (#122): pick each side as a native
 * run, an Updraft job, or a benchmark case/arm/trial, and see identity,
 * starting revision, outcome and evidence level on each side. Mismatched or
 * unverifiable inputs are flagged by the server and no paired conclusion is
 * offered for them.
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader } from '@readysetcloud/ui'
import { api } from '../api'
import type { TrajectoryAttempt, TrajectoryComparison, TrajectorySource } from '../api'
import TrajectoryMetricsTable from './TrajectoryMetricsTable'
import { exampleTrace, validateTraceText } from './trajectoryTrace'
import type { TraceAttachment, TraceError } from './trajectoryTrace'
import TrajectoryExportControls, { type TrajectoryFilterState } from './TrajectoryExportControls'
import { filterComparison, swapComparison } from './trajectoryExport'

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

type Side = 'left' | 'right'

function TraceAttach({
  side,
  attempt,
  attachment,
  onChange
}: {
  side: Side
  attempt?: TrajectoryAttempt
  attachment: TraceAttachment | null
  onChange: (value: TraceAttachment | null) => void
}) {
  const [errors, setErrors] = useState<TraceError[]>([])
  const input = useRef<HTMLInputElement>(null)

  async function onFile(file: File | undefined) {
    if (!file) return
    const text = await file.text()
    const result = validateTraceText(text, attempt)
    if (result.ok) {
      setErrors([])
      onChange({ ...result.attachment, side, fileName: file.name })
    } else {
      setErrors(result.errors)
    }
    if (input.current) input.current.value = ''
  }

  return (
    <div className="space-y-2 text-sm" data-testid={`trace-${side}`}>
      <div className="flex flex-wrap items-center gap-2">
        <label className="text-sm">
          <span className="sr-only">
            {attachment ? 'Replace trace' : 'Attach trace'} ({side})
          </span>
          <input
            ref={input}
            type="file"
            accept="application/json,.json"
            data-testid={`trace-${side}-file`}
            onChange={event => void onFile(event.target.files?.[0])}
          />
        </label>
        {attachment && (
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
        )}
      </div>
      {errors.map(error => (
        <Alert
          key={error.code + (error.path ?? '')}
          variant="error"
          data-testid={`trace-${side}-error`}
        >
          {error.message}
        </Alert>
      ))}
      {attachment && (
        <div data-testid={`trace-${side}-preview`} className="space-y-1">
          <p className="font-medium">
            User-supplied evidence · {attachment.event_count} events
            {attachment.fileName ? ` · ${attachment.fileName}` : ''}
          </p>
          {attachment.warnings.map(w => (
            <p key={w.path} className="text-xs text-muted-foreground">
              {w.message}
            </p>
          ))}
          <ol className="space-y-1">
            {attachment.trace.events.slice(0, 50).map((event, index) => (
              <li key={index} className="flex flex-wrap gap-2">
                <span>{event.type ?? event.action}</span>
                {event.target && <span className="font-mono text-xs">{event.target}</span>}
                {event.path && <span className="font-mono text-xs">{event.path}</span>}
                {event.status && <span className="text-muted-foreground">{event.status}</span>}
                {event.summary && <span>{event.summary}</span>}
              </li>
            ))}
          </ol>
          {attachment.event_count > 50 && (
            <p className="text-xs text-muted-foreground">Showing the first 50 events.</p>
          )}
        </div>
      )}
    </div>
  )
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

export default function TrajectoryComparePanel({
  initialLeft = { source: 'run' },
  initialRight = { source: 'run' }
}: TrajectoryComparePanelProps) {
  const [left, setLeft] = useState<TrajectorySideSelection>(initialLeft)
  const [right, setRight] = useState<TrajectorySideSelection>(initialRight)
  const [result, setResult] = useState<TrajectoryComparison | null>(null)
  const [loading, setLoading] = useState(false)
  const [traces, setTraces] = useState<Record<Side, TraceAttachment | null>>({
    left: null,
    right: null
  })
  const [error, setError] = useState<string | null>(null)
  const [filters, setFilters] = useState<TrajectoryFilterState>({
    actionTypes: [],
    file: '',
    errorsOnly: false
  })
  const [swapped, setSwapped] = useState(false)

  // The displayed comparison applies the same engine as the CLI (#126):
  // filter first, then swap, so the UI and
  // `python -m nimbus.agentjobs.trajectory_export` agree on any document.
  const displayed = useMemo(() => {
    if (!result) return null
    let doc: unknown = filterComparison(result, {
      action_types: filters.actionTypes,
      file: filters.file,
      errors_only: filters.errorsOnly
    })
    if (swapped) doc = swapComparison(doc)
    return doc as TrajectoryComparison
  }, [result, filters, swapped])

  function resetView() {
    setFilters({ actionTypes: [], file: '', errorsOnly: false })
    setSwapped(false)
  }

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
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {(['left', 'right'] as const).map((side, index) => (
            <div key={side} className="space-y-1">
              <p className="text-sm font-medium">
                Coding trace, {index === 0 ? 'first' : 'second'} attempt (optional)
              </p>
              <TraceAttach
                side={side}
                attempt={result?.attempts[index]}
                attachment={traces[side]}
                onChange={value => setTraces(prev => ({ ...prev, [side]: value }))}
              />
            </div>
          ))}
        </div>
        <Button
          variant="secondary"
          size="sm"
          data-testid="trace-example-btn"
          onClick={downloadExample}
        >
          Download example trace
        </Button>{' '}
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
        {displayed && (
          <div className="space-y-4" data-testid="trajectory-result">
            {displayed.flags.map(flag => (
              <Alert
                key={flag.code + flag.message}
                variant={flag.severity === 'mismatch' ? 'error' : 'info'}
              >
                {flag.message}
              </Alert>
            ))}
            <p className="text-sm" data-testid="trajectory-conclusion">
              {displayed.paired_conclusion.allowed
                ? `Paired conclusion supported: ${displayed.paired_conclusion.level.replace('_', ' ')}.`
                : 'No paired conclusion is supported for this pair.'}
            </p>
            <TrajectoryExportControls
              comparison={displayed}
              filters={filters}
              swapped={swapped}
              onFiltersChange={setFilters}
              onToggleSwap={() => setSwapped(current => !current)}
              onReset={resetView}
            />
            {displayed.metrics?.rows && <TrajectoryMetricsTable metrics={displayed.metrics} />}
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              <AttemptView attempt={displayed.attempts[0]} />
              <AttemptView attempt={displayed.attempts[1]} />
            </div>
          </div>
        )}
      </CardBody>
    </Card>
  )
}
