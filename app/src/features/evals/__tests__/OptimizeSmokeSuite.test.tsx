/**
 * OptimizeSmokeSuite: download a smoke suite and its report, reopen a saved
 * report, check it for drift and offer a refresh (#120).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeExportResult, OptimizeRecheckResult, OptimizeReport } from '../../../api'

const exportMock = vi.fn()
const recheckMock = vi.fn()
const downloadMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: {
        ...actual.api.evaluations,
        optimizeExport: exportMock,
        optimizeRecheck: recheckMock
      }
    }
  }
})

vi.mock('../optimizeDownload', async importOriginal => ({
  ...(await importOriginal<typeof import('../optimizeDownload')>()),
  downloadJson: downloadMock
}))

const OptimizeSmokeSuite = (await import('../OptimizeSmokeSuite')).default

const CASE_IDS = ['hours', 'refund', 'bye']

function exportResult(selected: string[] = ['hours', 'refund']): OptimizeExportResult {
  const report: OptimizeReport = {
    version: 1,
    kind: 'nimbus-optimization-report',
    created_at: '2026-12-25T00:00:00Z',
    source: { name: 'support', fingerprint: 'abc', case_fingerprints: {} },
    selected_case_ids: selected,
    covered_tags: [],
    constraints: {},
    source_evaluation_ids: ['eval-cand']
  }
  return {
    suite: { name: 'support-smoke', cases: selected.map(id => ({ id })) },
    report
  }
}

function saved(selected: string[] = ['hours', 'refund']): OptimizeReport {
  return exportResult(selected).report
}

function upload(report: unknown, name = 'support-smoke.report.json') {
  const text = typeof report === 'string' ? report : JSON.stringify(report)
  const file = new File([text], name, { type: 'application/json' })
  fireEvent.change(screen.getByTestId('optimize-report-file'), { target: { files: [file] } })
}

function renderSection(overrides: Partial<Parameters<typeof OptimizeSmokeSuite>[0]> = {}) {
  return render(<OptimizeSmokeSuite evaluationId="eval-cand" caseIds={CASE_IDS} {...overrides} />)
}

beforeEach(() => {
  exportMock.mockReset()
  recheckMock.mockReset()
  downloadMock.mockReset()
})

describe('OptimizeSmokeSuite: download', () => {
  it('downloads the chosen cases as a smoke suite and its report', async () => {
    exportMock.mockResolvedValue(exportResult())
    renderSection()
    fireEvent.click(screen.getByTestId('optimize-case-bye'))
    fireEvent.click(screen.getByTestId('optimize-export-btn'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-export-status')).toHaveTextContent(
        'Downloaded support-smoke.json'
      )
    )
    expect(exportMock).toHaveBeenCalledWith({
      evaluation_id: 'eval-cand',
      selected_ids: ['hours', 'refund']
    })
    expect(downloadMock).toHaveBeenCalledWith('support-smoke.json', exportResult().suite)
    expect(downloadMock).toHaveBeenCalledWith('support-smoke.report.json', exportResult().report)
  })

  it('sends the required tags it was given, and nothing when there are none', async () => {
    exportMock.mockResolvedValue(exportResult())
    renderSection()
    fireEvent.change(screen.getByTestId('optimize-required-tags'), {
      target: { value: ' ui , api,' }
    })
    fireEvent.click(screen.getByTestId('optimize-export-btn'))

    await waitFor(() => expect(exportMock).toHaveBeenCalled())
    expect(exportMock).toHaveBeenLastCalledWith({
      evaluation_id: 'eval-cand',
      selected_ids: CASE_IDS,
      required_tags: ['ui', 'api']
    })
  })

  it('cannot download with no case chosen', () => {
    renderSection()
    for (const id of CASE_IDS) fireEvent.click(screen.getByTestId(`optimize-case-${id}`))

    expect(screen.getByTestId('optimize-export-btn')).toBeDisabled()
  })

  it('shows the server refusal instead of downloading', async () => {
    exportMock.mockRejectedValue(new Error('not cases of this suite: nope'))
    renderSection()
    fireEvent.click(screen.getByTestId('optimize-export-btn'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-smoke-error')).toHaveTextContent(
        'not cases of this suite'
      )
    )
    expect(downloadMock).not.toHaveBeenCalled()
  })
})

describe('OptimizeSmokeSuite: reopen and check', () => {
  it('says a report that still matches is current', async () => {
    recheckMock.mockResolvedValue({
      stale: false,
      refresh_offered: false,
      reasons: [],
      drift: {
        changed_cases: [],
        missing_cases: [],
        lost_tag_coverage: [],
        newly_missed_regressions: [],
        missing_source_configuration: []
      },
      selected_case_ids: ['hours', 'refund']
    } satisfies OptimizeRecheckResult)
    renderSection()
    upload(saved())
    await waitFor(() => expect(screen.getByTestId('optimize-report-name')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('optimize-recheck-btn'))

    await waitFor(() =>
      expect(screen.getByTestId('optimize-current')).toHaveTextContent('2 selected case(s)')
    )
    expect(recheckMock).toHaveBeenCalledWith({
      evaluation_id: 'eval-cand',
      report: saved()
    })
  })

  it('lists each kind of drift and offers a refresh that drops the missing cases', async () => {
    recheckMock.mockResolvedValue({
      stale: true,
      refresh_offered: true,
      reasons: [
        { code: 'changed_cases', message: 'selected cases changed since the report: hours' },
        { code: 'missing_cases', message: 'selected cases are no longer in the suite: refund' }
      ],
      drift: {
        changed_cases: ['hours'],
        missing_cases: ['refund'],
        lost_tag_coverage: [],
        newly_missed_regressions: [],
        missing_source_configuration: []
      },
      selected_case_ids: ['hours', 'refund']
    } satisfies OptimizeRecheckResult)
    exportMock.mockResolvedValue(exportResult(['hours']))
    renderSection({ referenceArm: 'reference', candidateArm: 'candidate' })
    upload(saved())
    await waitFor(() => expect(screen.getByTestId('optimize-report-name')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('optimize-recheck-btn'))

    await waitFor(() => expect(screen.getByTestId('optimize-drift')).toBeInTheDocument())
    expect(screen.getByTestId('optimize-drift-changed_cases')).toHaveTextContent('hours')
    expect(screen.getByTestId('optimize-drift-missing_cases')).toHaveTextContent('refund')
    expect(recheckMock).toHaveBeenCalledWith({
      evaluation_id: 'eval-cand',
      report: saved(),
      reference_arm: 'reference',
      candidate_arm: 'candidate'
    })

    fireEvent.click(screen.getByTestId('optimize-refresh-btn'))
    await waitFor(() => expect(downloadMock).toHaveBeenCalledTimes(2))
    expect(exportMock).toHaveBeenLastCalledWith({
      evaluation_id: 'eval-cand',
      selected_ids: ['hours']
    })
  })

  it('sends the tags typed in place of the report’s own', async () => {
    recheckMock.mockResolvedValue({
      stale: false,
      refresh_offered: false,
      reasons: [],
      drift: {
        changed_cases: [],
        missing_cases: [],
        lost_tag_coverage: [],
        newly_missed_regressions: [],
        missing_source_configuration: []
      },
      selected_case_ids: ['hours', 'refund']
    } satisfies OptimizeRecheckResult)
    renderSection()
    fireEvent.change(screen.getByTestId('optimize-required-tags'), {
      target: { value: 'billing' }
    })
    upload(saved())
    await waitFor(() => expect(screen.getByTestId('optimize-report-name')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('optimize-recheck-btn'))

    await waitFor(() => expect(recheckMock).toHaveBeenCalled())
    expect(recheckMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ required_tags: ['billing'] })
    )
  })

  it('refuses a file that is not JSON, and disables the check until a report loads', async () => {
    renderSection()
    expect(screen.getByTestId('optimize-recheck-btn')).toBeDisabled()
    upload('{ not json', 'broken.json')

    await waitFor(() =>
      expect(screen.getByTestId('optimize-smoke-error')).toHaveTextContent(
        'broken.json is not a JSON file'
      )
    )
    expect(screen.getByTestId('optimize-recheck-btn')).toBeDisabled()
    expect(recheckMock).not.toHaveBeenCalled()
  })
})
