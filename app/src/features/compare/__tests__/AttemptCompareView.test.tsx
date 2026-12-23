/**
 * The shared attempt-comparison view (#122): each side's identity, starting
 * revision, outcome and evidence level, plus the pair's flags and the paired
 * conclusion the server decided.
 */

import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import type { Attempt, AttemptComparison } from '../../../api'

import AttemptCompareView, { EVIDENCE_WORDING } from '../AttemptCompareView'

function nativeAttempt(overrides: Partial<Attempt> = {}): Attempt {
  return {
    source: 'native_run',
    evidence_level: 'detailed',
    identity: {
      attempt_id: 'run-1',
      task_id: 'case-1',
      benchmark_id: null,
      arm: 'model-a',
      trial: null,
      repository: null,
      issue: null,
      kind: null
    },
    starting_revision: null,
    task_fingerprint: 'abcdef0123456789',
    task_fingerprint_kind: 'prompt',
    outcome: { status: 'completed', error: null, outcome_class: 'success' },
    credited_step: null,
    steps: [
      {
        source_id: 'tu-1',
        name: 'read_file',
        input: { path: 'a.py' },
        output: 'contents',
        duration_ms: 12,
        error: null,
        credited: false,
        missing_fields: []
      }
    ],
    usage: { cost_usd: 0.5, input_tokens: 100, output_tokens: 60 },
    missing_fields: ['starting_revision', 'credited_step'],
    ...overrides
  }
}

function updraftAttempt(overrides: Partial<Attempt> = {}): Attempt {
  return {
    source: 'updraft_job',
    evidence_level: 'step_summary',
    identity: {
      attempt_id: 'updraft-prod#job-1',
      task_id: 'case-1',
      benchmark_id: 'bench-1',
      arm: 'arm-a',
      trial: 1,
      repository: 'acme/app',
      issue: 12,
      kind: 'implement'
    },
    starting_revision: 'aaaa1111bbbb2222cccc3333dddd4444eeee5555',
    task_fingerprint: '0123456789abcdef',
    task_fingerprint_kind: 'issue',
    outcome: {
      status: 'finished',
      outcome: 'succeeded',
      verification_passed: true,
      outcome_class: 'success'
    },
    credited_step: {
      index: 0,
      source_id: 'run-1',
      kind: 'implement',
      agent: 'main',
      model: 'model-a',
      effort: 'high'
    },
    steps: [
      {
        source_id: 'run-1',
        kind: 'implement',
        agent: 'main',
        model: 'model-a',
        credited: true,
        missing_fields: ['effort']
      },
      { source_id: null, kind: 'review', credited: false, missing_fields: ['source_id'] }
    ],
    usage: { cost_usd: null, input_tokens: 1000 },
    missing_fields: [],
    ...overrides
  }
}

function comparison(overrides: Partial<AttemptComparison> = {}): AttemptComparison {
  return {
    attempts: [nativeAttempt(), updraftAttempt()],
    flags: [],
    paired_conclusion: { level: 'detailed', allowed: true, reasons: [] },
    ...overrides
  }
}

