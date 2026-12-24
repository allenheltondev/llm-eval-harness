/**
 * Compare two attempts at the same task (#122): pick each side as a native
 * run, an Updraft job, or a benchmark case/arm/trial, and see identity,
 * starting revision, outcome and evidence level on each side. Mismatched or
 * unverifiable inputs are flagged by the server and no paired conclusion is
 * offered for them.
 *
 * Each side also accepts a user-supplied coding trace (#123): a JSON file
 * attached from the browser, validated by the server against the selected
 * attempt's identifiers, previewed here, and always labelled as
 * user-supplied evidence -- never something Nimbus recorded.
 */

import { useEffect, useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader } from '@readysetcloud/ui'
import { api } from '../api'
import type {
  TrajectoryAttempt,
  TrajectoryComparison,
  TrajectorySource,
  TrajectoryTraceAttachment
} from '../api'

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

/**
 * The identifiers a trace is checked against, from the compared attempt
 * (#123). Updraft job ids read `{stack}#{jobId}`; a native run id carries no
 * stack, so a declared stack stays unverifiable there rather than mismatched.
 */
function attemptContext(attempt: TrajectoryAttempt): Record<string, unknown> {
  const id = attempt.identity.attempt_id ?? undefined
  const hashAt = id ? id.indexOf('#') : -1
  return {
    job_id: hashAt > 0 ? id!.slice(hashAt + 1) : id,
    stack: hashAt > 0 ? id!.slice(0, hashAt) : undefined,
    case_id: attempt.identity.task_id ?? undefined,
    trial: attempt.identity.trial ?? undefined,
    revision: attempt.starting_revision ?? undefined
  }
}

