/** benchmarkView: the report reshaped for charts, without deciding anything new. */

import { describe, expect, it } from 'vitest'
import type { BenchmarkTrialResult } from '../../../api'
import {
  armRows,
  attemptAt,
  attemptsOf,
  basisText,
  cellStatus,
  duration,
  familySlots,
  frontier,
  headlineLabel,
  headlineOf,
  inputSizeMatrix,
  nearestAttempt,
  pairMetric,
  pct,
  signedPoints,
  ranLabel,
  shortSha,
  suggestedPair,
  tagMatrix,
  taskRows,
  tierView,
  ticks,
  usd,
  versusBaseline,
  type ArmRow
} from '../benchmarkView'
import { arm, cell, ran, rate, report, trialsOf } from './fixtures'

describe('headline', () => {
  it('is merge readiness when the report says so, else success', () => {
    expect(headlineOf(report())).toBe('merge_ready_rate')
    expect(headlineOf(report({ primary_metric: 'success_rate' }))).toBe('success_rate')
    expect(headlineLabel('merge_ready_rate')).toBe('Merge-ready rate')
    expect(headlineLabel('success_rate')).toBe('Success rate')
    expect(pairMetric('merge_ready_rate')).toBe('merge_ready')
    expect(headlineOf(report({ primary_metric: 'hidden_test_pass_rate' }))).toBe(
      'hidden_test_pass_rate'
    )
    expect(headlineLabel('hidden_test_pass_rate')).toBe('Hidden-test pass rate')
    expect(pairMetric('hidden_test_pass_rate')).toBe('hidden_tests')
    expect(pairMetric('success_rate')).toBe('success')
  })
})

describe('familySlots', () => {
  it('gives families slots in the order their arms come, then neutral past three', () => {
    const summary = Object.fromEntries(
      ['a', 'b', 'c', 'd', 'e', 'f'].map((name, index) => [
        name,
        arm({ model_family: ['claude', 'mistral', 'mistral', 'gpt', 'llama', null][index] })
      ])
    )
    expect(familySlots(report({ arms: ['a', 'b', 'c', 'd', 'e', 'f'], summary }))).toEqual({
      claude: 0,
      mistral: 1,
      gpt: 2,
      llama: null
    })
  })

  it('skips an arm the summary does not describe', () => {
    expect(familySlots(report({ arms: ['ghost', 'baseline'] }))).toEqual({ claude: 0 })
  })
})

describe('armRows', () => {
  it('reads each arm in the report’s order, on the headline metric', () => {
    const rows = armRows(report())
    expect(rows.map(row => row.arm)).toEqual(['baseline', 'flash', 'nano'])
    expect(rows[0]).toMatchObject({
      family: 'claude',
      slot: 0,
      model: 'model-x',
      effort: 'high',
      adapter: 'claude',
      rate: 0.8,
      successes: 8,
      trials: 10,
      acceptanceRate: 0.7,
      ciPassRate: 1,
      costPerSuccess: 0.5,
      stepCost: 0.4,
      p50: 240_000,
      p90: 600_000,
      toolErrorRate: 0.02,
      toolErrors: 2,
      toolCalls: 100,
      smallSample: true,
      pending: 0
    })
    expect(rows[0].low).toBeCloseTo(0.7)
    expect(rows[0].high).toBeCloseTo(0.9)
    expect(rows[1]).toMatchObject({ family: 'mistral', slot: 1, rate: 0.7, stepCost: 0.05 })
  })

  it('uses the success rate when that is the headline', () => {
    expect(armRows(report({ primary_metric: 'success_rate' }))[0].rate).toBe(0.9)
  })

  it('prices an arm’s own step only when every job reported its step cost', () => {
    const rows = armRows(report())
    // nano: 7 of 10 steps priced, though 8 of 10 whole jobs were.
    expect(rows[2].stepCost).toBeNull()
    expect(rows[2].stepCostCoverage).toEqual({ costed: 7, jobs: 10 })
    const withSummary = (overrides: Parameters<typeof arm>[0]) =>
      armRows(report({ arms: ['baseline'], summary: { baseline: arm(overrides) } }))[0]
    // Whole-job coverage is not step coverage: no step coverage, no step price.
    expect(withSummary({ step_cost_coverage: undefined }).stepCost).toBeNull()
    expect(withSummary({ step_cost_coverage: undefined }).stepCostCoverage).toBeNull()
    expect(withSummary({ step_cost_coverage: { costed: 0, jobs: 0 } }).stepCost).toBeNull()
    expect(withSummary({ step_cost_coverage: { costed: 1, jobs: 1 } }).stepCost).toBe(0.4)
  })

  it('fills what an arm does not report with nothing, not zeros that look measured', () => {
    const [row] = armRows(report({ arms: ['ghost'], summary: {} }))
    expect(row).toMatchObject({
      family: null,
      slot: null,
      rate: null,
      low: null,
      high: null,
      successes: 0,
      trials: 0,
      acceptanceRate: null,
      ciPassRate: null,
      costPerSuccess: null,
      p50: null,
      toolErrorRate: null,
      toolErrors: 0,
      toolCalls: 0,
      smallSample: false,
      pending: 0
    })
  })

  it('leaves an interval the server could not give empty, keeping the rate', () => {
    const summary = { baseline: arm({ merge_ready_rate: { ...rate(1, 1), interval: null } }) }
    expect(armRows(report({ arms: ['baseline'], summary }))[0]).toMatchObject({
      rate: 1,
      low: null,
      high: null
    })
  })
})

