/** How two compared attempts read: words and rows, adding nothing to the server's decision. */

import { describe, expect, it } from 'vitest'
import {
  elapsed,
  facts,
  findings,
  missingText,
  outcomeView,
  stepResult,
  usageText,
  verdict,
  whoRan
} from '../attempts'
import { agentStep, comparison, nativeRun, refused, updraftJob } from './attemptFixtures'

const pair = () => [updraftJob('a'), updraftJob('b', { identity: { arm: 'nano' } })] as const

describe('verdict', () => {
  it('says how far the pair compares, and that one pair ranks nothing', () => {
    const outcomes = verdict(comparison([...pair()]))
    expect(outcomes.tone).toBe('info')
    expect(outcomes.title).toBe('Only the outcomes compare')
    expect(outcomes.text).toContain('does not rank the two arms')

    const detailed = verdict(
      comparison([nativeRun('a'), nativeRun('b', { identity: { arm: 'model-b' } })], {
        paired_conclusion: { level: 'detailed', allowed: true, reasons: [] }
      })
    )
    expect(detailed.tone).toBe('success')
    expect(detailed.text).toContain('recorded every tool call')

    expect(verdict(refused([...pair()], [])).tone).toBe('error')
  })

  it('says of two attempts by one arm that they compare it with nothing', () => {
    const trials = comparison([updraftJob('a'), updraftJob('b', { identity: { trial: 2 } })])
    expect(verdict(trials).text).toContain('Both are attempts by flash')
    expect(verdict(trials).text).not.toContain('rank the two arms')

    // Two unnamed arms are not known to be one.
    const unnamed = comparison([
      updraftJob('a', { identity: { arm: null } }),
      updraftJob('b', { identity: { arm: null } })
    ])
    expect(verdict(unnamed).text).toContain('does not rank the two arms')
  })
})

describe('findings', () => {
  it('lists each flag once, and any reason no flag gave', () => {
    const flag = { code: 'different_task', severity: 'error', message: 'Different tasks.' }
    expect(findings(refused([...pair()], [flag]))).toEqual([flag])
    expect(
      findings(
        comparison([...pair()], {
          flags: [flag],
          paired_conclusion: {
            level: 'none',
            allowed: false,
            reasons: ['Different tasks.', 'New.']
          }
        })
      )
    ).toEqual([flag, { severity: 'error', message: 'New.' }])
  })
})