function SideTrace({
  side,
  attachment,
  error,
  busy,
  onAttach,
  onRemove,
  onDownloadExample
}: {
  side: 'left' | 'right'
  attachment: TrajectoryTraceAttachment | null
  error: string | null
  busy: boolean
  onAttach: (side: 'left' | 'right', file: File) => void
  onRemove: (side: 'left' | 'right') => void
  onDownloadExample: () => void
}) {
  return (
    <div
      className="space-y-2 rounded border border-border p-3"
      data-testid={`trajectory-trace-${side}`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-medium">Coding trace</span>
        <span
          className="text-xs text-muted-foreground"
          data-testid={`trajectory-trace-label-${side}`}
        >
          {attachment ? attachment.evidence_label : 'user-supplied'} evidence, attached from your
          browser
        </span>
      </div>
      <div className="flex flex-wrap gap-2">
        <label className="rounded border border-border px-2 py-1 text-sm cursor-pointer">
          {attachment ? 'Replace trace' : 'Attach trace'}
          <input
            type="file"
            accept=".json,application/json"
            className="hidden"
            data-testid={`trajectory-trace-input-${side}`}
            onChange={event => {
              const file = event.target.files?.[0]
              if (file) onAttach(side, file)
              event.target.value = ''
            }}
          />
        </label>
        <Button
          variant="secondary"
          size="sm"
          data-testid="trajectory-trace-example"
          onClick={onDownloadExample}
        >
          Download example trace
        </Button>
        {attachment && (
          <Button
            variant="secondary"
            size="sm"
            data-testid={`trajectory-trace-remove-${side}`}
            onClick={() => onRemove(side)}
          >
            Remove
          </Button>
        )}
      </div>
      {busy && <p className="text-sm text-muted-foreground">Validating…</p>}
      {error && (
        <Alert variant="error" data-testid={`trajectory-trace-error-${side}`}>
          {error}
        </Alert>
      )}
      {attachment && (
        <div className="space-y-1 text-sm" data-testid={`trajectory-trace-preview-${side}`}>
          <p className="text-xs text-muted-foreground">
            {attachment.event_count} validated events · {attachment.evidence_label}, not recorded
            by Nimbus
          </p>
          {attachment.warnings.map(warning => (
            <Alert key={warning.code + warning.message} variant="info">
              {warning.message}
            </Alert>
          ))}
          <ol className="space-y-1">
            {attachment.trace.events.map((event, index) => (
              <li key={event.id ?? index} className="flex flex-wrap gap-2">
                <span className="text-muted-foreground">{index + 1}.</span>
                <span>{event.type ?? event.action ?? 'event'}</span>
                {event.target && <span>{event.target}</span>}
                {event.path && <span className="font-mono text-xs">{event.path}</span>}
                {event.status && <span className="text-muted-foreground">{event.status}</span>}
                {event.duration_ms !== undefined && (
                  <span className="text-muted-foreground">{event.duration_ms} ms</span>
                )}
                {event.summary && (
                  <span className="text-muted-foreground">{event.summary}</span>
                )}
              </li>
            ))}
          </ol>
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
  const [attachments, setAttachments] = useState<{
    left: TrajectoryTraceAttachment | null
    right: TrajectoryTraceAttachment | null
  }>({ left: null, right: null })
  const [traceErrors, setTraceErrors] = useState<{ left: string | null; right: string | null }>({
    left: null,
    right: null
  })
  const [traceBusy, setTraceBusy] = useState<{ left: boolean; right: boolean }>({
    left: false,
    right: false
  })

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
    // Attachments belong to the attempts compared, so a new comparison
    // starts with none.
    setAttachments({ left: null, right: null })
    setTraceErrors({ left: null, right: null })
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

  // A trace file is validated by the server against the selected attempt's
  // identifiers, then held here as user-supplied evidence for this side.
  async function attachTrace(side: 'left' | 'right', file: File) {
    const attempt = result?.attempts[side === 'left' ? 0 : 1]
    setTraceBusy(previous => ({ ...previous, [side]: true }))
    setTraceErrors(previous => ({ ...previous, [side]: null }))
    try {
      const text = await file.text()
      const validation = await api.benchmarks.trajectoryTraceValidate({
        trace: text,
        attempt: attempt ? attemptContext(attempt) : undefined
      })
      if (validation.ok && validation.trace) {
        setAttachments(previous => ({
          ...previous,
          [side]: {
            evidence_label: validation.evidence_label,
            source: 'browser_attachment',
            side,
            trace: validation.trace!,
            event_count: validation.event_count,
            warnings: validation.warnings
          }
        }))
      } else {
        setTraceErrors(previous => ({
          ...previous,
          [side]:
            validation.errors.map(problem => problem.message).join(' ') ||
            'The trace was refused.'
        }))
      }
    } catch (caught) {
      setTraceErrors(previous => ({
        ...previous,
        [side]: caught instanceof Error ? caught.message : String(caught)
      }))
    } finally {
      setTraceBusy(previous => ({ ...previous, [side]: false }))
    }
  }

  function removeTrace(side: 'left' | 'right') {
    setAttachments(previous => ({ ...previous, [side]: null }))
    setTraceErrors(previous => ({ ...previous, [side]: null }))
  }

  async function downloadExampleTrace() {
    try {
      const example = await api.benchmarks.trajectoryTraceExample()
      const blob = new Blob([JSON.stringify(example, null, 2)], { type: 'application/json' })
      if (typeof URL.createObjectURL === 'function') {
        const url = URL.createObjectURL(blob)
        const anchor = document.createElement('a')
        anchor.href = url
        anchor.download = 'example-trajectory-trace.json'
        anchor.click()
        URL.revokeObjectURL(url)
      }
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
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
              <div className="space-y-4">
                <AttemptView attempt={result.attempts[0]} />
                <SideTrace
                  side="left"
                  attachment={attachments.left}
                  error={traceErrors.left}
                  busy={traceBusy.left}
                  onAttach={(side, file) => void attachTrace(side, file)}
                  onRemove={removeTrace}
                  onDownloadExample={() => void downloadExampleTrace()}
                />
              </div>
              <div className="space-y-4">
                <AttemptView attempt={result.attempts[1]} />
                <SideTrace
                  side="right"
                  attachment={attachments.right}
                  error={traceErrors.right}
                  busy={traceBusy.right}
                  onAttach={(side, file) => void attachTrace(side, file)}
                  onRemove={removeTrace}
                  onDownloadExample={() => void downloadExampleTrace()}
                />
              </div>
            </div>
          </div>
        )}
      </CardBody>
    </Card>
  )
}
