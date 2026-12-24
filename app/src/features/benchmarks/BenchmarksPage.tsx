/**
 * The Benchmarks tab: one software factory benchmark, drawn.
 *
 * Each card answers one question a model brief asks, in the order a reader
 * weighs them: is it as good (quality, and against the baseline), what does it
 * cost and how long does it take, can it be trusted with tools, does it hold up
 * on big inputs and hard tasks, and where exactly did each arm pass or fail.
 * Every chart can be swapped for the same numbers as a table.
 */

import { useEffect, useMemo, useState, type ReactNode } from 'react'
import {
  Alert,
  Button,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ErrorState,
  SegmentedControl,
  Select,
  SkeletonLoader,
  StatTile,
  StatusBadge
} from '@readysetcloud/ui'
import type { AttemptComparison, BenchmarkReport, BenchmarkTaskRan } from '../../api'
import { api } from '../../api'
import { selectBaseline, useBenchmarkStore } from '../../stores'
import AttemptCompareView from '../../components/AttemptCompareView'
import { BenchEditor, NewBenchForm } from './BenchBuilder'
import ProductionCard from './ProductionCard'
import { SuitesPanel } from './SuitesPanel'
import {
  armRows,
  EXCLUDED_REASONS,
  basisText,
  duration,
  familySlots,
  frontier,
  headlineLabel,
  headlineOf,
  inputSizeMatrix,
  pct,
  ranLabel,
  signedPoints,
  tagMatrix,
  taskRows,
  tierView,
  usd,
  versusBaseline,
  type ArmRow,
  type CellStatus,
  type CellView
} from './benchmarkView'
import {
  BarChart,
  FamilyLegend,
  Heatmap,
  IntervalChart,
  RangeChart,
  ScatterChart,
  StatusLegend,
  StatusSwatch
} from './charts'

export interface BenchmarksPageProps {
  /** The benchmark in the address bar, if any. */
  benchmarkId: string | null
  onSelectBenchmark: (benchmarkId: string | null) => void
}

export default function BenchmarksPage({ benchmarkId, onSelectBenchmark }: BenchmarksPageProps) {
  const benchmarks = useBenchmarkStore(state => state.benchmarks)
  const loaded = useBenchmarkStore(state => state.benchmarksLoaded)
  const loading = useBenchmarkStore(state => state.benchmarksLoading)
  const loadBenchmarks = useBenchmarkStore(state => state.loadBenchmarks)
  const openBenchmark = useBenchmarkStore(state => state.openBenchmark)

  useEffect(() => {
    if (!loaded && !loading) void loadBenchmarks()
  }, [loaded, loading, loadBenchmarks])

  // The address bar decides the benchmark; with none, the most recent one opens.
  const current = benchmarkId ?? benchmarks[0]?.benchmark_id ?? null
  useEffect(() => {
    if (current) void openBenchmark(current)
  }, [current, openBenchmark])

  const [creating, setCreating] = useState(false)
  const bench = useBenchmarkStore(state => state.bench)

  return (
    <div className="bench-viz space-y-4" data-testid="benchmarks-page">
      <SuitesPanel
        bench={bench && bench.benchmark_id === current ? bench : null}
        onLaunched={onSelectBenchmark}
      />
      {creating && (
        <NewBenchForm
          onCreated={id => {
            setCreating(false)
            onSelectBenchmark(id)
          }}
          onCancel={() => setCreating(false)}
        />
      )}
      <PageBody
        benchmarkId={benchmarkId}
        current={current}
        onSelectBenchmark={onSelectBenchmark}
        onNew={creating ? null : () => setCreating(true)}
      />
    </div>
  )
}

