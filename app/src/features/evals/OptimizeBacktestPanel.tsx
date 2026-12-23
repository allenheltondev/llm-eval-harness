/** Backtest results for a budgeted selection (#118). Always labelled an estimate. */

export interface BacktestLink {
  evaluation_id: string | null
  link?: string | null
  reason?: string
}

export interface BacktestResult {
  split_at: string
  training: { count: number; from: string | null; to: string | null }
  heldout: { count: number; from: string | null; to: string | null }
  feasible: boolean
  selection: string[]
  reasons: { code: string; message?: string }[]
  exclusions: BacktestLink[]
  heldout_results: {
    regressions_total: number
    detected: number
    missed: number
    detection_rate: number | null
    detected_comparison_ids: string[]
    missed_comparison_ids: string[]
    missed_links: BacktestLink[]
  }
  label: string
}

export interface OptimizeBacktestPanelProps {
  splitAt: string
  onSplitChange: (value: string) => void
  result: BacktestResult | null
}

function range(side: { from: string | null; to: string | null }) {
  return side.from ? `${side.from} to ${side.to}` : 'no comparisons'
}

function EvalLink({ id, href }: { id: string | null; href?: string | null }) {
  return id && href ? <a href={href}>{id}</a> : <span>{id ?? 'restricted'}</span>
}

export default function OptimizeBacktestPanel({ splitAt, onSplitChange, result }: OptimizeBacktestPanelProps) {
  const held = result?.heldout_results
  return (
    <section aria-labelledby="backtest-heading">
      <h3 id="backtest-heading">Backtest on unseen history</h3>
      <label>
        Split date
        <input type="datetime-local" value={splitAt} onChange={e => onSplitChange(e.target.value)} />
      </label>
      {result && held && (
        <>
          <p role="note">Estimate: {result.label}. Not a guarantee of future detection.</p>
          <p>Training: {result.training.count} comparisons, {range(result.training)}</p>
          <p>Held-out: {result.heldout.count} comparisons, {range(result.heldout)}</p>
          {!result.feasible && result.reasons.map(r => <p key={r.code} role="alert">{r.message ?? r.code}</p>)}
          <p>
            Detected {held.detected} of {held.regressions_total} held-out regressions (estimated rate:{' '}
            {held.detection_rate === null ? 'n/a, no held-out regressions' : `${Math.round(held.detection_rate * 100)}%`})
          </p>
          <h4>Misses</h4>
          <ul>{held.missed_links.map(m => <li key={m.evaluation_id}><EvalLink id={m.evaluation_id} href={m.link} /></li>)}</ul>
          <h4>Exclusions</h4>
          <ul>
            {result.exclusions.map((e, i) => (
              <li key={i}><EvalLink id={e.evaluation_id} href={e.link} /> ({e.reason})</li>
            ))}
          </ul>
        </>
      )}
    </section>
  )
}