describe('AttemptCompareView', () => {
  it('shows each side identity, starting revision, outcome and evidence level', () => {
    render(<AttemptCompareView comparison={comparison()} />)

    const left = within(screen.getByTestId('attempt-card-left'))
    expect(left.getByTestId('attempt-id')).toHaveTextContent('run-1')
    expect(left.getByTestId('attempt-task')).toHaveTextContent('case-1')
    expect(left.getByTestId('attempt-arm')).toHaveTextContent('model-a')
    expect(left.getByTestId('attempt-trial')).toHaveTextContent('—')
    // A native run records no starting revision.
    expect(left.getByTestId('attempt-starting-revision')).toHaveTextContent('—')
    expect(left.getByTestId('attempt-outcome-class')).toHaveTextContent('success')
    expect(left.getByTestId('attempt-outcome')).toHaveTextContent('completed')
    expect(left.getByTestId('attempt-evidence')).toHaveTextContent(EVIDENCE_WORDING.detailed)
    expect(left.getByTestId('attempt-fingerprint')).toHaveTextContent('abcdef0')
    expect(left.getByTestId('attempt-cost')).toHaveTextContent('$0.5000')
    expect(left.getByText('Input tokens')).toBeInTheDocument()
    expect(left.getByTestId('attempt-missing-fields')).toHaveTextContent(
      'Not recorded: starting_revision, credited_step'
    )
    // The native step list shows the call, its duration and its input/output.
    expect(left.getByTestId('attempt-steps-count')).toHaveTextContent('Steps (1)')
    const step = left.getByTestId('attempt-step')
    expect(step).toHaveTextContent('tu-1')
    expect(step).toHaveTextContent('read_file')
    expect(step).toHaveTextContent('12 ms')
    expect(step).toHaveTextContent('input / output')
    expect(within(step).queryByTestId('attempt-step-credited')).not.toBeInTheDocument()

    const right = within(screen.getByTestId('attempt-card-right'))
    expect(right.getByTestId('attempt-id')).toHaveTextContent('updraft-prod#job-1')
    expect(right.getByTestId('attempt-arm')).toHaveTextContent('arm-a')
    expect(right.getByTestId('attempt-trial')).toHaveTextContent('1')
    expect(right.getByTestId('attempt-starting-revision')).toHaveTextContent('aaaa111')
    expect(right.getByTestId('attempt-evidence')).toHaveTextContent(EVIDENCE_WORDING.step_summary)
    expect(right.getByText('Benchmark')).toBeInTheDocument()
    expect(right.getByText('Repository')).toBeInTheDocument()
    expect(right.getByText('Issue')).toBeInTheDocument()
    expect(right.getByText('Kind')).toBeInTheDocument()
    expect(right.getByTestId('attempt-verification')).toHaveTextContent('yes')
    expect(right.getByTestId('attempt-outcome')).toHaveTextContent('succeeded')
    expect(right.getByTestId('attempt-credited-step')).toHaveTextContent('#0 implement')
    expect(right.getByTestId('attempt-credited-step')).toHaveTextContent('main')
    // The credited step is marked in the list; a step without input/output
    // shows no details toggle.
    const steps = right.getAllByTestId('attempt-step')
    expect(steps).toHaveLength(2)
    expect(within(steps[0]).getByTestId('attempt-step-credited')).toHaveTextContent('credited')
    expect(within(steps[1]).queryByText('input / output')).not.toBeInTheDocument()
    // A null cost reads "unknown", never $0.
    expect(right.getByTestId('attempt-cost')).toHaveTextContent('unknown')
    expect(right.queryByTestId('attempt-missing-fields')).not.toBeInTheDocument()
  })

  it('renders a minimal attempt with dashes and no optional sections', () => {
    const bare: Attempt = {
      source: 'native_run',
      evidence_level: 'identity_only',
      identity: {
        attempt_id: null,
        task_id: null,
        benchmark_id: null,
        arm: null,
        trial: null,
        repository: null,
        issue: null,
        kind: null
      },
      starting_revision: null,
      task_fingerprint: null,
      task_fingerprint_kind: null,
      outcome: { status: null, outcome_class: 'unresolved' },
      credited_step: null,
      steps: [],
      usage: null,
      missing_fields: ['task_id']
    }
    render(
      <AttemptCompareView
        comparison={comparison({
          attempts: [bare, bare],
          paired_conclusion: { level: 'none', allowed: false, reasons: ['The task identity is not verified.'] }
        })}
      />
    )

    const left = within(screen.getByTestId('attempt-card-left'))
    expect(left.getByTestId('attempt-id')).toHaveTextContent('—')
    expect(left.getByTestId('attempt-task')).toHaveTextContent('—')
    expect(left.getByTestId('attempt-outcome-class')).toHaveTextContent('unresolved')
    expect(left.getByTestId('attempt-outcome')).toHaveTextContent('—')
    expect(left.getByTestId('attempt-evidence')).toHaveTextContent(EVIDENCE_WORDING.identity_only)
    expect(left.queryByTestId('attempt-fingerprint')).not.toBeInTheDocument()
    expect(left.queryByTestId('attempt-credited-step')).not.toBeInTheDocument()
    expect(left.queryByTestId('attempt-steps-count')).not.toBeInTheDocument()
    expect(left.queryByTestId('attempt-usage')).not.toBeInTheDocument()
    expect(left.queryByTestId('attempt-verification')).not.toBeInTheDocument()
    expect(left.getByTestId('attempt-missing-fields')).toHaveTextContent('Not recorded: task_id')
  })

  it('shows the paired conclusion and flags the server decided', () => {
    render(
      <AttemptCompareView
        comparison={comparison({
          flags: [
            { code: 'different_task', severity: 'error', message: 'The attempts are different tasks.' },
            {
              code: 'mixed_evidence_levels',
              severity: 'warning',
              message: 'Evidence levels differ; mixed evidence never supports winner conclusions.'
            }
          ],
          paired_conclusion: {
            level: 'none',
            allowed: false,
            reasons: ['The attempts are different tasks.']
          }
        })}
      />
    )

    expect(screen.getByTestId('paired-conclusion-level')).toHaveTextContent('No paired conclusion')
    expect(screen.getByTestId('paired-conclusion')).toHaveTextContent(
      'The attempts are different tasks.'
    )
    expect(screen.getByTestId('flag-different_task-0')).toHaveTextContent(
      'The attempts are different tasks.'
    )
    expect(screen.getByTestId('flag-mixed_evidence_levels-1')).toHaveTextContent(
      'mixed evidence never supports winner conclusions.'
    )
  })

  it('shows an allowed outcome-only conclusion with its explanation', () => {
    render(
      <AttemptCompareView
        comparison={comparison({
          paired_conclusion: {
            level: 'outcome_only',
            allowed: true,
            reasons: ['Evidence levels are detailed and step_summary, not both detailed.']
          }
        })}
      />
    )
    expect(screen.getByTestId('paired-conclusion-level')).toHaveTextContent(
      'Outcome-level comparison only'
    )
    expect(screen.getByTestId('paired-conclusion')).toHaveTextContent(
      'Evidence levels are detailed and step_summary, not both detailed.'
    )
  })

  it('shows a detailed conclusion without reasons, and no flags section when there are none', () => {
    render(<AttemptCompareView comparison={comparison()} />)
    expect(screen.getByTestId('paired-conclusion-level')).toHaveTextContent(
      'Detailed comparison allowed'
    )
    expect(screen.queryByTestId('comparison-flags')).not.toBeInTheDocument()
  })

  it('calls onClose from the close button, and omits it without a handler', () => {
    const onClose = vi.fn()
    const { unmount } = render(<AttemptCompareView comparison={comparison()} onClose={onClose} />)
    fireEvent.click(screen.getByTestId('attempt-compare-close-btn'))
    expect(onClose).toHaveBeenCalledTimes(1)

    unmount()
    render(<AttemptCompareView comparison={comparison()} />)
    expect(screen.queryByTestId('attempt-compare-close-btn')).not.toBeInTheDocument()
  })

  it('shows each step error, outcome, verification, model and missing fields', () => {
    const withStepDetails = nativeAttempt({
      steps: [
        {
          source_id: 'tu-1',
          name: 'run_tests',
          input: { command: 'pytest' },
          output: null,
          duration_ms: 42,
          error: 'exit code 1',
          outcome: 'failed',
          verification_passed: false,
          model: 'model-a',
          credited: false,
          missing_fields: ['output']
        }
      ]
    })
    render(<AttemptCompareView comparison={comparison({ attempts: [withStepDetails, updraftAttempt()] })} />)

    const left = within(screen.getByTestId('attempt-card-left'))
    const step = left.getByTestId('attempt-step')
    expect(within(step).getByTestId('attempt-step-error')).toHaveTextContent('error: exit code 1')
    expect(within(step).getByTestId('attempt-step-outcome')).toHaveTextContent('outcome: failed')
    expect(within(step).getByTestId('attempt-step-verification')).toHaveTextContent(
      'verification: failed'
    )
    expect(within(step).getByTestId('attempt-step-model')).toHaveTextContent('model-a')
    expect(within(step).getByTestId('attempt-step-missing-fields')).toHaveTextContent(
      'Not recorded: output'
    )
  })

  it('renders two flags with the same code as distinct entries', () => {
    render(
      <AttemptCompareView
        comparison={comparison({
          flags: [
            {
              code: 'outcome_unresolved',
              severity: 'warning',
              message: "The left attempt's outcome is unresolved."
            },
            {
              code: 'outcome_unresolved',
              severity: 'warning',
              message: "The right attempt's outcome is unresolved."
            }
          ]
        })}
      />
    )
    expect(screen.getByTestId('flag-outcome_unresolved-0')).toHaveTextContent(
      "The left attempt's outcome is unresolved."
    )
    expect(screen.getByTestId('flag-outcome_unresolved-1')).toHaveTextContent(
      "The right attempt's outcome is unresolved."
    )
  })

  it('labels the prompt fingerprint as covering the system and user prompt', () => {
    render(<AttemptCompareView comparison={comparison()} />)
    const left = within(screen.getByTestId('attempt-card-left'))
    expect(left.getByTestId('attempt-fingerprint')).toHaveTextContent(
      'Fingerprint (prompt: system + user)'
    )
    const right = within(screen.getByTestId('attempt-card-right'))
    expect(right.getByTestId('attempt-fingerprint')).toHaveTextContent('Fingerprint (issue)')
  })
})
