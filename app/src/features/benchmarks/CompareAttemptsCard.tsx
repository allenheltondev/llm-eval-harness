/**
 * Compare attempts card (#122): pick two of a benchmark report's trials — by
 * case, arm and trial — and compare the evidence each job recorded.
 *
 * The picker offers only trials the server can load (a job ref); the
 * comparison itself, its flags and its paired conclusion come from
 * `POST /trajectories/compare` via the shared panel, so the wording about
 * trials and evidence lives in one place.
 */

import { useMemo, useState } from 'react'
import { Button, Card, CardBody, CardHeader, Select } from '@readysetcloud/ui'
import type { AttemptRef, BenchmarkReport } from '../../api'
import AttemptComparePanel from '../compare/AttemptComparePanel'
import { compareAttemptOptions } from './benchmarkView'

export default function CompareAttemptsCard({ report }: { report: BenchmarkReport }) {
  const options = useMemo(() => compareAttemptOptions(report), [report])
  const [leftId, setLeftId] = useState('')
  const [rightId, setRightId] = useState('')
  const [pair, setPair] = useState<[AttemptRef, AttemptRef] | null>(null)

  const left = options.find(option => option.ref.id === leftId)
  const right = options.find(option => option.ref.id === rightId)
  const ready = Boolean(left && right && left.ref.id !== right.ref.id)

  function compare() {
    if (!left || !right || left.ref.id === right.ref.id) return
    setPair([left.ref, right.ref])
  }

  return (
    <Card role="region" aria-labelledby="compare-attempts-heading" data-testid="card-compare-attempts">
      <CardHeader className="space-y-2">
        <div>
          <h3 id="compare-attempts-heading" className="text-sm font-semibold">
            Compare attempts
          </h3>
          <p className="text-xs text-muted-foreground">
            Pick two trials by case, arm and trial. Each side shows the task identity, the
            starting revision where the job recorded one, its outcome and its evidence level;
            the pair&apos;s flags say what the two can honestly be compared on.
          </p>
        </div>
      </CardHeader>
      <CardBody className="space-y-4">
        {options.length < 2 ? (
          <p className="text-xs text-muted-foreground" data-testid="compare-attempts-empty">
            At least two finished trials with a job ref are needed to compare attempts.
          </p>
        ) : (
          <>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <Select
                label="Left attempt"
                data-testid="compare-attempts-left"
                value={leftId}
                onChange={event => setLeftId(event.target.value)}
              >
                <option value="">Choose an attempt…</option>
                {options.map(option => (
                  <option key={option.ref.id} value={option.ref.id}>
                    {option.label}
                  </option>
                ))}
              </Select>
              <Select
                label="Right attempt"
                data-testid="compare-attempts-right"
                value={rightId}
                onChange={event => setRightId(event.target.value)}
              >
                <option value="">Choose an attempt…</option>
                {options.map(option => (
                  <option key={option.ref.id} value={option.ref.id}>
                    {option.label}
                  </option>
                ))}
              </Select>
            </div>
            <div>
              <Button
                variant="secondary"
                size="sm"
                data-testid="compare-attempts-btn"
                disabled={!ready}
                onClick={compare}
              >
                Compare attempts
              </Button>
            </div>
          </>
        )}
        {pair && (
          <AttemptComparePanel left={pair[0]} right={pair[1]} onClose={() => setPair(null)} />
        )}
      </CardBody>
    </Card>
  )
}
