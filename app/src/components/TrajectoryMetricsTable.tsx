import type { TrajectoryMetric } from '../api'

/** Side-by-side metric table with deltas (#124). Unavailable is shown as
 * unavailable, never zero; credited-step usage is labelled separately
 * from whole-job usage. */
export default function TrajectoryMetricsTable({ rows }: { rows: TrajectoryMetric[] }) {
  const show = (value: unknown, coverage?: string) =>
    value === null || value === undefined
      ? 'unavailable'
      : `${String(value)}${coverage === 'partial' ? ' (partial)' : ''}`
  return (
    <section aria-label="Metric comparison" className="min-w-0 text-sm">
      <h3 className="font-medium">Metrics</h3>
      <div className="overflow-x-auto">
        <table className="w-full text-left">
          <thead>
            <tr>
              <th className="pr-3">Metric</th>
              <th className="pr-3">Left</th>
              <th className="pr-3">Right</th>
              <th className="pr-3">Delta</th>
              <th>Why</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(row => (
              <tr key={row.metric} data-testid={`trajectory-metric-${row.metric}`}>
                <td className="pr-3">
                  {row.metric} ({row.unit})
                </td>
                <td className="pr-3">{show(row.left, row.coverage?.left)}</td>
                <td className="pr-3">{show(row.right, row.coverage?.right)}</td>
                <td className="pr-3">{show(row.delta)}</td>
                <td>{row.explanation}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-muted-foreground">
        Credited-step rows describe the credited step only, not the whole job.
      </p>
    </section>
  )
}
