/**
 * OptimizePanel: previews compatible history, lists exclusions with reasons, and
 * pairs the chosen reference and candidate arms.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeHistory } from '../../../api'

const optimizeMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: { ...actual.api.evaluations, optimizeHistory: optimizeMock }
    }
  }
})

const OptimizePanel = (await import('../OptimizePanel')).default

const counts = { passed: 1, failed: 0, error: 0, missing: 0 }

function history(overrides: Partial<OptimizeHistory> = {}): OptimizeHistory {
  return {
    source: {
      suite_name: 'smoke',
      definition_fingerprint: 'd',
      case_ids: ['a'],
      pass_threshold: 0.7,
      rubric_fingerprint: 'r',
      canonical_evaluation_id: 'e2'
    },
    window: { since: null, until: null },
    compatible: [
      {
        evaluation_id: 'e1',
        ts: '2025-01-01T00:00:00Z',
        arm: 'ref',
        status: 'completed',
        repeats: 1,
        cases: [],
        counts
      },
      {
        evaluation_id: 'e2',
        ts: '2025-01-02T00:00:00Z',
        arm: 'cand',
        status: 'completed',
        repeats: 1,
        cases: [],
        counts
      }
    ],
    exclusions: [
      { evaluation_id: 'e0', reason: 'incompatible_rubric', message: 'The rubric differs.' },
      { evaluation_id: null, reason: 'restricted', message: 'Belongs to another user.' }
    ],
    arms: [
      { arm: 'ref', evaluations: ['e1'], count: 1 },
      { arm: 'cand', evaluations: ['e2'], count: 1 }
    ],
    ...overrides
  }
}

describe('OptimizePanel', () => {
  beforeEach(() => optimizeMock.mockReset())

  it('previews compatible history and shows exclusions with reasons', async () => {
    optimizeMock.mockResolvedValue(history())
    render(<OptimizePanel suiteNames={['smoke']} onClose={() => {}} />)
    fireEvent.click(screen.getByTestId('optimize-preview'))
    await screen.findByTestId('optimize-result')
    expect(optimizeMock).toHaveBeenCalledWith(expect.objectContaining({ suite: 'smoke' }))
    expect(screen.getByTestId('optimize-compatible').textContent).toContain('e1')
    const exclusions = screen.getByTestId('optimize-exclusions').textContent ?? ''
    expect(exclusions).toContain('Rubric differs')
    expect(exclusions).toContain('Restricted')
  })

  it('requests pairing once both arms are chosen', async () => {
    optimizeMock.mockResolvedValueOnce(history())
    render(<OptimizePanel suiteNames={['smoke']} onClose={() => {}} />)
    fireEvent.click(screen.getByTestId('optimize-preview'))
    await screen.findByTestId('optimize-result')

    optimizeMock.mockResolvedValueOnce(
      history({
        paired: {
          reference_arm: 'ref',
          candidate_arm: 'cand',
          reference_evaluations: ['e1'],
          candidate_evaluations: ['e2'],
          paired_cases: 1,
          cases: [
            {
              id: 'a',
              paired: true,
              reference: [
                {
                  evaluation_id: 'e1',
                  id: 'a',
                  outcome: 'passed',
                  status: 'passed',
                  score: 1,
                  scores: [1],
                  repeats: [],
                  run_ids: []
                }
              ],
              candidate: [
                {
                  evaluation_id: 'e2',
                  id: 'a',
                  outcome: 'failed',
                  status: 'failed',
                  score: 0,
                  scores: [0],
                  repeats: [],
                  run_ids: []
                }
              ]
            }
          ]
        }
      })
    )
    fireEvent.change(screen.getByTestId('optimize-reference'), { target: { value: 'ref' } })
    expect(optimizeMock).toHaveBeenCalledTimes(1)
    fireEvent.change(screen.getByTestId('optimize-candidate'), { target: { value: 'cand' } })
    await waitFor(() => expect(screen.getByTestId('optimize-paired')).toBeTruthy())
    expect(optimizeMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ referenceArm: 'ref', candidateArm: 'cand' })
    )
    expect(screen.getByTestId('optimize-case-a').textContent).toContain('passed')
  })

  it('shows the server error', async () => {
    optimizeMock.mockRejectedValueOnce(new Error('since is after until'))
    render(<OptimizePanel onClose={() => {}} />)
    fireEvent.change(screen.getByTestId('optimize-suite'), { target: { value: 'smoke' } })
    fireEvent.click(screen.getByTestId('optimize-preview'))
    expect((await screen.findByTestId('optimize-error')).textContent).toContain('since is after')
  })
})
