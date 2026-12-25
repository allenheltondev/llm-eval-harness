/**
 * Optimize, step two (#120): export a runnable smoke suite from selected cases,
 * download it with its report, reopen a report later and check it for drift.
 *
 * The server decides everything (`POST /optimize/export`, `/optimize/recheck`);
 * this panel selects cases, moves the documents, and offers a refresh when the
 * report has gone stale. The suite a report is checked against is the latest
 * stored definition of its source suite in this history.
 */

import { useState, type ChangeEvent } from 'react'
import { Alert, Button, Card, CardBody, CardHeader, EmptyState } from '@readysetcloud/ui'
import { api } from '../../api'
import type {
  OptimizeExportResult,
  OptimizeRecheckResult,
  OptimizeReport,
  StoredSuite
} from '../../api'

/** A stored suite definition, with the rubric its evaluations were graded by when set. */
export type StoredSuiteWithRubric = StoredSuite & { rubric?: string }

export interface OptimizeExportPanelProps {
  /** The latest stored definition of each suite in the history. */
  suites: StoredSuiteWithRubric[]
}

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

/** Comma-separated tags, trimmed, empties dropped. */
export function parseTags(text: string): string[] {
  return [
    ...new Set(
      text
        .split(',')
        .map(tag => tag.trim())
        .filter(Boolean)
    )
  ]
}

function downloadJson(filename: string, value: unknown) {
  const url = URL.createObjectURL(
    new Blob([`${JSON.stringify(value, null, 2)}\n`], { type: 'application/json' })
  )
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

function readText(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result ?? ''))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(file)
  })
}

function messageOf(caught: unknown): string {
  return caught instanceof Error ? caught.message : String(caught)
}

