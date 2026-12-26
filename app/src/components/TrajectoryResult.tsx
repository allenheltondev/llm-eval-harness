/**
 * The evidence below a compared pair: attached traces (#123), aligned timelines
 * (#125), filter and export (#126) and metrics (#124), all from one server
 * analysis so the screen and the downloads agree.
 */

import { useEffect, useState } from 'react'
import { Alert } from '@readysetcloud/ui'
import { api } from '../api'
import type { TrajectoryAnalysis, TrajectoryAnalysisRequest, TrajectoryExport } from '../api'
import TrajectoryTraceAttach, { type AttachedTrace } from './TrajectoryTraceAttach'
import TrajectoryMetricsTable from './TrajectoryMetricsTable'
import TrajectoryLanes from './TrajectoryLanes'
import TrajectoryFilterExport, { type TrajectoryFilters } from './TrajectoryFilterExport'

type Traces = { left: AttachedTrace | null; right: AttachedTrace | null }

function download({ filename, media_type, content }: TrajectoryExport) {
  const url = URL.createObjectURL(new Blob([content], { type: media_type }))
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  URL.revokeObjectURL(url)
}

const message = (caught: unknown) => (caught instanceof Error ? caught.message : String(caught))

export default function TrajectoryResult({
  request,
  traces,
  filters,
  onTraces,
  onFilters,
  onSwap
}: {
  request: TrajectoryAnalysisRequest
  traces: Traces
  filters: TrajectoryFilters
  onTraces: (traces: Traces) => void
  onFilters: (filters: TrajectoryFilters) => void
  onSwap: () => void
}) {
  const [analysis, setAnalysis] = useState<TrajectoryAnalysis | null>(null)
  const [error, setError] = useState<string | null>(null)

  const requestKey = JSON.stringify(request)
  useEffect(() => {
    // A slower, older answer must not replace a newer one.
    let stale = false
    setError(null)
    api.benchmarks
      .trajectoryAnalysis(JSON.parse(requestKey) as TrajectoryAnalysisRequest)
      .then(next => {
        if (!stale) setAnalysis(next)
      })
      .catch(caught => {
        if (stale) return
        setAnalysis(null)
        setError(message(caught))
      })
    return () => {
      stale = true
    }
  }, [requestKey])

  async function onExport(format: 'json' | 'html') {
    setError(null)
    try {
      download(await api.benchmarks.trajectoryExport({ ...request, format }))
    } catch (caught) {
      setError(message(caught))
    }
  }

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        {(['left', 'right'] as const).map(side => (
          <TrajectoryTraceAttach
            key={side}
            side={side}
            trace={traces[side]}
            report={analysis?.attachments[side] ?? null}
            onAttach={trace => onTraces({ ...traces, [side]: trace })}
            onRemove={() => onTraces({ ...traces, [side]: null })}
          />
        ))}
      </div>
      <TrajectoryFilterExport
        applied={filters}
        counts={analysis?.counts ?? null}
        onApply={onFilters}
        onSwap={onSwap}
        onExport={format => void onExport(format)}
      />
      {error && (
        <Alert variant="error" data-testid="trajectory-analysis-error">
          {error}
        </Alert>
      )}
      {analysis && (
        <>
          <p className="text-sm" data-testid="trajectory-evidence">
            Timeline evidence: left {analysis.evidence.left}; right {analysis.evidence.right}.
          </p>
          <TrajectoryLanes timeline={analysis.timeline} />
          <TrajectoryMetricsTable rows={analysis.metrics} />
        </>
      )}
    </div>
  )
}
