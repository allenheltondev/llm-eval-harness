/**
 * Case reliability for one reference/candidate arm pair (#116): a sortable table
 * with one row per case (evidence, pass rates, regressions, repeat disagreement,
 * cost and duration), a row that opens its failure patterns, unique regressions
 * and overlap, and the overlap between cases on shared paired observations.
 *
 * The server computes every number (`evals/optimize_reliability.py`); this file
 * only formats them and asks the server to sort.
 */

import { useState } from 'react'
import { Card, CardBody, CardHeader, EmptyState } from '@readysetcloud/ui'
import type {
  OptimizeCaseReliability,
  OptimizeMeasure,
  OptimizeOverlapPair,
  OptimizeReliability,
  OptimizeRate,
  OptimizeSortKey
} from '../../api'

export interface OptimizeReliabilityTableProps {
  summary: OptimizeReliability
  /** Ask for the table in another order; the server sorts. */
  onSort: (by: OptimizeSortKey, descending: boolean) => void
}

/** A column header that sorts the table, with the direction it currently runs. */
function SortHeader({
  column,
  label,
  sort,
  onSort
}: {
  column: OptimizeSortKey
  label: string
  sort: OptimizeReliability['sort']
  onSort: (key: OptimizeSortKey) => void
}) {
  const active = sort.by === column
  return (
    <th
      scope="col"
      className="py-1 pr-3"
      aria-sort={active ? (sort.descending ? 'descending' : 'ascending') : 'none'}
    >
      <button
        type="button"
        className="font-medium hover:underline"
        data-testid={`reliability-sort-${column}`}
        onClick={() => onSort(column)}
      >
        {label}
        {active ? (sort.descending ? ' ↓' : ' ↑') : ''}
      </button>
    </th>
  )
}

/** A rate as a whole percentage, or a dash when no verdict backs it. */
export function formatRate(rate: number | null): string {
  return rate === null ? '—' : `${Math.round(rate * 100)}%`
}

/** A candidate-minus-reference difference in percentage points, signed. */
export function formatDelta(delta: number | null): string {
  if (delta === null) return '—'
  const points = Math.round(delta * 100)
  if (points === 0) return '0 pts'
  return `${points > 0 ? '+' : ''}${points} pts`
}

function formatCost(value: number | null): string {
  return value === null ? '—' : `$${value.toFixed(4)}`
}

function formatSeconds(value: number | null): string {
  return value === null ? '—' : `${value.toFixed(2)} s`
}

function rateLabel(rate: OptimizeRate): string {
  return rate.denominator === 0
    ? '— (no verdicts)'
    : `${formatRate(rate.rate)} (${rate.passed}/${rate.denominator})`
}

function MeasureCell({
  measure,
  format
}: {
  measure: OptimizeMeasure
  format: (v: number | null) => string
}) {
  return (
    <span>
      {format(measure.mean)}
      {measure.missing > 0 && (
        <span className="block text-xs text-muted-foreground">{measure.missing} missing</span>
      )}
    </span>
  )
}

/** The overlap pairs that involve this case, from this case's side. */
function pairsFor(id: string, overlap: OptimizeOverlapPair[]) {
  return overlap
    .filter(pair => pair.left === id || pair.right === id)
    .map(pair => {
      const thisIsLeft = pair.left === id
      return {
        other: thisIsLeft ? pair.right : pair.left,
        shared: pair.shared_denominator,
        both: pair.both_caught,
        only_this: thisIsLeft ? pair.only_left : pair.only_right,
        only_other: thisIsLeft ? pair.only_right : pair.only_left,
        jaccard: pair.jaccard
      }
    })
}

