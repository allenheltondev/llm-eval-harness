/** How a comparison of two attempts reads: what is missing says so, and nothing is over-claimed. */

import { describe, expect, it } from 'vitest'
import type { Attempt, AttemptComparison } from '../../api'
import {
  gaps,
  identityRows,
  outcomeDetail,
  ranBy,
  stepUsage,
  time,
  usageRows,
  verdict
} from '../attemptView'
import { comparison, mixed, native, step, updraft } from './attemptFixture'

/** A pair with these outcomes, at the level of conclusion they support. */
function ended(
  level: AttemptComparison['paired_conclusion']['level'],
  ...classes: Attempt['outcome']['outcome_class'][]
): AttemptComparison {
  const [left, right] = classes.map(outcome_class =>
    native({ outcome: { ...native().outcome, outcome_class } })
  )
  return comparison({
    attempts: [left, right],
    paired_conclusion: { level, allowed: level !== 'none', reasons: [] }
  })
}

describe('verdict', () => {
  it.each([
    ['success', 'success', 'Both succeeded.'],
    ['failure', 'failure', 'Both failed.'],
    ['success', 'failure', 'The left attempt succeeded and the right one failed.'],
    ['failure', 'success', 'The left attempt failed and the right one succeeded.']
  ] as const)('says how a %s and a %s ended', (left, right, sentence) => {
    expect(verdict(ended('outcome_only', left, right)).text).toContain(sentence)
    expect(verdict(ended('detailed', left, right)).text).toContain(sentence)
  })

  it('compares in detail only as far as one pair goes', () => {
    const { tone, title, text } = verdict(ended('detailed', 'success', 'success'))
    expect(tone).toBe('success')
    expect(title).toBe('These attempts compare in detail')
    expect(text).toContain('not between their arms')
  })

  it('compares outcomes and nothing else where the evidence stops there', () => {
    const { tone, title, text } = verdict(ended('outcome_only', 'success', 'success'))
    expect(tone).toBe('info')
    expect(title).toBe('Only how these attempts ended compares')
    expect(text).toContain('not as a comparison')
  })

  it('says nothing of who did better when a conclusion is refused', () => {
    const { tone, title, text } = verdict(ended('none', 'success', 'failure'))
    expect(tone).toBe('error')
    expect(title).toBe('No conclusion can be drawn from this pair')
    expect(text).not.toMatch(/succeeded|failed/)
  })
})

describe('outcomeDetail', () => {
  it.each([
    // The label has said it already.
    ['success', 'succeeded', true, 'verification passed'],
    ['failure', 'failed', false, 'verification failed'],
    ['failure', 'error', null, ''],
    // What the label leaves out, or what was recorded instead of it.
    ['failure', 'timed_out', null, 'recorded as timed_out'],
    ['unresolved', 'succeeded', true, 'recorded as succeeded, verification passed'],
    ['not_attributable', 'throttled', null, 'recorded as throttled'],
    ['unresolved', null, null, '']
  ] as const)('of a %s recorded as %s', (outcome_class, outcome, verification_passed, detail) => {
    const { status } = native().outcome
    const attempt = native({ outcome: { status, outcome, verification_passed, outcome_class } })
    const unrecorded = { ...attempt, outcome: { ...attempt.outcome, status: null } }
    expect(outcomeDetail(outcome === null ? unrecorded : attempt)).toBe(detail)
  })
})

