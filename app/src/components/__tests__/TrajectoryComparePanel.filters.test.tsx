/**
 * TrajectoryComparePanel filter/swap/share/export wiring (#126): the panel
 * applies the same engine as the CLI (`python -m nimbus.agentjobs.
 * trajectory_export`) — filter first, then swap — and renders the export
 * controls inside the comparison result. These tests drive the panel
 * through the controls and check the displayed comparison, the counts
 * line, the swap, the share link and the downloads.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { TrajectoryAttempt, TrajectoryComparison } from '../../api'

const compareMock = vi.fn()
const downloadMock = vi.fn<(filename: string, content: string, mime: string) => void>()
const writeTextMock = vi.fn<(text: string) => Promise<void>>()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: { ...actual.api.benchmarks, trajectoryCompare: compareMock }
    }
  }
})

vi.mock('../trajectoryExport', async importOriginal => {
  const actual = await importOriginal<typeof import('../trajectoryExport')>()
  return { ...actual, downloadTextFile: downloadMock }
})

const TrajectoryComparePanel = (await import('../TrajectoryComparePanel')).default

let clipboardDescriptor: PropertyDescriptor | undefined

beforeEach(() => {
  compareMock.mockReset()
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
})

function makeStep(overrides: Record<string, unknown>): Record<string, unknown> {
  return {
    index: 0,
    kind: 'read',
    source_id: 'step-1',
    model: null,
    credited: false,
    missing_fields: [],
    ...overrides
  }
}

function makeAttempt(
  attemptId: string,
  source: string,
  steps: Array<Record<string, unknown>>
): TrajectoryAttempt {
  return {
    source,
    evidence_level: 'step_summary',
    identity: { attempt_id: attemptId, task_id: 'task-1', arm: null, trial: null },
    starting_revision: 'abc123',
    outcome: { status: 'finished', outcome_class: 'success' },
    credited_step: null,
    steps,
    missing_fields: []
  } as unknown as TrajectoryAttempt
}

function makeComparison(): TrajectoryComparison {
  return {
    attempts: [
      makeAttempt('run-left', 'native_run', [
        makeStep({ index: 0, kind: 'read', path: 'src/app.ts', source_id: 'l1', status: 'ok' }),
        makeStep({
          index: 1,
          kind: 'edit',
          path: 'src/app.ts',
          source_id: 'l2',
          credited: true,
          status: 'ok'
        }),
        makeStep({
          index: 2,
          kind: 'command',
          target: 'npm test',
          source_id: 'l3',
          status: 'error',
          error: 'boom'
        })
      ]),
      makeAttempt('run-right', 'updraft_job', [
        makeStep({
          index: 0,
          kind: 'read',
          path: 'docs/readme.md',
          source_id: 'r1',
          status: 'ok'
        }),
        makeStep({ index: 1, kind: 'edit', source_id: 'r2', status: 'error', error: 'nope' })
      ])
    ],
    flags: [],
    metrics: [],
    paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] }
  } as unknown as TrajectoryComparison
}

async function renderPanel() {
  compareMock.mockResolvedValue(makeComparison())
  render(
    <TrajectoryComparePanel
      initialLeft={{ source: 'run', id: 'run-left' }}
      initialRight={{ source: 'run', id: 'run-right' }}
    />
  )
  fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
  await waitFor(() => expect(screen.getByTestId('trajectory-result')).toBeInTheDocument())
}

/** Normalized text content of a testId element. */
function textOf(testId: string): string {
  return (screen.getByTestId(testId).textContent ?? '').replace(/\s+/g, ' ').trim()
}

function attemptTestIds(): string[] {
  return screen
    .getAllByTestId(/^trajectory-attempt-/)
    .map(element => element.getAttribute('data-testid') ?? '')
}

