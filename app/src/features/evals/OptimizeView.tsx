/**
 * Optimize: start from what a suite's past evaluations already say.
 *
 * Pick a suite and a window, and this shows which of its evaluations can be read together
 * (`GET /evaluations/optimize`: the same cases, rubric and pass threshold as the latest
 * one), which cannot and why, and, for two arms, how every case came out on each.
 *
 * Two rules of the server's are worth seeing here rather than guessing at. A case that
 * never ran, or was never judged, is not a failure, so each outcome has its own label. And
 * a case only pairs when each arm has exactly one evaluation, so an arm with more keeps
 * them apart, each with its own repeats, and the way to a pair is a narrower window.
 */

import { useEffect, useState, type FormEvent } from 'react'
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
  HistoryCase,
  HistoryExclusion,
  HistoryExclusionReason,
  HistoryPreview,
  PairedHistory,
  PairedHistoryCase
} from '../../api'
import { evaluationHref } from '../../routing'
import { useOptimizeStore } from '../../stores'
import { caseStatus, formatScore } from './EvaluationDetailView'

/** The latest time a field takes: a five-digit year is a typo the API cannot read. */
const LATEST = '9999-12-31T23:59'

/** Why evaluations are left out, the ones worth a look first. */
const REASONS: Array<{ reason: HistoryExclusionReason; title: string; why: string }> = [
  {
    reason: 'incompatible_case_definition',
    title: 'Different cases',
    why: 'A case was added, removed or changed, so these did not ask the same questions.'
  },
  {
    reason: 'incompatible_rubric',
    title: 'Different rubric or judge',
    why: 'The same answer could have scored differently.'
  },
  {
    reason: 'incompatible_threshold',
    title: 'Different pass threshold',
    why: 'The same score could have passed in one and failed in the other.'
  },
  {
    reason: 'incomplete',
    title: 'Not completed',
    why: 'These are still running, or ended without a full result.'
  },
  {
    reason: 'malformed',
    title: 'Unreadable',
    why: 'What was stored is damaged, so nothing in it can be relied on.'
  },
  {
    reason: 'restricted',
    title: "Someone else's",
    why: 'You can only optimize from evaluations you started. Nothing else about these is shown.'
  },
  {
    reason: 'outside_window',
    title: 'Outside the window',
    why: 'Widen the window to include them.'
  },
  {
    reason: 'different_suite',
    title: 'Other suites',
    why: 'These ran a different suite.'
  },
  {
    reason: 'not_suite',
    title: 'Not suites',
    why: 'Determinism and grading evaluations have no cases to match.'
  }
]

function formatTs(ts: string): string {
  const date = new Date(ts)
  return Number.isNaN(date.getTime()) ? ts : date.toLocaleString()
}

function count(n: number, noun: string): string {
  return `${n.toLocaleString()} ${noun}${n === 1 ? '' : 's'}`
}

/** What each case's two outcomes come to, when they pair. */
function pairedOutcome(row: PairedHistoryCase): string {
  if (!row.paired) return 'Not paired'
  const [reference, candidate] = [row.reference[0].outcome, row.candidate[0].outcome]
  if (reference === candidate) return reference === 'passed' ? 'Both pass' : 'Both fail'
  return candidate === 'passed' ? 'Candidate fixed it' : 'Candidate broke it'
}

/* -------------------------------------------------------------------------- */
/* The question                                                               */
/* -------------------------------------------------------------------------- */

