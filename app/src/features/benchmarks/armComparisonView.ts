/** What the all-arms page says of a summary: what each number rests on, in words. */

import type { ArmCellState, ArmComparison, ArmPair, ArmSummary, ComparedCell } from '../../api'
import { pct } from './benchmarkView'

/** A family's color slot, by who it is and never by its place: Mistral, Claude, Kiro+Ergo. */
const FAMILY_SLOTS: Record<string, number> = { mistral: 0, claude: 1, kiro: 2 }

export function familySlot(family: string): number | null {
  return FAMILY_SLOTS[family] ?? null
}

/** The states that are no submission, as a reader names them. */
export const STATE_LABELS: Record<ArmCellState, string> = {
  submitted: 'submitted',
  failed: 'failed, nothing submitted',
  not_run: 'not run',
  not_attributable: 'stopped by infrastructure',
  unresolved: 'unresolved',
  pending: 'pending'
}

const REASONS: Record<string, string> = {
  timed_out: 'timed out',
  no_submission: 'no pull request',
  dispatch_refused: 'dispatch refused',
  not_dispatched: 'never dispatched',
  retry_not_dispatched: 'retry never dispatched',
  no_job_on_record: 'no job on record',
  no_event: 'no result arrived',
  event_rejected: 'result could not be read',
  unresolved_outcome: 'outcome unknown',
  reclassified: 'reclassified by hand'
}

export function reasonText(reason: string): string {
  return REASONS[reason] ?? reason.replace(/[_-]/g, ' ')
}

/** `82 of 84 submitted · 1 failed, nothing submitted · 1 not run`: every cell, accounted for. */
export function coverageNote(summary: Pick<ArmSummary, 'cells' | 'states' | 'outcomes'>): string {
  const parts = [`${summary.states.submitted} of ${summary.cells} submitted`]
  for (const state of Object.keys(STATE_LABELS) as ArmCellState[]) {
    if (state !== 'submitted' && summary.states[state] > 0) {
      parts.push(`${summary.states[state]} ${STATE_LABELS[state]}`)
    }
  }
  if (summary.outcomes.ungraded > 0) parts.push(`${summary.outcomes.ungraded} not graded`)
  return parts.join(' · ')
}

/** The same, short enough to sit under a bar. */
export function shortNote(summary: Pick<ArmSummary, 'cells' | 'outcomes'>): string {
  const { no_submission: none, ungraded, pending } = summary.outcomes
  const parts = [`n=${summary.cells}`, `${none} without a submission`]
  if (ungraded > 0) parts.push(`${ungraded} ungraded`)
  if (pending > 0) parts.push(`${pending} pending`)
  return parts.join(' · ')
}

export function reasonsText(summary: Pick<ArmSummary, 'reasons'>): string {
  const found: string[] = []
  for (const reasons of Object.values(summary.reasons)) {
    for (const [reason, count] of Object.entries(reasons)) {
      found.push(`${count} ${reasonText(reason)}`)
    }
  }
  return found.join(', ') || '—'
}

export function meansText(summary: Pick<ArmSummary, 'submitted_mean' | 'reliability_adjusted'>) {
  return `${pct(summary.submitted_mean.value)} / ${pct(summary.reliability_adjusted.value)}`
}

const INELIGIBLE: Record<string, string> = {
  model_unreported: 'did not report a model',
  effort_unreported: 'did not report an effort',
  model_mixed: 'ran more than one model',
  effort_mixed: 'ran more than one effort',
  nothing_ran: 'never ran',
  ungraded: 'not graded',
  pending: 'still pending'
}

/** `84 cells did not report a model`, for each reason an arm may not be ranked. */
export function ineligibleText(reasons: { code: string; cells: number }[]): string {
  return reasons.map(r => `${r.cells} cells ${INELIGIBLE[r.code] ?? r.code}`).join('; ')
}

/** The pairs worth a row: the families, then each two arms paired in one tier. */
export function shownPairs(comparison: ArmComparison): { pair: ArmPair; label: string }[] {
  const families = new Map(comparison.families.map(f => [f.id, f.label]))
  const arms = new Map(comparison.arms.map(a => [a.id, a]))
  return [
    ...comparison.pairs.families.map(pair => ({
      pair,
      label: `${families.get(pair.a) ?? pair.a} − ${families.get(pair.b) ?? pair.b}`
    })),
    ...comparison.pairs.arms
      .filter(pair => {
        const [a, b] = [arms.get(pair.a), arms.get(pair.b)]
        return a?.paired_tier && a.paired_tier === b?.paired_tier
      })
      .map(pair => ({
        pair,
        label: `${arms.get(pair.a)!.label} − ${arms.get(pair.b)!.label}`
      }))
  ]
}

/** A cell in a few characters: `✓ 10/10`, `11/12`, or how it ended with nothing. */
export function cellText(cell: ComparedCell): string {
  if (cell.state !== 'submitted') return CELL_ENDS[cell.state]
  if (!cell.graded) return 'ungraded'
  return `${cell.full_pass ? '✓ ' : ''}${cell.tests_passed}/${cell.tests_total}`
}

const CELL_ENDS: Record<Exclude<ArmCellState, 'submitted'>, string> = {
  failed: '✕ failed',
  not_run: '✕ not run',
  not_attributable: '✕ infra',
  unresolved: '✕ unknown',
  pending: '… pending'
}

/** The same in a sentence, with why and what decided it. */
export function cellExplained(cell: ComparedCell): string {
  const parts = [STATE_LABELS[cell.state]]
  if (cell.reason) parts.push(reasonText(cell.reason))
  if (cell.attribution === 'grade') {
    parts.push(`counted on its grade; its job ended ${cell.job_outcomes.join(', ')}`)
  }
  if (cell.attribution === 'manual') {
    parts.push(`reclassified by hand from ${STATE_LABELS[cell.reported_state]}`)
  }
  return parts.join(' · ')
}
