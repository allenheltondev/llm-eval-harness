/**
 * A benchmark report, reshaped for the Benchmarks tab's charts.
 *
 * Pure: every function takes the server's report (`GET /agent-jobs/benchmarks/{id}`)
 * and returns plain rows. Nothing here decides anything the server did not: rates,
 * intervals, distinguishability and tier recommendations are the report's own; this
 * only picks the headline metric, lines pairs up against the baseline, and orders
 * things for reading.
 */

import type {
  BenchmarkArmSummary,
  BenchmarkCellResult,
  BenchmarkHeadline,
  BenchmarkPair,
  BenchmarkRate,
  BenchmarkReport,
  BenchmarkTaskRan,
  BenchmarkTierRecommendation,
  BenchmarkTrialResult
} from '../../api'

export type Headline = BenchmarkHeadline

/** The categorical slots a family can take; any family past them is `other`. */
export const FAMILY_SLOTS = 3

/** Size buckets as the server names them, smallest first. */
export const INPUT_BUCKETS = ['<50k', '50-200k', '>200k']

/** Updraft's difficulty tiers, easiest first. */
export const TIERS = ['routine', 'standard', 'complex', 'high-risk']

export function headlineOf(report: BenchmarkReport): Headline {
  const primary = report.primary_metric
  return primary === 'hidden_test_pass_rate' || primary === 'merge_ready_rate'
    ? primary
    : 'success_rate'
}

export function headlineLabel(headline: Headline): string {
  if (headline === 'hidden_test_pass_rate') return 'Hidden-test pass rate'
  return headline === 'merge_ready_rate' ? 'Merge-ready rate' : 'Success rate'
}

/** The pair metric that matches the headline. */
export function pairMetric(headline: Headline): BenchmarkPair['metric'] {
  if (headline === 'hidden_test_pass_rate') return 'hidden_tests'
  return headline === 'merge_ready_rate' ? 'merge_ready' : 'success'
}

/**
 * Each model family's color slot (0..FAMILY_SLOTS-1), in the order the families
 * first appear among the arms; a family past the slots, or none reported, is
 * `null` (drawn neutral). Color follows the family, so it never moves when the
 * reader changes the baseline.
 */
export function familySlots(report: BenchmarkReport): Record<string, number | null> {
  const slots: Record<string, number | null> = {}
  let next = 0
  for (const arm of report.arms) {
    const family = report.summary[arm]?.model_family
    if (!family || family in slots) continue
    slots[family] = next < FAMILY_SLOTS ? next : null
    next += 1
  }
  return slots
}

export interface ArmRow {
  arm: string
  family: string | null
  /** Color slot, or `null` for neutral. */
  slot: number | null
  model: string | null
  effort: string | null
  adapter: string | null
  rate: number | null
  low: number | null
  high: number | null
  successes: number
  trials: number
  /** The final review's acceptance criteria all met, and CI passing: rates of decided jobs. */
  acceptanceRate: number | null
  ciPassRate: number | null
  costPerSuccess: number | null
  /** The arm's own step, per job; `null` unless every decided job reported it. */
  stepCost: number | null
  /** Jobs that reported their own step's cost, of those observed; `null` from older servers. */
  stepCostCoverage: { costed: number; jobs: number } | null
  p50: number | null
  p90: number | null
  toolErrorRate: number | null
  toolErrors: number
  toolCalls: number
  smallSample: boolean
  pending: number
}

function rateParts(rate: BenchmarkRate | null | undefined) {
  return {
    rate: rate?.rate ?? null,
    low: rate?.interval?.[0] ?? null,
    high: rate?.interval?.[1] ?? null,
    successes: rate?.successes ?? 0,
    trials: rate?.trials ?? 0
  }
}

/**
 * Whether every job the step mean is over reported its own step's cost. Whole-job
 * coverage says nothing about the step, and a server that does not say is not
 * taken on trust: the mean is then over however many happened to report.
 */
function stepFullyCosted(summary: BenchmarkArmSummary): boolean {
  const coverage = summary.step_cost_coverage
  return Boolean(coverage && coverage.jobs > 0 && coverage.costed === coverage.jobs)
}

