/**
 * Optimize: budgeted case selection with protected coverage (#117). Controls
 * for case count, estimated spend and serial runtime, plus pinned cases and
 * required tags; the preview lists the selected and omitted cases with
 * reasons and the totals. Reads `POST /evaluations/optimize-selection`; the
 * server decides the selection and explains every omission and refusal.
 */

import { useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader, EmptyState } from '@readysetcloud/ui'
import { api } from '../../api'
import type { OptimizeSelectionCandidate, OptimizeSelectionResult } from '../../api'

export interface OptimizeSelectionPanelProps {
  /** Candidate cases, built from the reliability analysis (#116). */
  candidates: OptimizeSelectionCandidate[]
}

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

/** Human labels for the omission/selection reason codes the server returns. */
const REASON_LABELS: Record<string, string> = {
  pinned: 'pinned',
  required_tag: 'required tag coverage',
  distinct_detections: 'distinct detections',
  unknown_cost: 'unknown cost under a spend limit',
  unknown_runtime: 'unknown runtime under a runtime limit',
  no_new_detections: 'no new detections (already covered)',
  over_max_cases: 'case-count limit reached',
  over_max_cost: 'spend limit reached',
  over_max_runtime: 'runtime limit reached'
}

function reasonLabel(reason: string): string {
  return REASON_LABELS[reason] ?? reason
}

function parseList(value: string): string[] {
  return value
    .split(',')
    .map(item => item.trim())
    .filter(Boolean)
}

function parseNumber(value: string): number | null {
  if (!value.trim()) return null
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : null
}

export default function OptimizeSelectionPanel({ candidates }: OptimizeSelectionPanelProps) {
  const [maxCases, setMaxCases] = useState('')
  const [maxCost, setMaxCost] = useState('')
  const [maxRuntime, setMaxRuntime] = useState('')
  const [pinned, setPinned] = useState('')
  const [requiredTags, setRequiredTags] = useState('')
  const [result, setResult] = useState<OptimizeSelectionResult | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function preview() {
    setLoading(true)
    setError(null)
    try {
      setResult(
        await api.evaluations.optimizeSelection({
          candidates,
          ...(parseNumber(maxCases) !== null ? { max_cases: parseNumber(maxCases) } : {}),
          ...(parseNumber(maxCost) !== null ? { max_cost_usd: parseNumber(maxCost) } : {}),
          ...(parseNumber(maxRuntime) !== null ? { max_runtime_s: parseNumber(maxRuntime) } : {}),
          ...(parseList(pinned).length ? { pinned_ids: parseList(pinned) } : {}),
          ...(parseList(requiredTags).length ? { required_tags: parseList(requiredTags) } : {})
        })
      )
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
  }

  return (
    <Card role="region" aria-labelledby="optimize-selection-heading">
      <CardHeader>
        <h2 id="optimize-selection-heading" className="card-title">
          Budgeted selection
        </h2>
      </CardHeader>
      <CardBody className="space-y-4">
        <p className="text-sm text-muted-foreground">
          Pick a smaller set of cases within a case-count, spend and serial-runtime budget.
          Pinned cases and required tags are protected first; the rest is chosen for the most
          additional distinct regression detections.
        </p>
        {candidates.length === 0 ? (
          <EmptyState
            title="No candidate cases"
            description="Run a suite comparison first; its cases will appear here."
          />
        ) : (
          <div className="flex flex-wrap items-end gap-3">
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Max cases</span>
              <input
                type="number"
                min="0"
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
                min="0"
                step="any"
                className={inputClass}
                data-testid="selection-max-cost"
                value={maxCost}
                onChange={event => setMaxCost(event.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Max serial runtime (s)</span>
              <input
                type="number"
                min="0"
                step="any"
                className={inputClass}
                data-testid="selection-max-runtime"
                value={maxRuntime}
                onChange={event => setMaxRuntime(event.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Pinned cases</span>
              <input
                type="text"
                className={inputClass}
                data-testid="selection-pinned"
                placeholder="case-a, case-b"
                value={pinned}
                onChange={event => setPinned(event.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Required tags</span>
              <input
                type="text"
                className={inputClass}
                data-testid="selection-required-tags"
                placeholder="billing, auth"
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
            <p className="text-sm font-medium">No selection fits these constraints.</p>
            <ul className="mt-1 space-y-1 text-sm">
              {result.reasons.map((reason, index) => (
                <li key={`${reason.code}-${index}`} data-testid={`selection-reason-${reason.code}`}>
                  {reason.message}
                </li>
              ))}
            </ul>
          </Alert>
        )}

        {result?.feasible && (
          <div className="space-y-4" data-testid="selection-preview">
            <p className="text-sm" data-testid="selection-totals">
              {result.totals.cases} case{result.totals.cases === 1 ? '' : 's'} selected ·{' '}
              {result.totals.cost_usd === null
                ? `spend unknown (${result.totals.unknown_cost_count} case(s) unpriced)`
                : `estimated spend $${result.totals.cost_usd}`}{' '}
              ·{' '}
              {result.totals.runtime_s === null
                ? `runtime unknown (${result.totals.unknown_runtime_count} case(s) unmeasured)`
                : `serial runtime ${result.totals.runtime_s}s`}{' '}
              · {result.totals.detections} distinct detection
              {result.totals.detections === 1 ? '' : 's'} covered
              {result.covered_tags.length > 0 ? ` · tags: ${result.covered_tags.join(', ')}` : ''}
            </p>

            {result.selected.length > 0 && (
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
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
                      <tr key={entry.id} data-testid={`selection-selected-${entry.id}`}>
                        <td className="py-1 pr-3 font-mono text-xs">{entry.id}</td>
                        <td className="py-1 pr-3">{reasonLabel(entry.reason)}</td>
                        <td className="py-1 pr-3">{entry.tags.join(', ') || '—'}</td>
                        <td className="py-1 pr-3">
                          {entry.cost_usd === null ? 'unknown' : `$${entry.cost_usd}`}
                        </td>
                        <td className="py-1">
                          {entry.runtime_s === null ? 'unknown' : `${entry.runtime_s}s`}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {result.omitted.length > 0 && (
              <div>
                <h3 className="text-sm font-medium">Omitted</h3>
                <ul className="mt-1 space-y-1 text-sm text-muted-foreground">
                  {result.omitted.map(entry => (
                    <li key={entry.id} data-testid={`selection-omitted-${entry.id}`}>
                      <span className="font-mono text-xs">{entry.id}</span> —{' '}
                      {reasonLabel(entry.reason)}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            <p className="text-xs text-muted-foreground" data-testid="selection-heuristic">
              {result.heuristic}
            </p>
          </div>
        )}
      </CardBody>
    </Card>
  )
}
