/**
 * The smoke-suite half of Optimize (#120): choose cases of the source suite,
 * download the smoke suite and its report, reopen a saved report to check it
 * against the suite as it is now, and offer a refresh when it has drifted.
 * The server makes every decision (`optimize_export.py`); this only shows them.
 */

import { useState } from 'react'
import type { ChangeEvent } from 'react'
import { Alert, Button } from '@readysetcloud/ui'
import { api } from '../../api'
import type { OptimizeExportResult, OptimizeRecheckResult, OptimizeReport } from '../../api'
import { downloadJson, readFileText } from './optimizeDownload'

export interface OptimizeSmokeSuiteProps {
  /** The evaluation whose stored suite is the source as it is now. */
  evaluationId: string
  /** The source suite's case ids, in suite order. */
  caseIds: string[]
  /** Both arms, when paired: the history is then checked for newly missed regressions. */
  referenceArm?: string
  candidateArm?: string
}

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

function parseTags(text: string): string[] {
  return text
    .split(',')
    .map(tag => tag.trim())
    .filter(Boolean)
}

export default function OptimizeSmokeSuite({
  evaluationId,
  caseIds,
  referenceArm,
  candidateArm
}: OptimizeSmokeSuiteProps) {
  const [selected, setSelected] = useState<string[]>(caseIds)
  const [tagText, setTagText] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [status, setStatus] = useState<string | null>(null)
  const [report, setReport] = useState<OptimizeReport | null>(null)
  const [reportName, setReportName] = useState('')
  const [check, setCheck] = useState<OptimizeRecheckResult | null>(null)

  const tags = parseTags(tagText)
  const pairable = Boolean(referenceArm && candidateArm && referenceArm !== candidateArm)

  async function run(work: () => Promise<void>) {
    setBusy(true)
    setError(null)
    try {
      await work()
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setBusy(false)
    }
  }

  async function exportSmoke(ids: string[], requiredTags: string[]): Promise<OptimizeExportResult> {
    const result = await api.evaluations.optimizeExport({
      evaluation_id: evaluationId,
      selected_ids: caseIds.filter(id => ids.includes(id)),
      ...(requiredTags.length ? { required_tags: requiredTags } : {})
    })
    const name = result.suite.name
    downloadJson(`${name}.json`, result.suite)
    downloadJson(`${name}.report.json`, result.report)
    setStatus(`Downloaded ${name}.json and ${name}.report.json`)
    return result
  }

  function download() {
    void run(async () => {
      await exportSmoke(selected, tags)
    })
  }

  async function loadReport(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0]
    if (!file) return
    setCheck(null)
    setStatus(null)
    try {
      setReport(JSON.parse(await readFileText(file)) as OptimizeReport)
      setReportName(file.name)
      setError(null)
    } catch {
      setReport(null)
      setReportName('')
      setError(`${file.name} is not a JSON file`)
    }
  }

  function checkReport() {
    if (!report) return
    void run(async () => {
      const result = await api.evaluations.optimizeRecheck({
        evaluation_id: evaluationId,
        report,
        ...(tags.length ? { required_tags: tags } : {}),
        ...(pairable ? { reference_arm: referenceArm, candidate_arm: candidateArm } : {})
      })
      setCheck(result)
    })
  }

  function refresh() {
    if (!report || !check) return
    const gone = new Set(check.drift.missing_cases)
    const kept = report.selected_case_ids.filter(id => !gone.has(id))
    void run(async () => {
      await exportSmoke(kept, tags)
      setCheck(null)
      setReport(null)
      setReportName('')
    })
  }

  return (
    <section className="space-y-3 border-t border-border pt-4" aria-labelledby="smoke-heading">
      <h3 id="smoke-heading" className="text-sm font-medium">
        Smoke suite
      </h3>

      <fieldset className="flex flex-wrap gap-3 text-sm">
        <legend className="sr-only">Cases to keep</legend>
        {caseIds.map(id => (
          <label key={id} className="flex items-center gap-1">
            <input
              type="checkbox"
              data-testid={`optimize-case-${id}`}
              checked={selected.includes(id)}
              onChange={event =>
                setSelected(current =>
                  event.target.checked
                    ? [...current, id]
                    : current.filter(existing => existing !== id)
                )
              }
            />
            <span className="font-mono text-xs">{id}</span>
          </label>
        ))}
      </fieldset>

      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Required tags</span>
          <input
            className={inputClass}
            data-testid="optimize-required-tags"
            placeholder="ui, api"
            value={tagText}
            onChange={event => setTagText(event.target.value)}
          />
        </label>
        <Button
          variant="secondary"
          size="sm"
          loading={busy}
          loadingLabel="Preparing…"
          disabled={selected.length === 0}
          data-testid="optimize-export-btn"
          onClick={download}
        >
          Download smoke suite and report
        </Button>
      </div>
      {status && (
        <p className="text-sm" data-testid="optimize-export-status">
          {status}
        </p>
      )}

      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Saved report</span>
          <input
            type="file"
            accept=".json,application/json"
            className="text-sm"
            data-testid="optimize-report-file"
            onChange={event => void loadReport(event)}
          />
        </label>
        <Button
          variant="secondary"
          size="sm"
          loading={busy}
          loadingLabel="Checking…"
          disabled={!report}
          data-testid="optimize-recheck-btn"
          onClick={checkReport}
        >
          Check report for drift
        </Button>
        {reportName && (
          <span className="text-xs text-muted-foreground" data-testid="optimize-report-name">
            {reportName}: {report?.selected_case_ids.length ?? 0} selected case(s)
          </span>
        )}
      </div>

      {error && (
        <Alert variant="error" data-testid="optimize-smoke-error">
          {error}
        </Alert>
      )}

      {check && !check.stale && (
        <p className="text-sm" data-testid="optimize-current">
          The report is current: all {check.selected_case_ids.length} selected case(s) still match
          the suite.
        </p>
      )}

      {check?.stale && (
        <div className="space-y-2" data-testid="optimize-drift">
          <Alert variant="info">The report is stale. A refresh is offered.</Alert>
          <ul className="list-disc space-y-1 pl-5 text-sm">
            {check.reasons.map(reason => (
              <li key={reason.code} data-testid={`optimize-drift-${reason.code}`}>
                {reason.message}
              </li>
            ))}
          </ul>
          <Button
            variant="secondary"
            size="sm"
            disabled={busy}
            data-testid="optimize-refresh-btn"
            onClick={refresh}
          >
            Download refreshed smoke suite and report
          </Button>
        </div>
      )}
    </section>
  )
}
