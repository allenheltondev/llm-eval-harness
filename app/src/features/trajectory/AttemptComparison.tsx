/**
 * Two attempts at a task, side by side, on the evidence each one left.
 *
 * Shared by History (two runs) and Benchmarks (two jobs, by case, arm and trial). Reads
 * `GET /trajectories/compare`, a pure function of the two stored records. In the order a
 * reader needs it: whether the two are a pair and what may be concluded, then who each
 * attempt was, where it started, how it came out and how much of it was recorded, then the
 * evidence itself. A job's steps are summaries and a run's are whole calls, so each side's
 * are listed on their own and never lined up; so are what each side used, because a cost or
 * a time beside another invites a comparison the evidence may not support.
 */

import { useEffect, useState, type ReactNode } from 'react'
import { Alert, Badge, Button, ErrorState, SkeletonLoader, StatusBadge } from '@readysetcloud/ui'
import { api } from '../../api'
import type {
  Attempt,
  AttemptCall,
  AttemptComparisonDocument,
  AttemptJobStep,
  AttemptRef
} from '../../api'
import { saveFile } from '../../components/download'
import { statusTone } from '../../components/status'
import { runHref } from '../../routing'
import { isAborted, toStoreError, type StoreError } from '../../stores'
import {
  conclusionOf,
  EVIDENCE,
  issueLabel,
  milliseconds,
  missingFromAttempt,
  missingFromStep,
  missingLabel,
  outcomeDetail,
  outcomeLabel,
  usageLabel,
  workerLabel
} from './attemptView'

export interface AttemptComparisonProps {
  left: AttemptRef
  right: AttemptRef
}

const SIDES = ['Left attempt', 'Right attempt'] as const

const ERROR_HEADINGS: Record<string, string> = {
  trajectory_restricted: 'You cannot compare these attempts',
  not_found: 'One of these attempts is gone'
}

export default function AttemptComparison({ left, right }: AttemptComparisonProps) {
  const [comparison, setComparison] = useState<AttemptComparisonDocument | null>(null)
  const [error, setError] = useState<StoreError | null>(null)
  // Bumped by "Try again", to ask once more for the same two.
  const [asked, setAsked] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    setComparison(null)
    setError(null)
    api.trajectories
      .compare(
        { source: left.source, id: left.id },
        { source: right.source, id: right.id },
        { signal: controller.signal }
      )
      .then(answer => {
        // A slow answer for two attempts no longer picked is not these two's.
        if (!controller.signal.aborted) setComparison(answer)
      })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted && !isAborted(failure)) setError(toStoreError(failure))
      })
    return () => controller.abort()
  }, [left.source, left.id, right.source, right.id, asked])

  if (error) {
    return (
      <ErrorState
        data-testid="attempt-comparison-error"
        heading={ERROR_HEADINGS[error.code] ?? 'Could not compare these attempts'}
        message={error.message}
        action={
          // Asking again does not make someone else's run the reader's.
          error.code === 'trajectory_restricted'
            ? undefined
            : { label: 'Try again', onClick: () => setAsked(count => count + 1) }
        }
      />
    )
  }
  if (!comparison) {
    return (
      <div role="status" data-testid="attempt-comparison-loading">
        <span className="sr-only">Comparing the attempts…</span>
        <SkeletonLoader count={3} />
      </div>
    )
  }
  return <Comparison comparison={comparison} />
}

function Comparison({ comparison }: { comparison: AttemptComparisonDocument }) {
  return (
    <div className="space-y-4" data-testid="attempt-comparison">
      <ConclusionAlert comparison={comparison} />
      <Facts attempts={comparison.attempts} />
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        {comparison.attempts.map((attempt, side) => (
          <Evidence key={SIDES[side]} side={SIDES[side]} attempt={attempt} />
        ))}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-muted-foreground">
          Secrets found in either attempt read <code>[redacted]</code> in this comparison and its
          export.
        </p>
        <Button
          variant="secondary"
          size="sm"
          data-testid="attempt-comparison-export"
          onClick={() =>
            saveFile(
              'attempt-comparison.json',
              JSON.stringify(comparison, null, 2),
              'application/json'
            )
          }
        >
          Export JSON
        </Button>
      </div>
    </div>
  )
}

