/**
 * Two attempts side by side: what each one's recorded trajectory holds, how far they match, and
 * what the pair supports (`GET /attempts/compare`).
 *
 * Shared by the History tab (two runs) and the Benchmarks tab (two trials of a benchmark), and
 * either side may be either kind. It says first what may be concluded, because two columns next
 * to each other read as a comparison whether or not they are one: a pair that did not run the
 * same task from the same revision, or that recorded different levels of evidence, is shown in
 * full and compared only as far as the server allows. The exported file is the server's answer,
 * unchanged.
 */

import { useEffect, useState, type ReactNode } from 'react'
import {
  Alert,
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  ErrorState,
  SkeletonLoader,
  StatusBadge
} from '@readysetcloud/ui'
import { api } from '../api'
import type {
  Attempt,
  AttemptComparison,
  AttemptRef,
  NativeAttemptStep,
  UpdraftAttemptStep
} from '../api'
import { runHref } from '../routing'
import { toStoreError, type StoreError } from '../stores'
import {
  EVIDENCE,
  NOT_RECORDED,
  OUTCOMES,
  SEVERITIES,
  gaps,
  identityRows,
  outcomeDetail,
  ranBy,
  stepUsage,
  time,
  usageRows,
  verdict,
  verification,
  type AttemptRow
} from './attemptView'
import { downloadText } from './download'

export interface AttemptComparisonViewProps {
  left: AttemptRef
  right: AttemptRef
}

const SIDES = ['Left', 'Right'] as const

export default function AttemptComparisonView({ left, right }: AttemptComparisonViewProps) {
  const [comparison, setComparison] = useState<AttemptComparison | null>(null)
  const [error, setError] = useState<StoreError | null>(null)
  // Bumped by "Try again", to ask for the same pair once more.
  const [asked, setAsked] = useState(0)
  const { source: leftSource, id: leftId } = left
  const { source: rightSource, id: rightId } = right

  useEffect(() => {
    const controller = new AbortController()
    setComparison(null)
    setError(null)
    api.attempts
      .compare(
        { source: leftSource, id: leftId },
        { source: rightSource, id: rightId },
        { signal: controller.signal }
      )
      .then(answer => {
        if (!controller.signal.aborted) setComparison(answer)
      })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted) setError(toStoreError(failure))
      })
    return () => controller.abort()
  }, [leftSource, leftId, rightSource, rightId, asked])

  return (
    <Card role="region" aria-labelledby="attempts-heading" data-testid="attempt-comparison">
      <CardHeader className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 id="attempts-heading" className="card-title">
            Attempts side by side
          </h2>
          <p className="mt-1 text-xs text-muted-foreground">
            Which arm and trial each attempt was, how it ended, and the evidence it recorded along
            the way.
          </p>
        </div>
        {comparison && (
          <Button
            variant="secondary"
            size="sm"
            data-testid="attempt-export"
            onClick={() =>
              downloadText(
                'attempt-comparison.json',
                JSON.stringify(comparison, null, 2),
                'application/json'
              )
            }
          >
            Export JSON
          </Button>
        )}
      </CardHeader>
      <CardBody className="space-y-5">
        {error ? (
          <Failure error={error} onRetry={() => setAsked(times => times + 1)} />
        ) : comparison ? (
          <Comparison comparison={comparison} />
        ) : (
          <div role="status" data-testid="attempt-comparison-loading">
            <span className="sr-only">Comparing the attempts…</span>
            <SkeletonLoader count={3} />
          </div>
        )}
      </CardBody>
    </Card>
  )
}

function Failure({ error, onRetry }: { error: StoreError; onRetry: () => void }) {
  if (error.code === 'trajectory_restricted') {
    // Asking again gets the same answer: the run is somebody else's.
    return (
      <Alert variant="error" data-testid="attempt-restricted">
        {error.message}. A run can be compared only by the person who made it.
      </Alert>
    )
  }
  return (
    <ErrorState
      heading="Could not compare these attempts"
      message={error.message}
      action={{ label: 'Try again', onClick: onRetry }}
    />
  )
}

