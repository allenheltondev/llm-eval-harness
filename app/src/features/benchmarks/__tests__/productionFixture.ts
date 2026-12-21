/** A benchmark-vs-production comparison in the server's shape (#98). */

import type { ProductionComparison, ProductionMeasure } from '../../../api'
import { rate } from './fixtures'

function measure(mean: number | null, reported = 20, of = 20): ProductionMeasure {
  return { mean, median: mean, reported, of }
}

export function comparison(overrides: Partial<ProductionComparison> = {}): ProductionComparison {
  return {
    basis: 'observational',
    caveat: 'Observational, not causal: production jobs were routed by Updraft.',
    benchmark_id: 'pilot',
    kind: 'implement',
    benchmark: {
      benchmark_id: 'pilot',
      jobs: 40,
      config_versions: [7],
      repositories: ['acme/app'],
      workflow: null,
      kind: 'implement'
    },
    production: { jobs_read: 60, excluded: { untiered: 2 } },
    coverage: { decided: 52, tiered: 50, joinable: 50, benchmarked: 30, rate: 0.6 },
    rows: [
      {
        tier: 'routine',
        model: 'model-x',
        population: 'both',
        benchmark_arms: ['baseline'],
        recommended: true,
        benchmark: {
          arm: 'baseline',
          tasks: 20,
          decided: 20,
          pending: 0,
          success_rate: rate(19, 20),
          quality: { metric: 'merge_ready_rate', rate: rate(18, 20) },
          cost_usd: measure(0.4),
          duration_seconds: measure(600),
          small_sample: false
        },
        production: {
          decided: 30,
          success_rate: rate(27, 30),
          approval_rate: rate(25, 30),
          cost_usd: measure(0.5, 28, 30),
          duration_seconds: measure(720, 30, 30),
          routing_sources: { tier: 30 },
          config_versions: { '7': 30 },
          off_config: 0,
          repositories: { 'acme/app': 30 },
          agents: { main: 30 },
          trend: null,
          small_sample: false
        },
        difference: { difference: -0.05, interval: [-0.2, 0.12], distinguishable: false },
        flags: ['selection_bias']
      },
      {
        tier: 'complex',
        model: 'model-y',
        population: 'production_only',
        benchmark_arms: [],
        recommended: false,
        benchmark: null,
        production: null,
        difference: null,
        flags: []
      }
    ],
    proposals: [
      {
        tier: 'routine',
        recommended: {
          arm: 'baseline',
          agent: 'main',
          model: 'model-x',
          basis: 'cheapest_noninferior',
          advisory: true
        },
        current: { model: 'model-z', jobs: 20, of: 20, share: 1 },
        status: 'proposed',
        reasons: ['Advisory: the reviewer is not yet calibrated.'],
        requires_human_approval: true,
        applied: false,
        rollback: {
          min_jobs: 20,
          success_rate_floor: 0.85,
          floor_basis: 'current_production',
          max_cost_per_job_usd: 0.75,
          config_versions: [7],
          criteria: ['Roll back if the 95% upper bound of their success rate falls below 85%.']
        }
      },
      {
        tier: 'complex',
        recommended: { arm: null, agent: null, model: null, basis: null, advisory: null },
        current: null,
        status: 'none',
        reasons: [],
        requires_human_approval: true,
        applied: false,
        rollback: null
      }
    ],
    warnings: ['2 production job(s) report no difficulty tier and were left out.'],
    window: { since: 's', until: 'u' },
    benchmark_window: { since: 's', until: 'u' },
    truncated: false,
    ...overrides
  }
}