describe('versusBaseline', () => {
  it('signs each difference arm minus baseline, flipping a pair the other way round', () => {
    const fromBaseline = versusBaseline(report(), 'baseline')
    expect(fromBaseline.map(row => row.arm)).toEqual(['flash', 'nano'])
    expect(fromBaseline[0].mean).toBeCloseTo(-0.1)
    expect(fromBaseline[0].low).toBeCloseTo(-0.3)
    expect(fromBaseline[0].high).toBeCloseTo(0.1)
    expect(fromBaseline[1]).toMatchObject({
      armOnly: 1,
      baselineOnly: 5,
      distinguishable: true,
      adjustedP: 0.01,
      tasks: 10
    })

    const fromNano = versusBaseline(report(), 'nano')
    const baseline = fromNano.find(row => row.arm === 'baseline')!
    expect(baseline.mean).toBeCloseTo(0.4)
    expect(baseline.low).toBeCloseTo(0.2)
    expect(baseline.high).toBeCloseTo(0.6)
    expect(baseline).toMatchObject({ armOnly: 5, baselineOnly: 1 })
    // Each arm is read from its own pair with the baseline, not the first pair listed.
    const flash = fromNano.find(row => row.arm === 'flash')!
    expect(flash.mean).toBeCloseTo(0.3)
    expect(flash.low).toBeCloseTo(0.1)
    expect(flash.high).toBeCloseTo(0.5)
  })

  it('reads only the pairs on the headline metric', () => {
    const success = versusBaseline(report({ primary_metric: 'success_rate' }), 'baseline')
    expect(success).toHaveLength(1)
    expect(success[0]).toMatchObject({ arm: 'flash', mean: -0.9, low: null, high: null })
  })

  it('leaves out an arm with no pair, or a pair with no difference', () => {
    const base = report()
    const pairs = base.pairs.map(p =>
      p.b === 'nano' && p.a === 'baseline' ? { ...p, pass_rate_difference: null } : p
    )
    expect(versusBaseline({ ...base, pairs }, 'baseline').map(row => row.arm)).toEqual(['flash'])
    expect(versusBaseline({ ...base, pairs: [] }, 'baseline')).toEqual([])
  })

  it('calls a difference only where the report allows ranking the pair', () => {
    const base = report()
    const [flash, nano] = versusBaseline(base, 'baseline')
    expect(flash).toMatchObject({ rankingEligible: false, distinguishable: false })
    expect(nano).toMatchObject({ rankingEligible: true, distinguishable: true })
    // Distinguishable on the server, but the report forbids ranking it: not called.
    const pairs = base.pairs.map(p => ({ ...p, distinguishable: true, ranking_eligible: false }))
    for (const row of versusBaseline({ ...base, pairs }, 'baseline')) {
      expect(row).toMatchObject({ rankingEligible: false, distinguishable: false })
    }
  })

  it('reports no adjusted p as null and a missing flag as not distinguishable', () => {
    const base = report()
    const pairs = base.pairs.map(p => ({
      ...p,
      adjusted_p: undefined,
      distinguishable: undefined,
      ranking_eligible: undefined
    }))
    expect(versusBaseline({ ...base, pairs }, 'baseline')[1]).toMatchObject({
      adjustedP: null,
      distinguishable: false,
      rankingEligible: false
    })
  })
})

