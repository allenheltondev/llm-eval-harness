/** How a comparison of two attempts is said: no more than the server allows, and no less. */

import { describe, expect, it } from 'vitest'
import type { Attempt } from '../../../api'
import {
  conclusionOf,
  issueLabel,
  milliseconds,
  missingFromAttempt,
  missingFromStep,
  missingLabel,
  outcomeDetail,
  outcomeLabel,
  outcomeSentence,
  usageLabel,
  workerLabel
} from '../attemptView'
import { comparison, jobAttempt, jobStep, MIXED, nativeAttempt, refused } from './fixtures'

const failedRun = nativeAttempt('b', {
  outcome: { status: 'error', outcome_class: 'failure', error: { code: 'x' } }
})
const failedJob = jobAttempt('s#b', {
  outcome: { status: 'finished', outcome: 'failed', outcome_class: 'failure' }
})

describe('how an attempt came out', () => {
  it('does not call a run that only completed a success', () => {
    expect(outcomeLabel(nativeAttempt('a'))).toEqual({ text: 'Completed', tone: 'success' })
    expect(outcomeLabel(failedRun)).toEqual({ text: 'Errored', tone: 'error' })
    expect(outcomeLabel(jobAttempt('s#a'))).toEqual({ text: 'Succeeded', tone: 'success' })
    expect(outcomeLabel(failedJob)).toEqual({ text: 'Failed', tone: 'error' })
  })

  it('tells what no one decided from what the agent did not', () => {
    const outcome = (outcome_class: 'not_attributable' | 'unresolved') =>
      outcomeLabel(jobAttempt('s#a', { outcome: { status: null, outcome_class } }))
    expect(outcome('not_attributable').text).toBe('Not the agent’s doing')
    expect(outcome('unresolved')).toEqual({ text: 'Unresolved', tone: 'warning' })
  })

  it('says why a run has the outcome it has, and nothing twice', () => {
    const detail = (outcome: Attempt['outcome']) => outcomeDetail(nativeAttempt('a', { outcome }))
    expect(detail({ status: 'completed', outcome_class: 'success' })).toBe('')
    expect(detail({ status: 'cancelled', outcome_class: 'unresolved' })).toBe('cancelled')
    expect(detail({ status: null, outcome_class: 'unresolved' })).toBe('')
    const throttled = { code: 'model_throttled', message: 'Slow down' }
    expect(detail({ status: 'error', outcome_class: 'failure', error: throttled })).toBe(
      'Slow down'
    )
    expect(outcomeDetail(failedRun)).toBe('')
  })

  it('says what each result reported for a job was, and whose', () => {
    expect(outcomeDetail(jobAttempt('s#a'))).toBe(
      'finished · runner: succeeded · software factory: succeeded · verification passed'
    )
    const unverified = jobAttempt('s#a', {
      outcome: {
        status: 'finished',
        outcome: 'failed',
        verification_passed: false,
        outcome_class: 'failure'
      }
    })
    expect(outcomeDetail(unverified)).toBe('finished · runner: failed · verification failed')
    const silent = { status: null, outcome: null, verification_passed: null } as const
    expect(
      outcomeDetail(jobAttempt('s#a', { outcome: { ...silent, outcome_class: 'unresolved' } }))
    ).toBe('')
  })
})

