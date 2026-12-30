/**
 * Hash routes: a link to one evaluation or one run that survives a reload.
 *
 * The app has no router and does not need one — eight tabs and a few kinds of
 * "open this thing" link. The routes live in the URL fragment (`#/evals/<id>`)
 * so they work unchanged behind any static host: the server never sees the
 * fragment, so there is no rewrite rule to configure. The CLI prints exactly
 * these links (`nimbus eval` on a signed-in stack), which is the reason they exist.
 *
 *   #/workbench  #/evals  #/history  #/benchmarks  #/guardrails  #/tools  #/settings  #/about
 *   #/evals/<evaluation id>
 *   #/evals/compare/<id>,<id>[,<id>...]   (suite evaluations of different models, side by side)
 *   #/evals/optimize         (a suite's compatible history, and two arms paired)
 *   #/runs/<run id>          (the History tab, with that run open)
 *   #/benchmarks/<benchmark id>  (the Benchmarks tab, with that benchmark open)
 */

import { useCallback, useEffect, useState } from 'react'

export type TabId =
  'workbench' | 'evals' | 'history' | 'benchmarks' | 'guardrails' | 'tools' | 'settings' | 'about'

export const TAB_IDS: TabId[] = [
  'workbench',
  'evals',
  'history',
  'benchmarks',
  'guardrails',
  'tools',
  'settings',
  'about'
]

export interface Route {
  tab: TabId
  /** With `tab: 'evals'` — the evaluation to open. */
  evaluationId?: string
  /** With `tab: 'evals'` — two or more suite evaluations to compare. */
  compareIds?: string[]
  /** With `tab: 'evals'` — Optimize is open. */
  optimize?: boolean
  /** With `tab: 'history'` — the run to open. */
  runId?: string
  /** With `tab: 'benchmarks'` — the benchmark to open. */
  benchmarkId?: string
}

export const DEFAULT_ROUTE: Route = { tab: 'workbench' }

function isTab(value: string): value is TabId {
  return (TAB_IDS as string[]).includes(value)
}

function decode(segment: string | undefined): string | undefined {
  if (!segment) return undefined
  try {
    return decodeURIComponent(segment)
  } catch {
    return undefined
  }
}

/** `#/evals/abc` -> `{ tab: 'evals', evaluationId: 'abc' }`; anything unknown -> the default. */
export function parseRoute(hash: string): Route {
  const [first, second, third] = hash.replace(/^#\/?/, '').split('/')
  if (first === 'runs') {
    const runId = decode(second)
    return runId ? { tab: 'history', runId } : { tab: 'history' }
  }
  if (first === 'evals' && second === 'compare') {
    const compareIds = (third ?? '')
      .split(',')
      .map(part => decode(part))
      .filter((id): id is string => id !== undefined)
    return compareIds.length >= 2 ? { tab: 'evals', compareIds } : { tab: 'evals' }
  }
  if (first === 'evals' && second === 'optimize') return { tab: 'evals', optimize: true }
  if (first === 'benchmarks') {
    const benchmarkId = decode(second)
    return benchmarkId ? { tab: 'benchmarks', benchmarkId } : { tab: 'benchmarks' }
  }
  if (first && isTab(first)) {
    const evaluationId = first === 'evals' ? decode(second) : undefined
    return evaluationId ? { tab: 'evals', evaluationId } : { tab: first }
  }
  return DEFAULT_ROUTE
}

/** The inverse of `parseRoute`. */
export function routeHash(route: Route): string {
  if (route.tab === 'evals' && route.compareIds && route.compareIds.length >= 2) {
    return compareHref(route.compareIds)
  }
  if (route.tab === 'evals' && route.optimize) return '#/evals/optimize'
  if (route.tab === 'evals' && route.evaluationId) return evaluationHref(route.evaluationId)
  if (route.tab === 'history' && route.runId) return runHref(route.runId)
  if (route.tab === 'benchmarks' && route.benchmarkId) {
    return benchmarkHref(route.benchmarkId)
  }
  return `#/${route.tab}`
}

export function evaluationHref(evaluationId: string): string {
  return `#/evals/${encodeURIComponent(evaluationId)}`
}

/** Ids are joined with a comma, which `encodeURIComponent` leaves alone, so it stays a separator. */
export function compareHref(evaluationIds: string[]): string {
  return `#/evals/compare/${evaluationIds.map(encodeURIComponent).join(',')}`
}

export function runHref(runId: string): string {
  return `#/runs/${encodeURIComponent(runId)}`
}

export function benchmarkHref(benchmarkId: string): string {
  return `#/benchmarks/${encodeURIComponent(benchmarkId)}`
}

/**
 * The current route, following the address bar, and a way to change it.
 *
 * `navigate` updates state synchronously (rather than waiting for the
 * asynchronous `hashchange`) and writes the hash for the address bar; a
 * pasted link or the back button arrives through `hashchange`.
 */
export function useHashRoute(): [Route, (next: Route) => void] {
  const [route, setRoute] = useState<Route>(() => parseRoute(window.location.hash))

  useEffect(() => {
    const onChange = () => setRoute(parseRoute(window.location.hash))
    window.addEventListener('hashchange', onChange)
    return () => window.removeEventListener('hashchange', onChange)
  }, [])

  const navigate = useCallback((next: Route) => {
    setRoute(next)
    const hash = routeHash(next)
    if (window.location.hash !== hash) window.location.hash = hash
  }, [])

  return [route, navigate]
}