describe('frontier', () => {
  const row = (name: string, cost: number | null, value: number | null) =>
    ({ arm: name, costPerSuccess: cost, rate: value }) as ArmRow

  it('keeps the arms nothing beats on both cost and rate', () => {
    const rows = [
      row('dear-best', 1, 0.95),
      row('cheap-good', 0.1, 0.8),
      row('cheaper-worse', 0.05, 0.6),
      row('dominated', 0.2, 0.7),
      row('tied-cost-worse', 0.1, 0.75),
      row('tied-rate-dearer', 0.3, 0.8),
      row('unpriced', null, 0.99),
      row('unrated', 0.01, null)
    ]
    expect([...frontier(rows)].sort()).toEqual(['cheap-good', 'cheaper-worse', 'dear-best'])
  })

  it('keeps both of two identical arms', () => {
    expect(frontier([row('a', 1, 0.5), row('b', 1, 0.5)]).size).toBe(2)
  })
})

describe('inputSizeMatrix', () => {
  it('has a column for each bucket some arm has jobs in, smallest first', () => {
    const matrix = inputSizeMatrix(report())
    expect(matrix.columns).toEqual(['<50k', '>200k'])
    expect(matrix.rows.map(row => row.arm)).toEqual(['baseline', 'flash', 'nano'])
    expect(matrix.rows[0].cells[0]).toEqual({ rate: 5 / 6, successes: 5, trials: 6 })
    expect(matrix.rows[0].cells[1]).toEqual({ rate: 0.75, successes: 3, trials: 4 })
  })

  it('gives an arm without a bucket an empty cell', () => {
    const base = report()
    const summary = { ...base.summary, nano: arm({ input_size: undefined }) }
    expect(inputSizeMatrix({ ...base, summary }).rows[2].cells[0]).toEqual({
      rate: null,
      successes: 0,
      trials: 0
    })
  })

  it('reads an arm the summary does not describe as empty', () => {
    const matrix = inputSizeMatrix(report({ arms: ['baseline', 'ghost'] }))
    expect(matrix.columns).toEqual(['<50k', '>200k'])
    expect(matrix.rows[1].cells[0]).toEqual({ rate: null, successes: 0, trials: 0 })
  })

  it('has no columns when nothing reported its size', () => {
    const summary = { baseline: arm({ input_size: undefined }) }
    expect(inputSizeMatrix(report({ arms: ['baseline'], summary })).columns).toEqual([])
  })
})

describe('tierView', () => {
  it('orders tiers easiest first, with each arm’s rate and the tier’s recommendation', () => {
    const view = tierView(report())!
    expect(view.columns).toEqual(['routine', 'complex'])
    expect(view.tasks).toEqual([1, 1])
    expect(view.rows[0].cells[1]).toEqual({ rate: 1, successes: 1, trials: 1 })
    expect(view.rows[1].cells[1]).toEqual({ rate: 0, successes: 0, trials: 1 })
    // An arm the tier does not describe has an empty cell.
    expect(view.rows[2].cells[0]).toEqual({ rate: null, successes: 0, trials: 0 })
    expect(view.recommendations.map(r => [r.tier, r.recommendation?.basis])).toEqual([
      ['routine', 'descriptive_only'],
      ['complex', 'best_too_few_cases']
    ])
  })

  it('is null for a server without tiers, or with none known', () => {
    expect(tierView(report({ tiers: undefined }))).toBeNull()
    expect(tierView(report({ tiers: {} }))).toBeNull()
    expect(
      tierView(report({ tiers: { mystery: { tasks: 1, arms: {}, recommendation: null } } }))
    ).toBeNull()
  })
})