function CaseDetail({
  row,
  overlap
}: {
  row: OptimizeCaseReliability
  overlap: OptimizeOverlapPair[]
}) {
  const pairs = pairsFor(row.id, overlap)
  const { regressions } = row
  return (
    <div className="grid gap-4 text-sm md:grid-cols-3" data-testid={`reliability-detail-${row.id}`}>
      <section>
        <h4 className="font-medium">Unique regressions</h4>
        {regressions.unique_comparison_ids.length > 0 ? (
          <ul className="mt-1 space-y-1" data-testid={`reliability-unique-${row.id}`}>
            {regressions.unique_comparison_ids.map(id => (
              <li key={id} className="font-mono text-xs">
                {id}
              </li>
            ))}
          </ul>
        ) : (
          <p className="mt-1 text-muted-foreground">
            {regressions.caught === 0
              ? 'No regressions caught.'
              : 'Every regression this case catches is also caught by another case.'}
          </p>
        )}
        <p className="mt-2 text-xs text-muted-foreground">
          Caught in {regressions.caught} comparison{regressions.caught === 1 ? '' : 's'}.
        </p>
      </section>

      <section>
        <h4 className="font-medium">Failure patterns</h4>
        {row.failure_patterns.length > 0 ? (
          <ul className="mt-1 space-y-2" data-testid={`reliability-patterns-${row.id}`}>
            {row.failure_patterns.map(entry => (
              <li key={entry.pattern}>
                <span className="break-words">{entry.pattern}</span>{' '}
                <span className="text-xs text-muted-foreground">× {entry.count}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="mt-1 text-muted-foreground">
            No failure reasons recorded for this case&apos;s failures.
          </p>
        )}
      </section>

      <section>
        <h4 className="font-medium">Overlap with other cases</h4>
        {pairs.length > 0 ? (
          <ul className="mt-1 space-y-2" data-testid={`reliability-case-overlap-${row.id}`}>
            {pairs.map(pair => (
              <li key={pair.other} className="text-xs">
                <span className="font-mono">{pair.other}</span>: shared {pair.shared} · both{' '}
                {pair.both} · only this {pair.only_this} · only other {pair.only_other} · Jaccard{' '}
                {pair.jaccard === null ? '—' : pair.jaccard.toFixed(2)}
              </li>
            ))}
          </ul>
        ) : (
          <p className="mt-1 text-muted-foreground">No other cases to overlap with.</p>
        )}
      </section>
    </div>
  )
}

export default function OptimizeReliabilityTable({
  summary,
  onSort
}: OptimizeReliabilityTableProps) {
  const [openId, setOpenId] = useState<string | null>(null)
  const { sort, totals, overlap, cases } = summary

  function sortBy(key: OptimizeSortKey) {
    // Re-selecting the column flips it; a new column starts with the highest first,
    // and the case id starts ascending.
    const descending = key === sort.by ? !sort.descending : key !== 'id'
    onSort(key, descending)
  }

  const overlapping = overlap
    .filter(pair => pair.both_caught + pair.only_left + pair.only_right > 0)
    .sort(
      (a, b) => (b.jaccard ?? -1) - (a.jaccard ?? -1) || b.shared_denominator - a.shared_denominator
    )

  const excludedReasons = summary.exclusions.reduce<Record<string, number>>((counts, entry) => {
    counts[entry.reason] = (counts[entry.reason] ?? 0) + 1
    return counts
  }, {})

  return (
    <Card role="region" aria-labelledby="reliability-heading" data-testid="reliability">
      <CardHeader>
        <h3 id="reliability-heading" className="card-title">
          Case reliability
        </h3>
      </CardHeader>
      <CardBody className="space-y-4">
        <p className="text-sm" data-testid="reliability-summary">
          {totals.comparisons} comparison{totals.comparisons === 1 ? '' : 's'} ·{' '}
          {totals.regressions} regression{totals.regressions === 1 ? '' : 's'} · {totals.cases} case
          {totals.cases === 1 ? '' : 's'}
          {totals.excluded > 0 &&
            ` · ${totals.excluded} comparison${totals.excluded === 1 ? '' : 's'} excluded (${Object.entries(
              excludedReasons
            )
              .map(([reason, count]) => `${count} ${reason.replace(/_/g, ' ')}`)
              .join(', ')})`}
        </p>

        {cases.length === 0 ? (
          <EmptyState title="No cases" description="This suite defines no cases to summarize." />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm" data-testid="reliability-table">
              <thead>
                <tr className="text-left">
                  <SortHeader column="id" label="Case" sort={sort} onSort={sortBy} />
                  <SortHeader column="evidence" label="Evidence" sort={sort} onSort={sortBy} />
                  <SortHeader
                    column="candidate_pass_rate"
                    label="Candidate pass rate"
                    sort={sort}
                    onSort={sortBy}
                  />
                  <SortHeader
                    column="regressions_caught"
                    label="Regressions caught"
                    sort={sort}
                    onSort={sortBy}
                  />
                  <th scope="col" className="py-1 pr-3">
                    Tags
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Reference pass rate
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Arm difference
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Repeat disagreement
                  </th>
                  <SortHeader column="cost_mean" label="Cost (mean)" sort={sort} onSort={sortBy} />
                  <th scope="col" className="py-1 pr-3">
                    Duration (mean)
                  </th>
                  <th scope="col" className="py-1">
                    <span className="sr-only">Details</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {cases.map(row => {
                  const open = openId === row.id
                  return (
                    <Row
                      key={row.id}
                      row={row}
                      open={open}
                      overlap={overlap}
                      onToggle={() => setOpenId(open ? null : row.id)}
                    />
                  )
                })}
              </tbody>
            </table>
          </div>
        )}

        <div>
          <h4 className="text-sm font-medium">Overlap</h4>
          {overlapping.length === 0 ? (
            <p
              className="mt-1 text-sm text-muted-foreground"
              data-testid="reliability-overlap-empty"
            >
              No pair of cases catches a regression on the same comparison, so there is no overlap
              to show.
            </p>
          ) : (
            <table className="mt-1 w-full text-sm" data-testid="reliability-overlap">
              <thead>
                <tr className="text-left">
                  <th scope="col" className="py-1 pr-3">
                    Pair
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Shared paired observations
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Both catch
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Only left
                  </th>
                  <th scope="col" className="py-1 pr-3">
                    Only right
                  </th>
                  <th scope="col" className="py-1">
                    Jaccard
                  </th>
                </tr>
              </thead>
              <tbody>
                {overlapping.map(pair => (
                  <tr
                    key={`${pair.left}|${pair.right}`}
                    data-testid={`reliability-overlap-${pair.left}-${pair.right}`}
                  >
                    <td className="py-1 pr-3 font-mono text-xs">
                      {pair.left} × {pair.right}
                    </td>
                    <td className="py-1 pr-3">{pair.shared_denominator}</td>
                    <td className="py-1 pr-3">{pair.both_caught}</td>
                    <td className="py-1 pr-3">{pair.only_left}</td>
                    <td className="py-1 pr-3">{pair.only_right}</td>
                    <td className="py-1">
                      {pair.jaccard === null ? '—' : pair.jaccard.toFixed(2)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </CardBody>
    </Card>
  )
}

function Row({
  row,
  open,
  overlap,
  onToggle
}: {
  row: OptimizeCaseReliability
  open: boolean
  overlap: OptimizeOverlapPair[]
  onToggle: () => void
}) {
  const { evidence, regressions } = row
  return (
    <>
      <tr data-testid={`reliability-row-${row.id}`} className="border-t border-border align-top">
        <td className="py-1 pr-3">
          <span className="font-mono text-xs">{row.id}</span>
          {row.critical && <span className="ml-2 text-xs font-medium">critical</span>}
          {row.category && (
            <span className="block text-xs text-muted-foreground">{row.category}</span>
          )}
        </td>
        <td className="py-1 pr-3">
          {evidence.paired} paired / {evidence.comparisons}
          {evidence.low_evidence && (
            <span
              className="block text-xs text-muted-foreground"
              data-testid={`reliability-low-${row.id}`}
            >
              low evidence
            </span>
          )}
        </td>
        <td className="py-1 pr-3">
          <span data-testid={`reliability-candidate-rate-${row.id}`}>
            {rateLabel(row.pass_rate.candidate)}
          </span>
        </td>
        <td className="py-1 pr-3">
          {regressions.caught}
          {regressions.caught > 0 && (
            <span className="block text-xs text-muted-foreground">{regressions.unique} unique</span>
          )}
        </td>
        <td className="py-1 pr-3">{row.tags.length > 0 ? row.tags.join(', ') : '—'}</td>
        <td className="py-1 pr-3">{rateLabel(row.pass_rate.reference)}</td>
        <td className="py-1 pr-3">{formatDelta(row.arm_difference)}</td>
        <td className="py-1 pr-3">
          {row.repeat_disagreement.observations === 0
            ? '—'
            : `${row.repeat_disagreement.disagreements} of ${row.repeat_disagreement.observations}`}
        </td>
        <td className="py-1 pr-3">
          <MeasureCell measure={row.cost} format={formatCost} />
        </td>
        <td className="py-1 pr-3">
          <MeasureCell measure={row.duration} format={formatSeconds} />
        </td>
        <td className="py-1">
          <button
            type="button"
            className="text-xs underline"
            aria-expanded={open}
            aria-controls={`reliability-detail-row-${row.id}`}
            data-testid={`reliability-open-${row.id}`}
            onClick={onToggle}
          >
            {open ? 'Close' : 'Open'}
          </button>
        </td>
      </tr>
      {open && (
        <tr id={`reliability-detail-row-${row.id}`}>
          <td colSpan={11} className="pb-4 pt-1">
            <CaseDetail row={row} overlap={overlap} />
          </td>
        </tr>
      )}
    </>
  )
}
