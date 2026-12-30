/**
 * Build a smaller suite within a budget (#117): limits on case count,
 * estimated spend and serial runtime, pinned cases and required tags, then a
 * preview of the cases selected and omitted, each with its reason.
 *
 * Selects from exactly the paired history previewed above it, through
 * `GET /evaluations/optimize-selection`. The server chooses and explains; this
 * only collects the constraints and shows the answer. Two rules it has to keep:
 * a limit that was typed is never quietly dropped, and an unknown cost or
 * runtime never reads as zero.
 */

import { useState, type FormEvent } from 'react'
import { Alert, Badge, Button, Input } from '@readysetcloud/ui'
import { api } from '../../api'
import type { OptimizeHistoryParams, OptimizeSelection, OptimizeSelectionCase } from '../../api'
import { COST_ESTIMATE_NOTE, formatUsd } from '../../components/cost'
import { duration } from './comparisonFormat'

export interface OptimizeSelectionPanelProps {
  /** The request whose paired history is on screen, both arms included. */
  history: OptimizeHistoryParams
  /** The source suite's cases, to pin and to take the tags from. */
  cases: Array<{ id: string; tags: string[]; critical: boolean }>
}

/**
 * A limit as typed: blank is no limit, and anything that is not a number of
 * zero or more is an error. Read from text rather than `type="number"`, which
 * reports a typo as blank and so would lift the limit without a word.
 */
function parseLimit(text: string, whole = false): { value?: number; error?: string } {
  if (text.trim() === '') return {}
  const value = Number(text)
  if (Number.isFinite(value) && value >= 0 && (!whole || Number.isInteger(value))) return { value }
  return {
    error: `Enter a ${whole ? 'whole ' : ''}number of 0 or more, or leave it blank for no limit.`
  }
}

