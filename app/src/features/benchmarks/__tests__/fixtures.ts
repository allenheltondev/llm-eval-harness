/** A small benchmark report in the server's shape, for the Benchmarks tab's tests. */

import type {
  BenchmarkArmSummary,
  BenchmarkCellResult,
  BenchmarkPair,
  BenchmarkRate,
  BenchmarkReport,
  BenchmarkTaskRan,
  BenchmarkTrialResult,
  BenchPreflight
} from '../../../api'

export function rate(successes: number, trials: number): BenchmarkRate {
  return {
    rate: trials ? successes / trials : null,
    interval: trials
      ? [Math.max(0, successes / trials - 0.1), Math.min(1, successes / trials + 0.1)]
      : null,
    successes,
    trials
  }
}

export function arm(overrides: Partial<BenchmarkArmSummary> = {}): BenchmarkArmSummary {
  return {
    success_rate: rate(9, 10),
    merge_ready_rate: rate(8, 10),
    acceptance_met_rate: rate(7, 10),
    ci_pass_rate: rate(10, 10),
    cost_per_success: 0.5,
    cost_coverage: { costed: 10, decided: 10 },
    mean_cost_usd: 0.45,
    mean_step_cost_usd: 0.4,
    step_cost_coverage: { costed: 10, jobs: 10 },
    decided: 10,
    pending: 0,
    small_sample: true,
    model: 'model-x',
    model_family: 'claude',
    adapter: 'claude',
    effort: 'high',
    tool_error_rate: { rate: 0.02, tool_errors: 2, tool_calls: 100, jobs: 10 },
    duration_ms_p50: 240_000,
    duration_ms_p90: 600_000,
    input_size: {
      buckets: [
        { bucket: '<50k', jobs: 6, success_rate: rate(6, 6), merge_ready_rate: rate(5, 6) },
        { bucket: '50-200k', jobs: 0, success_rate: null, merge_ready_rate: null },
        { bucket: '>200k', jobs: 4, success_rate: rate(3, 4), merge_ready_rate: rate(3, 4) }
      ],
      unreported: 0
    },
    ...overrides
  }
}

export function pair(a: string, b: string, overrides: Partial<BenchmarkPair> = {}): BenchmarkPair {
  return {
    a,
    b,
    metric: 'merge_ready',
    a_only: 3,
    b_only: 1,
    both: 5,
    neither: 1,
    tasks: 10,
    mcnemar_p: 0.6,
    adjusted_p: 1,
    distinguishable: false,
    small_sample: true,
    pass_rate_difference: { mean: 0.2, interval: [-0.1, 0.4], tasks: 10 },
    ...overrides
  }
}

/** A task/arm result: decided (`success`/`failure`) with its merge readiness, or not. */
export function cell(
  mergeReady: boolean | null,
  outcome: BenchmarkTrialResult['outcome'] = 'success'
): BenchmarkCellResult {
  return { outcome, merge_ready: mergeReady }
}

/**
 * A task/arm run several times, one job each. A trial given as `null` has no finished job.
 * Its jobs are `s#<name>-1`, `s#<name>-2`, ...
 */
export function trialsOf(
  name: string,
  outcomes: (BenchmarkTrialResult['outcome'] | null)[]
): BenchmarkCellResult {
  return {
    outcome: 'success',
    trials: outcomes.map((outcome, index) => ({
      outcome: outcome ?? 'pending',
      merge_ready: outcome === 'success',
      id: outcome ? `s#${name}-${index + 1}` : null,
      trial: index + 1
    }))
  }
}

/** What a task's jobs ran with: all one commit and issue text unless overridden. */
export function ran(overrides: Partial<BenchmarkTaskRan> = {}): BenchmarkTaskRan {
  const base = 'a'.repeat(40)
  const fingerprint = 'b'.repeat(16)
  return {
    status: 'comparable',
    base_sha: base,
    issue_fingerprint: fingerprint,
    base_shas: [base],
    issue_fingerprints: [fingerprint],
    ...overrides
  }
}

