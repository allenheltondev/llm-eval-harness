/**
 * Side-by-side comparison of two attempts (native runs or Updraft jobs), #122.
 *
 * Shared by the History and Benchmarks pages: it takes the comparison document
 * from `POST /agent-jobs/compare-attempts` and renders each side's task
 * identity, starting revision, outcome and evidence level, then the flags and
 * the paired conclusion — what a reader may conclude, and why not more.
 *
 * Trial and evidence wording lives here so both pages say the same thing.
 */

import { Alert, Badge, Card, CardBody, CardHeader, Button } from '@readysetcloud/ui'
import type {
  AttemptComparison,
  AttemptComparisonSide,
  AttemptEvidenceLevel,
  AttemptStep
} from '../api'

export interface AttemptCompareViewProps {
  comparison: AttemptComparison
  onClose?: () => void
}

const EVIDENCE_LABELS: Record<AttemptEvidenceLevel, string> = {
  detailed: 'Detailed transcript',
  step_summary: 'Step summary',
  aggregate: 'Aggregate only',
  identity_only: 'Identity only'
}

const EVIDENCE_NOTES: Record<AttemptEvidenceLevel, string> = {
  detailed: 'Every recorded tool call, in order.',
  step_summary: 'One summary per recorded step, in order.',
  aggregate: 'Totals only (metrics or telemetry); no per-step record.',
  identity_only: 'No steps and no totals were recorded.'
}

function EvidenceBadge({ level }: { level: AttemptEvidenceLevel }) {
  return (
    <span className="inline-flex items-center gap-1" data-testid="attempt-evidence-level">
      <Badge variant="neutral">{EVIDENCE_LABELS[level]}</Badge>
      <span className="text-xs text-muted-foreground" title={EVIDENCE_NOTES[level]}>
        {EVIDENCE_NOTES[level]}
      </span>
    </span>
  )
}

function IdentityRow({ label, value }: { label: string; value: string | number | null }) {
  return (
    <div className="flex justify-between gap-2 text-xs" data-testid="attempt-identity-row">
      <span className="text-muted-foreground">{label}</span>
      <span className="font-mono text-foreground break-all text-right">
        {value === null ? '—' : value}
      </span>
    </div>
  )
}

function StepRow({ step, index }: { step: AttemptStep; index: number }) {
  const title = step.name ?? step.kind ?? `step ${index + 1}`
  return (
    <li
      className="rounded-lg border border-border bg-surface p-2 text-xs"
      data-testid="attempt-step-row"
      data-credited={step.credited ? 'true' : 'false'}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono font-medium text-foreground">
          {title}
          {step.credited && (
            <Badge variant="primary" className="ml-2">
              credited
            </Badge>
          )}
        </span>
        {step.source_id && (
          <span className="text-muted-foreground font-mono">{step.source_id}</span>
        )}
      </div>
      {step.agent && <p className="text-muted-foreground mt-1">agent: {step.agent}</p>}
      {step.model && <p className="text-muted-foreground">model: {step.model}</p>}
      {step.duration_ms != null && (
        <p className="text-muted-foreground">{step.duration_ms} ms</p>
      )}
      {step.missing_fields.length > 0 && (
        <p className="text-muted-foreground mt-1">
          not recorded: {step.missing_fields.join(', ')}
        </p>
      )}
    </li>
  )
}

