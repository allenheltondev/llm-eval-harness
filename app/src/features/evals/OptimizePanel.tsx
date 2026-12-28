/**
 * Optimize: what a suite's past evaluations already say about two of its arms (#115).
 *
 * Pick a source suite and some dates, and preview which of its evaluations can be compared:
 * those with the same cases, rubric and pass threshold as the latest one. Every other
 * evaluation is listed with why it was left out. Then pick a reference arm and a candidate
 * arm to see how each case came out in both. It reads stored results (`GET
 * /evaluations/optimize`), so it costs nothing.
 *
 * Nothing is pooled. An arm evaluated twice has two outcomes for every case, each under its
 * own evaluation, and a case is paired only when each arm has exactly one evaluation and it
 * passed or failed the case. A failure, an error and a missing result stay three things.
 */

import { useEffect, type FormEvent } from 'react'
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
  StatusBadge
} from '@readysetcloud/ui'
import type {
  CompatibleEvaluation,
  CompatibleHistory,
  HistoryExclusion,
  PairedArms,
  PairedCase
} from '../../api'
import { evaluationHref } from '../../routing'
import { isInverted, useOptimizeStore } from '../../stores'
import {
  countOf,
  errorText,
  groupExclusions,
  leftOutOfSuite,
  outcomeText,
  scoreText,
  when,
  type ExclusionGroup
} from './optimizeFormat'

/** Keeps the year in a date field to four digits. */
const LAST_DAY = '9999-12-31'

export interface OptimizePanelProps {
  open: boolean
  onToggle: (open: boolean) => void
}

export default function OptimizePanel({ open, onToggle }: OptimizePanelProps) {
  return (
    <Card role="region" aria-labelledby="optimize-heading" data-testid="optimize">
      <CardHeader className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 id="optimize-heading" className="card-title">
            Optimize a suite
          </h2>
          <p className="text-xs text-muted-foreground">
            See which past evaluations of a suite can be compared, and how two of its arms did case
            by case. Nothing is run.
          </p>
        </div>
        <Button
          variant="secondary"
          size="sm"
          aria-expanded={open}
          aria-controls="optimize-body"
          onClick={() => onToggle(!open)}
          data-testid="optimize-toggle"
        >
          {open ? 'Hide' : 'Optimize'}
        </Button>
      </CardHeader>
      {open && (
        <CardBody id="optimize-body" className="space-y-5">
          <QuestionForm />
          <Answer />
        </CardBody>
      )}
    </Card>
  )
}

/* -------------------------------------------------------------------------- */
/* The question                                                               */
/* -------------------------------------------------------------------------- */

