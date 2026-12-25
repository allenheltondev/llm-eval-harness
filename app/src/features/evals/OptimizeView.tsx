/**
 * Optimize: start from the evidence a suite already has.
 *
 * Pick a suite and a window to see which of its past evaluations asked the same questions and
 * judged them the same way, which were left out and why, and how two of its arms came out on
 * every case. It reads `GET /evaluations/optimize`, a function of the stored results, so
 * looking runs nothing and costs nothing.
 *
 * Results are shown as each evaluation left them. An arm evaluated twice has two results for a
 * case, not one with twice the repeats, and an error or a missing result is not a failure: the
 * panel keeps them apart in every table.
 */

import { useEffect, useRef, type ReactNode } from 'react'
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
  EvaluationListParams,
  HistoryArm,
  HistoryExclusion,
  OptimizePreview,
  PairedArms,
  PairedCase
} from '../../api'
import { evaluationHref } from '../../routing'
import { useOptimizeStore } from '../../stores'
import {
  formatTs,
  groupExclusions,
  outcomeBadge,
  pairSummary,
  pairVerdict,
  plural,
  repeatScores,
  type PairVerdict
} from './optimizeFormat'

const HEAD_ROW = 'text-left text-xs text-muted-foreground border-b border-border'
const LINK = 'text-primary-700 underline'

const VERDICT_CLASS: Record<PairVerdict, string> = {
  same: 'text-foreground',
  fixed: 'font-medium text-success-700',
  broken: 'font-medium text-error-700',
  unpaired: 'text-muted-foreground'
}

/** The window's own problem is shown on the window, not as a failure to read the history. */
const WINDOW_INVERTED = 'optimize_window_inverted'

function EvaluationLink({ id, ts }: { id: string; ts: string | null | undefined }) {
  return (
    <a className={LINK} href={evaluationHref(id)}>
      {ts ? formatTs(ts) : id}
    </a>
  )
}

function Section({ id, title, children }: { id: string; title: ReactNode; children: ReactNode }) {
  return (
    <section aria-labelledby={`${id}-heading`} className="space-y-3" data-testid={id}>
      <h3 id={`${id}-heading`} className="text-sm font-semibold">
        {title}
      </h3>
      {children}
    </section>
  )
}

/* -------------------------------------------------------------------------- */
/* The suite and the window                                                   */
/* -------------------------------------------------------------------------- */

function SourceForm() {
  const suites = useOptimizeStore(state => state.suites)
  const suite = useOptimizeStore(state => state.suite)
  const since = useOptimizeStore(state => state.since)
  const until = useOptimizeStore(state => state.until)
  const error = useOptimizeStore(state => state.error)
  const choose = useOptimizeStore(state => state.choose)
  const chosen = suites.find(({ name }) => name === suite)

  return (
    <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
      <Select
        label="Source suite"
        data-testid="optimize-suite"
        value={suite ?? ''}
        hint={
          chosen &&
          `${plural(chosen.evaluations, 'evaluation')}, from ${formatTs(chosen.first_ts)} to ${formatTs(chosen.last_ts)}`
        }
        onChange={event => void choose({ suite: event.target.value || null })}
      >
        <option value="">Choose a suite…</option>
        {suites.map(({ name }) => (
          <option key={name} value={name}>
            {name}
          </option>
        ))}
      </Select>
      <Input
        label="From"
        type="datetime-local"
        data-testid="optimize-since"
        value={since}
        hint="Your local time. Empty means from the start."
        onChange={event => void choose({ since: event.target.value })}
      />
      <Input
        label="To"
        type="datetime-local"
        data-testid="optimize-until"
        value={until}
        hint="Your local time. Empty means up to now."
        error={error?.code === WINDOW_INVERTED ? `${error.message}.` : undefined}
        onChange={event => void choose({ until: event.target.value })}
      />
    </div>
  )
}

/* -------------------------------------------------------------------------- */
/* What can be read together, and what cannot                                 */
/* -------------------------------------------------------------------------- */

function SourceSummary({ preview }: { preview: OptimizePreview }) {
  const { source, compatible } = preview
  if (source === null) return null
  const newest = compatible.find(entry => entry.evaluation_id === source.canonical_evaluation_id)
  return (
    <p className="text-sm" data-testid="optimize-source">
      Matched against the newest completed evaluation,{' '}
      <EvaluationLink id={source.canonical_evaluation_id} ts={newest?.ts} />:{' '}
      {plural(source.case_ids.length, 'case')}, passing at {source.pass_threshold}.{' '}
      <span className="font-mono text-xs text-muted-foreground">
        cases {source.definition_fingerprint} · rubric {source.rubric_fingerprint}
      </span>
    </p>
  )
}

