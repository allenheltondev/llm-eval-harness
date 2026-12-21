/**
 * Benchmark vs production (#98): the benchmark's difficulty-tier routes beside what real
 * software factory jobs did with the same model at the same tier.
 *
 * Loaded on request (it reads every job in the production window). Two populations,
 * never pooled; every rate with its interval; each row's flags say why its numbers may
 * not transfer. Proposals are suggestions for a person: nothing here changes routing.
 */

import { Alert, Button, Card, CardBody, CardHeader, StatTile, StatusBadge } from '@readysetcloud/ui'
import type {
  BenchmarkRate,
  ProductionFlag,
  ProductionMeasure,
  ProductionProposal,
  ProductionRow
} from '../../api'
import { useProductionStore } from '../../stores'
import { pct, signedPoints, usd } from './benchmarkView'

/** What each flag means, in a reader's words. */
export const FLAG_TEXT: Record<ProductionFlag, string> = {
  sparse: 'Too few jobs on one side',
  config_drift: 'Config changed since the benchmark',
  selection_bias: 'Mostly tier-routed: chosen for the issue',
  workload_mismatch: 'Repositories the benchmark never ran on',
  trend_shift: 'Production changed within the window',
  inconsistent: 'Production and benchmark disagree',
  ambiguous_join: 'Two arms ran this model'
}

type Tone = 'success' | 'warning' | 'error' | 'primary' | 'neutral'

const STATUS: Record<ProductionProposal['status'], { tone: Tone; text: string }> = {
  proposed: { tone: 'primary', text: 'Proposed' },
  hold: { tone: 'warning', text: 'Hold' },
  no_change: { tone: 'success', text: 'No change' },
  none: { tone: 'neutral', text: 'No route' }
}

/** `18/20 90% (70–97%)`, or `—` with no decided jobs. */
export function rateText(rate: BenchmarkRate | null | undefined): string {
  if (!rate || rate.rate === null) return '—'
  const interval = rate.interval ? ` (${pct(rate.interval[0])}–${pct(rate.interval[1])})` : ''
  return `${rate.successes}/${rate.trials} ${pct(rate.rate)}${interval}`
}

/** A mean cost, with how many jobs reported one when not all did. */
export function costText(measure: ProductionMeasure | undefined): string {
  if (!measure || measure.mean === null) return '—'
  const partial = measure.reported < measure.of ? ` (${measure.reported}/${measure.of})` : ''
  return `${usd(measure.mean)}${partial}`
}

/** A median duration in minutes. */
export function minutes(measure: ProductionMeasure | undefined): string {
  if (!measure || measure.median === null) return '—'
  return `${(measure.median / 60).toFixed(1)}m`
}

export default function ProductionCard({ benchmarkId }: { benchmarkId: string }) {
  const comparison = useProductionStore(state =>
    state.benchmarkId === benchmarkId ? state.comparison : null
  )
  const loading = useProductionStore(state => state.benchmarkId === benchmarkId && state.loading)
  const error = useProductionStore(state =>
    state.benchmarkId === benchmarkId ? state.error : null
  )
  const load = useProductionStore(state => state.load)

  return (
    <Card role="region" aria-labelledby="production-heading" data-testid="card-production">
      <CardHeader className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 id="production-heading" className="text-sm font-semibold">
            Benchmark vs production
          </h3>
          <p className="text-xs text-muted-foreground">
            Each tier&apos;s route beside what real jobs did with the same model at the same tier,
            over the last 30 days.
          </p>
        </div>
        <Button
          size="sm"
          variant="secondary"
          loading={loading}
          onClick={() => void load(benchmarkId)}
          data-testid="production-load"
        >
          {comparison ? 'Compare again' : 'Compare with production'}
        </Button>
      </CardHeader>
      <CardBody className="space-y-3">
        {error && (
          <Alert variant="error" data-testid="production-error">
            {error.message}
          </Alert>
        )}
        {comparison && (
          <>
            <Alert variant="info" data-testid="production-caveat">
              {comparison.caveat}
            </Alert>
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <StatTile label="Production jobs read" value={comparison.production.jobs_read} />
              <StatTile label="Joinable" value={comparison.coverage.joinable} />
              <StatTile label="Benchmarked" value={comparison.coverage.benchmarked} />
              <StatTile
                label="Coverage"
                value={pct(comparison.coverage.rate)}
                data-testid="production-coverage"
              />
            </div>
            {comparison.rows.length === 0 ? (
              <p className="text-sm text-muted-foreground" data-testid="production-empty">
                Nothing to compare: no tier the benchmark routes, and no production job with a tier
                and a model.
              </p>
            ) : (
              <RowsTable rows={comparison.rows} />
            )}
            <Proposals proposals={comparison.proposals} />
            {comparison.warnings.length > 0 && (
              <ul
                className="list-disc space-y-1 pl-5 text-xs text-muted-foreground"
                data-testid="production-warnings"
              >
                {comparison.warnings.map(warning => (
                  <li key={warning}>{warning}</li>
                ))}
              </ul>
            )}
          </>
        )}
      </CardBody>
    </Card>
  )
}

