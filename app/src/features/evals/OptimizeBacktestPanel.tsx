/**
 * Backtest a selection (#118): cases are chosen from the comparisons before a
 * date, then tested on the ones after it. Reads
 * `GET /evaluations/optimize-backtest`; the server splits the history, so
 * nothing from the held-out side can reach the selection.
 *
 * What comes back is an estimate from history and is labelled as one. With no
 * held-out regression there is no detection rate, and the panel says that
 * rather than showing a perfect one.
 */

import { useState, type FormEvent } from 'react'
import {
  Alert,
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  Input,
  StatusBadge
} from '@readysetcloud/ui'
import { api } from '../../api'
import type {
  OptimizeBacktest,
  OptimizeBacktestPeriod,
  OptimizeBacktestRegression,
  OptimizeHistoryPreview
} from '../../api'
import { COST_ESTIMATE_NOTE, formatUsd } from '../../components/cost'
import { duration, percent } from './comparisonFormat'

export interface OptimizeBacktestPanelProps {
  suiteName: string
  /** The previewed history to split: its window, and the evaluations in it. */
  preview: OptimizeHistoryPreview
  referenceArm: string
  candidateArm: string
  execution?: 'cloud'
}

const SELECTED_BECAUSE: Record<string, string> = {
  pinned: 'pinned',
  required_tag_coverage: 'covers a required tag',
  distinct_regression_detection: 'caught a training regression'
}

/** A server timestamp as an instant: all are UTC, but local history's carry no offset to say so. */
function instant(ts: string): Date {
  return new Date(/(Z|[+-]\d{2}:\d{2})$/.test(ts) ? ts : `${ts}Z`)
}

function formatTs(ts: string): string {
  return instant(ts).toLocaleString()
}

/** The value a `datetime-local` input shows for an instant, in the reader's time zone. */
function toLocalInput(date: Date): string {
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
}

/** Where the split starts out: the latest third of the candidate's evaluations held out. */
export function defaultSplit(preview: OptimizeHistoryPreview, candidateArm: string): string {
  const dates = preview.compatible
    .filter(entry => entry.arm === candidateArm)
    .map(entry => instant(entry.ts))
  const firstHeldOut = dates[Math.max(1, Math.floor((dates.length * 2) / 3))] ?? dates[0]
  return firstHeldOut ? toLocalInput(firstHeldOut) : ''
}

function optionalNumber(text: string): number | undefined {
  return text.trim() === '' ? undefined : Number(text)
}

function commaSeparated(text: string): string[] {
  return text
    .split(',')
    .map(part => part.trim())
    .filter(part => part !== '')
}

function verdict({ heldout_results: results }: OptimizeBacktest): string {
  if (results.detection_rate === null) {
    return 'No held-out comparison regressed, so there is no detection rate to estimate.'
  }
  return (
    `Estimated detection rate ${percent(results.detection_rate)}: this selection would have ` +
    `caught ${results.detected} of ${results.regressions_total} held-out regressions and ` +
    `missed ${results.missed}.`
  )
}

/** A reason in words, naming the case or tags it is about when its message does not. */
function reasonText(reason: OptimizeBacktest['reasons'][number]): string {
  const about = [reason.case_id, reason.tag, ...(reason.tags ?? [])].filter(
    name => name !== undefined && !reason.message.includes(name)
  )
  return about.length > 0 ? `${reason.message} (${about.join(', ')})` : reason.message
}

function EvaluationLink({ id, href }: { id: string; href: string }) {
  return (
    <a className="font-mono text-xs text-primary-700 underline" href={href}>
      {id}
    </a>
  )
}

function Period({
  name,
  period,
  testId
}: {
  name: string
  period: OptimizeBacktestPeriod
  testId: string
}) {
  return (
    <div data-testid={testId}>
      <dt className="text-xs text-muted-foreground">{name}</dt>
      <dd className="font-medium">
        {period.count} comparison{period.count === 1 ? '' : 's'}
        {period.from && period.to && (
          <span className="block text-xs font-normal text-muted-foreground">
            {formatTs(period.from)} – {formatTs(period.to)}
          </span>
        )}
      </dd>
    </div>
  )
}

