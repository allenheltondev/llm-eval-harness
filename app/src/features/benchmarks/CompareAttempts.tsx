/**
 * Two attempts at one benchmark task (one case of the benchmark), picked by arm and trial
 * (#122).
 *
 * The task is picked once, for both sides: attempts at two different tasks support no
 * conclusion. Each side is then one finished job of it -- another arm, or another trial of
 * the same one. A trial still running is listed but cannot be picked, since a job is
 * recorded only when it finishes. What the two jobs recorded, and how far that lets them be
 * compared, is `AttemptComparison`'s.
 */

import { useEffect, useRef, useState } from 'react'
import { Button, Select } from '@readysetcloud/ui'
import AttemptComparison from '../../components/AttemptComparison'
import {
  firstPair,
  isFinished,
  type AttemptOption,
  type FinishedAttempt,
  type TaskRow
} from './benchmarkView'

export interface CompareAttemptsProps {
  /** The benchmark's tasks, each with its attempts. */
  tasks: TaskRow[]
  /** The task compared. */
  taskId: string
  /** Changes each time the reader asks for a comparison, to bring this into view. */
  asked: number
  onTaskChange: (taskId: string) => void
  onClose: () => void
}

type Side = 'left' | 'right'

export default function CompareAttempts({
  tasks,
  taskId,
  asked,
  onTaskChange,
  onClose
}: CompareAttemptsProps) {
  // The reader's picks, by job; one that is not (or no longer) this task's falls back to the pair
  // the task opens on.
  const [picked, setPicked] = useState<Partial<Record<Side, string>>>({})
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    // Focusing it also scrolls to it: the row that asked can be a long table away.
    heading.current?.focus()
  }, [asked])

  const attempts = tasks.find(task => task.taskId === taskId)?.attempts ?? []
  const opening = firstPair(attempts)
  const finished = attempts.filter(isFinished)
  const chosen = (side: Side) => finished.find(attempt => attempt.id === picked[side])
  const left = chosen('left') ?? opening?.[0]
  const right = chosen('right') ?? opening?.[1]
  const comparable = tasks.filter(task => task.taskId === taskId || firstPair(task.attempts))

  return (
    <section
      aria-labelledby="compare-attempts-heading"
      className="mt-4 space-y-4 border-t border-border pt-4"
      data-testid="compare-attempts"
    >
      <div className="flex items-start justify-between gap-3">
        <div>
          <h4
            id="compare-attempts-heading"
            ref={heading}
            tabIndex={-1}
            className="text-sm font-semibold"
          >
            Compare two attempts
          </h4>
          <p className="text-xs text-muted-foreground">
            Pick a task, then an arm and trial for each side, to see what each attempt recorded and
            whether the evidence lets the two be compared.
          </p>
        </div>
        <Button variant="ghost" size="sm" onClick={onClose} data-testid="compare-attempts-close">
          Close
        </Button>
      </div>
      <Select
        label="Task"
        value={taskId}
        onChange={event => onTaskChange(event.target.value)}
        data-testid="compare-attempts-task"
      >
        {comparable.map(task => (
          <option key={task.taskId} value={task.taskId}>
            {task.taskId}
          </option>
        ))}
      </Select>
      {left && right ? (
        <>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <AttemptPicker
              legend="Left attempt"
              attempts={attempts}
              value={left}
              other={right}
              onPick={id => setPicked(current => ({ ...current, left: id }))}
            />
            <AttemptPicker
              legend="Right attempt"
              attempts={attempts}
              value={right}
              other={left}
              onPick={id => setPicked(current => ({ ...current, right: id }))}
            />
          </div>
          <AttemptComparison
            left={{ source: 'updraft_job', id: left.id }}
            right={{ source: 'updraft_job', id: right.id }}
          />
        </>
      ) : (
        <p className="text-sm text-muted-foreground">
          This task has fewer than two finished attempts.
        </p>
      )}
    </section>
  )
}

/** One side: an arm, then one of its trials. */
function AttemptPicker({
  legend,
  attempts,
  value,
  other,
  onPick
}: {
  legend: string
  attempts: AttemptOption[]
  value: FinishedAttempt
  /** The other side's attempt, not offered first when both sides are one arm. */
  other: FinishedAttempt
  onPick: (id: string) => void
}) {
  const arms = [...new Set(attempts.map(attempt => attempt.arm))]
  const trialsOf = (arm: string) => attempts.filter(attempt => attempt.arm === arm)

  function pickArm(arm: string) {
    const finished = trialsOf(arm).filter(isFinished)
    const pick = finished.find(attempt => attempt.id !== other.id) ?? finished[0]
    onPick(pick.id)
  }

  return (
    <fieldset className="min-w-0 rounded-lg border border-border p-3">
      <legend className="px-1 text-xs font-medium text-muted-foreground">{legend}</legend>
      <div className="grid grid-cols-2 gap-3">
        <Select label="Arm" value={value.arm} onChange={event => pickArm(event.target.value)}>
          {arms.map(arm => (
            <option key={arm} value={arm} disabled={!trialsOf(arm).some(isFinished)}>
              {arm}
            </option>
          ))}
        </Select>
        <Select label="Trial" value={value.id} onChange={event => onPick(event.target.value)}>
          {trialsOf(value.arm).map(attempt => (
            <option
              key={attempt.trial}
              value={attempt.id ?? `unfinished-${attempt.trial}`}
              disabled={!isFinished(attempt)}
            >
              {attempt.trial} ({attempt.outcome})
            </option>
          ))}
        </Select>
      </div>
    </fieldset>
  )
}
