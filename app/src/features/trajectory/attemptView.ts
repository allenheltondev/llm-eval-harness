/**
 * A comparison of two attempts (`GET /trajectories/compare`), in a reader's words.
 *
 * Pure. What the two show, whether they are a pair and what may be concluded are the
 * server's; this only says it. Nothing here compares a cost, a time or a step: where the
 * server allows a conclusion it is about the outcomes, and that is all that is put in words.
 */

import type { AlertVariant, StatusBadgeTone } from '@readysetcloud/ui'
import type {
  Attempt,
  AttemptComparisonDocument,
  AttemptFlag,
  AttemptJobStep,
  AttemptUsage,
  EvidenceLevel
} from '../../api'
import { formatUsd } from '../../components/cost'

export const EVIDENCE: Record<EvidenceLevel, { label: string; detail: string }> = {
  detailed: { label: 'Detailed', detail: 'every tool call, with its input and output' },
  step_summary: {
    label: 'Step summary',
    detail: 'what each step was and how it came out, not what it did'
  },
  aggregate: { label: 'Totals only', detail: 'what it used, and none of its steps' },
  identity_only: { label: 'Identity only', detail: 'which attempt it was, and nothing it did' }
}

/** How an attempt came out, and the design-system tone that reads as. */
export function outcomeLabel(attempt: Attempt): { text: string; tone: StatusBadgeTone } {
  const run = attempt.source === 'native_run'
  switch (attempt.outcome.outcome_class) {
    case 'success':
      // A run that completed answered. Whether the answer is right is an evaluation's to say.
      return { text: run ? 'Completed' : 'Succeeded', tone: 'success' }
    case 'failure':
      return { text: run ? 'Errored' : 'Failed', tone: 'error' }
    case 'not_attributable':
      return { text: 'Not the agent’s doing', tone: 'neutral' }
    default:
      return { text: 'Unresolved', tone: 'warning' }
  }
}

/**
 * What an attempt's outcome rests on: each result reported for a job, by whom, and why a run
 * has the one it has. Nothing for a run that completed, which has already been said.
 */
export function outcomeDetail({ source, outcome }: Attempt): string {
  const { status, outcome: runner, updraft_outcome: factory, verification_passed: passed } = outcome
  if (source === 'native_run') {
    const { message } = (outcome.error ?? {}) as { message?: unknown }
    if (typeof message === 'string') return message
    return outcome.outcome_class === 'unresolved' ? (status ?? '') : ''
  }
  return [
    status,
    runner && `runner: ${runner}`,
    factory && `software factory: ${factory}`,
    typeof passed === 'boolean' && `verification ${passed ? 'passed' : 'failed'}`
  ]
    .filter(Boolean)
    .join(' · ')
}

/** `acme/app#12`, or what of it is known. */
export function issueLabel({ identity }: Attempt): string | null {
  const issue = identity.issue === null ? '' : `#${identity.issue}`
  return `${identity.repository ?? ''}${issue}` || null
}

/** Who did a step's work: `main · model-x · high effort`, saying so when no model was named. */
export function workerLabel(step: Pick<AttemptJobStep, 'agent' | 'model' | 'effort'>): string {
  return [step.agent, step.model ?? 'model not recorded', step.effort && `${step.effort} effort`]
    .filter(Boolean)
    .join(' · ')
}

function count(value: unknown): string | null {
  return typeof value === 'number' ? value.toLocaleString() : null
}

export function milliseconds(value: unknown): string | null {
  if (typeof value !== 'number') return null
  if (value < 1000) return `${Math.round(value)} ms`
  const seconds = value / 1000
  return seconds < 60 ? `${seconds.toFixed(1)} s` : `${(seconds / 60).toFixed(1)} min`
}

/** What an attempt or a step used, as reported. An unreported cost reads `unknown`, never $0. */
export function usageLabel(usage: AttemptUsage | null): string | null {
  if (!usage) return null
  const read = count(usage.input_tokens)
  const wrote = count(usage.output_tokens)
  return [
    `cost ${formatUsd(usage.cost_usd)}`,
    read && `${read} tokens in`,
    wrote && `${wrote} tokens out`,
    // A run reports its model's latency, a job how long it ran.
    milliseconds(usage.duration_ms ?? usage.latency_ms)
  ]
    .filter(Boolean)
    .join(' · ')
}

const FIELDS: Record<string, string> = {
  attempt_id: 'id',
  source_id: 'id',
  task_id: 'case',
  benchmark_id: 'benchmark',
  kind: 'kind of job',
  task_fingerprint: 'the text it was given',
  verification_passed: 'verification',
  cost_usd: 'cost',
  duration_ms: 'duration'
}

/** What only a job has, so that a run is not missing. */
const OF_JOBS = ['benchmark_id', 'repository', 'issue', 'kind', 'credited_step']

/** What an attempt's record could have said and does not. */
export function missingFromAttempt({ source, missing_fields: fields }: Attempt): string | null {
  return missingLabel(
    source === 'native_run' ? fields.filter(name => !OF_JOBS.includes(name)) : fields
  )
}

/** The fields a record does not say, in words; `null` when it says them all. */
export function missingLabel(fields: string[]): string | null {
  if (fields.length === 0) return null
  return `Not recorded: ${fields.map(name => FIELDS[name] ?? name.replace(/_/g, ' ')).join(', ')}`
}

/** What a job's step should have said and did not. Only a review has a review to report. */
export function missingFromStep(step: AttemptJobStep): string | null {
  return missingLabel(
    step.kind === 'review'
      ? step.missing_fields
      : step.missing_fields.filter(name => name !== 'review')
  )
}

/** How the two came out, as one sentence. Only for a pair the server allows a conclusion on. */
export function outcomeSentence([left, right]: [Attempt, Attempt]): string {
  const said = ({ source, outcome }: Attempt) => {
    const succeeded = outcome.outcome_class === 'success'
    if (source === 'native_run') return succeeded ? 'completed' : 'ended in an error'
    return succeeded ? 'succeeded' : 'failed'
  }
  return said(left) === said(right)
    ? `Both attempts ${said(left)}.`
    : `The left attempt ${said(left)}; the right ${said(right)}.`
}

export interface Conclusion {
  variant: AlertVariant
  title: string
  text: string
  /** Why nothing may be concluded, when nothing may. */
  reasons: string[]
  /** What else to know about the pair: the flags the reasons do not already state. */
  notes: AttemptFlag[]
}

/** What may be concluded from the two together, and no more. */
export function conclusionOf(comparison: AttemptComparisonDocument): Conclusion {
  const { level, allowed, reasons } = comparison.paired_conclusion
  const notes = comparison.flags.filter(flag => !reasons.includes(flag.message))
  if (!allowed || level === 'none') {
    return {
      variant: 'error',
      title: 'These attempts are not a pair',
      text: 'Read each on its own: nothing follows from the two together.',
      reasons,
      notes
    }
  }
  const outcomes = outcomeSentence(comparison.attempts)
  if (level === 'detailed') {
    return {
      variant: 'success',
      title: 'Outcomes and calls can be compared',
      text: `${outcomes} Both recorded every call, so what each did can be compared too.`,
      reasons,
      notes
    }
  }
  return {
    variant: 'info',
    title: 'Only the outcomes can be compared',
    text: `${outcomes} Which was cheaper, faster or took better steps does not follow: that takes every call recorded on both sides.`,
    reasons,
    notes
  }
}