function Selection({ selection }: { selection: OptimizeBacktest['selection'] }) {
  const { cost_usd: cost, runtime_s: runtime } = selection.totals
  return (
    <section aria-labelledby="optimize-backtest-selected" className="space-y-1">
      <h4 id="optimize-backtest-selected" className="text-sm font-medium">
        Selected from training
      </h4>
      {selection.selected.length === 0 ? (
        <p className="text-sm text-muted-foreground" data-testid="optimize-backtest-none-selected">
          No case: none caught a training regression within the limits.
        </p>
      ) : (
        <>
          <ul className="flex flex-wrap gap-1" data-testid="optimize-backtest-cases">
            {selection.selected.map(row => (
              <li key={row.id}>
                <Badge variant="neutral">
                  {row.id} · {SELECTED_BECAUSE[row.reason] ?? row.reason}
                </Badge>
              </li>
            ))}
          </ul>
          <p
            className="text-xs text-muted-foreground"
            title={COST_ESTIMATE_NOTE}
            data-testid="optimize-backtest-totals"
          >
            Estimated per run of the selection: {formatUsd(cost)} spend,{' '}
            {runtime === null ? 'unknown' : duration(Math.round(runtime * 1000))} runtime.
          </p>
        </>
      )}
    </section>
  )
}

