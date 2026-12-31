/**
 * Engine unit tests for ../trajectoryExport (#126) — the browser mirror
 * of server/nimbus/agentjobs/trajectory_export.py. Byte-level agreement
 * with the Python engine is asserted separately in
 * ./trajectoryExport.parity.test.ts; these tests pin the edge semantics:
 * path normalization, criteria matching, supporting-id pruning, swap
 * recomputation, share-link validation, redaction, offline HTML and the
 * download helper.
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  comparisonCounts,
  downloadTextFile,
  exportHtml,
  exportJson,
  filterComparison,
  isRecord,
  normalizePath,
  shareLink,
  swapComparison
} from '../trajectoryExport'

/** Read a nested key path out of an unknown document. */
function get(value: unknown, ...path: Array<string | number>): unknown {
  let current = value
  for (const key of path) {
    if (Array.isArray(current)) {
      current = current[Number(key)]
      continue
    }
    if (!isRecord(current)) return undefined
    current = current[String(key)]
  }
  return current
}

function makeDoc(): Record<string, unknown> {
  return {
    attempts: [
      {
        identity: { attempt_id: 'run-1', task_id: 'task-1' },
        source: 'native_run',
        events: [
          { id: 'e1', type: 'read', path: 'src/app.ts', status: 'ok' },
          { id: 'e2', type: 'edit', path: './src/app.ts', status: 'ok' },
          { id: 'e3', type: 'run', target: 'pytest tests/', status: 'failed', error: 'boom' }
        ]
      },
      {
        identity: { attempt_id: 'job-2', task_id: 'task-1' },
        source: 'updraft_job',
        steps: [
          { id: 's1', kind: 'read', file: 'src\\app.ts', status: 'ok' },
          { id: 's2', kind: 'command', target: 'npm test', status: 'ok' },
          { id: 's3', kind: 'edit', path: 'docs/readme.md', status: 'error', error: 'nope' }
        ]
      }
    ],
    metrics: [
      {
        metric: 'tests_passed',
        left: 3,
        right: 7,
        delta: 4,
        delta_percent: ((7 - 3) / 3) * 100,
        supporting_event_ids: { left: ['e1', 'e3'], right: ['s2'] },
        source: { left: 'native', right: 'job' },
        coverage: { left: 0.5, right: 0.25 }
      }
    ],
    flags: []
  }
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('normalizePath', () => {
  it('normalizes separators, dot segments and padding', () => {
    expect(normalizePath('src\\app.ts')).toBe('src/app.ts')
    expect(normalizePath('./src/app.ts')).toBe('src/app.ts')
    expect(normalizePath('a/./b')).toBe('a/b')
    expect(normalizePath('a/../b')).toBe('b')
    expect(normalizePath('a//b')).toBe('a/b')
    expect(normalizePath('a/')).toBe('a')
    expect(normalizePath('  padded  ')).toBe('padded')
    expect(normalizePath('x/../../y')).toBe('../y')
  })

  it('keeps absolute and parent paths like posixpath', () => {
    expect(normalizePath('/abs/path')).toBe('/abs/path')
    expect(normalizePath('//double')).toBe('//double')
    expect(normalizePath('///triple')).toBe('/triple')
    expect(normalizePath('..')).toBe('..')
    expect(normalizePath('../x')).toBe('../x')
    expect(normalizePath('../../x')).toBe('../../x')
    expect(normalizePath('/..')).toBe('/')
    expect(normalizePath('/a/..')).toBe('/')
    expect(normalizePath('a/..')).toBe('.')
  })

  it('returns null for blank or non-string values', () => {
    expect(normalizePath('')).toBeNull()
    expect(normalizePath('   ')).toBeNull()
    expect(normalizePath(null)).toBeNull()
    expect(normalizePath(undefined)).toBeNull()
    expect(normalizePath(42)).toBeNull()
    expect(normalizePath({})).toBeNull()
    expect(normalizePath(['x'])).toBeNull()
  })
})

describe('filterComparison', () => {
  it('filters both lanes by action type and reports filtered vs total', () => {
    const doc = makeDoc()
    const before = JSON.stringify(doc)
    const out = filterComparison(doc, { action_types: ['read'] })
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 1, total: 3 })
    expect(get(out, 'counts', 'right')).toEqual({ filtered: 1, total: 3 })
    expect(get(out, 'filters')).toEqual({
      action_types: ['read'],
      file: null,
      errors_only: false
    })
    const attempts = out['attempts'] as Array<Record<string, unknown>>
    expect((attempts[0]['events'] as unknown[]).map(event => get(event, 'id'))).toEqual(['e1'])
    expect((attempts[1]['steps'] as unknown[]).map(event => get(event, 'id'))).toEqual(['s1'])
    // Supporting ids are pruned to surviving events, with counts kept apart.
    expect(get(out, 'metrics', 0, 'supporting_event_ids')).toEqual({
      left: ['e1'],
      right: []
    })
    expect(get(out, 'metrics', 0, 'supporting_counts')).toEqual({
      left: { filtered: 1, total: 2 },
      right: { filtered: 0, total: 1 }
    })
    expect(JSON.stringify(doc)).toBe(before)
  })

  it('accepts a bare string action type', () => {
    const out = filterComparison(makeDoc(), { action_types: 'edit' })
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 1, total: 3 })
    expect(get(out, 'counts', 'right')).toEqual({ filtered: 1, total: 3 })
    expect(get(out, 'filters', 'action_types')).toEqual(['edit'])
  })

  it('matches action categories derived from the target command', () => {
    const out = filterComparison(makeDoc(), { action_types: ['test'] })
    // e3 (pytest target) and s2 (npm test target) categorize as test.
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 1, total: 3 })
    expect(get(out, 'counts', 'right')).toEqual({ filtered: 1, total: 3 })
    expect(get(out, 'metrics', 0, 'supporting_event_ids')).toEqual({
      left: ['e3'],
      right: ['s2']
    })
  })

  it('matches the file criterion on normalized paths, not substrings', () => {
    const out = filterComparison(makeDoc(), { file: 'src\\app.ts' })
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 2, total: 3 })
    expect(get(out, 'counts', 'right')).toEqual({ filtered: 1, total: 3 })
    expect(get(out, 'filters', 'file')).toBe('src/app.ts')

    const noMatch = filterComparison(makeDoc(), { file: 'src/app' })
    expect(get(noMatch, 'counts', 'left')).toEqual({ filtered: 0, total: 3 })
    expect(get(noMatch, 'counts', 'right')).toEqual({ filtered: 0, total: 3 })
  })

  it('filters errors only by status or error field', () => {
    const out = filterComparison(makeDoc(), { errors_only: true })
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 1, total: 3 })
    expect(get(out, 'counts', 'right')).toEqual({ filtered: 1, total: 3 })
    expect(get(out, 'filters', 'errors_only')).toBe(true)
  })

  it('requires every given criterion to match', () => {
    const out = filterComparison(makeDoc(), {
      action_types: ['edit'],
      file: 'docs/readme.md',
      errors_only: true
    })
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 0, total: 3 })
    expect(get(out, 'counts', 'right')).toEqual({ filtered: 1, total: 3 })
    // The left lane survived nothing, so its supporting ids prune to empty.
    expect(get(out, 'metrics', 0, 'supporting_event_ids')).toEqual({
      left: [],
      right: []
    })
  })

  it('treats no criteria as a reset: full comparison, ids kept whole', () => {
    const out = filterComparison(makeDoc(), {})
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 3, total: 3 })
    expect(get(out, 'counts', 'right')).toEqual({ filtered: 3, total: 3 })
    expect(get(out, 'filters')).toEqual({
      action_types: null,
      file: null,
      errors_only: false
    })
    expect(get(out, 'metrics', 0, 'supporting_event_ids')).toEqual({
      left: ['e1', 'e3'],
      right: ['s2']
    })
    expect(get(out, 'metrics', 0, 'supporting_counts')).toEqual({
      left: { filtered: 2, total: 2 },
      right: { filtered: 1, total: 1 }
    })
  })

  it('normalizes the requested types like the server', () => {
    const out = filterComparison(makeDoc(), {
      action_types: [' Read ', '', null, 5, true]
    })
    expect(get(out, 'filters', 'action_types')).toEqual(['5', 'none', 'read', 'true'])
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 1, total: 3 })

    const fromSet = filterComparison(makeDoc(), { action_types: new Set(['edit']) })
    expect(get(fromSet, 'filters', 'action_types')).toEqual(['edit'])

    // A non-collection value means no type criterion at all.
    const ignored = filterComparison(makeDoc(), { action_types: 42 })
    expect(get(ignored, 'filters', 'action_types')).toBeNull()
    expect(get(ignored, 'counts', 'left')).toEqual({ filtered: 3, total: 3 })
  })

  it('keeps supporting ids whole when a lane has no event list', () => {
    const doc = makeDoc()
    const attempts = doc['attempts'] as Array<Record<string, unknown>>
    delete attempts[1]['steps']
    const out = filterComparison(doc, { action_types: ['read'] })
    expect(get(out, 'counts', 'right')).toEqual({ filtered: 0, total: 0 })
    expect(get(out, 'metrics', 0, 'supporting_event_ids')).toEqual({
      left: ['e1'],
      right: ['s2']
    })
    expect(get(out, 'metrics', 0, 'supporting_counts')).toEqual({
      left: { filtered: 1, total: 2 },
      right: { filtered: 1, total: 1 }
    })
  })

  it('handles missing and malformed shapes without throwing', () => {
    expect(filterComparison('not a doc', {})).toEqual({
      counts: {
        left: { filtered: 0, total: 0 },
        right: { filtered: 0, total: 0 }
      },
      filters: { action_types: null, file: null, errors_only: false }
    })

    const out = filterComparison(
      {
        attempts: ['nope', { identity: { attempt_id: 'only' } }],
        metrics: [
          'row-string',
          { metric: 'm1', supporting_event_ids: 'nope' },
          { metric: 'm2', supporting_event_ids: { left: 'not-array', right: ['e1'] } }
        ]
      },
      { action_types: ['read'] }
    )
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 0, total: 0 })
    expect(get(out, 'counts', 'right')).toEqual({ filtered: 0, total: 0 })
    const metrics = out['metrics'] as Array<Record<string, unknown>>
    expect(metrics[0]).toBe('row-string')
    expect(metrics[1]['supporting_counts']).toBeUndefined()
    // Only the right side had an id list, so only it gets supporting_counts.
    expect(metrics[2]['supporting_counts']).toEqual({
      right: { filtered: 1, total: 1 }
    })
  })

  it('falls back to a JSON copy when structuredClone is unavailable', () => {
    vi.stubGlobal('structuredClone', undefined)
    const doc = makeDoc()
    const out = filterComparison(doc, { action_types: ['read'] })
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 1, total: 3 })
    expect(JSON.stringify(doc)).toBe(JSON.stringify(makeDoc()))
  })
})

