/**
 * OptimizeWorkflowPanel: run the deterministic workflow verification, show
 * totals/checks/curve/missed cases, download the export, and reopen it to
 * report drift and the refreshed selection (#121).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeWorkflowReopen, OptimizeWorkflowVerification } from '../../../api'

const optimizeWorkflowMock = vi.fn()
const optimizeWorkflowReopenMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: {
        ...actual.api.evaluations,
        optimizeWorkflow: optimizeWorkflowMock,
        optimizeWorkflowReopen: optimizeWorkflowReopenMock
      }
    }
  }
})

const OptimizeWorkflowPanel = (await import('../OptimizeWorkflowPanel')).default

function verification(
  overrides: Partial<OptimizeWorkflowVerification> = {}
): OptimizeWorkflowVerification {
  return {
    totals: {
      selected_ids: ['alpha', 'flaky', 'protected'],
      training_regressions: 2,
      heldout_regressions: 1,
      heldout_detected: 0,
      heldout_missed: 1,
      full_suite_cases: 5
    },
    expected: {
      selected_ids: ['alpha', 'flaky', 'protected'],
      training_regressions: 2,
      heldout_regressions: 1,
      heldout_detected: 0,
      heldout_missed: 1,
      full_suite_cases: 5
    },
    checks: {
      totals_match_expected: true,
      redundant_pair_present: true,
      flaky_present: true,
      protected_tag_present: true,
      holdout_unique_present: true,
      constraints_feasible: true,
      no_live_providers: true
    },
    curve: [
      {
        max_cases: 0,
        selected_ids: ['protected'],
        feasible: false,
        training_detected: 0,
        training_total: 2,
        heldout_detected: 0,
        heldout_missed: 1
      },
      {
        max_cases: 3,
        selected_ids: ['alpha', 'flaky', 'protected'],
        feasible: true,
        training_detected: 2,
        training_total: 2,
        heldout_detected: 0,
        heldout_missed: 1
      }
    ],
    missed: {
      training_regression_ids: [],
      heldout_regression_ids: ['hold-1'],
      missed_case_ids: ['holdout-unique']
    },
    export: {
      kind: 'nimbus-optimizer-workflow-export',
      version: 1,
      selected_ids: ['alpha', 'flaky', 'protected'],
      constraints: { max_cases: 3, pinned_ids: ['protected'], required_tags: ['critical'] },
      split_at: '2026-12-05T00:00:00+00:00',
      totals: {
        selected_ids: ['alpha', 'flaky', 'protected'],
        training_regressions: 2,
        heldout_regressions: 1,
        heldout_detected: 0,
        heldout_missed: 1,
        full_suite_cases: 5
      }
    },
    infeasible_example: {
      max_cases: 0,
      pinned_ids: ['protected'],
      required_tags: ['critical'],
      feasible: false,
      reason: 'pins_exceed_max_cases'
    },
    missing_data_example: { case_id: 'alpha', cost_usd: null, reason: 'unknown_cost' },
    ...overrides
  }
}

function reopen(overrides: Partial<OptimizeWorkflowReopen> = {}): OptimizeWorkflowReopen {
  return {
    stale: false,
    reasons: [],
    selected_ids: ['alpha', 'flaky', 'protected'],
    refreshed_selected_ids: ['alpha', 'flaky', 'protected'],
    missing_case_ids: [],
    lost_required_tags: [],
    ...overrides
  }
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('OptimizeWorkflowPanel', () => {
  it('does not call the endpoint until the button is clicked', () => {
    render(<OptimizeWorkflowPanel />)
    expect(optimizeWorkflowMock).not.toHaveBeenCalled()
    expect(screen.getByTestId('optimize-workflow-load')).toBeInTheDocument()
  })

  it('shows an empty state before the first run', () => {
    render(<OptimizeWorkflowPanel />)
    expect(screen.getByText('No verification run yet')).toBeInTheDocument()
  })

  it('renders totals, checks, curve and missed cases after a run', async () => {
    optimizeWorkflowMock.mockResolvedValue(verification())
    render(<OptimizeWorkflowPanel />)

    fireEvent.click(screen.getByTestId('optimize-workflow-load'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-workflow-result')).toBeInTheDocument()
    )
    expect(screen.getByTestId('optimize-workflow-selected-ids')).toHaveTextContent(
      'alpha, flaky, protected'
    )
    expect(screen.getByTestId('optimize-workflow-training-regressions')).toHaveTextContent('2')
    expect(screen.getByTestId('optimize-workflow-heldout-regressions')).toHaveTextContent('1')
    expect(screen.getByTestId('optimize-workflow-full-suite-cases')).toHaveTextContent('5')

    // All seven checks render as Pass.
    for (const key of [
      'totals_match_expected',
      'redundant_pair_present',
      'flaky_present',
      'protected_tag_present',
      'holdout_unique_present',
      'constraints_feasible',
      'no_live_providers'
    ]) {
      expect(screen.getByTestId(`optimize-workflow-check-${key}`)).toHaveTextContent('Pass')
    }

    // The curve renders one row per budget with its selection.
    expect(screen.getByTestId('optimize-workflow-curve-row-0')).toHaveTextContent('protected')
    expect(screen.getByTestId('optimize-workflow-curve-row-0')).toHaveTextContent('no')
    expect(screen.getByTestId('optimize-workflow-curve-row-3')).toHaveTextContent(
      'alpha, flaky, protected'
    )

    // Missed-case inspection.
    expect(screen.getByTestId('optimize-workflow-missed-heldout')).toHaveTextContent('hold-1')
    expect(screen.getByTestId('optimize-workflow-missed-cases')).toHaveTextContent('holdout-unique')

    // Infeasible and missing-data states.
    expect(screen.getByTestId('optimize-workflow-infeasible')).toHaveTextContent(
      'pins_exceed_max_cases'
    )
    expect(screen.getByTestId('optimize-workflow-missing-data')).toHaveTextContent('unknown_cost')
  })

  it('marks a failing check as Fail', async () => {
    const failing = verification()
    failing.checks.constraints_feasible = false
    optimizeWorkflowMock.mockResolvedValue(failing)
    render(<OptimizeWorkflowPanel />)

    fireEvent.click(screen.getByTestId('optimize-workflow-load'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-workflow-check-constraints_feasible')).toHaveTextContent(
        'Fail'
      )
    )
  })

  it('shows an error alert when the verification fails', async () => {
    optimizeWorkflowMock.mockRejectedValue(new Error('server unavailable'))
    render(<OptimizeWorkflowPanel />)

    fireEvent.click(screen.getByTestId('optimize-workflow-load'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-workflow-error')).toHaveTextContent('server unavailable')
    )
    expect(screen.queryByTestId('optimize-workflow-result')).not.toBeInTheDocument()
  })

  it('prefiles the reopen box with the current export', async () => {
    optimizeWorkflowMock.mockResolvedValue(verification())
    render(<OptimizeWorkflowPanel />)

    fireEvent.click(screen.getByTestId('optimize-workflow-load'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-workflow-reopen-input')).toHaveValue(
        JSON.stringify(verification().export, null, 2)
      )
    )
  })

  it('reopens the export and reports a fresh result as not stale', async () => {
    optimizeWorkflowMock.mockResolvedValue(verification())
    optimizeWorkflowReopenMock.mockResolvedValue(reopen())
    render(<OptimizeWorkflowPanel />)

    fireEvent.click(screen.getByTestId('optimize-workflow-load'))
    await waitFor(() => screen.getByTestId('optimize-workflow-result'))

    fireEvent.click(screen.getByTestId('optimize-workflow-reopen-btn'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-workflow-reopen-stale')).toHaveTextContent('Not stale')
    )
    expect(optimizeWorkflowReopenMock).toHaveBeenCalledWith(verification().export)
    expect(screen.getByTestId('optimize-workflow-reopen-refreshed')).toHaveTextContent(
      'alpha, flaky, protected'
    )
  })

  it('reports a stale export with its reasons and refreshed selection', async () => {
    optimizeWorkflowMock.mockResolvedValue(verification())
    optimizeWorkflowReopenMock.mockResolvedValue(
      reopen({
        stale: true,
        reasons: ['missing_cases', 'selection_changed'],
        selected_ids: ['alpha', 'ghost'],
        refreshed_selected_ids: ['alpha', 'flaky', 'protected'],
        missing_case_ids: ['ghost']
      })
    )
    render(<OptimizeWorkflowPanel />)

    fireEvent.click(screen.getByTestId('optimize-workflow-load'))
    await waitFor(() => screen.getByTestId('optimize-workflow-result'))

    fireEvent.click(screen.getByTestId('optimize-workflow-reopen-btn'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-workflow-reopen-stale')).toHaveTextContent(
        'Stale: missing_cases, selection_changed'
      )
    )
    expect(screen.getByTestId('optimize-workflow-reopen-result')).toHaveTextContent('ghost')
  })

  it('shows an error when the reopen body is not valid JSON', async () => {
    optimizeWorkflowMock.mockResolvedValue(verification())
    render(<OptimizeWorkflowPanel />)

    fireEvent.click(screen.getByTestId('optimize-workflow-load'))
    await waitFor(() => screen.getByTestId('optimize-workflow-result'))

    fireEvent.change(screen.getByTestId('optimize-workflow-reopen-input'), {
      target: { value: 'not json' }
    })
    fireEvent.click(screen.getByTestId('optimize-workflow-reopen-btn'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-workflow-reopen-error')).toBeInTheDocument()
    )
    expect(optimizeWorkflowReopenMock).not.toHaveBeenCalled()
  })

  it('shows an error when the server rejects a malformed export', async () => {
    optimizeWorkflowMock.mockResolvedValue(verification())
    optimizeWorkflowReopenMock.mockRejectedValue(new Error('malformed export'))
    render(<OptimizeWorkflowPanel />)

    fireEvent.click(screen.getByTestId('optimize-workflow-load'))
    await waitFor(() => screen.getByTestId('optimize-workflow-result'))

    fireEvent.click(screen.getByTestId('optimize-workflow-reopen-btn'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-workflow-reopen-error')).toHaveTextContent(
        'malformed export'
      )
    )
  })
})
