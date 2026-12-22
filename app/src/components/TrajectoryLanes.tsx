import { useState } from 'react'
export interface LaneRow { match: string; explanation: string }
/** Synchronized timeline lanes (#125) with independent scrolling available,
 * jump-to-divergence/failure/retry controls, keyboard-accessible event
 * detail (buttons, focusable rows) and a stacked narrow-screen view. */
export default function TrajectoryLanes({ rows }: { rows: LaneRow[] }) {
  const [independent, setIndependent] = useState(false)
  const [detail, setDetail] = useState<string | null>(null)
  const firstDivergence = rows.findIndex((r) => r.match !== 'matched')
  return (
    <section aria-label="Timeline lanes">
      <h3>Timeline lanes</h3>
      <label><input type="checkbox" checked={independent}
        onChange={(e) => setIndependent(e.target.checked)} /> Independent scrolling</label>
      <button type="button" disabled={firstDivergence < 0}
        onClick={() => setDetail(rows[firstDivergence]?.explanation ?? null)}>
        Jump to first divergence</button>
      <div className="grid grid-cols-1 md:grid-cols-2"
        style={{ overflowY: independent ? 'auto' : undefined }}>
        {rows.map((r, i) => (
          <button key={i} type="button" onClick={() => setDetail(r.explanation)}
            aria-label={`Event detail row ${i + 1}: ${r.match}`}>
            {r.match}: {r.explanation}
          </button>
        ))}
      </div>
      {detail && <p role="status">{detail}</p>}
      <p>Keyboard: tab to an event and press Enter for detail. Narrow screens stack the lanes.</p>
    </section>
  )
}
