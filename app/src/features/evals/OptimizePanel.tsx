/**
 * Optimize: pick a source suite and a date window, preview the compatible
 * evaluation history, and select reference/candidate arms for paired
 * outcomes (#115). Reads `GET /evaluations/optimize-history`; the server
 * decides compatibility and explains every exclusion. Once arms are paired, the
 * case reliability table reads `GET /evaluations/optimize-reliability` (#116).
 */

import { useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader, EmptyState } from '@readysetcloud/ui'
import { api } from '../../api'
import type {
  OptimizeHistoryPreview,
  OptimizeReliability,
  OptimizeReliabilityParams,
  OptimizeSortKey
} from '../../api'
import OptimizeReliabilityTable from './OptimizeReliabilityTable'

export interface OptimizePanelProps {
  /** Suite names seen in the loaded evaluation history. */
  suiteNames: string[]
  execution?: 'cloud'
}

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

/** The paired request the reliability table was built from; sorting re-asks it. */
type ReliabilityQuery = Omit<OptimizeReliabilityParams, 'sort_by' | 'descending'>

export default function OptimizePanel({ suiteNames, execution }: OptimizePanelProps) {
  const [suiteName, setSuiteName] = useState('')
  const [since, setSince] = useState('')
  const [until, setUntil] = useState('')
  const [preview, setPreview] = useState<OptimizeHistoryPreview | null>(null)
  const [referenceArm, setReferenceArm] = useState('')
  const [candidateArm, setCandidateArm] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [reliability, setReliability] = useState<OptimizeReliability | null>(null)
  const [reliabilityError, setReliabilityError] = useState<string | null>(null)
  const [reliabilityQuery, setReliabilityQuery] = useState<ReliabilityQuery | null>(null)
  const [reliabilitySort, setReliabilitySort] = useState<{
    by: OptimizeSortKey
    descending: boolean
  }>({ by: 'id', descending: false })

  const suite = suiteName || suiteNames[0] || ''

  async function fetchReliability(query: ReliabilityQuery, sort: typeof reliabilitySort) {
    try {
      const result = await api.evaluations.optimizeReliability({
        ...query,
        sort_by: sort.by,
        descending: sort.descending
      })
      setReliability(result)
      setReliabilityError(null)
    } catch (caught) {
      setReliability(null)
      setReliabilityError(caught instanceof Error ? caught.message : String(caught))
    }
  }

  async function load(withArms: boolean) {
    if (!suite) return
    setLoading(true)
    setError(null)
    const scope = {
      suite_name: suite,
      ...(since ? { since: new Date(since).toISOString() } : {}),
      ...(until ? { until: new Date(until).toISOString() } : {}),
      ...(execution ? { execution } : {})
    }
    try {
      const result = await api.evaluations.optimizeHistory({
        ...scope,
        ...(withArms && referenceArm && candidateArm
          ? { reference_arm: referenceArm, candidate_arm: candidateArm }
          : {})
      })
      setPreview(result)
      if (!withArms) {
        setReferenceArm(result.arms[0]?.arm ?? '')
        setCandidateArm(result.arms[1]?.arm ?? '')
        setReliability(null)
        setReliabilityError(null)
        setReliabilityQuery(null)
      } else if (referenceArm && candidateArm) {
        const query = { ...scope, reference_arm: referenceArm, candidate_arm: candidateArm }
        setReliabilityQuery(query)
        await fetchReliability(query, reliabilitySort)
      }
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
  }

  function sortReliability(by: OptimizeSortKey, descending: boolean) {
    const sort = { by, descending }
    setReliabilitySort(sort)
    if (reliabilityQuery) void fetchReliability(reliabilityQuery, sort)
  }

  return (
    <Card role="region" aria-labelledby="optimize-heading">
      <CardHeader>
        <h2 id="optimize-heading" className="card-title">
          Optimize a suite
        </h2>
      </CardHeader>
      <CardBody className="space-y-4">
        <p className="text-sm text-muted-foreground">
          Preview which past evaluations of a suite are compatible — same case definitions, rubric
          and pass threshold — before building a smaller smoke suite from them.
        </p>
        {suiteNames.length === 0 ? (
          <EmptyState
            title="No suites in this history yet"
            description="Run a suite evaluation first; its name will appear here."
          />
        ) : (
          <div className="flex flex-wrap items-end gap-3">
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Source suite</span>
              <select
                className={inputClass}
                data-testid="optimize-suite"
                value={suite}
                onChange={event => setSuiteName(event.target.value)}
              >
                {suiteNames.map(name => (
                  <option key={name} value={name}>
                    {name}
                  </option>
                ))}
              </select>
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">From</span>
              <input
                type="date"
                className={inputClass}
                data-testid="optimize-since"
                value={since}
                onChange={event => setSince(event.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Until</span>
              <input
                type="date"
                className={inputClass}
                data-testid="optimize-until"
                value={until}
                onChange={event => setUntil(event.target.value)}
              />
            </label>
            <Button
              variant="secondary"
              size="sm"
              loading={loading}
              loadingLabel="Loading…"
              data-testid="optimize-preview-btn"
              onClick={() => void load(false)}
            >
              Preview compatible history
            </Button>
          </div>
        )}

        {error && (
          <Alert variant="error" data-testid="optimize-error">
            {error}
          </Alert>
        )}

        {preview && !preview.source && (
          <EmptyState
            title="No compatible history"
            description="No completed evaluation of this suite falls in the window."
          />
        )}

        {preview?.source && (
          <div className="space-y-4" data-testid="optimize-preview">
            <p className="text-sm">
              {preview.compatible.length} compatible evaluation
              {preview.compatible.length === 1 ? '' : 's'} · {preview.source.case_ids.length} cases
              · pass threshold {preview.source.pass_threshold}
              {preview.truncated ? ' · history truncated; narrow the window' : ''}
            </p>
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="text-left">
                    <th className="py-1 pr-3">Evaluation</th>
                    <th className="py-1 pr-3">Arm</th>
                    <th className="py-1 pr-3">Passed</th>
                    <th className="py-1 pr-3">Failed</th>
                    <th className="py-1 pr-3">Error</th>
                    <th className="py-1">Missing</th>
                  </tr>
                </thead>
                <tbody>
                  {preview.compatible.map(entry => (
                    <tr
                      key={entry.evaluation_id}
                      data-testid={`optimize-row-${entry.evaluation_id}`}
                    >
                      <td className="py-1 pr-3 font-mono text-xs">{entry.evaluation_id}</td>
                      <td className="py-1 pr-3">{entry.arm}</td>
                      <td className="py-1 pr-3">{entry.counts.passed}</td>
                      <td className="py-1 pr-3">{entry.counts.failed}</td>
                      <td className="py-1 pr-3">{entry.counts.error}</td>
                      <td className="py-1">{entry.counts.missing}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {preview.exclusions.length > 0 && (
              <div>
                <h3 className="text-sm font-medium">Excluded</h3>
                <ul className="mt-1 space-y-1 text-sm text-muted-foreground">
                  {preview.exclusions.map((exclusion, index) => (
                    <li key={`${exclusion.evaluation_id ?? 'restricted'}-${index}`}>
                      {exclusion.evaluation_id && (
                        <span className="font-mono text-xs">{exclusion.evaluation_id} </span>
                      )}
                      {exclusion.message}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {preview.arms.length >= 2 && (
              <div className="flex flex-wrap items-end gap-3">
                {(
                  [
                    ['Reference arm', referenceArm, setReferenceArm, 'optimize-reference'],
                    ['Candidate arm', candidateArm, setCandidateArm, 'optimize-candidate']
                  ] as const
                ).map(([label, value, setValue, testId]) => (
                  <label key={testId} className="flex flex-col gap-1 text-sm">
                    <span className="font-medium">{label}</span>
                    <select
                      className={inputClass}
                      data-testid={testId}
                      value={value}
                      onChange={event => setValue(event.target.value)}
                    >
                      {preview.arms.map(arm => (
                        <option key={arm.arm} value={arm.arm}>
                          {arm.arm} ({arm.count})
                        </option>
                      ))}
                    </select>
                  </label>
                ))}
                <Button
                  variant="secondary"
                  size="sm"
                  loading={loading}
                  loadingLabel="Loading…"
                  disabled={!referenceArm || !candidateArm || referenceArm === candidateArm}
                  data-testid="optimize-paired-btn"
                  onClick={() => void load(true)}
                >
                  Pair outcomes
                </Button>
                {referenceArm === candidateArm && referenceArm && (
                  <span className="text-xs text-muted-foreground">
                    Pick two different arms to pair.
                  </span>
                )}
              </div>
            )}

            {preview.paired && (
              <p className="text-sm" data-testid="optimize-paired-summary">
                {preview.paired.paired_cases} of {preview.paired.cases.length} cases have a
                decidable pair ({preview.paired.reference_arm} vs {preview.paired.candidate_arm}
                ); error and missing outcomes are never counted as failures.
              </p>
            )}

            {reliabilityError && (
              <Alert variant="error" data-testid="optimize-reliability-error">
                {reliabilityError}
              </Alert>
            )}

            {preview.paired && reliability && (
              <OptimizeReliabilityTable summary={reliability} onSort={sortReliability} />
            )}
          </div>
        )}
      </CardBody>
    </Card>
  )
}
