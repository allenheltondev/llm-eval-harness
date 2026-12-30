/**
 * How two compared attempts read (`GET /trajectories/compare`, #122).
 *
 * Words and rows only. What the pair supports is the server's decision
 * (`paired_conclusion`), and nothing here adds to it: no difference is taken between the
 * sides, and neither is called better, cheaper or faster. What a side did not record is
 * `null` here and says so where it is shown, never a dash that could be a zero.
 */

import type {
  AgentStep,
  AttemptOutcome,
  AttemptUsage,
  EvidenceLevel,
  TrajectoryAttempt,
  TrajectoryComparison
} from '../api'
import { formatUsd } from './cost'

export const NOT_RECORDED = 'Not recorded'

/* -------------------------------------------------------------------------- */
/* The pair                                                                   */
/* -------------------------------------------------------------------------- */

export interface Verdict {
  tone: 'error' | 'info' | 'success'
  title: string
  text: string
}

/** What the pair supports, said plainly. */
export function verdict({
  attempts: [left, right],
  paired_conclusion: { level }
}: TrajectoryComparison): Verdict {
  if (level === 'none') {
    return {
      tone: 'error',
      title: 'Nothing can be concluded from this pair',
      text: 'What each attempt recorded is below, but the two do not support a comparison:'
    }
  }
  const arm = left.identity.arm
  const caution =
    arm !== null && arm === right.identity.arm
      ? `Both are attempts by ${arm}, so the pair says nothing of how it does against another arm.`
      : 'One pair is one observation: it does not rank the two arms.'
  return level === 'detailed'
    ? {
        tone: 'success',
        title: 'These attempts compare call by call',
        text: `Both were given the same task and recorded every tool call. ${caution}`
      }
    : {
        tone: 'info',
        title: 'Only the outcomes compare',
        text:
          'Both were given the same task, so one outcome can be set against the other. The ' +
          `evidence does not support comparing cost, time or how each got there. ${caution}`
      }
}

/** Everything the server found about the pair: its flags, then any reason no flag gave. */
export function findings({
  flags,
  paired_conclusion: { reasons }
}: TrajectoryComparison): { severity: string; message: string }[] {
  const flagged = new Set(flags.map(flag => flag.message))
  return [
    ...flags,
    ...reasons
      .filter(reason => !flagged.has(reason))
      .map(message => ({ severity: 'error', message }))
  ]
}

/* -------------------------------------------------------------------------- */
/* Each side                                                                  */
/* -------------------------------------------------------------------------- */

const EVIDENCE: Record<EvidenceLevel, string> = {
  detailed: 'Every tool call',
  step_summary: 'A summary of each step',
  aggregate: 'Totals only',
  identity_only: 'No steps or totals'
}

export interface Fact {
  label: string
  /** Left, then right; `null` where that side recorded nothing. */
  values: [string | null, string | null]
}

/**
 * What identifies and measures the two attempts, one row each. The first rows are shown
 * even when neither side recorded them, since that is why a pair may not compare; the
 * rest only when one did.
 */
export function facts([left, right]: TrajectoryComparison['attempts']): Fact[] {
  const row = (label: string, read: (attempt: TrajectoryAttempt) => string | null): Fact => ({
    label,
    values: [read(left), read(right)]
  })
  return [
    row('Task', attempt => attempt.identity.task_id),
    row('Arm', attempt => attempt.identity.arm),
    row('Trial', ({ identity }) => (identity.trial === null ? null : String(identity.trial))),
    row('Starting revision', attempt => attempt.starting_revision),
    row('Evidence', attempt => EVIDENCE[attempt.evidence_level] ?? attempt.evidence_level),
    ...[
      row('Benchmark', attempt => attempt.identity.benchmark_id),
      row('Issue', ({ identity: { repository, issue } }) =>
        repository === null ? null : issue === null ? repository : `${repository}#${issue}`
      ),
      row('Job kind', attempt => attempt.identity.kind),
      row('Task fingerprint', attempt =>
        attempt.task_fingerprint === null
          ? null
          : `${attempt.task_fingerprint} (${attempt.task_fingerprint_kind})`
      ),
      row('Credited step', ({ credited_step: step }) =>
        step === null
          ? null
          : [`#${step.index + 1} ${step.kind ?? 'step'}`, whoRan(step)].filter(Boolean).join(' · ')
      ),
      row('Tokens', attempt => tokens(attempt.usage)),
      row('Est. cost', attempt => cost(attempt.usage)),
      row('Time', attempt => time(attempt.usage))
    ].filter(({ values }) => values.some(value => value !== null))
  ]
}

