/**
 * Pure, deterministic port of `server/nimbus/evals/optimize_workflow_fixture.py`
 * (#121). Drives the Optimize workflow demo panel with no network access.
 */

export interface WfCase {
  id: string
  tags: string[]
  cost_usd: number | null
  runtime_s: number | null
}

export interface WfComparison {
  id: string
  ts: string
  reference: Record<string, string>
  candidate: Record<string, string>
}

export interface WfConstraints {
  max_cases: number
  pinned_ids: string[]
  required_tags: string[]
}

export interface WfFixture {
  cases: WfCase[]
  comparisons: WfComparison[]
  split_at: string
  constraints: WfConstraints
}

export interface WfTotals {
  selected_ids: string[]
  training_regressions: number
  heldout_regressions: number
  heldout_detected: number
  heldout_missed: number
  full_suite_cases: number
}

export interface WfExport {
  kind: string
  version: number
  selected_ids: string[]
  constraints: WfConstraints
  split_at: string
  totals: WfTotals
}

export const EXPORT_KIND = 'nimbus-optimizer-workflow-export'

export function buildFixture(): WfFixture {
  const ids = ['alpha', 'beta', 'flaky', 'protected', 'holdout-unique']
  const tags: Record<string, string[]> = { alpha: ['core'], beta: ['core'], protected: ['critical'] }
  const cmp = (id: string, ts: string, failures: string[]): WfComparison => ({
    id,
    ts,
    reference: Object.fromEntries(ids.map(i => [i, 'passed'])),
    candidate: Object.fromEntries(ids.map(i => [i, failures.includes(i) ? 'failed' : 'passed']))
  })
  return {
    cases: ids.map(id => ({ id, tags: tags[id] ?? [], cost_usd: 1.0, runtime_s: 10 })),
    comparisons: [
      cmp('train-1', '2026-12-01T00:00:00+00:00', ['alpha', 'beta']),
      cmp('train-2', '2026-12-02T00:00:00+00:00', ['flaky']),
      cmp('train-3', '2026-12-03T00:00:00+00:00', []),
      cmp('hold-1', '2026-12-10T00:00:00+00:00', ['holdout-unique'])
    ],
    split_at: '2026-12-05T00:00:00+00:00',
    constraints: { max_cases: 3, pinned_ids: ['protected'], required_tags: ['critical'] }
  }
}

const catches = (c: WfComparison, id: string) =>
  c.reference[id] === 'passed' && c.candidate[id] === 'failed'

function split(fx: WfFixture) {
  return {
    train: fx.comparisons.filter(c => c.ts < fx.split_at),
    held: fx.comparisons.filter(c => c.ts >= fx.split_at)
  }
}

const detected = (comparisons: WfComparison[], sel: string[]) =>
  comparisons.filter(c => sel.some(s => catches(c, s))).length

export function select(fx: WfFixture, budget: number): string[] {
  const ids = fx.cases.map(c => c.id)
  const { train } = split(fx)
  const regs = train.filter(c => ids.some(i => catches(c, i)))
  const selected = [...new Set(fx.constraints.pinned_ids)]
  while (selected.length < budget) {
    const open = regs.filter(c => !selected.some(s => catches(c, s)))
    let best: { gain: number; id: string } | null = null
    for (const id of ids) {
      if (selected.includes(id)) continue
      const gain = open.filter(c => catches(c, id)).length
      if (!best || gain > best.gain || (gain === best.gain && id < best.id)) best = { gain, id }
    }
    if (!best || best.gain === 0) break
    selected.push(best.id)
  }
  return selected.sort()
}

export function isFeasible(fx: WfFixture, budget: number, sel: string[]): boolean {
  const { pinned_ids, required_tags } = fx.constraints
  const ids = new Set(fx.cases.map(c => c.id))
  if (pinned_ids.length > budget || pinned_ids.some(p => !ids.has(p))) return false
  const covered = new Set(fx.cases.filter(c => sel.includes(c.id)).flatMap(c => c.tags))
  return required_tags.every(t => covered.has(t))
}

export function totals(fx: WfFixture): WfTotals {
  const ids = fx.cases.map(c => c.id)
  const { train, held } = split(fx)
  const sel = select(fx, fx.constraints.max_cases)
  const heldReg = held.filter(c => ids.some(i => catches(c, i))).length
  const heldDet = detected(held, sel)
  return {
    selected_ids: sel,
    training_regressions: train.filter(c => ids.some(i => catches(c, i))).length,
    heldout_regressions: heldReg,
    heldout_detected: heldDet,
    heldout_missed: heldReg - heldDet,
    full_suite_cases: ids.length
  }
}

export function curve(fx: WfFixture) {
  const { train, held } = split(fx)
  const ids = fx.cases.map(c => c.id)
  const trainTotal = train.filter(c => ids.some(i => catches(c, i))).length
  const heldTotal = held.filter(c => ids.some(i => catches(c, i))).length
  return Array.from({ length: ids.length + 1 }, (_, budget) => {
    const sel = select(fx, budget)
    const hd = detected(held, sel)
    return {
      max_cases: budget,
      selected_ids: sel,
      feasible: isFeasible(fx, budget, sel),
      training_detected: detected(train, sel),
      training_total: trainTotal,
      heldout_detected: hd,
      heldout_missed: heldTotal - hd
    }
  })
}

export function missed(fx: WfFixture, sel: string[]) {
  const ids = fx.cases.map(c => c.id)
  const { train, held } = split(fx)
  const miss = (list: WfComparison[]) =>
    list.filter(c => ids.some(i => catches(c, i)) && !sel.some(s => catches(c, s)))
  const mt = miss(train)
  const mh = miss(held)
  const cases = new Set(
    [...mt, ...mh].flatMap(c => ids.filter(i => catches(c, i) && !sel.includes(i)))
  )
  return {
    training_regression_ids: mt.map(c => c.id),
    heldout_regression_ids: mh.map(c => c.id),
    missed_case_ids: [...cases].sort()
  }
}

export function buildExport(fx: WfFixture): WfExport {
  const t = totals(fx)
  return {
    kind: EXPORT_KIND,
    version: 1,
    selected_ids: t.selected_ids,
    constraints: structuredClone(fx.constraints),
    split_at: fx.split_at,
    totals: t
  }
}

export function reopen(exp: unknown, fx: WfFixture) {
  const e = exp as Partial<WfExport> | null
  if (
    !e ||
    typeof e !== 'object' ||
    e.kind !== EXPORT_KIND ||
    e.version !== 1 ||
    !Array.isArray(e.selected_ids) ||
    !e.selected_ids.every(s => typeof s === 'string')
  ) {
    throw new Error('Not a valid optimizer export file.')
  }
  const selected = e.selected_ids
  const ids = new Set(fx.cases.map(c => c.id))
  const missing = [...new Set(selected.filter(s => !ids.has(s)))].sort()
  const covered = new Set(fx.cases.filter(c => selected.includes(c.id)).flatMap(c => c.tags))
  const lost = [...new Set((e.constraints?.required_tags ?? []).filter(t => !covered.has(t)))].sort()
  const refreshed = select(fx, fx.constraints.max_cases)
  const reasons: string[] = []
  if (missing.length) reasons.push('missing_cases')
  if (lost.length) reasons.push('lost_required_tags')
  if (refreshed.join('\n') !== selected.join('\n')) reasons.push('selection_changed')
  return {
    stale: reasons.length > 0,
    reasons,
    selected_ids: selected,
    refreshed_selected_ids: refreshed,
    missing_case_ids: missing,
    lost_required_tags: lost
  }
}