describe('swapComparison', () => {
  it('swaps attempts and recomputes deltas against the new baseline', () => {
    const doc = makeDoc()
    const before = JSON.stringify(doc)
    const out = swapComparison(doc)
    const attempts = out['attempts'] as Array<Record<string, unknown>>
    expect(get(attempts[0], 'identity', 'attempt_id')).toBe('job-2')
    expect(get(attempts[1], 'identity', 'attempt_id')).toBe('run-1')

    const row = (out['metrics'] as Array<Record<string, unknown>>)[0]
    expect(row['left']).toBe(7)
    expect(row['right']).toBe(3)
    expect(row['delta']).toBe(-4)
    expect(row['delta_percent']).toBe(((3 - 7) / 7) * 100)
    expect(row['supporting_event_ids']).toEqual({ left: ['s2'], right: ['e1', 'e3'] })
    expect(row['source']).toEqual({ left: 'job', right: 'native' })
    expect(row['coverage']).toEqual({ left: 0.25, right: 0.5 })
    expect(JSON.stringify(doc)).toBe(before)
  })

  it('swaps counts and supporting counts of a filtered comparison', () => {
    const filtered = filterComparison(makeDoc(), { file: 'src/app.ts' })
    const out = swapComparison(filtered)
    expect(get(out, 'counts', 'left')).toEqual({ filtered: 1, total: 3 })
    expect(get(out, 'counts', 'right')).toEqual({ filtered: 2, total: 3 })
    expect(get(out, 'metrics', 0, 'supporting_counts')).toEqual({
      left: { filtered: 0, total: 1 },
      right: { filtered: 1, total: 2 }
    })
  })

  it('nulls the percent on a zero baseline', () => {
    const out = swapComparison({
      attempts: [],
      metrics: [{ metric: 'm', left: 5, right: 0, delta: -5, delta_percent: -100 }]
    })
    const row = (out['metrics'] as Array<Record<string, unknown>>)[0]
    expect(row['left']).toBe(0)
    expect(row['right']).toBe(5)
    expect(row['delta']).toBe(5)
    expect(row['delta_percent']).toBeNull()
  })

  it('nulls deltas for non-numeric and boolean sides', () => {
    const out = swapComparison({
      attempts: [],
      metrics: [
        { metric: 'a', left: 'x', right: 3 },
        { metric: 'b', left: true, right: 1 }
      ]
    })
    const rows = out['metrics'] as Array<Record<string, unknown>>
    expect(rows[0]['delta']).toBeNull()
    expect(rows[0]['delta_percent']).toBeNull()
    expect(rows[1]['delta']).toBeNull()
    expect(rows[1]['delta_percent']).toBeNull()
  })

  it('adds missing sides as null', () => {
    const out = swapComparison({ attempts: [], metrics: [{ metric: 'm' }] })
    const row = (out['metrics'] as Array<Record<string, unknown>>)[0]
    expect(row['left']).toBeNull()
    expect(row['right']).toBeNull()
    expect(row['delta']).toBeNull()
    expect(row['delta_percent']).toBeNull()
  })

  it('round-trips through a double swap', () => {
    const doc = makeDoc()
    expect(swapComparison(swapComparison(doc))).toEqual(doc)
  })

  it('handles malformed shapes without throwing', () => {
    expect(swapComparison('nope')).toEqual({})
    const out = swapComparison({
      attempts: 'not-an-array',
      counts: 'not-a-mapping',
      metrics: ['row-string', { metric: 'm', left: 1, right: 2 }]
    })
    expect(out['attempts']).toBe('not-an-array')
    expect(out['counts']).toBe('not-a-mapping')
    const rows = out['metrics'] as Array<Record<string, unknown>>
    expect(rows[0]).toBe('row-string')
    expect(rows[1]['delta']).toBe(-1)
  })
})

