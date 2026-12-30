/**
 * Hash routes: the links the CLI prints must open the same thing after a
 * reload, and anything unrecognised must land somewhere sensible.
 */

import { describe, expect, it } from 'vitest'
import {
  benchmarkHref,
  compareHref,
  evaluationHref,
  parseRoute,
  routeHash,
  runHref,
  TAB_IDS
} from '../routing'

describe('routing', () => {
  it('opens an evaluation from its link', () => {
    expect(parseRoute('#/evals/abc123')).toEqual({ tab: 'evals', evaluationId: 'abc123' })
  })

  it('opens a run on the History tab', () => {
    expect(parseRoute('#/runs/run-1')).toEqual({ tab: 'history', runId: 'run-1' })
    expect(parseRoute('#/runs')).toEqual({ tab: 'history' })
  })

  it('opens a benchmark on the Benchmarks tab, its id escaped', () => {
    expect(parseRoute('#/benchmarks/mistral-pilot')).toEqual({
      tab: 'benchmarks',
      benchmarkId: 'mistral-pilot'
    })
    expect(parseRoute('#/benchmarks')).toEqual({ tab: 'benchmarks' })
    expect(benchmarkHref('a b/c')).toBe('#/benchmarks/a%20b%2Fc')
    expect(parseRoute(benchmarkHref('a b/c'))).toEqual({
      tab: 'benchmarks',
      benchmarkId: 'a b/c'
    })
    expect(routeHash({ tab: 'benchmarks', benchmarkId: 'r1' })).toBe('#/benchmarks/r1')
    expect(routeHash({ tab: 'benchmarks' })).toBe('#/benchmarks')
    expect(parseRoute('#/benchmarks/%E0%A4%A')).toEqual({ tab: 'benchmarks' })
  })

  it('maps every tab to itself', () => {
    for (const tab of TAB_IDS) expect(parseRoute(`#/${tab}`)).toEqual({ tab })
  })

  it('falls back to the Workbench for anything else', () => {
    expect(parseRoute('')).toEqual({ tab: 'workbench' })
    expect(parseRoute('#/nowhere')).toEqual({ tab: 'workbench' })
    expect(parseRoute('#')).toEqual({ tab: 'workbench' })
  })

  it('ignores an id on a tab that has none', () => {
    expect(parseRoute('#/about/abc')).toEqual({ tab: 'about' })
  })

  it('survives ids that need escaping, and drops ones that are malformed', () => {
    const id = 'a b/c'
    expect(parseRoute(evaluationHref(id))).toEqual({ tab: 'evals', evaluationId: id })
    expect(parseRoute('#/evals/%E0%A4%A')).toEqual({ tab: 'evals' })
  })

  it('round-trips every route', () => {
    for (const route of [
      { tab: 'evals' as const, evaluationId: 'e1' },
      { tab: 'history' as const, runId: 'r1' },
      { tab: 'guardrails' as const },
      { tab: 'evals' as const }
    ]) {
      expect(parseRoute(routeHash(route))).toEqual(route)
    }
    expect(runHref('r1')).toBe('#/runs/r1')
  })
})

describe('the Optimize route', () => {
  it('opens Optimize from its link, and round-trips', () => {
    expect(parseRoute('#/evals/optimize')).toEqual({ tab: 'evals', optimize: true })
    expect(routeHash({ tab: 'evals', optimize: true })).toBe('#/evals/optimize')
  })

  it("is only the Evals tab's, and only that exact word", () => {
    expect(parseRoute('#/history/optimize')).toEqual({ tab: 'history' })
    expect(parseRoute('#/evals/optimized')).toEqual({ tab: 'evals', evaluationId: 'optimized' })
    expect(routeHash({ tab: 'history', optimize: true })).toBe('#/history')
    expect(routeHash({ tab: 'evals', optimize: false })).toBe('#/evals')
  })
})

describe('compare routes', () => {
  it('opens a comparison from its link', () => {
    expect(parseRoute('#/evals/compare/a,b,c')).toEqual({
      tab: 'evals',
      compareIds: ['a', 'b', 'c']
    })
  })

  it('needs at least two evaluations, else it is just the Evals tab', () => {
    expect(parseRoute('#/evals/compare/only-one')).toEqual({ tab: 'evals' })
    expect(parseRoute('#/evals/compare/')).toEqual({ tab: 'evals' })
    expect(parseRoute('#/evals/compare')).toEqual({ tab: 'evals' })
    expect(parseRoute('#/evals/compare/,,')).toEqual({ tab: 'evals' })
  })

  it('does not mistake the word "compare" for an evaluation id elsewhere', () => {
    expect(parseRoute('#/history/compare/a,b')).toEqual({ tab: 'history' })
    expect(parseRoute('#/evals/compared')).toEqual({ tab: 'evals', evaluationId: 'compared' })
  })

  it('round-trips, escaping each id but not the separator', () => {
    const ids = ['a b', 'c/d']
    expect(compareHref(ids)).toBe('#/evals/compare/a%20b,c%2Fd')
    expect(parseRoute(compareHref(ids))).toEqual({ tab: 'evals', compareIds: ids })
    expect(routeHash({ tab: 'evals', compareIds: ['x', 'y'] })).toBe('#/evals/compare/x,y')
  })

  it('drops an id that cannot be decoded and keeps the rest', () => {
    expect(parseRoute('#/evals/compare/a,%E0%A4%A,b')).toEqual({
      tab: 'evals',
      compareIds: ['a', 'b']
    })
  })

  it('falls back to the plain tab hash for fewer than two ids', () => {
    expect(routeHash({ tab: 'evals', compareIds: ['only'] })).toBe('#/evals')
  })
})
