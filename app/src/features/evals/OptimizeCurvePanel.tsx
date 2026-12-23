import { useState } from 'react';

export interface CurvePoint {
  label: string;
  feasible: boolean;
  reasons: { code: string }[];
  selected_ids: string[];
  case_count: number;
  cost_usd: number | null;
  runtime_s: number | null;
  detection: { detected: number; total: number; rate: number | null };
  missed_regression_ids: string[];
  missed_case_ids: string[];
}

export interface CurveResponse {
  points: CurvePoint[];
  request_id: number;
  validation_label: string;
  is_independent_validation: boolean;
}

export function acceptCurveResponse(response: { request_id: number }, latestRequestId: number) {
  return response.request_id >= latestRequestId;
}

export type CurveMetric = 'cost_usd' | 'runtime_s';

const fmt = (v: number | null) => (v === null ? 'unknown' : String(v));
const pct = (r: number | null) => (r === null ? 'n/a' : `${Math.round(r * 100)}%`);

interface Props {
  curve: CurveResponse;
  latestRequestId?: number;
  onPinsChange?: (pins: string[], point: CurvePoint) => void;
}

export function OptimizeCurvePanel({ curve, latestRequestId = curve.request_id, onPinsChange }: Props) {
  const [metric, setMetric] = useState<CurveMetric>('cost_usd');
  const [selected, setSelected] = useState<string>('full_suite');
  const [pins, setPins] = useState<string[]>([]);
  if (!acceptCurveResponse(curve, latestRequestId)) {
    return <section role="status">This response is stale and was ignored.</section>;
  }
  const point = curve.points.find((p) => p.label === selected) ?? curve.points[curve.points.length - 1];
  const togglePin = (id: string) => {
    const next = pins.includes(id) ? pins.filter((p) => p !== id) : [...pins, id];
    setPins(next);
    onPinsChange?.(next, point);
  };
  const plotted = curve.points.filter((p) => p.feasible && p[metric] !== null && p.detection.rate !== null);
  const max = Math.max(1, ...plotted.map((p) => p[metric] as number));
  return (
    <section aria-label="Savings curve">
      <p>{curve.validation_label}</p>
      <label>
        Axis
        <select value={metric} onChange={(e) => setMetric(e.target.value as CurveMetric)}>
          <option value="cost_usd">Cost (USD)</option>
          <option value="runtime_s">Serial runtime (s)</option>
        </select>
      </label>
      <svg role="img" aria-label={`Historical detection against ${metric}`} viewBox="0 0 100 100">
        {plotted.map((p) => (
          <circle
            key={p.label}
            cx={((p[metric] as number) / max) * 90 + 5}
            cy={95 - (p.detection.rate as number) * 90}
            r={p.label === point.label ? 3 : 2}
          />
        ))}
      </svg>
      <table>
        <caption>Savings curve data</caption>
        <thead>
          <tr>
            <th>Point</th><th>Feasible</th><th>Cases</th><th>Cost (USD)</th><th>Runtime (s)</th><th>Detection</th>
          </tr>
        </thead>
        <tbody>
          {curve.points.map((p) => (
            <tr key={p.label} aria-selected={p.label === point.label}>
              <th scope="row">
                <button type="button" onClick={() => setSelected(p.label)}>{p.label}</button>
              </th>
              <td>{p.feasible ? 'yes' : `no: ${p.reasons.map((r) => r.code).join(', ')}`}</td>
              <td>{p.case_count}</td>
              <td>{fmt(p.cost_usd)}</td>
              <td>{fmt(p.runtime_s)}</td>
              <td>{p.detection.detected}/{p.detection.total} ({pct(p.detection.rate)})</td>
            </tr>
          ))}
        </tbody>
      </table>
      <h3>{point.label}</h3>
      <p>Missed regressions: {point.missed_regression_ids.join(', ') || 'none'}</p>
      <p>Cases that would catch them: {point.missed_case_ids.join(', ') || 'none'}</p>
      <ul>
        {point.selected_ids.map((id) => (
          <li key={id}>
            <label>
              <input type="checkbox" checked={pins.includes(id)} onChange={() => togglePin(id)} />
              Pin {id}
            </label>
          </li>
        ))}
      </ul>
    </section>
  );
}
