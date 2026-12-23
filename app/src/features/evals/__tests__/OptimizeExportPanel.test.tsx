/** OptimizeExportPanel: download suite + report, recheck for drift, offer refresh (#120). */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'

const exportMock = vi.fn()
const recheckMock = vi.fn()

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

const OptimizeExportPanel = (await import('../OptimizeExportPanel')).default

const report = { version: 1, kind: 'nimbus-optimization-report', selected_case_ids: ['a', 'b'] }

function type(testId: string, value: string) {
  fireEvent.change(screen.getByTestId(testId), { target: { value } })
}

describe('OptimizeExportPanel', () => {
  beforeEach(() => {
    exportMock.mockReset()
    recheckMock.mockReset()
    URL.createObjectURL = vi.fn(() => 'blob:x')
    URL.revokeObjectURL = vi.fn()
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  })

  it('downloads the suite and the report separately', async () => {
    exportMock.mockResolvedValue({ suite: { name: 'core-smoke' }, report })
    render(<OptimizeExportPanel />)
    type('export-suite', '{"name":"core","cases":[]}')
    type('export-selected', 'a, b')
    fireEvent.click(screen.getByTestId('export-btn'))
    await waitFor(() => expect(URL.createObjectURL).toHaveBeenCalledTimes(2))
    expect(exportMock).toHaveBeenCalledWith({
      suite: { name: 'core', cases: [] },
      selected_ids: ['a', 'b']
    })
  })

  it('rejects malformed JSON without calling the server', async () => {
    render(<OptimizeExportPanel />)
    type('export-suite', 'nope')
    fireEvent.click(screen.getByTestId('export-btn'))
    expect(await screen.findByTestId('export-error')).toHaveTextContent('not valid JSON')
    expect(exportMock).not.toHaveBeenCalled()
  })

  it('shows drift and refreshes without the missing cases', async () => {
    recheckMock.mockResolvedValue({
      stale: true,
      refresh_offered: true,
      reasons: ['missing_cases: b'],
      drift: { missing_cases: ['b'] },
      selected_case_ids: ['a', 'b']
    })
    exportMock.mockResolvedValue({ suite: { name: 'core-smoke' }, report })
    render(<OptimizeExportPanel />)
    type('export-suite', '{"name":"core","cases":[]}')
    type('export-report', JSON.stringify(report))
    fireEvent.click(screen.getByTestId('recheck-btn'))
    expect(await screen.findByText('missing_cases: b')).toBeInTheDocument()
    fireEvent.click(screen.getByTestId('refresh-btn'))
    await waitFor(() =>
      expect(exportMock).toHaveBeenCalledWith({
        suite: { name: 'core', cases: [] },
        selected_ids: ['a']
      })
    )
  })

  it('reports no drift', async () => {
    recheckMock.mockResolvedValue({
      stale: false,
      refresh_offered: false,
      reasons: [],
      drift: {},
      selected_case_ids: []
    })
    render(<OptimizeExportPanel />)
    type('export-suite', '{}')
    type('export-report', '{}')
    fireEvent.click(screen.getByTestId('recheck-btn'))
    expect(await screen.findByText(/No drift/)).toBeInTheDocument()
    expect(screen.queryByTestId('refresh-btn')).toBeNull()
  })
})
