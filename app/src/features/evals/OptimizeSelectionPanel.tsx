/**
 * Optimize selection: set combined limits (case count, estimated spend, serial
 * runtime), pin cases and require tags, then preview the budgeted selection
 * (#117). Reads `POST /evaluations/optimize-selection`; the server decides the
 * selection and explains every selected and omitted case. An unknown cost or
 * runtime reads "unknown", never $0.
 */

import { useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader, EmptyState } from '@readysetcloud/ui'
import { api } from '../../api'
import type { OptimizeSelectionCandidate, OptimizeSelectionResult } from '../../api'
import { formatUsd } from '../../components/cost'

export interface OptimizeSelectionPanelProps {
  /** Candidate cases with their historical cost, runtime and detections (#116). */
  candidates: OptimizeSelectionCandidate[]
}

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

/** Seconds as shown everywhere here; `null` is unknown, never zero. */
function formatSeconds(value: number | null): string {
  if (value === null) return 'unknown'
  return `${Number(value.toFixed(2))} s`
}

/** Comma-separated input -> trimmed, non-empty entries. */
function parseList(value: string): string[] {
  return value
    .split(',')
    .map(entry => entry.trim())
    .filter(Boolean)
}

/** Empty input means the limit is unset; otherwise its numeric value. */
function parseLimit(value: string): number | undefined {
  const trimmed = value.trim()
  if (!trimmed) return undefined
  const parsed = Number(trimmed)
  return Number.isFinite(parsed) ? parsed : undefined
}

/** The totals line: every dimension, with unknowns counted, never priced as free. */
function totalsLine(result: OptimizeSelectionResult, candidateCount: number): string {
  const { totals } = result
  return [
    `${totals.cases} of ${candidateCount} cases`,
    `spend ${formatUsd(totals.cost_usd)}${
      totals.unknown_cost_count ? ` (${totals.unknown_cost_count} unknown)` : ''
    }`,
    `serial runtime ${formatSeconds(totals.runtime_s)}${
      totals.unknown_runtime_count ? ` (${totals.unknown_runtime_count} unknown)` : ''
    }`,
    `${totals.detections} distinct detection${totals.detections === 1 ? '' : 's'}`
  ].join(' · ')
}

