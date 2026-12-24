import { describe, expect, it } from 'vitest'
import { exampleTrace, validateTrace } from '../trajectoryTrace'

const ok = (t: unknown, attempt = {}) => validateTrace(JSON.stringify(t), { attempt })
const codes = (r: { errors: { code: string }[] }) => r.errors.map(e => e.code)

describe('validateTrace', () => {
  it('accepts the example and warns about unverifiable identifiers', () => {
    const r = ok(exampleTrace())
    expect(r.ok).toBe(true)
    expect(r.event_count).toBe(3)
    expect(r.warnings.every(w => w.code === 'unverifiable_identifier')).toBe(true)
  })

  it('rejects mismatched identity', () => {
    const r = ok(exampleTrace(), { job_id: 'other' })
    expect(r.ok).toBe(false)
    expect(r.trace).toBeNull()
    expect(codes(r)).toEqual(['identity_mismatch'])
  })

  it('rejects malformed, oversized and unsupported input', () => {
    expect(codes(validateTrace('{nope'))).toEqual(['malformed_json'])
    expect(codes(validateTrace('x'.repeat(10), { maxBytes: 5 }))).toEqual(['oversized'])
    expect(codes(ok({ ...exampleTrace(), format: 'x' }))).toEqual(['unsupported_format'])
    expect(codes(ok({ ...exampleTrace(), version: 2 }))).toEqual(['unsupported_version'])
    const many = { ...exampleTrace(), events: [{ type: 'a' }, { type: 'b' }, { type: 'c' }] }
    expect(codes(validateTrace(JSON.stringify(many), { maxEvents: 2 }))).toEqual(['too_many_events'])
    for (const events of [[], [{ summary: 'x' }], [{ type: 'a', duration_ms: -1 }], [{ type: 'a', timestamp: 'nope' }], [{ id: '1', type: 'a' }, { id: '1', type: 'b' }]]) {
      expect(codes(ok({ ...exampleTrace(), events }))).toEqual(['malformed_event'])
    }
  })

  it('drops raw fields and redacts secrets', () => {
    const r = ok({
      ...exampleTrace(),
      events: [{ type: 'run', command: 'x', output: 'y', summary: 'password=hunter2 sk-abcdef123' }]
    })
    expect(r.trace?.events[0]).toEqual({ type: 'run', summary: '[redacted] [redacted]' })
  })
})