export function armRows(report: BenchmarkReport): ArmRow[] {
  const headline = headlineOf(report)
  const slots = familySlots(report)
  return report.arms.map(arm => {
    const summary = report.summary[arm] ?? ({} as BenchmarkArmSummary)
    const family = summary.model_family ?? null
    const tools = summary.tool_error_rate
    return {
      arm,
      family,
      slot: family ? (slots[family] ?? null) : null,
      model: summary.model ?? null,
      effort: summary.effort ?? null,
      adapter: summary.adapter ?? null,
      ...rateParts(summary[headline]),
      acceptanceRate: summary.acceptance_met_rate?.rate ?? null,
      ciPassRate: summary.ci_pass_rate?.rate ?? null,
      costPerSuccess: summary.cost_per_success ?? null,
      stepCost: stepFullyCosted(summary) ? (summary.mean_step_cost_usd ?? null) : null,
      stepCostCoverage: summary.step_cost_coverage ?? null,
      p50: summary.duration_ms_p50 ?? null,
      p90: summary.duration_ms_p90 ?? null,
      toolErrorRate: tools?.rate ?? null,
      toolErrors: tools?.tool_errors ?? 0,
      toolCalls: tools?.tool_calls ?? 0,
      smallSample: Boolean(summary.small_sample),
      pending: summary.pending ?? 0
    }
  })
}

export interface VersusRow {
  arm: string
  /** rate(arm) - rate(baseline), per task, averaged. */
  mean: number
  low: number | null
  high: number | null
  tasks: number
  /** Tasks only the arm passed, and only the baseline passed. */
  armOnly: number
  baselineOnly: number
  /** The server's distinguishability, shown only when the pair may be ranked. */
  distinguishable: boolean
  /** The report allows ranking on this pair (sound grading, nothing pending, enough tasks). */
  rankingEligible: boolean
  adjustedP: number | null
}

/** Each other arm against `baseline` on the headline metric, signed arm minus baseline. */
export function versusBaseline(report: BenchmarkReport, baseline: string): VersusRow[] {
  const metric = pairMetric(headlineOf(report))
  const rows: VersusRow[] = []
  for (const arm of report.arms) {
    if (arm === baseline) continue
    const pair = report.pairs.find(
      p =>
        p.metric === metric &&
        ((p.a === baseline && p.b === arm) || (p.a === arm && p.b === baseline))
    )
    const row = pair && fromPair(pair, arm)
    if (row) rows.push(row)
  }
  return rows
}

function fromPair(pair: BenchmarkPair, arm: string): VersusRow | null {
  const difference = pair.pass_rate_difference
  if (!difference) return null
  // The report's difference is a minus b: flip it when the arm is b.
  const sign = pair.a === arm ? 1 : -1
  const interval = difference.interval
  // Negating an interval swaps its ends.
  const low = interval ? (sign === 1 ? interval[0] : -interval[1]) : null
  const high = interval ? (sign === 1 ? interval[1] : -interval[0]) : null
  return {
    arm,
    mean: sign * difference.mean,
    low,
    high,
    tasks: pair.tasks,
    armOnly: sign === 1 ? pair.a_only : pair.b_only,
    baselineOnly: sign === 1 ? pair.b_only : pair.a_only,
    // A difference is called only where the report allows ranking: otherwise the
    // pair is descriptive, however small its p-value.
    distinguishable: Boolean(pair.ranking_eligible && pair.distinguishable),
    rankingEligible: Boolean(pair.ranking_eligible),
    adjustedP: pair.adjusted_p ?? null
  }
}

/**
 * Arms on the cost/quality frontier: no other arm is at least as good on both
 * cost per success and rate, and better on one. Arms missing either are left out.
 */
export function frontier(rows: ArmRow[]): Set<string> {
  const priced = rows.filter(row => row.costPerSuccess !== null && row.rate !== null)
  const onFrontier = new Set<string>()
  for (const row of priced) {
    // An arm never strictly beats itself, so comparing it with itself is harmless.
    const dominated = priced.some(
      other =>
        other.costPerSuccess! <= row.costPerSuccess! &&
        other.rate! >= row.rate! &&
        (other.costPerSuccess! < row.costPerSuccess! || other.rate! > row.rate!)
    )
    if (!dominated) onFrontier.add(row.arm)
  }
  return onFrontier
}

export interface MatrixCell {
  rate: number | null
  successes: number
  trials: number
}

export interface Matrix {
  columns: string[]
  rows: { arm: string; cells: MatrixCell[] }[]
}

