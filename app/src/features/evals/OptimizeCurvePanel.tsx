/**
 * The savings curve (#119): cost or serial runtime against historical detection
 * across budgets, with the full suite. The chart, the table and the selected
 * point's cases all read one `POST /evaluations/optimize-curve` response, so
 * they cannot disagree. Changing pins recomputes every point under the same
 * budgets, required tags and split.
 */

import { useRef, useState } from 'react'
import { Alert, Button } from '@readysetcloud/ui'
import { api } from '../../api'
import type { SavingsBudget, SavingsCurve, SavingsCurveParams, SavingsPoint } from '../../api'
import { COST_ESTIMATE_NOTE, formatUsd } from '../../components/cost'
import { useWidth } from '../benchmarks/charts'

/** What has been shown per suite: the first inputs, and whether they were then changed. */
export type SuiteViews = Map<string, { first: string; tuned: boolean }>

export interface OptimizeCurvePanelProps {
  suiteName: string
  caseIds: string[]
  referenceArm: string
  candidateArm: string
  since: string
  until: string
  execution?: 'cloud'
  views: SuiteViews
}

type Axis = 'cost_usd' | 'runtime_s'

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'
const AXIS_LABEL: Record<Axis, string> = {
  cost_usd: 'Estimated cost',
  runtime_s: 'Serial runtime'
}

function formatRuntime(value: number | null): string {
  return value === null ? 'unknown' : `${Number(value.toFixed(1))} s`
}

function formatAxis(axis: Axis, value: number | null): string {
  return axis === 'cost_usd' ? formatUsd(value) : formatRuntime(value)
}

function formatDetection({ detected, total, rate }: SavingsPoint['detection']): string {
  return rate === null ? '—' : `${detected}/${total} (${Math.round(rate * 100)}%)`
}

const pointName = (label: string) => (label === 'full_suite' ? 'Full suite' : label)

const splitList = (text: string) =>
  text
    .split(',')
    .map(part => part.trim())
    .filter(Boolean)

/** One point per number, per kind of limit; `null` when any entry is not a valid limit. */
function parseBudgets(cases: string, cost: string, runtime: string): SavingsBudget[] | null {
  const budgets: SavingsBudget[] = []
  const kinds = [
    ['max_cases', cases],
    ['max_cost_usd', cost],
    ['max_runtime_s', runtime]
  ] as const
  for (const [key, text] of kinds) {
    for (const value of new Set(splitList(text).map(Number))) {
      if (!Number.isFinite(value) || value < 0) return null
      if (key === 'max_cases' && !Number.isInteger(value)) return null
      budgets.push({ [key]: value })
    }
  }
  return budgets
}

interface ChartProps {
  points: SavingsPoint[]
  axis: Axis
  selected: string | null
  onSelect: (label: string) => void
}