function Comparison({ comparison }: { comparison: AttemptComparison }) {
  const { attempts, flags } = comparison
  const { tone, title, text } = verdict(comparison)
  const usage = usageRows(comparison)
  return (
    <>
      <Alert variant={tone} data-testid="attempt-verdict">
        <p className="font-medium">{title}</p>
        <p className="mt-1 text-sm">{text}</p>
        {flags.length > 0 && (
          <ul className="mt-2 space-y-1 text-sm" data-testid="attempt-flags">
            {flags.map(({ code, severity, message }) => (
              <li key={code}>
                <Badge variant={SEVERITIES[severity].variant}>{SEVERITIES[severity].label}</Badge>{' '}
                {message}
              </li>
            ))}
          </ul>
        )}
      </Alert>

      <SidesTable caption="What each attempt was" testId="attempt-identity">
        <SideRow label="Attempt" cells={attempts.map(attemptName)} />
        <SideRow label="Outcome" cells={attempts.map(outcomeOf)} />
        <SideRow label="Evidence" cells={attempts.map(evidenceOf)} />
        {identityRows(attempts).map(row => (
          <ValueRow key={row.label} row={row} />
        ))}
      </SidesTable>

      <SidesTable
        caption="What each attempt used"
        testId="attempt-usage"
        difference={usage.some(row => row.difference !== undefined)}
      >
        {usage.map(row => (
          <ValueRow key={row.label} row={row} />
        ))}
      </SidesTable>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        {attempts.map((attempt, index) => (
          <Steps key={SIDES[index]} side={SIDES[index]} attempt={attempt} />
        ))}
      </div>
    </>
  )
}

function attemptName({ source, identity: { attempt_id: id } }: Attempt): ReactNode {
  if (source === 'updraft_job') {
    return (
      <>
        Software factory job <span className="break-all font-mono text-xs">{id}</span>
      </>
    )
  }
  return (
    <>
      Run{' '}
      {id && (
        <a className="break-all font-mono text-xs text-primary-700 underline" href={runHref(id)}>
          {id}
        </a>
      )}
    </>
  )
}

function outcomeOf(attempt: Attempt): ReactNode {
  const { label, tone } = OUTCOMES[attempt.outcome.outcome_class]
  return (
    <>
      <StatusBadge tone={tone} role={undefined}>
        {label}
      </StatusBadge>{' '}
      <span className="text-xs text-muted-foreground">{outcomeDetail(attempt)}</span>
    </>
  )
}

function evidenceOf({ evidence_level: level }: Attempt): ReactNode {
  return (
    <>
      {EVIDENCE[level].label}
      <span className="block text-xs text-muted-foreground">{EVIDENCE[level].detail}</span>
    </>
  )
}

/* -------------------------------------------------------------------------- */
/* The two columns                                                            */
/* -------------------------------------------------------------------------- */

