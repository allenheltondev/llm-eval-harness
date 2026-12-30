/**
 * Two attempts side by side, on the evidence each one recorded (#122).
 *
 * Shared by History (two runs) and Benchmarks (two trials of a task). Reads
 * `GET /trajectories/compare`, a pure function of what is stored, so opening it costs
 * nothing. The verdict comes first: whether the two were given the same task from the same
 * start, and how far their evidence lets them be compared. Then what each side is, and its
 * trajectory: a run's recorded tool calls, or a summary of each agent's step in a job.
 */

import { useEffect, useState, type ReactNode } from 'react'
import { Alert, Badge, Button, ErrorState, Loading, StatusBadge } from '@readysetcloud/ui'
import { api } from '../api'
import type {
  AgentStep,
  AttemptRef,
  ToolCallStep,
  TrajectoryAttempt,
  TrajectoryComparison
} from '../api'
import {
  elapsed,
  facts,
  findings,
  missingText,
  NOT_RECORDED,
  outcomeView,
  stepResult,
  usageText,
  verdict,
  whoRan
} from './attempts'

export interface AttemptComparisonProps {
  left: AttemptRef
  right: AttemptRef
}

export default function AttemptComparison({ left, right }: AttemptComparisonProps) {
  const [comparison, setComparison] = useState<TrajectoryComparison | null>(null)
  const [error, setError] = useState<string | null>(null)
  // Bumped by "Try again", to ask for the same pair once more.
  const [asked, setAsked] = useState(0)
  const { source: leftSource, id: leftId } = left
  const { source: rightSource, id: rightId } = right

  useEffect(() => {
    const controller = new AbortController()
    setComparison(null)
    setError(null)
    api.trajectories
      .compare(
        { source: leftSource, id: leftId },
        { source: rightSource, id: rightId },
        { signal: controller.signal }
      )
      .then(answer => {
        // An answer for a pair no longer picked must not replace the one that is.
        if (!controller.signal.aborted) setComparison(answer)
      })
      .catch((failure: unknown) => {
        if (controller.signal.aborted) return
        setError(failure instanceof Error ? failure.message : String(failure))
      })
    return () => controller.abort()
  }, [leftSource, leftId, rightSource, rightId, asked])

  return (
    <section
      aria-label="Attempt comparison"
      className="min-w-0 space-y-4"
      data-testid="attempt-comparison"
    >
      {error !== null ? (
        <ErrorState
          heading="These attempts could not be compared"
          message={error}
          action={{ label: 'Try again', onClick: () => setAsked(count => count + 1) }}
        />
      ) : comparison === null ? (
        <Loading text="Comparing the two attempts…" />
      ) : (
        <>
          <VerdictPanel comparison={comparison} />
          <FactsTable attempts={comparison.attempts} />
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <Trajectory side="Left" attempt={comparison.attempts[0]} />
            <Trajectory side="Right" attempt={comparison.attempts[1]} />
          </div>
          <Button
            variant="secondary"
            size="sm"
            data-testid="attempt-export-btn"
            onClick={() => exportJson(comparison)}
          >
            Export JSON
          </Button>
        </>
      )}
    </section>
  )
}

