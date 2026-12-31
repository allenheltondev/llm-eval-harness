/**
 * The Benchmarks tab's charts, drawn as plain SVG at the container's real width
 * (so text stays readable on a phone) in the `.bench-viz` color roles.
 *
 * Every mark shows a tooltip on hover and on keyboard focus; every chart also
 * labels what matters directly, and the card around it offers the same numbers
 * as a table, so no value is reachable only by hovering or only by color.
 */

import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import type { CellStatus, Matrix } from './benchmarkView'
import { pct, ticks } from './benchmarkView'

/* -------------------------------------------------------------------------- */
/* Shared pieces                                                              */
/* -------------------------------------------------------------------------- */

const INK = 'rgb(var(--foreground))'
const INK_2 = 'rgb(var(--muted-foreground))'
const GRID = 'rgb(var(--border))'
const SURFACE = 'rgb(var(--surface))'

/** A family slot's color; `null` (no family, or past the slots) is neutral. */
export function familyColor(slot: number | null): string {
  return slot === null ? 'var(--viz-family-none)' : `var(--viz-family-${slot})`
}

export const STATUS_STYLE: Record<CellStatus, { color: string; glyph: string; label: string }> = {
  pass: { color: 'var(--viz-pass)', glyph: '✓', label: 'Passed' },
  fail: { color: 'var(--viz-fail)', glyph: '✕', label: 'Failed' },
  tie: { color: 'var(--viz-pending)', glyph: '=', label: 'Tied trials' },
  error: { color: 'var(--viz-error)', glyph: '!', label: 'Not graded' },
  pending: { color: 'var(--viz-pending)', glyph: '…', label: 'Pending' },
  excluded: { color: 'var(--viz-pending)', glyph: '–', label: 'Excluded' },
  missing: { color: 'transparent', glyph: '', label: 'No job' }
}

/** The width of the element `ref` is on, kept current as it resizes. */
function useWidth(fallback = 640) {
  const ref = useRef<HTMLDivElement>(null)
  const [width, setWidth] = useState(fallback)
  useLayoutEffect(() => {
    const element = ref.current
    if (!element) return
    const measure = () => {
      const measured = element.getBoundingClientRect().width
      if (measured > 0) setWidth(measured)
    }
    measure()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => observer.disconnect()
  }, [])
  return { ref, width }
}

interface Tip {
  x: number
  y: number
  content: ReactNode
}

/** A tooltip layer: marks call `show` on hover/focus and `hide` on leave/blur. */
function useTooltip() {
  const [tip, setTip] = useState<Tip | null>(null)
  const handlers = (x: number, y: number, content: ReactNode) => ({
    onMouseEnter: () => setTip({ x, y, content }),
    onMouseLeave: () => setTip(null),
    onFocus: () => setTip({ x, y, content }),
    onBlur: () => setTip(null),
    tabIndex: 0
  })
  const layer = tip ? (
    <div
      role="tooltip"
      className="pointer-events-none absolute z-10 max-w-[16rem] -translate-x-1/2 -translate-y-full rounded border border-border bg-surface px-2 py-1 text-xs shadow-medium"
      style={{ left: tip.x, top: tip.y - 8 }}
    >
      {tip.content}
    </div>
  ) : null
  return { handlers, layer }
}

/** How wide the annotation column is: the longest annotation, within reason for the width. */
function annotationWidth(annotations: string[], width: number): number {
  const longest = Math.max(0, ...annotations.map(text => text.length))
  return Math.min(Math.max(40, Math.ceil(longest * 6.8) + 16), Math.round(width * 0.4))
}

/** How wide the label column is: the longest label, within reason for the width. */
function labelWidth(labels: string[], width: number): number {
  const longest = Math.max(0, ...labels.map(label => label.length))
  return Math.min(Math.max(64, longest * 7 + 12), Math.round(width * 0.38))
}

/* -------------------------------------------------------------------------- */
/* Dot + interval rows                                                        */
/* -------------------------------------------------------------------------- */

