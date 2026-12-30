/**
 * Backtest: would the cases that history argued for before a date have caught the
 * regressions recorded after it (#118)? Reads `GET /evaluations/optimize-backtest`:
 * the server chooses the cases from the comparisons before the split alone, then
 * tests them on the rest.
 *
 * Everything shown is an estimate from stored results, and is labelled as one.
 */

import { useState, type FormEvent, type ReactNode } from 'react'
import { Alert, Badge, Button, Input } from '@readysetcloud/ui'
import { api } from '../../api'
import type {
  BacktestExclusion,
  BacktestRegression,
  BacktestSide,
  OptimizeBacktest,
  OptimizeHistoryPreview,
  OptimizeReason,
  OptimizeSelection
} from '../../api'
import { COST_ESTIMATE_NOTE, UNKNOWN_COST, formatUsd } from '../../components/cost'
import { compareHref } from '../../routing'
import { duration, percent } from './comparisonFormat'

export interface OptimizeBacktestPanelProps {
  suiteName: string
  /** The previewed history: its window is the one backtested. */
  preview: OptimizeHistoryPreview
  referenceArm: string
  candidateArm: string
  execution?: 'cloud'
}

/** What the selection must stay within or include, named as the API names it. */
const LIMIT_FIELDS = [
  { name: 'max_cases', label: 'Max cases', type: 'number', min: 1, step: 1 },
  { name: 'max_cost_usd', label: 'Max est. cost (USD)', type: 'number', min: 0.0001, step: 'any' },
  { name: 'max_runtime_s', label: 'Max est. runtime (s)', type: 'number', min: 0.1, step: 'any' },
  { name: 'pinned_ids', label: 'Pinned cases', placeholder: 'Case ids, comma separated' },
  { name: 'required_tags', label: 'Required tags', placeholder: 'Categories, comma separated' }
]

const CHOSEN_BECAUSE: Record<string, string> = {
  pinned: 'Pinned',
  required_tag_coverage: 'Covers a required tag',
  distinct_regression_detection: 'Caught a training regression no other selected case did'
}

const linkClass = 'font-mono text-xs text-primary-700 underline'

/**
 * Local history serves its UTC timestamps without a zone, which `Date` would read
 * as local time and put on the wrong side of the split.
 */
function instant(ts: string): Date {
  return new Date(/(Z|[+-]\d\d:?\d\d)$/i.test(ts) ? ts : `${ts}Z`)
}

function formatTs(ts: string): string {
  return instant(ts).toLocaleString()
}

/** A moment as a `datetime-local` field holds it: this browser's clock, to the second. */
function fieldValue(time: number | undefined): string {
  if (time === undefined) return ''
  const offset = new Date(time).getTimezoneOffset() * 60_000
  return new Date(time - offset).toISOString().slice(0, 19)
}