describe('basisText', () => {
  const rec = (basis: string, extra = {}) => ({
    metric: 'merge_ready' as const,
    margin: 0.05,
    best: 'baseline',
    arm: 'baseline',
    candidates: [],
    basis,
    ...extra
  })

  it.each([
    ['cheapest_noninferior', 'cheapest arm within 5 points of baseline'],
    ['best_none_noninferior', 'best arm; no cheaper arm shown within 5 points of it'],
    ['best_too_few_cases', 'best arm; too few tasks to show a cheaper arm within 5 points'],
    ['best_unpriced', 'best arm; a cheaper arm is within 5 points but not every step was priced'],
    ['descriptive_only', 'none: descriptive only'],
    ['no_results', 'no results yet'],
    ['something_new', 'something new']
  ])('%s', (basis, text) => {
    expect(basisText(rec(basis))).toBe(text)
  })

  it('falls back when the margin or the best arm is missing', () => {
    expect(basisText(rec('cheapest_noninferior', { margin: undefined, best: null }))).toBe(
      'cheapest arm within the margin of the best'
    )
  })
})

describe('cellStatus', () => {
  const one = (status: string, label: string | null = null) => ({
    status,
    label,
    graded: status === 'pass' || status === 'fail' ? 1 : 0,
    total: 1
  })

  it('reads the merge readiness the server decided, and grades an unknown one as nothing', () => {
    expect(cellStatus(cell(true), 'merge_ready_rate')).toEqual(one('pass'))
    expect(cellStatus(cell(false), 'merge_ready_rate')).toEqual(one('fail'))
    expect(cellStatus(cell(null), 'merge_ready_rate')).toEqual(one('error'))
    expect(cellStatus({ outcome: 'success' }, 'merge_ready_rate').status).toBe('error')
  })

  it('reads the outcome for the success headline', () => {
    expect(cellStatus(cell(false, 'success'), 'success_rate').status).toBe('pass')
    expect(cellStatus(cell(true, 'failure'), 'success_rate').status).toBe('fail')
  })

  it('shows pending, excluded and missing as such', () => {
    expect(cellStatus({ outcome: 'pending' }, 'success_rate')).toEqual(one('pending'))
    expect(cellStatus({ outcome: 'excluded' }, 'merge_ready_rate')).toEqual(one('excluded'))
    expect(cellStatus(undefined, 'success_rate')).toEqual({
      status: 'missing',
      label: null,
      graded: 0,
      total: 0
    })
  })

  it('reads a lone trial the same as the cell', () => {
    expect(
      cellStatus({ outcome: 'success', trials: [{ outcome: 'failure' }] }, 'success_rate').status
    ).toBe('fail')
  })

  const trials = (...outcomes: BenchmarkTrialResult['outcome'][]) => ({
    outcome: 'success' as const,
    trials: outcomes.map(outcome => ({ outcome }))
  })

  it('shows repeated trials as the majority of the graded ones, with how many', () => {
    expect(cellStatus(trials('success', 'success', 'failure'), 'success_rate')).toEqual({
      status: 'pass',
      label: '2/3',
      graded: 3,
      total: 3
    })
    expect(cellStatus(trials('success', 'failure', 'failure'), 'success_rate')).toMatchObject({
      status: 'fail',
      label: '1/3'
    })
  })

  it('shows an even split as a tie, as the report’s pairing leaves it out', () => {
    expect(cellStatus(trials('success', 'failure'), 'success_rate')).toEqual({
      status: 'tie',
      label: '1/2',
      graded: 2,
      total: 2
    })
  })

  it('says how many trials were graded, so one pass among errors is not a clean pass', () => {
    const cellOf = (...ready: (boolean | null)[]) => ({
      outcome: 'success' as const,
      trials: ready.map(r => ({ outcome: 'success' as const, merge_ready: r }))
    })
    expect(cellStatus(cellOf(true, null, null, null), 'merge_ready_rate')).toEqual({
      status: 'pass',
      label: '1/1',
      graded: 1,
      total: 4
    })
    expect(cellStatus(trials('success', 'excluded', 'success'), 'success_rate')).toMatchObject({
      status: 'pass',
      label: '2/2',
      graded: 2,
      total: 3
    })
  })

  it('waits for every trial, and names a cell none of whose trials was graded', () => {
    expect(cellStatus(trials('success', 'pending'), 'success_rate')).toMatchObject({
      status: 'pending',
      label: null,
      graded: 1,
      total: 2
    })
    expect(cellStatus(trials('excluded', 'excluded'), 'success_rate')).toMatchObject({
      status: 'excluded',
      label: null
    })
    const ungraded = {
      outcome: 'success' as const,
      trials: [
        { outcome: 'success' as const, merge_ready: null },
        { outcome: 'failure' as const, merge_ready: null }
      ]
    }
    expect(cellStatus(ungraded, 'merge_ready_rate')).toMatchObject({
      status: 'error',
      label: null,
      graded: 0
    })
  })
})

