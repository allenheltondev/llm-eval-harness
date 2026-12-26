import { useState, type FormEvent } from 'react'
import type { TrajectoryAnalysis, TrajectoryFilters } from '../api'

export const NO_FILTERS: TrajectoryFilters = { action_types: null, file: null, errors_only: false }

export interface TrajectoryFilterExportProps {
  counts: TrajectoryAnalysis['counts']
  share: TrajectoryAnalysis['share']
  onFilter: (filters: TrajectoryFilters) => void
  onSwap: () => void
  onCopyLink: () => void
  onExport: (format: 'json' | 'html') => void
}

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'
const buttonClass = 'rounded border border-border px-2 py-1'

/**
 * Filter, share and export (#126): filter both lanes by action type, file and
 * errors; swap sides; link to the authorized stored attempts (local
 * attachments stay out of the URL); export JSON or standalone HTML.
 */
export default function TrajectoryFilterExport({
  counts,
  share,
  onFilter,
  onSwap,
  onCopyLink,
  onExport
}: TrajectoryFilterExportProps) {
  const [types, setTypes] = useState('')
  const [file, setFile] = useState('')
  const [errorsOnly, setErrorsOnly] = useState(false)

  function apply(event: FormEvent) {
    event.preventDefault()
    const actionTypes = types
      .split(',')
      .map(type => type.trim())
      .filter(Boolean)
    onFilter({
      action_types: actionTypes.length > 0 ? actionTypes : null,
      file: file.trim() || null,
      errors_only: errorsOnly
    })
  }

  function reset() {
    setTypes('')
    setFile('')
    setErrorsOnly(false)
    onFilter(NO_FILTERS)
  }

  return (
    <section aria-label="Filter share and export" className="space-y-2 text-sm">
      <h3 className="font-medium">Filter, share and export</h3>
      <form className="flex flex-wrap items-end gap-2" onSubmit={apply}>
        <label className="flex flex-col gap-1">
          <span>Action types (comma separated)</span>
          <input
            className={inputClass}
            aria-label="Filter by action type"
            value={types}
            onChange={event => setTypes(event.target.value)}
          />
        </label>
        <label className="flex flex-col gap-1">
          <span>File (exact path)</span>
          <input
            className={inputClass}
            aria-label="Filter by file"
            value={file}
            onChange={event => setFile(event.target.value)}
          />
        </label>
        <label className="flex items-center gap-1">
          <input
            type="checkbox"
            checked={errorsOnly}
            onChange={event => setErrorsOnly(event.target.checked)}
          />
          Errors only
        </label>
        <button type="submit" className={buttonClass}>
          Apply filter
        </button>
        <button type="button" className={buttonClass} onClick={reset}>
          Reset filter
        </button>
      </form>
      <p data-testid="trajectory-counts">
        Showing {counts.left.filtered} of {counts.left.total} left events and{' '}
        {counts.right.filtered} of {counts.right.total} right events.
      </p>
      <div className="flex flex-wrap gap-2">
        <button type="button" className={buttonClass} onClick={onSwap}>
          Swap sides
        </button>
        <button type="button" className={buttonClass} onClick={onCopyLink}>
          Copy link
        </button>
        <button type="button" className={buttonClass} onClick={() => onExport('json')}>
          Export JSON
        </button>
        <button type="button" className={buttonClass} onClick={() => onExport('html')}>
          Export HTML
        </button>
      </div>
      {share && (
        <div role="status" className="space-y-1">
          {share.url ? (
            <label className="flex flex-col gap-1">
              <span>Link to the stored attempts</span>
              <input
                className={`${inputClass} w-full`}
                readOnly
                value={share.url}
                onFocus={event => event.target.select()}
              />
            </label>
          ) : (
            share.errors.map(error => <p key={error.code}>{error.message}</p>)
          )}
          {share.requires_reattachment && (
            <p>Attached traces are not in the link; reattach them after opening it.</p>
          )}
        </div>
      )}
    </section>
  )
}
