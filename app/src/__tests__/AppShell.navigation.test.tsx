/**
 * AppShell writes a page's own selection into the address bar: picking an
 * evaluation or a run (or clearing it) is a new route. The pages are stubbed
 * down to the callback they are handed -- their own behavior is their tests'.
 */

import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../features/evals/EvalsPage', () => ({
  default: ({
    onSelectEvaluation,
    compareIds,
    onCompare,
    optimizing,
    onOptimize
  }: {
    onSelectEvaluation: (id: string | null) => void
    compareIds: string[] | null
    onCompare: (ids: string[] | null) => void
    optimizing: boolean
    onOptimize: (open: boolean) => void
  }) => (
    <div>
      <span data-testid="compare-ids">{compareIds ? compareIds.join('+') : 'none'}</span>
      <span data-testid="optimizing">{String(optimizing)}</span>
      <button type="button" onClick={() => onOptimize(true)}>
        open optimize
      </button>
      <button type="button" onClick={() => onOptimize(false)}>
        close optimize
      </button>
      <button type="button" onClick={() => onCompare(['eval-1', 'eval-2'])}>
        compare evaluations
      </button>
      <button type="button" onClick={() => onCompare(null)}>
        close comparison
      </button>
      <button type="button" onClick={() => onSelectEvaluation('eval-7')}>
        pick evaluation
      </button>
      <button type="button" onClick={() => onSelectEvaluation(null)}>
        clear evaluation
      </button>
    </div>
  )
}))

vi.mock('../features/history/HistoryPage', () => ({
  default: ({ onSelectRun }: { onSelectRun: (id: string | null) => void }) => (
    <div>
      <button type="button" onClick={() => onSelectRun('run-3')}>
        pick run
      </button>
      <button type="button" onClick={() => onSelectRun(null)}>
        clear run
      </button>
    </div>
  )
}))

const { default: AppShell } = await import('../AppShell')

beforeEach(() => {
  window.history.replaceState(null, '', '/')
})

function go(hash: string) {
  act(() => {
    window.history.replaceState(null, '', `/${hash}`)
    window.dispatchEvent(new HashChangeEvent('hashchange'))
  })
}

describe('AppShell selection routes', () => {
  it('puts the picked evaluation in the address bar, and takes it out again', () => {
    render(<AppShell />)
    go('#/evals')

    fireEvent.click(screen.getByRole('button', { name: 'pick evaluation' }))
    expect(window.location.hash).toBe('#/evals/eval-7')

    fireEvent.click(screen.getByRole('button', { name: 'clear evaluation' }))
    expect(window.location.hash).toBe('#/evals')
  })

  it('puts a comparison in the address bar, and takes it out again', () => {
    render(<AppShell />)
    go('#/evals')
    expect(screen.getByTestId('compare-ids')).toHaveTextContent('none')

    fireEvent.click(screen.getByRole('button', { name: 'compare evaluations' }))
    expect(window.location.hash).toBe('#/evals/compare/eval-1,eval-2')
    expect(screen.getByTestId('compare-ids')).toHaveTextContent('eval-1+eval-2')

    fireEvent.click(screen.getByRole('button', { name: 'close comparison' }))
    expect(window.location.hash).toBe('#/evals')
    expect(screen.getByTestId('compare-ids')).toHaveTextContent('none')
  })

  it('opens a comparison from its link', () => {
    render(<AppShell />)

    go('#/evals/compare/a,b,c')

    expect(screen.getByTestId('compare-ids')).toHaveTextContent('a+b+c')
  })

  it('puts Optimize in the address bar, and takes it out again', () => {
    render(<AppShell />)
    go('#/evals')
    expect(screen.getByTestId('optimizing')).toHaveTextContent('false')

    fireEvent.click(screen.getByRole('button', { name: 'open optimize' }))
    expect(window.location.hash).toBe('#/evals/optimize')
    expect(screen.getByTestId('optimizing')).toHaveTextContent('true')

    fireEvent.click(screen.getByRole('button', { name: 'close optimize' }))
    expect(window.location.hash).toBe('#/evals')
    expect(screen.getByTestId('optimizing')).toHaveTextContent('false')
  })

  it('keeps Optimize open when the selection is cleared, as filtering the list does', () => {
    render(<AppShell />)
    go('#/evals/optimize')

    fireEvent.click(screen.getByRole('button', { name: 'clear evaluation' }))
    expect(window.location.hash).toBe('#/evals/optimize')

    fireEvent.click(screen.getByRole('button', { name: 'pick evaluation' }))
    expect(window.location.hash).toBe('#/evals/eval-7')
  })

  it('puts the picked run in the address bar, and takes it out again', () => {
    render(<AppShell />)
    go('#/history')

    fireEvent.click(screen.getByRole('button', { name: 'pick run' }))
    expect(window.location.hash).toBe('#/runs/run-3')

    fireEvent.click(screen.getByRole('button', { name: 'clear run' }))
    expect(window.location.hash).toBe('#/history')
  })
})

/**
 * AppNav's mobile menu (the collapsible top bar below 641px) holds its own
 * open state and does not close when a link is followed. AppShell closes it.
 */
describe('AppShell mobile menu', () => {
  function openMenu() {
    const toggle = screen.getByRole('button', { name: 'Toggle navigation' })
    fireEvent.click(toggle)
    expect(screen.getByRole('button', { name: 'Toggle navigation' })).toHaveAttribute(
      'aria-expanded',
      'true'
    )
  }

  function expectMenuClosed() {
    expect(screen.getByRole('button', { name: 'Toggle navigation' })).toHaveAttribute(
      'aria-expanded',
      'false'
    )
    expect(document.querySelector('.app-nav-collapse-open')).toBeNull()
  }

  async function follow(name: string) {
    const link = screen.getByRole('link', { name })
    await act(async () => {
      fireEvent.click(link)
      // jsdom follows the fragment link; the hash router hears hashchange.
      await new Promise(resolve => setTimeout(resolve, 0))
    })
  }

  it('closes after following a link to another page', async () => {
    render(<AppShell />)
    go('#/workbench')
    openMenu()

    await follow('History')

    expect(window.location.hash).toBe('#/history')
    await waitFor(() =>
      expect(screen.getByRole('link', { name: 'History' })).toHaveAttribute('aria-current', 'page')
    )
    expectMenuClosed()
  })

  it('closes after tapping the page already shown', async () => {
    render(<AppShell />)
    go('#/evals')
    openMenu()

    await follow('Evals')

    expectMenuClosed()
  })

  it('closes after tapping Workbench from a bare address, which changes no route', async () => {
    render(<AppShell />)
    openMenu()

    await follow('Workbench')

    expectMenuClosed()
  })

  it('closes when the route changes some other way (back, a page selection)', () => {
    render(<AppShell />)
    go('#/evals')
    openMenu()

    fireEvent.click(screen.getByRole('button', { name: 'pick evaluation' }))

    expectMenuClosed()
  })
})
