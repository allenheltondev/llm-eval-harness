/** The Benchmarks tab's comparison with production (#98). */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { report } from './fixtures'
import { comparison } from './productionFixture'

const listMock = vi.fn()
const getMock = vi.fn()
const productionMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: { list: listMock, get: getMock, production: productionMock },
      benches: { ...actual.api.benches, get: vi.fn().mockRejectedValue(new Error('no bench')) }
    }
  }
})

const { ApiError } = await import('../../../api')
const { default: ProductionCard, rateText, costText, minutes } = await import('../ProductionCard')
const { default: BenchmarksPage } = await import('../BenchmarksPage')
const { useBenchmarkStore, useProductionStore } = await import('../../../stores')

beforeEach(() => {
  listMock.mockReset()
  getMock.mockReset()
  productionMock.mockReset()
  useProductionStore.getState().clear()
  useBenchmarkStore.getState().clear()
})

describe('ProductionCard', () => {
  it('loads on request and shows both populations, flags and proposals', async () => {
    productionMock.mockResolvedValueOnce(comparison())
    render(<ProductionCard benchmarkId="pilot" />)
    expect(productionMock).not.toHaveBeenCalled()
    fireEvent.click(screen.getByTestId('production-load'))

    expect(await screen.findByTestId('production-caveat')).toHaveTextContent('not causal')
    expect(productionMock).toHaveBeenCalledWith('pilot', expect.anything())
    expect(screen.getByTestId('production-coverage')).toHaveTextContent('60%')
    const rows = within(screen.getByTestId('production-rows')).getAllByRole('row')
    expect(rows).toHaveLength(3)
    expect(rows[1]).toHaveTextContent('routine / model-x')
    expect(rows[1]).toHaveTextContent('Route')
    expect(rows[1]).toHaveTextContent('19/20 95% (85%–100%)')
    expect(rows[1]).toHaveTextContent('27/30 90%')
    expect(rows[1]).toHaveTextContent('Mostly tier-routed')
    expect(rows[1]).toHaveTextContent('$0.400 / $0.500 (28/30)')
    expect(rows[1]).toHaveTextContent('10.0m / 12.0m')
    expect(rows[2]).toHaveTextContent('complex / model-y')
    expect(rows[2]).toHaveTextContent('— / —')

    const routine = screen.getByTestId('proposal-routine')
    expect(routine).toHaveTextContent('model-z → model-x')
    expect(routine).toHaveTextContent('Proposed')
    expect(routine).toHaveTextContent('Advisory')
    expect(screen.getByTestId('rollback-routine')).toHaveTextContent('Roll back if')
    expect(screen.getByTestId('proposal-complex')).toHaveTextContent('— → — No route')
    expect(screen.getByTestId('production-proposals')).toHaveTextContent('Nothing here changes')
    expect(screen.getByTestId('production-warnings')).toHaveTextContent('no difficulty tier')
    expect(screen.getByTestId('production-load')).toHaveTextContent('Compare again')
  })

  it('says when there is nothing to compare', async () => {
    productionMock.mockResolvedValueOnce(comparison({ rows: [], proposals: [], warnings: [] }))
    render(<ProductionCard benchmarkId="pilot" />)
    fireEvent.click(screen.getByTestId('production-load'))
    expect(await screen.findByTestId('production-empty')).toBeInTheDocument()
    expect(screen.queryByTestId('production-proposals')).not.toBeInTheDocument()
    expect(screen.queryByTestId('production-warnings')).not.toBeInTheDocument()
  })

  it('shows an error', async () => {
    productionMock.mockRejectedValueOnce(
      new ApiError('Agent jobs are stored in the deployed table', {
        code: 'agent_jobs_unavailable',
        status: 400
      })
    )
    render(<ProductionCard benchmarkId="pilot" />)
    fireEvent.click(screen.getByTestId('production-load'))
    expect(await screen.findByTestId('production-error')).toHaveTextContent('deployed table')
  })

  it('shows nothing of another benchmark', async () => {
    productionMock.mockResolvedValueOnce(comparison())
    await useProductionStore.getState().load('other')
    render(<ProductionCard benchmarkId="pilot" />)
    expect(screen.queryByTestId('production-caveat')).not.toBeInTheDocument()
  })

  it('appears on the page for a benchmark with difficulty tiers', async () => {
    listMock.mockResolvedValueOnce({
      items: [
        {
          benchmark_id: 'pilot',
          arms: ['baseline'],
          task_count: 1,
          trials: 1,
          jobs: 1,
          first_finished_at: null,
          last_finished_at: null
        }
      ],
      window: { since: 's', until: 'u' },
      truncated: false
    })
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)
    expect(await screen.findByTestId('card-production')).toBeInTheDocument()
  })
})

describe('formatting', () => {
  it('shows a missing rate, cost or time as a dash', () => {
    expect(rateText(null)).toBe('—')
    expect(rateText({ rate: null, interval: null, successes: 0, trials: 0 })).toBe('—')
    expect(rateText({ rate: 0.5, interval: null, successes: 1, trials: 2 })).toBe('1/2 50%')
    expect(costText(undefined)).toBe('—')
    expect(costText({ mean: null, median: null, reported: 0, of: 3 })).toBe('—')
    expect(costText({ mean: 2, median: 2, reported: 3, of: 3 })).toBe('$2.00')
    expect(minutes(undefined)).toBe('—')
    expect(minutes({ mean: null, median: null, reported: 0, of: 1 })).toBe('—')
  })
})