describe('shareLink', () => {
  function storedDoc(): Record<string, unknown> {
    return {
      attempts: [
        { identity: { attempt_id: 'run 1' }, source: 'native_run', events: [] },
        { identity: { attempt_id: 'job/7 x' }, source: 'updraft_job', steps: [] }
      ],
      metrics: [],
      flags: []
    }
  }

  it('builds a link carrying only the stored ids and sources', () => {
    const result = shareLink('https://app.example/compare', storedDoc())
    expect(result).toEqual({
      ok: true,
      url: 'https://app.example/compare?left_id=run+1&right_id=job%2F7+x&left_source=native_run&right_source=updraft_job',
      requires_reattachment: false,
      errors: []
    })
  })

  it('uses & when the base already carries a query', () => {
    const result = shareLink('https://app.example/compare?tab=trajectory', storedDoc())
    expect(result.ok).toBe(true)
    expect(result.url).toContain('?tab=trajectory&left_id=run+1')
  })

  it('quotes special characters like quote_plus', () => {
    const doc = storedDoc()
    const attempts = doc['attempts'] as Array<Record<string, unknown>>
    attempts[0]['identity'] = { attempt_id: "a b!c'd(e)f*g" }
    const result = shareLink('https://x.example/', doc)
    expect(result.url).toContain('left_id=a+b%21c%27d%28e%29f%2Ag')
  })

  it('keeps local attachments out of the URL and flags reattachment', () => {
    const doc = storedDoc()
    const attempts = doc['attempts'] as Array<Record<string, unknown>>
    attempts[1]['attachment'] = { name: 'trace.json', content: 'local-bytes' }
    const result = shareLink('https://app.example/compare', doc)
    expect(result.ok).toBe(true)
    expect(result.requires_reattachment).toBe(true)
    expect(result.url).not.toContain('trace.json')
    expect(result.url).not.toContain('local-bytes')

    // An empty attachment object is falsy, like Python.
    attempts[1]['attachment'] = {}
    expect(shareLink('https://app.example/compare', doc).requires_reattachment).toBe(false)
  })

  it('refuses restricted sides without leaking identity', () => {
    const variants: Array<Record<string, unknown>> = [
      { accessible: false },
      { accessible: ' Restricted ' },
      { restricted: true }
    ]
    for (const marker of variants) {
      const doc = storedDoc()
      const attempts = doc['attempts'] as Array<Record<string, unknown>>
      Object.assign(attempts[0], marker)
      const result = shareLink('https://app.example/compare', doc)
      expect(result.ok).toBe(false)
      expect(result.url).toBeNull()
      expect(result.errors).toEqual([
        {
          code: 'trajectory_restricted',
          message: 'The left attempt is not available to you'
        }
      ])
      expect(result.errors[0].message).not.toContain('run 1')
    }

    // The right side names the right side.
    const doc = storedDoc()
    const attempts = doc['attempts'] as Array<Record<string, unknown>>
    attempts[1]['accessible'] = false
    const result = shareLink('https://app.example/compare', doc)
    expect(result.errors[0].message).toBe('The right attempt is not available to you')

    // Any other accessible string is not a restriction.
    const open = storedDoc()
    ;((open['attempts'] as Array<Record<string, unknown>>)[0]['accessible'] = 'yes')
    expect(shareLink('https://app.example/compare', open).ok).toBe(true)
  })

  it('requires a stored id and source per side', () => {
    const noId = shareLink('https://x.example/', {
      attempts: [{ source: 'native_run' }, { identity: { attempt_id: 'r' }, source: 's' }]
    })
    expect(noId.ok).toBe(false)
    expect(noId.errors).toEqual([
      { code: 'trajectory_id_required', message: 'The left attempt needs a stored id to link to' }
    ])

    const blankId = shareLink('https://x.example/', {
      attempts: [
        { identity: { attempt_id: '' }, source: 'native_run' },
        { identity: { attempt_id: 'r' }, source: 's' }
      ]
    })
    expect(blankId.errors[0].code).toBe('trajectory_id_required')

    const noSource = shareLink('https://x.example/', {
      attempts: [{ identity: { attempt_id: 'l' } }, { identity: { attempt_id: 'r' }, source: 's' }]
    })
    expect(noSource.errors).toEqual([
      {
        code: 'trajectory_source_required',
        message: 'The left attempt needs a stored source to link to'
      }
    ])

    // A zero id is still a stored id (str(0) != "").
    const zeroId = shareLink('https://x.example/', {
      attempts: [{ id: 0, source: 's' }, { identity: { attempt_id: 'r' }, source: 's' }]
    })
    expect(zeroId.ok).toBe(true)
    expect(zeroId.url).toContain('left_id=0')
  })

  it('falls back to attempt-level and top-level fields', () => {
    const attemptLevel = shareLink('https://x.example/', {
      attempts: [
        { attempt_id: 'a1', source: 's1' },
        { id: 'a2', source: 's2' }
      ]
    })
    expect(attemptLevel.ok).toBe(true)
    expect(attemptLevel.url).toContain('left_id=a1')
    expect(attemptLevel.url).toContain('right_id=a2')

    const viaIdentityFallback = shareLink('https://x.example/', {
      attempts: [
        { identity: { attempt_id: null }, attempt_id: 'a3', source: 's' },
        { identity: { attempt_id: 'r' }, source: 's' }
      ]
    })
    expect(viaIdentityFallback.url).toContain('left_id=a3')

    const topLevel = shareLink('https://x.example/', {
      left_id: 'L',
      right_id: 'R',
      left_source: 'ls',
      right_source: 'rs',
      attempts: []
    })
    expect(topLevel.ok).toBe(true)
    expect(topLevel.url).toBe(
      'https://x.example/?left_id=L&right_id=R&left_source=ls&right_source=rs'
    )
  })

  it('reports every failing side', () => {
    const result = shareLink('https://x.example/', 'not-a-doc')
    expect(result.ok).toBe(false)
    expect(result.url).toBeNull()
    expect(result.errors.map(error => error.code)).toEqual([
      'trajectory_id_required',
      'trajectory_id_required'
    ])
  })
})

