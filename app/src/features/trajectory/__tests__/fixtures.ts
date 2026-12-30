/** Two attempts' comparison in the server's shape, for the tests of what shows it. */

import type {
  Attempt,
  AttemptCall,
  AttemptComparisonDocument,
  AttemptFlag,
  AttemptJobStep
} from '../../../api'

type NativeAttempt = Extract<Attempt, { source: 'native_run' }>
type JobAttempt = Extract<Attempt, { source: 'updraft_job' }>

export function call(overrides: Partial<AttemptCall> = {}): AttemptCall {
  return {
    source_id: 'tool-1',
    name: 'lookup_order',
    input: { order: 7, api_key: '[redacted]' },
    output: 'shipped',
    duration_ms: 12,
    error: null,
    credited: false,
    missing_fields: [],
    ...overrides
  }
}

/** A native run: everything it recorded is known, and what no run records is not. */
export function nativeAttempt(
  id: string,
  { identity, ...overrides }: Partial<Omit<NativeAttempt, 'source'>> = {}
): NativeAttempt {
  return {
    source: 'native_run',
    evidence_level: 'detailed',
    identity: {
      attempt_id: id,
      task_id: 'refund-1',
      benchmark_id: null,
      arm: 'model-a',
      trial: null,
      repository: null,
      issue: null,
      kind: null,
      ...identity
    },
    starting_revision: null,
    task_fingerprint: 'b'.repeat(16),
    task_fingerprint_kind: 'prompt',
    outcome: { status: 'completed', outcome_class: 'success' },
    credited_step: null,
    steps: [call()],
    usage: { input_tokens: 1200, output_tokens: 50, latency_ms: 900, cost_usd: 0.02 },
    missing_fields: ['benchmark_id', 'trial', 'repository', 'issue', 'kind', 'starting_revision'],
    ...overrides
  }
}

export function jobStep(overrides: Partial<AttemptJobStep> = {}): AttemptJobStep {
  return {
    source_id: 'run_1',
    kind: 'implement',
    agent: 'builder',
    adapter: 'claude',
    model: 'model-x',
    effort: 'high',
    model_source: 'response',
    usage: { input_tokens: 900, cost_usd: 1.25 },
    outcome: 'succeeded',
    verification_passed: true,
    publication: 'opened',
    review: null,
    credited: true,
    missing_fields: ['review'],
    ...overrides
  }
}

export function jobAttempt(
  id: string,
  { identity, ...overrides }: Partial<Omit<JobAttempt, 'source'>> = {}
): JobAttempt {
  return {
    source: 'updraft_job',
    evidence_level: 'step_summary',
    identity: {
      attempt_id: id,
      task_id: 'checkout',
      benchmark_id: 'pilot',
      arm: 'flash',
      trial: 1,
      repository: 'acme/app',
      issue: 12,
      kind: 'implement',
      ...identity
    },
    starting_revision: 'a'.repeat(40),
    task_fingerprint: 'f'.repeat(16),
    task_fingerprint_kind: 'issue',
    outcome: {
      status: 'finished',
      outcome: 'succeeded',
      updraft_outcome: 'succeeded',
      verification_passed: true,
      outcome_class: 'success'
    },
    credited_step: {
      index: 0,
      source_id: 'run_1',
      kind: 'implement',
      agent: 'builder',
      model: 'model-x',
      effort: 'high'
    },
    steps: [
      jobStep(),
      jobStep({
        source_id: 'run_2',
        kind: 'review',
        agent: 'judge',
        model: 'model-r',
        review: { verdict: 'ready-to-merge' },
        credited: false,
        missing_fields: []
      })
    ],
    usage: { input_tokens: 3000, output_tokens: 400, duration_ms: 720_000, cost_usd: 2.5 },
    missing_fields: [],
    ...overrides
  }
}

export const MIXED: AttemptFlag = {
  code: 'mixed_evidence_levels',
  severity: 'warning',
  message: 'The left attempt recorded every call and the right only totals.'
}

/** The comparison of two attempts; allowed in full unless a conclusion says otherwise. */
export function comparison(
  attempts: [Attempt, Attempt],
  conclusion: Partial<AttemptComparisonDocument['paired_conclusion']> = {},
  flags: AttemptFlag[] = []
): AttemptComparisonDocument {
  return {
    attempts,
    flags,
    paired_conclusion: { level: 'detailed', allowed: true, reasons: [], ...conclusion }
  }
}

/** One the server refuses a conclusion on, for one reason. */
export function refused(attempts: [Attempt, Attempt]): AttemptComparisonDocument {
  const message = 'The attempts started from different commits.'
  return comparison(attempts, { level: 'none', allowed: false, reasons: [message] }, [
    { code: 'different_starting_revision', severity: 'error', message }
  ])
}