/** Download the comparison exactly as the server answered it. */
function exportJson(comparison: TrajectoryComparison): void {
  const blob = new Blob([JSON.stringify(comparison, null, 2)], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = 'attempt-comparison.json'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}

const SEVERITIES: Record<string, { tone: 'error' | 'warning'; label: string }> = {
  error: { tone: 'error', label: 'Mismatch' },
  warning: { tone: 'warning', label: 'Caution' }
}

function VerdictPanel({ comparison }: { comparison: TrajectoryComparison }) {
  const { tone, title, text } = verdict(comparison)
  const found = findings(comparison)
  return (
    <Alert
      variant={tone}
      data-testid="attempt-verdict"
      data-level={comparison.paired_conclusion.level}
    >
      <p className="font-medium">{title}</p>
      <p className="mt-1 text-sm">{text}</p>
      {found.length > 0 && (
        <ul className="mt-2 space-y-1 text-sm" data-testid="attempt-flags">
          {found.map(({ severity, message }) => {
            const { tone: flagTone, label } = SEVERITIES[severity] ?? SEVERITIES.warning
            return (
              <li key={message} className="flex flex-wrap items-baseline gap-2">
                <StatusBadge tone={flagTone} role={undefined}>
                  {label}
                </StatusBadge>
                <span className="min-w-0 flex-1">{message}</span>
              </li>
            )
          })}
        </ul>
      )}
    </Alert>
  )
}

const SIDES = ['Left', 'Right'] as const

function FactsTable({ attempts }: { attempts: TrajectoryComparison['attempts'] }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full table-fixed text-sm" data-testid="attempt-facts">
        <caption className="sr-only">What each attempt is and what it recorded</caption>
        <thead>
          <tr className="border-b border-border text-left text-xs text-muted-foreground">
            <th scope="col" className="w-28 py-1 pr-3 font-normal sm:w-40">
              <span className="sr-only">Field</span>
            </th>
            {SIDES.map(side => (
              <th key={side} scope="col" className="py-1 pr-3 font-medium">
                {side}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          <FactRow label="Outcome">
            {attempts.map((attempt, side) => (
              <td key={SIDES[side]} className="py-1 pr-3 align-top">
                <Outcome attempt={attempt} />
              </td>
            ))}
          </FactRow>
          {facts(attempts).map(({ label, values }) => (
            <FactRow key={label} label={label}>
              {values.map((value, side) => (
                <td key={SIDES[side]} className="break-words py-1 pr-3 align-top">
                  {value ?? <span className="text-muted-foreground">{NOT_RECORDED}</span>}
                </td>
              ))}
            </FactRow>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function FactRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <tr className="border-b border-border last:border-0">
      <th scope="row" className="py-1 pr-3 text-left align-top text-xs font-normal">
        <span className="text-muted-foreground">{label}</span>
      </th>
      {children}
    </tr>
  )
}

function Outcome({ attempt: { outcome } }: { attempt: TrajectoryAttempt }) {
  const { tone, label, reported } = outcomeView(outcome)
  return (
    <>
      <StatusBadge tone={tone} role={undefined}>
        {label}
      </StatusBadge>{' '}
      {reported && <span className="text-xs text-muted-foreground">{reported}</span>}
      {outcome.error != null && <Json label="Error" value={outcome.error} />}
    </>
  )
}

/* -------------------------------------------------------------------------- */
/* Trajectories                                                               */
/* -------------------------------------------------------------------------- */

/** A side's steps, in the order its source stored them. */
function Trajectory({ side, attempt }: { side: string; attempt: TrajectoryAttempt }) {
  const noun = attempt.source === 'native_run' ? 'tool call' : 'step'
  const count = attempt.steps.length
  return (
    // A labelled group, not a heading: this sits at a different depth on each page.
    <div
      role="group"
      aria-label={`${side} trajectory`}
      className="min-w-0"
      data-testid={`trajectory-${side.toLowerCase()}`}
    >
      <p className="mb-2 text-xs font-medium text-muted-foreground">
        {side} trajectory
        {count > 0 && `: ${count} ${noun}${count === 1 ? '' : 's'}, in order`}
      </p>
      {count === 0 ? (
        <p className="text-xs text-muted-foreground">No {noun}s were recorded.</p>
      ) : (
        // Steps are keyed by place: a source may repeat an id, or give none.
        <ol className="max-h-[32rem] space-y-2 overflow-y-auto">
          {attempt.source === 'native_run'
            ? attempt.steps.map((step, index) => (
                <ToolCall key={index} place={index + 1} step={step} />
              ))
            : attempt.steps.map((step, index) => (
                <JobStep key={index} place={index + 1} step={step} />
              ))}
        </ol>
      )}
    </div>
  )
}

function ToolCall({ place, step }: { place: number; step: ToolCallStep }) {
  return (
    <StepCard step={step}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="break-all font-mono text-sm font-medium">
          #{place} {step.name ?? 'unnamed tool'}
        </span>
        <span className="flex items-center gap-2 text-xs text-muted-foreground">
          {step.error != null && <Badge variant="error">error</Badge>}
          {step.duration_ms !== null && elapsed(step.duration_ms)}
        </span>
      </div>
      <Json label="Input" value={step.input} />
      <Json label="Output" value={step.output} />
      <Json label="Error" value={step.error} />
    </StepCard>
  )
}

function JobStep({ place, step }: { place: number; step: AgentStep }) {
  const lines = [whoRan(step), stepResult(step), usageText(step.usage)].filter(Boolean)
  return (
    <StepCard step={step}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-sm font-medium">
          #{place} {step.kind ?? 'step'}
        </span>
        {step.credited && (
          <span title="The step the attempt's outcome is credited to">
            <Badge variant="primary">credited</Badge>
          </span>
        )}
      </div>
      {lines.map(line => (
        <p key={line} className="break-words text-xs">
          {line}
        </p>
      ))}
    </StepCard>
  )
}

/** A step's frame: its content, then the id its source gave it and what it did not record. */
function StepCard({ step, children }: { step: ToolCallStep | AgentStep; children: ReactNode }) {
  const missing = missingText(step.missing_fields)
  return (
    <li
      className={`space-y-1 rounded-lg border bg-surface p-3 ${
        step.credited ? 'border-primary-400' : 'border-border'
      }`}
      data-testid="attempt-step"
      data-source-id={step.source_id ?? undefined}
    >
      {children}
      {step.source_id !== null && (
        <p className="break-all font-mono text-[11px] text-muted-foreground">{step.source_id}</p>
      )}
      {missing && <p className="text-[11px] text-muted-foreground">{missing}</p>}
    </li>
  )
}

/** A recorded value behind a disclosure; nothing when there is none. */
function Json({ label, value }: { label: string; value: unknown }) {
  if (value === null || value === undefined) return null
  return (
    <details className="text-xs">
      <summary className="cursor-pointer text-muted-foreground">{label}</summary>
      <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-words rounded bg-muted p-2 font-mono">
        {typeof value === 'string' ? value : JSON.stringify(value, null, 2)}
      </pre>
    </details>
  )
}