describe('TrajectoryComparePanel filters (#126)', () => {
  it('shows the full totals before any filter is applied', async () => {
    await renderPanel()
    expect(textOf('trajectory-counts')).toBe('Left: 3 of 3 events · Right: 2 of 2 events')
  })

  it('filters both lanes by action type and narrows the rendered steps', async () => {
    await renderPanel()
    fireEvent.click(screen.getByTestId('trajectory-filter-type-read'))
    expect(textOf('trajectory-counts')).toBe('Left: 1 of 3 events · Right: 1 of 2 events')
    const left = screen.getByTestId('trajectory-attempt-run-left')
    expect(left.querySelectorAll('li')).toHaveLength(1)
    const right = screen.getByTestId('trajectory-attempt-run-right')
    expect(right.querySelectorAll('li')).toHaveLength(1)
  })

  it('filters both lanes by normalized file path', async () => {
    await renderPanel()
    fireEvent.change(screen.getByTestId('trajectory-filter-file'), {
      target: { value: 'src\\app.ts' }
    })
    expect(textOf('trajectory-counts')).toBe('Left: 2 of 3 events · Right: 0 of 2 events')
  })

  it('filters both lanes to errors only', async () => {
    await renderPanel()
    fireEvent.click(screen.getByTestId('trajectory-filter-errors'))
    expect(textOf('trajectory-counts')).toBe('Left: 1 of 3 events · Right: 1 of 2 events')
  })

  it('swaps the sides and recomputes the displayed counts', async () => {
    await renderPanel()
    fireEvent.click(screen.getByTestId('trajectory-swap'))
    expect(textOf('trajectory-swap')).toBe('Swap back')
    expect(attemptTestIds()[0]).toBe('trajectory-attempt-run-right')
    expect(textOf('trajectory-counts')).toBe('Left: 2 of 2 events · Right: 3 of 3 events')
  })

  it('resets filters and swap back to the full comparison', async () => {
    await renderPanel()
    fireEvent.click(screen.getByTestId('trajectory-filter-type-read'))
    fireEvent.click(screen.getByTestId('trajectory-swap'))
    expect(textOf('trajectory-counts')).toBe('Left: 1 of 2 events · Right: 1 of 3 events')

    fireEvent.click(screen.getByTestId('trajectory-filter-reset'))
    expect(textOf('trajectory-counts')).toBe('Left: 3 of 3 events · Right: 2 of 2 events')
    expect(textOf('trajectory-swap')).toBe('Swap sides')
    expect(attemptTestIds()[0]).toBe('trajectory-attempt-run-left')
  })

  it('exports the filtered comparison as redacted JSON through the same engine', async () => {
    await renderPanel()
    fireEvent.click(screen.getByTestId('trajectory-filter-type-read'))
    fireEvent.click(screen.getByTestId('trajectory-export-json'))
    expect(downloadMock).toHaveBeenCalledTimes(1)
    const [filename, content, mime] = downloadMock.mock.calls[0]
    expect(filename).toBe('trajectory-comparison.json')
    expect(mime).toBe('application/json')
    const parsed = JSON.parse(content) as Record<string, unknown>
    expect(parsed['counts']).toEqual({
      left: { filtered: 1, total: 3 },
      right: { filtered: 1, total: 2 }
    })
    expect(parsed['filters']).toEqual({
      action_types: ['read'],
      file: null,
      errors_only: false
    })
    const attempts = parsed['attempts'] as Array<Record<string, unknown>>
    expect((attempts[0]['steps'] as unknown[]).length).toBe(1)
  })

  it('exports the swapped comparison with the sides exchanged', async () => {
    await renderPanel()
    fireEvent.click(screen.getByTestId('trajectory-swap'))
    fireEvent.click(screen.getByTestId('trajectory-export-json'))
    const [, content] = downloadMock.mock.calls[0]
    const parsed = JSON.parse(content) as Record<string, unknown>
    const attempts = parsed['attempts'] as Array<Record<string, unknown>>
    const first = attempts[0]['identity'] as Record<string, unknown>
    expect(first['attempt_id']).toBe('run-right')
    expect(parsed['counts']).toEqual({
      left: { filtered: 2, total: 2 },
      right: { filtered: 3, total: 3 }
    })
  })

  it('copies a share link carrying only the stored ids and sources', async () => {
    await renderPanel()
    fireEvent.click(screen.getByTestId('trajectory-copy-link'))
    const url = textOf('trajectory-share-link')
    const parsed = new URL(url)
    expect(parsed.searchParams.get('left_id')).toBe('run-left')
    expect(parsed.searchParams.get('right_id')).toBe('run-right')
    expect(parsed.searchParams.get('left_source')).toBe('native_run')
    expect(parsed.searchParams.get('right_source')).toBe('updraft_job')
    expect(writeTextMock).toHaveBeenCalledWith(url)
    expect(screen.queryByTestId('trajectory-reattach-note')).toBeNull()
    expect(screen.queryByTestId('trajectory-share-error')).toBeNull()
  })
})