function ConclusionAlert({ comparison }: { comparison: AttemptComparisonDocument }) {
  const { variant, title, text, reasons, notes } = conclusionOf(comparison)
  return (
    <Alert
      variant={variant}
      data-testid="attempt-conclusion"
      data-level={comparison.paired_conclusion.level}
    >
      <p className="font-medium">{title}</p>
      <p className="mt-1 text-sm">{text}</p>
      {(reasons.length > 0 || notes.length > 0) && (
        <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
          {reasons.map(reason => (
            <li key={reason}>{reason}</li>
          ))}
          {notes.map(note => (
            <li key={note.code} data-testid={`attempt-note-${note.code}`}>
              {note.message}
            </li>
          ))}
        </ul>
      )}
      {comparison.paired_conclusion.allowed && (
        <p className="mt-1 text-xs">
          One pair is one observation: it does not say which arm is better.
        </p>
      )}
    </Alert>
  )
}

/* -------------------------------------------------------------------------- */
/* Who each attempt was, and how it came out                                  */
/* -------------------------------------------------------------------------- */

interface Fact {
  label: string
  of: (attempt: Attempt) => ReactNode
  /** Left out when neither side has it; the rest are shown as not recorded. */
  optional?: boolean
}

const FACTS: Fact[] = [
  { label: 'Case', of: attempt => attempt.identity.task_id },
  { label: 'Arm', of: attempt => attempt.identity.arm },
  { label: 'Trial', of: attempt => attempt.identity.trial },
  { label: 'Benchmark', of: attempt => attempt.identity.benchmark_id, optional: true },
  { label: 'Issue', of: issueLabel, optional: true },
  { label: 'Kind of job', of: attempt => attempt.identity.kind, optional: true },
  {
    label: 'Starting revision',
    of: ({ starting_revision: sha }) =>
      sha && (
        <span className="font-mono text-xs" title={sha}>
          {sha.slice(0, 12)}
        </span>
      )
  },
  {
    label: 'Outcome',
    of: attempt => {
      const { text, tone } = outcomeLabel(attempt)
      return (
        <>
          {/* A column is narrower than the longest of these on a phone. */}
          <StatusBadge tone={tone} role={undefined} className="whitespace-normal">
            {text}
          </StatusBadge>
          <span className="mt-1 block text-xs text-muted-foreground">{outcomeDetail(attempt)}</span>
        </>
      )
    }
  },
  {
    label: 'Evidence',
    of: ({ evidence_level: level }) => (
      <>
        {EVIDENCE[level].label}
        <span className="block text-xs text-muted-foreground">{EVIDENCE[level].detail}</span>
      </>
    )
  },
  {
    label: 'Credited to',
    of: ({ credited_step: step }) =>
      step && `Step ${step.index + 1}, ${step.kind}: ${workerLabel(step)}`,
    optional: true
  },
  {
    label: 'Attempt',
    of: ({ source, identity: { attempt_id: id } }) =>
      id && (
        <span className="break-all font-mono text-xs">
          {source === 'native_run' ? (
            <a className="text-primary-700 underline" href={runHref(id)}>
              {id}
            </a>
          ) : (
            id
          )}
        </span>
      )
  }
]