function SavingsChart({ points, axis, selected, onSelect }: ChartProps) {
  const { ref, width } = useWidth()
  const plotted = points
    .flatMap(point => {
      const x = point[axis]
      const y = point.detection.rate
      return point.feasible && x !== null && y !== null ? [{ point, x, y }] : []
    })
    .sort((a, b) => a.x - b.x || a.y - b.y)
  const height = 240
  const left = 44
  const right = 16
  const top = 12
  const bottom = 40
  const maxX = Math.max(0, ...plotted.map(entry => entry.x)) || 1
  const x = (value: number) => left + (value / maxX) * Math.max(40, width - left - right)
  const y = (rate: number) => top + (1 - rate) * (height - top - bottom)

  return (
    <div ref={ref}>
      <svg
        width={width}
        height={height}
        role="group"
        aria-label={`${AXIS_LABEL[axis]} against historical detection`}
        className="block"
        data-testid="curve-chart"
      >
        {[0, 0.5, 1].map(tick => (
          <g key={tick}>
            <line
              x1={left}
              x2={width - right}
              y1={y(tick)}
              y2={y(tick)}
              stroke="rgb(var(--border))"
            />
            <text
              x={left - 6}
              y={y(tick) + 4}
              textAnchor="end"
              fontSize={11}
              fill="rgb(var(--muted-foreground))"
            >
              {tick * 100}%
            </text>
          </g>
        ))}
        {[0, maxX].map((tick, index) => (
          <text
            key={index}
            x={x(tick)}
            y={height - 22}
            textAnchor={index === 0 ? 'start' : 'end'}
            fontSize={11}
            fill="rgb(var(--muted-foreground))"
          >
            {formatAxis(axis, tick)}
          </text>
        ))}
        <text
          x={(left + width - right) / 2}
          y={height - 6}
          textAnchor="middle"
          fontSize={11}
          fill="rgb(var(--muted-foreground))"
        >
          {AXIS_LABEL[axis]}
        </text>
        <polyline
          fill="none"
          stroke="rgb(var(--muted-foreground))"
          points={plotted.map(entry => `${x(entry.x)},${y(entry.y)}`).join(' ')}
        />
        {plotted.map(({ point, x: value, y: rate }) => {
          const active = point.label === selected
          const name = `${pointName(point.label)}: ${formatAxis(axis, value)}, detection ${formatDetection(point.detection)}`
          const mark = {
            fill: active ? 'rgb(var(--foreground))' : 'rgb(var(--surface))',
            stroke: 'rgb(var(--foreground))',
            strokeWidth: 2
          }
          return (
            <g
              key={point.label}
              role="button"
              tabIndex={0}
              aria-label={name}
              aria-pressed={active}
              className="cursor-pointer"
              onClick={() => onSelect(point.label)}
              onKeyDown={event => {
                if (event.key !== 'Enter' && event.key !== ' ') return
                event.preventDefault()
                onSelect(point.label)
              }}
            >
              <title>{name}</title>
              {point.label === 'full_suite' ? (
                <rect x={x(value) - 6} y={y(rate) - 6} width={12} height={12} {...mark} />
              ) : (
                <circle cx={x(value)} cy={y(rate)} r={6} {...mark} />
              )}
            </g>
          )
        })}
      </svg>
    </div>
  )
}