function AttemptSide({ side, label }: { side: AttemptComparisonSide; label: string }) {
  const { identity, outcome } = side
  return (
    <div className="space-y-3" data-testid={`attempt-side-${label}`}>
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm font-medium text-foreground capitalize">{label}</h3>
        <EvidenceBadge level={side.evidence_level} />
      </div>

      <div className="space-y-1 rounded-lg border border-border bg-muted p-3">
        <IdentityRow label="Attempt" value={identity.attempt_id} />
        <IdentityRow label="Task" value={identity.task_id} />
        {identity.benchmark_id && <IdentityRow label="Benchmark" value={identity.benchmark_id} />}
        <IdentityRow label="Arm" value={identity.arm} />
        <IdentityRow label="Trial" value={identity.trial} />
        {identity.repository && <IdentityRow label="Repository" value={identity.repository} />}
        {identity.issue != null && <IdentityRow label="Issue" value={identity.issue} />}
        {identity.kind && <IdentityRow label="Kind" value={identity.kind} />}
      </div>

      <div className="space-y-1 text-xs">
        <IdentityRow label="Starting revision" value={side.starting_revision} />
        <IdentityRow
          label={`Fingerprint (${side.task_fingerprint_kind})`}
          value={side.task_fingerprint}
        />
      </div>

      <div
        className="rounded-lg border border-border bg-muted p-3 text-xs space-y-1"
        data-testid="attempt-outcome"
      >
        <IdentityRow label="Status" value={outcome.status} />
        {outcome.outcome != null && <IdentityRow label="Outcome" value={outcome.outcome} />}
        {outcome.verification_passed != null && (
          <IdentityRow
            label="Verification"
            value={outcome.verification_passed ? 'passed' : 'failed'}
          />
        )}
        <IdentityRow label="Outcome class" value={outcome.outcome_class} />
      </div>

      {side.credited_step && (
        <p className="text-xs text-muted-foreground" data-testid="attempt-credited-step">
          Credited step: {side.credited_step.kind ?? '—'} (
          {side.credited_step.model ?? side.credited_step.agent ?? 'unknown model'})
        </p>
      )}

      {side.steps.length > 0 && (
        <div>
          <p className="text-xs font-medium text-muted-foreground mb-1">
            Steps ({side.steps.length})
          </p>
          <ul className="space-y-1">
            {side.steps.map((step: AttemptStep, index: number) => (
              <StepRow
                key={step.source_id ?? index}
                step={step}
                index={index}
              />
            ))}
          </ul>
        </div>
      )}

      {side.missing_fields.length > 0 && (
        <p className="text-xs text-muted-foreground" data-testid="attempt-missing-fields">
          Not recorded: {side.missing_fields.join(', ')}
        </p>
      )}
    </div>
  )
}

export default function AttemptCompareView({ comparison, onClose }: AttemptCompareViewProps) {
  const [left, right] = comparison.attempts
  const { flags, paired_conclusion } = comparison

  return (
    <section aria-labelledby="attempt-compare-heading" data-testid="attempt-compare-view">
      <Card>
        <CardHeader className="flex items-center justify-between gap-3">
          <h2 id="attempt-compare-heading" className="card-title">
            Compare attempts
          </h2>
          {onClose && (
            <Button
              variant="ghost"
              size="sm"
              onClick={onClose}
              data-testid="attempt-compare-close-btn"
            >
              Close compare
            </Button>
          )}
        </CardHeader>
        <CardBody className="space-y-4">
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <AttemptSide side={left} label="left" />
            <AttemptSide side={right} label="right" />
          </div>

          {flags.length > 0 && (
            <div className="space-y-2" data-testid="attempt-compare-flags">
              <p className="text-xs font-medium text-muted-foreground">Flags</p>
              {flags.map((flag, index: number) => (
                <Alert
                  key={`${flag.code}-${index}`}
                  variant={flag.severity === 'error' ? 'error' : 'info'}
                  className="text-xs"
                  data-testid="attempt-compare-flag"
                  data-flag-code={flag.code}
                >
                  {flag.message}
                </Alert>
              ))}
            </div>
          )}

          <div
            className="rounded-lg border border-border bg-muted p-3"
            data-testid="attempt-paired-conclusion"
            data-level={paired_conclusion.level}
            data-allowed={paired_conclusion.allowed ? 'true' : 'false'}
          >
            <p className="text-xs font-medium text-foreground mb-1">
              {paired_conclusion.allowed
                ? paired_conclusion.level === 'detailed'
                  ? 'Detailed comparison allowed'
                  : 'Outcome-only comparison allowed'
                : 'This pair cannot be compared'}
            </p>
            {paired_conclusion.reasons.length > 0 && (
              <ul className="text-xs text-muted-foreground list-disc pl-4 space-y-0.5">
                {paired_conclusion.reasons.map((reason: string, index: number) => (
                  <li key={index}>{reason}</li>
                ))}
              </ul>
            )}
            {!paired_conclusion.allowed && (
              <p className="text-xs text-muted-foreground mt-1">
                Mixed evidence never supports a winner, cost or speed conclusion.
              </p>
            )}
          </div>
        </CardBody>
      </Card>
    </section>
  )
}