describe('taskRows', () => {
  it('orders tasks by tier, easiest first, untiered last, then by id', () => {
    const base = report()
    const tasks = [
      ...base.tasks,
      { task_id: 'a-untiered', ran: ran({ status: 'pending' }), results: {} },
      { task_id: 'b-routine', tier: 'routine', ran: ran(), results: {} },
      { task_id: 'weird', tier: 'unknown-tier', ran: ran(), results: {} }
    ]
    const rows = taskRows({ ...base, tasks })
    expect(rows.map(row => row.taskId)).toEqual(['b-routine', 't-1', 't-2', 'a-untiered', 'weird'])
    expect(rows[1].ran?.status).toBe('unreported')
    expect(rows[1].cells).toEqual([
      { arm: 'baseline', status: 'pass', label: null, graded: 1, total: 1 },
      { arm: 'flash', status: 'pass', label: null, graded: 1, total: 1 },
      { arm: 'nano', status: 'error', label: null, graded: 0, total: 1 }
    ])
    expect(rows[3].tier).toBeNull()
    expect(rows[3].cells[0].status).toBe('missing')
  })
})

describe('formatting', () => {
  it('pct', () => {
    expect(pct(0.5)).toBe('50%')
    expect(pct(0.0234, 1)).toBe('2.3%')
    expect(pct(null)).toBe('—')
    expect(pct(undefined)).toBe('—')
    expect(pct(0)).toBe('0%')
  })

  it('signedPoints', () => {
    expect(signedPoints(0.123)).toBe('+12 pts')
    expect(signedPoints(-0.05)).toBe('−5 pts')
    expect(signedPoints(0.001)).toBe('0 pts')
    expect(signedPoints(null)).toBe('—')
    expect(signedPoints(undefined)).toBe('—')
  })

  it('usd', () => {
    expect(usd(0.0123)).toBe('$0.012')
    expect(usd(1.5)).toBe('$1.50')
    expect(usd(1)).toBe('$1.00')
    expect(usd(null)).toBe('—')
    expect(usd(undefined)).toBe('—')
  })

  it('duration', () => {
    expect(duration(42_000)).toBe('42s')
    expect(duration(59_400)).toBe('59s')
    expect(duration(60_000)).toBe('1m')
    expect(duration(305_000)).toBe('5m 5s')
    expect(duration(null)).toBe('—')
    expect(duration(undefined)).toBe('—')
  })

  it('ticks cover the range in round steps', () => {
    expect(ticks(1)).toEqual([0, 0.25, 0.5, 0.75, 1])
    expect(ticks(0.093)).toEqual([0, 0.025, 0.05, 0.075, 0.1])
    expect(ticks(13, 4)).toEqual([0, 5, 10, 15])
    expect(ticks(0)).toEqual([0])
    expect(ticks(-1)).toEqual([0])
    expect(ticks(1.1, 4)).toEqual([0, 0.5, 1, 1.5])
  })
})

it('rate helper in fixtures stays consistent', () => {
  expect(rate(0, 0)).toEqual({ rate: null, interval: null, successes: 0, trials: 0 })
})

describe('tagMatrix', () => {
  it('has a column per tag, sorted, with each arm’s headline rate', () => {
    const tags = {
      ui: {
        tasks: 2,
        arms: { baseline: { success_rate: rate(2, 2), merge_ready_rate: rate(1, 2) } }
      },
      auth: { tasks: 1, arms: { flash: { success_rate: rate(1, 1), merge_ready_rate: null } } }
    }
    const matrix = tagMatrix(report({ tags }))!
    expect(matrix.columns).toEqual(['auth', 'ui'])
    expect(matrix.tasks).toEqual([1, 2])
    expect(matrix.rows[0].cells[1]).toEqual({ rate: 0.5, successes: 1, trials: 2 })
    expect(matrix.rows[1].cells[0]).toEqual({ rate: null, successes: 0, trials: 0 })
    expect(tagMatrix(report({ tags, primary_metric: 'success_rate' }))!.rows[0].cells[1].rate).toBe(
      1
    )
  })

  it('is null without tags', () => {
    expect(tagMatrix(report())).toBeNull()
    expect(tagMatrix(report({ tags: {} }))).toBeNull()
  })
})

