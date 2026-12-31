/**
 * What a comparison of two attempts says, in words (`GET /attempts/compare`).
 *
 * Pure. The server decides whether two attempts match and what the pair supports; this words
 * it, and keeps two rules in one place: what nobody recorded says so (never blank, never
 * zero), and a difference is worked out only for a pair the server says supports one.
 */

import type { BadgeVariant, StatusBadgeTone } from '@readysetcloud/ui'
import type {
  Attempt,
  AttemptComparison,
  AttemptFlag,
  AttemptUsage,
  EvidenceLevel,
  UpdraftAttemptStep
} from '../api'
import { formatUsd } from './cost'

export const NOT_RECORDED = 'Not recorded'

/** How much an attempt recorded, and what that means for reading it. */
export const EVIDENCE: Record<EvidenceLevel, { label: string; detail: string }> = {
  detailed: { label: 'Every tool call', detail: 'each call with its input, output and time' },
  step_summary: {
    label: 'Step summaries',
    detail: 'one per agent run, without the tool calls it made'
  },
  aggregate: { label: 'Totals only', detail: 'tokens, cost and time, without any steps' },
  identity_only: { label: 'Outcome only', detail: 'nothing of how the attempt went' }
}

export const OUTCOMES: Record<
  Attempt['outcome']['outcome_class'],
  { label: string; tone: StatusBadgeTone }
> = {
  success: { label: 'Succeeded', tone: 'success' },
  failure: { label: 'Failed', tone: 'error' },
  unresolved: { label: 'Not known', tone: 'warning' },
  not_attributable: { label: "Not the agent's", tone: 'neutral' }
}

export const SEVERITIES: Record<AttemptFlag['severity'], { label: string; variant: BadgeVariant }> =
  {
    error: { label: 'Problem', variant: 'error' },
    warning: { label: 'Caution', variant: 'warning' }
  }

/** A commit as people read it: its first 7 characters. */
const shortSha = (sha: string): string => sha.slice(0, 7)

/** `850 ms`, `12.4 s`, `3m 5s`: a tool call takes milliseconds, a job minutes. */
export function time(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`
  const seconds = Math.round(ms / 1000)
  return `${Math.floor(seconds / 60)}m ${seconds % 60}s`
}

/* -------------------------------------------------------------------------- */
/* What the pair supports                                                     */
/* -------------------------------------------------------------------------- */

function howTheyEnded([left, right]: [Attempt, Attempt]): string {
  const [l, r] = [left.outcome.outcome_class, right.outcome.outcome_class]
  if (l === r) return l === 'success' ? 'Both succeeded.' : 'Both failed.'
  return l === 'success'
    ? 'The left attempt succeeded and the right one failed.'
    : 'The left attempt failed and the right one succeeded.'
}

/** The one conclusion the pair supports, or that it supports none. */
export function verdict({ attempts, paired_conclusion }: AttemptComparison): {
  tone: 'success' | 'info' | 'error'
  title: string
  text: string
} {
  switch (paired_conclusion.level) {
    case 'detailed':
      return {
        tone: 'success',
        title: 'These attempts compare in detail',
        text: `${howTheyEnded(attempts)} Both recorded every tool call. It is still one pair: a difference is between these two attempts, not between their arms.`
      }
    case 'outcome_only':
      return {
        tone: 'info',
        title: 'Only how these attempts ended compares',
        text: `${howTheyEnded(attempts)} What each did, used and took is shown as recorded, not as a comparison.`
      }
    default:
      return {
        tone: 'error',
        title: 'No conclusion can be drawn from this pair',
        text: 'Both are shown as recorded, to be read and not to be ranked.'
      }
  }
}

/* -------------------------------------------------------------------------- */
/* What each side was, and what it used                                       */
/* -------------------------------------------------------------------------- */

/** `verification passed`, or `null` where it was not recorded. */
export function verification(passed: boolean | null): string | null {
  return passed === null ? null : `verification ${passed ? 'passed' : 'failed'}`
}

/** What was recorded of how an attempt ended, beyond what its label (`OUTCOMES`) already says. */
export function outcomeDetail({ outcome }: Attempt): string {
  const recorded = outcome.outcome ?? outcome.status
  const said =
    recorded === null ||
    outcome.outcome_class === 'success' ||
    (outcome.outcome_class === 'failure' && ['failed', 'error'].includes(recorded))
  return [!said && `recorded as ${recorded}`, verification(outcome.verification_passed)]
    .filter(Boolean)
    .join(', ')
}

export interface AttemptRow {
  label: string
  /** Left, then right; `null` where it was not recorded. */
  values: [string | null, string | null]
  /** The value in full, where the one shown is shortened. */
  titles?: [string | null, string | null]
  /** Right against left, for a pair that supports it; absent otherwise. */
  difference?: string | null
}

type Read = (attempt: Attempt) => string | null

/** `builder · claude-sonnet-5 · high effort`: who ran a step, of what is known. */
export function ranBy(step: {
  agent: string | null
  model: string | null
  effort: string | null
}): string {
  return [step.agent, step.model, step.effort && `${step.effort} effort`]
    .filter(Boolean)
    .join(' · ')
}

function creditedTo(attempt: Attempt): string | null {
  const step = attempt.credited_step
  if (!step) return null
  const who = ranBy(step)
  return `Step ${step.index + 1}, ${step.kind}${who && `: ${who}`}`
}

/**
 * Which attempt each side was. What it was at (a suite's case or a benchmark's task), its arm
 * and its trial are always there, recorded or not: an attempt is picked by them. The rest only
 * a benchmark's job has, so two runs leave it out.
 */
export function identityRows(attempts: [Attempt, Attempt]): AttemptRow[] {
  const row = (label: string, read: Read): AttemptRow => ({
    label,
    values: [read(attempts[0]), read(attempts[1])]
  })
  const runs = attempts.every(attempt => attempt.source === 'native_run')
  const rows = [
    row(runs ? 'Case' : 'Task', a => a.identity.task_id),
    row('Arm', a => a.identity.arm),
    row('Trial', a => a.identity.trial?.toString() ?? null)
  ]
  if (runs) return rows
  return [
    ...rows,
    {
      ...row('Starting revision', a => a.starting_revision && shortSha(a.starting_revision)),
      titles: [attempts[0].starting_revision, attempts[1].starting_revision]
    },
    row('Benchmark', a => a.identity.benchmark_id),
    row('Issue', ({ identity: { repository, issue } }) =>
      repository && issue !== null ? `${repository}#${issue}` : repository
    ),
    row('Kind of job', a => a.identity.kind),
    row('Credited to', creditedTo)
  ]
}

