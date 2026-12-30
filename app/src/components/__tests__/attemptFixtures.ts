/** Two attempts compared, in the server's shape (`GET /trajectories/compare`), for tests. */

import type {
  AgentStep,
  AttemptIdentity,
  ToolCallStep,
  TrajectoryAttempt,
  TrajectoryComparison
} from '../../api'

type NativeRun = Extract<TrajectoryAttempt, { source: 'native_run' }>
type UpdraftJob = Extract<TrajectoryAttempt, { source: 'updraft_job' }>

const NOBODY: AttemptIdentity = {
  attempt_id: null,
  task_id: null,
  benchmark_id: null,
  arm: null,
  trial: null,
  repository: null,
  issue: null,
  kind: null
}

export function toolCall(overrides: Partial<ToolCallStep> = {}): ToolCallStep {
  return {
    source_id: 'tu-1',
    name: 'search',
    input: { query: 'refund window', api_key: '[redacted]' },
    output: { hits: 3 },
    duration_ms: 120,
    error: null,
    credited: false,
    missing_fields: [],
    ...overrides
  }
}

export function agentStep(overrides: Partial<AgentStep> = {}): AgentStep {
  return {
    source_id: 'ur-1',
    kind: 'implement',
    agent: 'builder',
    adapter: 'claude',
    model: 'model-a',
    effort: 'high',
    model_source: 'response',
    usage: { input_tokens: 1000, output_tokens: 200, cost_usd: 1.1 },
    outcome: 'succeeded',
    verification_passed: true,
    publication: 'opened',
    review: null,
    credited: true,
    missing_fields: [],
    ...overrides
  }
}

/** A run with every tool call recorded. */
export function nativeRun(
  id: string,
  {
    identity,
    ...overrides
  }: Partial<Omit<NativeRun, 'identity'>> & {
    identity?: Partial<AttemptIdentity>
  } = {}
): NativeRun {
  return {
    source: 'native_run',
    evidence_level: 'detailed',
    identity: { ...NOBODY, attempt_id: id, task_id: 'refund', arm: 'model-a', ...identity },
    starting_revision: null,
    task_fingerprint: 'f'.repeat(16),
    task_fingerprint_kind: 'prompt',
    outcome: {
      status: 'completed',
      outcome: null,
      verification_passed: null,
      outcome_class: 'success',
      error: null
    },
    credited_step: null,
    steps: [toolCall()],
    usage: { input_tokens: 900, output_tokens: 80, latency_ms: 4210, cost_usd: 0.012 },
    missing_fields: ['trial', 'starting_revision'],
    ...overrides
  }
}

/** A benchmark job: implemented, then reviewed. */
export function updraftJob(
  id: string,
  {
    identity,
    ...overrides
  }: Partial<Omit<UpdraftJob, 'identity'>> & {
    identity?: Partial<AttemptIdentity>
  } = {}
): UpdraftJob {
  return {
    source: 'updraft_job',
    evidence_level: 'step_summary',
    identity: {
      attempt_id: id,
      task_id: 't-1',
      benchmark_id: 'pilot',
      arm: 'flash',
      trial: 1,
      repository: 'acme/app',
      issue: 12,
      kind: 'implement',
      ...identity
    },
    starting_revision: 'b'.repeat(40),
    task_fingerprint: 'd'.repeat(16),
    task_fingerprint_kind: 'issue',
    outcome: {
      status: 'finished',
      outcome: 'succeeded',
      verification_passed: true,
      outcome_class: 'success'
    },
    credited_step: {
      index: 0,
      source_id: 'ur-1',
      kind: 'implement',
      agent: 'builder',
      model: 'model-a',
      effort: 'high'
    },
    steps: [
      agentStep(),
      agentStep({
        source_id: 'ur-2',
        kind: 'review',
        agent: 'rev',
        model: 'reviewer-x',
        effort: null,
        usage: null,
        verification_passed: null,
        publication: 'commented',
        review: { verdict: 'changes-requested' },
        credited: false,
        missing_fields: ['effort', 'usage', 'verification_passed']
      })
    ],
    usage: { input_tokens: 1300, output_tokens: 250, duration_ms: 812_000, cost_usd: 1.5 },
    missing_fields: [],
    ...overrides
  }
}

export function comparison(
  attempts: TrajectoryComparison['attempts'],
  overrides: Partial<TrajectoryComparison> = {}
): TrajectoryComparison {
  return {
    attempts,
    flags: [],
    paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] },
    ...overrides
  }
}

/** A pair refused, with one flag per message. */
export function refused(
  attempts: TrajectoryComparison['attempts'],
  flags: TrajectoryComparison['flags']
): TrajectoryComparison {
  return comparison(attempts, {
    flags,
    paired_conclusion: { level: 'none', allowed: false, reasons: flags.map(f => f.message) }
  })
}
