/** Comparisons of two attempts in the server's shape (`GET /attempts/compare`), for tests. */

import type {
  AttemptComparison,
  NativeAttempt,
  NativeAttemptStep,
  UpdraftAttempt,
  UpdraftAttemptStep
} from '../../api'

export function call(overrides: Partial<NativeAttemptStep> = {}): NativeAttemptStep {
  return {
    source_id: 'call-1',
    name: 'read_file',
    input: { path: 'src/app.py' },
    output: 'ok',
    duration_ms: 120,
    error: null,
    credited: false,
    missing_fields: [],
    ...overrides
  }
}

/** A run of `refund-1` by `model-a`, every call recorded. */
export function native(overrides: Partial<NativeAttempt> = {}): NativeAttempt {
  return {
    source: 'native_run',
    evidence_level: 'detailed',
    identity: {
      attempt_id: 'run-1',
      task_id: 'refund-1',
      benchmark_id: null,
      arm: 'model-a',
      trial: null,
      repository: null,
      issue: null,
      kind: null
    },
    starting_revision: null,
    task_fingerprint: 'f'.repeat(16),
    task_fingerprint_kind: 'prompt',
    outcome: {
      status: 'completed',
      outcome: null,
      verification_passed: null,
      outcome_class: 'success'
    },
    credited_step: null,
    steps: [call(), call({ source_id: 'call-2', name: 'issue_refund' })],
    usage: { cost_usd: 0.01, input_tokens: 1000, output_tokens: 200, latency_ms: 900 },
    missing_fields: ['trial', 'starting_revision', 'credited_step'],
    ...overrides
  }
}

export function step(overrides: Partial<UpdraftAttemptStep> = {}): UpdraftAttemptStep {
  return {
    source_id: 'run_impl',
    kind: 'implement',
    agent: 'builder',
    adapter: 'claude',
    model: 'model-a',
    effort: 'high',
    model_source: 'response',
    usage: { cost_usd: 1.2, input_tokens: 1000, output_tokens: 200, duration_ms: 185_000 },
    outcome: 'succeeded',
    verification_passed: true,
    publication: 'published',
    review: null,
    credited: true,
    missing_fields: ['review'],
    ...overrides
  }
}

/** Trial 1 of `auth-fix` by the `flash` team: a builder's step, then its reviewer's. */
export function updraft(overrides: Partial<UpdraftAttempt> = {}): UpdraftAttempt {
  return {
    source: 'updraft_job',
    evidence_level: 'step_summary',
    identity: {
      attempt_id: 'updraft-prod#job-1',
      task_id: 'auth-fix',
      benchmark_id: 'bench-1',
      arm: 'flash',
      trial: 1,
      repository: 'acme/app',
      issue: 12,
      kind: 'implement'
    },
    starting_revision: 'a'.repeat(40),
    task_fingerprint: 'c'.repeat(16),
    task_fingerprint_kind: 'issue',
    outcome: {
      status: 'finished',
      outcome: 'succeeded',
      verification_passed: true,
      outcome_class: 'success'
    },
    credited_step: {
      index: 0,
      source_id: 'run_impl',
      kind: 'implement',
      agent: 'builder',
      model: 'model-a',
      effort: 'high'
    },
    steps: [
      step(),
      step({
        source_id: 'run_review',
        kind: 'review',
        agent: 'critic',
        model: 'model-r',
        effort: null,
        usage: null,
        verification_passed: null,
        publication: null,
        review: { verdict: 'ready-to-merge' },
        credited: false,
        missing_fields: ['effort', 'usage', 'verification_passed', 'publication', 'cost_usd']
      })
    ],
    usage: { cost_usd: 1.5, input_tokens: 1500, output_tokens: 300, duration_ms: 185_000 },
    missing_fields: [],
    ...overrides
  }
}

/** Two runs of one case by two models, that compare in detail, unless overridden. */
export function comparison(overrides: Partial<AttemptComparison> = {}): AttemptComparison {
  const second = native()
  return {
    attempts: [
      native(),
      native({
        identity: { ...second.identity, attempt_id: 'run-2', arm: 'model-b' },
        outcome: { ...second.outcome, status: 'error', outcome_class: 'failure' },
        usage: { cost_usd: 0.012, input_tokens: 800, output_tokens: 200, latency_ms: 2400 }
      })
    ],
    flags: [],
    paired_conclusion: { level: 'detailed', allowed: true, reasons: [] },
    ...overrides
  }
}

/** A run beside a job: one with every call, one with step summaries, and no revision to share. */
export function mixed(): AttemptComparison {
  return comparison({
    attempts: [native(), updraft()],
    flags: [
      {
        code: 'different_task',
        severity: 'error',
        message: 'The attempts did not run the same task: their task ids differ.'
      },
      {
        code: 'mixed_evidence_levels',
        severity: 'warning',
        message: 'The attempts recorded different levels of evidence.'
      }
    ],
    paired_conclusion: { level: 'none', allowed: false, reasons: ['different_task'] }
  })
}
