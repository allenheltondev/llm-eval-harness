/**
 * Optimize: pick a suite and a date window, preview which past evaluations are
 * compatible (same cases, rubric and pass threshold as the latest one), see what
 * was left out and why, and choose the reference and candidate arms whose
 * outcomes are paired case by case.
 *
 * Reads `GET /evaluations/optimize/history`, a pure function of stored results.
 */

import { useState, type FormEvent } from 'react'
import { Alert, Button, Card, CardBody, CardHeader } from '@readysetcloud/ui'
import { api } from '../../api'
import type { OptimizeExclusionReason, OptimizeHistory } from '../../api'

const REASON_LABELS: Record<OptimizeExclusionReason, string> = {
  restricted: 'Restricted',
  not_suite: 'Not a suite evaluation',
  different_suite: 'Different suite',
  outside_window: 'Outside the date window',
  incomplete: 'Not completed',
  malformed: 'Unreadable',
  incompatible_case_definition: 'Cases differ',
  incompatible_rubric: 'Rubric differs',
  incompatible_threshold: 'Pass threshold differs'
}

const FIELD = 'w-full rounded border border-border bg-background px-2 py-1 text-sm'

interface OptimizePanelProps {
  /** Suite names to offer; the box also accepts any other name. */
  suiteNames?: string[]
  onClose: () => void
}