export default function OptimizeExportPanel({ suites }: OptimizeExportPanelProps) {
  const [chosenName, setChosenName] = useState('')
  const [selected, setSelected] = useState<string[]>([])
  const [tagText, setTagText] = useState('')
  const [exported, setExported] = useState<OptimizeExportResult | null>(null)
  const [reopened, setReopened] = useState<{ fileName: string; report: OptimizeReport } | null>(
    null
  )
  const [checked, setChecked] = useState<OptimizeRecheckResult | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const suite: StoredSuiteWithRubric | null =
    suites.find(candidate => candidate.name === chosenName) ?? suites[0] ?? null
  const caseIds = suite?.cases.map(item => item.id) ?? []
  const sourceFor = (name: string | null | undefined): StoredSuiteWithRubric | null =>
    suites.find(candidate => candidate.name === name) ?? null

  function chooseSuite(name: string) {
    setChosenName(name)
    setSelected([])
    setExported(null)
    setChecked(null)
  }

  function toggle(caseId: string) {
    setSelected(current =>
      current.includes(caseId) ? current.filter(id => id !== caseId) : [...current, caseId]
    )
  }

  async function exportCases(source: StoredSuiteWithRubric, ids: string[], requiredTags: string[]) {
    setBusy(true)
    setError(null)
    setChecked(null)
    try {
      setExported(
        await api.optimize.export({
          suite: source,
          // Suite order, whatever order the cases were ticked in.
          selected_ids: source.cases.map(item => item.id).filter(id => ids.includes(id)),
          ...(requiredTags.length > 0 ? { required_tags: requiredTags } : {})
        })
      )
    } catch (caught) {
      setExported(null)
      setError(messageOf(caught))
    } finally {
      setBusy(false)
    }
  }

  async function onReopen(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0]
    event.target.value = ''
    if (!file) return
    setChecked(null)
    setError(null)
    try {
      const parsed: unknown = JSON.parse(await readText(file))
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('not a JSON object')
      }
      setReopened({ fileName: file.name, report: parsed as OptimizeReport })
    } catch {
      setReopened(null)
      setError(`${file.name} is not a JSON optimization report`)
    }
  }

  async function checkReopened() {
    if (!reopened) return
    const sourceName = reopened.report.source?.name
    const current = sourceFor(sourceName)
    if (!current) {
      setError(
        `No stored suite named ${sourceName ?? '(unnamed)'} in this history; there is nothing to check the report against`
      )
      return
    }
    const requiredTags = parseTags(tagText)
    setBusy(true)
    setError(null)
    try {
      setChecked(
        await api.optimize.recheck({
          report: reopened.report,
          suite: current,
          ...(requiredTags.length > 0 ? { required_tags: requiredTags } : {})
        })
      )
    } catch (caught) {
      setChecked(null)
      setError(messageOf(caught))
    } finally {
      setBusy(false)
    }
  }

  function refreshSelection() {
    if (!reopened || !checked) return
    const current = sourceFor(reopened.report.source?.name)
    if (!current) return
    const gone = new Set(checked.drift.missing_cases)
    const ids = checked.selected_case_ids.filter(id => !gone.has(id))
    void exportCases(current, ids, reopened.report.constraints?.required_tags ?? [])
  }

  if (suites.length === 0) {
    return (
      <Card role="region" aria-labelledby="optimize-export-heading">
        <CardHeader>
          <h2 id="optimize-export-heading" className="card-title">
            Export a smoke suite
          </h2>
        </CardHeader>
        <CardBody>
          <EmptyState
            title="No suites in this history yet"
            description="Run a suite evaluation first; its cases can be exported from here."
          />
        </CardBody>
      </Card>
    )
  }

  const drifted = checked?.stale ?? false
  const refreshable =
    drifted &&
    checked !== null &&
    checked.selected_case_ids.some(id => !checked.drift.missing_cases.includes(id))

  return (
    <Card role="region" aria-labelledby="optimize-export-heading">
      <CardHeader>
        <h2 id="optimize-export-heading" className="card-title">
          Export a smoke suite
        </h2>
      </CardHeader>
      <CardBody className="space-y-6">
        <p className="text-sm text-muted-foreground">
          Choose cases from a stored suite to export as a runnable smoke suite, with a separate,
          versioned report of what was selected. Download both; reopen the report later to check it
          against the suite as it is now.
        </p>

        {error && (
          <Alert variant="error" data-testid="optimize-export-error">
            {error}
          </Alert>
        )}

        <section className="space-y-3" aria-label="Export">
          <div className="flex flex-wrap items-end gap-3">
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Source suite</span>
              <select
                className={inputClass}
                data-testid="optimize-export-suite"
                value={suite?.name ?? ''}
                onChange={event => chooseSuite(event.target.value)}
              >
                {suites.map(candidate => (
                  <option key={candidate.name ?? ''} value={candidate.name ?? ''}>
                    {candidate.name}
                  </option>
                ))}
              </select>
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium">Required tags</span>
              <input
                className={inputClass}
                data-testid="optimize-tags"
                placeholder="billing, api"
                value={tagText}
                onChange={event => setTagText(event.target.value)}
              />
            </label>
          </div>

          <fieldset className="space-y-2">
            <legend className="text-sm font-medium">Cases to keep</legend>
            <div className="flex flex-wrap gap-2 text-sm">
              <Button
                variant="secondary"
                size="sm"
                onClick={() => setSelected(caseIds)}
                disabled={caseIds.length === 0}
              >
                Select all
              </Button>
              <Button variant="secondary" size="sm" onClick={() => setSelected([])}>
                Clear
              </Button>
            </div>
            <ul className="space-y-1 text-sm">
              {suite?.cases.map(item => (
                <li key={item.id}>
                  <label className="flex items-start gap-2">
                    <input
                      type="checkbox"
                      data-testid={`optimize-case-${item.id}`}
                      checked={selected.includes(item.id)}
                      onChange={() => toggle(item.id)}
                    />
                    <span>
                      <span className="font-mono">{item.id}</span>
                      {item.category ? ` · ${item.category}` : ''}
                      <span className="block text-muted-foreground">{item.input}</span>
                    </span>
                  </label>
                </li>
              ))}
            </ul>
          </fieldset>

          <Button
            variant="primary"
            size="sm"
            loading={busy}
            loadingLabel="Exporting…"
            disabled={selected.length === 0 || !suite}
            data-testid="optimize-export-btn"
            onClick={() => suite && void exportCases(suite, selected, parseTags(tagText))}
          >
            Export smoke suite
          </Button>

          {exported && (
            <div className="space-y-2 text-sm" data-testid="optimize-export-result">
              <p>
                {exported.report.selected_case_ids.length} of {caseIds.length} cases exported as{' '}
                <span className="font-mono">{String(exported.suite.name)}</span>. The source suite
                is unchanged.
              </p>
              {(exported.report.redacted_fields ?? []).length > 0 && (
                <Alert variant="info">
                  Credentials were left out of the suite; re-supply them before running it:{' '}
                  {(exported.report.redacted_fields ?? []).join(', ')}
                </Alert>
              )}
              <div className="flex flex-wrap gap-2">
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="optimize-download-suite"
                  onClick={() =>
                    downloadJson(`${String(exported.suite.name)}.json`, exported.suite)
                  }
                >
                  Download suite
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="optimize-download-report"
                  onClick={() =>
                    downloadJson(`${String(exported.suite.name)}.report.json`, exported.report)
                  }
                >
                  Download report
                </Button>
              </div>
            </div>
          )}
        </section>

        <section className="space-y-3 border-t border-border pt-4" aria-label="Reopen a report">
          <h3 className="text-sm font-medium">Reopen a report</h3>
          <input
            type="file"
            accept="application/json,.json"
            data-testid="optimize-reopen-file"
            onChange={event => void onReopen(event)}
            className="text-sm"
          />
          {reopened && (
            <p className="text-sm">
              {reopened.fileName}: {reopened.report.selected_case_ids?.length ?? 0} selected case(s)
              from <span className="font-mono">{reopened.report.source?.name ?? '(unnamed)'}</span>,
              exported {reopened.report.created_at}
            </p>
          )}
          <Button
            variant="secondary"
            size="sm"
            loading={busy}
            loadingLabel="Checking…"
            disabled={!reopened}
            data-testid="optimize-recheck-btn"
            onClick={() => void checkReopened()}
          >
            Check for drift
          </Button>

          {checked && !drifted && (
            <Alert variant="info" data-testid="optimize-recheck-current">
              The report is current: the {checked.selected_case_ids.length} selected case(s) still
              match the suite.
            </Alert>
          )}

          {checked && drifted && (
            <div className="space-y-2" data-testid="optimize-recheck-stale">
              <Alert variant="error">
                The report is stale.
                <ul className="mt-1 list-disc pl-5">
                  {checked.reasons.map(reason => (
                    <li key={reason.code}>{reason.message}</li>
                  ))}
                </ul>
              </Alert>
              {refreshable && (
                <Button
                  variant="primary"
                  size="sm"
                  disabled={busy}
                  data-testid="optimize-refresh-btn"
                  onClick={refreshSelection}
                >
                  Refresh selection
                </Button>
              )}
            </div>
          )}
        </section>
      </CardBody>
    </Card>
  )
}
