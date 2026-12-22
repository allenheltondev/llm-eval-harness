export interface MetricRow {
  metric: string; unit: string; left: unknown; right: unknown
  delta: number | null; explanation: string
}
/** Side-by-side metric table with deltas (#124). Unavailable is shown as
 * unavailable, never zero; credited-step usage is labelled separately
 * from whole-job usage. */
export default function TrajectoryMetricsTable({ rows }: { rows: MetricRow[] }) {
  const show = (v: unknown) => (v === null || v === undefined ? 'unavailable' : String(v))
  return (
    <section aria-label="Metric comparison">
      <h3>Metrics</h3>
      <table>
        <thead><tr><th>Metric</th><th>Left</th><th>Right</th><th>Delta</th><th>Why</th></tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.metric}><td>{r.metric} ({r.unit})</td><td>{show(r.left)}</td>
              <td>{show(r.right)}</td><td>{show(r.delta)}</td><td>{r.explanation}</td></tr>
          ))}
        </tbody>
      </table>
      <p>Credited-step rows describe the credited step only, not the whole job.</p>
    </section>
  )
}
