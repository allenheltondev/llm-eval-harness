/** The words Optimize uses: outcomes that must not be confused, and reasons in a useful order. */

import { describe, expect, it } from 'vitest'
import type { HistoryExclusion } from '../../../api'
import {
  countOf,
  errorText,
  groupExclusions,
  leftOutOfSuite,
  outcomeText,
  scoreText,
  when
} from '../optimizeFormat'

function excluded(reason: string, id: string | null = `eval-${reason}`): HistoryExclusion {
  return { evaluation_id: id, reason, message: `because ${reason}` }
}

describe('outcomeText', () => {
  it('tells a failure, an error, an unjudged answer and a missing result apart', () => {
    const outcomes = [
      { outcome: 'passed', status: 'passed' },
      { outcome: 'failed', status: 'failed' },
      { outcome: 'error', status: 'error' },
      { outcome: 'error', status: 'judge_error' },
      { outcome: 'missing', status: null }
    ] as const

    expect(outcomes.map(outcomeText)).toEqual([
      { label: 'Pass', tone: 'success' },
      { label: 'Fail', tone: 'error' },
      { label: 'Error', tone: 'warning' },
      { label: 'Not judged', tone: 'warning' },
      { label: 'Missing', tone: 'neutral' }
    ])
  })
})

describe('scoreText', () => {
  it('is the score, with each repeat when there were several', () => {
    expect(scoreText({ score: 1, scores: [1] })).toBe('1.00')
    expect(scoreText({ score: 0.75, scores: [1, 0.5] })).toBe('0.75 (1.00 · 0.50)')
    expect(scoreText({ score: 0.5, scores: [0.5, null] })).toBe('0.50 (0.50 · —)')
  })

  it('is nothing for a case without one, not the zeros of runs that never answered', () => {
    expect(scoreText({ score: null, scores: [0, 0] })).toBe('')
    expect(scoreText({ score: null, scores: [] })).toBe('')
  })
})

describe('errorText', () => {
  it('is the message, else the code, else nothing', () => {
    expect(errorText({ message: 'timed out', code: 'run_timeout' })).toBe('timed out')
    expect(errorText({ message: '', code: 'run_timeout' })).toBe('run_timeout')
    expect(errorText({ code: '' })).toBeNull()
    expect(errorText({ message: 7 })).toBeNull()
    expect(errorText(undefined)).toBeNull()
  })
})

describe('groupExclusions', () => {
  it('puts the reasons a reader can act on first, and keeps each evaluation under its own', () => {
    const groups = groupExclusions([
      excluded('not_suite'),
      excluded('restricted', null),
      excluded('outside_window', 'a'),
      excluded('incompatible_rubric'),
      excluded('different_suite'),
      excluded('outside_window', 'b'),
      excluded('malformed'),
      excluded('incompatible_threshold'),
      excluded('incomplete'),
      excluded('incompatible_case_definition')
    ])

    expect(groups.map(group => group.reason)).toEqual([
      'incompatible_case_definition',
      'incompatible_rubric',
      'incompatible_threshold',
      'incomplete',
      'malformed',
      'outside_window',
      'restricted',
      'different_suite',
      'not_suite'
    ])
    expect(groups[5].exclusions.map(exclusion => exclusion.evaluation_id)).toEqual(['a', 'b'])
    expect(groups.every(group => group.title !== group.reason && group.about !== '')).toBe(true)
  })

  it('shows a reason it does not know, last and by name', () => {
    const groups = groupExclusions([excluded('from_the_future'), excluded('not_suite')])

    expect(groups.map(group => group.title)).toEqual(['Not a suite', 'from_the_future'])
  })

  it('opens what concerns the suite, unless it is long, and never the other suites', () => {
    const many = (reason: string, count: number) =>
      Array.from({ length: count }, (_, index) => excluded(reason, `${reason}-${index}`))

    const open = (exclusions: HistoryExclusion[]) => groupExclusions(exclusions)[0].open
    expect(open(many('incomplete', 10))).toBe(true)
    expect(open(many('incomplete', 11))).toBe(false)
    expect(open(many('different_suite', 1))).toBe(false)
    expect(open(many('not_suite', 1))).toBe(false)
  })
})

describe('leftOutOfSuite', () => {
  it('counts only what is known to be of the suite', () => {
    expect(
      leftOutOfSuite([
        excluded('incomplete'),
        excluded('outside_window'),
        excluded('different_suite'),
        excluded('not_suite'),
        excluded('restricted', null)
      ])
    ).toBe(2)
  })
})

describe('when and countOf', () => {
  it('read a moment on the reader’s clock, and show what is not one as it came', () => {
    const ts = '2026-08-10T12:00:00+00:00'
    expect(when(ts)).toBe(new Date(ts).toLocaleString())
    expect(when('soon')).toBe('soon')
  })

  it('count one thing and several', () => {
    expect(countOf(1, 'case')).toBe('1 case')
    expect(countOf(0, 'case')).toBe('0 cases')
    expect(countOf(1200, 'case')).toBe(`${(1200).toLocaleString()} cases`)
  })
})