export default function OptimizeSelectionPanel({ candidates }: OptimizeSelectionPanelProps) {
  const [maxCases, setMaxCases] = useState('')
  const [maxCostUsd, setMaxCostUsd] = useState('')
  const [maxRuntimeS, setMaxRuntimeS] = useState('')
  const [pinnedIds, setPinnedIds] = useState('')
  const [requiredTags, setRequiredTags] = useState('')
  const [result, setResult] = useState<OptimizeSelectionResult | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function preview() {
    setLoading(true)
    setError(null)
    const caseLimit = parseLimit(maxCases)
    const costLimit = parseLimit(maxCostUsd)
    const runtimeLimit = parseLimit(maxRuntimeS)
    const pins = parseList(pinnedIds)
    const tags = parseList(requiredTags)
    try {
      const selection = await api.evaluations.optimizeSelection({
        candidates,
        ...(caseLimit !== undefined ? { max_cases: caseLimit } : {}),
        ...(costLimit !== undefined ? { max_cost_usd: costLimit } : {}),
        ...(runtimeLimit !== undefined ? { max_runtime_s: runtimeLimit } : {}),
        ...(pins.length ? { pinned_ids: pins } : {}),
        ...(tags.length ? { required_tags: tags } : {})
      })
      setResult(selection)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
  }

  return (
    <Card role="region" aria-labelledby="selection-heading">
      <CardHeader>
        <h2 id="selection-heading" className="card-title">
          Budgeted case selection
        </h2>
      </CardHeader>
      <CardBody className="space-y-4">
        <p className="text-sm text-muted-foreground">
          Pick the cases that catch the most distinct past regressions within combined limits —
          case count, estimated spend and serial runtime. Pinned cases and required tags are
          honored first; constraints that cannot be honored are refused with reasons, never
          dropped.
        </p>
        {candidates.length === 0 ? (
          <EmptyState
            title="No candidate cases"
            description="Load case reliability history first; its cases appear here."
          />
        ) : (
          <div className="flex flex-wrap items-end gap-3">
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Max cases</span>
              <input
                type="number"
                min={0}
                step={1}
                className={inputClass}
                data-testid="selection-max-cases"
                value={maxCases}
                onChange={event => setMaxCases(event.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Max spend (USD)</span>
              <input
                type="number"
                min={0}
                step="any"
                className={inputClass}
                data-testid="selection-max-cost"
                value={maxCostUsd}
                onChange={event => setMaxCostUsd(event.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Max serial runtime (s)</span>
              <input
                type="number"
                min={0}
                step="any"
                className={inputClass}
                data-testid="selection-max-runtime"
                value={maxRuntimeS}
                onChange={event => setMaxRuntimeS(event.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Pinned case ids</span>
              <input
                type="text"
                placeholder="case-a, case-b"
                className={inputClass}
                data-testid="selection-pinned"
                value={pinnedIds}
                onChange={event => setPinnedIds(event.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Required tags</span>
              <input
                type="text"
                placeholder="smoke, billing"
                className={inputClass}
                data-testid="selection-required-tags"
                value={requiredTags}
                onChange={event => setRequiredTags(event.target.value)}
              />
            </label>
            <Button
              variant="secondary"
              size="sm"
              loading={loading}
              loadingLabel="Selecting…"
              data-testid="selection-preview-btn"
              onClick={() => void preview()}
            >
              Preview selection
            </Button>
          </div>
        )}

        {error && (
          <Alert variant="error" data-testid="selection-error">
            {error}
          </Alert>
        )}

        {result && !result.feasible && (
          <Alert variant="error" data-testid="selection-infeasible">
            <p className="font-medium">
              These constraints cannot be honored — nothing was selected.
            </p>
            <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
              {result.reasons.map((reason, index) => (
                <li key={`${reason.code}-${index}`} data-testid={`selection-reason-${reason.code}`}>
                  <span className="font-mono text-xs">{reason.code}</span> {reason.message}
                </li>
              ))}
            </ul>
          </Alert>
        )}

        {result?.feasible && (
          <div className="space-y-4" data-testid="selection-result">
            <p className="text-sm" data-testid="selection-totals">
              {totalsLine(result, candidates.length)}
            </p>

            {result.constraints.required_tags.length > 0 && (
              <p className="text-sm text-muted-foreground" data-testid="selection-covered-tags">
                Covered tags: {result.covered_tags.join(', ') || 'none'}
              </p>
            )}

            {result.selected.length === 0 ? (
              <p className="text-sm text-muted-foreground" data-testid="selection-empty">
                No case fits the current limits; every candidate is omitted below with its reason.
              </p>
            ) : (
              <div>
                <h3 className="text-sm font-medium">Selected</h3>
                <div className="mt-1 overflow-x-auto">
                  <table className="w-full text-sm" data-testid="selection-selected">
                    <thead>
                      <tr className="text-left">
                        <th className="py-1 pr-3">Case</th>
                        <th className="py-1 pr-3">Reason</th>
                        <th className="py-1 pr-3">Tags</th>
                        <th className="py-1 pr-3">Cost</th>
                        <th className="py-1">Runtime</th>
                      </tr>
                    </thead>
                    <tbody>
                      {result.selected.map(entry => (
                        <tr key={entry.id} data-testid={`selection-row-${entry.id}`}>
                          <td className="py-1 pr-3 font-mono text-xs">{entry.id}</td>
                          <td className="py-1 pr-3">{entry.reason}</td>
                          <td className="py-1 pr-3">{entry.tags.join(', ') || '—'}</td>
                          <td className="py-1 pr-3">{formatUsd(entry.cost_usd)}</td>
                          <td className="py-1">{formatSeconds(entry.runtime_s)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {result.omitted.length > 0 && (
              <div>
                <h3 className="text-sm font-medium">Omitted</h3>
                <ul
                  className="mt-1 space-y-1 text-sm text-muted-foreground"
                  data-testid="selection-omitted"
                >
                  {result.omitted.map(entry => (
                    <li key={entry.id} data-testid={`selection-omitted-${entry.id}`}>
                      <span className="font-mono text-xs">{entry.id}</span> {entry.reason}
                      {entry.limit ? ` (${entry.limit})` : ''}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {result.ignored && result.ignored.length > 0 && (
              <p className="text-xs text-muted-foreground" data-testid="selection-ignored">
                Ignored malformed candidates:{' '}
                {result.ignored.map(entry => `#${entry.index} (${entry.reason})`).join(', ')}
              </p>
            )}

            <p
              className="text-xs text-muted-foreground"
              data-testid="selection-heuristic"
              title="How the server chose the selection"
            >
              {result.heuristic}
            </p>
          </div>
        )}
      </CardBody>
    </Card>
  )
}
