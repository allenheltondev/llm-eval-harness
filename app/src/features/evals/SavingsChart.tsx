/**
 * Detection rate against cost or serial runtime, one mark per feasible point
 * with both values known. A plain SVG; the table beside it carries every point,
 * including the ones that cannot be plotted.
 */

import type { OptimizeCurvePoint } from '../../api'
import { formatUsd } from '../../components/cost'
import { formatRate, formatRuntime, pointName } from './curveFormat'

export type CurveAxis = 'cost_usd' | 'runtime_s'

const WIDTH = 480
const HEIGHT = 240
const LEFT = 48
const RIGHT = 16
const TOP = 12
const BOTTOM = 36

export interface SavingsChartProps {
  points: OptimizeCurvePoint[]
  axis: CurveAxis
  selected: string
  onSelect: (label: string) => void
}

export default function SavingsChart({ points, axis, selected, onSelect }: SavingsChartProps) {
  const format = axis === 'cost_usd' ? formatUsd : formatRuntime
  const axisName = axis === 'cost_usd' ? 'Cost' : 'Serial runtime'
  const plotted = points
    .filter(point => point.feasible && point[axis] !== null && point.detection.rate !== null)
    .sort((a, b) => a[axis]! - b[axis]! || a.detection.rate! - b.detection.rate!)
  const unplotted = points.filter(point => !plotted.includes(point))
  const max = Math.max(0, ...plotted.map(point => point[axis]!))
  const x = (value: number) => LEFT + (max ? value / max : 0) * (WIDTH - LEFT - RIGHT)
  const y = (rate: number) => TOP + (1 - rate) * (HEIGHT - TOP - BOTTOM)

  return (
    <figure className="space-y-1">
      <svg
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        className="w-full max-w-xl text-foreground"
        role="group"
        aria-label={`Historical detection against ${axisName.toLowerCase()}`}
      >
        <g stroke="currentColor" strokeOpacity={0.3}>
          <line x1={LEFT} y1={y(0)} x2={WIDTH - RIGHT} y2={y(0)} />
          <line x1={LEFT} y1={y(0)} x2={LEFT} y2={y(1)} />
        </g>
        <g fill="currentColor" fontSize={11}>
          {[0, 0.5, 1].map(rate => (
            <text key={rate} x={LEFT - 6} y={y(rate) + 4} textAnchor="end">
              {formatRate(rate)}
            </text>
          ))}
          <text x={LEFT} y={HEIGHT - 20}>
            {format(0)}
          </text>
          {max > 0 && (
            <text x={WIDTH - RIGHT} y={HEIGHT - 20} textAnchor="end">
              {format(max)}
            </text>
          )}
          <text x={(LEFT + WIDTH - RIGHT) / 2} y={HEIGHT - 4} textAnchor="middle">
            {axisName}
          </text>
        </g>
        <polyline
          fill="none"
          stroke="currentColor"
          strokeOpacity={0.5}
          points={plotted.map(p => `${x(p[axis]!)},${y(p.detection.rate!)}`).join(' ')}
        />
        {plotted.map(point => (
          <circle
            key={point.label}
            data-testid={`curve-mark-${point.label}`}
            className="cursor-pointer"
            cx={x(point[axis]!)}
            cy={y(point.detection.rate!)}
            r={point.label === selected ? 8 : 5}
            fill="currentColor"
            fillOpacity={point.label === selected ? 1 : 0.6}
            role="button"
            tabIndex={0}
            aria-pressed={point.label === selected}
            aria-label={`${pointName(point.label)}: ${format(point[axis])}, ${formatRate(point.detection.rate)} detected`}
            onClick={() => onSelect(point.label)}
            onKeyDown={event => {
              if (event.key !== 'Enter' && event.key !== ' ') return
              event.preventDefault()
              onSelect(point.label)
            }}
          />
        ))}
      </svg>
      {unplotted.length > 0 && (
        <figcaption className="text-xs text-muted-foreground" data-testid="curve-unplotted">
          Not plotted (infeasible or unknown): {unplotted.map(p => pointName(p.label)).join(', ')}.
        </figcaption>
      )}
    </figure>
  )
}