function SidesTable({
  caption,
  testId,
  difference = false,
  children
}: {
  caption: string
  testId: string
  /** Whether the pair supports setting one side's figures against the other's. */
  difference?: boolean
  children: ReactNode
}) {
  return (
    // `relative` keeps the visually hidden caption inside the overflow clip.
    <div className="relative overflow-x-auto">
      <table className="w-full text-sm" data-testid={testId}>
        <caption className="sr-only">{caption}</caption>
        <thead>
          <tr className="border-b border-border text-left text-xs text-muted-foreground">
            <td />
            {[...SIDES, ...(difference ? ['Right against left'] : [])].map(heading => (
              <th key={heading} scope="col" className="py-1 pr-3 font-medium">
                {heading}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  )
}

function SideRow({ label, cells }: { label: string; cells: ReactNode[] }) {
  return (
    <tr className="border-b border-border align-top last:border-0">
      <th scope="row" className="py-1.5 pr-3 text-left font-normal text-muted-foreground">
        {label}
      </th>
      {cells.map((cell, index) => (
        <td key={index} className="py-1.5 pr-3 tabular-nums">
          {cell}
        </td>
      ))}
    </tr>
  )
}

function ValueRow({ row }: { row: AttemptRow }) {
  const cells = row.values.map((value, index) =>
    value === null ? (
      <span className="text-muted-foreground">{NOT_RECORDED}</span>
    ) : (
      <span className="break-words" title={row.titles?.[index] ?? undefined}>
        {value}
      </span>
    )
  )
  if (row.difference !== undefined) cells.push(<span>{row.difference ?? '—'}</span>)
  return <SideRow label={row.label} cells={cells} />
}

/* -------------------------------------------------------------------------- */
/* What each recorded along the way                                           */
/* -------------------------------------------------------------------------- */

function Steps({ side, attempt }: { side: (typeof SIDES)[number]; attempt: Attempt }) {
  const native = attempt.source === 'native_run'
  const noun = native ? 'tool call' : 'step'
  const total = attempt.steps.length
  const heading = `attempt-steps-${side.toLowerCase()}`
  return (
    <section aria-labelledby={heading} data-testid={heading} className="min-w-0 space-y-2">
      <h3 id={heading} className="text-sm font-semibold">
        {side}: {total.toLocaleString()} {total === 1 ? noun : `${noun}s`} recorded
      </h3>
      {total === 0 && (
        <p className="text-sm text-muted-foreground">
          {native
            ? 'The run made no tool calls, or none were recorded.'
            : 'The job did not report its steps.'}
        </p>
      )}
      {/* Keyed by position: an id can repeat, and one that was not recorded is no key at all. */}
      <ol className="space-y-2">
        {native
          ? attempt.steps.map((step, index) => <Call key={index} number={index + 1} step={step} />)
          : attempt.steps.map((step, index) => (
              <JobStep key={index} number={index + 1} step={step} />
            ))}
      </ol>
    </section>
  )
}

function StepCard({
  number,
  name,
  badges,
  id,
  missing,
  children
}: {
  number: number
  name: string | null
  badges: ReactNode
  id: string | null
  missing: string | null
  children: ReactNode
}) {
  return (
    <li
      className="space-y-1 rounded-lg border border-border bg-surface p-3 text-xs"
      data-testid="attempt-step"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="break-all font-mono text-sm font-medium">
          {number}. {name ?? 'Unnamed'}
        </span>
        <span className="flex flex-wrap items-center gap-2">{badges}</span>
      </div>
      {id && <p className="break-all font-mono text-muted-foreground">{id}</p>}
      {children}
      {missing && (
        <p className="text-muted-foreground">
          {NOT_RECORDED}: {missing}
        </p>
      )}
    </li>
  )
}

function Call({ number, step }: { number: number; step: NativeAttemptStep }) {
  const failed = step.error !== null
  return (
    <StepCard
      number={number}
      name={step.name}
      id={step.source_id}
      missing={gaps(step.missing_fields)}
      badges={
        <>
          {failed && <Badge variant="error">error</Badge>}
          {step.duration_ms !== null && (
            <span className="text-muted-foreground">{time(step.duration_ms)}</span>
          )}
        </>
      }
    >
      {failed && <Recorded label="Error" value={step.error} open />}
      {step.input !== null && <Recorded label="Input" value={step.input} />}
      {step.output !== null && <Recorded label="Output" value={step.output} />}
    </StepCard>
  )
}

function Recorded({
  label,
  value,
  open = false
}: {
  label: string
  value: unknown
  open?: boolean
}) {
  return (
    <details open={open}>
      <summary className="cursor-pointer font-medium text-muted-foreground">{label}</summary>
      <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-words rounded bg-muted p-2 font-mono">
        {typeof value === 'string' ? value : JSON.stringify(value, null, 2)}
      </pre>
    </details>
  )
}

function JobStep({ number, step }: { number: number; step: UpdraftAttemptStep }) {
  const reviewed = step.review?.verdict
  const facts = [
    step.outcome,
    verification(step.verification_passed),
    typeof reviewed === 'string' && `review: ${reviewed}`,
    step.publication
  ].filter(Boolean)
  return (
    <StepCard
      number={number}
      name={step.kind}
      id={step.source_id}
      missing={gaps(step.missing_fields, step)}
      badges={
        step.credited && (
          <span title="The step that did the job's work: its outcome is this agent's">
            <Badge variant="primary">credited</Badge>
          </span>
        )
      }
    >
      {ranBy(step) && <p>{ranBy(step)}</p>}
      {facts.length > 0 && <p>{facts.join(' · ')}</p>}
      {stepUsage(step.usage) && <p>{stepUsage(step.usage)}</p>}
    </StepCard>
  )
}
