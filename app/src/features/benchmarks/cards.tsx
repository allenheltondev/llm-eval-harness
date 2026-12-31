/** The card every benchmark chart sits in, and the table it can be swapped for. */

import { useState, type ReactNode } from 'react'
import { Card, CardBody, CardHeader, SegmentedControl } from '@readysetcloud/ui'

type View = 'chart' | 'table'

/** A card for one question: its title, what it answers, and a chart/table switch. */
export function ChartCard({
  id,
  title,
  question,
  chart,
  table,
  footer
}: {
  id: string
  title: string
  question: string
  chart: ReactNode
  table: ReactNode
  footer?: ReactNode
}) {
  const [view, setView] = useState<View>('chart')
  return (
    <Card role="region" aria-labelledby={`${id}-heading`} data-testid={`card-${id}`}>
      <CardHeader className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 id={`${id}-heading`} className="text-sm font-semibold">
            {title}
          </h3>
          <p className="text-xs text-muted-foreground">{question}</p>
        </div>
        <SegmentedControl<View>
          aria-label={`${title}: chart or table`}
          value={view}
          onChange={setView}
          options={[
            { value: 'chart', label: 'Chart' },
            { value: 'table', label: 'Table' }
          ]}
        />
      </CardHeader>
      <CardBody className="space-y-2">
        {view === 'chart' ? chart : table}
        {footer && <div className="text-xs text-muted-foreground">{footer}</div>}
      </CardBody>
    </Card>
  )
}

export function DataTable({ head, rows }: { head: string[]; rows: ReactNode[][] }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm" style={{ fontVariantNumeric: 'tabular-nums' }}>
        <thead>
          <tr className="border-b border-border text-left text-xs text-muted-foreground">
            {head.map(cell => (
              <th key={cell} scope="col" className="py-1 pr-3 font-normal">
                {cell}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((cells, index) => (
            <tr key={index} className="border-b border-border last:border-0">
              {cells.map((cell, column) =>
                column === 0 ? (
                  <th key={column} scope="row" className="py-1 pr-3 text-left font-normal">
                    {cell}
                  </th>
                ) : (
                  <td key={column} className="py-1 pr-3">
                    {cell}
                  </td>
                )
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
