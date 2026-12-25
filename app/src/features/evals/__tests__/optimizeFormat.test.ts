/** How a selection reads: an error is never called a failure, nor an undecided case a pair. */

import { describe, expect, it } from 'vitest'
import type {
  CaseOutcome,
  HistoryCase,
  HistoryExclusion,
  PairedArms,
  PairedCase
} from '../../../api'
import {
  formatTs,
  groupExclusions,
  outcomeBadge,
  pairSummary,
  pairVerdict,
  plural,
  repeatScores
} from '../optimizeFormat'

function result(outcome: CaseOutcome, overrides: Partial<HistoryCase> = {}) {
  return {
    evaluation_id: 'e',
    id: 'c',
    outcome,
    status: outcome === 'missing' ? null : outcome,
    score: null,
    scores: [],
    repeats: [],
    run_ids: [],
    ...overrides
  }
}

function pair(reference: CaseOutcome, candidate: CaseOutcome): PairedCase {
  const decided = (outcome: CaseOutcome) => outcome === 'passed' || outcome === 'failed'
  return {
    id: `${reference}-${candidate}`,
    reference: [result(reference)],
    candidate: [result(candidate)],
    paired: decided(reference) && decided(candidate)
  }
}

function paired(cases: PairedCase[], evaluations: [number, number] = [1, 1]): PairedArms {
  const ids = (count: number) => Array.from({ length: count }, (_, index) => `e${index}`)
  return {
    reference_arm: 'primary',
    candidate_arm: 'fallback',
    reference_evaluations: ids(evaluations[0]),
    candidate_evaluations: ids(evaluations[1]),
    cases,
    paired_cases: cases.filter(entry => entry.paired).length
  }
}

describe('formatTs and plural', () => {
  it('shows a time as the reader keeps it, and anything else as it came', () => {
    const ts = '2026-08-01T12:00:00+00:00'
    expect(formatTs(ts)).toBe(new Date(ts).toLocaleString())
    expect(formatTs('last tuesday')).toBe('last tuesday')
  })

  it('counts one thing and several', () => {
    expect([0, 1, 2].map(count => plural(count, 'case'))).toEqual(['0 cases', '1 case', '2 cases'])
  })
})

describe('groupExclusions', () => {
  const exclusion = (reason: string): HistoryExclusion => ({
    evaluation_id: reason,
    reason,
    message: ''
  })

  it('puts the reasons about the suite itself first, each with what it means', () => {
    const groups = groupExclusions(
      [
        'not_suite',
        'restricted',
        'different_suite',
        'outside_window',
        'malformed',
        'incomplete',
        'incompatible_threshold',
        'incompatible_rubric',
        'incompatible_case_definition',
        'not_suite'
      ].map(exclusion)
    )

    expect(groups.map(({ label, exclusions }) => `${label} ${exclusions.length}`)).toEqual([
      'Different cases 1',
      'Judged differently 1',
      'Different pass threshold 1',
      'Not finished 1',
      'Cannot be read 1',
      'Outside the window 1',
      'Restricted 1',
      'Other suites 1',
      'Not suites 2'
    ])
    expect(groups.every(({ meaning }) => meaning !== '')).toBe(true)
  })

  it('leaves out reasons nothing was excluded for', () => {
    expect(groupExclusions([])).toEqual([])
  })

  it('shows a reason it does not know as it came', () => {
    const groups = groupExclusions(['a_new_reason', 'incomplete', 'a_new_reason'].map(exclusion))

    expect(groups.map(({ label, exclusions }) => [label, exclusions.length])).toEqual([
      ['Not finished', 1],
      ['a_new_reason', 2]
    ])
    expect(groups[1].meaning).toBe('')
  })
})

describe('outcomeBadge', () => {
  it('tells a failure, an error, an unjudged answer and a missing result apart', () => {
    expect(outcomeBadge(result('passed'))).toEqual({ label: 'Pass', tone: 'success' })
    expect(outcomeBadge(result('failed'))).toEqual({ label: 'Fail', tone: 'error' })
    expect(outcomeBadge(result('error'))).toEqual({ label: 'Error', tone: 'warning' })
    expect(outcomeBadge(result('error', { status: 'judge_error' }))).toEqual({
      label: 'Not judged',
      tone: 'warning'
    })
    expect(outcomeBadge(result('missing'))).toEqual({ label: 'No result', tone: 'neutral' })
  })
})

describe('repeatScores', () => {
  it('lists every repeat, a dash for one never judged', () => {
    expect(repeatScores(result('error', { scores: [1, null, 0.456] }))).toBe('1.00 · — · 0.46')
    expect(repeatScores(result('missing'))).toBe('')
  })
})

describe('pairVerdict', () => {
  it.each([
    ['passed', 'passed', 'same', 'Both pass'],
    ['failed', 'failed', 'same', 'Both fail'],
    ['failed', 'passed', 'fixed', 'The candidate fixes it'],
    ['passed', 'failed', 'broken', 'The candidate breaks it'],
    ['passed', 'missing', 'unpaired', 'Not paired: the candidate has no result'],
    ['error', 'failed', 'unpaired', 'Not paired: the reference has no verdict'],
    [
      'missing',
      'error',
      'unpaired',
      'Not paired: the reference has no result and the candidate has no verdict'
    ]
  ] as const)('%s against %s is %s', (reference, candidate, verdict, text) => {
    expect(pairVerdict(pair(reference, candidate))).toEqual({ verdict, text })
  })

  it.each(['reference', 'candidate'] as const)(
    'does not pick between two evaluations of the %s',
    side => {
      const entry = pair('passed', 'passed')
      const twice = { ...entry, paired: false, [side]: [...entry[side], result('failed')] }

      expect(pairVerdict(twice)).toEqual({
        verdict: 'unpaired',
        text: 'Not paired: an arm has more than one evaluation'
      })
    }
  )
})

describe('pairSummary', () => {
  it('counts what is paired and what the candidate changes', () => {
    const cases = [
      pair('passed', 'passed'),
      pair('failed', 'passed'),
      pair('failed', 'passed'),
      pair('passed', 'failed'),
      pair('passed', 'error')
    ]

    expect(pairSummary(paired(cases))).toBe('4 of 5 cases paired. fallback fixes 2 and breaks 1.')
  })

  it('claims nothing when nothing is paired', () => {
    expect(pairSummary(paired([pair('passed', 'missing')]))).toBe('0 of 1 case paired.')
  })

  it('says which arm to narrow the window for', () => {
    const cases = [{ ...pair('passed', 'passed'), paired: false }]

    expect(pairSummary(paired(cases, [3, 1]))).toBe(
      'Nothing is paired: a case needs exactly one evaluation of each arm, and primary has 3 in this window. Narrow the window to one run of each.'
    )
    expect(pairSummary(paired(cases, [3, 2]))).toContain('primary has 3 and fallback has 2')
  })
})