/** Headline rate by input size: arms by the buckets any arm has jobs in. */
export function inputSizeMatrix(report: BenchmarkReport): Matrix {
  const headline = headlineOf(report)
  const bucketsOf = (arm: string) => report.summary[arm]?.input_size?.buckets ?? []
  const columns = INPUT_BUCKETS.filter(name =>
    report.arms.some(arm => bucketsOf(arm).some(b => b.bucket === name && b.jobs > 0))
  )
  return {
    columns,
    rows: report.arms.map(arm => ({
      arm,
      cells: columns.map(name => {
        const bucket = bucketsOf(arm).find(b => b.bucket === name)
        const { rate, successes, trials } = rateParts(bucket?.[headline])
        return { rate, successes, trials }
      })
    }))
  }
}

/** Headline rate by tag (domain, size, anything a task was tagged with): arms by tags. */
export function tagMatrix(report: BenchmarkReport): (Matrix & { tasks: number[] }) | null {
  const tags = report.tags
  if (!tags) return null
  const columns = Object.keys(tags).sort()
  if (columns.length === 0) return null
  const headline = headlineOf(report)
  return {
    columns,
    tasks: columns.map(tag => tags[tag].tasks),
    rows: report.arms.map(arm => ({
      arm,
      cells: columns.map(tag => {
        const { rate, successes, trials } = rateParts(tags[tag].arms[arm]?.[headline])
        return { rate, successes, trials }
      })
    }))
  }
}

export interface TierView {
  columns: string[]
  tasks: number[]
  rows: { arm: string; cells: MatrixCell[] }[]
  recommendations: { tier: string; recommendation: BenchmarkTierRecommendation | null }[]
}

/** Headline rate by difficulty tier, easiest first, and each tier's recommendation. */
export function tierView(report: BenchmarkReport): TierView | null {
  const tiers = report.tiers
  if (!tiers) return null
  const columns = TIERS.filter(tier => tier in tiers)
  if (columns.length === 0) return null
  const headline = headlineOf(report)
  return {
    columns,
    tasks: columns.map(tier => tiers[tier].tasks),
    rows: report.arms.map(arm => ({
      arm,
      cells: columns.map(tier => {
        const { rate, successes, trials } = rateParts(tiers[tier].arms[arm]?.[headline])
        return { rate, successes, trials }
      })
    })),
    recommendations: columns.map(tier => ({
      tier,
      recommendation: tiers[tier].recommendation
    }))
  }
}

const BASIS: Record<string, string> = {
  cheapest_noninferior: 'cheapest arm within {margin} of {best}',
  best_none_noninferior: 'best arm; no cheaper arm shown within {margin} of it',
  best_too_few_cases: 'best arm; too few tasks to show a cheaper arm within {margin}',
  best_unpriced: 'best arm; a cheaper arm is within {margin} but not every step was priced',
  descriptive_only: 'none: descriptive only',
  no_results: 'no results yet'
}

/** A tier recommendation's basis, said plainly. */
export function basisText(recommendation: BenchmarkTierRecommendation): string {
  const margin =
    typeof recommendation.margin === 'number'
      ? `${Math.round(recommendation.margin * 100)} points`
      : 'the margin'
  const template = BASIS[recommendation.basis] ?? recommendation.basis.replace(/_/g, ' ')
  return template.replace('{margin}', margin).replace('{best}', recommendation.best ?? 'the best')
}

export type CellStatus = 'pass' | 'fail' | 'tie' | 'error' | 'pending' | 'excluded' | 'missing'

export interface CellView {
  status: CellStatus
  /** With repeated trials: graded trials that passed, of those graded (`3/4`). */
  label: string | null
  /** Why a single excluded trial was left out (`not_attributable`, ...). */
  reason?: string | null
  /** Trials graded on the headline, and trials run. */
  graded: number
  total: number
}

/** How one trial went on the headline: `true`/`false`, or `null` when ungraded. */
function vote(trial: BenchmarkTrialResult, headline: Headline): boolean | null {
  if (trial.outcome !== 'success' && trial.outcome !== 'failure') return null
  // The server's own call (CI, review verdict, blockers and acceptance), `null` when unknown.
  if (headline === 'merge_ready_rate') return trial.merge_ready ?? null
  if (trial.outcome === 'success') return true
  if (trial.outcome === 'failure') return false
  return null
}

