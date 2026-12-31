/**
 * TrajectoryExportControls (#126): filter checkboxes, file and error
 * filters with reset, side swap, a copyable share link that notes when a
 * local attachment must be reattached, and JSON/HTML downloads. The rules
 * themselves are tested in ./trajectoryExport.test.ts; these tests pin the
 * wiring between the controls and the engine.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import type { TrajectoryExportControlsProps, TrajectoryFilterState } from '../TrajectoryExportControls'

const downloadMock = vi.fn<(filename: string, content: string, mime: string) => void>()

vi.mock('../trajectoryExport', async importOriginal => {
  const actual = await importOriginal<typeof import('../trajectoryExport')>()
  return { ...actual, downloadTextFile: downloadMock }
})

const TrajectoryExportControls = (await import('../TrajectoryExportControls')).default
const { filterComparison } = await import('../trajectoryExport')

const EMPTY_FILTERS: TrajectoryFilterState = { actionTypes: [], file: '', errorsOnly: false }

const writeTextMock = vi.fn<(text: string) => Promise<void>>()
let clipboardDescriptor: PropertyDescriptor | undefined

beforeEach(() => {
  downloadMock.mockReset()
  writeTextMock.mockReset()
  writeTextMock.mockResolvedValue(undefined)
  clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
  Object.defineProperty(navigator, 'clipboard', {
    value: { writeText: writeTextMock },
    configurable: true,
    writable: true
  })
})

afterEach(() => {
  if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor)
  else Reflect.deleteProperty(navigator, 'clipboard')
  vi.unstubAllGlobals()
})

function storedDoc(): Record<string, unknown> {
  return {
    attempts: [
      { identity: { attempt_id: 'run 1' }, source: 'native_run', events: [] },
      { identity: { attempt_id: 'job/7' }, source: 'updraft_job', steps: [] }
    ],
    metrics: [],
    flags: []
  }
}

function eventsDoc(): Record<string, unknown> {
  return {
    attempts: [
      {
        identity: { attempt_id: 'run-1' },
        source: 'native_run',
        events: [
          { id: 'e1', type: 'read', path: 'a.ts', status: 'ok' },
          { id: 'e2', type: 'edit', path: 'b.ts', status: 'ok' }
        ]
      },
      {
        identity: { attempt_id: 'job-2' },
        source: 'updraft_job',
        steps: [
          { id: 's1', kind: 'read', status: 'ok' },
          { id: 's2', kind: 'edit', status: 'ok' }
        ]
      }
    ],
    metrics: [],
    flags: []
  }
}

interface ControlsOverrides {
  comparison?: unknown
  filters?: TrajectoryFilterState
  swapped?: boolean
  baseUrl?: string
}

function renderControls(overrides: ControlsOverrides = {}) {
  const onFiltersChange = vi.fn()
  const onToggleSwap = vi.fn()
  const onReset = vi.fn()
  const props: TrajectoryExportControlsProps = {
    comparison: overrides.comparison ?? storedDoc(),
    filters: overrides.filters ?? EMPTY_FILTERS,
    swapped: overrides.swapped ?? false,
    baseUrl: overrides.baseUrl,
    onFiltersChange,
    onToggleSwap,
    onReset
  }
  const view = render(<TrajectoryExportControls {...props} />)
  return {
    onFiltersChange,
    onToggleSwap,
    onReset,
    ...view,
    update: (next: ControlsOverrides) =>
      view.rerender(<TrajectoryExportControls {...props} {...next} />)
  }
}

/** Normalized text content of a testId element. */
function textOf(testId: string): string {
  return (screen.getByTestId(testId).textContent ?? '').replace(/\s+/g, ' ').trim()
}