describe('identityRows', () => {
  const read = (attempts: [Attempt, Attempt]) =>
    Object.fromEntries(identityRows(attempts).map(row => [row.label, row.values]))

  it('always gives the case (or task), arm and trial, recorded or not', () => {
    const [left, right] = comparison().attempts
    expect(read([left, right])).toEqual({
      Case: ['refund-1', 'refund-1'],
      Arm: ['model-a', 'model-b'],
      Trial: [null, null]
    })
  })

  it('adds what a benchmark job has as soon as one side is one', () => {
    expect(read([native(), updraft()])).toEqual({
      Task: ['refund-1', 'auth-fix'],
      Arm: ['model-a', 'flash'],
      Trial: [null, '1'],
      'Starting revision': [null, 'aaaaaaa'],
      Benchmark: [null, 'bench-1'],
      Issue: [null, 'acme/app#12'],
      'Kind of job': [null, 'implement'],
      'Credited to': [null, 'Step 1, implement: builder · model-a · high effort']
    })
    const revision = identityRows([native(), updraft()])[3]
    expect(revision.titles).toEqual([null, 'a'.repeat(40)])
  })

  it('credits nobody a job did not name', () => {
    const job = updraft()
    const anonymous = updraft({
      identity: { ...job.identity, issue: null },
      credited_step: { ...job.credited_step!, agent: null, model: null, effort: null }
    })
    const rows = read([anonymous, updraft({ credited_step: null })])
    expect(rows['Credited to']).toEqual(['Step 1, implement', null])
    expect(rows.Issue).toEqual(['acme/app', 'acme/app#12'])
  })
})

describe('usageRows', () => {
  it('works out differences for a pair that supports them', () => {
    expect(usageRows(comparison())).toEqual([
      { label: 'Cost', values: ['$0.0100', '$0.0120'], difference: '+$0.0020' },
      { label: 'Input tokens', values: ['1,000', '800'], difference: '−200' },
      { label: 'Output tokens', values: ['200', '200'], difference: 'Same' },
      { label: 'Model latency', values: ['900 ms', '2.4 s'], difference: '+1.5 s' }
    ])
  })

  it('works out none for any other pair, and keeps a run’s time apart from a job’s', () => {
    const rows = usageRows(mixed())
    expect(rows.every(row => !('difference' in row))).toBe(true)
    const times = rows.filter(row => /latency|time/.test(row.label))
    expect(times.map(row => [row.label, row.values])).toEqual([
      ['Model latency', ['900 ms', null]],
      ['Job time', [null, '3m 5s']]
    ])
  })

  it('never turns an unreported cost into zero, nor a zero into nothing', () => {
    const unpriced = comparison({
      attempts: [native({ usage: { cost_usd: null, input_tokens: 5 } }), native({ usage: null })]
    })
    expect(usageRows(unpriced)).toEqual([
      { label: 'Cost', values: [null, null], difference: null },
      { label: 'Input tokens', values: ['5', null], difference: null }
    ])
    const free = comparison({
      attempts: [native({ usage: { cost_usd: 0 } }), native({ usage: { cost_usd: 0 } })]
    })
    expect(usageRows(free)[0]).toMatchObject({ values: ['$0.0000', '$0.0000'], difference: 'Same' })
  })
})

describe('steps', () => {
  it('names what a step did not record, once each and only what it could have', () => {
    expect(gaps([])).toBeNull()
    expect(gaps(['source_id', 'output', 'duration_ms'])).toBe('id, output, time')
    // A cost goes with its usage, and a builder has no review to be missing.
    expect(gaps(['usage', 'cost_usd', 'review'], step())).toBe('usage')
    expect(gaps(['cost_usd', 'model_source'], step())).toBe('cost, model source')
    expect(gaps(['review', 'verification_passed'], step({ kind: 'review' }))).toBe(
      'review, verification'
    )
    expect(gaps(['review'], step())).toBeNull()
  })

  it('says who ran a step and what it used, of what is known', () => {
    expect(ranBy(step())).toBe('builder · model-a · high effort')
    expect(ranBy({ agent: null, model: 'model-a', effort: null })).toBe('model-a')
    expect(ranBy({ agent: null, model: null, effort: null })).toBe('')
    expect(stepUsage(step().usage)).toBe('$1.20 · 1,000 in · 200 out · 3m 5s')
    expect(stepUsage({ cost_usd: null, output_tokens: 7 })).toBe('7 out')
    expect(stepUsage({ cost_usd: null })).toBeNull()
    expect(stepUsage(null)).toBeNull()
  })

  it('reads a time at the scale of a call or of a job', () => {
    expect([0, 850, 12_440, 59_940, 60_000, 185_000].map(time)).toEqual([
      '0 ms',
      '850 ms',
      '12.4 s',
      '59.9 s',
      '1m 0s',
      '3m 5s'
    ])
  })
})
