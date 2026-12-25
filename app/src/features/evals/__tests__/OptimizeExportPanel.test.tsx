/**
 * OptimizeExportPanel: export a smoke suite from selected cases, reopen a
 * report, check it for drift and offer a refresh (#120).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeRecheckResult, OptimizeReport, StoredSuite } from '../../../api'

const exportMock = vi.fn()
const recheckMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: { ...actual.api, optimize: { export: exportMock, recheck: recheckMock } }
  }
})

const OptimizeExportPanel = (await import('../OptimizeExportPanel')).default

const support: StoredSuite & { rubric?: string } = {
  name: 'support',
  run_config: { provider: 'bedrock', model_id: 'model-a' } as StoredSuite['run_config'],
  repeats: 2,
  pass_threshold: 0.7,
  cases: [
    { id: 'refund', input: 'Can I get a refund?', category: 'api' },
    { id: 'hours', input: 'Sunday hours?' },
    { id: 'shipping', input: 'Ship to Canada?' }
  ]
}

function report(overrides: Partial<OptimizeReport> = {}): OptimizeReport {
  return {
    version: 1,
    kind: 'nimbus-optimization-report',
    created_at: '2026-12-01T00:00:00+00:00',
    source: { name: 'support', fingerprint: 'fp', case_fingerprints: {} },
    selected_case_ids: ['refund', 'hours'],
    covered_tags: [],
    constraints: {},
    source_evaluation_ids: [],
    ...overrides
  }
}

function clean(overrides: Partial<OptimizeRecheckResult> = {}): OptimizeRecheckResult {
  return {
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
    selected_case_ids: ['refund', 'hours'],
    ...overrides
  }
}

function exportResult(ids: string[]) {
  return {
    suite: { name: 'support-smoke', cases: ids.map(id => ({ id, input: id })) },
    report: report({ selected_case_ids: ids })
  }
}

async function reopen(document: unknown) {
  const input = screen.getByTestId('optimize-reopen-file') as HTMLInputElement
  const file = new File([JSON.stringify(document)], 'report.json', { type: 'application/json' })
  fireEvent.change(input, { target: { files: [file] } })
  await waitFor(() => expect(screen.getByText(/selected case\(s\) from/)).toBeTruthy())
}

beforeEach(() => {
  exportMock.mockReset()
  recheckMock.mockReset()
  exportMock.mockResolvedValue(exportResult(['refund', 'hours']))
})

describe('OptimizeExportPanel', () => {
  it('says so when the history has no suites to export from', () => {
    render(<OptimizeExportPanel suites={[]} />)

    expect(screen.getByText('No suites in this history yet')).toBeTruthy()
  })

  it('exports the ticked cases in suite order, whatever order they were ticked in', async () => {
    render(<OptimizeExportPanel suites={[support]} />)

    fireEvent.click(screen.getByTestId('optimize-case-hours'))
    fireEvent.click(screen.getByTestId('optimize-case-refund'))
    fireEvent.click(screen.getByTestId('optimize-export-btn'))

    await waitFor(() => expect(exportMock).toHaveBeenCalledTimes(1))
    expect(exportMock.mock.calls[0][0]).toMatchObject({
      suite: support,
      selected_ids: ['refund', 'hours']
    })
    expect(await screen.findByTestId('optimize-download-suite')).toBeTruthy()
    expect(screen.getByTestId('optimize-download-report')).toBeTruthy()
  })

  it('sends required tags when they are typed', async () => {
    render(<OptimizeExportPanel suites={[support]} />)

    fireEvent.change(screen.getByTestId('optimize-tags'), { target: { value: 'billing, api' } })
    fireEvent.click(screen.getByTestId('optimize-case-refund'))
    fireEvent.click(screen.getByTestId('optimize-export-btn'))

    await waitFor(() => expect(exportMock).toHaveBeenCalled())
    expect(exportMock.mock.calls[0][0].required_tags).toEqual(['billing', 'api'])
  })

  it('shows a refusal from the server', async () => {
    exportMock.mockRejectedValueOnce(new Error('Not cases of this suite: nope (unknown_case)'))
    render(<OptimizeExportPanel suites={[support]} />)

    fireEvent.click(screen.getByTestId('optimize-case-refund'))
    fireEvent.click(screen.getByTestId('optimize-export-btn'))

    expect((await screen.findByTestId('optimize-export-error')).textContent).toContain(
      'unknown_case'
    )
  })

  it('says a reopened report is current when nothing has drifted', async () => {
    recheckMock.mockResolvedValueOnce(clean())
    render(<OptimizeExportPanel suites={[support]} />)

    await reopen(report())
    fireEvent.click(screen.getByTestId('optimize-recheck-btn'))

    expect(await screen.findByTestId('optimize-recheck-current')).toBeTruthy()
    expect(screen.queryByTestId('optimize-refresh-btn')).toBeNull()
    expect(recheckMock.mock.calls[0][0].suite).toEqual(support)
  })

  it('reports drift and refreshes the selection without the cases that went missing', async () => {
    recheckMock.mockResolvedValueOnce(
      clean({
        stale: true,
        refresh_offered: true,
        reasons: [
          { code: 'missing_cases', message: 'selected case(s) are no longer in the suite: hours' }
        ],
        drift: { ...clean().drift, missing_cases: ['hours'] }
      })
    )
    render(<OptimizeExportPanel suites={[support]} />)

    await reopen(report())
    fireEvent.click(screen.getByTestId('optimize-recheck-btn'))

    expect((await screen.findByTestId('optimize-recheck-stale')).textContent).toContain(
      'no longer in the suite: hours'
    )
    exportMock.mockResolvedValueOnce(exportResult(['refund']))
    fireEvent.click(screen.getByTestId('optimize-refresh-btn'))

    await waitFor(() => expect(exportMock).toHaveBeenCalledTimes(1))
    expect(exportMock.mock.calls[0][0].selected_ids).toEqual(['refund'])
  })

  it('refuses to check a report whose suite is not in this history', async () => {
    render(<OptimizeExportPanel suites={[support]} />)

    await reopen(report({ source: { name: 'elsewhere' } }))
    fireEvent.click(screen.getByTestId('optimize-recheck-btn'))

    expect((await screen.findByTestId('optimize-export-error')).textContent).toContain(
      'No stored suite named elsewhere'
    )
    expect(recheckMock).not.toHaveBeenCalled()
  })

  it('rejects a file that is not a JSON object', async () => {
    render(<OptimizeExportPanel suites={[support]} />)
    const input = screen.getByTestId('optimize-reopen-file') as HTMLInputElement
    const file = new File(['not json'], 'bad.json', { type: 'application/json' })

    fireEvent.change(input, { target: { files: [file] } })

    expect((await screen.findByTestId('optimize-export-error')).textContent).toContain(
      'bad.json is not a JSON optimization report'
    )
  })
})