function count(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? '' : 's'}`
}

function listed(text: string | undefined): string[] {
  return (text ?? '')
    .split(',')
    .map(entry => entry.trim())
    .filter(entry => entry !== '')
}

function numeric(text: string | undefined): number | undefined {
  return text ? Number(text) : undefined
}

/** An estimated runtime; like an unpriced cost, one nobody measured is `unknown`, not zero. */
function seconds(value: number | null): string {
  return value === null ? UNKNOWN_COST : duration(Math.round(value * 1000))
}

function sideText(side: BacktestSide): string {
  if (side.from === null || side.to === null) return 'No usable comparison'
  const from = formatTs(side.from)
  const to = formatTs(side.to)
  return `${count(side.count, 'comparison')} · ${from === to ? from : `${from} – ${to}`}`
}

/** A reason, naming its case when the message leaves it out. */
function reasonText({ message, case_id: caseId }: OptimizeReason): string {
  return caseId && !message.includes(caseId) ? `${caseId}: ${message}` : message
}

function summaryText({ heldout_results: held }: OptimizeBacktest): string {
  if (held.regressions_total === 0) {
    return 'No held-out comparison regressed, so there was nothing to detect and no rate to give.'
  }
  return (
    `The selected cases would have detected ${held.detected} of ` +
    `${count(held.regressions_total, 'held-out regression')} (${percent(held.detection_rate)}).`
  )
}

function SelectedCases({ selection }: { selection: OptimizeSelection }) {
  const { selected, omitted, totals } = selection
  if (selected.length === 0) {
    return (
      <p className="text-sm" data-testid="backtest-none-selected">
        No case was selected: none that fits the limits caught a regression before the split.
      </p>
    )
  }
  return (
    <div>
      <h5 className="text-sm font-medium">
        Selected before the split ({selected.length} of {selected.length + omitted.length} cases)
      </h5>
      <div className="relative overflow-x-auto">
        <table className="w-full text-sm" data-testid="backtest-selected">
          <caption className="sr-only">The cases chosen from the training comparisons</caption>
          <thead>
            <tr className="text-left text-xs text-muted-foreground border-b border-border">
              <th scope="col" className="py-1 pr-3">
                Case
              </th>
              <th scope="col" className="py-1 pr-3">
                Chosen because
              </th>
              <th scope="col" className="py-1 pr-3" title={COST_ESTIMATE_NOTE}>
                Est. cost
              </th>
              <th scope="col" className="py-1">
                Est. runtime
              </th>
            </tr>
          </thead>
          <tbody>
            {selected.map(entry => (
              <tr key={entry.id} className="border-b border-border last:border-0">
                <th scope="row" className="py-1 pr-3 text-left font-medium">
                  {entry.id}
                  {entry.tags.length > 0 && (
                    <span className="block text-xs font-normal text-muted-foreground">
                      {entry.tags.join(', ')}
                    </span>
                  )}
                </th>
                <td className="py-1 pr-3">{CHOSEN_BECAUSE[entry.reason] ?? entry.reason}</td>
                <td className="py-1 pr-3">{formatUsd(entry.cost_usd)}</td>
                <td className="py-1">{seconds(entry.runtime_s)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-1 text-xs text-muted-foreground" data-testid="backtest-totals">
        Together: est. cost {formatUsd(totals.cost_usd)}, est. runtime {seconds(totals.runtime_s)}{' '}
        run one after another. {selection.heuristic}
      </p>
    </div>
  )
}

function EvaluationList({
  title,
  testId,
  children
}: {
  title: string
  testId: string
  children: ReactNode
}) {
  return (
    <div data-testid={testId}>
      <h5 className="text-sm font-medium">{title}</h5>
      <ul className="mt-1 space-y-1 text-sm">{children}</ul>
    </div>
  )
}

function RegressionItem({ regression }: { regression: BacktestRegression }) {
  const { evaluation_id: id, reference_evaluation_id: referenceId } = regression
  const caught = regression.caught_by.length > 0
  return (
    <li>
      <a className={linkClass} href={regression.link}>
        {id}
      </a>{' '}
      <span className="text-muted-foreground">
        {formatTs(regression.ts)} ·{' '}
        {caught
          ? `caught by ${regression.caught_by.join(', ')}`
          : `regressed on ${regression.regressed_cases.join(', ')}`}
      </span>
      {referenceId && (
        <>
          {' · '}
          <a
            className="text-xs text-primary-700 underline"
            href={compareHref([referenceId, id])}
            aria-label={`Compare ${id} with its reference`}
          >
            compare
          </a>
        </>
      )}
    </li>
  )
}

function Exclusions({ exclusions }: { exclusions: BacktestExclusion[] }) {
  const named = exclusions.filter(exclusion => exclusion.link !== null)
  const hidden = exclusions.length - named.length
  if (exclusions.length === 0) return null
  return (
    <EvaluationList title={`Excluded (${exclusions.length})`} testId="backtest-excluded">
      {named.map(exclusion => (
        <li key={exclusion.evaluation_id}>
          <a className={linkClass} href={exclusion.link ?? undefined}>
            {exclusion.evaluation_id}
          </a>{' '}
          <span className="text-muted-foreground">
            {exclusion.side === 'heldout' && 'Held out · '}
            {exclusion.side === 'training' && 'Training · '}
            {exclusion.message}
          </span>
        </li>
      ))}
      {hidden > 0 && (
        <li className="text-muted-foreground" data-testid="backtest-restricted">
          {count(hidden, 'evaluation')} recorded by other users, not shown.
        </li>
      )}
    </EvaluationList>
  )
}

function BacktestResult({ result }: { result: OptimizeBacktest }) {
  const { detected_links: detected, missed_links: missed } = result.heldout_results
  return (
    <div className="space-y-4" data-testid="backtest-result">
      <div className="flex flex-wrap items-center gap-2">
        <h4 className="text-sm font-medium">Split at {formatTs(result.split_at)}</h4>
        <Badge variant="warning" data-testid="backtest-label">
          {result.label}
        </Badge>
      </div>

      <dl className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-sm">
        <div data-testid="backtest-training">
          <dt className="font-medium">Training: before the split</dt>
          <dd className="text-muted-foreground">{sideText(result.training)}</dd>
        </div>
        <div data-testid="backtest-heldout">
          <dt className="font-medium">Held out: from the split on</dt>
          <dd className="text-muted-foreground">{sideText(result.heldout)}</dd>
        </div>
      </dl>
      {result.truncated && (
        <p className="text-xs text-muted-foreground" data-testid="backtest-truncated">
          Older history was not read; narrow the window to include it.
        </p>
      )}

      {result.feasible ? (
        <>
          <p className="text-sm font-medium" data-testid="backtest-summary">
            {summaryText(result)}
          </p>
          <SelectedCases selection={result.selection} />
          {missed.length > 0 && (
            <EvaluationList title={`Missed (${missed.length})`} testId="backtest-missed">
              {missed.map(entry => (
                <RegressionItem key={entry.evaluation_id} regression={entry} />
              ))}
            </EvaluationList>
          )}
          {detected.length > 0 && (
            <EvaluationList title={`Detected (${detected.length})`} testId="backtest-detected">
              {detected.map(entry => (
                <RegressionItem key={entry.evaluation_id} regression={entry} />
              ))}
            </EvaluationList>
          )}
        </>
      ) : (
        <Alert variant="info" data-testid="backtest-infeasible">
          <p className="font-medium">Nothing was backtested.</p>
          <ul>
            {result.reasons.map(reason => (
              <li key={reasonText(reason)}>{reasonText(reason)}</li>
            ))}
          </ul>
        </Alert>
      )}

      <Exclusions exclusions={result.exclusions} />
    </div>
  )
}

export default function OptimizeBacktestPanel({
  suiteName,
  preview,
  referenceArm,
  candidateArm,
  execution
}: OptimizeBacktestPanelProps) {
  const times = preview.compatible
    .filter(entry => entry.arm === candidateArm)
    .map(entry => instant(entry.ts).getTime())
    .sort((a, b) => a - b)
  // To start from: hold out the most recent third of the candidate's evaluations.
  const [splitAt, setSplitAt] = useState(() =>
    fieldValue(times[Math.floor((times.length * 2) / 3)])
  )
  const [limits, setLimits] = useState<Record<string, string>>({})
  const [result, setResult] = useState<OptimizeBacktest | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const split = splitAt ? new Date(splitAt) : null
  const before = split ? times.filter(time => time < split.getTime()).length : 0

  async function run(event: FormEvent) {
    event.preventDefault()
    if (!split) return
    setLoading(true)
    setError(null)
    try {
      setResult(
        await api.evaluations.optimizeBacktest({
          suite_name: suiteName,
          reference_arm: referenceArm,
          candidate_arm: candidateArm,
          split_at: split.toISOString(),
          since: preview.window.since ?? undefined,
          until: preview.window.until ?? undefined,
          max_cases: numeric(limits.max_cases),
          max_cost_usd: numeric(limits.max_cost_usd),
          max_runtime_s: numeric(limits.max_runtime_s),
          pinned_ids: listed(limits.pinned_ids),
          required_tags: listed(limits.required_tags),
          execution
        })
      )
    } catch (caught) {
      // A result for the last question must not read as the answer to this one.
      setResult(null)
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
  }

  return (
    <section
      aria-labelledby="backtest-heading"
      className="space-y-4 border-t border-border pt-4"
      data-testid="optimize-backtest"
    >
      <div>
        <h3 id="backtest-heading" className="text-sm font-medium">
          Backtest a selection
        </h3>
        <p className="mt-1 text-sm text-muted-foreground">
          Each {candidateArm} evaluation is compared with the nearest {referenceArm} one.
          Comparisons before the split choose the cases; those from the split on only test whether
          the choice would have caught what regressed next.
        </p>
      </div>

      <form className="space-y-3" onSubmit={event => void run(event)}>
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
          <Input
            label="Split at"
            type="datetime-local"
            step={1}
            data-testid="backtest-split"
            value={splitAt}
            onChange={event => setSplitAt(event.target.value)}
            hint={
              split
                ? `${count(before, `${candidateArm} evaluation`)} before it, ${times.length - before} from it on.`
                : 'Pick a date and time.'
            }
          />
          {LIMIT_FIELDS.map(({ name, ...field }) => (
            <Input
              key={name}
              {...field}
              data-testid={`backtest-${name}`}
              value={limits[name] ?? ''}
              onChange={event => setLimits({ ...limits, [name]: event.target.value })}
            />
          ))}
        </div>
        <Button
          type="submit"
          variant="secondary"
          size="sm"
          loading={loading}
          loadingLabel="Backtesting…"
          disabled={!split}
          data-testid="backtest-run-btn"
        >
          Run backtest
        </Button>
      </form>

      {error && (
        <Alert variant="error" data-testid="backtest-error">
          {error}
        </Alert>
      )}
      {result && <BacktestResult result={result} />}
    </section>
  )
}