describe('exportJson', () => {
  it('drops payload keys and masks secrets recursively', () => {
    const doc = {
      input: { secret: 1 },
      OUTPUT: 'x',
      arguments: [1],
      Args: 2,
      raw: 'r',
      api_key: 'k',
      Api_Key: 'k2',
      PASSWORD: 'p',
      nested: { token: 't', list: [{ authorization: 'a' }, 'keep'] },
      message: 'authorization: Bearer xyz and bearer abc',
      note: 'api_key=zzz password: hunter2 sk-abcdef sk-abc',
      plain: 'hello'
    }
    expect(JSON.parse(exportJson(doc))).toEqual({
      api_key: '[redacted]',
      Api_Key: '[redacted]',
      PASSWORD: '[redacted]',
      nested: { token: '[redacted]', list: [{ authorization: '[redacted]' }, 'keep'] },
      message: '[redacted] and [redacted]',
      note: '[redacted] [redacted] [redacted] sk-abc',
      plain: 'hello'
    })
  })

  it('is deterministic with sorted keys and Python separators', () => {
    expect(exportJson({ b: 1, a: 2 })).toBe('{"a": 2, "b": 1}')
    expect(exportJson({ z: { b: 1, a: 2 }, y: [3, 1] })).toBe(
      '{"y": [3, 1], "z": {"a": 2, "b": 1}}'
    )
    expect(exportJson([{ b: 1, a: 2 }])).toBe('[{"a": 2, "b": 1}]')
  })

  it('round-trips and spells null and undefined as null', () => {
    expect(exportJson(null)).toBe('null')
    expect(exportJson({ a: undefined })).toBe('{"a": null}')
    const doc = makeDoc()
    expect(JSON.parse(exportJson(doc))).toEqual(doc)
  })

  it('handles non-JSON values without throwing', () => {
    expect(exportJson({ fn: () => 1 })).toContain('"fn":')
  })

  it('does not mutate the input', () => {
    const doc = { input: 'x', nested: { password: 'p' } }
    const before = JSON.stringify(doc)
    exportJson(doc)
    expect(JSON.stringify(doc)).toBe(before)
  })
})

