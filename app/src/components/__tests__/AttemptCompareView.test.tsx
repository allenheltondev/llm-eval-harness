/**
 * AttemptCompareView: renders the comparison document from
 * `POST /agent-jobs/compare-attempts` (#122) — both sides' identity, evidence
 * level, outcome and steps, then the flags and the paired conclusion. The
 * document's meaning is the server's; this checks the view shows it.
 */

import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type {
  AttemptComparison,
  AttemptComparisonSide,
  AttemptEvidenceLevel,
  AttemptOutcomeClass
} from '../../api'
import AttemptCompareView from '../AttemptCompareView'

function side(overrides: Partial<AttemptComparisonSide> = {}): AttemptComparisonSide {
  return {
    source: 'updraft_job',
    evidence_level: 'step_summary',
    identity: {
      attempt_id: 'stack#job-1',
      task_id: 'task-1',
      benchmark_id: 'bench-1',
      arm: 'flash',
      trial: 1,
      repository: 'org/repo',
      issue: 122,
      kind: 'implement'
    },
    starting_revision: 'abc123',
    task_fingerprint: 'fp-1',
    task_fingerprint_kind: 'issue',
    outcome: { status: 'finished', outcome_class: 'success', outcome: 'success' },
    credited_step: {
      index: 0,
      source_id: 'run-1',
      kind: 'implement',
      agent: 'coding',
      model: 'model-x',
      effort: 'high'
    },
    steps: [
      {
        source_id: 'run-1',
        credited: true,
        missing_fields: [],
        kind: 'implement',
        agent: 'coding',
        model: 'model-x'
      }
    ],
    usage: { cost_usd: 0.5 },
    missing_fields: [],
    ...overrides
  }
}

function comparison(overrides: Partial<AttemptComparison> = {}): AttemptComparison {
  return {
    attempts: [side(), side({ identity: { ...side().identity, attempt_id: 'stack#job-2' } })],
    flags: [],
    paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] },
    ...overrides
  }
}

