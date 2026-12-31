/**
 * Every arm across a canonical set's benchmarks (`#/bench-arms/<set>`).
 *
 * The rule of the page: no number stands without what it rests on. Each chart says how many
 * cells it covers, how many submitted nothing and what became of them; an arm whose cost was
 * never reported is named beside the cost chart, not drawn at zero or left out quietly; and
 * an arm that may not be ranked is marked wherever it is drawn.
 */

import { useEffect, useState, type FormEvent, type ReactNode } from 'react'
import {
  Alert,
  Button,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ErrorState,
  Input,
  Select,
  SkeletonLoader,
  StatTile
} from '@readysetcloud/ui'
import type {
  ArmComparison,
  ArmSummary,
  AttributedCell,
  BenchGroupings,
  BenchTagField,
  ComparedArm,
  ComparedTask,
  TaggedValue
} from '../../api'
import { useArmComparisonStore, useBenchmarkStore } from '../../stores'
import {
  STATE_LABELS,
  coverageNote,
  familySlot,
  ineligibleText,
  meansText,
  reasonsText,
  shortNote,
  shownPairs
} from './armComparisonView'
import { duration, pct, signedPoints, usd } from './benchmarkView'
import CellsDrilldown from './CellsDrilldown'
import { ChartCard, DataTable } from './cards'
import {
  BarChart,
  GroupedBarChart,
  GroupedBarLegend,
  IntervalChart,
  ScatterChart,
  type GroupedBarRow
} from './charts'

export default function ArmComparisonPage({
  setId,
  onSelectSet
}: {
  setId: string | null
  onSelectSet: (setId: string) => void
}) {
  const groupings = useArmComparisonStore(state => state.groupings)
  const groupingsError = useArmComparisonStore(state => state.groupingsError)
  const loadGroupings = useArmComparisonStore(state => state.loadGroupings)
  const open = useArmComparisonStore(state => state.open)
  const comparison = useArmComparisonStore(state => state.comparison)
  const error = useArmComparisonStore(state => state.error)
  const saveError = useArmComparisonStore(state => state.saveError)
  const [creating, setCreating] = useState(false)

  useEffect(() => {
    void loadGroupings()
  }, [loadGroupings])
  const current = setId ?? groupings?.sets[0]?.set_id ?? null
  useEffect(() => {
    if (current) void open(current)
  }, [current, open])

  if (groupingsError) {
    return (
      <ErrorState
        heading="Benchmark groupings could not be loaded"
        message={groupingsError.message}
        action={{ label: 'Try again', onClick: () => void loadGroupings() }}
      />
    )
  }
  if (!groupings) return <SkeletonLoader count={4} />

  return (
    <div className="bench-viz space-y-4" data-testid="arm-comparison-page">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <a className="text-xs underline" href="#/benchmarks">
            All benchmarks
          </a>
          <h2 className="text-lg font-semibold">Every arm, across benchmarks</h2>
        </div>
        <div className="flex flex-wrap items-end gap-2">
          {groupings.sets.length > 0 && (
            <Select
              label="Canonical set"
              value={current ?? ''}
              onChange={event => onSelectSet(event.target.value)}
              data-testid="arm-set-select"
            >
              {groupings.sets.map(each => (
                <option key={each.set_id} value={each.set_id}>
                  {each.label ?? each.set_id}
                </option>
              ))}
            </Select>
          )}
          <Button variant="secondary" onClick={() => setCreating(!creating)}>
            {creating ? 'Cancel' : 'New set'}
          </Button>
        </div>
      </div>
      {saveError && (
        <Alert variant="error" data-testid="arm-save-error">
          {saveError.message}
        </Alert>
      )}
      {creating && (
        <NewSetForm
          taken={groupings.sets.map(each => each.set_id)}
          onCreated={id => {
            setCreating(false)
            onSelectSet(id)
          }}
        />
      )}
      {!current && !creating && (
        <EmptyState
          title="No canonical set yet"
          description="A set names the benchmarks that are one result. Create one here, or with the save_bench_set MCP tool."
        />
      )}
      {error && (
        <ErrorState
          heading="This set could not be compared"
          message={error.message}
          action={{ label: 'Try again', onClick: () => void open(current!) }}
        />
      )}
      {current && !comparison && !error && <SkeletonLoader count={4} />}
      {comparison && !error && <Comparison comparison={comparison} groupings={groupings} />}
    </div>
  )
}

