/**
 * Side-by-side comparison of exactly two runs.
 *
 * First whether the two are attempts at one task, and what the evidence each
 * left allows (`AttemptComparison`, shared with Benchmarks); then both runs in
 * full. No diff library — the two `RunDetailView`s render in aligned columns and
 * this component just decides, from the cached detail rows, which top-level
 * fields differ so `RunDetailView` can ring-highlight them.
 */

import { Button, Card, CardBody, CardHeader } from '@readysetcloud/ui'
import { useHistoryStore } from '../../stores'
import type { RunDetail, RunMetrics } from '../../api'
import AttemptComparison from '../trajectory/AttemptComparison'
import RunDetailView, { type RunDetailHighlight } from './RunDetailView'

export interface CompareViewProps {
  runIds: [string, string]
  onClose?: () => void
}

const METRIC_KEYS: Array<keyof RunMetrics> = [
  'input_tokens',
  'output_tokens',
  'total_tokens',
  'latency_ms',
  'cycle_count',
  'cost_usd'
]

function diffHighlight(a: RunDetail | undefined, b: RunDetail | undefined): RunDetailHighlight {
  if (!a || !b) return {}
  const metrics: Partial<Record<keyof RunMetrics, boolean>> = {}
  for (const key of METRIC_KEYS) {
    if ((a.metrics?.[key] ?? null) !== (b.metrics?.[key] ?? null)) metrics[key] = true
  }
  return {
    model_id: a.model_id !== b.model_id,
    status: a.status !== b.status,
    metrics
  }
}

export default function CompareView({ runIds, onClose }: CompareViewProps) {
  const [leftId, rightId] = runIds
  const details = useHistoryStore(state => state.details)
  const left = details[leftId]
  const right = details[rightId]

  const highlight = diffHighlight(left, right)

  return (
    <section aria-labelledby="compare-view-heading" data-testid="compare-view">
      <Card>
        <CardHeader className="flex items-center justify-between gap-3">
          <h2 id="compare-view-heading" className="card-title">
            Compare attempts
          </h2>
          {onClose && (
            <Button variant="ghost" size="sm" onClick={onClose} data-testid="compare-close-btn">
              Close compare
            </Button>
          )}
        </CardHeader>
        <CardBody className="space-y-4">
          <AttemptComparison
            left={{ source: 'native_run', id: leftId }}
            right={{ source: 'native_run', id: rightId }}
          />
          <h3 className="text-sm font-semibold">Both runs in full</h3>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <RunDetailView runId={leftId} highlight={highlight} />
            <RunDetailView runId={rightId} highlight={highlight} />
          </div>
        </CardBody>
      </Card>
    </section>
  )
}