export interface IntervalRow {
  key: string
  label: string
  value: number | null
  low: number | null
  high: number | null
  slot: number | null
  /** Shown at the row's right edge. */
  annotation: string
  /** Hollow dot: the estimate rests on little (a small sample, or not distinguishable). */
  hollow?: boolean
  tooltip: ReactNode
}

/**
 * One row per arm: a dot at the estimate and a hairline across its interval, on a
 * shared horizontal axis. `domain` defaults to [0, 1]; a signed domain draws the
 * zero line heavier, for differences.
 */
export function IntervalChart({
  rows,
  domain = [0, 1],
  format = (value: number) => pct(value),
  tickValues: givenTicks,
  ariaLabel
}: {
  rows: IntervalRow[]
  domain?: [number, number]
  format?: (value: number) => string
  /** Axis ticks; by default round values across the domain. */
  tickValues?: number[]
  ariaLabel: string
}) {
  const { ref, width } = useWidth()
  const { handlers, layer } = useTooltip()
  const rowHeight = 30
  const top = 8
  const axis = 22
  const left = labelWidth(
    rows.map(row => row.label),
    width
  )
  const right = annotationWidth(
    rows.map(row => row.annotation),
    width
  )
  const plot = Math.max(40, width - left - right)
  const height = top + rows.length * rowHeight + axis
  const [min, max] = domain
  const x = (value: number) => left + ((value - min) / (max - min || 1)) * plot
  const tickValues = givenTicks ?? signedTicks(min, max, plot < 220 ? 2 : 4)

  return (
    <div ref={ref} className="relative">
      <svg width={width} height={height} role="img" aria-label={ariaLabel} className="block">
        {tickValues.map(tick => (
          <g key={tick}>
            <line
              x1={x(tick)}
              x2={x(tick)}
              y1={top}
              y2={height - axis}
              stroke={tick === 0 && min < 0 ? INK_2 : GRID}
              strokeWidth={1}
            />
            <text
              x={x(tick)}
              y={height - 6}
              textAnchor="middle"
              fontSize={11}
              fill={INK_2}
              style={{ fontVariantNumeric: 'tabular-nums' }}
            >
              {format(tick)}
            </text>
          </g>
        ))}
        {rows.map((row, index) => {
          const cy = top + index * rowHeight + rowHeight / 2
          const color = familyColor(row.slot)
          const dot = row.value === null ? null : x(clamp(row.value, min, max))
          return (
            <g key={row.key} {...handlers(dot ?? left, cy, row.tooltip)} aria-label={row.label}>
              <rect
                x={0}
                y={cy - rowHeight / 2}
                width={width}
                height={rowHeight}
                fill="transparent"
              />
              <text x={left - 8} y={cy + 4} textAnchor="end" fontSize={12} fill={INK}>
                {row.label}
              </text>
              {row.low !== null && row.high !== null && (
                <line
                  x1={x(clamp(row.low, min, max))}
                  x2={x(clamp(row.high, min, max))}
                  y1={cy}
                  y2={cy}
                  stroke={color}
                  strokeWidth={2}
                  strokeLinecap="round"
                />
              )}
              {dot !== null && (
                <circle
                  cx={dot}
                  cy={cy}
                  r={5}
                  fill={row.hollow ? SURFACE : color}
                  stroke={row.hollow ? color : SURFACE}
                  strokeWidth={2}
                />
              )}
              <text
                x={left + plot + 10}
                y={cy + 4}
                fontSize={12}
                fill={INK}
                style={{ fontVariantNumeric: 'tabular-nums' }}
              >
                {row.annotation}
              </text>
            </g>
          )
        })}
      </svg>
      {layer}
    </div>
  )
}

function clamp(value: number, min: number, max: number) {
  return Math.min(max, Math.max(min, value))
}