function RowsTable({ rows }: { rows: ProductionRow[] }) {
  const head = [
    'Tier / model',
    'Benchmark success',
    'Production success',
    'Difference',
    'Merged',
    'Cost per job (bench / prod)',
    'Median time (bench / prod)',
    'Flags'
  ]
  return (
    <div className="overflow-x-auto">
      <table
        className="w-full text-sm"
        style={{ fontVariantNumeric: 'tabular-nums' }}
        data-testid="production-rows"
      >
        <thead>
          <tr className="border-b border-border text-left text-xs text-muted-foreground">
            {head.map(cell => (
              <th key={cell} scope="col" className="py-1 pr-3 font-normal">
                {cell}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map(row => (
            <tr key={`${row.tier}-${row.model}`} className="border-b border-border last:border-0">
              <th scope="row" className="py-1 pr-3 text-left font-normal">
                <span className="capitalize">{row.tier}</span> / {row.model}
                {row.recommended && (
                  <>
                    {' '}
                    <StatusBadge tone="primary">Route</StatusBadge>
                  </>
                )}
              </th>
              <td className="py-1 pr-3">{rateText(row.benchmark?.success_rate)}</td>
              <td className="py-1 pr-3">{rateText(row.production?.success_rate)}</td>
              <td className="py-1 pr-3">
                {row.difference
                  ? `${signedPoints(row.difference.difference)} (${signedPoints(
                      row.difference.interval[0]
                    )} to ${signedPoints(row.difference.interval[1])})`
                  : '—'}
              </td>
              <td className="py-1 pr-3">{rateText(row.production?.approval_rate)}</td>
              <td className="py-1 pr-3">
                {costText(row.benchmark?.cost_usd)} / {costText(row.production?.cost_usd)}
              </td>
              <td className="py-1 pr-3">
                {minutes(row.benchmark?.duration_seconds)} /{' '}
                {minutes(row.production?.duration_seconds)}
              </td>
              <td className="py-1 pr-3 text-xs">
                {row.flags.length === 0 ? '—' : row.flags.map(flag => FLAG_TEXT[flag]).join('; ')}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function Proposals({ proposals }: { proposals: ProductionProposal[] }) {
  if (proposals.length === 0) return null
  return (
    <div className="space-y-2" data-testid="production-proposals">
      <p className="text-sm font-medium">Proposed routing changes</p>
      <p className="text-xs text-muted-foreground">
        Suggestions for a person to approve and apply in the software factory&apos;s config. Nothing
        here changes routing.
      </p>
      <ul className="space-y-2 text-sm">
        {proposals.map(proposal => (
          <li key={proposal.tier} data-testid={`proposal-${proposal.tier}`}>
            <span className="font-medium capitalize">{proposal.tier}</span>:{' '}
            {proposal.current?.model ?? '—'} → {proposal.recommended.model ?? '—'}{' '}
            <StatusBadge tone={STATUS[proposal.status].tone}>
              {STATUS[proposal.status].text}
            </StatusBadge>
            {proposal.reasons.length > 0 && (
              <ul className="list-disc pl-5 text-xs text-muted-foreground">
                {proposal.reasons.map(reason => (
                  <li key={reason}>{reason}</li>
                ))}
              </ul>
            )}
            {proposal.rollback && (
              <ul className="list-disc pl-5 text-xs" data-testid={`rollback-${proposal.tier}`}>
                {proposal.rollback.criteria.map(criterion => (
                  <li key={criterion}>{criterion}</li>
                ))}
              </ul>
            )}
          </li>
        ))}
      </ul>
    </div>
  )
}
