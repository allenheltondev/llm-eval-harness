/**
 * The savings curve (#119): cost or serial runtime against held-out detection
 * across budgets, as a chart and a table of the same response, with each
 * point's misses and pins to recompute with. The server selects and scores;
 * this only asks and shows.
 */

import { useEffect, useRef, useState } from 'react'
import { Alert, Button } from '@readysetcloud/ui'
import { api } from '../../api'
import type { OptimizeBudget, OptimizeCurve, OptimizeCurvePoint } from '../../api'
import { evaluationHref } from '../../routing'

/** Per suite: the settings last shown, and whether they have been changed since first seeing results. */
export type TuningMemory = Map<string, { settings: string; tuned: boolean }>

export interface OptimizeCurvePanelProps {
  suiteName: string
  referenceArm: string
  candidateArm: string
  since: string | null
  until: string | null
  execution?: 'cloud'
  caseIds: string[]
  tuning: TuningMemory
}

type Limit = 'max_cases' | 'max_cost_usd' | 'max_runtime_s'
type Metric = 'cost_usd' | 'runtime_s'

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'
const MAX_BUDGETS = 20

function money(value: number | null): string {
  return value === null ? 'unknown' : `$${value.toFixed(4)}`
}

function seconds(value: number | null): string {
  return value === null ? 'unknown' : `${value.toFixed(1)} s`
}

function detectionText({ detected, total, rate }: OptimizeCurvePoint['detection']): string {
  return rate === null ? 'not measured' : `${detected} of ${total} (${Math.round(rate * 100)}%)`
}

/** Up to five case counts, spread over the sizes smaller than the suite. */
function defaultCaseCounts(size: number): number[] {
  const steps = Math.min(5, Math.max(1, size - 1))
  const largest = Math.max(1, size - 1)
  return Array.from({ length: steps }, (_, i) => Math.ceil(((i + 1) * largest) / steps))
}

/** The budgets typed as a comma-separated list, or why they cannot be read. */
function parseBudgets(limit: Limit, text: string, size: number): OptimizeBudget[] | string {
  const parts = text
    .split(',')
    .map(part => part.trim())
    .filter(Boolean)
  if (parts.length === 0) {
    if (limit !== 'max_cases') return 'Enter at least one budget value.'
    return defaultCaseCounts(size).map(value => ({ max_cases: value }))
  }
  const values = [...new Set(parts.map(Number))]
  const valid = (value: number) =>
    Number.isFinite(value) && value >= 0 && (limit !== 'max_cases' || Number.isInteger(value))
  if (!values.every(valid)) {
    return limit === 'max_cases'
      ? 'Case budgets must be whole numbers, 0 or more.'
      : 'Budgets must be numbers, 0 or more.'
  }
  if (values.length > MAX_BUDGETS) return `Use at most ${MAX_BUDGETS} budget values.`
  return values.map(value => ({ [limit]: value }))
}