/** Ticks for [min, max]: rounded, and including zero when the range spans it. */
function signedTicks(min: number, max: number, count = 4): number[] {
  if (min >= 0) return ticks(max, count).filter(tick => tick <= max + 1e-9)
  const reach = Math.max(-min, max)
  const half = ticks(reach, 2).filter(tick => tick <= reach + 1e-9)
  return [
    ...half
      .slice(1)
      .reverse()
      .map(tick => -tick),
    ...half
  ]
}

/* -------------------------------------------------------------------------- */
/* Bars from zero                                                             */
/* -------------------------------------------------------------------------- */

export interface BarRow {
  key: string
  label: string
  value: number | null
  slot: number | null
  annotation: string
  tooltip: ReactNode
}

/** Thin horizontal bars from a zero baseline, for a magnitude per arm. */
export function BarChart({
  rows,
  format,
  ariaLabel
}: {
  rows: BarRow[]
  format: (value: number) => string
  ariaLabel: string
}) {
  const { ref, width } = useWidth()
  const { handlers, layer } = useTooltip()
  const rowHeight = 30
  const bar = 12
  const top = 8
  const axis = 22
  const left = labelWidth(
    rows.map(row => row.label),
    width
  )
  const right = annotationWidth(
    rows.map(row => row.annotation),
    width
  )
  const plot = Math.max(40, width - left - right)
  const max = Math.max(0, ...rows.map(row => row.value ?? 0))
  const tickValues = ticks(max, plot < 220 ? 2 : 4)
  const top_ = tickValues[tickValues.length - 1] || 1
  const x = (value: number) => left + (value / top_) * plot
  const height = top + rows.length * rowHeight + axis

  return (
    <div ref={ref} className="relative">
      <svg width={width} height={height} role="img" aria-label={ariaLabel} className="block">
        {tickValues.map(tick => (
          <g key={tick}>
            <line x1={x(tick)} x2={x(tick)} y1={top} y2={height - axis} stroke={GRID} />
            <text
              x={x(tick)}
              y={height - 6}
              textAnchor="middle"
              fontSize={11}
              fill={INK_2}
              style={{ fontVariantNumeric: 'tabular-nums' }}
            >
              {format(tick)}
            </text>
          </g>
        ))}
        {rows.map((row, index) => {
          const cy = top + index * rowHeight + rowHeight / 2
          const end = row.value === null ? left : x(row.value)
          return (
            <g key={row.key} {...handlers(end, cy - bar / 2, row.tooltip)} aria-label={row.label}>
              <rect
                x={0}
                y={cy - rowHeight / 2}
                width={width}
                height={rowHeight}
                fill="transparent"
              />
              <text x={left - 8} y={cy + 4} textAnchor="end" fontSize={12} fill={INK}>
                {row.label}
              </text>
              {row.value !== null && row.value > 0 && (
                <path
                  d={barPath(left, cy - bar / 2, end - left, bar)}
                  fill={familyColor(row.slot)}
                />
              )}
              <text
                x={left + plot + 10}
                y={cy + 4}
                fontSize={12}
                fill={INK}
                style={{ fontVariantNumeric: 'tabular-nums' }}
              >
                {row.annotation}
              </text>
            </g>
          )
        })}
        <line x1={left} x2={left} y1={top} y2={height - axis} stroke={INK_2} />
      </svg>
      {layer}
    </div>
  )
}

/** A bar square at the baseline and rounded (4px) at its data end. */
function barPath(x: number, y: number, w: number, h: number): string {
  const r = Math.min(4, w, h / 2)
  return `M${x},${y}h${w - r}a${r},${r} 0 0 1 ${r},${r}v${h - 2 * r}a${r},${r} 0 0 1 -${r},${r}h-${w - r}z`
}

/* -------------------------------------------------------------------------- */
/* Two bars a row: what was submitted, and what asking got you                */
/* -------------------------------------------------------------------------- */

export interface GroupedBarRow {
  key: string
  label: string
  /** Drawn solid. */
  first: number | null
  /** Drawn pale with an outline, under the first. */
  second: number | null
  slot: number | null
  annotation: string
  /** Under the bars: what they rest on, and what did not run. */
  note: string
  tooltip: ReactNode
}

