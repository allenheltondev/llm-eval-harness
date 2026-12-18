/** A small benchmark report in the server's shape, for the Benchmarks tab's tests. */

import type {
  BenchmarkArmSummary,
  BenchmarkCellResult,
  BenchmarkPair,
  BenchmarkRate,
  BenchmarkReport,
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
    hidden_test_pass_rate: rate(8, 10),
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
        { bucket: '<50k', jobs: 6, success_rate: rate(6, 6), hidden_test_pass_rate: rate(5, 6) },
        { bucket: '50-200k', jobs: 0, success_rate: null, hidden_test_pass_rate: null },
        { bucket: '>200k', jobs: 4, success_rate: rate(3, 4), hidden_test_pass_rate: rate(3, 4) }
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
    metric: 'hidden_tests',
    a_only: 3,
    b_only: 1,
    both: 5,
    neither: 1,
    cases: 10,
    mcnemar_p: 0.6,
    adjusted_p: 1,
    distinguishable: false,
    small_sample: true,
    pass_rate_difference: { mean: 0.2, interval: [-0.1, 0.4], cases: 10 },
    ...overrides
  }
}

/** A case/arm result; `hidden_test_passed` is what the server counts, here the status's own. */
export function cell(hidden: string, outcome = 'success'): BenchmarkCellResult {
  const passed = hidden === 'passed' ? true : hidden === 'failed' ? false : null
  return { outcome, hidden_tests: { status: hidden }, hidden_test_passed: passed }
}

export function report(overrides: Partial<BenchmarkReport> = {}): BenchmarkReport {
  return {
    run_id: 'pilot',
    primary_metric: 'hidden_test_pass_rate',
    grading_issues: [],
    ranking_eligible: false,
    arms: ['baseline', 'flash', 'nano'],
    trials: 1,
    cases: [
      {
        case_id: 'c-2',
        tier: 'complex',
        results: { baseline: cell('passed'), flash: cell('failed'), nano: cell('failed') }
      },
      {
        case_id: 'c-1',
        tier: 'routine',
        results: { baseline: cell('passed'), flash: cell('passed'), nano: cell('error') }
      }
    ],
    summary: {
      baseline: arm(),
      flash: arm({
        model: 'mistral-5-0-flash',
        model_family: 'mistral',
        adapter: 'vibe',
        hidden_test_pass_rate: rate(7, 10),
        cost_per_success: 0.1,
        mean_step_cost_usd: 0.05
      }),
      nano: arm({
        model: 'mistral-5-0-nano',
        model_family: 'mistral',
        adapter: 'vibe',
        hidden_test_pass_rate: rate(4, 10),
        cost_per_success: 0.2,
        cost_coverage: { costed: 8, decided: 10 },
        step_cost_coverage: { costed: 7, jobs: 10 }
      })
    },
    pairs: [
      pair('baseline', 'flash', {
        pass_rate_difference: { mean: 0.1, interval: [-0.1, 0.3], cases: 10 }
      }),
      pair('baseline', 'nano', {
        distinguishable: true,
        ranking_eligible: true,
        adjusted_p: 0.01,
        pass_rate_difference: { mean: 0.4, interval: [0.2, 0.6], cases: 10 },
        a_only: 5,
        b_only: 1
      }),
      pair('flash', 'nano', {
        pass_rate_difference: { mean: 0.3, interval: [0.1, 0.5], cases: 10 }
      }),
      pair('baseline', 'flash', {
        metric: 'success',
        pass_rate_difference: { mean: 0.9, interval: null, cases: 10 }
      })
    ],
    tiers: {
      complex: {
        cases: 1,
        arms: {
          baseline: arm({ hidden_test_pass_rate: rate(1, 1) }),
          flash: arm({ hidden_test_pass_rate: rate(0, 1) })
        },
        recommendation: {
          metric: 'hidden_tests',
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
        cases: 1,
        arms: { baseline: arm(), flash: arm() },
        recommendation: {
          metric: 'hidden_tests',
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

/** A bench's preflight: one arm, one case, nothing in the way unless overridden. */
export function preflight(overrides: Partial<BenchPreflight> = {}): BenchPreflight {
  return {
    run_id: 'pilot',
    ready: true,
    cells: {
      total: 2,
      dispatched: 0,
      refused: 0,
      unsent: 2,
      to_send: 2,
      per_arm: { flash: { agent: 'flash', total: 2, to_send: 2 } }
    },
    sample: { cases: 2, arms: 1, trials: 1, trials_per_arm: 2 },
    validation: {
      coverage: { valid: 1, unvalidated: 0, no_hidden_tests: 1 },
      cases: { okra: 'valid', lineage: 'no_hidden_tests' }
    },
    availability: {
      config_version: { pinned: 12, active: 12 },
      arms: { flash: 'available' },
      judge: 'available'
    },
    estimates: {
      total: { cost_usd: 3, known_cost_usd: 3, unknown_arms: [], interval: [2, 4] },
      per_arm: {
        flash: {
          agent: 'flash',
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
    plan: 'plan-1',
    acknowledge: null,
    ...overrides
  }
}
