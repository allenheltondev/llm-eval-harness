import { useState } from 'react'

export interface CurvePoint {
  label: string
  feasible: boolean
  reasons: { code?: string }[]
  selected_ids: string[]
  case_count: number
  cost_usd: number | null
  runtime_s: number | null
  detection: { detected: number; total: number; rate: number | null }
  missed_regression_ids: string[]
  missed_case_ids: string[]
}

export interface CurveResponse {
  request_id: number
  validation_label: string
  tuned_on_heldout?: boolean
  points: CurvePoint[]
}

type Axis = 'cost_usd' | 'runtime_s'

export function OptimizeCurvePanel({ curve, latestRequestId }: { curve: CurveResponse; latestRequestId: number }) {
  const [axis, setAxis] = useState<Axis>('cost_usd')
  const [selected, setSelected] = useState<string | null>(null)
  if (curve.request_id < latestRequestId) {
    return <section role="status">This result is stale and was ignored.</section>
  }
  const plottable = curve.points.filter(p => p.feasible && p[axis] !== null && p.detection.rate !== null)
  const max = Math.max(1e-9, ...plottable.map(p => p[axis] as number))
  const current = curve.points.find(p => p.label === selected) ?? null
  return (
    <section aria-label="Savings curve">
      <p role="note">{curve.validation_label}</p>
      <label>
        Axis{' '}
        <select value={axis} onChange={e => setAxis(e.target.value as Axis)}>
          <option value="cost_usd">Cost (USD)</option>
          <option value="runtime_s">Serial runtime (s)</option>
        </select>
      </label>
      <svg role="img" aria-label={`Detection rate versus ${axis === 'cost_usd' ? 'cost' : 'runtime'}`} viewBox="0 0 100 100">
        {plottable.map(p => (
          <circle key={p.label} cx={((p[axis] as number) / max) * 90 + 5} cy={95 - (p.detection.rate as number) * 90}
            r={selected === p.label ? 3 : 2} onClick={() => setSelected(p.label)} />
        ))}
      </svg>
      <table>
        <caption>Budget points</caption>
        <thead>
          <tr><th>Point</th><th>Cases</th><th>Cost (USD)</th><th>Runtime (s)</th><th>Detected</th><th>Status</th></tr>
        </thead>
        <tbody>
          {curve.points.map(p => (
            <tr key={p.label} aria-selected={selected === p.label}>
              <td><button type="button" onClick={() => setSelected(p.label)}>{p.label}</button></td>
              <td>{p.case_count}</td>
              <td>{p.cost_usd ?? 'unknown'}</td>
              <td>{p.runtime_s ?? 'unknown'}</td>
              <td>{p.detection.detected}/{p.detection.total}</td>
              <td>{p.feasible ? 'feasible' : `infeasible: ${p.reasons.map(r => r.code).join(', ')}`}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {current && (
        <div aria-label="Selected point">
          <h3>{current.label}</h3>
          <p>Selected cases: {current.selected_ids.join(', ') || 'none'}</p>
          <p>Missed regressions: {current.missed_regression_ids.join(', ') || 'none'}</p>
          <p>Cases that would catch them: {current.missed_case_ids.join(', ') || 'none'}</p>
        </div>
      )}
    </section>
  )
}

export default OptimizeCurvePanel