/** Pairs of horizontal bars on a shared [0, 1] axis, each row saying what it rests on. */
export function GroupedBarChart({ rows, ariaLabel }: { rows: GroupedBarRow[]; ariaLabel: string }) {
  const { ref, width } = useWidth()
  const { handlers, layer } = useTooltip()
  const rowHeight = 50
  const bar = 10
  const top = 8
  const axis = 22
  const left = labelWidth(
    rows.map(row => row.label),
    width
  )
  const right = annotationWidth(
    rows.map(row => row.annotation),
    width
  )
  const plot = Math.max(40, width - left - right)
  const x = (value: number) => left + value * plot
  const height = top + rows.length * rowHeight + axis
  return (
    <div ref={ref} className="relative">
      <svg width={width} height={height} role="img" aria-label={ariaLabel} className="block">
        {(plot < 220 ? [0, 0.5, 1] : [0, 0.25, 0.5, 0.75, 1]).map(tick => (
          <g key={tick}>
            <line x1={x(tick)} x2={x(tick)} y1={top} y2={height - axis} stroke={GRID} />
            <text x={x(tick)} y={height - 6} textAnchor="middle" fontSize={11} fill={INK_2}>
              {pct(tick)}
            </text>
          </g>
        ))}
        {rows.map((row, index) => {
          const y = top + index * rowHeight + 4
          const color = familyColor(row.slot)
          const bars = [
            { value: row.first, y, props: { fill: color } },
            {
              value: row.second,
              y: y + bar + 2,
              props: { fill: color, fillOpacity: 0.3, stroke: color, strokeWidth: 1 }
            }
          ]
          return (
            <g
              key={row.key}
              {...handlers(x(row.first ?? 0), y, row.tooltip)}
              aria-label={`${row.label}: ${row.annotation}, ${row.note}`}
            >
              <rect x={0} y={y - 4} width={width} height={rowHeight} fill="transparent" />
              <text x={left - 8} y={y + bar + 5} textAnchor="end" fontSize={12} fill={INK}>
                {row.label}
              </text>
              {bars.map(
                (each, position) =>
                  each.value !== null &&
                  each.value > 0 && (
                    <path
                      key={position}
                      d={barPath(left, each.y, x(each.value) - left, bar)}
                      {...each.props}
                    />
                  )
              )}
              <text
                x={left + plot + 10}
                y={y + bar + 5}
                fontSize={12}
                fill={INK}
                style={{ fontVariantNumeric: 'tabular-nums' }}
              >
                {row.annotation}
              </text>
              <text
                x={left + 4}
                y={y + 2 * bar + 15}
                fontSize={11}
                fill={INK_2}
                paintOrder="stroke"
                stroke={SURFACE}
                strokeWidth={3}
              >
                {row.note}
              </text>
            </g>
          )
        })}
        <line x1={left} x2={left} y1={top} y2={height - axis} stroke={INK_2} />
      </svg>
      {layer}
    </div>
  )
}

/** What the two bars are, in a neutral ink: the color beside a row is its family. */
export function GroupedBarLegend({ first, second }: { first: string; second: string }) {
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
      {[
        { label: first, style: { background: INK_2 } },
        {
          label: second,
          style: {
            border: `1px solid ${INK_2}`,
            background: 'rgb(var(--muted-foreground) / 0.3)'
          }
        }
      ].map(item => (
        <span key={item.label} className="inline-flex items-center gap-1.5">
          <span aria-hidden className="inline-block h-2.5 w-4 rounded-sm" style={item.style} />
          {item.label}
        </span>
      ))}
    </div>
  )
}

/* -------------------------------------------------------------------------- */
/* Range rows (p50 to p90)                                                    */
/* -------------------------------------------------------------------------- */

export interface RangeRow {
  key: string
  label: string
  from: number | null
  to: number | null
  slot: number | null
  annotation: string
  tooltip: ReactNode
}