function Comparison({
  comparison,
  groupings
}: {
  comparison: ArmComparison
  groupings: BenchGroupings
}) {
  return (
    <>
      <Totals comparison={comparison} />
      {comparison.warnings.length > 0 && (
        <Alert variant="info" data-testid="arm-warnings">
          <ul className="list-disc space-y-1 pl-4">
            {comparison.warnings.map(warning => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </Alert>
      )}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <ScoresCard comparison={comparison} />
        <CostCard comparison={comparison} />
      </div>
      <CellsCard comparison={comparison} />
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <WinsCard comparison={comparison} />
        <PairsCard comparison={comparison} />
      </div>
      <SlicesCard field="tier" title="By difficulty tier" comparison={comparison} />
      <SlicesCard field="repo" title="By repository" comparison={comparison} />
      <SlicesCard field="issue_type" title="By issue type" comparison={comparison} />
      <CellsDrilldown comparison={comparison} issueTypes={groupings.issue_types} />
      <TasksCard comparison={comparison} groupings={groupings} />
    </>
  )
}

function Totals({ comparison }: { comparison: ArmComparison }) {
  const { totals, merges, duplicates, set } = comparison
  return (
    <section className="space-y-2" data-testid="arm-totals">
      <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
        <StatTile label="Issues" value={totals.tasks} />
        <StatTile label="Cells counted" value={totals.cells} />
        <StatTile
          label="Full pass / partial / no submission"
          value={`${totals.outcomes.full_pass} / ${totals.outcomes.partial} / ${totals.outcomes.no_submission}`}
        />
        <StatTile label="Merged / all failed" value={`${merges.merged} / ${merges.all_failed}`} />
      </div>
      <p className="text-xs text-muted-foreground">
        {comparison.benchmark_ids.length} benchmarks. {duplicates.superseded_cells} duplicate cells
        superseded and not counted.
        {set && set.excluded.length > 0 && (
          <> Left out: {set.excluded.map(e => `${e.benchmark_id} (${e.reason})`).join(', ')}.</>
        )}
      </p>
    </section>
  )
}

/** An arm's name, marked when it may not be ranked. */
function armName(arm: ComparedArm): string {
  return arm.ranking_eligible ? arm.label : `${arm.label} †`
}

function UnrankedNote({ arms }: { arms: ComparedArm[] }) {
  const barred = arms.filter(arm => !arm.ranking_eligible)
  if (barred.length === 0) return null
  return (
    <span className="block">
      † Not eligible for ranking.{' '}
      {barred.map(arm => `${arm.label}: ${ineligibleText(arm.ineligible_reasons)}`).join('. ')}.
    </span>
  )
}

function barRow(
  key: string,
  label: string,
  slot: number | null,
  summary: ArmSummary
): GroupedBarRow {
  return {
    key,
    label,
    slot,
    first: summary.submitted_mean.value,
    second: summary.reliability_adjusted.value,
    annotation: meansText(summary),
    note: shortNote(summary),
    tooltip: <SummaryTip label={label} summary={summary} />
  }
}

function SummaryTip({ label, summary }: { label: string; summary: ArmSummary }): ReactNode {
  return (
    <>
      <strong>{label}</strong>
      <br />
      Submitted: {pct(summary.submitted_mean.value, 1)} (n={summary.submitted_mean.n})
      <br />
      Reliability-adjusted: {pct(summary.reliability_adjusted.value, 1)} (n=
      {summary.reliability_adjusted.n}, {summary.reliability_adjusted.zero_filled} counted as 0)
      <br />
      {coverageNote(summary)}
    </>
  )
}

const BARS = {
  first: 'Submitted: mean score of graded submissions',
  second: 'Reliability-adjusted: every cell with no submission counts 0'
}

function ScoresCard({ comparison }: { comparison: ArmComparison }) {
  const { arms } = comparison
  return (
    <ChartCard
      id="arm-scores"
      title="Score when it submitted, and score overall"
      question="The share of an issue's hidden tests passed, averaged over cells."
      chart={
        <>
          <GroupedBarLegend {...BARS} />
          <GroupedBarChart
            ariaLabel="Submitted and reliability-adjusted mean score per arm"
            rows={arms.map(arm => barRow(arm.id, armName(arm), familySlot(arm.family), arm))}
          />
        </>
      }
      table={
        <DataTable
          head={[
            'Arm',
            'Submitted',
            'n',
            'Reliability-adjusted',
            'n',
            'Attributable only',
            'n',
            'Full passes',
            'Median time'
          ]}
          rows={arms.map(arm => [
            armName(arm),
            pct(arm.submitted_mean.value, 1),
            arm.submitted_mean.n,
            pct(arm.reliability_adjusted.value, 1),
            arm.reliability_adjusted.n,
            pct(arm.attributable_adjusted.value, 1),
            arm.attributable_adjusted.n,
            `${arm.full_pass.passes} (${pct(arm.full_pass.value)})`,
            `${duration(arm.duration.median_ms)} (${arm.duration.reported} of ${arm.duration.jobs})`
          ])}
        />
      }
      footer={
        <>
          Tiers differ: an arm ran only the issues of its own tier, so compare arms of one tier, or
          see the pairs below.
          <UnrankedNote arms={arms} />
        </>
      }
    />
  )
}

function priced(arm: ArmSummary): string {
  return `${arm.cost.reported} of ${arm.cost.jobs} jobs priced`
}

function CostCard({ comparison }: { comparison: ArmComparison }) {
  const { arms } = comparison
  const drawn = arms.filter(
    arm => arm.cost.mean_usd !== null && arm.reliability_adjusted.value !== null
  )
  const missing = arms.filter(arm => !drawn.includes(arm))
  const costs = drawn.map(arm => arm.cost.mean_usd!)
  // One arm many times dearer than another would press the rest into a corner.
  const logX = Math.min(...costs) > 0 && Math.max(...costs) / Math.min(...costs) > 20
  return (
    <ChartCard
      id="arm-cost"
      title="Cost against score"
      question="Mean reported cost of a job, against the reliability-adjusted score. Up and to the left is better."
      chart={
        drawn.length === 0 ? (
          <p className="text-sm text-muted-foreground">No arm reported its cost.</p>
        ) : (
          <ScatterChart
            ariaLabel="Mean cost per job against reliability-adjusted score"
            logX={logX}
            xTitle={`mean cost per priced job${logX ? ' (log scale)' : ''}`}
            yTitle="reliability-adjusted score"
            formatX={value => `$${value.toFixed(2)}`}
            points={drawn.map(arm => ({
              key: arm.id,
              label:
                arm.cost.reported < arm.cost.jobs
                  ? `${armName(arm)} (${pct(arm.cost.coverage)} priced)`
                  : armName(arm),
              x: arm.cost.mean_usd!,
              y: arm.reliability_adjusted.value!,
              slot: familySlot(arm.family),
              frontier: false,
              tooltip: (
                <>
                  <strong>{arm.label}</strong>: {usd(arm.cost.mean_usd)} a job, {priced(arm)}
                  <br />
                  Score {pct(arm.reliability_adjusted.value, 1)} (n={arm.reliability_adjusted.n})
                  <br />
                  {coverageNote(arm)}
                </>
              )
            }))}
          />
        )
      }
      table={
        <DataTable
          head={['Arm', 'Mean cost', 'Total reported', 'Coverage', 'Score', 'n']}
          rows={arms.map(arm => [
            armName(arm),
            usd(arm.cost.mean_usd),
            usd(arm.cost.total_usd),
            priced(arm),
            pct(arm.reliability_adjusted.value, 1),
            arm.reliability_adjusted.n
          ])}
        />
      }
      footer={
        <>
          {drawn.map(arm => `${arm.label}: ${priced(arm)}, n=${arm.cells}`).join(' · ')}
          {missing.length > 0 && (
            <strong className="block font-semibold" data-testid="arm-cost-missing">
              Not drawn, no cost or score reported:{' '}
              {missing.map(arm => `${arm.label} (${priced(arm)})`).join(', ')}.
            </strong>
          )}
          <span className="block">
            Cells that never ran cost nothing and score 0. Superseded jobs&apos; cost is not
            counted.
          </span>
        </>
      }
    />
  )
}

function CellsCard({ comparison }: { comparison: ArmComparison }) {
  return (
    <Card role="region" aria-labelledby="arm-cells-heading" data-testid="card-arm-cells">
      <CardHeader>
        <h3 id="arm-cells-heading" className="text-sm font-semibold">
          Where every cell went
        </h3>
        <p className="text-xs text-muted-foreground">
          Each arm&apos;s cells by how they ended, and why those with no submission have none.
        </p>
      </CardHeader>
      <CardBody>
        <DataTable
          head={[
            'Arm',
            'Cells',
            'Submitted',
            'Failed',
            'Not run',
            'Infrastructure',
            'Unresolved',
            'Pending',
            'Why'
          ]}
          rows={[...comparison.arms, { ...comparison.totals, id: 'all', label: 'All arms' }].map(
            row => [
              row.label,
              row.cells,
              row.states.submitted,
              row.states.failed,
              row.states.not_run,
              row.states.not_attributable,
              row.states.unresolved,
              row.states.pending,
              <span key="why" className="block min-w-64">
                {reasonsText(row)}
              </span>
            ]
          )}
        />
        <AttributionNotes comparison={comparison} />
      </CardBody>
    </Card>
  )
}

/** The cells that are not what their job reported, each named with why. */
function AttributionNotes({ comparison }: { comparison: ArmComparison }) {
  const { by_grade: byGrade, manual, not_applied: left } = comparison.attribution
  const labels = new Map(comparison.arms.map(arm => [arm.id, arm.label]))
  const name = (cell: AttributedCell) =>
    `${cell.task_id} ${labels.get(cell.arm) ?? cell.arm} trial ${cell.trial}`
  if (byGrade.length + manual.length + left.length === 0) return null
  return (
    <div className="mt-2 space-y-1 text-xs text-muted-foreground" data-testid="arm-attribution">
      {byGrade.length > 0 && (
        <p>
          ‡ {byGrade.length} counted as submitted on their grade. The agent had published its work
          when the job ended without a review:{' '}
          {byGrade.map(cell => `${name(cell)} (${cell.job_outcomes.join(', ')})`).join('; ')}.
        </p>
      )}
      {manual.map(cell => (
        <p key={name(cell)}>
          ✎ {name(cell)}: {STATE_LABELS[cell.from]} → {STATE_LABELS[cell.to]}, by{' '}
          {cell.by ?? 'unknown'} on {cell.at.slice(0, 10)}. {cell.reason}
        </p>
      ))}
      {left.map(cell => (
        <p key={name(cell)}>
          {name(cell)}: a reclassification on record is not applied, because {cell.why}.
        </p>
      ))}
    </div>
  )
}

function WinsCard({ comparison }: { comparison: ArmComparison }) {
  const { arms, families, merges } = comparison
  return (
    <ChartCard
      id="arm-wins"
      title="Merge wins"
      question="Issues whose merged pull request was this arm's, as recorded after grading."
      chart={
        <BarChart
          ariaLabel="Merge wins per arm"
          format={value => (Number.isInteger(value) ? String(value) : '')}
          rows={arms.map(arm => ({
            key: arm.id,
            label: armName(arm),
            value: arm.merge_wins,
            slot: familySlot(arm.family),
            annotation: `${arm.merge_wins} of ${arm.tasks}`,
            tooltip: (
              <>
                <strong>{arm.label}</strong> won {arm.merge_wins} of the {arm.tasks} issues it ran
                <br />
                {coverageNote(arm)}
              </>
            )
          }))}
        />
      }
      table={
        <DataTable
          head={['Arm', 'Wins', 'Issues it ran']}
          rows={arms.map(arm => [armName(arm), arm.merge_wins, arm.tasks])}
        />
      }
      footer={
        <span data-testid="arm-wins-totals">
          {families.map(family => `${family.label} ${family.merge_wins}`).join(' · ')}. Of{' '}
          {merges.tasks} issues, {merges.merged} merged, {merges.all_failed} all failed,{' '}
          {merges.undecided.length} undecided
          {merges.unattributed.length > 0 &&
            `, and ${merges.unattributed.length} merged with no known arm`}
          . An arm in every tier had more issues to win.
          <UnrankedNote arms={arms} />
        </span>
      }
    />
  )
}

function SlicesCard({
  field,
  title,
  comparison
}: {
  field: BenchTagField
  title: string
  comparison: ArmComparison
}) {
  const slices = comparison.slices[field]
  const families = comparison.families
  const inferred = comparison.tasks.filter(task => task[field].source === 'inferred').length
  const untagged = comparison.tasks.filter(task => task[field].value === null).length
  return (
    <ChartCard
      id={`arm-by-${field}`}
      title={title}
      question="Each family's score within one kind of issue, all on the same scale."
      chart={
        <>
          <GroupedBarLegend {...BARS} />
          <div className="grid grid-cols-1 gap-x-6 gap-y-4 md:grid-cols-2 xl:grid-cols-3">
            {slices.map(slice => (
              <figure key={slice.key} data-testid={`slice-${field}-${slice.key}`}>
                <figcaption className="text-xs">
                  <strong>{slice.label}</strong>{' '}
                  <span className="text-muted-foreground">
                    {slice.tasks} issues · {slice.cells} cells
                  </span>
                </figcaption>
                <GroupedBarChart
                  ariaLabel={`${title}, ${slice.label}: score per family`}
                  rows={families
                    .filter(family => slice.families[family.id])
                    .map(family =>
                      barRow(
                        family.id,
                        family.ranking_eligible ? family.label : `${family.label} †`,
                        familySlot(family.id),
                        slice.families[family.id]
                      )
                    )}
                />
              </figure>
            ))}
          </div>
        </>
      }
      table={
        <DataTable
          head={['', 'Family', 'Submitted', 'Reliability-adjusted', 'Cells', 'Wins', 'Priced']}
          rows={slices.flatMap(slice =>
            families
              .filter(family => slice.families[family.id])
              .map(family => {
                const summary = slice.families[family.id]
                return [
                  slice.label,
                  family.label,
                  `${pct(summary.submitted_mean.value, 1)} (n=${summary.submitted_mean.n})`,
                  `${pct(summary.reliability_adjusted.value, 1)} (n=${summary.reliability_adjusted.n})`,
                  coverageNote(summary),
                  summary.merge_wins,
                  priced(summary)
                ]
              })
          )}
        />
      }
      footer={
        <>
          {inferred > 0 && `${inferred} issues' values are inferred from their benchmark. `}
          {untagged > 0 && `${untagged} issues are untagged. `}
          Tags are edited in the issue table below.
          <UnrankedNote arms={comparison.arms} />
        </>
      }
    />
  )
}

function PairsCard({ comparison }: { comparison: ArmComparison }) {
  const rows = shownPairs(comparison).map(({ pair, label }) => ({
    pair,
    label: pair.ranking_eligible ? label : `${label} †`,
    metric: pair.metrics.reliability_adjusted
  }))
  const reach = Math.max(
    0.1,
    ...rows.flatMap(({ metric }) => [
      Math.abs(metric.mean_difference ?? 0),
      ...(metric.interval ?? []).map(Math.abs)
    ])
  )
  const edge = Math.min(1, Math.ceil(reach * 10) / 10)
  return (
    <ChartCard
      id="arm-pairs"
      title="Issue by issue"
      question="The first arm's reliability-adjusted score minus the second's on the same issues, with a bootstrap 95% interval."
      chart={
        rows.length === 0 ? (
          <p className="text-sm text-muted-foreground">No two arms share an issue.</p>
        ) : (
          <IntervalChart
            ariaLabel="Paired issue-level score differences"
            domain={[-edge, edge]}
            format={value => signedPoints(value)}
            rows={rows.map(({ pair, label, metric }) => ({
              key: `${pair.a}-${pair.b}`,
              label,
              value: metric.mean_difference,
              low: metric.interval?.[0] ?? null,
              high: metric.interval?.[1] ?? null,
              slot: null,
              hollow: !pair.ranking_eligible || metric.small_sample,
              annotation: `${signedPoints(metric.mean_difference)} n=${metric.tasks}`,
              tooltip: (
                <>
                  <strong>{label}</strong>: {signedPoints(metric.mean_difference)}
                  <br />
                  First better on {metric.a_better}, second on {metric.b_better}, tied on{' '}
                  {metric.tied}
                  <br />
                  {metric.left_out} of {pair.shared_tasks} shared issues left out
                </>
              )
            }))}
          />
        )
      }
      table={
        <DataTable
          head={[
            'Pair',
            'Difference',
            '95% interval',
            'Issues',
            'Left out',
            'First / second / tied'
          ]}
          rows={rows.map(({ pair, label, metric }) => [
            label,
            signedPoints(metric.mean_difference),
            metric.interval
              ? `${signedPoints(metric.interval[0])} to ${signedPoints(metric.interval[1])}`
              : '—',
            metric.tasks,
            `${metric.left_out} of ${pair.shared_tasks}`,
            `${metric.a_better} / ${metric.b_better} / ${metric.tied}`
          ])}
        />
      }
      footer={
        <>
          n is issues. A hollow dot rests on under 20 issues or on an arm that may not be ranked.
          Intervals are not adjusted for the number of pairs. A cell with no submission counts 0.
          <UnrankedNote arms={comparison.arms} />
        </>
      }
    />
  )
}

function TasksCard({
  comparison,
  groupings
}: {
  comparison: ArmComparison
  groupings: BenchGroupings
}) {
  const labels = new Map(comparison.arms.map(arm => [arm.id, arm.label]))
  return (
    <Card role="region" aria-labelledby="arm-tasks-heading" data-testid="card-arm-tasks">
      <CardHeader>
        <h3 id="arm-tasks-heading" className="text-sm font-semibold">
          Issues and their tags
        </h3>
        <p className="text-xs text-muted-foreground">
          A correction here is kept: a later backfill never replaces it. ~ marks a value inferred
          from the benchmark.
        </p>
      </CardHeader>
      <CardBody>
        <DataTable
          head={['Issue', 'Repository', 'Tier', 'Type', 'Winner', 'Pairs']}
          rows={comparison.tasks.map(task => [
            task.task_id,
            <RepoTag key="repo" task={task} />,
            <TagSelect
              key="tier"
              task={task}
              field="tier"
              options={groupings.tiers.map(tier => [tier, tier])}
            />,
            <TagSelect
              key="type"
              task={task}
              field="issue_type"
              options={Object.entries(groupings.issue_types)}
            />,
            task.winner ? (labels.get(task.winner) ?? task.winner) : '—',
            task.comparable ? 'yes' : 'left out'
          ])}
        />
      </CardBody>
    </Card>
  )
}

function mark(tag: TaggedValue): string {
  return tag.source === 'inferred' ? '~' : ''
}

function RepoTag({ task }: { task: ComparedTask }) {
  const tag = useArmComparisonStore(state => state.tag)
  const saving = useArmComparisonStore(state => state.saving)
  const [value, setValue] = useState<string | null>(null)
  const shown = value ?? task.repo.value ?? ''
  function save() {
    const next = value?.trim()
    setValue(null)
    if (next && next !== task.repo.value) void tag({ task_id: task.task_id, repo: next })
  }
  return (
    <span className="inline-flex items-center gap-1">
      {mark(task.repo)}
      <input
        aria-label={`${task.task_id} repository`}
        className="w-56 rounded border border-border bg-surface px-1 py-0.5 text-xs"
        value={shown}
        disabled={saving}
        onChange={event => setValue(event.target.value)}
        onBlur={save}
        onKeyDown={event => {
          if (event.key === 'Enter') event.currentTarget.blur()
        }}
      />
    </span>
  )
}

function TagSelect({
  task,
  field,
  options
}: {
  task: ComparedTask
  field: 'tier' | 'issue_type'
  options: [string, string][]
}) {
  const tag = useArmComparisonStore(state => state.tag)
  const saving = useArmComparisonStore(state => state.saving)
  const current = task[field]
  return (
    <span className="inline-flex items-center gap-1">
      {mark(current)}
      <select
        aria-label={`${task.task_id} ${field === 'tier' ? 'tier' : 'type'}`}
        className="rounded border border-border bg-surface px-1 py-0.5 text-xs"
        value={current.value ?? ''}
        disabled={saving}
        onChange={event =>
          void tag(
            event.target.value
              ? { task_id: task.task_id, [field]: event.target.value }
              : { task_id: task.task_id, clear: [field] }
          )
        }
      >
        <option value="">untagged</option>
        {options.map(([value, label]) => (
          <option key={value} value={value}>
            {label}
          </option>
        ))}
      </select>
    </span>
  )
}

type Place = 'in' | 'out' | 'pilot'

function NewSetForm({ taken, onCreated }: { taken: string[]; onCreated: (setId: string) => void }) {
  const benchmarks = useBenchmarkStore(state => state.benchmarks)
  const loaded = useBenchmarkStore(state => state.benchmarksLoaded)
  const loadBenchmarks = useBenchmarkStore(state => state.loadBenchmarks)
  const createSet = useArmComparisonStore(state => state.createSet)
  const saving = useArmComparisonStore(state => state.saving)
  const [id, setId] = useState('')
  const [places, setPlaces] = useState<Record<string, Place>>({})
  useEffect(() => {
    if (!loaded) void loadBenchmarks()
  }, [loaded, loadBenchmarks])
  const chosen = (place: Place) =>
    benchmarks.map(b => b.benchmark_id).filter(name => places[name] === place)
  // Saving an id again would replace that set, and with it what it says supersedes what.
  const exists = taken.includes(id.trim())

  async function submit(event: FormEvent) {
    event.preventDefault()
    const saved = await createSet({
      set_id: id.trim(),
      benchmark_ids: chosen('in'),
      excluded: chosen('pilot').map(name => ({ benchmark_id: name, reason: 'pilot' }))
    })
    if (saved) onCreated(id.trim())
  }

  return (
    <Card>
      <CardBody>
        <form
          className="space-y-3"
          onSubmit={event => void submit(event)}
          data-testid="new-set-form"
        >
          <Input
            label="Set id"
            value={id}
            onChange={event => setId(event.target.value)}
            data-testid="new-set-id"
          />
          {exists && <Alert variant="error">A set with that id exists. Choose another id.</Alert>}
          <p className="text-xs text-muted-foreground">
            When two benchmarks have the same issue and arm, the one created last counts. To declare
            it instead, save the set with the save_bench_set MCP tool.
          </p>
          <ul className="max-h-64 space-y-1 overflow-y-auto text-sm">
            {benchmarks.map(({ benchmark_id: name }) => (
              <li key={name} className="flex items-center gap-2">
                <select
                  aria-label={name}
                  className="rounded border border-border bg-surface px-1 py-0.5 text-xs"
                  value={places[name] ?? 'out'}
                  onChange={event => setPlaces({ ...places, [name]: event.target.value as Place })}
                >
                  <option value="out">not listed</option>
                  <option value="in">counts</option>
                  <option value="pilot">pilot, left out</option>
                </select>
                {name}
              </li>
            ))}
          </ul>
          <Button
            type="submit"
            disabled={saving || exists || !id.trim() || chosen('in').length === 0}
            data-testid="new-set-save"
          >
            Create set
          </Button>
        </form>
      </CardBody>
    </Card>
  )
}
