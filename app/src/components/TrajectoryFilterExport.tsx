import { useState } from 'react'
import type { TrajectoryAnalysis } from '../api'

export interface TrajectoryFilters {
  actionType: string
  file: string
  errorsOnly: boolean
}

export const NO_FILTERS: TrajectoryFilters = { actionType: '', file: '', errorsOnly: false }

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm w-full'

/**
 * Filter, swap and export (#126): filter both lanes by action type, file and
 * errors; swap sides; download JSON or standalone HTML. Share links are not
 * offered: the app cannot yet open one.
 */
export default function TrajectoryFilterExport({
  applied,
  counts,
  onApply,
  onSwap,
  onExport
}: {
  applied: TrajectoryFilters
  counts: TrajectoryAnalysis['counts'] | null
  onApply: (filters: TrajectoryFilters) => void
  onSwap: () => void
  onExport: (format: 'json' | 'html') => void
}) {
  const [draft, setDraft] = useState(applied)
  return (
    <section aria-label="Filter share and export" className="space-y-2 text-sm">
      <h3 className="font-medium">Filter, swap and export</h3>
      <form
        className="space-y-2"
        onSubmit={event => {
          event.preventDefault()
          onApply(draft)
        }}
      >
        <label className="flex flex-col gap-1">
          <span>Action type</span>
          <input
            className={inputClass}
            aria-label="Filter by action type"
            value={draft.actionType}
            onChange={event => setDraft({ ...draft, actionType: event.target.value })}
          />
        </label>
        <label className="flex flex-col gap-1">
          <span>File (exact path)</span>
          <input
            className={inputClass}
            aria-label="Filter by file"
            value={draft.file}
            onChange={event => setDraft({ ...draft, file: event.target.value })}
          />
        </label>
        <label className="block">
          <input
            type="checkbox"
            checked={draft.errorsOnly}
            onChange={event => setDraft({ ...draft, errorsOnly: event.target.checked })}
          />{' '}
          Errors only
        </label>
        <div className="flex flex-wrap gap-3">
          <button type="submit" className="underline">
            Apply filter
          </button>
          <button
            type="button"
            className="underline"
            onClick={() => {
              setDraft(NO_FILTERS)
              onApply(NO_FILTERS)
            }}
          >
            Reset filter
          </button>
        </div>
      </form>
      {counts && (
        <p data-testid="trajectory-counts">
          Left: {counts.left.filtered} of {counts.left.total} events. Right: {counts.right.filtered}{' '}
          of {counts.right.total} events. Metrics cover the whole timeline.
        </p>
      )}
      <div className="flex flex-wrap gap-3">
        <button type="button" className="underline" onClick={onSwap}>
          Swap sides
        </button>
        <button type="button" className="underline" onClick={() => onExport('json')}>
          Export JSON
        </button>
        <button type="button" className="underline" onClick={() => onExport('html')}>
          Export HTML
        </button>
      </div>
    </section>
  )
}
