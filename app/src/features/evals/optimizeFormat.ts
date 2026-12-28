/**
 * What Optimize calls things: how a case came out, why an evaluation was left out, and the
 * order those reasons are shown in.
 *
 * Kept apart from the panel so the distinctions it exists to make -- a failure is not an
 * error, and an error is not a missing result -- are one place and one test.
 */

import type { StatusBadgeTone } from '@readysetcloud/ui'
import type { ExclusionReason, HistoryCase, HistoryExclusion } from '../../api'

/** A moment as the reader's clock shows it; text that is not a time is shown as it came. */
export function when(ts: string): string {
  const date = new Date(ts)
  return Number.isNaN(date.getTime()) ? ts : date.toLocaleString()
}

/** `1 evaluation`, `2 evaluations`. */
export function countOf(count: number, noun: string): string {
  return `${count.toLocaleString()} ${noun}${count === 1 ? '' : 's'}`
}

/** How a case came out, in a word. An answer nobody judged is not a run that never answered. */
export function outcomeText(result: Pick<HistoryCase, 'outcome' | 'status'>): {
  label: string
  tone: StatusBadgeTone
} {
  switch (result.outcome) {
    case 'passed':
      return { label: 'Pass', tone: 'success' }
    case 'failed':
      return { label: 'Fail', tone: 'error' }
    case 'missing':
      return { label: 'Missing', tone: 'neutral' }
    default:
      return { label: result.status === 'judge_error' ? 'Not judged' : 'Error', tone: 'warning' }
  }
}

/**
 * A case's score, then each repeat's when it ran more than once: `0.75 (1.00 · 0.50)`.
 * Nothing for a case without a score: its repeats' zeros are runs that never answered.
 */
export function scoreText({ score, scores }: Pick<HistoryCase, 'score' | 'scores'>): string {
  if (score === null) return ''
  const repeats = scores.map(each => each?.toFixed(2) ?? '—').join(' · ')
  return scores.length < 2 ? score.toFixed(2) : `${score.toFixed(2)} (${repeats})`
}

/** Why a case that errored did, when the result says. */
export function errorText(error: HistoryCase['error']): string | null {
  const { message, code } = error ?? {}
  if (typeof message === 'string' && message !== '') return message
  return typeof code === 'string' && code !== '' ? code : null
}

interface ReasonText {
  title: string
  /** What the reason means for the reader. */
  about: string
}

/** Every reason, the ones a reader can act on first. */
const REASONS: Array<[ExclusionReason, ReasonText]> = [
  [
    'incompatible_case_definition',
    {
      title: 'Different cases',
      about: 'A case was added, removed or changed, so these answered other questions.'
    }
  ],
  [
    'incompatible_rubric',
    { title: 'Judged differently', about: 'Another rubric, judge or judge panel scored these.' }
  ],
  [
    'incompatible_threshold',
    {
      title: 'Another pass threshold',
      about: 'The same score could pass in one evaluation and fail in the other.'
    }
  ],
  [
    'incomplete',
    { title: 'Did not complete', about: 'Still running, stopped early, or left no result.' }
  ],
  [
    'malformed',
    { title: 'Unreadable', about: 'The stored record is damaged or missing what this needs.' }
  ],
  ['outside_window', { title: 'Outside the dates', about: 'Change the dates to include these.' }],
  [
    'restricted',
    {
      title: "Someone else's",
      about: 'These belong to other people on this stack. Nothing more is shown about them.'
    }
  ],
  ['different_suite', { title: 'Another suite', about: 'These did not run the suite you chose.' }],
  [
    'not_suite',
    { title: 'Not a suite', about: 'These graded single prompts or existing runs, not a suite.' }
  ]
]

/** Reasons that are not about the suite chosen: most of a history, and rarely of interest. */
const OTHER_SUITES = new Set<string>(['different_suite', 'not_suite'])
/** A longer list than this starts closed. */
const LONG_LIST = 10

/**
 * How many evaluations of the suite itself were left out. Someone else's are not counted:
 * the server does not say which suite they ran.
 */
export function leftOutOfSuite(exclusions: HistoryExclusion[]): number {
  return exclusions.filter(({ reason }) => !OTHER_SUITES.has(reason) && reason !== 'restricted')
    .length
}

export interface ExclusionGroup extends ReasonText {
  reason: string
  exclusions: HistoryExclusion[]
  /** Whether its evaluations are listed without being asked for. */
  open: boolean
}

/** Exclusions by reason, in the order above. A reason from a newer server goes last, by name. */
export function groupExclusions(exclusions: HistoryExclusion[]): ExclusionGroup[] {
  const known = new Map<string, ReasonText>(REASONS)
  const order = [...known.keys()]
  const byReason = new Map<string, HistoryExclusion[]>()
  for (const exclusion of exclusions) {
    const members = byReason.get(exclusion.reason)
    if (members) members.push(exclusion)
    else byReason.set(exclusion.reason, [exclusion])
  }
  const rank = (reason: string) => (known.has(reason) ? order.indexOf(reason) : order.length)
  return [...byReason.entries()]
    .sort(([a], [b]) => rank(a) - rank(b))
    .map(([reason, members]) => ({
      reason,
      ...(known.get(reason) ?? { title: reason, about: '' }),
      exclusions: members,
      open: !OTHER_SUITES.has(reason) && members.length <= LONG_LIST
    }))
}