function Regressions({ regressions }: { regressions: OptimizeBacktestRegression[] }) {
  if (regressions.length === 0) return null
  return (
    // `relative` keeps the visually hidden caption inside the overflow clip.
    <div className="relative overflow-x-auto">
      <table className="w-full text-sm" data-testid="optimize-backtest-regressions">
        <caption className="sr-only">
          Held-out regressions, and whether the selection would have caught each
        </caption>
        <thead>
          <tr className="text-left text-xs text-muted-foreground border-b border-border">
            <th scope="col" className="py-2 pr-3">
              Date
            </th>
            <th scope="col" className="py-2 pr-3">
              Candidate evaluation
            </th>
            <th scope="col" className="py-2 pr-3">
              Reference evaluation
            </th>
            <th scope="col" className="py-2 pr-3">
              Regressed cases
            </th>
            <th scope="col" className="py-2">
              Result
            </th>
          </tr>
        </thead>
        <tbody>
          {regressions.map(row => (
            <tr
              key={row.evaluation_id}
              className="border-b border-border last:border-0"
              data-testid={`optimize-backtest-regression-${row.evaluation_id}`}
            >
              <td className="py-2 pr-3 whitespace-nowrap">{formatTs(row.ts)}</td>
              <td className="py-2 pr-3">
                <EvaluationLink id={row.evaluation_id} href={row.link} />
              </td>
              <td className="py-2 pr-3">
                {row.reference_evaluation_id && row.reference_link ? (
                  <EvaluationLink id={row.reference_evaluation_id} href={row.reference_link} />
                ) : (
                  '—'
                )}
              </td>
              <td className="py-2 pr-3">{row.regressed_case_ids.join(', ')}</td>
              <td className="py-2">
                {row.detected_by.length > 0 ? (
                  <>
                    <StatusBadge tone="success" role={undefined}>
                      Detected
                    </StatusBadge>{' '}
                    <span className="text-xs text-muted-foreground">
                      by {row.detected_by.join(', ')}
                    </span>
                  </>
                ) : (
                  <StatusBadge tone="error" role={undefined}>
                    Missed
                  </StatusBadge>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function Exclusions({ exclusions }: { exclusions: OptimizeBacktest['exclusions'] }) {
  if (exclusions.length === 0) return null
  return (
    <section aria-labelledby="optimize-backtest-excluded">
      <h4 id="optimize-backtest-excluded" className="text-sm font-medium">
        Excluded from the backtest
      </h4>
      <ul
        className="mt-1 space-y-1 text-sm text-muted-foreground"
        data-testid="optimize-backtest-exclusions"
      >
        {exclusions.map((exclusion, index) => (
          <li key={`${exclusion.evaluation_id ?? 'restricted'}-${index}`}>
            {exclusion.evaluation_id && exclusion.link && (
              <>
                <EvaluationLink id={exclusion.evaluation_id} href={exclusion.link} />{' '}
              </>
            )}
            {exclusion.message}
          </li>
        ))}
      </ul>
    </section>
  )
}

function Result({ backtest }: { backtest: OptimizeBacktest }) {
  return (
    <div className="space-y-4" data-testid="optimize-backtest-result">
      {backtest.feasible ? (
        <Alert variant="info" data-testid="optimize-backtest-verdict">
          <Badge variant="warning">{backtest.label}</Badge> {verdict(backtest)}
        </Alert>
      ) : (
        <Alert variant="info" data-testid="optimize-backtest-infeasible">
          <p className="font-medium">No selection could be made, so none was tested.</p>
          <ul className="mt-1 list-disc pl-5 space-y-1 text-sm">
            {backtest.reasons.map((reason, index) => (
              <li key={`${reason.code}-${index}`}>{reasonText(reason)}</li>
            ))}
          </ul>
        </Alert>
      )}

      <p className="text-sm">
        {backtest.candidate_arm} against {backtest.reference_arm}, split at{' '}
        {formatTs(backtest.split_at)}
        {backtest.truncated ? ' · history truncated: older training comparisons are missing' : ''}
      </p>
      <dl className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-sm">
        <Period name="Training" period={backtest.training} testId="optimize-backtest-training" />
        <Period name="Held out" period={backtest.heldout} testId="optimize-backtest-heldout" />
      </dl>

      {backtest.feasible && (
        <>
          <Selection selection={backtest.selection} />
          <Regressions regressions={backtest.heldout_results.regressions} />
        </>
      )}
      <Exclusions exclusions={backtest.exclusions} />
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
  const [splitAt, setSplitAt] = useState(() => defaultSplit(preview, candidateArm))
  const [maxCases, setMaxCases] = useState('')
  const [maxCost, setMaxCost] = useState('')
  const [maxRuntime, setMaxRuntime] = useState('')
  const [pinned, setPinned] = useState('')
  const [requiredTags, setRequiredTags] = useState('')
  const [backtest, setBacktest] = useState<OptimizeBacktest | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function submit(event: FormEvent) {
    event.preventDefault()
    setLoading(true)
    setError(null)
    try {
      setBacktest(
        await api.evaluations.optimizeBacktest({
          suite_name: suiteName,
          reference_arm: referenceArm,
          candidate_arm: candidateArm,
          split_at: new Date(splitAt).toISOString(),
          since: preview.window.since ?? undefined,
          until: preview.window.until ?? undefined,
          max_cases: optionalNumber(maxCases),
          max_cost_usd: optionalNumber(maxCost),
          max_runtime_s: optionalNumber(maxRuntime),
          pinned_ids: commaSeparated(pinned),
          required_tags: commaSeparated(requiredTags),
          execution
        })
      )
    } catch (caught) {
      setBacktest(null)
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
  }

  return (
    <Card role="region" aria-labelledby="optimize-backtest-heading" data-testid="optimize-backtest">
      <CardHeader>
        <h3 id="optimize-backtest-heading" className="text-sm font-semibold">
          Backtest a selection
        </h3>
      </CardHeader>
      <CardBody className="space-y-4">
        <p className="text-sm text-muted-foreground">
          Choose cases from the comparisons before a date, then see which regressions after it they
          would have caught. Each candidate evaluation is one comparison, against the reference
          arm&apos;s latest evaluation at the time.
        </p>

        <form className="space-y-3" onSubmit={event => void submit(event)}>
          <Input
            label="Split at"
            type="datetime-local"
            required
            hint="In your time zone. Comparisons before this are training; those at or after it are held out."
            value={splitAt}
            onChange={event => setSplitAt(event.target.value)}
            data-testid="optimize-backtest-split"
          />
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <Input
              label="Case limit"
              type="number"
              min={1}
              step={1}
              value={maxCases}
              onChange={event => setMaxCases(event.target.value)}
              data-testid="optimize-backtest-max-cases"
            />
            <Input
              label="Spend limit (USD)"
              type="number"
              min={0}
              step="any"
              value={maxCost}
              onChange={event => setMaxCost(event.target.value)}
              data-testid="optimize-backtest-max-cost"
            />
            <Input
              label="Runtime limit (seconds)"
              type="number"
              min={0}
              step="any"
              value={maxRuntime}
              onChange={event => setMaxRuntime(event.target.value)}
              data-testid="optimize-backtest-max-runtime"
            />
          </div>
          <p className="field-hint">
            Limits are optional and apply to one run of the selection. Spend and runtime are
            estimated from the candidate&apos;s latest training runs, without judging; a case whose
            figure is unknown never counts as free.
          </p>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <Input
              label="Pinned cases"
              hint="Case ids, comma-separated: always selected."
              value={pinned}
              onChange={event => setPinned(event.target.value)}
              data-testid="optimize-backtest-pinned"
            />
            <Input
              label="Required tags"
              hint="Case categories, comma-separated: each must be covered."
              value={requiredTags}
              onChange={event => setRequiredTags(event.target.value)}
              data-testid="optimize-backtest-tags"
            />
          </div>
          <Button
            type="submit"
            variant="secondary"
            size="sm"
            disabled={splitAt === ''}
            loading={loading}
            loadingLabel="Backtesting…"
            data-testid="optimize-backtest-run"
          >
            Run backtest
          </Button>
        </form>

        {error && (
          <Alert variant="error" data-testid="optimize-backtest-error">
            Could not run the backtest: {error}
          </Alert>
        )}
        {backtest && <Result backtest={backtest} />}
      </CardBody>
    </Card>
  )
}
