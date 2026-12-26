import { describe, expect, it } from 'vitest'
import { exampleTrace, validateTraceText } from '../trajectoryTrace'

const ok = (o: object) => JSON.stringify({ format: 'nimbus.trajectory-trace', version: 1, ...o })

describe('validateTraceText', () => {
  it('accepts the example', () => {
    const r = validateTraceText(JSON.stringify(exampleTrace()))
    expect(r.ok).toBe(true)
  })

  it('rejects invalid files', () => {
    const code = (t: string) =>
      (validateTraceText(t) as { errors: { code: string }[] }).errors[0].code
    expect(code('{')).toBe('malformed_json')
    expect(code(JSON.stringify({ format: 'x' }))).toBe('unsupported_format')
    expect(code(ok({ version: 2, events: [] }).replace('"version":1', '"version":3'))).toBe(
      'unsupported_version'
    )
    expect(code(ok({ events: [] }))).toBe('malformed_event')
    expect(code(ok({ events: [{ type: 'a', duration_ms: -2 }] }))).toBe('malformed_event')
    expect(code(ok({ events: [{ type: 'a', timestamp: 'nope' }] }))).toBe('malformed_event')
    expect(
      code(
        ok({
          events: [
            { id: '1', type: 'a' },
            { id: '1', type: 'b' }
          ]
        })
      )
    ).toBe('malformed_event')
    expect(code('x'.repeat(1048577))).toBe('oversized')
  })

  it('rejects identity mismatch and warns when unverifiable', () => {
    const attempt = {
      identity: { attempt_id: 'prod#job-1', task_id: 'c1', trial: 1 },
      starting_revision: null
    } as never
    const bad = validateTraceText(
      ok({ attempt: { job_id: 'other' }, events: [{ type: 'a' }] }),
      attempt
    )
    expect(bad.ok).toBe(false)
    const warn = validateTraceText(
      ok({ attempt: { revision: 'abc' }, events: [{ type: 'a' }] }),
      attempt
    )
    expect(warn.ok && warn.warnings[0].code).toBe('unverifiable_identifier')
  })

  it('keeps only display fields and redacts secrets', () => {
    const r = validateTraceText(
      ok({
        events: [{ type: 'run', command: 'rm', output: 'x', summary: 'token=abc Bearer qwe sk-zz' }]
      })
    )
    expect(r.ok && r.attachment.trace.events[0]).toEqual({
      type: 'run',
      summary: '[redacted] [redacted] [redacted]'
    })
  })
})