function QuestionForm() {
  const suites = useOptimizeStore(state => state.suites)
  const suitesError = useOptimizeStore(state => state.suitesError)
  const suitesTruncated = useOptimizeStore(state => state.suitesTruncated)
  const loadSuites = useOptimizeStore(state => state.loadSuites)
  const suite = useOptimizeStore(state => state.suite)
  const from = useOptimizeStore(state => state.from)
  const fromTime = useOptimizeStore(state => state.fromTime)
  const to = useOptimizeStore(state => state.to)
  const toTime = useOptimizeStore(state => state.toTime)
  const cloud = useOptimizeStore(state => state.cloud)
  const ask = useOptimizeStore(state => state.ask)
  const preview = useOptimizeStore(state => state.preview)
  const previewing = useOptimizeStore(state => state.loading && state.history === null)

  // Read again each time the panel opens: suites may have been run since.
  useEffect(() => {
    void loadSuites()
  }, [loadSuites])

  const inverted = isInverted({ from, fromTime, to, toTime })

  function submit(event: FormEvent) {
    event.preventDefault()
    if (suite && !inverted) void preview()
  }

  return (
    <form className="space-y-3" onSubmit={submit} data-testid="optimize-form">
      <Select
        label="Source suite"
        value={suite}
        disabled={!suites?.length}
        hint={
          suitesTruncated
            ? 'Only the newest evaluations were read, so a suite last run long ago may not be here.'
            : undefined
        }
        onChange={event => ask({ suite: event.target.value })}
        data-testid="optimize-suite"
      >
        <option value="">
          {suites === null && !suitesError ? 'Loading suites…' : 'Choose a suite…'}
        </option>
        {suites?.map(({ name, evaluations }) => (
          <option key={name} value={name}>
            {name} ({countOf(evaluations, 'evaluation')})
          </option>
        ))}
      </Select>

      <div className="grid grid-cols-2 items-start gap-3 lg:grid-cols-4">
        <Input
          label="From"
          type="date"
          max={LAST_DAY}
          value={from}
          onChange={event => ask({ from: event.target.value })}
          data-testid="optimize-from"
        />
        <Input
          label="From time"
          type="time"
          value={fromTime}
          disabled={from === ''}
          onChange={event => ask({ fromTime: event.target.value })}
          data-testid="optimize-from-time"
        />
        <Input
          label="To"
          type="date"
          max={LAST_DAY}
          value={to}
          error={inverted ? 'This is before the start.' : undefined}
          onChange={event => ask({ to: event.target.value })}
          data-testid="optimize-to"
        />
        <Input
          label="To time"
          type="time"
          value={toTime}
          disabled={to === ''}
          onChange={event => ask({ toTime: event.target.value })}
          data-testid="optimize-to-time"
        />
      </div>
      <p className="field-hint">
        Both ends are included, in your time zone. Leave a day empty for no limit, or its time empty
        for the whole day.
      </p>

      {suitesError && (
        <ErrorState
          heading="Could not load the suites"
          message={suitesError.message}
          action={{ label: 'Try again', onClick: () => void loadSuites() }}
        />
      )}
      {suites?.length === 0 && (
        <p className="text-sm text-muted-foreground" data-testid="optimize-no-suites">
          No suite has been evaluated here yet. Run one with{' '}
          <code>nimbus eval --suite suite.yaml</code>; a suite needs a <code>name</code> to be
          listed.
        </p>
      )}

      <div className="flex flex-wrap items-center gap-4">
        <Button
          type="submit"
          disabled={!suite || inverted}
          loading={previewing}
          loadingLabel="Previewing…"
          data-testid="optimize-preview-btn"
        >
          Preview evaluations
        </Button>
        <label className="flex items-center gap-2 text-xs font-medium text-muted-foreground cursor-pointer">
          <input
            type="checkbox"
            className="h-4 w-4 rounded border-border accent-primary-600"
            checked={cloud}
            onChange={event => ask({ cloud: event.target.checked })}
            data-testid="optimize-cloud"
          />
          Cloud
        </label>
      </div>
    </form>
  )
}

/* -------------------------------------------------------------------------- */
/* The answer                                                                 */
/* -------------------------------------------------------------------------- */

function Answer() {
  const history = useOptimizeStore(state => state.history)
  const loading = useOptimizeStore(state => state.loading)
  const error = useOptimizeStore(state => state.error)
  return (
    <>
      {loading && history === null && (
        <div role="status" data-testid="optimize-loading">
          <span className="sr-only">Reading past evaluations…</span>
          <SkeletonLoader count={3} />
        </div>
      )}
      {error && history === null && <Problem heading="Could not preview" message={error.message} />}
      {history && <Preview history={history} />}
    </>
  )
}

function Problem({ heading, message }: { heading: string; message: string }) {
  return (
    <Alert variant="error" data-testid="optimize-error">
      {heading}: {message}
    </Alert>
  )
}