export default function OptimizeCurvePanel(props: OptimizeCurvePanelProps) {
  const { suiteName, caseIds, tuning } = props
  const [splitDate, setSplitDate] = useState('')
  const [limit, setLimit] = useState<Limit>('max_cases')
  const [values, setValues] = useState('')
  const [tags, setTags] = useState('')
  const [pins, setPins] = useState<string[]>([])
  const [metric, setMetric] = useState<Metric>('cost_usd')
  const [shown, setShown] = useState<{ curve: OptimizeCurve; settings: string } | null>(null)
  const [selected, setSelected] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const latest = useRef(0)
  const alive = useRef(true)

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  const requiredTags = tags
    .split(',')
    .map(tag => tag.trim())
    .filter(Boolean)
  const settings = JSON.stringify([
    props.referenceArm,
    props.candidateArm,
    props.since,
    props.until,
    props.execution,
    splitDate,
    limit,
    values,
    requiredTags,
    [...pins].sort()
  ])

  async function compute() {
    const budgets = parseBudgets(limit, values, caseIds.length)
    // Whatever was in flight answers an older question, even if this one is not sent.
    const requestId = ++latest.current
    if (typeof budgets === 'string') {
      setError(budgets)
      setLoading(false)
      return
    }
    const seen = tuning.get(suiteName)
    const tuned = seen !== undefined && (seen.tuned || seen.settings !== settings)
    const stale = () => !alive.current || requestId < latest.current
    setLoading(true)
    setError(null)
    try {
      const curve = await api.evaluations.optimizeCurve({
        suite_name: suiteName,
        reference_arm: props.referenceArm,
        candidate_arm: props.candidateArm,
        split_at: new Date(splitDate).toISOString(),
        ...(props.since ? { since: props.since } : {}),
        ...(props.until ? { until: props.until } : {}),
        ...(props.execution ? { execution: props.execution } : {}),
        budgets,
        pinned_ids: pins,
        required_tags: requiredTags,
        request_id: requestId,
        tuned_on_heldout: tuned
      })
      // A newer request has replaced this one (`accept_curve_response`).
      if (!alive.current || curve.request_id < latest.current) return
      tuning.set(suiteName, { settings, tuned })
      setShown({ curve, settings })
    } catch (caught) {
      if (stale()) return
      setError(caught instanceof Error ? caught.message : String(caught))
    }
    setLoading(false)
  }

  function togglePin(caseId: string) {
    setPins(current =>
      current.includes(caseId) ? current.filter(id => id !== caseId) : [...current, caseId]
    )
  }

  const curve = shown?.curve
  const point = curve?.points.find(p => p.label === selected) ?? curve?.points[0]

  return (
    <section className="space-y-4" aria-labelledby="curve-heading" data-testid="curve-panel">
      <h3 id="curve-heading" className="text-sm font-medium">
        Savings curve
      </h3>
      <p className="text-sm text-muted-foreground">
        Comparisons before the split date choose each shortlist; comparisons from that date on are
        held out to score it. Every budget uses the same split.
      </p>

      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Held out from (UTC)</span>
          <input
            type="date"
            className={inputClass}
            data-testid="curve-split"
            value={splitDate}
            onChange={event => setSplitDate(event.target.value)}
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Budget limit</span>
          <select
            className={inputClass}
            data-testid="curve-limit"
            value={limit}
            onChange={event => {
              setLimit(event.target.value as Limit)
              setValues('')
            }}
          >
            <option value="max_cases">Case count</option>
            <option value="max_cost_usd">Cost (USD)</option>
            <option value="max_runtime_s">Serial runtime (seconds)</option>
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Budget values</span>
          <input
            className={inputClass}
            data-testid="curve-values"
            placeholder={
              limit === 'max_cases'
                ? defaultCaseCounts(caseIds.length).join(', ')
                : 'comma-separated'
            }
            value={values}
            onChange={event => setValues(event.target.value)}
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Required tags</span>
          <input
            className={inputClass}
            data-testid="curve-tags"
            placeholder="comma-separated"
            value={tags}
            onChange={event => setTags(event.target.value)}
          />
        </label>
      </div>

      <fieldset className="text-sm">
        <legend className="font-medium">Pinned cases</legend>
        <div className="mt-1 flex flex-wrap gap-3">
          {caseIds.map(caseId => (
            <label key={caseId} className="inline-flex items-center gap-1">
              <input
                type="checkbox"
                checked={pins.includes(caseId)}
                onChange={() => togglePin(caseId)}
              />
              <span className="font-mono text-xs">{caseId}</span>
            </label>
          ))}
        </div>
      </fieldset>

      {/* Stays enabled while computing: a newer request replaces the one in flight. */}
      <div className="flex items-center gap-3">
        <Button
          variant="secondary"
          size="sm"
          disabled={!splitDate}
          data-testid="curve-compute"
          onClick={() => void compute()}
        >
          {curve ? 'Recompute curve' : 'Compute curve'}
        </Button>
        <span className="text-sm text-muted-foreground" role="status">
          {loading ? 'Computing…' : ''}
        </span>
      </div>

      {error && (
        <Alert variant="error" data-testid="curve-error">
          {error}
        </Alert>
      )}

      {curve && point && (
        <div className="space-y-4" data-testid="curve-result">
          <Alert variant="info" data-testid="curve-label">
            {curve.validation_label}
          </Alert>
          {shown.settings !== settings && (
            <p className="text-sm font-medium" role="status" data-testid="curve-outdated">
              Settings have changed since these results. Recompute to update them.
            </p>
          )}
          <p className="text-sm">
            {curve.training.count} training and {curve.heldout.count} held-out comparisons. Cost and
            runtime are estimates from training runs, without judge calls.
            {curve.truncated ? ' History truncated; narrow the window.' : ''}
          </p>

          <label className="inline-flex items-center gap-2 text-sm">
            <span className="font-medium">Plot against</span>
            <select
              className={inputClass}
              data-testid="curve-metric"
              value={metric}
              onChange={event => setMetric(event.target.value as Metric)}
            >
              <option value="cost_usd">Cost</option>
              <option value="runtime_s">Serial runtime</option>
            </select>
          </label>

          <CurveChart
            points={curve.points}
            metric={metric}
            selected={point.label}
            onSelect={setSelected}
          />

          <div className="overflow-x-auto">
            <table className="w-full text-sm" data-testid="curve-table">
              <caption className="text-left font-medium">Savings curve points</caption>
              <thead>
                <tr className="text-left">
                  <th scope="col" className="py-1 pr-3">
                    Budget
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Status
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Cases
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Cost
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Serial runtime
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Detected
                  </th>
                  <th scope="col" className="py-1">
                    Missed
                  </th>
                </tr>
              </thead>
              <tbody>
                {curve.table.map(row => (
                  <tr key={row.label} data-testid={`curve-row-${row.label}`}>
                    <th scope="row" className="py-1 pr-3 text-left font-normal">
                      <button
                        type="button"
                        className="cursor-pointer underline aria-pressed:font-semibold"
                        aria-pressed={row.label === point.label}
                        onClick={() => setSelected(row.label)}
                      >
                        {row.label}
                      </button>
                    </th>
                    <td className="py-1 pr-3">
                      {row.feasible
                        ? 'Feasible'
                        : `Infeasible: ${row.reasons.map(r => r.message).join(' ')}`}
                    </td>
                    <td className="py-1 pr-3">{row.feasible ? row.case_count : '—'}</td>
                    <td className="py-1 pr-3">{row.feasible ? money(row.cost_usd) : '—'}</td>
                    <td className="py-1 pr-3">{row.feasible ? seconds(row.runtime_s) : '—'}</td>
                    <td className="py-1 pr-3">{detectionText(row.detection)}</td>
                    <td className="py-1">
                      {row.feasible ? row.missed_regression_ids.length : '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <PointDetail point={point} pins={pins} onTogglePin={togglePin} />

          {curve.exclusions.length > 0 && (
            <div className="text-sm text-muted-foreground" data-testid="curve-exclusions">
              <h4 className="font-medium">Left out of the curve</h4>
              <ul>
                {curve.exclusions.map((exclusion, index) => (
                  <li key={`${exclusion.evaluation_id ?? 'restricted'}-${index}`}>
                    {exclusion.evaluation_id ?? 'A restricted evaluation'}: {exclusion.reason}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </section>
  )
}

const WIDTH = 480
const HEIGHT = 240
const PAD = 40

function CurveChart({
  points,
  metric,
  selected,
  onSelect
}: {
  points: OptimizeCurvePoint[]
  metric: Metric
  selected: string
  onSelect: (label: string) => void
}) {
  const format = metric === 'cost_usd' ? money : seconds
  const name = metric === 'cost_usd' ? 'cost' : 'serial runtime'
  // Unknown is never drawn as zero: a point without both values is listed instead.
  const plotted = points
    .filter(p => p.feasible && p[metric] !== null && p.detection.rate !== null)
    .sort((a, b) => (a[metric] as number) - (b[metric] as number))
  const missing = points.filter(p => !plotted.includes(p))
  const max = Math.max(...plotted.map(p => p[metric] as number), 0)
  const x = (p: OptimizeCurvePoint) =>
    PAD + (max ? (p[metric] as number) / max : 0) * (WIDTH - 2 * PAD)
  const y = (rate: number) => HEIGHT - PAD - rate * (HEIGHT - 2 * PAD)

  return (
    <figure className="space-y-1">
      <svg
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        className="w-full max-w-xl text-xs"
        role="group"
        aria-label={`Held-out detection against ${name}`}
      >
        <path
          d={`M${PAD} ${PAD}V${HEIGHT - PAD}H${WIDTH - PAD}`}
          className="fill-none stroke-border"
        />
        <text x={PAD - 4} y={y(1) + 4} textAnchor="end" className="fill-muted-foreground">
          100%
        </text>
        <text x={PAD - 4} y={y(0) + 4} textAnchor="end" className="fill-muted-foreground">
          0%
        </text>
        <text x={PAD} y={HEIGHT - PAD + 16} className="fill-muted-foreground">
          0
        </text>
        <text
          x={WIDTH - PAD}
          y={HEIGHT - PAD + 16}
          textAnchor="end"
          className="fill-muted-foreground"
        >
          {format(max)}
        </text>
        <polyline
          points={plotted.map(p => `${x(p)},${y(p.detection.rate as number)}`).join(' ')}
          className="fill-none stroke-primary-600"
        />
        {plotted.map(p => (
          <circle
            key={p.label}
            data-testid={`curve-point-${p.label}`}
            cx={x(p)}
            cy={y(p.detection.rate as number)}
            r={p.label === selected ? 8 : 5}
            className={`cursor-pointer stroke-primary-600 ${
              p.label === selected ? 'fill-primary-600' : 'fill-background'
            }`}
            role="button"
            tabIndex={0}
            aria-pressed={p.label === selected}
            aria-label={`${p.label}: ${name} ${format(p[metric])}, detected ${detectionText(p.detection)}`}
            onClick={() => onSelect(p.label)}
            onKeyDown={event => {
              if (event.key !== 'Enter' && event.key !== ' ') return
              event.preventDefault()
              onSelect(p.label)
            }}
          />
        ))}
      </svg>
      <figcaption className="text-xs text-muted-foreground">
        Held-out detection (vertical) against {name} (horizontal).
        {missing.length > 0 &&
          ` Not plotted (infeasible or unknown): ${missing.map(p => p.label).join('; ')}.`}
      </figcaption>
    </figure>
  )
}

function PointDetail({
  point,
  pins,
  onTogglePin
}: {
  point: OptimizeCurvePoint
  pins: string[]
  onTogglePin: (caseId: string) => void
}) {
  return (
    <div className="space-y-2 text-sm" data-testid="curve-detail">
      <h4 className="font-medium">Selected point: {point.label}</h4>
      {!point.feasible ? (
        <ul>
          {point.reasons.map((reason, index) => (
            <li key={index}>
              {reason.message} {reason.case_id ?? reason.tag ?? reason.tags?.join(', ')}
            </li>
          ))}
        </ul>
      ) : (
        <>
          <p data-testid="curve-selected-cases">
            Cases run: {point.selected_ids.join(', ') || 'none'}
          </p>
          {point.detection.total === 0 ? (
            <p>No held-out regressions to measure detection against.</p>
          ) : point.missed_regression_ids.length === 0 ? (
            <p>No held-out regressions missed.</p>
          ) : (
            <>
              <p data-testid="curve-missed">
                Missed regressions:{' '}
                {point.missed_regression_ids.map((id, index) => (
                  <span key={id}>
                    {index > 0 && ', '}
                    <a className="underline" href={evaluationHref(id)}>
                      {id}
                    </a>
                  </span>
                ))}
              </p>
              <p>Cases that would have caught them:</p>
              <ul className="space-y-1">
                {point.missed_case_ids.map(caseId => (
                  <li key={caseId} className="flex items-center gap-2">
                    <span className="font-mono text-xs">{caseId}</span>
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label={`${pins.includes(caseId) ? 'Unpin' : 'Pin'} ${caseId}`}
                      onClick={() => onTogglePin(caseId)}
                    >
                      {pins.includes(caseId) ? 'Unpin' : 'Pin'}
                    </Button>
                  </li>
                ))}
              </ul>
            </>
          )}
        </>
      )}
    </div>
  )
}
