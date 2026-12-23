/**
 * Side-by-side view of one attempt comparison (#122).
 *
 * Pure: the comparison document arrives as a prop (the panel below fetches
 * it). Each side shows what its own source recorded — task identity, the
 * starting revision where one exists, the outcome and the evidence level —
 * and the pair's flags and paired conclusion say what the two sides can
 * honestly support together. Mixed evidence never reads as a winner here:
 * the conclusion banner is the server's own call, not a recomputation.
 */

import type { ReactNode } from 'react'
import { Alert, Button, Card, CardBody, CardHeader, StatusBadge } from '@readysetcloud/ui'
import type {
  Attempt,
  AttemptComparison,
  AttemptStep,
  ComparisonFlag,
  EvidenceLevel,
  PairedConclusion
} from '../../api'
import { formatUsd } from '../../components/cost'

export interface AttemptCompareViewProps {
  comparison: AttemptComparison
  onClose?: () => void
}

/** What each evidence level means, in a reader's words (shared by both pages). */
export const EVIDENCE_WORDING: Record<EvidenceLevel, string> = {
  detailed: 'Detailed evidence: every recorded call, in order',
  step_summary: 'Step summary: per-step outcomes, no call detail',
  aggregate: 'Aggregate evidence: totals only',
  identity_only: 'Identity only: no outcome evidence recorded'
}

const OUTCOME_TONES = { success: 'success', failure: 'error', unresolved: 'warning' } as const

const SOURCE_LABEL = { native_run: 'Native run', updraft_job: 'Updraft job' } as const

/** A commit or fingerprint as people read it: its first 7 characters. */
function short(value: string | null): string {
  return value ? value.slice(0, 7) : '—'
}

/** A value as text; `null`/absent reads as a dash, never an invented value. */
function text(value: string | number | null | undefined): string {
  return value === null || value === undefined || value === '' ? '—' : String(value)
}

function Row({ label, value, testId }: { label: string; value: ReactNode; testId?: string }) {
  return (
    <div className="flex justify-between gap-3 text-xs" data-testid={testId}>
      <dt className="text-muted-foreground shrink-0">{label}</dt>
      <dd className="font-medium text-right break-all">{value}</dd>
    </div>
  )
}

