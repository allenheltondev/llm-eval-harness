/**
 * Compare two attempts at a benchmark's cases: pick each by case, arm and trial, and see the
 * evidence each one left and what may be concluded from the two.
 *
 * Opened from a task's row, on two of its finished attempts. Either side can then be any other
 * finished trial of the benchmark, another case's included: the comparison itself says when
 * two attempts are not a pair. A trial with no finished job has nothing to compare, so it is
 * listed and cannot be picked.
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { Button, Card, CardBody, CardHeader, Select } from '@readysetcloud/ui'
import type { BenchmarkReport } from '../../api'
import AttemptComparison from '../trajectory/AttemptComparison'
import {
  attemptAt,
  attemptsOf,
  nearestAttempt,
  type AttemptPick,
  type BenchmarkAttempt
} from './benchmarkView'

export interface CompareAttemptsProps {
  report: BenchmarkReport
  /** The two attempts to start from. */
  initial: [AttemptPick, AttemptPick]
  onClose: () => void
}

const OUTCOMES: Record<BenchmarkAttempt['outcome'], string> = {
  success: 'succeeded',
  failure: 'failed',
  excluded: 'excluded',
  pending: 'pending'
}

export default function CompareAttempts({ report, initial, onClose }: CompareAttemptsProps) {
  const attempts = useMemo(() => attemptsOf(report), [report])
  const [left, setLeft] = useState<AttemptPick>(initial[0])
  const [right, setRight] = useState<AttemptPick>(initial[1])
  const heading = useRef<HTMLHeadingElement>(null)

  // It opens under a long table: take the reader (and their keyboard) to it.
  useEffect(() => {
    heading.current?.focus()
  }, [])

  // Looked up in the report each time: refreshed, it may have another job in a trial's place,
  // or none yet. Only ever the trial picked, never one near it.
  const leftJob = attemptAt(attempts, left)?.jobId
  const rightJob = attemptAt(attempts, right)?.jobId

  return (
    <Card role="region" aria-labelledby="compare-attempts-heading" data-testid="compare-attempts">
      <CardHeader className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3
            id="compare-attempts-heading"
            ref={heading}
            tabIndex={-1}
            className="text-sm font-semibold"
          >
            Compare attempts
          </h3>
          <p className="text-xs text-muted-foreground">
            Pick two attempts by case, arm and trial to see what evidence each one left, and whether
            the two are a pair.
          </p>
        </div>
        <Button variant="ghost" size="sm" onClick={onClose} data-testid="compare-attempts-close">
          Close comparison
        </Button>
      </CardHeader>
      <CardBody className="space-y-4">
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <AttemptPicker side="Left" attempts={attempts} value={left} onChange={setLeft} />
          <AttemptPicker side="Right" attempts={attempts} value={right} onChange={setRight} />
        </div>
        {leftJob && rightJob ? (
          <AttemptComparison
            left={{ source: 'updraft_job', id: leftJob }}
            right={{ source: 'updraft_job', id: rightJob }}
          />
        ) : (
          <p className="text-sm text-muted-foreground" data-testid="compare-attempts-unfinished">
            One of these attempts has no finished job: pick another trial, or refresh once it has.
          </p>
        )}
      </CardBody>
    </Card>
  )
}

/** One side's case, arm and trial. Changing one keeps the others where that was run too. */
function AttemptPicker({
  side,
  attempts,
  value,
  onChange
}: {
  side: 'Left' | 'Right'
  attempts: BenchmarkAttempt[]
  value: AttemptPick
  onChange: (pick: AttemptPick) => void
}) {
  const ofCase = attempts.filter(({ taskId }) => taskId === value.taskId)
  const trials = ofCase.filter(({ arm }) => arm === value.arm)
  const id = side.toLowerCase()

  function pick(change: Partial<AttemptPick>) {
    const nearest = nearestAttempt(attempts, { ...value, ...change })
    if (nearest) onChange({ taskId: nearest.taskId, arm: nearest.arm, trial: nearest.trial })
  }

  return (
    <fieldset className="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-3">
      <legend className="mb-1 text-sm font-medium">{side} attempt</legend>
      <Select
        label="Case"
        data-testid={`attempt-case-${id}`}
        value={value.taskId}
        onChange={event => pick({ taskId: event.target.value })}
      >
        {options(attempts, ({ taskId }) => taskId)}
      </Select>
      <Select
        label="Arm"
        data-testid={`attempt-arm-${id}`}
        value={value.arm}
        onChange={event => pick({ arm: event.target.value })}
      >
        {options(ofCase, ({ arm }) => arm)}
      </Select>
      <Select
        label="Trial"
        data-testid={`attempt-trial-${id}`}
        value={String(value.trial)}
        onChange={event => pick({ trial: Number(event.target.value) })}
      >
        {trials.map(({ trial, jobId, outcome }) => (
          <option key={trial} value={trial} disabled={!jobId}>
            {trial} · {OUTCOMES[outcome] ?? outcome}
          </option>
        ))}
      </Select>
    </fieldset>
  )
}

/** The distinct names among `attempts`; one none of whose attempts has finished is disabled. */
function options(attempts: BenchmarkAttempt[], nameOf: (attempt: BenchmarkAttempt) => string) {
  return [...new Set(attempts.map(nameOf))].map(name => (
    <option
      key={name}
      value={name}
      disabled={!attempts.some(attempt => nameOf(attempt) === name && attempt.jobId)}
    >
      {name}
    </option>
  ))
}