describe('facts', () => {
  const values = (attempts: Parameters<typeof facts>[0]) =>
    Object.fromEntries(facts(attempts).map(fact => [fact.label, fact.values]))

  it('identifies and measures each side of a pair of jobs', () => {
    expect(
      values([updraftJob('a'), updraftJob('b', { identity: { arm: 'nano', trial: 2 } })])
    ).toEqual({
      Task: ['t-1', 't-1'],
      Arm: ['flash', 'nano'],
      Trial: ['1', '2'],
      'Starting revision': ['b'.repeat(40), 'b'.repeat(40)],
      Evidence: ['A summary of each step', 'A summary of each step'],
      Benchmark: ['pilot', 'pilot'],
      Issue: ['acme/app#12', 'acme/app#12'],
      'Job kind': ['implement', 'implement'],
      'Task fingerprint': [`${'d'.repeat(16)} (issue)`, `${'d'.repeat(16)} (issue)`],
      'Credited step': Array(2).fill('#1 implement · builder · model-a @ high'),
      Tokens: ['1,300 in / 250 out', '1,300 in / 250 out'],
      'Est. cost': ['$1.50', '$1.50'],
      Time: ['13m 32s', '13m 32s']
    })
  })

  it('keeps the rows a comparison turns on, and drops others neither side recorded', () => {
    const bare = nativeRun('a', {
      evidence_level: 'identity_only',
      identity: { task_id: null },
      task_fingerprint: null,
      usage: null
    })
    expect(values([bare, bare])).toEqual({
      Task: [null, null],
      Arm: ['model-a', 'model-a'],
      Trial: [null, null],
      'Starting revision': [null, null],
      Evidence: ['No steps or totals', 'No steps or totals']
    })
  })

  it('shows what only one side recorded, and the other as missing', () => {
    const shown = values([nativeRun('a'), updraftJob('b')])
    expect(shown.Trial).toEqual([null, '1'])
    expect(shown.Benchmark).toEqual([null, 'pilot'])
    expect(shown['Credited step'][0]).toBeNull()
    expect(shown.Time).toEqual(['4.2 s', '13m 32s'])
  })

  it('names a repository without an issue, and a credited step without a model', () => {
    const job = updraftJob('a', {
      identity: { issue: null },
      credited_step: {
        index: 2,
        source_id: null,
        kind: null,
        agent: null,
        model: null,
        effort: null
      }
    })
    const shown = values([job, job])
    expect(shown.Issue[0]).toBe('acme/app')
    expect(shown['Credited step'][0]).toBe('#3 step')
  })

  it('reports an unpriced attempt as missing its cost, never as free', () => {
    const unpriced = updraftJob('a', { usage: { input_tokens: 5, cost_usd: null } })
    const shown = values([unpriced, updraftJob('b', { usage: { cost_usd: 0 } })])
    expect(shown['Est. cost']).toEqual([null, '$0.0000'])
    expect(shown.Tokens).toEqual(['5 in / ? out', null])
  })

  it('shows an evidence level it does not know as the server named it', () => {
    const level = 'screenshots' as never
    expect(values([nativeRun('a', { evidence_level: level }), nativeRun('b')]).Evidence[0]).toBe(
      'screenshots'
    )
  })
})

describe('an outcome', () => {
  it('reads as one of three, beside what was reported', () => {
    expect(outcomeView(updraftJob('a').outcome)).toEqual({
      tone: 'success',
      label: 'Succeeded',
      reported: 'finished · succeeded · checks passed'
    })
    expect(
      outcomeView({
        status: 'error',
        outcome: null,
        verification_passed: false,
        outcome_class: 'failure'
      })
    ).toEqual({ tone: 'error', label: 'Failed', reported: 'error · checks failed' })
    expect(
      outcomeView({
        status: null,
        outcome: null,
        verification_passed: null,
        outcome_class: 'unresolved'
      })
    ).toEqual({ tone: 'warning', label: 'Not known', reported: '' })
  })
})

describe('a step', () => {
  it('says who ran it, how it went and what it used, of what it reported', () => {
    expect(whoRan(agentStep())).toBe('builder · model-a @ high')
    expect(whoRan({ agent: null, model: 'model-a', effort: null })).toBe('model-a')
    // An effort says nothing without the model it was for.
    expect(whoRan({ agent: 'builder', model: null, effort: 'high' })).toBe('builder')

    expect(stepResult(agentStep())).toBe('succeeded · checks passed · opened')
    expect(stepResult(agentStep({ outcome: null, review: { verdict: 'ready-to-merge' } }))).toBe(
      'checks passed · opened · verdict: ready-to-merge'
    )

    expect(usageText({ output_tokens: 7, duration_ms: 1500, cost_usd: 0.5 })).toBe(
      '? in / 7 out · $0.5000 · 1.5 s'
    )
    expect(usageText(null)).toBe('')
  })

  it('names what it did not record, in words', () => {
    expect(missingText([])).toBeNull()
    expect(missingText(['model', 'cost_usd', 'some_new_field'])).toBe(
      'Not recorded: model, cost, some new field'
    )
  })
})

it('reads a time as a tool call or a job takes', () => {
  expect([45, 999.6, 2412, 59_700, 60_000, 812_400].map(elapsed)).toEqual([
    '45 ms',
    '1.0 s',
    '2.4 s',
    '1m 0s',
    '1m 0s',
    '13m 32s'
  ])
})