describe('AttemptCompareView', () => {
  it('renders both sides with their identity, evidence level and outcome', () => {
    render(<AttemptCompareView comparison={comparison()} />)

    const left = screen.getByTestId('attempt-side-left')
    const right = screen.getByTestId('attempt-side-right')
    expect(within(left).getByText('stack#job-1')).toBeInTheDocument()
    expect(within(right).getByText('stack#job-2')).toBeInTheDocument()
    expect(within(left).getByText('task-1')).toBeInTheDocument()
    expect(within(left).getByText('flash')).toBeInTheDocument()
    expect(within(left).getByText('Step summary')).toBeInTheDocument()
    expect(within(left).getByTestId('attempt-outcome')).toHaveTextContent('success')
  })

  it('shows the starting revision, fingerprint and credited step', () => {
    render(<AttemptCompareView comparison={comparison()} />)

    const left = screen.getByTestId('attempt-side-left')
    expect(within(left).getByText('abc123')).toBeInTheDocument()
    expect(within(left).getByText('fp-1')).toBeInTheDocument()
    expect(within(left).getByText(/Fingerprint \(issue\)/)).toBeInTheDocument()
    expect(within(left).getByTestId('attempt-credited-step')).toHaveTextContent(
      'Credited step: implement'
    )
  })

  it('marks the credited step among the steps', () => {
    render(<AttemptCompareView comparison={comparison()} />)

    const step = screen.getAllByTestId('attempt-step-row')[0]
    expect(step).toHaveAttribute('data-credited', 'true')
    expect(within(step).getByText('credited')).toBeInTheDocument()
  })

  it('lists missing fields when the source did not record them', () => {
    const withMissing = side({ missing_fields: ['trial', 'starting_revision'] })
    render(
      <AttemptCompareView comparison={comparison({ attempts: [withMissing, side()] })} />
    )

    expect(screen.getAllByTestId('attempt-missing-fields')[0]).toHaveTextContent(
      'Not recorded: trial, starting_revision'
    )
  })

  it.each([
    ['detailed', 'Detailed transcript'],
    ['step_summary', 'Step summary'],
    ['aggregate', 'Aggregate only'],
    ['identity_only', 'Identity only']
  ] as [AttemptEvidenceLevel, string][])(
    'labels the %s evidence level as %s',
    (level, label) => {
      render(
        <AttemptCompareView
          comparison={comparison({ attempts: [side({ evidence_level: level }), side()] })}
        />
      )
      expect(screen.getAllByText(label).length).toBeGreaterThan(0)
    }
  )

  it('renders flags, errors as error alerts and the rest as info', () => {
    render(
      <AttemptCompareView
        comparison={comparison({
          flags: [
            { code: 'different_task', severity: 'error', message: 'Different tasks' },
            { code: 'mixed_evidence_levels', severity: 'info', message: 'Mixed evidence' }
          ]
        })}
      />
    )

    const flags = screen.getAllByTestId('attempt-compare-flag')
    expect(flags).toHaveLength(2)
    expect(flags[0]).toHaveAttribute('data-flag-code', 'different_task')
    expect(flags[0].className).toContain('error')
    expect(flags[1]).toHaveAttribute('data-flag-code', 'mixed_evidence_levels')
  })

  it('shows an allowed detailed conclusion', () => {
    render(
      <AttemptCompareView
        comparison={comparison({
          paired_conclusion: { level: 'detailed', allowed: true, reasons: [] }
        })}
      />
    )

    const conclusion = screen.getByTestId('attempt-paired-conclusion')
    expect(conclusion).toHaveAttribute('data-level', 'detailed')
    expect(conclusion).toHaveAttribute('data-allowed', 'true')
    expect(conclusion).toHaveTextContent('Detailed comparison allowed')
  })

  it('shows a refused conclusion with its reasons', () => {
    render(
      <AttemptCompareView
        comparison={comparison({
          paired_conclusion: {
            level: 'none',
            allowed: false,
            reasons: ['The two attempts are the same attempt', 'Different tasks']
          }
        })}
      />
    )

    const conclusion = screen.getByTestId('attempt-paired-conclusion')
    expect(conclusion).toHaveAttribute('data-level', 'none')
    expect(conclusion).toHaveAttribute('data-allowed', 'false')
    expect(conclusion).toHaveTextContent('This pair cannot be compared')
    expect(conclusion).toHaveTextContent('The two attempts are the same attempt')
    expect(conclusion).toHaveTextContent(
      'Mixed evidence never supports a winner, cost or speed conclusion.'
    )
  })

  it('calls onClose from the close button when given one', () => {
    const onClose = vi.fn()
    render(<AttemptCompareView comparison={comparison()} onClose={onClose} />)

    fireEvent.click(screen.getByTestId('attempt-compare-close-btn'))
    expect(onClose).toHaveBeenCalledOnce()
  })

  it('omits the close button when onClose is not given', () => {
    render(<AttemptCompareView comparison={comparison()} />)
    expect(screen.queryByTestId('attempt-compare-close-btn')).not.toBeInTheDocument()
  })

  it('renders a native side with its prompt fingerprint and no credited step', () => {
    const native = side({
      source: 'native_run',
      evidence_level: 'detailed',
      starting_revision: null,
      task_fingerprint_kind: 'prompt',
      credited_step: null,
      identity: {
        attempt_id: 'run-1',
        task_id: 'case-1',
        benchmark_id: null,
        arm: 'model-x',
        trial: null,
        repository: null,
        issue: null,
        kind: null
      },
      outcome: { status: 'completed', outcome_class: 'success' as AttemptOutcomeClass }
    })
    render(<AttemptCompareView comparison={comparison({ attempts: [native, side()] })} />)

    const left = screen.getByTestId('attempt-side-left')
    expect(within(left).getByText(/Fingerprint \(prompt\)/)).toBeInTheDocument()
    expect(within(left).queryByTestId('attempt-credited-step')).not.toBeInTheDocument()
    expect(within(left).getByText('Detailed transcript')).toBeInTheDocument()
  })
})
