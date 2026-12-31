/**
 * Every issue with each arm's trials: the cells behind every number on the page.
 *
 * An issue opens to its cells, with what each scored or why it scored nothing, its pull
 * request and its job. A filter hides issues, never cells of one that is shown, and says how
 * many it left.
 */

import { Fragment, useState } from 'react'
import { Card, CardBody, CardHeader, Input, Select } from '@readysetcloud/ui'
import type { ArmComparison, ComparedCell, ComparedTask } from '../../api'
import { cellExplained, cellText, familySlot } from './armComparisonView'
import { duration, pct, usd } from './benchmarkView'
import { DataTable } from './cards'
import { familyColor } from './charts'

type Show = 'all' | 'missing' | 'full' | 'none_full'

const SHOWS: Record<Show, string> = {
  all: 'Every issue',
  missing: 'With a cell that submitted nothing',
  full: 'With a full pass',
  none_full: 'With no full pass'
}

function shown(show: Show, cells: ComparedCell[]): boolean {
  if (show === 'missing') return cells.some(cell => cell.state !== 'submitted')
  if (show === 'full') return cells.some(cell => cell.full_pass)
  if (show === 'none_full') return !cells.some(cell => cell.full_pass)
  return true
}

export default function CellsDrilldown({
  comparison,
  issueTypes
}: {
  comparison: ArmComparison
  issueTypes: Record<string, string>
}) {
  const [show, setShow] = useState<Show>('all')
  const [search, setSearch] = useState('')
  const [open, setOpen] = useState<string | null>(null)
  const { families, tasks, arms } = comparison
  const labels = new Map(arms.map(arm => [arm.id, arm.label]))
  const cellsOf = new Map<string, ComparedCell[]>(tasks.map(task => [task.task_id, []]))
  for (const cell of comparison.cells) cellsOf.get(cell.task_id)?.push(cell)
  const text = search.trim().toLowerCase()
  const rows = tasks.filter(
    task =>
      shown(show, cellsOf.get(task.task_id)!) &&
      [task.task_id, task.tier.value, task.issue_type.value, task.repo.value]
        .join(' ')
        .toLowerCase()
        .includes(text)
  )
  const cellCount = rows.reduce((sum, task) => sum + cellsOf.get(task.task_id)!.length, 0)

  return (
    <Card role="region" aria-labelledby="arm-drill-heading" data-testid="card-arm-drill">
      <CardHeader className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h3 id="arm-drill-heading" className="text-sm font-semibold">
            Every cell, by issue and arm
          </h3>
          <p className="text-xs text-muted-foreground">
            Hidden tests passed in each trial. Open an issue for why a cell has no score, its pull
            request and its job.
          </p>
        </div>
        <div className="flex flex-wrap items-end gap-2">
          <Input
            label="Find an issue"
            value={search}
            onChange={event => setSearch(event.target.value)}
          />
          <Select label="Show" value={show} onChange={event => setShow(event.target.value as Show)}>
            {Object.entries(SHOWS).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </Select>
        </div>
      </CardHeader>
      <CardBody className="space-y-2">
        <p className="text-xs text-muted-foreground" data-testid="arm-drill-count">
          {rows.length} of {tasks.length} issues, {cellCount} of {comparison.cells.length} cells.
        </p>
        <div className="max-h-[44rem] overflow-auto">
          <table
            className="w-full min-w-[44rem] text-sm"
            style={{ fontVariantNumeric: 'tabular-nums' }}
          >
            <thead className="sticky top-0 z-[1] bg-surface">
              <tr className="border-b border-border text-left text-xs text-muted-foreground">
                <th scope="col" className="py-1 pr-3 font-normal">
                  Issue
                </th>
                {families.map(family => (
                  <th key={family.id} scope="col" className="py-1 pr-3 font-normal">
                    <span
                      aria-hidden
                      className="mr-1.5 inline-block h-2.5 w-2.5 rounded-sm"
                      style={{ background: familyColor(familySlot(family.id)) }}
                    />
                    {family.label}
                    {!family.ranking_eligible && ' †'}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map(task => (
                <Fragment key={task.task_id}>
                  <IssueRow
                    task={task}
                    type={issueTypes[task.issue_type.value ?? ''] ?? 'untagged'}
                    families={families.map(family => family.id)}
                    cells={cellsOf.get(task.task_id)!}
                    labels={labels}
                    open={open === task.task_id}
                    onToggle={() => setOpen(open === task.task_id ? null : task.task_id)}
                  />
                  {open === task.task_id && (
                    <tr className="border-b border-border">
                      <td colSpan={families.length + 1} className="py-2 pl-4">
                        <div className="min-w-[60rem]">
                          <CellTable cells={cellsOf.get(task.task_id)!} labels={labels} />
                        </div>
                      </td>
                    </tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
        <p className="text-xs text-muted-foreground">
          ✓ every test passed. ✕ no submission, which counts 0 in the reliability-adjusted score and
          is not in the submitted one. ★ its pull request was merged. ‡ counted on its grade though
          its job ended without a review. ✎ reclassified by hand. † not eligible for ranking: its
          jobs did not all report a model and effort.
        </p>
      </CardBody>
    </Card>
  )
}

const MARKS: Record<ComparedCell['attribution'], string> = {
  reported: '',
  grade: ' ‡',
  manual: ' ✎'
}

function IssueRow({
  task,
  type,
  families,
  cells,
  labels,
  open,
  onToggle
}: {
  task: ComparedTask
  type: string
  families: string[]
  cells: ComparedCell[]
  labels: Map<string, string>
  open: boolean
  onToggle: () => void
}) {
  return (
    <tr className="border-b border-border align-top" data-testid={`drill-${task.task_id}`}>
      <th scope="row" className="py-1.5 pr-3 text-left font-normal">
        <button
          type="button"
          className="text-left underline"
          aria-expanded={open}
          onClick={onToggle}
        >
          {task.task_id}
        </button>
        <span className="block text-xs text-muted-foreground">
          {task.tier.value ?? 'untagged'} · {type}
        </span>
      </th>
      {families.map(family => {
        const mine = cells.filter(cell => cell.family === family)
        const armIds = [...new Set(mine.map(cell => cell.arm))]
        return (
          <td key={family} className="py-1.5 pr-3">
            {armIds.map(arm => (
              <div key={arm}>
                <span className="block text-xs text-muted-foreground">
                  {labels.get(arm) ?? arm}
                  {task.winner === arm && ' ★'}
                </span>
                <span className="flex flex-wrap gap-1">
                  {mine
                    .filter(cell => cell.arm === arm)
                    .map(cell => (
                      <span
                        key={cell.trial}
                        title={`Trial ${cell.trial}: ${cellExplained(cell)}`}
                        className={`whitespace-nowrap rounded border px-1.5 py-0.5 text-xs ${
                          cell.state === 'submitted'
                            ? 'border-border'
                            : 'border-dashed border-muted-foreground text-muted-foreground'
                        } ${cell.full_pass ? 'font-semibold' : ''}`}
                      >
                        {cellText(cell)}
                        {MARKS[cell.attribution]}
                      </span>
                    ))}
                </span>
              </div>
            ))}
          </td>
        )
      })}
    </tr>
  )
}

function CellTable({ cells, labels }: { cells: ComparedCell[]; labels: Map<string, string> }) {
  return (
    <DataTable
      head={[
        'Arm',
        'Trial',
        'Tests',
        'Score',
        'What happened',
        'Cost',
        'Time',
        'Model',
        'Pull request',
        'Job'
      ]}
      rows={cells.map(cell => [
        labels.get(cell.arm) ?? cell.arm,
        cell.trial,
        cell.graded ? `${cell.tests_passed}/${cell.tests_total}` : '—',
        pct(cell.score),
        <span key="what" className="block min-w-48">
          {cellExplained(cell)}
        </span>,
        cell.cost_usd === null ? 'not reported' : usd(cell.cost_usd),
        duration(cell.duration_ms),
        cell.model ? `${cell.model}${cell.effort ? ` (${cell.effort})` : ''}` : 'not reported',
        cell.pull_request_url?.startsWith('https://') ? (
          <a
            key="pr"
            className="underline"
            href={cell.pull_request_url}
            target="_blank"
            rel="noreferrer"
          >
            #{cell.pull_request}
          </a>
        ) : cell.pull_request ? (
          `#${cell.pull_request}`
        ) : (
          '—'
        ),
        <span key="job" className="whitespace-nowrap text-xs">
          {cell.job ?? '—'}
        </span>
      ])}
    />
  )
}
