import { useRef, useState } from 'react'

export interface TimelineEvent {
  id?: string | number; type?: string; kind?: string; target?: string
  status?: string; error?: string
}
export interface TimelineRow {
  left: TimelineEvent | null; right: TimelineEvent | null
  match: 'matched' | 'left_only' | 'right_only'
  key: [string, string | null]; ambiguous: boolean; explanation: string
}
export interface TimelineAlignment {
  rows: TimelineRow[]; first_divergence_index: number | null
  jumps: { first_divergence: number[]; failures: number[]; retries: number[] }
  summary_only: boolean; explanation: string
  bounded: { truncated: boolean; limit: number; left_total: number; right_total: number }
}

const label = (e: TimelineEvent) => `${e.type ?? e.kind ?? 'event'}${e.target ? ` ${e.target}` : ''}`

/** Synchronized two-lane timeline (#125). Lanes scroll together unless the
 * toggle is on; below 640px the lanes stack. Events are buttons, so detail
 * is reachable by keyboard. */
export default function TrajectoryTimeline({ alignment }: { alignment: TimelineAlignment }) {
  const [independent, setIndependent] = useState(false)
  const [selected, setSelected] = useState<{ row: number; side: 'left' | 'right' } | null>(null)
  const refs = useRef<Record<number, HTMLDivElement | null>>({})
  const jump = (rows: number[], from: number) => {
    const next = rows.find(r => r > from) ?? rows[0]
    if (next === undefined) return
    setSelected(null)
    const el = refs.current[next]
    el?.scrollIntoView?.({ block: 'center' })
    el?.querySelector('button')?.focus()
  }
  const { rows, jumps, bounded } = alignment
  const current = selected?.row ?? -1
  const detail = selected ? rows[selected.row]?.[selected.side] : null

  const cell = (row: TimelineRow, i: number, side: 'left' | 'right') => {
    const e = row[side]
    if (!e) return <span aria-hidden="true">—</span>
    return (
      <button type="button" aria-pressed={selected?.row === i && selected.side === side}
        onClick={() => setSelected({ row: i, side })}>{label(e)}</button>
    )
  }

  return (
    <section aria-label="Trajectory timeline">
      <h3>Timeline</h3>
      <p>{alignment.explanation}</p>
      <div role="toolbar" aria-label="Timeline navigation">
        <button type="button" disabled={!jumps.first_divergence.length}
          onClick={() => jump(jumps.first_divergence, -1)}>First divergence</button>
        <button type="button" disabled={!jumps.failures.length}
          onClick={() => jump(jumps.failures, current)}>Next failure</button>
        <button type="button" disabled={!jumps.retries.length}
          onClick={() => jump(jumps.retries, current)}>Next retry</button>
        <label>
          <input type="checkbox" checked={independent}
            onChange={e => setIndependent(e.target.checked)} /> Scroll lanes independently
        </label>
      </div>
      {bounded.truncated && (
        <p role="note">Showing the first {bounded.limit} events per lane
          (left {bounded.left_total}, right {bounded.right_total}).</p>
      )}
      <style>{`.traj-lanes{display:grid;grid-template-columns:1fr 1fr;gap:.5rem;max-height:24rem;overflow:auto}
.traj-lanes.independent{overflow:visible}
.traj-lanes.independent .traj-lane{max-height:24rem;overflow:auto}
.traj-row{display:contents}
@media (max-width:640px){.traj-lanes{grid-template-columns:1fr}}`}</style>
      <div className={`traj-lanes${independent ? ' independent' : ''}`}>
        {independent ? (
          ['left', 'right'].map(side => (
            <div className="traj-lane" key={side} role="list" aria-label={`${side} lane`}>
              {rows.map((r, i) => r[side as 'left' | 'right'] && (
                <div key={i} role="listitem">{cell(r, i, side as 'left' | 'right')}</div>
              ))}
            </div>
          ))
        ) : (
          rows.map((r, i) => (
            <div className="traj-row" key={i} ref={el => { refs.current[i] = el }}
              data-match={r.match}>
              <div>{cell(r, i, 'left')}</div>
              <div>{cell(r, i, 'right')}</div>
            </div>
          ))
        )}
      </div>
      {detail && (
        <aside aria-label="Event detail">
          <h4>{label(detail)}</h4>
          <p>{rows[selected!.row].explanation}</p>
          <dl>
            <dt>Status</dt><dd>{detail.status ?? 'unknown'}</dd>
            {detail.error && (<><dt>Error</dt><dd>{detail.error}</dd></>)}
          </dl>
          <button type="button" onClick={() => setSelected(null)}>Close</button>
        </aside>
      )}
    </section>
  )
}