describe('filter controls', () => {
  it('toggles action type checkboxes on and off', () => {
    const { onFiltersChange, update } = renderControls()
    fireEvent.click(screen.getByTestId('trajectory-filter-type-read'))
    expect(onFiltersChange).toHaveBeenCalledWith({
      actionTypes: ['read'],
      file: '',
      errorsOnly: false
    })

    update({ filters: { actionTypes: ['read'], file: '', errorsOnly: false } })
    expect(
      (screen.getByTestId('trajectory-filter-type-read') as HTMLInputElement).checked
    ).toBe(true)
    fireEvent.click(screen.getByTestId('trajectory-filter-type-read'))
    expect(onFiltersChange).toHaveBeenLastCalledWith({
      actionTypes: [],
      file: '',
      errorsOnly: false
    })
  })

  it('keeps the other checked types when toggling one', () => {
    const { onFiltersChange } = renderControls({
      filters: { actionTypes: ['edit'], file: '', errorsOnly: false }
    })
    fireEvent.click(screen.getByTestId('trajectory-filter-type-test'))
    expect(onFiltersChange).toHaveBeenCalledWith({
      actionTypes: ['edit', 'test'],
      file: '',
      errorsOnly: false
    })
  })

  it('applies the file filter through onFiltersChange', () => {
    const { onFiltersChange } = renderControls()
    fireEvent.change(screen.getByTestId('trajectory-filter-file'), {
      target: { value: 'src/app.ts' }
    })
    expect(onFiltersChange).toHaveBeenCalledWith({
      actionTypes: [],
      file: 'src/app.ts',
      errorsOnly: false
    })
  })

  it('applies the errors-only checkbox', () => {
    const { onFiltersChange, update } = renderControls()
    fireEvent.click(screen.getByTestId('trajectory-filter-errors'))
    expect(onFiltersChange).toHaveBeenCalledWith({
      actionTypes: [],
      file: '',
      errorsOnly: true
    })

    update({ filters: { actionTypes: [], file: '', errorsOnly: true } })
    expect(
      (screen.getByTestId('trajectory-filter-errors') as HTMLInputElement).checked
    ).toBe(true)
  })

  it('resets and swaps through the callbacks', () => {
    const { onReset, onToggleSwap, update } = renderControls()
    expect(textOf('trajectory-swap')).toBe('Swap sides')
    fireEvent.click(screen.getByTestId('trajectory-swap'))
    expect(onToggleSwap).toHaveBeenCalledTimes(1)

    update({ swapped: true })
    expect(textOf('trajectory-swap')).toBe('Swap back')

    fireEvent.click(screen.getByTestId('trajectory-filter-reset'))
    expect(onReset).toHaveBeenCalledTimes(1)
  })
})

describe('counts line', () => {
  it('shows filtered counts beside full totals when the comparison carries them', () => {
    renderControls({ comparison: filterComparison(eventsDoc(), { file: 'a.ts' }) })
    expect(textOf('trajectory-counts')).toBe('Left: 1 of 2 events · Right: 0 of 2 events')
  })

  it('hides the counts line for a comparison without counts', () => {
    renderControls({ comparison: eventsDoc() })
    expect(screen.queryByTestId('trajectory-counts')).toBeNull()
  })
})

