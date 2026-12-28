/** Optimize answers as the server gives them, for the store's and the panel's tests. */

import type {
  CaseOutcome,
  CompatibleEvaluation,
  CompatibleHistory,
  HistoryCase,
  PairedArms
} from '../../../api'

export const CASE_IDS = ['refund', 'hours']

export function historyCase(
  id: string,
  outcome: CaseOutcome = 'passed',
  overrides: Partial<HistoryCase> = {}
): HistoryCase {
  const score = { passed: 1, failed: 0.2, error: null, missing: null }[outcome]
  return {
    id,
    outcome,
    status: outcome === 'missing' ? null : outcome,
    score,
    scores: outcome === 'missing' ? [] : [score],
    repeats: [],
    run_ids: [],
    ...overrides
  }
}

export function compatible(
  evaluationId: string,
  arm: string | null,
  overrides: Partial<CompatibleEvaluation> = {}
): CompatibleEvaluation {
  return {
    evaluation_id: evaluationId,
    ts: '2026-08-10T12:00:00+00:00',
    arm,
    status: 'completed',
    repeats: 1,
    cases: CASE_IDS.map(id => historyCase(id)),
    counts: { passed: 2, failed: 0, error: 0, missing: 0 },
    ...overrides
  }
}

/** Two arms with one evaluation each; `arms` follows from the evaluations given. */
export function history(overrides: Partial<CompatibleHistory> = {}): CompatibleHistory {
  const evaluations = overrides.compatible ?? [
    compatible('eval-p', 'primary'),
    compatible('eval-f', 'fallback', { ts: '2026-08-11T12:00:00+00:00' })
  ]
  const byArm = new Map<string | null, string[]>()
  for (const { arm, evaluation_id: id } of evaluations) {
    byArm.set(arm, [...(byArm.get(arm) ?? []), id])
  }
  return {
    source:
      evaluations.length === 0
        ? null
        : {
            suite_name: 'support',
            definition_fingerprint: 'aaaa',
            case_ids: CASE_IDS,
            pass_threshold: 0.7,
            rubric_fingerprint: 'bbbb',
            canonical_evaluation_id: evaluations[evaluations.length - 1].evaluation_id
          },
    window: { since: null, until: null },
    compatible: evaluations,
    exclusions: [],
    arms: [...byArm].map(([arm, ids]) => ({ arm, evaluations: ids, count: ids.length })),
    truncated: false,
    ...overrides
  }
}

/** `primary` against `fallback`: the first case paired, the second not, for want of a result. */
export function paired(overrides: Partial<PairedArms> = {}): PairedArms {
  return {
    reference_arm: 'primary',
    candidate_arm: 'fallback',
    reference_evaluations: ['eval-p'],
    candidate_evaluations: ['eval-f'],
    cases: [
      {
        id: 'refund',
        reference: [{ evaluation_id: 'eval-p', ...historyCase('refund') }],
        candidate: [{ evaluation_id: 'eval-f', ...historyCase('refund', 'failed') }],
        paired: true
      },
      {
        id: 'hours',
        reference: [{ evaluation_id: 'eval-p', ...historyCase('hours') }],
        candidate: [{ evaluation_id: 'eval-f', ...historyCase('hours', 'missing') }],
        paired: false
      }
    ],
    paired_cases: 1,
    ...overrides
  }
}