function QuestionForm() {
  const asked = useOptimizeStore(state => state.question)
  const suites = useOptimizeStore(state => state.suites)
  const suitesTruncated = useOptimizeStore(state => state.suitesTruncated)
  const suitesLoading = useOptimizeStore(state => state.suitesLoading)
  const suitesLoaded = useOptimizeStore(state => state.suitesLoaded)
  const loading = useOptimizeStore(state => state.loading)
  const loadSuites = useOptimizeStore(state => state.loadSuites)
  const ask = useOptimizeStore(state => state.ask)

  const [suite, setSuite] = useState(asked?.suite ?? '')
  const [from, setFrom] = useState(asked?.from ?? '')
  const [to, setTo] = useState(asked?.to ?? '')
  const [cloud, setCloud] = useState(asked?.cloud ?? false)

  useEffect(() => {
    void loadSuites(cloud)
  }, [cloud, loadSuites])

  const inverted = from !== '' && to !== '' && from > to

  function submit(event: FormEvent) {
    event.preventDefault()
    void ask({ suite, from, to, cloud })
  }

  return (
    <form className="space-y-3" onSubmit={submit} data-testid="optimize-form">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        <Select
          label="Source suite"
          hint={
            suitesTruncated
              ? 'Only suites among the most recent evaluations are listed.'
              : undefined
          }
          data-testid="optimize-suite"
          value={suite}
          onChange={event => setSuite(event.target.value)}
        >
          <option value="">{suitesLoading ? 'Loading suites…' : 'Choose a suite…'}</option>
          {/* Still chosen, though no longer among the suites listed. */}
          {suite !== '' && !suites.some(entry => entry.name === suite) && (
            <option value={suite}>{suite}</option>
          )}
          {suites.map(entry => (
            <option key={entry.name} value={entry.name}>
              {entry.name} ({count(entry.evaluations, 'evaluation')})
            </option>
          ))}
        </Select>
        {/* Times, not just days: arms run several times in one afternoon can only be told
            apart by when, and a pair takes one evaluation of each. */}
        <Input
          label="From"
          type="datetime-local"
          hint="Blank for any time."
          data-testid="optimize-from"
          max={LATEST}
          value={from}
          onChange={event => setFrom(event.target.value)}
        />
        <Input
          label="To"
          type="datetime-local"
          hint="That minute is included."
          error={inverted ? 'The window ends before it starts.' : undefined}
          data-testid="optimize-to"
          max={LATEST}
          value={to}
          onChange={event => setTo(event.target.value)}
        />
      </div>

      {suitesLoaded && suites.length === 0 && (
        <p className="text-sm text-muted-foreground" data-testid="optimize-no-suites">
          No suite with a name has run here yet. Evaluations are matched by suite name, so give the
          suite file a <code>name</code> and run it with <code>nimbus eval --suite</code>.
        </p>
      )}

      <div className="flex flex-wrap items-center gap-4">
        <Button
          type="submit"
          disabled={suite === '' || inverted}
          loading={loading}
          loadingLabel="Reading history…"
          data-testid="optimize-preview"
        >
          Preview history
        </Button>
        <label className="flex items-center gap-2 text-xs font-medium text-muted-foreground cursor-pointer">
          <input
            type="checkbox"
            data-testid="optimize-cloud"
            className="h-4 w-4 rounded border-border accent-primary-600"
            checked={cloud}
            onChange={event => {
              setCloud(event.target.checked)
              setSuite('')
            }}
          />
          Cloud evaluations
        </label>
      </div>
    </form>
  )
}

/** Why there are no suites to choose from. Beside the form, which is how to ask elsewhere. */
function SuitesProblem() {
  const cloud = useOptimizeStore(state => state.suitesCloud)
  const error = useOptimizeStore(state => state.suitesError)
  const loadSuites = useOptimizeStore(state => state.loadSuites)
  if (!error) return null
  return (
    <ErrorState
      heading="Could not load the suites"
      message={error.message}
      action={{ label: 'Retry', onClick: () => void loadSuites(cloud) }}
    />
  )
}

/* -------------------------------------------------------------------------- */
/* What can be read together, and what cannot                                 */
/* -------------------------------------------------------------------------- */

function EvaluationLink({ id, ts }: { id: string; ts?: string }) {
  return (
    <a
      className="text-primary-700 underline whitespace-nowrap"
      href={evaluationHref(id)}
      title={id}
    >
      {ts === undefined ? (
        <span className="font-mono text-xs">{id.slice(0, 8)}</span>
      ) : (
        formatTs(ts)
      )}
    </a>
  )
}

