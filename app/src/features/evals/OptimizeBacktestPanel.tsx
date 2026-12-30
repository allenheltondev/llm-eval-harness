/**
 * Backtest a case selection on comparisons it was not chosen from (#118).
 *
 * The split is chronological: pick a moment in the paired history, and the
 * server chooses cases from the comparisons before it alone, then says which
 * regressions at or after it those cases would have caught, which they would
 * have missed, and which evaluations it had to leave out, each with a link.
 * Reads `GET /evaluations/optimize-backtest`. Everything shown is an estimate
 * from history, and is labelled as one.
 */

import { useState } from 'react'
import { Alert, Badge, Button } from '@readysetcloud/ui'
import { api } from '../../api'
import type {
  OptimizeBacktest,
  OptimizeBacktestExclusion,
  OptimizeBacktestParams,
  OptimizeBacktestRegression,
  OptimizeBacktestSide
} from '../../api'
import { COST_ESTIMATE_NOTE, formatUsd } from '../../components/cost'
import { duration, percent } from './comparisonFormat'

export interface OptimizeBacktestPanelProps {
  /** The paired history to backtest: what the preview it follows was asked for. */
  history: Pick<
    OptimizeBacktestParams,
    'suite_name' | 'reference_arm' | 'candidate_arm' | 'since' | 'until' | 'execution'
  >
  /** When each candidate evaluation in it ran; the split belongs somewhere among them. */
  candidateTimes: string[]
}

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'
const linkClass = 'text-primary-700 underline'

/** The selection's limits, as typed. Left empty, a limit does not apply. */
const LIMITS = [
  { key: 'cases', label: 'Max cases', type: 'number', min: 1, step: 1 },
  { key: 'cost', label: 'Max est. cost (USD)', type: 'number', min: 0, step: 'any' },
  { key: 'runtime', label: 'Max est. runtime (s)', type: 'number', min: 0, step: 'any' },
  { key: 'pinned', label: 'Pinned cases', type: 'text', placeholder: 'comma-separated ids' },
  { key: 'tags', label: 'Required tags', type: 'text', placeholder: 'comma-separated categories' }
] as const

type Limits = Record<(typeof LIMITS)[number]['key'], string>

const NO_LIMITS: Limits = { cases: '', cost: '', runtime: '', pinned: '', tags: '' }

/** A server time as a `Date`. One with no zone is UTC, which is how local history keeps them. */
function parseTs(ts: string): Date {
  return new Date(/(Z|[+-]\d{2}:\d{2})$/.test(ts) ? ts : `${ts}Z`)
}

function formatTs(ts: string): string {
  return parseTs(ts).toLocaleString()
}

/** A moment as a `datetime-local` input holds it: the reader's own clock, to the second. */
function toInputValue(date: Date): string {
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 19)
}

function toNumber(value: string): number | undefined {
  return value.trim() === '' ? undefined : Number(value)
}

function toList(value: string): string[] {
  return value
    .split(',')
    .map(item => item.trim())
    .filter(item => item !== '')
}

