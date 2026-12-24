/**
 * The savings curve: cost or serial runtime against historical detection for
 * a set of budgets, the full suite among them (#119). Select a point, inspect
 * what it misses, change pins or required tags, and recompute. The chart,
 * table and case lists all draw from one `POST /evaluations/optimize-curve`
 * response, so they cannot disagree; a response to anything but the latest
 * request is dropped.
 */

import { useEffect, useRef, useState } from 'react'
import { Alert, Badge, Button } from '@readysetcloud/ui'
import { api } from '../../api'
import type {
  OptimizeCurve,
  OptimizeCurveBudget,
  OptimizeCurvePoint,
  OptimizeHistoryPreview
} from '../../api'
import { COST_ESTIMATE_NOTE, formatUsd } from '../../components/cost'
import SavingsChart from './SavingsChart'
import type { CurveAxis } from './SavingsChart'
import { formatRate, formatRuntime, pointName } from './curveFormat'
import { rememberResults, wasTunedOnHeldout } from './curveExploration'

export interface OptimizeCurvePanelProps {
  /** A preview with paired arms. */
  preview: OptimizeHistoryPreview
  execution?: 'cloud'
}

type BudgetKind = 'max_cases' | 'max_cost_usd' | 'max_runtime_s'

const BUDGET_KINDS: Record<BudgetKind, { label: string; name: (value: number) => string }> = {
  max_cases: { label: 'Case count', name: value => `≤ ${value} case${value === 1 ? '' : 's'}` },
  max_cost_usd: { label: 'Cost (USD)', name: value => `≤ $${value}` },
  max_runtime_s: { label: 'Serial runtime (seconds)', name: value => `≤ ${value} s` }
}

/** The server takes twenty budgets. */
const MAX_BUDGETS = 20

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

function defaultCaseBudgets(cases: number): string {
  const values = [1, Math.ceil(cases / 4), Math.ceil(cases / 2), Math.ceil((cases * 3) / 4)]
  return [...new Set(values)].filter(value => value < cases || value === 1).join(', ')
}

function parseBudgets(kind: BudgetKind, text: string): OptimizeCurveBudget[] | null {
  const values = [
    ...new Set(
      text
        .split(/[\s,]+/)
        .filter(Boolean)
        .map(Number)
    )
  ]
  const valid = values.every(
    value =>
      Number.isFinite(value) && value >= 0 && (kind !== 'max_cases' || Number.isInteger(value))
  )
  if (!valid || values.length === 0 || values.length > MAX_BUDGETS) return null
  return values.map(value => ({ label: BUDGET_KINDS[kind].name(value), [kind]: value }))
}

function reasonText(reason: OptimizeCurvePoint['reasons'][number]): string {
  switch (reason.code) {
    case 'pins_exceed_budget':
      return 'The pinned cases alone exceed this budget.'
    case 'unknown_pin':
      return `Pinned case ${reason.case_id} is not in this suite.`
    case 'unknown_cost_pin':
      return `The cost of pinned case ${reason.case_id} is unknown.`
    case 'unknown_runtime_pin':
      return `The runtime of pinned case ${reason.case_id} is unknown.`
    case 'uncoverable_tag':
      return `No case carries the required tag ${reason.tag}.`
    case 'required_coverage_infeasible':
      return `Required tags do not fit this budget: ${reason.tags?.join(', ')}.`
    case 'insufficient_history':
      return 'There must be comparisons both before and from the split.'
    default:
      return reason.code
  }
}

function toggle(values: string[], value: string): string[] {
  return values.includes(value) ? values.filter(item => item !== value) : [...values, value].sort()
}