export default function OptimizePanel({ suiteNames = [], onClose }: OptimizePanelProps) {
  const [suite, setSuite] = useState(suiteNames[0] ?? '')
  const [since, setSince] = useState('')
  const [until, setUntil] = useState('')
  const [reference, setReference] = useState('')
  const [candidate, setCandidate] = useState('')
  const [history, setHistory] = useState<OptimizeHistory | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  function load(referenceArm: string, candidateArm: string) {
    setLoading(true)
    setError(null)
    api.evaluations
      .optimizeHistory({
        suite: suite.trim(),
        since: since ? new Date(since).toISOString() : undefined,
        until: until ? new Date(`${until}T23:59:59.999`).toISOString() : undefined,
        referenceArm: referenceArm || undefined,
        candidateArm: candidateArm || undefined
      })
      .then(setHistory)
      .catch((failure: unknown) => {
        setError(failure instanceof Error ? failure.message : String(failure))
      })
      .finally(() => setLoading(false))
  }

  function preview(event: FormEvent) {
    event.preventDefault()
    if (!suite.trim()) return
    setReference('')
    setCandidate('')
    load('', '')
  }

  function select(nextReference: string, nextCandidate: string) {
    setReference(nextReference)
    setCandidate(nextCandidate)
    // One arm alone is not a pairing; wait for the other.
    if (nextReference && nextCandidate) load(nextReference, nextCandidate)
  }

  return (
    <Card role="region" aria-labelledby="optimize-heading" data-testid="optimize-panel">
      <CardHeader>
        <div className="flex items-center justify-between gap-3">
          <h2 id="optimize-heading" className="card-title">
            Optimize
          </h2>
          <Button variant="secondary" size="sm" onClick={onClose} data-testid="optimize-close">
            Close
          </Button>
        </div>
      </CardHeader>
      <CardBody>
        <form className="flex flex-wrap items-end gap-3" onSubmit={preview}>
          <label className="text-xs font-medium text-muted-foreground">
            Source suite
            <input
              className={FIELD}
              list="optimize-suites"
              value={suite}
              onChange={event => setSuite(event.target.value)}
              data-testid="optimize-suite"
            />
            <datalist id="optimize-suites">
              {suiteNames.map(name => (
                <option key={name} value={name} />
              ))}
            </datalist>
          </label>
          <label className="text-xs font-medium text-muted-foreground">
            From
            <input
              type="date"
              className={FIELD}
              value={since}
              onChange={event => setSince(event.target.value)}
              data-testid="optimize-since"
            />
          </label>
          <label className="text-xs font-medium text-muted-foreground">
            To
            <input
              type="date"
              className={FIELD}
              value={until}
              onChange={event => setUntil(event.target.value)}
              data-testid="optimize-until"
            />
          </label>
          <Button
            type="submit"
            size="sm"
            disabled={loading || !suite.trim()}
            data-testid="optimize-preview"
          >
            Preview history
          </Button>
        </form>

        {error && (
          <Alert variant="error" data-testid="optimize-error">
            {error}
          </Alert>
        )}

        {history && (
          <div className="mt-4 space-y-4" data-testid="optimize-result">
            {history.source ? (
              <p className="text-sm text-muted-foreground" data-testid="optimize-source">
                Compared with the latest completed evaluation,{' '}
                <span className="font-mono">{history.source.canonical_evaluation_id}</span>:{' '}
                {history.source.case_ids.length} cases, pass threshold{' '}
                {history.source.pass_threshold}.
              </p>
            ) : (
              <p className="text-sm text-muted-foreground" data-testid="optimize-empty">
                No completed evaluation of this suite in the window.
              </p>
            )}

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label className="text-xs font-medium text-muted-foreground">
                Reference arm
                <select
                  className={FIELD}
                  value={reference}
                  onChange={event => select(event.target.value, candidate)}
                  data-testid="optimize-reference"
                >
                  <option value="">Select an arm…</option>
                  {history.arms.map(arm => (
                    <option key={arm.arm} value={arm.arm}>
                      {arm.arm} ({arm.count})
                    </option>
                  ))}
                </select>
              </label>
              <label className="text-xs font-medium text-muted-foreground">
                Candidate arm
                <select
                  className={FIELD}
                  value={candidate}
                  onChange={event => select(reference, event.target.value)}
                  data-testid="optimize-candidate"
                >
                  <option value="">Select an arm…</option>
                  {history.arms.map(arm => (
                    <option key={arm.arm} value={arm.arm}>
                      {arm.arm} ({arm.count})
                    </option>
                  ))}
                </select>
              </label>
            </div>

            <section aria-label="Compatible evaluations">
              <h3 className="text-sm font-semibold">
                Compatible evaluations ({history.compatible.length})
              </h3>
              <ul className="divide-y divide-border text-sm" data-testid="optimize-compatible">
                {history.compatible.map(row => (
                  <li key={row.evaluation_id} className="flex flex-wrap gap-3 py-1">
                    <span className="font-mono">{row.evaluation_id}</span>
                    <span>{row.arm}</span>
                    <span className="text-muted-foreground">
                      {new Date(row.ts).toLocaleString()}
                    </span>
                    <span>
                      {row.counts.passed} passed, {row.counts.failed} failed, {row.counts.error}{' '}
                      errors, {row.counts.missing} missing
                    </span>
                  </li>
                ))}
              </ul>
            </section>

            <section aria-label="Exclusions">
              <h3 className="text-sm font-semibold">Excluded ({history.exclusions.length})</h3>
              <ul className="divide-y divide-border text-sm" data-testid="optimize-exclusions">
                {history.exclusions.map((row, index) => (
                  <li key={`${row.evaluation_id ?? 'restricted'}-${index}`} className="py-1">
                    <span className="font-medium">{REASON_LABELS[row.reason] ?? row.reason}</span>
                    {row.evaluation_id && (
                      <span className="ml-2 font-mono">{row.evaluation_id}</span>
                    )}
                    <span className="ml-2 text-muted-foreground">{row.message}</span>
                  </li>
                ))}
              </ul>
            </section>

            {history.paired && (
              <section aria-label="Paired cases" data-testid="optimize-paired">
                <h3 className="text-sm font-semibold">
                  Paired cases: {history.paired.paired_cases} of {history.paired.cases.length}
                </h3>
                <table className="w-full text-sm">
                  <thead>
                    <tr className="text-left text-xs text-muted-foreground">
                      <th>Case</th>
                      <th>{history.paired.reference_arm}</th>
                      <th>{history.paired.candidate_arm}</th>
                      <th>Paired</th>
                    </tr>
                  </thead>
                  <tbody>
                    {history.paired.cases.map(row => (
                      <tr key={row.id} data-testid={`optimize-case-${row.id}`}>
                        <td className="font-mono">{row.id}</td>
                        <td>{row.reference.map(c => c.outcome).join(', ') || 'missing'}</td>
                        <td>{row.candidate.map(c => c.outcome).join(', ') || 'missing'}</td>
                        <td>{row.paired ? 'Yes' : 'No'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </section>
            )}
          </div>
        )}
      </CardBody>
    </Card>
  )
}