describe('copy link', () => {
  it('copies a link carrying only the stored ids and sources', () => {
    renderControls({ baseUrl: 'https://app.example/compare' })
    fireEvent.click(screen.getByTestId('trajectory-copy-link'))
    const url =
      'https://app.example/compare?left_id=run+1&right_id=job%2F7&left_source=native_run&right_source=updraft_job'
    expect(textOf('trajectory-share-link')).toBe(url)
    expect(writeTextMock).toHaveBeenCalledWith(url)
    expect(screen.queryByTestId('trajectory-reattach-note')).toBeNull()
    expect(screen.queryByTestId('trajectory-share-error')).toBeNull()
  })

  it('falls back to the current location when no base url is given', () => {
    Reflect.deleteProperty(navigator, 'clipboard')
    renderControls()
    fireEvent.click(screen.getByTestId('trajectory-copy-link'))
    const url = textOf('trajectory-share-link')
    expect(url.startsWith(`${window.location.origin}${window.location.pathname}?`)).toBe(true)
    expect(url).toContain('left_id=run+1')
    expect(url).toContain('right_id=job%2F7')
    // No clipboard: the link is still shown, nothing is written.
    expect(writeTextMock).not.toHaveBeenCalled()
  })

  it('still shows the link when the clipboard write is rejected', async () => {
    writeTextMock.mockRejectedValue(new Error('denied'))
    renderControls({ baseUrl: 'https://app.example/compare' })
    fireEvent.click(screen.getByTestId('trajectory-copy-link'))
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(textOf('trajectory-share-link')).toContain('left_id=run+1')
  })

  it('notes when a local attachment must be reattached, keeping it out of the url', () => {
    const doc = storedDoc()
    const attempts = doc['attempts'] as Array<Record<string, unknown>>
    attempts[1]['attachment'] = { name: 'trace.json', content: 'local-bytes' }
    renderControls({ comparison: doc, baseUrl: 'https://app.example/compare' })
    fireEvent.click(screen.getByTestId('trajectory-copy-link'))
    expect(screen.getByTestId('trajectory-reattach-note')).toBeInTheDocument()
    const url = textOf('trajectory-share-link')
    expect(url).toContain('left_id=run+1')
    expect(url).not.toContain('trace.json')
    expect(url).not.toContain('local-bytes')
  })

  it('refuses a restricted side without leaking its identity', () => {
    const doc = storedDoc()
    const attempts = doc['attempts'] as Array<Record<string, unknown>>
    attempts[0]['accessible'] = false
    renderControls({ comparison: doc, baseUrl: 'https://app.example/compare' })
    fireEvent.click(screen.getByTestId('trajectory-copy-link'))
    const error = textOf('trajectory-share-error')
    expect(error).toBe('The left attempt is not available to you')
    expect(error).not.toContain('run 1')
    expect(screen.queryByTestId('trajectory-share-link')).toBeNull()
    expect(writeTextMock).not.toHaveBeenCalled()
  })

  it('builds a relative link when window is unavailable', () => {
    // Render while window exists (React reads window.event outside event
    // dispatch), then stub it away: the click handler still runs with the
    // event priority set, so defaultBaseUrl takes the no-window branch.
    renderControls()
    vi.stubGlobal('window', undefined)
    fireEvent.click(screen.getByTestId('trajectory-copy-link'))
    expect(textOf('trajectory-share-link').startsWith('?left_id=run+1')).toBe(true)
  })
})

describe('exports', () => {
  it('exports the comparison as redacted JSON', () => {
    const doc = { ...storedDoc(), note: 'password: hunter2' }
    renderControls({ comparison: doc })
    fireEvent.click(screen.getByTestId('trajectory-export-json'))
    expect(downloadMock).toHaveBeenCalledTimes(1)
    const [filename, content, mime] = downloadMock.mock.calls[0]
    expect(filename).toBe('trajectory-comparison.json')
    expect(mime).toBe('application/json')
    expect(content).toContain('[redacted]')
    expect(content).not.toContain('hunter2')
    expect(JSON.parse(content)['note']).toBe('[redacted]')
  })

  it('exports a standalone offline HTML document', () => {
    renderControls()
    fireEvent.click(screen.getByTestId('trajectory-export-html'))
    expect(downloadMock).toHaveBeenCalledTimes(1)
    const [filename, content, mime] = downloadMock.mock.calls[0]
    expect(filename).toBe('trajectory-comparison.html')
    expect(mime).toBe('text/html')
    expect(content.startsWith('<!DOCTYPE html>')).toBe(true)
    expect(content).not.toMatch(/https?:\/\//i)
    expect(content).not.toContain('<script')
    expect(content).toContain('run 1')
  })
})