export default function OptimizeCurvePanel({ preview, execution }: OptimizeCurvePanelProps) {
  const paired = preview.paired!
  const source = preview.source!
  const candidates = preview.compatible
    .filter(entry => paired.candidate_evaluations.includes(entry.evaluation_id))
    .sort((a, b) => Date.parse(a.ts) - Date.parse(b.ts))
  // The earliest one cannot start the held-out side: training would be empty.
  const splits = candidates.slice(1)
  const defaultSplit = splits[Math.max(0, Math.floor(candidates.length * 0.7) - 1)]?.ts ?? ''

  const [chosenSplit, setChosenSplit] = useState('')
  const [kind, setKind] = useState<BudgetKind>('max_cases')
  const [budgetText, setBudgetText] = useState(() => defaultCaseBudgets(source.case_ids.length))
  const [axis, setAxis] = useState<CurveAxis>('cost_usd')
  const [pins, setPins] = useState<string[]>([])
  const [tags, setTags] = useState<string[]>([])
  const [shown, setShown] = useState<{ curve: OptimizeCurve; settings: string } | null>(null)
  const [selectedLabel, setSelectedLabel] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const latestRequest = useRef(0)

  // Whatever is still in flight when this goes away was never seen.
  useEffect(
    () => () => {
      latestRequest.current += 1
    },
    []
  )

  const splitAt = splits.some(entry => entry.ts === chosenSplit) ? chosenSplit : defaultSplit
  const budgets = parseBudgets(kind, budgetText)
  const query = {
    suite_name: source.suite_name,
    ...(preview.window.since ? { since: preview.window.since } : {}),
    ...(preview.window.until ? { until: preview.window.until } : {}),
    reference_arm: paired.reference_arm,
    candidate_arm: paired.candidate_arm,
    ...(execution ? { execution } : {}),
    split_at: splitAt,
    budgets: budgets ?? [],
    pinned_ids: pins,
    required_tags: tags
  }
  const settings = JSON.stringify(query)

  async function compute() {
    if (!budgets) return
    const requestId = (latestRequest.current += 1)
    setLoading(true)
    setError(null)
    try {
      const curve = await api.evaluations.optimizeCurve({
        ...query,
        request_id: requestId,
        tuned_on_heldout: wasTunedOnHeldout(source.suite_name, settings)
      })
      if (curve.request_id < latestRequest.current) return
      rememberResults(source.suite_name, settings, curve.tuned_on_heldout)
      setShown({ curve, settings })
    } catch (caught) {
      if (requestId !== latestRequest.current) return
      setError(caught instanceof Error ? caught.message : String(caught))
    }
    if (requestId === latestRequest.current) setLoading(false)
  }

  if (splits.length === 0) {
    return (
      <p className="text-sm text-muted-foreground">
        The savings curve needs at least two candidate evaluations: earlier ones choose the cases
        and later ones are held out to measure them.
      </p>
    )
  }

  const curve = shown?.curve
  const selected =
    curve?.points.find(point => point.label === selectedLabel) ?? curve?.points[0] ?? null
  const availableTags = [
    ...new Set([...(curve?.cases.flatMap(item => item.tags) ?? []), ...tags])
  ].sort()

  const pinButton = (caseId: string) => (
    <button
      type="button"
      className="underline"
      aria-pressed={pins.includes(caseId)}
      aria-label={`Pin ${caseId}`}
      onClick={() => setPins(toggle(pins, caseId))}
    >
      {pins.includes(caseId) ? 'Pinned' : 'Pin'}
    </button>
  )

  return (
    <section
      className="space-y-4 border-t border-border pt-4"
      aria-labelledby="optimize-curve-heading"
    >
      <h3 id="optimize-curve-heading" className="text-sm font-semibold">
        Savings curve
      </h3>
      <p className="text-sm text-muted-foreground">
        Each budget picks cases using only the evaluations before the split, then counts how many
        later regressions those cases would have caught.
      </p>

      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Held-out from</span>
          <select
            className={inputClass}
            data-testid="curve-split"
            value={splitAt}
            onChange={event => setChosenSplit(event.target.value)}
          >
            {splits.map(entry => (
              <option key={entry.evaluation_id} value={entry.ts}>
                {new Date(entry.ts).toLocaleString()} ({entry.evaluation_id})
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Budget by</span>
          <select
            className={inputClass}
            data-testid="curve-budget-kind"
            value={kind}
            onChange={event => {
              const next = event.target.value as BudgetKind
              setKind(next)
              setBudgetText(next === 'max_cases' ? defaultCaseBudgets(source.case_ids.length) : '')
            }}
          >
            {Object.entries(BUDGET_KINDS).map(([value, { label }]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Budgets (comma-separated)</span>
          <input
            className={inputClass}
            data-testid="curve-budgets"
            value={budgetText}
            aria-invalid={!budgets}
            onChange={event => setBudgetText(event.target.value)}
          />
        </label>
        {/* Not disabled while loading: asking again supersedes the earlier request. */}
        <Button
          variant="secondary"
          size="sm"
          data-testid="curve-compute-btn"
          disabled={!budgets}
          onClick={() => void compute()}
        >
          {curve ? 'Recompute' : 'Compute curve'}
        </Button>
        {loading && (
          <span className="text-xs text-muted-foreground" role="status">
            Computing…
          </span>
        )}
      </div>

      <fieldset className="flex flex-wrap gap-3 text-sm">
        <legend className="font-medium">Pinned cases</legend>
        {[...new Set([...source.case_ids, ...pins])].map(caseId => (
          <label key={caseId} className="flex items-center gap-1">
            <input
              type="checkbox"
              checked={pins.includes(caseId)}
              onChange={() => setPins(toggle(pins, caseId))}
            />
            {caseId}
          </label>
        ))}
      </fieldset>
      {availableTags.length > 0 && (
        <fieldset className="flex flex-wrap gap-3 text-sm">
          <legend className="font-medium">Required tags</legend>
          {availableTags.map(tag => (
            <label key={tag} className="flex items-center gap-1">
              <input
                type="checkbox"
                checked={tags.includes(tag)}
                onChange={() => setTags(toggle(tags, tag))}
              />
              {tag}
            </label>
          ))}
        </fieldset>
      )}

      {error && (
        <Alert variant="error" data-testid="curve-error">
          {error}
        </Alert>
      )}

      {curve && selected && (
        <div className="space-y-4" data-testid="curve-results">
          <p className="flex flex-wrap items-center gap-2 text-sm" data-testid="curve-label">
            <Badge variant={curve.tuned_on_heldout ? 'warning' : 'neutral'}>
              {curve.tuned_on_heldout ? 'Exploratory' : 'Estimate'}
            </Badge>
            {curve.validation_label}
          </p>
          {shown.settings !== settings && (
            <p className="text-sm font-medium" role="status" data-testid="curve-outdated">
              Settings changed since these results. Recompute to apply them.
            </p>
          )}
          <p className="text-sm text-muted-foreground">
            {curve.training.count} training and {curve.heldout.count} held-out comparisons.
            {curve.exclusions.length > 0 &&
              ` Left out: ${curve.exclusions.map(item => `${item.evaluation_id ?? 'restricted'} (${item.reason})`).join(', ')}.`}
            {curve.truncated && ' History truncated; narrow the window.'}{' '}
            <span title={COST_ESTIMATE_NOTE}>
              Cost and runtime come from training runs of the candidate arm, without judge calls.
            </span>{' '}
            The full suite catches every regression by definition.
          </p>

          <label className="flex w-fit flex-col gap-1 text-sm">
            <span className="font-medium">Plot detection against</span>
            <select
              className={inputClass}
              data-testid="curve-axis"
              value={axis}
              onChange={event => setAxis(event.target.value as CurveAxis)}
            >
              <option value="cost_usd">Cost</option>
              <option value="runtime_s">Serial runtime</option>
            </select>
          </label>
          <SavingsChart
            points={curve.points}
            axis={axis}
            selected={selected.label}
            onSelect={setSelectedLabel}
          />

          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <caption className="text-left font-medium">Savings curve points</caption>
              <thead>
                <tr className="text-left">
                  {['Point', 'Cases', 'Cost', 'Serial runtime', 'Detected', 'Rate', 'Status'].map(
                    heading => (
                      <th key={heading} scope="col" className="py-1 pr-3">
                        {heading}
                      </th>
                    )
                  )}
                </tr>
              </thead>
              <tbody>
                {curve.table.map(row => (
                  <tr key={row.label} data-testid={`curve-row-${row.label}`}>
                    <th scope="row" className="py-1 pr-3 text-left font-normal">
                      <button
                        type="button"
                        className={`underline ${row.label === selected.label ? 'font-semibold' : ''}`}
                        aria-pressed={row.label === selected.label}
                        onClick={() => setSelectedLabel(row.label)}
                      >
                        {pointName(row.label)}
                      </button>
                    </th>
                    <td className="py-1 pr-3">{row.feasible ? row.case_count : '—'}</td>
                    <td className="py-1 pr-3">{row.feasible ? formatUsd(row.cost_usd) : '—'}</td>
                    <td className="py-1 pr-3">
                      {row.feasible ? formatRuntime(row.runtime_s) : '—'}
                    </td>
                    <td className="py-1 pr-3">
                      {row.feasible ? `${row.detected} of ${row.total}` : '—'}
                    </td>
                    <td className="py-1 pr-3">{formatRate(row.rate)}</td>
                    <td className="py-1 pr-3">{row.feasible ? 'Feasible' : 'Infeasible'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="space-y-2 text-sm" data-testid="curve-detail" aria-live="polite">
            <h4 className="font-medium">{pointName(selected.label)}</h4>
            {!selected.feasible ? (
              <ul>
                {selected.reasons.map((reason, index) => (
                  <li key={`${reason.code}-${index}`}>{reasonText(reason)}</li>
                ))}
              </ul>
            ) : (
              <>
                <h5 className="font-medium">Selected cases</h5>
                {selected.selected_ids.length === 0 ? (
                  <p>None: no case that fits had caught a training regression.</p>
                ) : (
                  <ul data-testid="curve-selected">
                    {selected.selected_ids.map(caseId => (
                      <li key={caseId}>
                        {caseId} {pinButton(caseId)}
                      </li>
                    ))}
                  </ul>
                )}
                <h5 className="font-medium">Missed regressions</h5>
                {selected.missed.length === 0 ? (
                  <p>None among {selected.detection.total} held-out regressions.</p>
                ) : (
                  <ul data-testid="curve-missed">
                    {selected.missed.map(item => (
                      <li key={item.comparison_id}>
                        <a className="underline" href={`#/evals/${item.comparison_id}`}>
                          {item.comparison_id}
                        </a>
                        : caught only by{' '}
                        {item.case_ids.map(caseId => (
                          <span key={caseId} className="mr-2">
                            {caseId} {pinButton(caseId)}
                          </span>
                        ))}
                      </li>
                    ))}
                  </ul>
                )}
              </>
            )}
          </div>
        </div>
      )}
    </section>
  )
}