export function report(overrides: Partial<BenchmarkReport> = {}): BenchmarkReport {
  return {
    benchmark_id: 'pilot',
    basis: 'paired',
    primary_metric: 'merge_ready_rate',
    grading_issues: [],
    ranking_eligible: false,
    arms: ['baseline', 'flash', 'nano'],
    trials: 1,
    tasks: [
      {
        task_id: 't-2',
        tier: 'complex',
        ran: ran(),
        results: { baseline: cell(true), flash: cell(false), nano: cell(false, 'failure') }
      },
      {
        task_id: 't-1',
        tier: 'routine',
        ran: ran({ status: 'unreported', base_sha: null, issue_fingerprint: null }),
        results: { baseline: cell(true), flash: cell(true), nano: cell(null) }
      }
    ],
    comparable_tasks: 1,
    summary: {
      baseline: arm(),
      flash: arm({
        model: 'mistral-5-0-flash',
        model_family: 'mistral',
        adapter: 'vibe',
        merge_ready_rate: rate(7, 10),
        cost_per_success: 0.1,
        mean_step_cost_usd: 0.05
      }),
      nano: arm({
        model: 'mistral-5-0-nano',
        model_family: 'mistral',
        adapter: 'vibe',
        merge_ready_rate: rate(4, 10),
        cost_per_success: 0.2,
        cost_coverage: { costed: 8, decided: 10 },
        step_cost_coverage: { costed: 7, jobs: 10 }
      })
    },
    pairs: [
      pair('baseline', 'flash', {
        pass_rate_difference: { mean: 0.1, interval: [-0.1, 0.3], tasks: 10 }
      }),
      pair('baseline', 'nano', {
        distinguishable: true,
        ranking_eligible: true,
        adjusted_p: 0.01,
        pass_rate_difference: { mean: 0.4, interval: [0.2, 0.6], tasks: 10 },
        a_only: 5,
        b_only: 1
      }),
      pair('flash', 'nano', {
        pass_rate_difference: { mean: 0.3, interval: [0.1, 0.5], tasks: 10 }
      }),
      pair('baseline', 'flash', {
        metric: 'success',
        pass_rate_difference: { mean: 0.9, interval: null, tasks: 10 }
      })
    ],
    tiers: {
      complex: {
        tasks: 1,
        arms: {
          baseline: arm({ merge_ready_rate: rate(1, 1) }),
          flash: arm({ merge_ready_rate: rate(0, 1) })
        },
        recommendation: {
          metric: 'merge_ready',
          margin: 0.05,
          best: 'baseline',
          arm: 'baseline',
          candidates: ['baseline'],
          basis: 'best_too_few_cases',
          model: 'model-x',
          advisory: true
        }
      },
      routine: {
        tasks: 1,
        arms: { baseline: arm(), flash: arm() },
        recommendation: {
          metric: 'merge_ready',
          margin: 0.05,
          best: 'baseline',
          arm: null,
          candidates: [],
          basis: 'descriptive_only',
          issues: ['Trials are still pending in this tier.']
        }
      }
    },
    pending: 0,
    complete: true,
    warnings: ['Arms ran on different adapters.'],
    ...overrides
  }
}

/** A bench's preflight: one team, two tasks, nothing in the way unless overridden. */
export function preflight(overrides: Partial<BenchPreflight> = {}): BenchPreflight {
  return {
    benchmark_id: 'pilot',
    ready: true,
    cells: {
      total: 2,
      dispatched: 0,
      refused: 0,
      unsent: 2,
      to_send: 2,
      per_team: { flash: { total: 2, to_send: 2 } }
    },
    sample: { tasks: 2, teams: 1, trials: 1, trials_per_team: 2 },
    estimates: {
      total: { cost_usd: 3, known_cost_usd: 3, unknown_teams: [], interval: [2, 4] },
      per_team: {
        flash: {
          cells: 2,
          cost_usd: 3,
          interval: [2, 4],
          coverage: { jobs: 5, costed: 4 },
          source: 'benchmark',
          mean_cost_usd: 1.5,
          job_ms: 1_200_000,
          duration_ms_p50: 600_000,
          duration_ms_p90: 900_000
        }
      },
      coverage: { cells: 2, cells_estimated: 2, jobs: 5, costed: 4 },
      job_ms: 1_200_000,
      history_days: 90
    },
    blockers: [],
    warnings: [],
    ...overrides
  }
}