function PageBody({
  benchmarkId,
  current,
  onSelectBenchmark,
  onNew
}: {
  benchmarkId: string | null
  current: string | null
  onSelectBenchmark: (benchmarkId: string | null) => void
  /** Opens the new-benchmark form; `null` while it is open. */
  onNew: (() => void) | null
}) {
  const bench = useBenchmarkStore(state => state.bench)
  const benchmarks = useBenchmarkStore(state => state.benchmarks)
  const loaded = useBenchmarkStore(state => state.benchmarksLoaded)
  const error = useBenchmarkStore(state => state.benchmarksError)
  const truncated = useBenchmarkStore(state => state.truncated)
  const loadBenchmarks = useBenchmarkStore(state => state.loadBenchmarks)

  if (error) {
    return (
      <ErrorState
        heading="Benchmarks could not be loaded"
        message={error.message}
        action={{ label: 'Try again', onClick: () => void loadBenchmarks() }}
      />
    )
  }
  if (!loaded) return <SkeletonLoader count={4} />
  if (benchmarks.length === 0 && !benchmarkId) {
    return (
      <EmptyState
        title="No benchmarks yet"
        description={
          <>
            Build one here, or run one with <code>nimbus bench run</code>. This lists benchmarks
            built here and those with jobs finished in the last 30 days.
          </>
        }
        action={
          onNew ? (
            <Button onClick={onNew} data-testid="new-bench-open">
              New benchmark
            </Button>
          ) : undefined
        }
      />
    )
  }

  return (
    <>
      <BenchmarkControls current={current} onSelectBenchmark={onSelectBenchmark} onNew={onNew} />
      {bench && bench.benchmark_id === current && <BenchEditor bench={bench} />}
      {truncated && (
        <Alert variant="info">
          More jobs finished in the last 30 days than one listing reads, so older benchmarks may be
          missing.
        </Alert>
      )}
      <ReportView />
    </>
  )
}

/* -------------------------------------------------------------------------- */
/* The filter row                                                             */
/* -------------------------------------------------------------------------- */