/** A dot at the typical value and a bar out to the slow tail, from a zero axis. */
export function RangeChart({
  rows,
  format,
  unit = 1,
  ariaLabel
}: {
  rows: RangeRow[]
  format: (value: number) => string
  /** Ticks fall on round multiples of this (60000 puts them on whole minutes). */
  unit?: number
  ariaLabel: string
}) {
  const max = Math.max(0, ...rows.map(row => row.to ?? row.from ?? 0))
  // Durations are milliseconds: tick on whole minutes, not round milliseconds.
  const top = ticks(max / unit, 4).map(tick => tick * unit)
  return (
    <IntervalChart
      ariaLabel={ariaLabel}
      domain={[0, top[top.length - 1] || 1]}
      tickValues={top}
      format={format}
      rows={rows.map(row => ({
        key: row.key,
        label: row.label,
        value: row.from,
        low: row.from,
        high: row.to,
        slot: row.slot,
        annotation: row.annotation,
        tooltip: row.tooltip
      }))}
    />
  )
}

/* -------------------------------------------------------------------------- */
/* Scatter: cost against quality                                              */
/* -------------------------------------------------------------------------- */

export interface ScatterPoint {
  key: string
  label: string
  x: number
  y: number
  slot: number | null
  /** On the frontier: joined by the frontier line. */
  frontier: boolean
  tooltip: ReactNode
}

/**
 * Cost per success (x) against pass rate (y). Every point is labeled; the
 * cost/quality frontier is a hairline through the arms nothing beats on both.
 */
export function ScatterChart({
  points,
  formatX,
  ariaLabel,
  xTitle,
  yTitle,
  logX = false
}: {
  points: ScatterPoint[]
  formatX: (value: number) => string
  ariaLabel: string
  xTitle: string
  yTitle: string
  /** A logarithmic x, in powers of ten. Only for points all above 0. */
  logX?: boolean
}) {
  const { ref, width } = useWidth()
  const { handlers, layer } = useTooltip()
  const height = Math.round(Math.min(360, Math.max(240, width * 0.55)))
  const margin = { top: 28, right: 24, bottom: 40, left: 48 }
  const plotW = Math.max(60, width - margin.left - margin.right)
  const plotH = height - margin.top - margin.bottom
  const xs = points.map(p => p.x)
  const xTicks = logX ? decades(xs) : ticks(Math.max(0, ...xs) * 1.1, 4)
  const xMax = xTicks[xTicks.length - 1] || 1
  // On a log scale the ends are the data's, with room either side, not the outer ticks.
  const [low, high] = [Math.min(...xs) / 2, Math.max(...xs) * 3]
  const share = (value: number) =>
    logX ? Math.log(value / low) / Math.log(high / low) : value / xMax
  const yTicks = [0, 0.25, 0.5, 0.75, 1]
  const sx = (value: number) => margin.left + share(value) * plotW
  const sy = (value: number) => margin.top + (1 - value) * plotH
  const line = points
    .filter(point => point.frontier)
    .sort((a, b) => a.x - b.x)
    .map((point, index) => `${index ? 'L' : 'M'}${sx(point.x)},${sy(point.y)}`)
    .join('')

  return (
    <div ref={ref} className="relative">
      <svg width={width} height={height} role="img" aria-label={ariaLabel} className="block">
        {yTicks.map(tick => (
          <g key={`y${tick}`}>
            <line
              x1={margin.left}
              x2={margin.left + plotW}
              y1={sy(tick)}
              y2={sy(tick)}
              stroke={GRID}
            />
            <text
              x={margin.left - 6}
              y={sy(tick) + 4}
              textAnchor="end"
              fontSize={11}
              fill={INK_2}
              style={{ fontVariantNumeric: 'tabular-nums' }}
            >
              {pct(tick)}
            </text>
          </g>
        ))}
        {xTicks
          .filter(tick => !logX || (tick >= low && tick <= high))
          .map(tick => (
            <text
              key={`x${tick}`}
              x={sx(tick)}
              y={margin.top + plotH + 16}
              textAnchor="middle"
              fontSize={11}
              fill={INK_2}
              style={{ fontVariantNumeric: 'tabular-nums' }}
            >
              {formatX(tick)}
            </text>
          ))}
        <line x1={margin.left} x2={margin.left + plotW} y1={sy(0)} y2={sy(0)} stroke={INK_2} />
        <text x={margin.left + plotW} y={height - 4} textAnchor="end" fontSize={11} fill={INK_2}>
          {xTitle} →
        </text>
        <text x={4} y={12} fontSize={11} fill={INK_2}>
          ↑ {yTitle}
        </text>
        {line && <path d={line} fill="none" stroke={INK_2} strokeWidth={1} />}
        {placeLabels(points, sx, sy, margin.left + plotW * 0.7).map(
          ({ point, cx, cy, ly, leftSide, apart }) => {
            return (
              <g key={point.key} {...handlers(cx, cy - 6, point.tooltip)} aria-label={point.label}>
                <circle cx={cx} cy={cy} r={14} fill="transparent" />
                {apart && (
                  <line x1={cx} y1={cy} x2={cx + (leftSide ? -7 : 7)} y2={ly - 5} stroke={INK_2} />
                )}
                <circle
                  cx={cx}
                  cy={cy}
                  r={5}
                  fill={familyColor(point.slot)}
                  stroke={SURFACE}
                  strokeWidth={2}
                />
                <text
                  x={cx + (leftSide ? -9 : 9)}
                  y={ly}
                  textAnchor={leftSide ? 'end' : 'start'}
                  fontSize={12}
                  fill={INK}
                  paintOrder="stroke"
                  stroke={SURFACE}
                  strokeWidth={3}
                >
                  {point.label}
                </text>
              </g>
            )
          }
        )}
      </svg>
      {layer}
    </div>
  )
}

