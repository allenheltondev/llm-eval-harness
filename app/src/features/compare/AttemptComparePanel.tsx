/**
 * Fetches one attempt comparison (#122) and renders it.
 *
 * The two attempts are named by reference — a native run id or an Updraft
 * job ref (`{stack}#{jobId}`) — and the server loads the stored documents,
 * so the access check runs against what the store recorded. A 403
 * `trajectory_restricted` surfaces as the server's own message, which names
 * only the side, never the attempt.
 */

import { useEffect, useState } from 'react'
import { Alert, SkeletonLoader } from '@readysetcloud/ui'
import { api } from '../../api'
import type { AttemptComparison, AttemptRef } from '../../api'
import AttemptCompareView from './AttemptCompareView'

export interface AttemptComparePanelProps {
  left: AttemptRef
  right: AttemptRef
  onClose?: () => void
}

export default function AttemptComparePanel({ left, right, onClose }: AttemptComparePanelProps) {
  const [comparison, setComparison] = useState<AttemptComparison | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)

  // The ref's scalar fields, not the object: parents pass inline objects, and
  // the comparison only changes when one of these does.
  const leftSource = left.source
  const leftId = left.id
  const rightSource = right.source
  const rightId = right.id

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError(null)
    setComparison(null)
    api.trajectories
      .compare({
        left: { source: leftSource, id: leftId },
        right: { source: rightSource, id: rightId }
      })
      .then(result => {
        if (cancelled) return
        setComparison(result)
      })
      .catch((err: unknown) => {
        if (cancelled) return
        setError(err instanceof Error ? err.message : 'The comparison could not be loaded')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [leftSource, leftId, rightSource, rightId])

  if (loading) {
    return (
      <div data-testid="attempt-compare-loading">
        <span className="sr-only" role="status">
          Loading comparison…
        </span>
        <SkeletonLoader count={2} />
      </div>
    )
  }

  if (error) {
    return (
      <Alert variant="error" data-testid="attempt-compare-error">
        {error}
      </Alert>
    )
  }

  if (!comparison) return null

  return (
    <div data-testid="attempt-compare-panel">
      <AttemptCompareView comparison={comparison} onClose={onClose} />
    </div>
  )
}