const OUTCOMES = {
  success: { tone: 'success', label: 'Succeeded' },
  failure: { tone: 'error', label: 'Failed' },
  unresolved: { tone: 'warning', label: 'Not known' }
} as const

/** An attempt's outcome, and in what words its source reported it. */
export function outcomeView(outcome: AttemptOutcome) {
  const reported = [outcome.status, outcome.outcome, checks(outcome.verification_passed)]
  return { ...OUTCOMES[outcome.outcome_class], reported: reported.filter(Boolean).join(' · ') }
}

/** What the attempt's CI said, when it said anything. */
function checks(passed: boolean | null): string | null {
  return passed === null ? null : passed ? 'checks passed' : 'checks failed'
}

/* -------------------------------------------------------------------------- */
/* Steps                                                                      */
/* -------------------------------------------------------------------------- */

/** Who did a step: `builder · model-a @ high`. */
export function whoRan(step: Pick<AgentStep, 'agent' | 'model' | 'effort'>): string {
  const model = step.model && step.effort ? `${step.model} @ ${step.effort}` : step.model
  return [step.agent, model].filter(Boolean).join(' · ')
}

/** How a step went, in its own words: its outcome, checks, what it published, its verdict. */
export function stepResult(step: AgentStep): string {
  return [
    step.outcome,
    checks(step.verification_passed),
    step.publication,
    step.review?.verdict && `verdict: ${step.review.verdict}`
  ]
    .filter(Boolean)
    .join(' · ')
}

/** What a step or an attempt used, of what it reported. */
export function usageText(usage: AttemptUsage | null): string {
  return [tokens(usage), cost(usage), time(usage)].filter(Boolean).join(' · ')
}

const FIELDS: Record<string, string> = {
  source_id: 'id',
  duration_ms: 'time',
  cost_usd: 'cost',
  model_source: 'where the model name came from',
  verification_passed: 'checks',
  review: 'verdict'
}

/** The fields a step did not record, by name; `null` when it recorded them all. */
export function missingText(fields: string[]): string | null {
  if (fields.length === 0) return null
  return `${NOT_RECORDED}: ${fields.map(field => FIELDS[field] ?? field.replace(/_/g, ' ')).join(', ')}`
}

/* -------------------------------------------------------------------------- */
/* Figures                                                                    */
/* -------------------------------------------------------------------------- */

const figure = (value: unknown): number | null => (typeof value === 'number' ? value : null)

function tokens(usage: AttemptUsage | null): string | null {
  const read = figure(usage?.input_tokens)
  const written = figure(usage?.output_tokens)
  if (read === null && written === null) return null
  return `${read?.toLocaleString() ?? '?'} in / ${written?.toLocaleString() ?? '?'} out`
}

function cost(usage: AttemptUsage | null): string | null {
  return usage === null || usage.cost_usd === null ? null : formatUsd(usage.cost_usd)
}

/** A job reports its `duration_ms`; a run's metrics call it `latency_ms`. */
function time(usage: AttemptUsage | null): string | null {
  const ms = figure(usage?.duration_ms) ?? figure(usage?.latency_ms)
  return ms === null ? null : elapsed(ms)
}

/** Time as read for a tool call or a whole job: `45 ms`, `2.4 s`, `13m 32s`. */
export function elapsed(ms: number): string {
  if (Math.round(ms) < 1000) return `${Math.round(ms)} ms`
  const seconds = Math.round(ms / 1000)
  if (seconds < 60) return `${(ms / 1000).toFixed(1)} s`
  return `${Math.floor(seconds / 60)}m ${seconds % 60}s`
}
