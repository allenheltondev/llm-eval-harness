import { useState, type FormEvent } from 'react'
import { Button } from '@readysetcloud/ui'
import type { TrajectoryAnalysis } from '../api'

export interface TrajectoryFilters {
  actionType: string
  file: string
  errorsOnly: boolean
}

export const NO_FILTERS: TrajectoryFilters = { actionType: '', file: '', errorsOnly: false }

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm w-full'

function download(name: string, type: string, content: string) {
  const url = URL.createObjectURL(new Blob([content], { type }))
  const link = document.createElement('a')
  link.href = url
  link.download = name
  document.body.appendChild(link)
  link.click()
  link.remove()
  URL.revokeObjectURL(url)
}

/**
 * Filter, swap and export (#126): filter both lanes by action type, file and
 * errors; swap sides; download the server's redacted JSON or standalone HTML.
 */
export default function TrajectoryFilterExport({
  actionTypes,
  counts,
  exports,
  onFilter,
  onSwap
}: {
  actionTypes: string[]
  counts: TrajectoryAnalysis['counts']
  exports: TrajectoryAnalysis['exports']
  onFilter: (filters: TrajectoryFilters) => void
  onSwap: () => void
}) {
  const [draft, setDraft] = useState(NO_FILTERS)

  function apply(event: FormEvent) {
    event.preventDefault()
    onFilter(draft)
  }

  return (
    <section aria-label="Filter share and export" className="space-y-2 text-sm">
      <h3 className="font-medium">Filter, share and export</h3>
      <form className="grid grid-cols-1 gap-2 md:grid-cols-2" onSubmit={apply}>
        <label className="flex flex-col gap-1">
          <span>Action type</span>
          <select
            className={inputClass}
            aria-label="Filter by action type"
            value={draft.actionType}
            onChange={event => setDraft({ ...draft, actionType: event.target.value })}
          >
            <option value="">All action types</option>
            {actionTypes.map(type => (
              <option key={type} value={type}>
                {type}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <span>File</span>
          <input
            className={inputClass}
            aria-label="Filter by file"
            value={draft.file}
            onChange={event => setDraft({ ...draft, file: event.target.value })}
          />
        </label>
        <label className="flex items-center gap-2">
          <input
            type="checkbox"
            checked={draft.errorsOnly}
            onChange={event => setDraft({ ...draft, errorsOnly: event.target.checked })}
          />
          Errors only
        </label>
        <div className="flex flex-wrap gap-2">
          <Button type="submit" variant="secondary" size="sm">
            Apply filter
          </Button>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            onClick={() => {
              setDraft(NO_FILTERS)
              onFilter(NO_FILTERS)
            }}
          >
            Reset filter
          </Button>
        </div>
      </form>
      <p data-testid="trajectory-counts">
        Left: showing {counts.left.filtered} of {counts.left.total} events. Right: showing{' '}
        {counts.right.filtered} of {counts.right.total} events.
      </p>
      <div className="flex flex-wrap gap-2">
        <Button type="button" variant="secondary" size="sm" onClick={onSwap}>
          Swap sides
        </Button>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          onClick={() => download('trajectory-comparison.json', 'application/json', exports.json)}
        >
          Export JSON
        </Button>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          onClick={() => download('trajectory-comparison.html', 'text/html', exports.html)}
        >
          Export HTML
        </Button>
        <Button type="button" variant="secondary" size="sm" disabled>
          Copy link
        </Button>
      </div>
      <p className="text-muted-foreground">
        Share links are not available in the web app yet. Export to share a comparison.
      </p>
    </section>
  )
}