describe('exportHtml', () => {
  it('renders a standalone offline document with untrusted text escaped', () => {
    const doc = {
      attempts: [
        {
          identity: { attempt_id: '<img src="http://evil/x">', task_id: 'task-1' },
          source: 'native_run',
          events: [{ id: 'e1', type: 'read', path: 'a.ts', status: 'ok' }]
        },
        { identity: { attempt_id: 'job-2' }, source: 'updraft_job', steps: [] }
      ],
      metrics: [
        { metric: 'm<script>', left: null, right: 2, delta: null, delta_percent: null }
      ],
      flags: [
        {
          code: 'c',
          severity: 's',
          message: 'visit https://evil.example/x src=y <script>alert(1)</script>'
        },
        'plain & simple'
      ]
    }
    const html = exportHtml(doc)
    expect(html.startsWith('<!DOCTYPE html>')).toBe(true)
    expect(html).not.toMatch(/https?:\/\//i)
    expect(html).not.toContain('<script')
    expect(html).not.toMatch(/src=/i)
    expect(html).not.toContain('<link')
    expect(html).not.toContain('@import')
    expect(html).toContain('&#58;//')
    expect(html).toContain('&#61;')
    expect(html).toContain('&lt;script&gt;')
    expect(html).toContain('plain &amp; simple')
    // Data still renders.
    expect(html).toContain('task-1')
    expect(html).toContain('Left attempt')
    expect(html).toContain('Right attempt')
    expect(html).toContain('<h3>Events</h3>')
    expect(html).toContain('<h3>Steps</h3>')
    expect(html).toContain('No events recorded.')
    expect(html).toContain('unavailable')
  })

  it('shows filtered counts beside full totals when present', () => {
    const filtered = filterComparison(makeDoc(), { file: 'src/app.ts' })
    const html = exportHtml(filtered)
    expect(html).toContain('Showing 2 of 3 events after filtering.')
    expect(html).toContain('Showing 1 of 3 events after filtering.')
  })

  it('renders the empty states', () => {
    for (const doc of [{}, 'not a doc']) {
      const html = exportHtml(doc)
      expect(html).toContain('No flags.')
      expect(html).toContain('No metrics.')
      expect(html).toContain('No events recorded.')
    }
  })

  it('renders non-record events and metric rows as single cells', () => {
    const html = exportHtml({
      attempts: [
        {
          identity: { attempt_id: 'run-1' },
          events: [
            'string-event',
            { id: 'e2', type: 'read', file: 'b.ts' },
            { id: 'e3', type: 'read', path: '', file: 'c.ts' }
          ]
        }
      ],
      metrics: ['string-row', { metric: 'm', left: 1, right: 2 }]
    })
    expect(html).toContain('string-event')
    expect(html).toContain('string-row')
    expect(html).toContain('b.ts')
    expect(html).toContain('c.ts')
  })

  it('renders identity, outcome and attempt fields', () => {
    const html = exportHtml({
      attempts: [
        {
          identity: { attempt_id: 'run-1', task_id: 'task-1' },
          source: 'native_run',
          evidence_level: 'step_summary',
          starting_revision: 'abc123',
          outcome: { status: 'finished', outcome_class: 'success' },
          events: []
        },
        {}
      ],
      metrics: [{ metric: 'tests', unit: 'count', left: 1, right: 2, delta: 1, delta_percent: 50 }]
    })
    expect(html).toContain('outcome.status')
    expect(html).toContain('finished')
    expect(html).toContain('evidence_level')
    expect(html).toContain('abc123')
    expect(html).toContain('tests (count)')
  })

  it('renders boolean and structured metric cells as display text', () => {
    const html = exportHtml({
      attempts: [],
      metrics: [
        { metric: 'm', left: true, right: { a: 1 }, delta: [1, 2], delta_percent: 'x' }
      ]
    })
    expect(html).toContain('<td>true</td>')
    expect(html).toContain('{&quot;a&quot;: 1}')
    expect(html).toContain('[1, 2]')
  })

  it('does not mutate the input', () => {
    const doc = makeDoc()
    const before = JSON.stringify(doc)
    exportHtml(doc)
    expect(JSON.stringify(doc)).toBe(before)
  })
})

describe('comparisonCounts', () => {
  it('validates the counts shape', () => {
    expect(comparisonCounts(null)).toBeNull()
    expect(comparisonCounts('x')).toBeNull()
    expect(comparisonCounts({})).toBeNull()
    expect(comparisonCounts({ counts: 'x' })).toBeNull()
    expect(comparisonCounts({ counts: { left: { filtered: 1, total: 2 } } })).toBeNull()
    expect(
      comparisonCounts({
        counts: {
          left: { filtered: '1', total: 2 },
          right: { filtered: 1, total: 2 }
        }
      })
    ).toBeNull()
    expect(
      comparisonCounts({
        counts: { left: { filtered: 1, total: 2 }, right: { filtered: 3, total: 4 } }
      })
    ).toEqual({ left: { filtered: 1, total: 2 }, right: { filtered: 3, total: 4 } })
  })

  it('reads the counts a filtered comparison carries', () => {
    expect(comparisonCounts(filterComparison(makeDoc(), {}))).toEqual({
      left: { filtered: 3, total: 3 },
      right: { filtered: 3, total: 3 }
    })
  })
})

describe('downloadTextFile', () => {
  it('does nothing without a document', () => {
    vi.stubGlobal('document', undefined)
    expect(() => downloadTextFile('a.txt', 'x')).not.toThrow()
  })

  it('does nothing when createObjectURL is unavailable', () => {
    const descriptor = Object.getOwnPropertyDescriptor(URL, 'createObjectURL')
    Reflect.deleteProperty(URL, 'createObjectURL')
    try {
      const createSpy = vi.spyOn(document, 'createElement')
      expect(() => downloadTextFile('a.txt', 'x')).not.toThrow()
      expect(createSpy).not.toHaveBeenCalled()
    } finally {
      if (descriptor) Object.defineProperty(URL, 'createObjectURL', descriptor)
    }
  })

  it('downloads via a temporary object-URL anchor', () => {
    const createMock = vi.fn<(blob: Blob) => string>().mockReturnValue('blob:mock-url')
    const revokeMock = vi.fn<(url: string) => void>()
    Object.defineProperty(URL, 'createObjectURL', {
      value: createMock,
      configurable: true,
      writable: true
    })
    Object.defineProperty(URL, 'revokeObjectURL', {
      value: revokeMock,
      configurable: true,
      writable: true
    })
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => undefined)
    try {
      downloadTextFile('trajectory-comparison.json', '{"a":1}', 'application/json')
      expect(createMock).toHaveBeenCalledTimes(1)
      const blob = createMock.mock.calls[0][0]
      expect(blob).toBeInstanceOf(Blob)
      expect(blob.type).toBe('application/json;charset=utf-8')
      expect(blob.size).toBe(7)
      expect(clickSpy).toHaveBeenCalledTimes(1)
      expect(revokeMock).toHaveBeenCalledWith('blob:mock-url')
      expect(document.body.querySelector('a')).toBeNull()
    } finally {
      Reflect.deleteProperty(URL, 'createObjectURL')
      Reflect.deleteProperty(URL, 'revokeObjectURL')
    }
  })

  it('defaults to text/plain', () => {
    const createMock = vi.fn<(blob: Blob) => string>().mockReturnValue('blob:mock-url')
    Object.defineProperty(URL, 'createObjectURL', {
      value: createMock,
      configurable: true,
      writable: true
    })
    Object.defineProperty(URL, 'revokeObjectURL', {
      value: vi.fn<(url: string) => void>(),
      configurable: true,
      writable: true
    })
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
    try {
      downloadTextFile('a.txt', 'hello')
      expect(createMock.mock.calls[0][0].type).toBe('text/plain;charset=utf-8')
    } finally {
      Reflect.deleteProperty(URL, 'createObjectURL')
      Reflect.deleteProperty(URL, 'revokeObjectURL')
    }
  })
})