/** `1 task`, `3 tasks`. */
export function count(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? '' : 's'}`
}

function BenchmarkControls({
  current,
  onSelectBenchmark,
  onNew
}: {
  current: string | null
  onSelectBenchmark: (benchmarkId: string | null) => void
  onNew: (() => void) | null
}) {
  const benchmarks = useBenchmarkStore(state => state.benchmarks)
  const report = useBenchmarkStore(state => state.report)
  const baseline = useBenchmarkStore(selectBaseline)
  const setBaseline = useBenchmarkStore(state => state.setBaseline)
  const refresh = useBenchmarkStore(state => state.refresh)
  const reportLoading = useBenchmarkStore(state => state.reportLoading)
  const listed = benchmarks.some(benchmark => benchmark.benchmark_id === current)

  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-[2fr_1fr_auto_auto] sm:items-end">
      <Select
        label="Benchmark"
        data-testid="benchmark-select"
        value={current ?? ''}
        onChange={event => onSelectBenchmark(event.target.value || null)}
      >
        {!listed && current && <option value={current}>{current}</option>}
        {benchmarks.map(benchmark => (
          <option key={benchmark.benchmark_id} value={benchmark.benchmark_id}>
            {benchmark.benchmark_id} · {count(benchmark.arms.length, 'arm')} ·{' '}
            {count(benchmark.task_count, 'task')}
            {benchmark.stored && benchmark.jobs === 0 ? ' · not run yet' : ''}
          </option>
        ))}
      </Select>
      <Select
        label="Compare against"
        data-testid="benchmark-baseline"
        value={baseline ?? ''}
        disabled={!report}
        onChange={event => setBaseline(event.target.value)}
      >
        {(report?.arms ?? []).map(arm => (
          <option key={arm} value={arm}>
            {arm}
          </option>
        ))}
      </Select>
      <Button variant="secondary" loading={reportLoading} onClick={() => void refresh()}>
        Refresh
      </Button>
      <Button onClick={() => onNew?.()} disabled={!onNew} data-testid="new-bench-open">
        New benchmark
      </Button>
    </div>
  )
}

/* -------------------------------------------------------------------------- */
/* The report                                                                 */
/* -------------------------------------------------------------------------- */

function ReportView() {
  const report = useBenchmarkStore(state => state.report)
  const reportError = useBenchmarkStore(state => state.reportError)
  const reportLoading = useBenchmarkStore(state => state.reportLoading)
  const refresh = useBenchmarkStore(state => state.refresh)
  const baseline = useBenchmarkStore(selectBaseline)
  const bench = useBenchmarkStore(state => state.bench)

  // A bench with nothing in it yet has no report: the editor above says what to do.
  if (reportError?.code === 'not_found' && bench) return null
  if (reportError) {
    return (
      <ErrorState
        heading="This benchmark's report could not be loaded"
        message={reportError.message}
        action={{ label: 'Try again', onClick: () => void refresh() }}
      />
    )
  }
  if (!report) return reportLoading ? <SkeletonLoader count={6} /> : null
  return (
    <div className={reportLoading ? 'space-y-4 opacity-60 transition-opacity' : 'space-y-4'}>
      <Report report={report} baseline={baseline ?? report.arms[0]} />
    </div>
  )
}

function Report({ report, baseline }: { report: BenchmarkReport; baseline: string }) {
  const rows = useMemo(() => armRows(report), [report])
  const slots = useMemo(() => familySlots(report), [report])
  const families = Object.entries(slots).map(([name, slot]) => ({ name, slot }))
  const headline = headlineOf(report)
  const label = headlineLabel(headline)
  const issues = report.grading_issues ?? []

  return (
    <>
      <Overview report={report} />
      {issues.length > 0 && (
        <Alert variant="error" data-testid="benchmark-grading-issues">
          <p className="font-medium">Not a fair ranking yet</p>
          <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
            {issues.map(issue => (
              <li key={issue}>{issue}</li>
            ))}
          </ul>
        </Alert>
      )}
      {report.warnings.filter(w => !issues.includes(w)).length > 0 && (
        <Alert variant="info" data-testid="benchmark-warnings">
          <p className="font-medium">Before you rely on this</p>
          <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
            {report.warnings
              .filter(w => !issues.includes(w))
              .map(warning => (
                <li key={warning}>{warning}</li>
              ))}
          </ul>
        </Alert>
      )}
      {report.arms.every(arm => (report.summary[arm]?.decided ?? 0) === 0) ? (
        <>
          <Alert variant="info" data-testid="benchmark-nothing-finished">
            Nothing has finished yet. Results fill in here as each job finishes; press Refresh to
            check.
          </Alert>
          <TasksCard report={report} />
        </>
      ) : (
        <Charts report={report} rows={rows} families={families} baseline={baseline} label={label} />
      )}
    </>
  )
}

function Charts({
  report,
  rows,
  families,
  baseline,
  label
}: {
  report: BenchmarkReport
  rows: ArmRow[]
  families: { name: string; slot: number | null }[]
  baseline: string
  label: string
}) {
  return (
    <>
      <FamilyLegend families={families} />
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <QualityCard rows={rows} label={label} />
        <VersusCard report={report} rows={rows} baseline={baseline} label={label} />
        <CostCard rows={rows} label={label} />
        <TimeCard rows={rows} />
        <ToolsCard rows={rows} />
        <InputSizeCard report={report} label={label} />
      </div>
      <TagCard report={report} label={label} />
      <TierCard report={report} label={label} />
      {report.tiers && Object.keys(report.tiers).length > 0 && (
        <ProductionCard benchmarkId={report.benchmark_id} />
      )}
      <TasksCard report={report} />
    </>
  )
}

function Overview({ report }: { report: BenchmarkReport }) {
  const status = report.complete
    ? { tone: 'success' as const, text: 'Complete' }
    : { tone: 'warning' as const, text: `${report.pending} pending` }
  return (
    <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
      <StatTile label="Arms" value={report.arms.length} />
      <StatTile label="Tasks" value={report.tasks.length} />
      <StatTile
        label="Comparable tasks"
        value={report.comparable_tasks ?? '—'}
        data-testid="benchmark-comparable"
      />
      <StatTile label="Trials per task" value={report.trials} />
      <StatTile
        label="Status"
        value={<StatusBadge tone={status.tone}>{status.text}</StatusBadge>}
        data-testid="benchmark-status"
      />
    </div>
  )
}

/* -------------------------------------------------------------------------- */
/* Cards                                                                      */
/* -------------------------------------------------------------------------- */

type View = 'chart' | 'table'

/** A card for one question: its title, what it answers, and a chart/table switch. */
function ChartCard({
  id,
  title,
  question,
  chart,
  table,
  footer
}: {
  id: string
  title: string
  question: string
  chart: ReactNode
  table: ReactNode
  footer?: ReactNode
}) {
  const [view, setView] = useState<View>('chart')
  return (
    <Card role="region" aria-labelledby={`${id}-heading`} data-testid={`card-${id}`}>
      <CardHeader className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 id={`${id}-heading`} className="text-sm font-semibold">
            {title}
          </h3>
          <p className="text-xs text-muted-foreground">{question}</p>
        </div>
        <SegmentedControl<View>
          aria-label={`${title}: chart or table`}
          value={view}
          onChange={setView}
          options={[
            { value: 'chart', label: 'Chart' },
            { value: 'table', label: 'Table' }
          ]}
        />
      </CardHeader>
      <CardBody className="space-y-2">
        {view === 'chart' ? chart : table}
        {footer && <div className="text-xs text-muted-foreground">{footer}</div>}
      </CardBody>
    </Card>
  )
}

function DataTable({ head, rows }: { head: string[]; rows: ReactNode[][] }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm" style={{ fontVariantNumeric: 'tabular-nums' }}>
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
          {rows.map((cells, index) => (
            <tr key={index} className="border-b border-border last:border-0">
              {cells.map((cell, column) =>
                column === 0 ? (
                  <th key={column} scope="row" className="py-1 pr-3 text-left font-normal">
                    {cell}
                  </th>
                ) : (
                  <td key={column} className="py-1 pr-3">
                    {cell}
                  </td>
                )
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function describe(row: ArmRow): string {
  return [row.model, row.effort && `${row.effort} effort`, row.adapter].filter(Boolean).join(' · ')
}

function QualityCard({ rows, label }: { rows: ArmRow[]; label: string }) {
  return (
    <ChartCard
      id="quality"
      title={label}
      question="How often each arm's change passed, with its 95% interval."
      chart={
        <IntervalChart
          ariaLabel={`${label} per arm`}
          rows={rows.map(row => ({
            key: row.arm,
            label: row.arm,
            value: row.rate,
            low: row.low,
            high: row.high,
            slot: row.slot,
            hollow: row.smallSample,
            annotation: `${pct(row.rate)}  ${row.successes}/${row.trials}`,
            tooltip: (
              <>
                <strong>{row.arm}</strong> — {pct(row.rate)} ({row.successes} of {row.trials})
                <br />
                95% interval {pct(row.low)}–{pct(row.high)}
                <br />
                {describe(row)}
              </>
            )
          }))}
        />
      }
      table={
        <DataTable
          head={['Arm', 'Rate', 'Passed', '95% interval', 'Acceptance met', 'CI passed', 'Model']}
          rows={rows.map(row => [
            row.arm,
            pct(row.rate),
            `${row.successes}/${row.trials}`,
            `${pct(row.low)}–${pct(row.high)}`,
            pct(row.acceptanceRate),
            pct(row.ciPassRate),
            describe(row)
          ])}
        />
      }
      footer={
        rows.some(row => row.smallSample)
          ? 'A hollow dot rests on fewer than 20 tasks: its interval is wide.'
          : undefined
      }
    />
  )
}

/** Why no difference is called, when the report allows no ranking on these pairs. */
const DESCRIPTIVE_NOTE =
  'Descriptive only: the report allows no ranking here (a grading issue, pending trials, tasks that did not run the same, or fewer than 20 tasks), so no difference is called.'

function VersusCard({
  report,
  rows,
  baseline,
  label
}: {
  report: BenchmarkReport
  rows: ArmRow[]
  baseline: string
  label: string
}) {
  const versus = versusBaseline(report, baseline)
  const slotOf = new Map(rows.map(row => [row.arm, row.slot]))
  const reach = Math.max(
    0.1,
    ...versus.flatMap(row => [Math.abs(row.low ?? row.mean), Math.abs(row.high ?? row.mean)])
  )
  const edge = Math.ceil(reach * 10) / 10
  const ranked = versus.some(row => row.rankingEligible)
  return (
    <ChartCard
      id="versus"
      title={`Against ${baseline}`}
      question={`Each arm's ${label.toLowerCase()} minus ${baseline}'s, task by task, with its interval.`}
      chart={
        versus.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            No other arm shares tasks with {baseline}.
          </p>
        ) : (
          <IntervalChart
            ariaLabel={`Difference from ${baseline}`}
            domain={[-edge, edge]}
            format={value => signedPoints(value)}
            rows={versus.map(row => ({
              key: row.arm,
              label: row.arm,
              value: row.mean,
              low: row.low,
              high: row.high,
              slot: slotOf.get(row.arm) ?? null,
              hollow: !row.distinguishable,
              annotation: `${signedPoints(row.mean)}${row.distinguishable ? ' ✱' : ''}`,
              tooltip: (
                <>
                  <strong>{row.arm}</strong> vs {baseline}: {signedPoints(row.mean)}
                  <br />
                  Only {row.arm} passed {row.armOnly}; only {baseline} passed {row.baselineOnly} (of{' '}
                  {row.tasks} tasks)
                  <br />
                  {!row.rankingEligible
                    ? 'Descriptive only: not eligible for ranking'
                    : row.distinguishable
                      ? 'Distinguishable at 95% (adjusted)'
                      : 'Not distinguishable at 95%'}
                </>
              )
            }))}
          />
        )
      }
      table={
        <DataTable
          head={[
            'Arm',
            'Difference',
            'Interval',
            `Only arm / only ${baseline}`,
            'Adjusted p',
            'Called'
          ]}
          rows={versus.map(row => [
            row.arm,
            signedPoints(row.mean),
            `${signedPoints(row.low)} to ${signedPoints(row.high)}`,
            `${row.armOnly} / ${row.baselineOnly}`,
            row.adjustedP === null ? '—' : row.adjustedP.toFixed(3),
            !row.rankingEligible ? 'descriptive only' : row.distinguishable ? 'yes' : 'no'
          ])}
        />
      }
      footer={
        ranked
          ? '✱ distinguishable from the baseline at 95%, adjusted for the comparisons made. A hollow dot is not, or may not be ranked.'
          : DESCRIPTIVE_NOTE
      }
    />
  )
}

function CostCard({ rows, label }: { rows: ArmRow[]; label: string }) {
  const best = frontier(rows)
  const priced = rows.filter(row => row.costPerSuccess !== null && row.rate !== null)
  return (
    <ChartCard
      id="cost"
      title="Cost against quality"
      question="What each success costs, against how often it succeeds. Up and to the left is better."
      chart={
        priced.length === 0 ? (
          <p className="text-sm text-muted-foreground">No arm reported its cost.</p>
        ) : (
          <ScatterChart
            ariaLabel="Cost per success against pass rate"
            xTitle="cost per success"
            yTitle={label.toLowerCase()}
            formatX={value => `$${value.toFixed(2)}`}
            points={priced.map(row => ({
              key: row.arm,
              label: row.arm,
              x: row.costPerSuccess!,
              y: row.rate!,
              slot: row.slot,
              frontier: best.has(row.arm),
              tooltip: (
                <>
                  <strong>{row.arm}</strong>: {usd(row.costPerSuccess)} per success, {pct(row.rate)}
                  <br />
                  {best.has(row.arm)
                    ? 'On the frontier: nothing beats it on both.'
                    : 'Another arm is cheaper and at least as good.'}
                </>
              )
            }))}
          />
        )
      }
      table={
        <DataTable
          head={['Arm', 'Cost per success', 'Own step per job', label, 'Frontier']}
          rows={rows.map(row => [
            row.arm,
            usd(row.costPerSuccess),
            stepCostText(row),
            pct(row.rate),
            best.has(row.arm) ? 'yes' : ''
          ])}
        />
      }
      footer="The line joins the arms nothing else beats on both cost and quality. Cost per success is the whole job (review included) over its successes."
    />
  )
}

/** The arm's own step cost per job, or how many jobs reported it when not all did. */
function stepCostText(row: ArmRow): string {
  if (row.stepCost !== null) return usd(row.stepCost)
  const coverage = row.stepCostCoverage
  return coverage ? `— (${coverage.costed} of ${coverage.jobs} priced)` : '—'
}

function TimeCard({ rows }: { rows: ArmRow[] }) {
  return (
    <ChartCard
      id="time"
      title="Time per task"
      question="How long a job took: the dot is the median, the bar runs to the slowest 10%."
      chart={
        <RangeChart
          ariaLabel="Job time, median to 90th percentile"
          format={duration}
          unit={60_000}
          rows={rows.map(row => ({
            key: row.arm,
            label: row.arm,
            from: row.p50,
            to: row.p90,
            slot: row.slot,
            annotation: `${duration(row.p50)} · ${duration(row.p90)}`,
            tooltip: (
              <>
                <strong>{row.arm}</strong>: median {duration(row.p50)}, 90th percentile{' '}
                {duration(row.p90)}
              </>
            )
          }))}
        />
      }
      table={
        <DataTable
          head={['Arm', 'Median', '90th percentile', 'Effort']}
          rows={rows.map(row => [row.arm, duration(row.p50), duration(row.p90), row.effort ?? '—'])}
        />
      }
    />
  )
}

function ToolsCard({ rows }: { rows: ArmRow[] }) {
  return (
    <ChartCard
      id="tools"
      title="Tool-use reliability"
      question="The share of tool calls that errored, in the arm's own step."
      chart={
        <BarChart
          ariaLabel="Tool error rate per arm"
          format={value => pct(value, value < 0.1 ? 1 : 0)}
          rows={rows.map(row => ({
            key: row.arm,
            label: row.arm,
            value: row.toolErrorRate,
            slot: row.slot,
            annotation: `${pct(row.toolErrorRate, 1)}  ${row.toolErrors}/${row.toolCalls}`,
            tooltip: (
              <>
                <strong>{row.arm}</strong>: {row.toolErrors} of {row.toolCalls} tool calls errored
              </>
            )
          }))}
        />
      }
      table={
        <DataTable
          head={['Arm', 'Error rate', 'Errors', 'Calls']}
          rows={rows.map(row => [
            row.arm,
            pct(row.toolErrorRate, 1),
            row.toolErrors.toLocaleString(),
            row.toolCalls.toLocaleString()
          ])}
        />
      }
      footer="Lower is better. An error is a call the tool rejected or that failed, not a failing test."
    />
  )
}

function InputSizeCard({ report, label }: { report: BenchmarkReport; label: string }) {
  const matrix = inputSizeMatrix(report)
  if (matrix.columns.length === 0) return null
  return (
    <Card role="region" aria-labelledby="size-heading" data-testid="card-size">
      <CardHeader>
        <h3 id="size-heading" className="text-sm font-semibold">
          Long context
        </h3>
        <p className="text-xs text-muted-foreground">
          {label} by how many input tokens the arm's own step read.
        </p>
      </CardHeader>
      <CardBody>
        <Heatmap
          matrix={matrix}
          columnLabels={matrix.columns.map(column => `${column} tokens`)}
          ariaLabel={`${label} by input size`}
        />
      </CardBody>
    </Card>
  )
}

function TagCard({ report, label }: { report: BenchmarkReport; label: string }) {
  const matrix = tagMatrix(report)
  if (!matrix) return null
  return (
    <Card role="region" aria-labelledby="tags-heading" data-testid="card-tags">
      <CardHeader>
        <h3 id="tags-heading" className="text-sm font-semibold">
          By domain
        </h3>
        <p className="text-xs text-muted-foreground">
          {label} for the tasks with each tag. A task with several tags counts in each.
        </p>
      </CardHeader>
      <CardBody>
        <Heatmap
          matrix={matrix}
          columnLabels={matrix.columns.map((tag, index) => `${tag} (${matrix.tasks[index]})`)}
          ariaLabel={`${label} by tag`}
        />
      </CardBody>
    </Card>
  )
}

function TierCard({ report, label }: { report: BenchmarkReport; label: string }) {
  const view = tierView(report)
  if (!view) return null
  return (
    <Card role="region" aria-labelledby="tier-heading" data-testid="card-tiers">
      <CardHeader>
        <h3 id="tier-heading" className="text-sm font-semibold">
          By difficulty
        </h3>
        <p className="text-xs text-muted-foreground">
          {label} by the tier the software factory assessed each task at, and which arm each tier
          could route to.
        </p>
      </CardHeader>
      <CardBody className="space-y-3">
        <Heatmap
          matrix={view}
          columnLabels={view.columns.map((tier, index) => `${tier} (${view.tasks[index]})`)}
          ariaLabel={`${label} by difficulty tier`}
        />
        <ul className="space-y-1 text-sm" data-testid="tier-recommendations">
          {view.recommendations.map(({ tier, recommendation }) => (
            <li key={tier}>
              <span className="font-medium capitalize">{tier}</span>:{' '}
              {recommendation?.arm ? (
                <>
                  route to <strong>{recommendation.arm}</strong>
                  {recommendation.model ? ` (${recommendation.model})` : ''} —{' '}
                </>
              ) : null}
              <span className="text-muted-foreground">
                {recommendation ? basisText(recommendation) : 'one arm only'}
              </span>
            </li>
          ))}
        </ul>
        {view.recommendations.some(({ recommendation }) => recommendation?.advisory) && (
          <p className="text-xs text-muted-foreground" data-testid="tier-advisory">
            Advisory: nothing routes on these until the reviewer is calibrated against human review
            (<code>nimbus bench calibrate</code>).
          </p>
        )}
      </CardBody>
    </Card>
  )
}

const STATUSES: CellStatus[] = ['pass', 'fail', 'tie', 'error', 'pending', 'excluded']

function TasksCard({ report }: { report: BenchmarkReport }) {
  const rows = taskRows(report)
  const shown = STATUSES.filter(status =>
    rows.some(row => row.cells.some(cell => cell.status === status))
  )
  const partial = rows.some(row => row.cells.some(cell => isPartial(cell)))
  const [compareMode, setCompareMode] = useState(false)
  const [picked, setPicked] = useState<AttemptPick[]>([])
  const [comparison, setComparison] = useState<AttemptComparison | null>(null)
  const [compareError, setCompareError] = useState<string | null>(null)
  const [compareLoading, setCompareLoading] = useState(false)
  let lastTier: string | null | undefined

  const togglePick = (pick: AttemptPick) => {
    setComparison(null)
    setCompareError(null)
    setPicked(current =>
      current.some(p => p.ref === pick.ref)
        ? current.filter(p => p.ref !== pick.ref)
        : [...current, pick].slice(-2)
    )
  }

  const exitCompare = () => {
    setCompareMode(false)
    setPicked([])
    setComparison(null)
    setCompareError(null)
  }

  async function runComparison() {
    if (picked.length !== 2) return
    setCompareLoading(true)
    setCompareError(null)
    try {
      const result = await api.benchmarks.compareAttempts({
        left: { id: picked[0].ref, source: 'updraft_job' },
        right: { id: picked[1].ref, source: 'updraft_job' }
      })
      setComparison(result)
    } catch (error) {
      setCompareError(error instanceof Error ? error.message : 'Comparison failed')
    } finally {
      setCompareLoading(false)
    }
  }

  return (
    <Card role="region" aria-labelledby="tasks-heading" data-testid="card-tasks">
      <CardHeader className="space-y-2">
        <div>
          <h3 id="tasks-heading" className="text-sm font-semibold">
            Task by task
          </h3>
          <p className="text-xs text-muted-foreground">
            Every task and arm. With repeated trials, the cell shows how many passed. Beside each
            task: the commit its jobs started from, or why its arms do not compare.
          </p>
        </div>
        <div className="flex items-center justify-between gap-2">
          <StatusLegend statuses={shown} />
          <Button
            variant={compareMode ? 'primary' : 'secondary'}
            size="sm"
            onClick={() => (compareMode ? exitCompare() : setCompareMode(true))}
            data-testid="tasks-compare-toggle"
          >
            {compareMode ? 'Exit compare' : 'Compare attempts'}
          </Button>
        </div>
        {partial && (
          <p className="text-xs text-muted-foreground">
            * Not every trial of that cell was graded: the count is of the graded ones.
          </p>
        )}
      </CardHeader>
      <CardBody>
        {compareMode && (
          <div className="mb-2 space-y-2" data-testid="tasks-compare-panel">
            <p className="text-xs text-muted-foreground">
              Pick two attempts (case, arm and trial) to compare their evidence side by side.
            </p>
            <div className="flex flex-wrap items-center gap-2">
              {picked.map(pick => (
                <span
                  key={pick.ref}
                  className="rounded border border-border px-2 py-0.5 text-[11px]"
                  data-testid="compare-picked"
                >
                  {pick.label}
                  <button
                    type="button"
                    aria-label={`Remove ${pick.label}`}
                    onClick={() => togglePick(pick)}
                    className="ml-1 text-muted-foreground"
                  >
                    ×
                  </button>
                </span>
              ))}
              {picked.length === 0 && (
                <span className="text-xs text-muted-foreground">None selected</span>
              )}
              <Button
                variant="primary"
                size="sm"
                disabled={picked.length !== 2}
                loading={compareLoading}
                loadingLabel="Comparing…"
                onClick={() => void runComparison()}
                data-testid="tasks-compare-run"
              >
                Compare
              </Button>
            </div>
            {compareError && <Alert variant="error">{compareError}</Alert>}
          </div>
        )}
        {comparison && (
          <div className="mb-2" data-testid="tasks-comparison-result">
            <AttemptCompareView comparison={comparison} onClose={() => setComparison(null)} />
          </div>
        )}
        <div className="max-h-[32rem] overflow-auto">
          <table className="text-xs" aria-label="Results by task and arm">
            <thead className="sticky top-0 bg-surface">
              <tr>
                <th scope="col" className="pr-3 text-left font-normal text-muted-foreground">
                  Task
                </th>
                {report.arms.map(arm => (
                  <th
                    key={arm}
                    scope="col"
                    className="px-1 pb-1 text-center font-normal text-muted-foreground"
                  >
                    {arm}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.flatMap(row => {
                const out: ReactNode[] = []
                if (row.tier !== lastTier && rows.some(r => r.tier)) {
                  lastTier = row.tier
                  out.push(
                    <tr key={`tier-${row.tier ?? 'none'}`}>
                      <th
                        colSpan={report.arms.length + 1}
                        scope="colgroup"
                        className="pt-2 text-left text-[11px] font-semibold uppercase tracking-wide text-muted-foreground"
                      >
                        {row.tier ?? 'No tier'}
                      </th>
                    </tr>
                  )
                }
                out.push(
                  <tr key={row.taskId}>
                    <th scope="row" className="whitespace-nowrap pr-3 text-left font-normal">
                      {row.taskId}
                      <TaskRan taskId={row.taskId} ran={row.ran} />
                    </th>
                    {row.cells.map(cell => {
                      const picks = compareMode
                        ? cellAttemptPicks(report, row.taskId, cell.arm)
                        : []
                      return (
                        <td key={cell.arm} className="px-1 py-0.5 text-center">
                          <span title={`${row.taskId} · ${cell.arm}: ${cellTitle(cell)}`}>
                            <StatusSwatch
                              status={cell.status}
                              label={cell.label}
                              partial={isPartial(cell)}
                            />
                            <span className="sr-only">{cellTitle(cell)}</span>
                          </span>
                          {compareMode &&
                            (picks.length === 0 ? (
                              <div className="mt-1 text-[10px] text-muted-foreground">
                                no job id
                              </div>
                            ) : (
                              <div className="mt-1 flex flex-col items-center gap-0.5">
                                {picks.map(pick => {
                                  const selected = picked.some(p => p.ref === pick.ref)
                                  return (
                                    <button
                                      key={pick.ref}
                                      type="button"
                                      onClick={() => togglePick(pick)}
                                      aria-pressed={selected}
                                      data-testid={`compare-pick-${pick.ref}`}
                                      title={pick.label}
                                      className={`rounded border px-1 text-[10px] ${
                                        selected
                                          ? 'border-primary bg-primary/10 font-semibold'
                                          : 'border-border text-muted-foreground'
                                      }`}
                                    >
                                      {pick.short}
                                    </button>
                                  )
                                })}
                              </div>
                            ))}
                        </td>
                      )
                    })}
                  </tr>
                )
                return out
              })}
            </tbody>
          </table>
        </div>
      </CardBody>
    </Card>
  )
}

function isPartial(cell: CellView): boolean {
  return cell.total > 1 && cell.graded < cell.total && cell.status !== 'pending'
}

/** One comparably selectable attempt: a job ref and how it is labelled. */
interface AttemptPick {
  ref: string
  /** Full label: task, arm and trial. */
  label: string
  /** Short label shown on the cell button. */
  short: string
}

/**
 * The attempts a task/arm cell offers for comparison (#122): one per trial,
 * keyed by the job `id` (`{stack}#{jobId}`, what `GET /agent-jobs/{id}`
 * serves). A cell whose trials report no id offers nothing.
 */