export default function OptimizeCurvePanel({
  suiteName,
  caseIds,
  referenceArm,
  candidateArm,
  since,
  until,
  execution,
  views
}: OptimizeCurvePanelProps) {
  const [splitAt, setSplitAt] = useState('')
  const [caseBudgets, setCaseBudgets] = useState(() =>
    [...new Set([0.25, 0.5, 0.75].map(share => Math.max(1, Math.round(caseIds.length * share))))]
      .sort((a, b) => a - b)
      .join(', ')
  )
  const [costBudgets, setCostBudgets] = useState('')
  const [runtimeBudgets, setRuntimeBudgets] = useState('')
  const [tagText, setTagText] = useState('')
  const [pins, setPins] = useState<string[]>([])
  const [axis, setAxis] = useState<Axis>('cost_usd')
  const [shown, setShown] = useState<{ scope: string; sig: string; curve: SavingsCurve } | null>(
    null
  )
  const [selected, setSelected] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const latestRequest = useRef(0)

  const scope = JSON.stringify([referenceArm, candidateArm, since, until, execution])
  const budgets = parseBudgets(caseBudgets, costBudgets, runtimeBudgets)
  const inputs = {
    suite_name: suiteName,
    reference_arm: referenceArm,
    candidate_arm: candidateArm,
    split_at: splitAt,
    ...(since ? { since: new Date(since).toISOString() } : {}),
    ...(until ? { until: new Date(until).toISOString() } : {}),
    ...(execution ? { execution } : {}),
    budgets: budgets ?? [],
    pinned_ids: pins.filter(id => caseIds.includes(id)).sort(),
    required_tags: splitList(tagText)
  }
  const sig = JSON.stringify(inputs)
  // A response for other arms or another window is never shown.
  const current = shown?.scope === scope ? shown : null
  const curve = current?.curve ?? null
  const point = curve?.points.find(entry => entry.label === selected) ?? null

  async function compute() {
    if (!splitAt || !budgets) return
    const requestId = ++latestRequest.current
    const seen = views.get(suiteName)
    const body: SavingsCurveParams = {
      ...inputs,
      request_id: requestId,
      tuned_on_heldout: Boolean(seen && (seen.tuned || seen.first !== sig))
    }
    setLoading(true)
    setError(null)
    try {
      const result = await api.evaluations.optimizeCurve(body)
      // Refuse a response a newer request has superseded.
      if (result.request_id < latestRequest.current) return
      const before = views.get(suiteName)
      views.set(suiteName, {
        first: before?.first ?? sig,
        tuned: Boolean(before?.tuned) || body.tuned_on_heldout
      })
      setShown({ scope, sig, curve: result })
      setLoading(false)
    } catch (caught) {
      if (requestId !== latestRequest.current) return
      setShown(null)
      setError(caught instanceof Error ? caught.message : String(caught))
      setLoading(false)
    }
  }

  function togglePin(id: string) {
    setPins(before => (before.includes(id) ? before.filter(pin => pin !== id) : [...before, id]))
  }

  const field = (label: string, value: string, set: (v: string) => void, testId: string) => (
    <label className="flex flex-col gap-1 text-sm">
      <span className="font-medium">{label}</span>
      <input
        className={inputClass}
        data-testid={testId}
        value={value}
        onChange={event => set(event.target.value)}
      />
    </label>
  )

  return (
    <section aria-labelledby="curve-heading" className="space-y-3 border-t border-border pt-4">
      <h3 id="curve-heading" className="text-sm font-medium">
        Savings curve
      </h3>
      <p className="text-sm text-muted-foreground">
        Each budget picks cases from evaluations before the split date and is measured on those from
        that date on. Separate values with commas; each value is one point.
      </p>
      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Split date</span>
          <input
            type="date"
            className={inputClass}
            data-testid="curve-split"
            value={splitAt}
            onChange={event => setSplitAt(event.target.value)}
          />
        </label>
        {field('Case budgets', caseBudgets, setCaseBudgets, 'curve-case-budgets')}
        {field('Cost budgets ($)', costBudgets, setCostBudgets, 'curve-cost-budgets')}
        {field('Runtime budgets (s)', runtimeBudgets, setRuntimeBudgets, 'curve-runtime-budgets')}
        {field('Required tags (categories)', tagText, setTagText, 'curve-tags')}
      </div>
      <fieldset className="flex flex-wrap gap-3 text-sm">
        <legend className="font-medium">Pinned cases</legend>
        {caseIds.map(id => (
          <label key={id} className="flex items-center gap-1">
            <input type="checkbox" checked={pins.includes(id)} onChange={() => togglePin(id)} />
            <span className="font-mono text-xs">{id}</span>
          </label>
        ))}
      </fieldset>
      <div className="flex flex-wrap items-center gap-3">
        <Button
          variant="secondary"
          size="sm"
          disabled={!splitAt || !budgets}
          data-testid="curve-compute"
          onClick={() => void compute()}
        >
          {curve ? 'Recompute' : 'Plot savings curve'}
        </Button>
        {loading && <span role="status">Computing…</span>}
        {!budgets && (
          <span className="text-sm" role="alert">
            Budgets must be numbers of zero or more; case budgets must be whole.
          </span>
        )}
        {curve && current?.sig !== sig && (
          <span className="text-sm" data-testid="curve-outdated">
            Inputs changed. Recompute to apply them; the results below use the previous ones.
          </span>
        )}
      </div>

      {error && (
        <Alert variant="error" data-testid="curve-error">
          {error}
        </Alert>
      )}

      {curve && (
        <div className="space-y-3" data-testid="curve-result">
          <p className="text-sm font-medium" data-testid="curve-validation">
            {curve.validation_label}
          </p>
          <p className="text-sm text-muted-foreground">
            {curve.training.count} training and {curve.heldout.count} held-out comparisons, split at{' '}
            {curve.split_at.slice(0, 10)}. Pinned:{' '}
            {curve.constraints.pinned_ids.join(', ') || 'none'}. Required tags:{' '}
            {curve.constraints.required_tags.join(', ') || 'none'}. The full suite detects every
            recorded regression by definition. {COST_ESTIMATE_NOTE} Judge spend is not included.
            {curve.truncated ? ' History truncated; narrow the window.' : ''}
          </p>
          <label className="flex w-fit items-center gap-2 text-sm">
            <span className="font-medium">Horizontal axis</span>
            <select
              className={inputClass}
              data-testid="curve-axis"
              value={axis}
              onChange={event => setAxis(event.target.value as Axis)}
            >
              <option value="cost_usd">{AXIS_LABEL.cost_usd}</option>
              <option value="runtime_s">{AXIS_LABEL.runtime_s}</option>
            </select>
          </label>
          <SavingsChart
            points={curve.points}
            axis={axis}
            selected={selected}
            onSelect={setSelected}
          />
          <p className="text-xs text-muted-foreground">
            The square is the full suite. Infeasible points and points with an unknown value are not
            plotted; they are all in the table.
          </p>

          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <caption className="sr-only">Savings curve points</caption>
              <thead>
                <tr className="text-left">
                  {[
                    'Point',
                    'Status',
                    'Cases',
                    'Estimated cost',
                    'Serial runtime',
                    'Detection',
                    'Selected cases',
                    'Missed regressions'
                  ].map(heading => (
                    <th key={heading} scope="col" className="py-1 pr-3">
                      {heading}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {curve.table.map(row => (
                  <tr key={row.label} data-testid={`curve-row-${row.label}`}>
                    <th scope="row" className="py-1 pr-3 text-left font-normal">
                      <button
                        type="button"
                        className="cursor-pointer underline"
                        aria-pressed={row.label === selected}
                        onClick={() => setSelected(row.label)}
                      >
                        {pointName(row.label)}
                      </button>
                    </th>
                    <td className="py-1 pr-3">
                      {row.feasible
                        ? 'Feasible'
                        : `Infeasible: ${row.reasons.map(reason => reason.message).join('; ')}`}
                    </td>
                    <td className="py-1 pr-3">{row.feasible ? row.case_count : '—'}</td>
                    <td className="py-1 pr-3">{row.feasible ? formatUsd(row.cost_usd) : '—'}</td>
                    <td className="py-1 pr-3">
                      {row.feasible ? formatRuntime(row.runtime_s) : '—'}
                    </td>
                    <td className="py-1 pr-3">{formatDetection(row.detection)}</td>
                    <td className="py-1 pr-3 font-mono text-xs">
                      {row.selected_ids.join(', ') || '—'}
                    </td>
                    <td className="py-1 pr-3">{row.missed_regression_ids.length}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {point && (
            <div className="space-y-2 text-sm" data-testid="curve-detail">
              <h4 className="font-medium">{pointName(point.label)}</h4>
              {!point.feasible && (
                <ul>
                  {point.reasons.map((reason, index) => (
                    <li key={index}>
                      {reason.message}
                      {reason.case_id ? ` (${reason.case_id})` : ''}
                      {reason.tag ? ` (${reason.tag})` : ''}
                    </li>
                  ))}
                </ul>
              )}
              {point.feasible && (
                <>
                  <p>Selected cases: {point.selected_ids.join(', ') || 'none'}</p>
                  {point.missed.length === 0 ? (
                    <p>No held-out regressions missed.</p>
                  ) : (
                    <ul className="space-y-1">
                      {point.missed.map(miss => (
                        <li key={miss.comparison_id} className="flex flex-wrap items-center gap-2">
                          <span>
                            Missed{' '}
                            <a className="underline" href={`#/evals/${miss.comparison_id}`}>
                              {miss.comparison_id}
                            </a>
                            , caught by:
                          </span>
                          {miss.case_ids.map(id => (
                            <Button
                              key={id}
                              variant="ghost"
                              size="sm"
                              aria-pressed={pins.includes(id)}
                              aria-label={`${pins.includes(id) ? 'Unpin' : 'Pin'} ${id} (missed in ${miss.comparison_id})`}
                              onClick={() => togglePin(id)}
                            >
                              {pins.includes(id) ? `Unpin ${id}` : `Pin ${id}`}
                            </Button>
                          ))}
                        </li>
                      ))}
                    </ul>
                  )}
                </>
              )}
            </div>
          )}

          {curve.exclusions.length > 0 && (
            <details className="text-sm text-muted-foreground">
              <summary>{curve.exclusions.length} exclusions</summary>
              <ul>
                {curve.exclusions.map((exclusion, index) => (
                  <li key={index}>
                    {exclusion.evaluation_id ?? 'Restricted evaluation'}:{' '}
                    {exclusion.reason.replaceAll('_', ' ')}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
    </section>
  )
}