/** The powers of ten around some values, at least two. */
function decades(values: number[]): number[] {
  const low = Math.floor(Math.log10(Math.min(...values)))
  const high = Math.max(low + 1, Math.ceil(Math.log10(Math.max(...values))))
  return Array.from({ length: high - low + 1 }, (_, index) =>
    Number((10 ** (low + index)).toPrecision(1))
  )
}

/**
 * Where each point's label goes: beside the point, nudged down past any label
 * already placed on the same side that it would overlap (points with equal
 * rates are common: their labels stack instead of printing over each other).
 */
function placeLabels(
  points: ScatterPoint[],
  sx: (value: number) => number,
  sy: (value: number) => number,
  flipAt: number
) {
  const lineHeight = 14
  // The dots are in the way of every label too. A label's y is its baseline, a dot's its middle.
  const placed = points.map(point => ({
    x0: sx(point.x) - 6,
    x1: sx(point.x) + 6,
    y: sy(point.y) + 4
  }))
  return [...points]
    .sort((a, b) => b.y - a.y || a.x - b.x)
    .map(point => {
      const cx = sx(point.x)
      const cy = sy(point.y)
      const leftSide = cx > flipAt
      const textWidth = point.label.length * 6.5
      const x0 = leftSide ? cx - 9 - textWidth : cx + 9
      const x1 = x0 + textWidth
      let ly = cy - 7
      while (placed.some(p => p.x0 < x1 && x0 < p.x1 && Math.abs(p.y - ly) < lineHeight)) {
        ly += lineHeight
      }
      placed.push({ x0, x1, y: ly })
      // Away from its dot, a label is tied to it by a line.
      const apart = ly - cy > lineHeight
      return { point, cx, cy, ly, leftSide, apart }
    })
}

/* -------------------------------------------------------------------------- */
/* Heatmap: a rate per arm and column                                         */
/* -------------------------------------------------------------------------- */

/** The ramp step (0..5) for a rate; 0 is near the surface. */
export function rampStep(rate: number): number {
  return Math.min(5, Math.max(0, Math.floor(rate * 6)))
}