describe('what a record says, and does not', () => {
  it('names an issue by as much of it as is known', () => {
    const issue = (repository: string | null, number: number | null) =>
      issueLabel(
        jobAttempt('s#a', {
          identity: { ...jobAttempt('s#a').identity, repository, issue: number }
        })
      )
    expect(issue('acme/app', 12)).toBe('acme/app#12')
    expect(issue('acme/app', null)).toBe('acme/app')
    expect(issue(null, 12)).toBe('#12')
    expect(issue(null, null)).toBeNull()
  })

  it('says a model was not recorded rather than leaving it out', () => {
    expect(workerLabel(jobStep())).toBe('builder · model-x · high effort')
    expect(workerLabel(jobStep({ agent: null, model: null, effort: null }))).toBe(
      'model not recorded'
    )
  })

  it('reads an unreported cost as unknown, never as free', () => {
    expect(usageLabel({ cost_usd: null, input_tokens: 1200, output_tokens: 50 })).toBe(
      'cost unknown · 1,200 tokens in · 50 tokens out'
    )
    expect(usageLabel({ cost_usd: 0 })).toBe('cost $0.0000')
    expect(usageLabel({ cost_usd: 2.5, latency_ms: 900 })).toBe('cost $2.50 · 900 ms')
    expect(usageLabel({ cost_usd: 2.5, duration_ms: 720_000, latency_ms: 1 })).toBe(
      'cost $2.50 · 12.0 min'
    )
    expect(usageLabel(null)).toBeNull()
  })

  it('shows a time in the unit it is read in', () => {
    expect(milliseconds(12)).toBe('12 ms')
    expect(milliseconds(1500)).toBe('1.5 s')
    expect(milliseconds(90_000)).toBe('1.5 min')
    expect(milliseconds(null)).toBeNull()
  })

  it('names what is missing in words', () => {
    expect(missingLabel([])).toBeNull()
    expect(missingLabel(['task_id', 'starting_revision', 'cost_usd', 'model'])).toBe(
      'Not recorded: case, starting revision, cost, model'
    )
  })

  it('does not miss from a run what only a job has', () => {
    const fields = ['benchmark_id', 'trial', 'repository', 'issue', 'kind', 'cost_usd']
    expect(missingFromAttempt(nativeAttempt('a', { missing_fields: fields }))).toBe(
      'Not recorded: trial, cost'
    )
    expect(missingFromAttempt(nativeAttempt('a', { missing_fields: ['kind'] }))).toBeNull()
    expect(missingFromAttempt(jobAttempt('s#a', { missing_fields: ['issue', 'kind'] }))).toBe(
      'Not recorded: issue, kind of job'
    )
  })

  it('misses a review only on a step that was one', () => {
    expect(missingFromStep(jobStep())).toBeNull()
    expect(missingFromStep(jobStep({ missing_fields: ['model', 'review'] }))).toBe(
      'Not recorded: model'
    )
    expect(missingFromStep(jobStep({ kind: 'review' }))).toBe('Not recorded: review')
  })
})

describe('what may be concluded', () => {
  it.each<[string, [Attempt, Attempt], string]>([
    ['two runs', [nativeAttempt('a'), nativeAttempt('b')], 'Both attempts completed.'],
    [
      'a run that failed',
      [nativeAttempt('a'), failedRun],
      'The left attempt completed; the right ended in an error.'
    ],
    [
      'a job that failed',
      [failedJob, jobAttempt('s#a')],
      'The left attempt failed; the right succeeded.'
    ]
  ])('says how %s came out', (_, attempts, sentence) => {
    expect(outcomeSentence(attempts)).toBe(sentence)
  })

  it('refuses with every reason, and says nothing of how the two came out', () => {
    const conclusion = conclusionOf(refused([jobAttempt('s#a'), failedJob]))
    expect(conclusion.variant).toBe('error')
    expect(conclusion.title).toBe('These attempts are not a pair')
    expect(conclusion.reasons).toEqual(['The attempts started from different commits.'])
    // The one flag is the reason: it is not said twice.
    expect(conclusion.notes).toEqual([])
    expect(conclusion.text).not.toMatch(/succeeded|failed|cheaper|faster/)
  })

  it('holds a pair without full evidence to its outcomes', () => {
    const conclusion = conclusionOf(
      comparison([nativeAttempt('a'), failedRun], { level: 'outcome_only' }, [MIXED])
    )
    expect(conclusion.variant).toBe('info')
    expect(conclusion.title).toBe('Only the outcomes can be compared')
    expect(conclusion.text).toContain('The left attempt completed; the right ended in an error.')
    expect(conclusion.text).toContain('Which was cheaper, faster or took better steps does not')
    expect(conclusion.notes).toEqual([MIXED])
  })

  it('allows the calls too where both sides recorded them', () => {
    const conclusion = conclusionOf(comparison([nativeAttempt('a'), nativeAttempt('b')]))
    expect(conclusion.variant).toBe('success')
    expect(conclusion.text).toContain('Both recorded every call')
  })

  it('takes a conclusion it is not allowed for a refusal, whatever level it names', () => {
    const odd = comparison([nativeAttempt('a'), nativeAttempt('b')], { allowed: false })
    expect(conclusionOf(odd).variant).toBe('error')
  })
})