/** Why a trial has no vote: still running, excluded by the report, or not graded. */
function unvoted(trial: BenchmarkTrialResult): CellStatus {
  if (trial.outcome === 'pending') return 'pending'
  if (trial.outcome === 'excluded') return 'excluded'
  return 'error'
}

/**
 * What one task/arm cell shows. One trial: its result. Several: pending until all
 * have run, then the majority of the graded ones -- `tie` when they split evenly,
 * as the report's pairing leaves those out -- with how many were graded, so one
 * pass among nine grading errors never reads as a clean pass.
 */
export function cellStatus(cell: BenchmarkCellResult | undefined, headline: Headline): CellView {
  if (!cell) return { status: 'missing', label: null, graded: 0, total: 0 }
  const trials = cell.trials && cell.trials.length > 0 ? cell.trials : [cell]
  const votes = trials.map(trial => vote(trial, headline))
  const graded = votes.filter((v): v is boolean => v !== null)
  const view = { graded: graded.length, total: trials.length }
  if (trials.some(trial => trial.outcome === 'pending')) {
    return { status: 'pending', label: null, ...view }
  }
  if (trials.length === 1) {
    const only = votes[0]
    const status = only === null ? unvoted(trials[0]) : only ? 'pass' : 'fail'
    return {
      status,
      label: null,
      ...(status === 'excluded' && trials[0].excluded_reason
        ? { reason: trials[0].excluded_reason }
        : {}),
      ...view
    }
  }
  if (graded.length === 0) {
    const statuses = new Set(trials.map(unvoted))
    return { status: statuses.size === 1 ? [...statuses][0] : 'error', label: null, ...view }
  }
  const passes = graded.filter(Boolean).length
  const status: CellStatus =
    passes * 2 === graded.length ? 'tie' : passes * 2 > graded.length ? 'pass' : 'fail'
  return { status, label: `${passes}/${graded.length}`, ...view }
}

export interface TaskRow {
  taskId: string
  tier: string | null
  ran: BenchmarkTaskRan | null
  cells: ({ arm: string } & CellView)[]
}

/** Tasks by tier (easiest first, untiered last), then id; each with a cell per arm. */
export function taskRows(report: BenchmarkReport): TaskRow[] {
  const headline = headlineOf(report)
  const order = (tier: string | null | undefined) => {
    const index = tier ? TIERS.indexOf(tier) : -1
    return index === -1 ? TIERS.length : index
  }
  return [...report.tasks]
    .sort((x, y) => order(x.tier) - order(y.tier) || x.task_id.localeCompare(y.task_id))
    .map(row => ({
      taskId: row.task_id,
      tier: row.tier ?? null,
      ran: row.ran ?? null,
      cells: report.arms.map(arm => ({ arm, ...cellStatus(row.results[arm], headline) }))
    }))
}

/** A commit as people read it: its first 7 characters. */
export const shortSha = (sha: string | null | undefined): string => (sha ? sha.slice(0, 7) : '—')

/** What a task's jobs ran with (`ran`), beside its id, and how loudly. */
export function ranLabel(ran: BenchmarkTaskRan | null): {
  text: string
  tone: 'muted' | 'error' | 'warning'
  title: string
} | null {
  if (!ran) return null
  switch (ran.status) {
    case 'comparable':
      return {
        text: shortSha(ran.base_sha),
        tone: 'muted',
        title: `Every arm started from ${ran.base_sha} with the same issue title and body: comparable`
      }
    case 'differs':
      return {
        text: 'differs',
        tone: 'error',
        title: `Its jobs started from ${ran.base_shas.map(shortSha).join(', ') || 'unreported commits'} with ${ran.issue_fingerprints.length} issue text(s): its arms do not compare`
      }
    case 'unreported':
      return {
        text: 'unreported',
        tone: 'warning',
        title: 'Some jobs did not report their base commit or issue text: descriptive only'
      }
    default:
      return { text: 'pending', tone: 'muted', title: 'No job of this task has finished yet' }
  }
}

/** Why the report excluded a trial, in words. */
export const EXCLUDED_REASONS: Record<string, string> = {
  not_attributable: 'the failure was not the agent’s',
  unresolved_outcome: 'its outcome is not known',
  tied_trials: 'its trials tied'
}