function Preview({ history }: { history: CompatibleHistory }) {
  const suite = useOptimizeStore(state => state.suite)
  const { source, compatible, exclusions } = history
  const leftOut = leftOutOfSuite(exclusions)
  // The latest one is always compatible with itself, and they come oldest first.
  const latest = compatible[compatible.length - 1]
  return (
    <div className="space-y-5" data-testid="optimize-preview">
      <div className="space-y-1">
        <p role="status" className="text-sm font-medium" data-testid="optimize-summary">
          {countOf(compatible.length, 'evaluation')} of {suite} can be compared
          {leftOut > 0 && `; ${leftOut.toLocaleString()} left out`}.
        </p>
        {source && latest && (
          <p className="text-xs text-muted-foreground" data-testid="optimize-terms">
            Each has the {countOf(source.case_ids.length, 'case')}, the rubric and the pass
            threshold ({source.pass_threshold}) of the latest one, from{' '}
            <EvaluationLink id={latest.evaluation_id} text={when(latest.ts)} />. To compare an
            earlier version of the suite, end the dates before it changed.
          </p>
        )}
      </div>

      {history.truncated && (
        <Alert variant="info" data-testid="optimize-truncated">
          This history is longer than one preview reads. Only its newest evaluations were looked at;
          older ones are neither compared nor listed as left out.
        </Alert>
      )}

      {compatible.length > 0 ? (
        <CompatibleTable evaluations={compatible} />
      ) : (
        <EmptyState
          title="Nothing to compare"
          description={
            leftOut > 0
              ? 'Every evaluation of this suite was left out. The reasons are below.'
              : 'There is no past evaluation of this suite here.'
          }
        />
      )}

      <Exclusions exclusions={exclusions} />
      {compatible.length > 0 && <Arms history={history} />}
    </div>
  )
}

function EvaluationLink({ id, text }: { id: string; text: string }) {
  return (
    <a className="text-primary-700 underline" href={evaluationHref(id)}>
      {text}
    </a>
  )
}