function CompatibleTable({ compatible }: { compatible: CompatibleEvaluation[] }) {
  return (
    <div className="relative overflow-x-auto">
      <table className="w-full text-sm" data-testid="optimize-compatible-table">
        <caption className="sr-only">
          Compatible evaluations, oldest first, with how many cases came out each way
        </caption>
        <thead>
          <tr className={HEAD_ROW}>
            {['Evaluated', 'Arm', 'Repeats', 'Pass', 'Fail', 'Error', 'No result'].map(name => (
              <th key={name} scope="col" className="py-2 pr-3 whitespace-nowrap">
                {name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {compatible.map(({ evaluation_id, ts, arm, repeats, counts }) => (
            <tr
              key={evaluation_id}
              className="border-b border-border last:border-0"
              data-testid={`optimize-compatible-${evaluation_id}`}
            >
              <th scope="row" className="py-2 pr-3 text-left font-normal whitespace-nowrap">
                <EvaluationLink id={evaluation_id} ts={ts} />
              </th>
              <td className="py-2 pr-3">
                {arm ?? <span className="text-muted-foreground">none</span>}
              </td>
              <td className="py-2 pr-3 tabular-nums">{repeats ?? '—'}</td>
              <td className="py-2 pr-3 tabular-nums">{counts.passed}</td>
              <td className="py-2 pr-3 tabular-nums">{counts.failed}</td>
              <td className="py-2 pr-3 tabular-nums">{counts.error}</td>
              <td className="py-2 pr-3 tabular-nums">{counts.missing}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function Exclusion({ exclusion }: { exclusion: HistoryExclusion }) {
  const { evaluation_id: id, message, detail } = exclusion
  return (
    <li>
      {id !== null && <EvaluationLink id={id} ts={detail?.ts} />}
      {detail?.arm && <span className="text-muted-foreground"> ({detail.arm})</span>} {message}
    </li>
  )
}

/** Every reason with its count; the ones about this suite are open, naming what differed. */
function Exclusions({ exclusions }: { exclusions: HistoryExclusion[] }) {
  return (
    <ul className="space-y-2 text-sm">
      {groupExclusions(exclusions).map(({ reason, label, meaning, telling, exclusions }) => {
        const heading = (
          <>
            <span className="font-medium">
              {label} ({exclusions.length})
            </span>{' '}
            <span className="text-muted-foreground">{meaning}</span>
          </>
        )
        return (
          <li key={reason} data-testid={`optimize-exclusion-${reason}`}>
            {reason === 'restricted' ? (
              heading
            ) : (
              <details open={telling}>
                <summary className="cursor-pointer py-3 sm:py-1">{heading}</summary>
                <ul className="mt-1 ml-4 list-disc pl-3 space-y-0.5 text-xs">
                  {exclusions.map((exclusion, index) => (
                    <Exclusion key={exclusion.evaluation_id ?? index} exclusion={exclusion} />
                  ))}
                </ul>
              </details>
            )}
          </li>
        )
      })}
    </ul>
  )
}

/* -------------------------------------------------------------------------- */
/* Two arms, case by case                                                     */
/* -------------------------------------------------------------------------- */

type NamedArm = HistoryArm & { arm: string }

function ArmSelect({
  label,
  testId,
  arms,
  value,
  other,
  onChange
}: {
  label: string
  testId: string
  arms: NamedArm[]
  value: string | null
  /** The arm on the other side of the pair, which cannot be on both. */
  other: string | null
  onChange: (arm: string | null) => void
}) {
  const gone = value !== null && !arms.some(({ arm }) => arm === value)
  return (
    <Select
      label={label}
      data-testid={testId}
      value={value ?? ''}
      error={gone ? `No compatible evaluation of ${value} in this window.` : undefined}
      onChange={event => onChange(event.target.value || null)}
    >
      <option value="">Choose an arm…</option>
      {gone && <option value={value}>{value}</option>}
      {arms.map(({ arm, count }) => (
        <option key={arm} value={arm} disabled={arm === other}>
          {arm} ({plural(count, 'evaluation')})
        </option>
      ))}
    </Select>
  )
}

function Results({ results, ts }: { results: PairedCase['reference']; ts: Map<string, string> }) {
  return (
    <ul className="space-y-1">
      {results.map(result => {
        const { label, tone } = outcomeBadge(result)
        const problem = result.error?.message
        return (
          <li key={result.evaluation_id} className="flex flex-wrap items-center gap-x-2">
            <StatusBadge tone={tone} role={undefined}>
              {label}
            </StatusBadge>
            <span className="font-mono text-xs text-muted-foreground">{repeatScores(result)}</span>
            {results.length > 1 && (
              <span className="text-xs">
                <EvaluationLink id={result.evaluation_id} ts={ts.get(result.evaluation_id)} />
              </span>
            )}
            {typeof problem === 'string' && (
              <span className="basis-full text-xs text-muted-foreground">{problem}</span>
            )}
          </li>
        )
      })}
    </ul>
  )
}

function PairedTable({
  paired,
  compatible
}: {
  paired: PairedArms
  compatible: CompatibleEvaluation[]
}) {
  const ts = new Map(compatible.map(entry => [entry.evaluation_id, entry.ts]))
  const sides = [
    { role: 'reference', arm: paired.reference_arm, evaluations: paired.reference_evaluations },
    { role: 'candidate', arm: paired.candidate_arm, evaluations: paired.candidate_evaluations }
  ]
  return (
    <div className="relative overflow-x-auto">
      <table className="w-full text-sm" data-testid="optimize-paired-table">
        <caption className="sr-only">
          Each case on both arms: how it came out, with the score of every repeat
        </caption>
        <thead>
          <tr className={HEAD_ROW}>
            <th scope="col" className="py-2 pr-3">
              Case
            </th>
            {sides.map(({ role, arm, evaluations }) => (
              <th key={role} scope="col" className="py-2 pr-3">
                {arm} ({role})
                {evaluations.length === 1 && (
                  <span className="block font-normal">
                    <EvaluationLink id={evaluations[0]} ts={ts.get(evaluations[0])} />
                  </span>
                )}
              </th>
            ))}
            <th scope="col" className="py-2 pr-3">
              Paired outcome
            </th>
          </tr>
        </thead>
        <tbody>
          {paired.cases.map(entry => {
            const { verdict, text } = pairVerdict(entry)
            return (
              <tr
                key={entry.id}
                className="border-b border-border last:border-0 align-top"
                data-testid={`optimize-pair-${entry.id}`}
              >
                <th scope="row" className="py-2 pr-3 text-left font-medium">
                  {entry.id}
                </th>
                <td className="py-2 pr-3">
                  <Results results={entry.reference} ts={ts} />
                </td>
                <td className="py-2 pr-3">
                  <Results results={entry.candidate} ts={ts} />
                </td>
                <td className={`py-2 pr-3 text-xs ${VERDICT_CLASS[verdict]}`}>{text}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

function Pairing({ preview }: { preview: OptimizePreview }) {
  const reference = useOptimizeStore(state => state.referenceArm)
  const candidate = useOptimizeStore(state => state.candidateArm)
  const choose = useOptimizeStore(state => state.choose)
  const arms = preview.arms.filter((entry): entry is NamedArm => entry.arm !== null)
  const { paired } = preview

  return (
    <Section id="optimize-pairing" title="Pair two arms">
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <ArmSelect
          label="Reference arm"
          testId="optimize-reference"
          arms={arms}
          value={reference}
          other={candidate}
          onChange={arm => void choose({ referenceArm: arm })}
        />
        <ArmSelect
          label="Candidate arm"
          testId="optimize-candidate"
          arms={arms}
          value={candidate}
          other={reference}
          onChange={arm => void choose({ candidateArm: arm })}
        />
      </div>
      {arms.length < 2 && (
        <p className="text-xs text-muted-foreground" data-testid="optimize-too-few-arms">
          Pairing takes two named arms. <code>nimbus eval --suite FILE --all-arms</code> runs every
          arm a suite file declares, each under its name.
        </p>
      )}
      {paired && (
        <>
          <Alert variant="info" data-testid="optimize-pair-summary">
            {pairSummary(paired)}
          </Alert>
          <PairedTable paired={paired} compatible={preview.compatible} />
        </>
      )}
    </Section>
  )
}

/* -------------------------------------------------------------------------- */
/* The panel                                                                  */
/* -------------------------------------------------------------------------- */

function Preview() {
  const suite = useOptimizeStore(state => state.suite)
  const preview = useOptimizeStore(state => state.preview)
  const loading = useOptimizeStore(state => state.loading)
  const error = useOptimizeStore(state => state.error)
  const reload = useOptimizeStore(state => state.reload)

  if (suite === null) return null
  return (
    <div className="space-y-5" aria-busy={loading}>
      {/* Always here, so that a change of what it says is announced. */}
      <p role="status" className="text-sm font-medium" data-testid="optimize-status">
        {loading
          ? 'Reading the history…'
          : preview &&
            `${plural(preview.compatible.length, 'compatible evaluation')}, ${preview.exclusions.length} left out.`}
      </p>
      {loading && !preview && <SkeletonLoader count={3} />}
      {error && error.code !== WINDOW_INVERTED && (
        <ErrorState
          heading="Could not read the history"
          message={error.message}
          action={{ label: 'Retry', onClick: () => void reload() }}
        />
      )}
      {preview && (
        <>
          {preview.truncated && <ReadInPart />}
          <SourceSummary preview={preview} />
          {preview.compatible.length > 0 ? (
            <Section
              id="optimize-compatible"
              title={`Compatible evaluations (${preview.compatible.length})`}
            >
              <CompatibleTable compatible={preview.compatible} />
            </Section>
          ) : (
            <EmptyState
              title="Nothing to compare here"
              description="No evaluation of this suite in the window can be used. What was left out, and why, is below."
            />
          )}
          {preview.exclusions.length > 0 && (
            <Section id="optimize-exclusions" title={`Left out (${preview.exclusions.length})`}>
              <Exclusions exclusions={preview.exclusions} />
            </Section>
          )}
          {preview.compatible.length > 0 && <Pairing preview={preview} />}
        </>
      )}
    </div>
  )
}

function ReadInPart() {
  return (
    <Alert variant="info" data-testid="optimize-truncated">
      This history is long, so only its newest evaluations were read. Older ones are not counted
      here.
    </Alert>
  )
}

export interface OptimizeViewProps {
  /** Which history to read: the one the evaluations list is showing. */
  execution?: EvaluationListParams['execution']
  onClose?: () => void
}

export default function OptimizeView({ execution, onClose }: OptimizeViewProps) {
  const open = useOptimizeStore(state => state.open)
  const suites = useOptimizeStore(state => state.suites)
  const suitesTruncated = useOptimizeStore(state => state.suitesTruncated)
  const suitesLoaded = useOptimizeStore(state => state.suitesLoaded)
  const suitesError = useOptimizeStore(state => state.suitesError)
  const suite = useOptimizeStore(state => state.suite)
  const heading = useRef<HTMLHeadingElement>(null)

  useEffect(() => {
    void open(execution)
  }, [open, execution])

  // It opens away from the button that asked for it: take the reader to it.
  useEffect(() => {
    heading.current?.focus()
  }, [])

  return (
    <Card id="optimize" role="region" aria-labelledby="optimize-heading" data-testid="optimize">
      <CardHeader className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <h2 id="optimize-heading" ref={heading} tabIndex={-1} className="card-title">
            Optimize
          </h2>
          <p className="mt-1 text-xs text-muted-foreground">
            Find the past evaluations of a suite that can be read together, and see how two of its
            arms came out on every case. This reads{' '}
            {execution === 'cloud' ? 'cloud evaluations' : 'stored evaluations'} and runs nothing.
          </p>
        </div>
        {onClose && (
          <Button variant="ghost" size="sm" onClick={onClose} data-testid="optimize-close">
            Close
          </Button>
        )}
      </CardHeader>

      <CardBody className="space-y-5">
        {suitesError && (
          <ErrorState
            heading="Could not load the suites"
            message={suitesError.message}
            action={{ label: 'Retry', onClick: () => void open(execution) }}
          />
        )}
        {!suitesLoaded && !suitesError && (
          <div role="status" data-testid="optimize-suites-loading">
            <span className="sr-only">Loading suites…</span>
            <SkeletonLoader count={2} />
          </div>
        )}
        {suitesLoaded && suites.length === 0 && (
          <EmptyState
            title="No suites to choose from yet"
            description="Evaluate a suite that has a name, with nimbus eval --suite, and it will be offered here."
          />
        )}
        {suites.length > 0 && (
          <>
            {suitesTruncated && suite === null && <ReadInPart />}
            <SourceForm />
            <Preview />
          </>
        )}
      </CardBody>
    </Card>
  )
}