function count(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? '' : 's'}`
}

function formatRuntime(seconds: number | null): string {
  return seconds === null ? 'unknown' : duration(Math.round(seconds * 1000))
}

/** One checkbox per option, in a box that scrolls when there are many. */
function Choices({
  legend,
  hint,
  options,
  chosen,
  onChange,
  testId
}: {
  legend: string
  hint: string
  options: Array<{ value: string; note?: string }>
  chosen: string[]
  onChange: (chosen: string[]) => void
  testId: string
}) {
  return (
    <fieldset className="min-w-0" data-testid={testId}>
      <legend className="field-label">{legend}</legend>
      <p className="field-hint">{hint}</p>
      <div className="mt-1 flex max-h-40 flex-wrap gap-x-4 gap-y-1 overflow-y-auto">
        {options.map(({ value, note }) => (
          <label key={value} className="flex min-w-0 items-center gap-2 text-sm">
            <input
              type="checkbox"
              className="h-4 w-4 shrink-0 rounded border-border accent-primary-600"
              checked={chosen.includes(value)}
              onChange={event =>
                onChange(
                  event.target.checked ? [...chosen, value] : chosen.filter(item => item !== value)
                )
              }
            />
            <span className="break-all">{value}</span>
            {note && <Badge variant="neutral">{note}</Badge>}
          </label>
        ))}
      </div>
    </fieldset>
  )
}

/** One total, and under it the limit it was held to or what is missing from it. */
function Figure({
  label,
  value,
  note,
  title,
  testId
}: {
  label: string
  value: string
  note: string | null
  title?: string
  testId: string
}) {
  return (
    <div className="min-w-0" title={title} data-testid={testId}>
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="text-sm font-medium text-foreground tabular-nums">{value}</dd>
      {note && <dd className="text-xs text-muted-foreground">{note}</dd>}
    </div>
  )
}

function Totals({ selection }: { selection: OptimizeSelection }) {
  const { totals, constraints, omitted, comparisons, repeats } = selection
  const limit = (value: number | null, format: (value: number) => string) =>
    value === null ? null : `limit ${format(value)}`
  const atLeast = (known: string, missing: number) =>
    `at least ${known}; ${count(missing, 'case')} unknown`
  return (
    <dl className="grid grid-cols-2 gap-3 md:grid-cols-4">
      <Figure
        label="Cases selected"
        value={`${totals.cases} of ${totals.cases + omitted.length}`}
        note={[limit(constraints.max_cases, String), `${count(repeats, 'run')} each`]
          .filter(Boolean)
          .join('; ')}
        testId="optimize-selection-cases"
      />
      <Figure
        label="Past regressions caught"
        value={`${totals.detections} of ${totals.detections_available}`}
        note={`in ${count(comparisons.length, 'comparison')}`}
        testId="optimize-selection-detections"
      />
      <Figure
        label="Estimated spend"
        value={formatUsd(totals.cost_usd)}
        note={
          totals.unknown_cost_count > 0
            ? atLeast(formatUsd(totals.known_cost_usd), totals.unknown_cost_count)
            : limit(constraints.max_cost_usd, formatUsd)
        }
        title={COST_ESTIMATE_NOTE}
        testId="optimize-selection-cost"
      />
      <Figure
        label="Serial runtime"
        value={formatRuntime(totals.runtime_s)}
        note={
          totals.unknown_runtime_count > 0
            ? atLeast(formatRuntime(totals.known_runtime_s), totals.unknown_runtime_count)
            : limit(constraints.max_runtime_s, formatRuntime)
        }
        testId="optimize-selection-runtime"
      />
    </dl>
  )
}

function CaseTable({
  title,
  rows,
  testId
}: {
  title: string
  rows: OptimizeSelectionCase[]
  testId: string
}) {
  if (rows.length === 0) return null
  return (
    <div>
      <h4 className="text-sm font-medium">
        {title} ({rows.length})
      </h4>
      <div className="overflow-x-auto">
        <table className="w-full text-sm" data-testid={testId}>
          <thead>
            <tr className="text-left">
              {['Case', 'Why', 'Tags', 'Est. spend', 'Runtime'].map(heading => (
                <th key={heading} scope="col" className="py-1 pr-3">
                  {heading}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map(row => (
              <tr key={row.id} data-testid={`${testId}-${row.id}`}>
                <th scope="row" className="py-1 pr-3 text-left font-medium break-all">
                  {row.id}
                </th>
                <td className="py-1 pr-3">{row.message}</td>
                <td className="py-1 pr-3">{row.tags.join(', ') || '—'}</td>
                <td className="py-1 pr-3 tabular-nums" title={COST_ESTIMATE_NOTE}>
                  {formatUsd(row.cost_usd)}
                </td>
                <td className="py-1 pr-3 tabular-nums">{formatRuntime(row.runtime_s)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function SelectionPreview({ selection }: { selection: OptimizeSelection }) {
  if (!selection.feasible) {
    return (
      <Alert variant="error" data-testid="optimize-selection-refused">
        <p className="font-medium">
          These constraints cannot all be met, so nothing is selected. None of them was relaxed.
        </p>
        <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm">
          {selection.reasons.map(reason => (
            <li key={reason.message}>{reason.message}</li>
          ))}
        </ul>
      </Alert>
    )
  }
  return (
    <div className="space-y-4" data-testid="optimize-selection-preview">
      <Totals selection={selection} />
      {selection.selected.length === 0 && (
        <p className="text-sm" data-testid="optimize-selection-empty">
          Nothing is selected:{' '}
          {selection.totals.detections_available === 0
            ? 'this history holds no regression to catch. Pin cases or require tags to select some.'
            : 'no case that catches a regression fits these limits.'}
        </p>
      )}
      <CaseTable title="Selected" rows={selection.selected} testId="optimize-selected" />
      <CaseTable title="Omitted" rows={selection.omitted} testId="optimize-omitted" />
      <details className="text-sm">
        <summary className="cursor-pointer">How cases are chosen</summary>
        <p className="mt-1 text-muted-foreground" data-testid="optimize-selection-heuristic">
          {selection.heuristic}
        </p>
      </details>
    </div>
  )
}

export default function OptimizeSelectionPanel({ history, cases }: OptimizeSelectionPanelProps) {
  const [maxCases, setMaxCases] = useState('')
  const [maxCost, setMaxCost] = useState('')
  const [maxRuntime, setMaxRuntime] = useState('')
  const [pinned, setPinned] = useState<string[]>([])
  const [required, setRequired] = useState<string[]>([])
  const [answer, setAnswer] = useState<{ asked: string; selection: OptimizeSelection } | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const caseLimit = parseLimit(maxCases, true)
  const costLimit = parseLimit(maxCost)
  const runtimeLimit = parseLimit(maxRuntime)
  const invalid = Boolean(caseLimit.error || costLimit.error || runtimeLimit.error)
  // What is asked for now, against what the answer on screen was asked for.
  const asking = JSON.stringify([maxCases, maxCost, maxRuntime, pinned, required])
  const selection = answer?.selection ?? null
  const tags = [...new Set(cases.flatMap(item => item.tags))].sort()

  async function preview(event: FormEvent) {
    event.preventDefault()
    setLoading(true)
    setError(null)
    try {
      const chosen = await api.evaluations.optimizeSelection({
        ...history,
        max_cases: caseLimit.value,
        max_cost_usd: costLimit.value,
        max_runtime_s: runtimeLimit.value,
        pinned_ids: pinned,
        required_tags: required
      })
      setAnswer({ asked: asking, selection: chosen })
    } catch (caught) {
      setAnswer(null)
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
  }

  return (
    <section
      aria-labelledby="optimize-selection-heading"
      className="space-y-4 border-t border-border pt-4"
      data-testid="optimize-selection"
    >
      <div className="space-y-1">
        <h3 id="optimize-selection-heading" className="text-sm font-semibold">
          Build a smaller suite within a budget
        </h3>
        <p className="text-sm text-muted-foreground">
          Selects the cases that catch the most past regressions: evaluations in which{' '}
          <strong>{history.candidate_arm}</strong> failed a case that{' '}
          <strong>{history.reference_arm}</strong> passed. Every constraint you set applies
          together. Spend and runtime are estimates for one evaluation on {history.candidate_arm},
          one case after another, from what its past runs recorded. What the judge costs is not
          included.
        </p>
      </div>

      <form className="space-y-4" onSubmit={event => void preview(event)}>
        <div className="grid gap-3 sm:grid-cols-3">
          <Input
            label="Case count limit"
            hint="Blank for no limit"
            inputMode="numeric"
            autoComplete="off"
            value={maxCases}
            error={caseLimit.error}
            onChange={event => setMaxCases(event.target.value)}
          />
          <Input
            label="Estimated spend limit (USD)"
            hint="Blank for no limit"
            inputMode="decimal"
            autoComplete="off"
            value={maxCost}
            error={costLimit.error}
            onChange={event => setMaxCost(event.target.value)}
          />
          <Input
            label="Serial runtime limit (seconds)"
            hint="Blank for no limit"
            inputMode="decimal"
            autoComplete="off"
            value={maxRuntime}
            error={runtimeLimit.error}
            onChange={event => setMaxRuntime(event.target.value)}
          />
        </div>
        <Choices
          legend="Pinned cases"
          hint="Always selected."
          options={cases.map(item => ({
            value: item.id,
            note: item.critical ? 'critical' : undefined
          }))}
          chosen={pinned}
          onChange={setPinned}
          testId="optimize-pins"
        />
        {tags.length > 0 && (
          <Choices
            legend="Required tags"
            hint="Each is carried by at least one selected case."
            options={tags.map(value => ({ value }))}
            chosen={required}
            onChange={setRequired}
            testId="optimize-tags"
          />
        )}
        <Button
          type="submit"
          variant="secondary"
          size="sm"
          loading={loading}
          loadingLabel="Selecting…"
          disabled={invalid}
          data-testid="optimize-select-btn"
        >
          Preview selection
        </Button>
      </form>

      {error && (
        <Alert variant="error" data-testid="optimize-selection-error">
          {error}
        </Alert>
      )}
      <p role="status" className="sr-only">
        {selection?.feasible &&
          `${count(selection.selected.length, 'case')} selected, ${selection.omitted.length} omitted.`}
      </p>
      {answer && answer.asked !== asking && (
        <Alert variant="info" data-testid="optimize-selection-stale">
          The constraints have changed since this preview. Preview again to apply them.
        </Alert>
      )}
      {selection && <SelectionPreview selection={selection} />}
    </section>
  )
}