function cellAttemptPicks(
  report: BenchmarkReport,
  taskId: string,
  arm: string
): AttemptPick[] {
  const cell = report.tasks.find(t => t.task_id === taskId)?.results[arm]
  if (!cell) return []
  const trials = cell.trials && cell.trials.length > 0 ? cell.trials : [cell]
  return trials.flatMap((trial, index) => {
    const ref = trial.id
    if (!ref) return []
    const trialLabel = trials.length > 1 ? `trial ${trial.trial ?? index + 1}` : 'job'
    return [
      {
        ref,
        label: `${taskId} · ${arm} · ${trialLabel} (${trial.outcome})`,
        short: trials.length > 1 ? `t${trial.trial ?? index + 1}` : trial.outcome
      }
    ]
  })
}

const RAN_TONES = {
  muted: 'text-muted-foreground',
  warning: 'text-warning-600',
  error: 'text-error-600'
} as const

/** What a task's jobs ran with (`ran`), beside its id: comparable, or why not. */
function TaskRan({ taskId, ran }: { taskId: string; ran: BenchmarkTaskRan | null }) {
  const label = ranLabel(ran)
  if (!label) return null
  return (
    <span
      className={`ml-2 font-mono text-[10px] ${RAN_TONES[label.tone]}`}
      title={label.title}
      data-testid={`task-ran-${taskId}`}
    >
      {label.text}
      <span className="sr-only"> ({label.title})</span>
    </span>
  )
}

function cellTitle(cell: CellView): string {
  const names: Record<CellStatus, string> = {
    pass: 'passed',
    fail: 'failed',
    tie: 'trials tied',
    error: 'not graded',
    pending: 'pending',
    excluded: 'excluded',
    missing: 'no job'
  }
  const name =
    cell.status === 'excluded' && cell.reason && EXCLUDED_REASONS[cell.reason]
      ? `excluded: ${EXCLUDED_REASONS[cell.reason]}`
      : names[cell.status]
  if (cell.total <= 1) return name
  const counted = cell.label ? `, ${cell.label} passed` : ''
  return `${name}${counted} (${cell.graded} of ${cell.total} trials graded)`
}