/* -------------------------------------------------------------------------- */
/* Attempts: one trial of a task and arm each                                 */
/* -------------------------------------------------------------------------- */

/** Which attempt: the case (a task of the benchmark), the arm and the trial. */
export interface AttemptPick {
  taskId: string
  arm: string
  trial: number
}

export interface BenchmarkAttempt extends AttemptPick {
  /** The id its job is read by, or `null` for a trial with no finished job to read. */
  jobId: string | null
  outcome: BenchmarkTrialResult['outcome']
}

/** Every trial of every task and arm, in the report's order. */
export function attemptsOf(report: BenchmarkReport): BenchmarkAttempt[] {
  return report.tasks.flatMap(task =>
    report.arms.flatMap(arm => {
      const cell = task.results[arm]
      if (!cell) return []
      const trials = cell.trials && cell.trials.length > 0 ? cell.trials : [cell]
      return trials.map((trial, index) => ({
        taskId: task.task_id,
        arm,
        trial: trial.trial ?? index + 1,
        jobId: trial.id ?? null,
        outcome: trial.outcome
      }))
    })
  )
}

/** The attempt picked, finished or not; `undefined` once the report has no such trial. */
export function attemptAt(
  attempts: BenchmarkAttempt[],
  pick: AttemptPick
): BenchmarkAttempt | undefined {
  return attempts.find(
    ({ taskId, arm, trial }) => taskId === pick.taskId && arm === pick.arm && trial === pick.trial
  )
}

/**
 * The finished attempt at a case nearest to the one wanted: of its arm and trial, else its
 * arm, else its trial, else any. `undefined` when none of the case's jobs has finished.
 */
export function nearestAttempt(
  attempts: BenchmarkAttempt[],
  wanted: AttemptPick
): BenchmarkAttempt | undefined {
  const finished = attempts.filter(({ jobId, taskId }) => jobId && taskId === wanted.taskId)
  const ofArm = finished.filter(({ arm }) => arm === wanted.arm)
  const ofTrial = ({ trial }: BenchmarkAttempt) => trial === wanted.trial
  return ofArm.find(ofTrial) ?? ofArm[0] ?? finished.find(ofTrial) ?? finished[0]
}

/**
 * Two attempts at a case to start comparing from: its first finished one, against another
 * arm's of the same trial where there is one, else against another trial of its own arm.
 * `null` when the case has fewer than two finished attempts.
 */
export function suggestedPair(
  attempts: BenchmarkAttempt[],
  taskId: string
): [BenchmarkAttempt, BenchmarkAttempt] | null {
  const [left, ...rest] = attempts.filter(({ jobId, taskId: of }) => jobId && of === taskId)
  if (!left || rest.length === 0) return null
  const others = rest.filter(({ arm }) => arm !== left.arm)
  const right = others.find(({ trial }) => trial === left.trial) ?? others[0] ?? rest[0]
  return [left, right]
}

/* -------------------------------------------------------------------------- */
/* Formatting and scales                                                      */
/* -------------------------------------------------------------------------- */

export function pct(value: number | null | undefined, digits = 0): string {
  return value === null || value === undefined ? '—' : `${(value * 100).toFixed(digits)}%`
}

/** A signed difference in points: `+12 pts`, `−3 pts`, `0 pts`. */
export function signedPoints(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  const points = Math.round(value * 100)
  if (points === 0) return '0 pts'
  return `${points > 0 ? '+' : '−'}${Math.abs(points)} pts`
}

export function usd(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return value < 1 ? `$${value.toFixed(3)}` : `$${value.toFixed(2)}`
}

export function duration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return '—'
  const seconds = Math.round(ms / 1000)
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  return rest === 0 ? `${minutes}m` : `${minutes}m ${rest}s`
}

/** Round tick values covering [0, max], about `count` of them. */
export function ticks(max: number, count = 4): number[] {
  if (!(max > 0)) return [0]
  const raw = max / count
  const magnitude = 10 ** Math.floor(Math.log10(raw))
  const step = [1, 2, 2.5, 5, 10].map(m => m * magnitude).find(s => s >= raw) ?? raw
  const out: number[] = []
  for (let value = 0; value <= max + step * 1e-9; value += step) {
    out.push(Number(value.toPrecision(12)))
  }
  if (out[out.length - 1] < max) out.push(Number((out[out.length - 1] + step).toPrecision(12)))
  return out
}