function CompatibleTable({ evaluations }: { evaluations: CompatibleEvaluation[] }) {
  return (
    <section aria-labelledby="optimize-compatible-heading">
      <h3 id="optimize-compatible-heading" className="mb-2 text-sm font-semibold">
        Can be compared
      </h3>
      <div className="relative overflow-x-auto">
        <table className="w-full text-sm" data-testid="optimize-compatible">
          <caption className="sr-only">
            Compatible evaluations, oldest first, with how many cases came out how
          </caption>
          <thead>
            <tr className="border-b border-border text-left text-xs text-muted-foreground">
              {['Evaluation', 'Arm', 'Repeats', 'Passed', 'Failed', 'Errors', 'Missing'].map(
                heading => (
                  <th key={heading} scope="col" className="py-2 pr-3">
                    {heading}
                  </th>
                )
              )}
            </tr>
          </thead>
          <tbody>
            {evaluations.map(evaluation => (
              <tr
                key={evaluation.evaluation_id}
                className="border-b border-border last:border-0"
                data-testid={`optimize-compatible-${evaluation.evaluation_id}`}
              >
                <th scope="row" className="whitespace-nowrap py-2 pr-3 text-left font-normal">
                  <EvaluationLink id={evaluation.evaluation_id} text={when(evaluation.ts)} />
                </th>
                <td className="py-2 pr-3">
                  {evaluation.arm ?? <span className="text-muted-foreground">No arm</span>}
                </td>
                <td className="py-2 pr-3">{evaluation.repeats ?? '—'}</td>
                <td className="py-2 pr-3">{evaluation.counts.passed}</td>
                <td className="py-2 pr-3">{evaluation.counts.failed}</td>
                <td className="py-2 pr-3">{evaluation.counts.error}</td>
                <td className="py-2 pr-3">{evaluation.counts.missing}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}

/* -------------------------------------------------------------------------- */
/* What was left out                                                          */
/* -------------------------------------------------------------------------- */

function Exclusions({ exclusions }: { exclusions: HistoryExclusion[] }) {
  if (exclusions.length === 0) return null
  return (
    <section aria-labelledby="optimize-exclusions-heading" data-testid="optimize-exclusions">
      <h3 id="optimize-exclusions-heading" className="mb-2 text-sm font-semibold">
        Left out, and why
      </h3>
      <ul className="space-y-2">
        {groupExclusions(exclusions).map(group => (
          <li key={group.reason} data-testid={`optimize-excluded-${group.reason}`}>
            <ExclusionGroupView group={group} />
          </li>
        ))}
      </ul>
    </section>
  )
}

function ExclusionGroupView({ group }: { group: ExclusionGroup }) {
  const heading = (
    <>
      <span className="font-medium">
        {group.title} ({group.exclusions.length})
      </span>{' '}
      <span className="text-xs text-muted-foreground">{group.about}</span>
    </>
  )
  // Evaluations that are not named have nothing to list.
  const named = group.exclusions.flatMap(({ evaluation_id: id, message }) =>
    id === null ? [] : [{ id, message }]
  )
  if (named.length === 0) return <p className="text-sm">{heading}</p>
  return (
    <details open={group.open} className="text-sm">
      <summary className="cursor-pointer">{heading}</summary>
      <ul className="mt-1 space-y-1 border-l border-border pl-4">
        {named.map(({ id, message }) => (
          <li key={id} className="break-words" data-testid={`optimize-exclusion-${id}`}>
            <span className="break-all font-mono text-xs">
              <EvaluationLink id={id} text={id} />
            </span>{' '}
            {message}
          </li>
        ))}
      </ul>
    </details>
  )
}

/* -------------------------------------------------------------------------- */
/* Two arms, case by case                                                     */
/* -------------------------------------------------------------------------- */

function Arms({ history }: { history: CompatibleHistory }) {
  const referenceArm = useOptimizeStore(state => state.referenceArm)
  const candidateArm = useOptimizeStore(state => state.candidateArm)
  const chooseArms = useOptimizeStore(state => state.chooseArms)
  const loading = useOptimizeStore(state => state.loading)
  const error = useOptimizeStore(state => state.error)

  const arms = history.arms.flatMap(({ arm, count }) => (arm === null ? [] : [{ arm, count }]))
  const untagged = history.arms.find(({ arm }) => arm === null)?.count ?? 0

  return (
    <section
      aria-labelledby="optimize-arms-heading"
      className="space-y-3"
      data-testid="optimize-arms"
    >
      <h3 id="optimize-arms-heading" className="text-sm font-semibold">
        Compare two arms
      </h3>

      {arms.length < 2 ? (
        <p className="text-sm text-muted-foreground" data-testid="optimize-too-few-arms">
          Comparing takes two arms, and {arms.length === 0 ? 'none' : `only ${arms[0].arm}`} can be
          compared here. <code>nimbus eval --suite suite.yaml --all-arms</code> runs every arm a
          suite declares.
        </p>
      ) : (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <ArmSelect
            label="Reference arm"
            hint="What the candidate is held against."
            arms={arms}
            value={referenceArm}
            other={candidateArm}
            onChange={arm => void chooseArms({ referenceArm: arm })}
            testId="optimize-reference"
          />
          <ArmSelect
            label="Candidate arm"
            hint="The one you might move to."
            arms={arms}
            value={candidateArm}
            other={referenceArm}
            onChange={arm => void chooseArms({ candidateArm: arm })}
            testId="optimize-candidate"
          />
        </div>
      )}
      {untagged > 0 && (
        <p className="text-xs text-muted-foreground" data-testid="optimize-untagged">
          {countOf(untagged, 'evaluation')} above {untagged === 1 ? 'was' : 'were'} not run as an
          arm, so {untagged === 1 ? 'it' : 'they'} cannot be chosen.
        </p>
      )}

      {error && <Problem heading="Could not compare these arms" message={error.message} />}
      {loading && (
        <div role="status" data-testid="optimize-pairing">
          <span className="sr-only">Reading the two arms’ outcomes…</span>
          <SkeletonLoader count={2} />
        </div>
      )}
      {history.paired && <Paired paired={history.paired} evaluations={history.compatible} />}
    </section>
  )
}

function ArmSelect({
  label,
  hint,
  arms,
  value,
  other,
  onChange,
  testId
}: {
  label: string
  hint: string
  arms: Array<{ arm: string; count: number }>
  value: string
  /** The arm chosen on the other side, which cannot be chosen here too. */
  other: string
  onChange: (arm: string) => void
  testId: string
}) {
  return (
    <Select
      label={label}
      hint={hint}
      value={value}
      onChange={event => onChange(event.target.value)}
      data-testid={testId}
    >
      <option value="">Choose an arm…</option>
      {arms.map(({ arm, count }) => (
        <option key={arm} value={arm} disabled={arm === other}>
          {arm} ({countOf(count, 'evaluation')})
        </option>
      ))}
    </Select>
  )
}

function Paired({
  paired,
  evaluations
}: {
  paired: PairedArms
  evaluations: CompatibleEvaluation[]
}) {
  const ranAt = new Map(evaluations.map(({ evaluation_id: id, ts }) => [id, when(ts)]))
  const sides = [
    { arm: paired.reference_arm, evaluations: paired.reference_evaluations },
    { arm: paired.candidate_arm, evaluations: paired.candidate_evaluations }
  ]
  const several = sides.filter(side => side.evaluations.length > 1)
  return (
    <div className="space-y-3" data-testid="optimize-paired">
      <p role="status" className="text-sm font-medium" data-testid="optimize-paired-summary">
        {paired.paired_cases} of {countOf(paired.cases.length, 'case')} paired.
      </p>
      {several.length > 0 ? (
        <Alert variant="info" data-testid="optimize-several">
          {several
            .map(side => `${side.arm} has ${side.evaluations.length} evaluations here`)
            .join(', and ')}
          . Their results are listed apart, never pooled, so no case is paired. Narrow the dates and
          times until each arm has one evaluation.
        </Alert>
      ) : (
        <p className="text-xs text-muted-foreground">
          A case is paired when both arms passed or failed it. An error or a missing result says
          nothing about how the arm would have done.
        </p>
      )}
      <div className="relative overflow-x-auto">
        <table className="w-full text-sm" data-testid="optimize-paired-cases">
          <caption className="sr-only">How each case came out in the two arms</caption>
          <thead>
            <tr className="border-b border-border text-left text-xs text-muted-foreground">
              <th scope="col" className="py-2 pr-3">
                Case
              </th>
              <th scope="col" className="py-2 pr-3">
                {paired.reference_arm} (reference)
              </th>
              <th scope="col" className="py-2 pr-3">
                {paired.candidate_arm} (candidate)
              </th>
              <th scope="col" className="py-2 pr-3">
                Paired
              </th>
            </tr>
          </thead>
          <tbody>
            {paired.cases.map(row => (
              <tr
                key={row.id}
                className="border-b border-border align-top last:border-0"
                data-testid={`optimize-case-${row.id}`}
              >
                <th scope="row" className="py-2 pr-3 text-left font-mono text-xs font-normal">
                  {row.id}
                </th>
                <td className="py-2 pr-3">
                  <Outcomes results={row.reference} ranAt={ranAt} />
                </td>
                <td className="py-2 pr-3">
                  <Outcomes results={row.candidate} ranAt={ranAt} />
                </td>
                <td className="py-2 pr-3">
                  {row.paired ? 'Yes' : <span className="text-muted-foreground">No</span>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

/** One arm's outcomes for a case, one line for each evaluation, dated when there are several. */
function Outcomes({
  results,
  ranAt
}: {
  results: PairedCase['reference']
  ranAt: Map<string, string>
}) {
  return (
    <ul className="space-y-1">
      {results.map(result => {
        const { label, tone } = outcomeText(result)
        const problem = result.outcome === 'error' ? errorText(result.error) : null
        return (
          <li key={result.evaluation_id} className="flex flex-wrap items-center gap-2">
            <StatusBadge tone={tone} role={undefined}>
              {label}
            </StatusBadge>
            <span className="whitespace-nowrap text-xs text-muted-foreground">
              {scoreText(result)}
            </span>
            {results.length > 1 && (
              <span className="text-xs">
                <EvaluationLink
                  id={result.evaluation_id}
                  text={ranAt.get(result.evaluation_id) ?? result.evaluation_id}
                />
              </span>
            )}
            {problem && <span className="text-xs text-muted-foreground">{problem}</span>}
          </li>
        )
      })}
    </ul>
  )
}