function countOf(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? '' : 's'}`
}

/** One side of the split: how many comparisons, and the dates they cover. */
function Side({
  label,
  side,
  testId
}: {
  label: string
  side: OptimizeBacktestSide
  testId: string
}) {
  return (
    <div data-testid={testId}>
      <dt className="font-medium">{label}</dt>
      <dd>
        {countOf(side.count, 'comparison')}
        {side.count > 0 && `, ${side.regressions} with a regression`}
      </dd>
      {side.from !== null && side.to !== null && (
        <dd className="text-xs text-muted-foreground">
          {formatTs(side.from)} to {formatTs(side.to)}
        </dd>
      )}
    </div>
  )
}

function Selection({ backtest }: { backtest: OptimizeBacktest }) {
  const { selected_ids: ids, totals } = backtest.selection
  if (ids.length === 0) {
    return (
      <p className="text-sm" data-testid="backtest-selection">
        No case was selected: none that fits the limits caught a regression in training.
      </p>
    )
  }
  const runtime =
    totals.runtime_s === null ? 'unknown' : duration(Math.round(totals.runtime_s * 1000))
  return (
    <p className="text-sm" data-testid="backtest-selection">
      Selected {ids.length} of {countOf(backtest.selection_inputs.length, 'case')} using training
      alone: <span className="font-mono text-xs break-words">{ids.join(', ')}</span>.{' '}
      <span title={COST_ESTIMATE_NOTE}>
        Est. cost {formatUsd(totals.cost_usd)}, est. runtime {runtime}.
      </span>
    </p>
  )
}

/** The held-out regressions on one side of the verdict, each linked to its evaluation. */
function Regressions({
  title,
  regressions,
  testId
}: {
  title: string
  regressions: OptimizeBacktestRegression[]
  testId: string
}) {
  if (regressions.length === 0) return null
  return (
    <section data-testid={testId}>
      <h5 className="text-sm font-medium">
        {title} ({regressions.length})
      </h5>
      <ul className="mt-1 space-y-2 text-sm">
        {regressions.map(entry => (
          <li key={entry.evaluation_id}>
            <a className={`${linkClass} font-mono text-xs break-all`} href={entry.link}>
              {entry.evaluation_id}
            </a>{' '}
            <span className="text-muted-foreground">
              {formatTs(entry.ts)} ·{' '}
              {entry.detected_by.length > 0
                ? `caught by ${entry.detected_by.join(', ')}`
                : `caught only by ${entry.caught_by.join(', ')}, not selected`}
            </span>
            {entry.compare_link !== null && (
              <>
                {' · '}
                <a className={linkClass} href={entry.compare_link}>
                  Compare arms
                </a>
              </>
            )}
            {entry.novel && (
              <span className="block text-xs text-muted-foreground">
                Novel: no case that caught it had caught a regression in training.
              </span>
            )}
          </li>
        ))}
      </ul>
    </section>
  )
}

const SIDE_LABELS = { training: 'training', heldout: 'held-out' } as const

function Exclusions({ exclusions }: { exclusions: OptimizeBacktestExclusion[] }) {
  if (exclusions.length === 0) return null
  // Another user's history is only ever counted.
  const hidden = exclusions.filter(entry => entry.evaluation_id === null).length
  return (
    <section data-testid="backtest-exclusions">
      <h5 className="text-sm font-medium">Left out ({exclusions.length})</h5>
      <ul className="mt-1 space-y-1 text-sm text-muted-foreground">
        {exclusions.map(entry =>
          entry.evaluation_id === null ? null : (
            <li key={`${entry.evaluation_id}-${entry.reason}`}>
              <a
                className={`${linkClass} font-mono text-xs break-all`}
                href={entry.link ?? undefined}
              >
                {entry.evaluation_id}
              </a>{' '}
              {entry.side !== null && `(${SIDE_LABELS[entry.side]}) `}
              {entry.message}
            </li>
          )
        )}
        {hidden > 0 && (
          <li>{countOf(hidden, 'evaluation')} recorded by other users, not shown here.</li>
        )}
      </ul>
    </section>
  )
}

function Result({ backtest }: { backtest: OptimizeBacktest }) {
  const held = backtest.heldout_results
  return (
    <div className="space-y-3 border-t border-border pt-4" data-testid="backtest-result">
      <div className="flex flex-wrap items-center gap-2">
        <h4 className="text-sm font-medium">Split at {formatTs(backtest.split_at)}</h4>
        <Badge variant="primary" data-testid="backtest-label">
          {backtest.label}
        </Badge>
      </div>

      <dl className="grid gap-3 text-sm sm:grid-cols-2">
        <Side label="Training" side={backtest.training} testId="backtest-training" />
        <Side label="Held-out" side={backtest.heldout} testId="backtest-heldout" />
      </dl>

      {backtest.feasible ? (
        <>
          <Selection backtest={backtest} />
          <p className="text-sm font-medium" role="status" data-testid="backtest-rate">
            {held.detection_rate === null
              ? 'No held-out comparison regressed, so there is no detection rate to estimate.'
              : `An estimated ${percent(held.detection_rate)} detection rate: these cases would ` +
                `have caught ${held.detected} of ${countOf(held.regressions_total, 'held-out regression')}.`}
          </p>
          <Regressions title="Missed" regressions={held.missed_links} testId="backtest-missed" />
          <Regressions
            title="Detected"
            regressions={held.detected_links}
            testId="backtest-detected"
          />
        </>
      ) : (
        <Alert variant="info" data-testid="backtest-infeasible">
          <p className="font-medium">There is no selection to backtest.</p>
          <ul className="mt-1 list-disc pl-5">
            {backtest.reasons.map((reason, index) => {
              const about = reason.case_id ?? reason.tag ?? reason.tags?.join(', ')
              return (
                <li key={index}>
                  {about && <span className="font-mono text-xs">{about}: </span>}
                  {reason.message}
                </li>
              )
            })}
          </ul>
        </Alert>
      )}

      <Exclusions exclusions={backtest.exclusions} />
    </div>
  )
}

export default function OptimizeBacktestPanel({
  history,
  candidateTimes
}: OptimizeBacktestPanelProps) {
  const times = candidateTimes.map(parseTs).sort((a, b) => a.getTime() - b.getTime())
  const splittable = times.length >= 2
  // Starts with the latest three in ten held out, which is never none and never all of them.
  const [splitAt, setSplitAt] = useState(() =>
    splittable ? toInputValue(times[Math.floor(times.length * 0.7)]) : ''
  )
  const [limits, setLimits] = useState<Limits>(NO_LIMITS)
  const [backtest, setBacktest] = useState<OptimizeBacktest | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function run() {
    setLoading(true)
    setError(null)
    try {
      setBacktest(
        await api.evaluations.optimizeBacktest({
          ...history,
          split_at: new Date(splitAt).toISOString(),
          max_cases: toNumber(limits.cases),
          max_cost_usd: toNumber(limits.cost),
          max_runtime_s: toNumber(limits.runtime),
          pinned_ids: toList(limits.pinned),
          required_tags: toList(limits.tags)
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
    <section
      className="space-y-4 border-t border-border pt-4"
      aria-labelledby="backtest-heading"
      data-testid="backtest"
    >
      <div className="space-y-1">
        <h3 id="backtest-heading" className="text-sm font-semibold">
          Backtest on unseen comparisons
        </h3>
        <p className="text-sm text-muted-foreground">
          Chooses cases using only the comparisons before the split, then checks which regressions
          after it those cases would have caught. The results are estimates from past evaluations,
          not a forecast.
        </p>
      </div>

      {splittable ? (
        <>
          <div className="flex flex-wrap items-end gap-3">
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Split at</span>
              <input
                type="datetime-local"
                step={1}
                className={inputClass}
                aria-describedby="backtest-range"
                data-testid="backtest-split"
                value={splitAt}
                onChange={event => setSplitAt(event.target.value)}
              />
            </label>
            {LIMITS.map(({ key, label, ...input }) => (
              <label key={key} className="flex flex-col gap-1 text-sm">
                <span className="font-medium">{label}</span>
                <input
                  {...input}
                  className={`${inputClass} w-44`}
                  data-testid={`backtest-${key}`}
                  value={limits[key]}
                  onChange={event => setLimits({ ...limits, [key]: event.target.value })}
                />
              </label>
            ))}
            <Button
              variant="secondary"
              size="sm"
              loading={loading}
              loadingLabel="Backtesting…"
              disabled={splitAt === ''}
              data-testid="backtest-run"
              onClick={() => void run()}
            >
              Run backtest
            </Button>
          </div>
          <p id="backtest-range" className="text-xs text-muted-foreground">
            {times.length} candidate evaluations ran from {times[0].toLocaleString()} to{' '}
            {times[times.length - 1].toLocaleString()}. One made exactly at the split is held out.
          </p>
        </>
      ) : (
        <p className="text-sm" data-testid="backtest-too-short">
          A backtest needs at least two candidate evaluations: one to choose cases from and one to
          test them on.
        </p>
      )}

      {error && (
        <Alert variant="error" data-testid="backtest-error">
          {error}
        </Alert>
      )}

      {backtest && <Result backtest={backtest} />}
    </section>
  )
}