function CompatibleTable({ preview }: { preview: HistoryPreview }) {
  const canonical = preview.source?.canonical_evaluation_id
  const headings = ['Evaluation', 'Arm', 'Repeats', 'Passed', 'Failed', 'Errors', 'No result']
  return (
    <section aria-labelledby="optimize-compatible-heading" data-testid="optimize-compatible">
      <h3 id="optimize-compatible-heading" className="text-sm font-semibold mb-2">
        Compatible evaluations ({preview.compatible.length.toLocaleString()})
      </h3>
      <div className="relative overflow-x-auto">
        <table className="w-full text-sm">
          <caption className="sr-only">
            Evaluations that can be read together, oldest first, with how their cases came out
          </caption>
          <thead>
            <tr className="text-left text-xs text-muted-foreground border-b border-border">
              {headings.map(heading => (
                <th key={heading} scope="col" className="py-2 pr-3">
                  {heading}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {preview.compatible.map(entry => (
              <tr
                key={entry.evaluation_id}
                className="border-b border-border last:border-0"
                data-testid={`optimize-evaluation-${entry.evaluation_id}`}
              >
                <th scope="row" className="py-2 pr-3 text-left font-normal">
                  <EvaluationLink id={entry.evaluation_id} ts={entry.ts} />
                  {entry.evaluation_id === canonical && (
                    <span className="ml-2 text-xs font-semibold text-primary-700">Latest</span>
                  )}
                </th>
                <td className="py-2 pr-3">
                  {entry.arm ?? <span className="text-muted-foreground">No arm name</span>}
                </td>
                <td className="py-2 pr-3">{entry.repeats ?? '—'}</td>
                <td className="py-2 pr-3">{entry.counts.passed}</td>
                <td className="py-2 pr-3">{entry.counts.failed}</td>
                <td className="py-2 pr-3">{entry.counts.error}</td>
                <td className="py-2 pr-3">{entry.counts.missing}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}

/** The exclusions by reason, in `REASONS` order; one it does not know keeps its own name. */
function byReason(exclusions: HistoryExclusion[]) {
  const known = new Set<string>(REASONS.map(entry => entry.reason))
  const unknown = [...new Set(exclusions.map(entry => entry.reason))]
    .filter(reason => !known.has(reason))
    .map(reason => ({ reason, title: reason, why: '' }))
  return [...REASONS, ...unknown]
    .map(entry => ({ ...entry, left: exclusions.filter(({ reason }) => reason === entry.reason) }))
    .filter(entry => entry.left.length > 0)
}

function LeftOut({ exclusions }: { exclusions: HistoryExclusion[] }) {
  if (exclusions.length === 0) return null
  return (
    <section aria-labelledby="optimize-excluded-heading" data-testid="optimize-excluded">
      <h3 id="optimize-excluded-heading" className="text-sm font-semibold mb-2">
        Left out ({exclusions.length.toLocaleString()})
      </h3>
      <ul className="space-y-2">
        {byReason(exclusions).map(({ reason, title, why, left }) => {
          // Other people's evaluations have no id here, so there is no list to open.
          const named = left.flatMap(({ evaluation_id: id, message }) =>
            id ? [{ id, message }] : []
          )
          const heading = (
            <>
              <span className="font-medium">
                {title} ({left.length.toLocaleString()})
              </span>{' '}
              <span className="text-muted-foreground">{why}</span>
            </>
          )
          return (
            <li key={reason} className="text-sm" data-testid={`optimize-excluded-${reason}`}>
              {named.length === 0 ? (
                heading
              ) : (
                <details>
                  <summary className="cursor-pointer">{heading}</summary>
                  <ul className="mt-1 ml-4 space-y-1">
                    {named.map(({ id, message }) => (
                      <li key={id} className="break-words">
                        <EvaluationLink id={id} /> {message}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </li>
          )
        })}
      </ul>
    </section>
  )
}

/* -------------------------------------------------------------------------- */
/* Two arms, paired                                                           */
/* -------------------------------------------------------------------------- */

function CaseResult({ result }: { result: HistoryCase }) {
  const status =
    result.status === null
      ? { label: 'No result', tone: 'neutral' as const }
      : caseStatus(result.status)
  const message = result.error?.message
  return (
    <>
      <StatusBadge
        tone={status.tone}
        role={undefined}
        title={typeof message === 'string' ? message : undefined}
      >
        {status.label}
      </StatusBadge>
      {result.scores.length > 0 && (
        <span className="font-mono text-xs text-muted-foreground" title="Score of each repeat">
          {result.scores.map(formatScore).join(' · ')}
        </span>
      )}
    </>
  )
}

/** Why cases did not pair, and what to do about it; `null` when they all did. */
function unpairedNote(paired: PairedHistory): string | null {
  const crowded = [
    { arm: paired.reference_arm, n: paired.reference_evaluations.length },
    { arm: paired.candidate_arm, n: paired.candidate_evaluations.length }
  ].filter(({ n }) => n > 1)
  if (crowded.length > 0) {
    const have = crowded.map(({ arm, n }) => `${arm} has ${n}`).join(' and ')
    return `A case pairs when each arm has exactly one evaluation, and ${have}. Narrow the window until each has one.`
  }
  if (paired.paired_cases < paired.cases.length) {
    return 'The rest had an error or no result on one side, which is not a failure and cannot be compared.'
  }
  return null
}

function PairedTable({ paired, dates }: { paired: PairedHistory; dates: Map<string, string> }) {
  const note = unpairedNote(paired)
  const sides = [
    { key: 'reference', arm: paired.reference_arm, evaluations: paired.reference_evaluations },
    { key: 'candidate', arm: paired.candidate_arm, evaluations: paired.candidate_evaluations }
  ] as const
  return (
    <div className="space-y-3" data-testid="optimize-paired">
      <p className="text-sm" data-testid="optimize-paired-summary">
        <span className="font-medium">
          {paired.paired_cases} of {count(paired.cases.length, 'case')} paired.
        </span>
        {note && <span className="text-muted-foreground"> {note}</span>}
      </p>
      <div className="relative overflow-x-auto">
        <table className="w-full text-sm">
          <caption className="sr-only">
            How each case came out as {paired.reference_arm} and as {paired.candidate_arm}
          </caption>
          <thead>
            <tr className="text-left text-xs text-muted-foreground border-b border-border">
              <th scope="col" className="py-2 pr-3">
                Case
              </th>
              {sides.map(side => (
                <th key={side.key} scope="col" className="py-2 pr-3">
                  {side.arm} ({side.key})
                </th>
              ))}
              <th scope="col" className="py-2 pr-3">
                Paired outcome
              </th>
            </tr>
          </thead>
          <tbody>
            {paired.cases.map(row => {
              const outcome = pairedOutcome(row)
              return (
                <tr
                  key={row.id}
                  className={`border-b border-border align-top last:border-0 ${
                    outcome.startsWith('Candidate') ? 'bg-warning-50' : ''
                  }`}
                  data-testid={`optimize-pair-${row.id}`}
                >
                  <th scope="row" className="py-2 pr-3 text-left font-mono text-xs font-normal">
                    {row.id}
                  </th>
                  {sides.map(side => (
                    <td key={side.key} className="py-2 pr-3">
                      <ul className="space-y-1">
                        {row[side.key].map(result => (
                          <li
                            key={result.evaluation_id}
                            className="flex flex-wrap items-center gap-2"
                          >
                            <CaseResult result={result} />
                            {/* With one evaluation a side there is only one it could be. */}
                            {side.evaluations.length > 1 && (
                              <EvaluationLink
                                id={result.evaluation_id}
                                ts={dates.get(result.evaluation_id)}
                              />
                            )}
                          </li>
                        ))}
                      </ul>
                    </td>
                  ))}
                  <td className="py-2 pr-3 whitespace-nowrap">{outcome}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function PairArms({ preview }: { preview: HistoryPreview }) {
  const arms = useOptimizeStore(state => state.arms)
  const droppedArms = useOptimizeStore(state => state.droppedArms)
  const loading = useOptimizeStore(state => state.loading)
  const chooseArms = useOptimizeStore(state => state.chooseArms)

  const named = preview.arms.flatMap(({ arm, count: n }) => (arm === null ? [] : [{ arm, n }]))
  const unnamed = preview.arms.find(({ arm }) => arm === null)?.count ?? 0
  const pickers = [
    {
      side: 'reference',
      other: 'candidate',
      label: 'Reference arm',
      hint: 'What you measure from.'
    },
    {
      side: 'candidate',
      other: 'reference',
      label: 'Candidate arm',
      hint: 'What might replace it.'
    }
  ] as const

  return (
    <section
      aria-labelledby="optimize-arms-heading"
      className="space-y-3"
      data-testid="optimize-arms"
    >
      <h3 id="optimize-arms-heading" className="text-sm font-semibold">
        Pair two arms
      </h3>
      {named.length < 2 ? (
        <p className="text-sm text-muted-foreground" data-testid="optimize-too-few-arms">
          Pairing takes two named arms, and this history has{' '}
          {named.length === 0 ? 'none' : `only ${named[0].arm}`}. Widen the window, or declare{' '}
          <code>arms</code> in the suite file and run them with{' '}
          <code>nimbus eval --suite FILE --all-arms</code>.
        </p>
      ) : (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {pickers.map(({ side, other, label, hint }) => (
            <Select
              key={side}
              label={label}
              hint={hint}
              data-testid={`optimize-${side}`}
              value={arms[side]}
              onChange={event => void chooseArms({ ...arms, [side]: event.target.value })}
            >
              <option value="">Choose an arm…</option>
              {named.map(({ arm, n }) => (
                <option key={arm} value={arm} disabled={arm === arms[other]}>
                  {arm} ({count(n, 'evaluation')})
                </option>
              ))}
            </Select>
          ))}
        </div>
      )}
      {named.length >= 2 && unnamed > 0 && (
        <p className="text-xs text-muted-foreground" data-testid="optimize-unnamed">
          {count(unnamed, 'evaluation')} ran without an arm name, so {unnamed === 1 ? 'it' : 'they'}{' '}
          cannot be chosen.
        </p>
      )}
      <div role="status" className="space-y-2">
        {droppedArms.length > 0 && (
          <p className="text-sm text-muted-foreground" data-testid="optimize-dropped">
            Nothing compatible in this window ran as {droppedArms.join(' or ')}.
          </p>
        )}
        {loading && <p className="text-sm text-muted-foreground">Pairing outcomes…</p>}
      </div>
      {preview.paired && (
        <PairedTable
          paired={preview.paired}
          dates={new Map(preview.compatible.map(entry => [entry.evaluation_id, entry.ts]))}
        />
      )}
    </section>
  )
}

/* -------------------------------------------------------------------------- */
/* The answer                                                                 */
/* -------------------------------------------------------------------------- */

function latestOf(preview: HistoryPreview): CompatibleEvaluation | undefined {
  return preview.compatible.find(
    entry => entry.evaluation_id === preview.source?.canonical_evaluation_id
  )
}

function Answer({ suite, preview }: { suite: string; preview: HistoryPreview }) {
  const latest = latestOf(preview)
  return (
    <div className="space-y-5" data-testid="optimize-answer">
      {preview.truncated && (
        <Alert variant="info" data-testid="optimize-truncated">
          This window holds more evaluations than one preview reads, so the oldest were not looked
          at. Narrow the window to reach them.
        </Alert>
      )}
      {preview.source && latest ? (
        <>
          <p className="text-sm" data-testid="optimize-source">
            <span className="font-medium">
              {suite}: {count(preview.compatible.length, 'compatible evaluation')}
            </span>{' '}
            of {count(preview.source.case_ids.length, 'case')}, passing at{' '}
            {preview.source.pass_threshold}. The latest (
            <EvaluationLink id={latest.evaluation_id} ts={latest.ts} />) sets the cases, rubric and
            threshold the others have to match.
          </p>
          <CompatibleTable preview={preview} />
          <LeftOut exclusions={preview.exclusions} />
          <PairArms preview={preview} />
        </>
      ) : (
        <>
          <EmptyState
            title={`No finished evaluation of ${suite} here`}
            description="Try a wider window, or run the suite again."
          />
          <LeftOut exclusions={preview.exclusions} />
        </>
      )}
    </div>
  )
}

export default function OptimizeView() {
  const question = useOptimizeStore(state => state.question)
  const preview = useOptimizeStore(state => state.preview)
  const loading = useOptimizeStore(state => state.loading)
  const error = useOptimizeStore(state => state.error)

  return (
    <Card role="region" aria-labelledby="optimize-heading" data-testid="optimize">
      <CardHeader>
        <h2 id="optimize-heading" className="card-title">
          Optimize a suite
        </h2>
      </CardHeader>
      <CardBody className="space-y-5">
        <p className="text-sm text-muted-foreground">
          Find the past evaluations of a suite that asked the same cases, judged and passed the same
          way, then see how two arms did on each case. Reads stored results only: no model calls.
        </p>
        <QuestionForm />
        <SuitesProblem />
        {error && (
          <Alert variant="error" data-testid="optimize-error">
            Could not read this history: {error.message}
          </Alert>
        )}
        {loading && !preview && (
          <div role="status" data-testid="optimize-loading">
            <span className="sr-only">Reading history…</span>
            <SkeletonLoader count={3} />
          </div>
        )}
        {question && preview && <Answer suite={question.suite} preview={preview} />}
      </CardBody>
    </Card>
  )
}