const count = (value: number): string => value.toLocaleString()

/** What can be used, and how each reads. A run and a job time different things, so each has a row. */
const MEASURES: { label: string; key: keyof AttemptUsage; format: (value: number) => string }[] = [
  { label: 'Cost', key: 'cost_usd', format: formatUsd },
  { label: 'Input tokens', key: 'input_tokens', format: count },
  { label: 'Output tokens', key: 'output_tokens', format: count },
  { label: 'Model latency', key: 'latency_ms', format: time },
  { label: 'Job time', key: 'duration_ms', format: time }
]

function differenceBetween(
  left: number | null,
  right: number | null,
  format: (value: number) => string
): string | null {
  if (left === null || right === null) return null
  if (left === right) return 'Same'
  return `${right > left ? '+' : '−'}${format(Math.abs(right - left))}`
}

/** What each side used, for whatever either recorded: always the cost, if only to say it is not. */
export function usageRows({ attempts, paired_conclusion }: AttemptComparison): AttemptRow[] {
  const comparable = paired_conclusion.level === 'detailed'
  return MEASURES.flatMap(({ label, key, format }) => {
    const [left, right] = attempts.map(({ usage }) => {
      const value = usage?.[key]
      return typeof value === 'number' ? value : null
    })
    if (left === null && right === null && key !== 'cost_usd') return []
    const shown = (value: number | null) => (value === null ? null : format(value))
    return [
      {
        label,
        values: [shown(left), shown(right)],
        ...(comparable ? { difference: differenceBetween(left, right, format) } : {})
      }
    ]
  })
}

/* -------------------------------------------------------------------------- */
/* Steps                                                                      */
/* -------------------------------------------------------------------------- */

const FIELD_NAMES: Record<string, string> = {
  source_id: 'id',
  duration_ms: 'time',
  cost_usd: 'cost',
  model_source: 'model source',
  verification_passed: 'verification'
}

/** What a step did not record, in words, or `null` when it is all there. */
export function gaps(missing: string[], step?: UpdraftAttemptStep): string | null {
  const names = missing
    // With no usage at all, its cost goes without saying; only a review step has a review.
    .filter(field => field !== 'cost_usd' || !missing.includes('usage'))
    .filter(field => field !== 'review' || step?.kind === 'review')
    .map(field => FIELD_NAMES[field] ?? field)
  return names.length > 0 ? names.join(', ') : null
}

/** `$1.20 · 1,000 in · 200 out`: what one step of a job used, of what it reported. */
export function stepUsage(usage: AttemptUsage | null): string | null {
  if (!usage) return null
  const parts = [
    usage.cost_usd !== null && formatUsd(usage.cost_usd),
    typeof usage.input_tokens === 'number' && `${count(usage.input_tokens)} in`,
    typeof usage.output_tokens === 'number' && `${count(usage.output_tokens)} out`,
    typeof usage.duration_ms === 'number' && time(usage.duration_ms)
  ].filter(Boolean)
  return parts.length > 0 ? parts.join(' · ') : null
}
