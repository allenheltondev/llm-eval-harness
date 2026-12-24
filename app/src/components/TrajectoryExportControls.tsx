/**
 * Filter, swap, share and export controls for a trajectory comparison (#126).
 * The rules live in ./trajectoryExport (the browser mirror of the server
 * engine); this component only wires them to controls: action-type, file and
 * error filters with a reset, a side swap, a copyable link that notes when a
 * local attachment must be reattached, and JSON/HTML downloads.
 */

import { useState } from 'react'
import { Alert, Button } from '@readysetcloud/ui'
import {
  comparisonCounts,
  downloadTextFile,
  exportHtml,
  exportJson,
  shareLink,
  type ShareLinkResult
} from './trajectoryExport'

export interface TrajectoryFilterState {
  actionTypes: string[]
  file: string
  errorsOnly: boolean
}

export interface TrajectoryExportControlsProps {
  comparison: unknown
  filters: TrajectoryFilterState
  swapped: boolean
  onFiltersChange: (next: TrajectoryFilterState) => void
  onToggleSwap: () => void
  onReset: () => void
  baseUrl?: string
}

const ACTION_TYPES = ['read', 'edit', 'command', 'test'] as const

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

function defaultBaseUrl(): string {
  return typeof window === 'undefined' ? '' : window.location.origin + window.location.pathname
}

export default function TrajectoryExportControls({
  comparison,
  filters,
  swapped,
  onFiltersChange,
  onToggleSwap,
  onReset,
  baseUrl
}: TrajectoryExportControlsProps) {
  const [share, setShare] = useState<ShareLinkResult | null>(null)
  const counts = comparisonCounts(comparison)

  const set = (patch: Partial<TrajectoryFilterState>) => onFiltersChange({ ...filters, ...patch })

  function toggleType(type: string) {
    set({
      actionTypes: filters.actionTypes.includes(type)
        ? filters.actionTypes.filter(current => current !== type)
        : [...filters.actionTypes, type]
    })
  }

  function copyLink() {
    const result = shareLink(baseUrl ?? defaultBaseUrl(), comparison)
    setShare(result)
    if (result.ok && result.url && navigator.clipboard) {
      void navigator.clipboard.writeText(result.url).catch(() => undefined)
    }
  }

  return (
    <section
      className="space-y-2 rounded border border-border p-3"
      data-testid="trajectory-export-controls"
    >
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <span className="font-medium">Filter</span>
        {ACTION_TYPES.map(type => (
          <label key={type} className="flex items-center gap-1">
            <input
              type="checkbox"
              data-testid={`trajectory-filter-type-${type}`}
              checked={filters.actionTypes.includes(type)}
              onChange={() => toggleType(type)}
            />
            <span>{type}</span>
          </label>
        ))}
        <label className="flex items-center gap-1">
          <span>File</span>
          <input
            className={inputClass}
            data-testid="trajectory-filter-file"
            value={filters.file}
            placeholder="path/to/file"
            onChange={event => set({ file: event.target.value })}
          />
        </label>
        <label className="flex items-center gap-1">
          <input
            type="checkbox"
            data-testid="trajectory-filter-errors"
            checked={filters.errorsOnly}
            onChange={event => set({ errorsOnly: event.target.checked })}
          />
          <span>Errors only</span>
        </label>
        <Button variant="secondary" size="sm" data-testid="trajectory-filter-reset" onClick={onReset}>
          Reset
        </Button>
        <Button variant="secondary" size="sm" data-testid="trajectory-swap" onClick={onToggleSwap}>
          {swapped ? 'Swap back' : 'Swap sides'}
        </Button>
      </div>
      {counts && (
        <p className="text-sm text-muted-foreground" data-testid="trajectory-counts">
          Left: {counts.left.filtered} of {counts.left.total} events · Right: {counts.right.filtered} of{' '}
          {counts.right.total} events
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="secondary" size="sm" data-testid="trajectory-copy-link" onClick={copyLink}>
          Copy link
        </Button>
        <Button
          variant="secondary"
          size="sm"
          data-testid="trajectory-export-json"
          onClick={() => downloadTextFile('trajectory-comparison.json', exportJson(comparison), 'application/json')}
        >
          Export JSON
        </Button>
        <Button
          variant="secondary"
          size="sm"
          data-testid="trajectory-export-html"
          onClick={() => downloadTextFile('trajectory-comparison.html', exportHtml(comparison), 'text/html')}
        >
          Export HTML
        </Button>
      </div>
      {share && share.ok && share.url && (
        <p className="font-mono text-xs" data-testid="trajectory-share-link">
          {share.url}
        </p>
      )}
      {share && share.requires_reattachment && (
        <p className="text-sm text-muted-foreground" data-testid="trajectory-reattach-note">
          Local attachments are not included in the link; reattach the trace after opening it.
        </p>
      )}
      {share && !share.ok && (
        <Alert variant="error" data-testid="trajectory-share-error">
          {share.errors.map(error => error.message).join(' ')}
        </Alert>
      )}
    </section>
  )
}