function ConclusionBanner({ conclusion }: { conclusion: PairedConclusion }) {
  if (!conclusion.allowed) {
    return (
      <Alert variant="error" data-testid="paired-conclusion">
        <p className="font-medium" data-testid="paired-conclusion-level">
          No paired conclusion
        </p>
        <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
          {conclusion.reasons.map(reason => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
      </Alert>
    )
  }
  return (
    <Alert
      variant={conclusion.level === 'detailed' ? 'success' : 'info'}
      data-testid="paired-conclusion"
    >
      <p className="font-medium" data-testid="paired-conclusion-level">
        {conclusion.level === 'detailed'
          ? 'Detailed comparison allowed'
          : 'Outcome-level comparison only'}
      </p>
      {conclusion.reasons.length > 0 && (
        <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
          {conclusion.reasons.map(reason => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
      )}
    </Alert>
  )
}

function FlagList({ flags }: { flags: ComparisonFlag[] }) {
  return (
    <ul className="space-y-2" data-testid="comparison-flags">
      {flags.map((flag, index) => (
        <li key={`${flag.code}-${index}`}>
          <Alert
            variant={flag.severity === 'error' ? 'error' : 'info'}
            data-testid={`flag-${flag.code}-${index}`}
          >
            <span className="font-medium">{flag.code}</span> — {flag.message}
          </Alert>
        </li>
      ))}
    </ul>
  )
}

function StepList({ steps }: { steps: AttemptStep[] }) {
  return (
    <ol className="space-y-1 text-xs" data-testid="attempt-steps">
      {steps.map((step, index) => (
        <li key={step.source_id ?? index} data-testid="attempt-step">
          <span className="font-mono">{text(step.source_id)}</span> {text(step.name ?? step.kind)}
          {step.credited && (
            <span className="ml-1 font-medium text-primary-600" data-testid="attempt-step-credited">
              credited
            </span>
          )}
          {typeof step.duration_ms === 'number' && (
            <span className="ml-1 text-muted-foreground">{step.duration_ms} ms</span>
          )}
          {step.outcome && (
            <span className="ml-1" data-testid="attempt-step-outcome">
              outcome: {text(step.outcome)}
            </span>
          )}
          {typeof step.verification_passed === 'boolean' && (
            <span className="ml-1" data-testid="attempt-step-verification">
              verification: {step.verification_passed ? 'passed' : 'failed'}
            </span>
          )}
          {step.model && (
            <span className="ml-1 text-muted-foreground" data-testid="attempt-step-model">
              {text(step.model)}
            </span>
          )}
          {step.error !== null && step.error !== undefined && (
            <p className="mt-1 text-error-600" data-testid="attempt-step-error">
              error: {typeof step.error === 'string' ? step.error : JSON.stringify(step.error)}
            </p>
          )}
          {step.missing_fields.length > 0 && (
            <p className="mt-1 text-muted-foreground" data-testid="attempt-step-missing-fields">
              Not recorded: {step.missing_fields.join(', ')}
            </p>
          )}
          {(step.input !== undefined || step.output !== undefined) && (
            <details className="mt-1">
              <summary className="cursor-pointer text-muted-foreground">input / output</summary>
              <pre className="mt-1 max-h-48 overflow-auto rounded bg-muted p-2 text-[11px]">
                {JSON.stringify({ input: step.input, output: step.output }, null, 2)}
              </pre>
            </details>
          )}
        </li>
      ))}
    </ol>
  )
}

function AttemptCard({ attempt, side }: { attempt: Attempt; side: 'Left' | 'Right' }) {
  const identity = attempt.identity
  const outcome = attempt.outcome
  const testId = side.toLowerCase()
  return (
    <div
      className="space-y-3 rounded-lg border border-border p-3"
      data-testid={`attempt-card-${testId}`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">
          {side} · {SOURCE_LABEL[attempt.source]}
        </h3>
        <StatusBadge tone={OUTCOME_TONES[outcome.outcome_class]} data-testid="attempt-outcome-class">
          {outcome.outcome_class}
        </StatusBadge>
      </div>
      <p className="text-xs text-muted-foreground" data-testid="attempt-evidence">
        {EVIDENCE_WORDING[attempt.evidence_level]}
      </p>

      <dl className="space-y-1">
        <Row label="Attempt" value={text(identity.attempt_id)} testId="attempt-id" />
        <Row label="Task" value={text(identity.task_id)} testId="attempt-task" />
        <Row label="Arm" value={text(identity.arm)} testId="attempt-arm" />
        <Row label="Trial" value={text(identity.trial)} testId="attempt-trial" />
        <Row
          label="Starting revision"
          value={short(attempt.starting_revision)}
          testId="attempt-starting-revision"
        />
        {identity.benchmark_id && <Row label="Benchmark" value={identity.benchmark_id} />}
        {identity.repository && <Row label="Repository" value={identity.repository} />}
        {identity.issue !== null && <Row label="Issue" value={identity.issue} />}
        {identity.kind && <Row label="Kind" value={identity.kind} />}
        {attempt.task_fingerprint && (
          <Row
            label={
              attempt.task_fingerprint_kind === 'prompt'
                ? 'Fingerprint (prompt: system + user)'
                : `Fingerprint (${attempt.task_fingerprint_kind ?? 'unknown'})`
            }
            value={short(attempt.task_fingerprint)}
            testId="attempt-fingerprint"
          />
        )}
        <Row
          label="Outcome"
          value={text(outcome.outcome ?? outcome.status)}
          testId="attempt-outcome"
        />
        {outcome.verification_passed !== null && outcome.verification_passed !== undefined && (
          <Row
            label="Verification passed"
            value={outcome.verification_passed ? 'yes' : 'no'}
            testId="attempt-verification"
          />
        )}
      </dl>

      {attempt.credited_step && (
        <div data-testid="attempt-credited-step">
          <p className="text-xs font-medium">Credited step</p>
          <p className="text-xs text-muted-foreground">
            #{attempt.credited_step.index} {text(attempt.credited_step.kind)} ·{' '}
            {text(attempt.credited_step.agent)} · {text(attempt.credited_step.model)} ·{' '}
            {text(attempt.credited_step.effort)}
          </p>
        </div>
      )}

      {attempt.steps.length > 0 && (
        <div>
          <p className="text-xs font-medium" data-testid="attempt-steps-count">
            Steps ({attempt.steps.length})
          </p>
          <StepList steps={attempt.steps} />
        </div>
      )}

      {attempt.usage && (
        <dl className="space-y-1" data-testid="attempt-usage">
          <Row label="Cost" value={formatUsd(attempt.usage.cost_usd)} testId="attempt-cost" />
          {typeof attempt.usage.input_tokens === 'number' && (
            <Row label="Input tokens" value={attempt.usage.input_tokens.toLocaleString()} />
          )}
          {typeof attempt.usage.output_tokens === 'number' && (
            <Row label="Output tokens" value={attempt.usage.output_tokens.toLocaleString()} />
          )}
        </dl>
      )}

      {attempt.missing_fields.length > 0 && (
        <p className="text-xs text-muted-foreground" data-testid="attempt-missing-fields">
          Not recorded: {attempt.missing_fields.join(', ')}
        </p>
      )}
    </div>
  )
}

export default function AttemptCompareView({ comparison, onClose }: AttemptCompareViewProps) {
  const [left, right] = comparison.attempts
  return (
    <section aria-labelledby="attempt-compare-heading" data-testid="attempt-compare-view">
      <Card>
        <CardHeader className="flex items-center justify-between gap-3">
          <h2 id="attempt-compare-heading" className="card-title">
            Attempt comparison
          </h2>
          {onClose && (
            <Button
              variant="ghost"
              size="sm"
              onClick={onClose}
              data-testid="attempt-compare-close-btn"
            >
              Close
            </Button>
          )}
        </CardHeader>
        <CardBody className="space-y-4">
          <ConclusionBanner conclusion={comparison.paired_conclusion} />
          {comparison.flags.length > 0 && <FlagList flags={comparison.flags} />}
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <AttemptCard attempt={left} side="Left" />
            <AttemptCard attempt={right} side="Right" />
          </div>
        </CardBody>
      </Card>
    </section>
  )
}
