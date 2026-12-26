import type { TrajectoryMetricRow } from '../api'

/** Side-by-side metric table with deltas (#124). Unavailable is shown as
 * unavailable, never zero; credited-step usage is labelled separately
 * from whole-job usage. */
export default function TrajectoryMetricsTable({ rows }: { rows: TrajectoryMetricRow[] }) {
  const show = (v: unknown) => (v === null || v === undefined ? 'unavailable' : String(v))
  return (
    <section aria-label="Metric comparison" className="min-w-0 space-y-2 text-sm">
      <h3 className="font-medium">Metrics</h3>
      <p className="text-muted-foreground">
        Metrics cover each whole attempt; filters narrow the timeline only.
      </p>
      {/* Focusable so the columns a narrow screen cuts off can be scrolled to by keyboard. */}
      <div className="overflow-x-auto" tabIndex={0} role="group" aria-label="Metric table">
        <table className="w-full">
          <thead>
            <tr className="text-left">
              <th>Metric</th>
              <th>Left</th>
              <th>Right</th>
              <th>Delta</th>
              <th>Coverage (left / right)</th>
              <th>Why</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.metric} data-testid={`trajectory-metric-${r.metric}`}>
                <td className="pr-3">
                  {r.metric} ({r.unit})
                </td>
                <td className="pr-3">{show(r.left)}</td>
                <td className="pr-3">{show(r.right)}</td>
                <td className="pr-3">{show(r.delta)}</td>
                <td className="pr-3">
                  {r.coverage ? `${r.coverage.left} / ${r.coverage.right}` : ''}
                </td>
                <td>{r.explanation}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p>Credited-step rows describe the credited step only, not the whole job.</p>
    </section>
  )
}
