/**
 * How a selection of history reads: what each reason for leaving an evaluation out means, how a
 * case came out, and what a pair of results says.
 *
 * Kept apart from the panel, like `comparisonFormat`, so the wording and its rules (an error is
 * not a failure, an undecided case is not a pair) are one place and one test.
 */

import type { StatusBadgeTone } from '@readysetcloud/ui'
import type { HistoryCase, HistoryExclusion, PairedArms, PairedCase } from '../../api'

export function formatTs(ts: string): string {
  const date = new Date(ts)
  return Number.isNaN(date.getTime()) ? ts : date.toLocaleString()
}

/** `1 case`, `3 cases`. */
export function plural(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? '' : 's'}`
}

interface ReasonText {
  reason: string
  label: string
  meaning: string
  /** What differed is worth reading one by one, not only counting. */
  telling?: true
}

/** The ones about this suite first: those are what a reader may do something about. */
const REASONS: ReasonText[] = [
  {
    reason: 'incompatible_case_definition',
    label: 'Different cases',
    meaning: 'A case was added, removed or changed, so the questions are not the same.',
    telling: true
  },
  {
    reason: 'incompatible_rubric',
    label: 'Judged differently',
    meaning: 'Another rubric or judge gave the scores.',
    telling: true
  },
  {
    reason: 'incompatible_threshold',
    label: 'Different pass threshold',
    meaning: 'A pass meant something else.',
    telling: true
  },
  {
    reason: 'incomplete',
    label: 'Not finished',
    meaning: 'Still running, failed or cancelled.',
    telling: true
  },
  {
    reason: 'malformed',
    label: 'Cannot be read',
    meaning: 'What was stored cannot be relied on.',
    telling: true
  },
  {
    reason: 'outside_window',
    label: 'Outside the window',
    meaning: 'Ran before or after the times chosen.'
  },
  {
    reason: 'restricted',
    label: 'Restricted',
    meaning: 'Belongs to another user, so nothing else is shown.'
  },
  {
    reason: 'different_suite',
    label: 'Other suites',
    meaning: 'Ran a suite with another name.'
  },
  {
    reason: 'not_suite',
    label: 'Not suites',
    meaning: 'Another kind of evaluation.'
  }
]

export interface ExclusionGroup extends ReasonText {
  exclusions: HistoryExclusion[]
}

/** Exclusions by reason; a reason this version does not know is shown as it came. */
export function groupExclusions(exclusions: HistoryExclusion[]): ExclusionGroup[] {
  const known = new Set(REASONS.map(({ reason }) => reason))
  const others = [...new Set(exclusions.map(({ reason }) => reason))]
    .filter(reason => !known.has(reason))
    .map(reason => ({ reason, label: reason, meaning: '' }))
  return [...REASONS, ...others]
    .map(text => ({
      ...text,
      exclusions: exclusions.filter(({ reason }) => reason === text.reason)
    }))
    .filter(group => group.exclusions.length > 0)
}

/** An error and a missing result are no verdict, so neither reads as a failure. */
export function outcomeBadge(result: HistoryCase): { label: string; tone: StatusBadgeTone } {
  switch (result.outcome) {
    case 'passed':
      return { label: 'Pass', tone: 'success' }
    case 'failed':
      return { label: 'Fail', tone: 'error' }
    case 'missing':
      return { label: 'No result', tone: 'neutral' }
    default:
      return { label: result.status === 'judge_error' ? 'Not judged' : 'Error', tone: 'warning' }
  }
}

/** The score of each repeat one evaluation made: `1.00 · 0.40`, a dash for one never judged. */
export function repeatScores(result: HistoryCase): string {
  return result.scores.map(score => (score === null ? '—' : score.toFixed(2))).join(' · ')
}

export type PairVerdict = 'same' | 'fixed' | 'broken' | 'unpaired'

const UNDECIDED: Record<string, string> = { error: 'has no verdict', missing: 'has no result' }

/** What one case says about the candidate, or why it says nothing. */
export function pairVerdict(entry: PairedCase): { verdict: PairVerdict; text: string } {
  const [reference, candidate] = [entry.reference[0], entry.candidate[0]]
  if (entry.paired) {
    if (reference.outcome === candidate.outcome) {
      return { verdict: 'same', text: reference.outcome === 'passed' ? 'Both pass' : 'Both fail' }
    }
    return candidate.outcome === 'passed'
      ? { verdict: 'fixed', text: 'The candidate fixes it' }
      : { verdict: 'broken', text: 'The candidate breaks it' }
  }
  if (entry.reference.length > 1 || entry.candidate.length > 1) {
    return { verdict: 'unpaired', text: 'Not paired: an arm has more than one evaluation' }
  }
  const undecided = [
    UNDECIDED[reference.outcome] && `the reference ${UNDECIDED[reference.outcome]}`,
    UNDECIDED[candidate.outcome] && `the candidate ${UNDECIDED[candidate.outcome]}`
  ].filter(Boolean)
  return { verdict: 'unpaired', text: `Not paired: ${undecided.join(' and ')}` }
}

/** The pairing in a sentence or two: how much of it there is, and what it shows. */
export function pairSummary(paired: PairedArms): string {
  const crowded = [
    { arm: paired.reference_arm, count: paired.reference_evaluations.length },
    { arm: paired.candidate_arm, count: paired.candidate_evaluations.length }
  ].filter(({ count }) => count > 1)
  if (crowded.length > 0) {
    const counts = crowded.map(({ arm, count }) => `${arm} has ${count}`).join(' and ')
    return `Nothing is paired: a case needs exactly one evaluation of each arm, and ${counts} in this window. Narrow the window to one run of each.`
  }
  const count = (verdict: PairVerdict) =>
    paired.cases.filter(entry => pairVerdict(entry).verdict === verdict).length
  const of = `${paired.paired_cases} of ${plural(paired.cases.length, 'case')} paired.`
  if (paired.paired_cases === 0) return of
  return `${of} ${paired.candidate_arm} fixes ${count('fixed')} and breaks ${count('broken')}.`
}
