export interface MetricRow {
  metric: string
  unit: string
  left: unknown
  right: unknown
  delta: number | null
  coverage?: { left: string; right: string }
  explanation: string
}

/** Side-by-side metric table with deltas (#124). Unavailable is shown as
 * unavailable, never zero; credited-step usage is labelled separately
 * from whole-job usage. */
export default function TrajectoryMetricsTable({ rows }: { rows: MetricRow[] }) {
  const show = (value: unknown, coverage?: string) =>
    value === null || value === undefined
      ? 'unavailable'
      : coverage === 'partial'
        ? `${String(value)} (partial)`
        : String(value)
  return (
    <section aria-label="Metric comparison" className="space-y-2 text-sm">
      <h3 className="font-medium">Metrics</h3>
      {/* Focusable so that the keyboard can scroll it on a narrow screen. */}
      <div className="overflow-x-auto" tabIndex={0} role="region" aria-label="Metrics table">
        <table className="w-full text-left">
          <thead>
            <tr>
              <th>Metric</th>
              <th>Left</th>
              <th>Right</th>
              <th>Delta</th>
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
                <td className="min-w-48">{row.explanation}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p>Credited-step rows describe the credited step only, not the whole job.</p>
    </section>
  )
}