describe('ranLabel', () => {
  const a = 'a'.repeat(40)
  it('names a comparable task by its short commit, and flags the others', () => {
    expect(ranLabel(null)).toBeNull()
    expect(ranLabel(ran())).toMatchObject({ text: 'aaaaaaa', tone: 'muted' })
    const differs = ranLabel(
      ran({ status: 'differs', base_sha: null, base_shas: [a, 'c'.repeat(40)] })
    )
    expect(differs).toMatchObject({ text: 'differs', tone: 'error' })
    expect(differs!.title).toContain('aaaaaaa, ccccccc')
    expect(ranLabel(ran({ status: 'unreported' }))).toMatchObject({
      text: 'unreported',
      tone: 'warning'
    })
    expect(ranLabel(ran({ status: 'pending' }))).toMatchObject({ text: 'pending', tone: 'muted' })
    expect(shortSha(null)).toBe('—')
  })
})

describe('attempts to compare', () => {
  /** Two arms over two tasks, three trials each; some have no finished job. */
  const attempts = attemptsOf(
    report({
      arms: ['flash', 'nano'],
      tasks: [
        {
          task_id: 'basket',
          ran: ran(),
          results: {
            flash: trialsOf('b-flash', ['success', 'failure', null]),
            nano: trialsOf('b-nano', [null, 'success', 'excluded'])
          }
        },
        {
          task_id: 'checkout',
          ran: ran(),
          results: { flash: trialsOf('c-flash', [null, null, 'success']) }
        }
      ]
    })
  )
  const ids = (pair: ReturnType<typeof suggestedPair>) => pair?.map(({ jobId }) => jobId)

  it('are every trial of every task and arm, finished or not', () => {
    expect(attempts).toHaveLength(9)
    expect(attempts[1]).toEqual({
      taskId: 'basket',
      arm: 'flash',
      trial: 2,
      jobId: 's#b-flash-2',
      outcome: 'failure'
    })
    expect(attempts[2]).toMatchObject({ trial: 3, jobId: null, outcome: 'pending' })
  })

  it('are read from a cell that lists no trials as its one job', () => {
    const single = { ...cell(true), id: 's#only' }
    const only = attemptsOf(
      report({ arms: ['flash'], tasks: [{ task_id: 't', ran: ran(), results: { flash: single } }] })
    )
    expect(only).toEqual([
      { taskId: 't', arm: 'flash', trial: 1, jobId: 's#only', outcome: 'success' }
    ])
  })

  it('start from two arms on one trial where both have it', () => {
    // flash's first is trial 1, which nano has not finished: any of nano's then.
    expect(ids(suggestedPair(attempts, 'basket'))).toEqual(['s#b-flash-1', 's#b-nano-2'])
    const both = attempts.filter(({ trial }) => trial !== 1)
    expect(ids(suggestedPair(both, 'basket'))).toEqual(['s#b-flash-2', 's#b-nano-2'])
  })

  it('start from two trials of an arm that ran alone', () => {
    const alone = attempts.filter(({ arm: of }) => of === 'flash')
    expect(ids(suggestedPair(alone, 'basket'))).toEqual(['s#b-flash-1', 's#b-flash-2'])
  })

  it('need two finished jobs', () => {
    expect(suggestedPair(attempts, 'checkout')).toBeNull()
    expect(suggestedPair(attempts, 'no-such-task')).toBeNull()
  })

  it('keep as much of the last pick as was run', () => {
    const near = (taskId: string, of: string, trial: number) =>
      nearestAttempt(attempts, { taskId, arm: of, trial })?.jobId
    expect(near('basket', 'nano', 2)).toBe('s#b-nano-2')
    expect(near('basket', 'nano', 1)).toBe('s#b-nano-2')
    // The arm never ran: the same trial of one that did, else anything finished.
    expect(near('basket', 'gone', 3)).toBe('s#b-nano-3')
    expect(near('basket', 'gone', 9)).toBe('s#b-flash-1')
    expect(near('no-such-task', 'flash', 1)).toBeUndefined()
  })

  it('are only ever the very trial picked once one is', () => {
    expect(attemptAt(attempts, { taskId: 'basket', arm: 'flash', trial: 3 })?.jobId).toBeNull()
    expect(attemptAt(attempts, { taskId: 'basket', arm: 'flash', trial: 4 })).toBeUndefined()
  })
})