function Facts({ attempts }: { attempts: [Attempt, Attempt] }) {
  return (
    <table className="w-full table-fixed text-sm" data-testid="attempt-facts">
      <caption className="sr-only">Who each attempt was, and how it came out</caption>
      <thead>
        <tr className="border-b border-border text-left text-xs text-muted-foreground">
          <th scope="col" className="w-20 py-1 pr-2 font-normal sm:w-36 sm:pr-3">
            <span className="sr-only">Field</span>
          </th>
          {SIDES.map(side => (
            <th key={side} scope="col" className="py-1 pr-2 font-medium sm:pr-3">
              {side}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {FACTS.map(({ label, of, optional }) => {
          const values = attempts.map(of)
          const known = values.map(value => value !== null && value !== undefined && value !== '')
          if (optional && !known.includes(true)) return null
          return (
            <tr key={label} className="border-b border-border align-top last:border-0">
              <th
                scope="row"
                className="py-1.5 pr-2 text-left text-xs font-normal text-muted-foreground sm:pr-3"
              >
                {label}
              </th>
              {values.map((value, side) => (
                <td key={SIDES[side]} className="break-words py-1.5 pr-2 sm:pr-3">
                  {known[side] ? (
                    value
                  ) : (
                    <span className="text-muted-foreground">Not recorded</span>
                  )}
                </td>
              ))}
            </tr>
          )
        })}
      </tbody>
    </table>
  )
}

/* -------------------------------------------------------------------------- */
/* What each attempt left                                                     */
/* -------------------------------------------------------------------------- */

function Evidence({ side, attempt }: { side: string; attempt: Attempt }) {
  const native = attempt.source === 'native_run'
  const steps = attempt.steps.length
  const noun = `${native ? 'recorded call' : 'reported step'}${steps === 1 ? '' : 's'}`
  const used = usageLabel(attempt.usage)
  const missing = missingFromAttempt(attempt)
  return (
    <section
      className="min-w-0 space-y-2 rounded-lg border border-border p-3"
      aria-label={`${side}: evidence`}
      data-testid="attempt-evidence"
    >
      <p className="text-sm font-medium">{side}</p>
      {used && <p className="text-xs text-muted-foreground">Used: {used}</p>}
      {steps === 0 ? (
        <p className="text-sm text-muted-foreground">
          {native ? 'No tool call was recorded.' : 'No step was reported.'}
        </p>
      ) : (
        // A job's steps are the evidence there is; a run's calls can be long, and are a click away.
        <details open={!native}>
          <summary className="cursor-pointer text-sm">
            {steps} {noun}, in order
          </summary>
          <ol className="mt-2 space-y-2">
            {attempt.source === 'native_run'
              ? attempt.steps.map((call, index) => (
                  <CallItem key={index} call={call} position={index + 1} />
                ))
              : attempt.steps.map((step, index) => (
                  <StepItem key={index} step={step} position={index + 1} />
                ))}
          </ol>
        </details>
      )}
      {missing && <p className="text-xs text-muted-foreground">{missing}</p>}
    </section>
  )
}

function Item({
  position,
  title,
  badges,
  sourceId,
  missing,
  children
}: {
  position: number
  title: string
  badges?: ReactNode
  sourceId: string | null
  missing: string | null
  children?: ReactNode
}) {
  return (
    <li
      className="space-y-1 rounded border border-border bg-surface p-2 text-xs"
      data-testid="attempt-step"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-sm font-medium">
          {position}. {title}
        </span>
        <span className="flex flex-wrap items-center gap-2">{badges}</span>
      </div>
      {children}
      {sourceId && <p className="break-all font-mono text-muted-foreground">{sourceId}</p>}
      {missing && <p className="text-muted-foreground">{missing}</p>}
    </li>
  )
}

function CallItem({ call, position }: { call: AttemptCall; position: number }) {
  return (
    <Item
      position={position}
      title={call.name ?? 'Unnamed tool'}
      sourceId={call.source_id}
      missing={missingLabel(call.missing_fields)}
      badges={
        <>
          {call.error !== null && <Badge variant="error">error</Badge>}
          <span className="text-muted-foreground">{milliseconds(call.duration_ms)}</span>
        </>
      }
    >
      <Json label="Input" value={call.input} />
      <Json label="Output" value={call.output} />
      <Json label="Error" value={call.error} />
    </Item>
  )
}

function Json({ label, value }: { label: string; value: unknown }) {
  if (value === null || value === undefined) return null
  return (
    <div>
      <p className="text-muted-foreground">{label}</p>
      <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words rounded bg-muted p-2 font-mono text-foreground">
        {typeof value === 'string' ? value : JSON.stringify(value, null, 2)}
      </pre>
    </div>
  )
}

function StepItem({ step, position }: { step: AttemptJobStep; position: number }) {
  const facts = [
    step.adapter && `ran in ${step.adapter}`,
    step.verification_passed !== null &&
      `verification ${step.verification_passed ? 'passed' : 'failed'}`,
    step.publication && `publication: ${step.publication}`,
    step.review?.verdict && `verdict: ${step.review.verdict}`,
    usageLabel(step.usage)
  ].filter(Boolean)
  return (
    <Item
      position={position}
      title={step.kind ?? 'Unnamed step'}
      sourceId={step.source_id}
      missing={missingFromStep(step)}
      badges={
        <>
          {step.credited && <Badge variant="primary">credited</Badge>}
          {step.outcome && (
            <StatusBadge tone={statusTone(step.outcome)} role={undefined}>
              {step.outcome}
            </StatusBadge>
          )}
        </>
      }
    >
      <p>{workerLabel(step)}</p>
      {facts.length > 0 && <p className="text-muted-foreground">{facts.join(' · ')}</p>}
    </Item>
  )
}
