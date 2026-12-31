/**
 * Two attempts at a benchmark's tasks, each picked by task, arm and trial, and the evidence each
 * recorded side by side (`AttemptComparisonView`).
 *
 * Opened from a task, on its first two finished attempts. Either side can then become any other
 * attempt in the benchmark: another arm, another trial of the same arm, even another task. None
 * is held back, because the comparison itself says when the two do not match.
 */

import { useEffect, useRef, useState } from 'react'
import { Button, Card, CardBody, CardHeader, Select } from '@readysetcloud/ui'
import type { BenchmarkReport } from '../../api'
import AttemptComparisonView from '../../components/AttemptComparisonView'
import { pickedJob, trialsOf, type AttemptPick } from './benchmarkView'

export interface AttemptPickerProps {
  report: BenchmarkReport
  /** The pair to open on, left then right. */
  first: [AttemptPick, AttemptPick]
  onClose: () => void
}

export default function AttemptPicker({ report, first, onClose }: AttemptPickerProps) {
  const [left, setLeft] = useState(first[0])
  const [right, setRight] = useState(first[1])
  const heading = useRef<HTMLHeadingElement>(null)

  // It opens below a table that can be long: focus brings it into view, for everyone.
  useEffect(() => heading.current?.focus(), [])

  const leftJob = pickedJob(report, left)
  const rightJob = pickedJob(report, right)

  return (
    <section
      aria-labelledby="attempt-picker-heading"
      className="space-y-4"
      data-testid="attempt-picker"
    >
      <Card>
        <CardHeader className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <h3
              id="attempt-picker-heading"
              ref={heading}
              tabIndex={-1}
              className="text-sm font-semibold"
            >
              Compare two attempts
            </h3>
            <p className="text-xs text-muted-foreground">
              Pick each by task, arm and trial, to see what evidence it recorded: another arm at the
              same task, or another trial of the same arm.
            </p>
          </div>
          <Button variant="ghost" size="sm" onClick={onClose} data-testid="attempt-picker-close">
            Close
          </Button>
        </CardHeader>
        <CardBody className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <PickFields side="Left" report={report} pick={left} onPick={setLeft} />
          <PickFields side="Right" report={report} pick={right} onPick={setRight} />
        </CardBody>
      </Card>
      {leftJob && rightJob ? (
        <AttemptComparisonView
          left={{ source: 'updraft_job', id: leftJob }}
          right={{ source: 'updraft_job', id: rightJob }}
        />
      ) : (
        <p role="status" className="text-sm text-muted-foreground" data-testid="attempt-unfinished">
          The {leftJob ? 'right' : 'left'} attempt has no finished job yet, so there is nothing to
          compare.
        </p>
      )}
    </section>
  )
}

const OUTCOMES: Record<string, string> = { success: 'succeeded', failure: 'failed' }

function PickFields({
  side,
  report,
  pick,
  onPick
}: {
  side: 'Left' | 'Right'
  report: BenchmarkReport
  pick: AttemptPick
  onPick: (pick: AttemptPick) => void
}) {
  return (
    <fieldset className="space-y-2" data-testid={`attempt-pick-${side.toLowerCase()}`}>
      <legend className="text-xs font-semibold">{side} attempt</legend>
      <Select
        label="Task"
        value={pick.taskId}
        onChange={event => onPick({ ...pick, taskId: event.target.value })}
      >
        {report.tasks.map(({ task_id }) => (
          <option key={task_id} value={task_id}>
            {task_id}
          </option>
        ))}
      </Select>
      <div className="grid grid-cols-2 gap-2">
        <Select
          label="Arm"
          value={pick.arm}
          onChange={event => onPick({ ...pick, arm: event.target.value })}
        >
          {report.arms.map(arm => (
            <option key={arm} value={arm}>
              {arm}
            </option>
          ))}
        </Select>
        <Select
          label="Trial"
          value={pick.trial}
          onChange={event => onPick({ ...pick, trial: Number(event.target.value) })}
        >
          {trialsOf(report, pick.taskId, pick.arm).map(({ outcome }, index) => (
            <option key={index} value={index + 1}>
              {index + 1} · {OUTCOMES[outcome] ?? outcome}
            </option>
          ))}
        </Select>
      </div>
    </fieldset>
  )
}