/** Arms (rows) by columns, each cell a rate on a one-hue ramp, its value written in. */
export function Heatmap({
  matrix,
  columnLabels,
  ariaLabel
}: {
  matrix: Matrix
  columnLabels: string[]
  ariaLabel: string
}) {
  return (
    <div className="overflow-x-auto">
      <table
        className="w-full border-separate text-xs"
        style={{ borderSpacing: 2 }}
        aria-label={ariaLabel}
      >
        <thead>
          <tr>
            <th scope="col" className="text-left font-normal text-muted-foreground">
              <span className="sr-only">Arm</span>
            </th>
            {columnLabels.map(label => (
              <th
                key={label}
                scope="col"
                className="px-1 pb-1 text-center font-normal text-muted-foreground"
              >
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {matrix.rows.map(row => (
            <tr key={row.arm}>
              <th scope="row" className="whitespace-nowrap pr-2 text-left font-normal">
                {row.arm}
              </th>
              {row.cells.map((cell, index) => {
                const step = cell.rate === null ? null : rampStep(cell.rate)
                return (
                  <td
                    key={matrix.columns[index]}
                    className="h-10 min-w-[4.5rem] rounded text-center align-middle"
                    style={
                      step === null
                        ? { background: 'rgb(var(--muted))' }
                        : {
                            background: `var(--viz-seq-${step})`,
                            color: `var(--viz-seq-ink-${step})`
                          }
                    }
                    title={
                      cell.rate === null
                        ? 'No results'
                        : `${row.arm}, ${columnLabels[index]}: ${pct(cell.rate)} (${cell.successes} of ${cell.trials})`
                    }
                  >
                    {cell.rate === null ? (
                      <span className="text-muted-foreground">—</span>
                    ) : (
                      <>
                        <span className="font-semibold">{pct(cell.rate)}</span>
                        <span className="block text-[10px] opacity-80">
                          {cell.successes}/{cell.trials}
                        </span>
                      </>
                    )}
                  </td>
                )
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/* -------------------------------------------------------------------------- */
/* Case grid                                                                  */
/* -------------------------------------------------------------------------- */

/** The legend for the case grid's statuses: a swatch, its glyph and its name. */
export function StatusLegend({ statuses }: { statuses: CellStatus[] }) {
  return (
    <ul
      className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground"
      aria-label="Legend"
    >
      {statuses.map(status => (
        <li key={status} className="flex items-center gap-1">
          <StatusSwatch status={status} />
          {STATUS_STYLE[status].label}
        </li>
      ))}
    </ul>
  )
}

/**
 * One cell's result: filled for a graded pass/fail or a grading error, outlined
 * otherwise. `partial` marks a cell whose trials were not all graded (`*`).
 */
export function StatusSwatch({
  status,
  label,
  partial = false
}: {
  status: CellStatus
  label?: string | null
  partial?: boolean
}) {
  const style = STATUS_STYLE[status]
  const filled = status === 'pass' || status === 'fail' || status === 'error'
  return (
    <span
      aria-hidden="true"
      className="inline-flex h-5 min-w-[1.25rem] items-center justify-center rounded px-0.5 text-[11px] font-semibold leading-none"
      style={{
        background: filled ? style.color : 'transparent',
        color: status === 'error' ? '#0b0b0b' : filled ? '#ffffff' : 'rgb(var(--muted-foreground))',
        boxShadow: filled
          ? undefined
          : `inset 0 0 0 1px ${status === 'missing' ? 'rgb(var(--border))' : style.color}`
      }}
    >
      {label ?? style.glyph}
      {partial ? '*' : null}
    </span>
  )
}

/** A family legend: one swatch per family that has a color. */
export function FamilyLegend({ families }: { families: { name: string; slot: number | null }[] }) {
  if (families.length < 2) return null
  return (
    <ul
      className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground"
      aria-label="Model families"
    >
      {families.map(family => (
        <li key={family.name} className="flex items-center gap-1.5">
          <span
            aria-hidden="true"
            className="inline-block h-2.5 w-2.5 rounded-full"
            style={{ background: familyColor(family.slot) }}
          />
          {family.name}
        </li>
      ))}
    </ul>
  )
}
