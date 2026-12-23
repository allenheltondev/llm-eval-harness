/**
 * Export a runnable smoke suite and check it for drift (#120).
 *
 * The source suite is only read, never changed. Export downloads two separate
 * files: the smoke suite and a versioned optimization report. Reopening a
 * report and the current suite checks for changed cases, lost tag coverage and
 * newly missed regressions, and offers to refresh the selection.
 */

import { useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader } from '@readysetcloud/ui'
import { api } from '../../api'
import type { OptimizeRecheckResult } from '../../api'

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

function download(filename: string, data: unknown) {
  const url = URL.createObjectURL(
    new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
  )
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  URL.revokeObjectURL(url)
}

function parseObject(text: string, label: string): Record<string, unknown> {
  let value: unknown
  try {
    value = JSON.parse(text)
  } catch {
    throw new Error(`${label} is not valid JSON`)
  }
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error(`${label} must be a JSON object`)
  }
  return value as Record<string, unknown>
}

export default function OptimizeExportPanel() {
  const [suiteText, setSuiteText] = useState('')
  const [selected, setSelected] = useState('')
  const [reportText, setReportText] = useState('')
  const [result, setResult] = useState<OptimizeRecheckResult | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const ids = (value: string) =>
    value
      .split(',')
      .map(part => part.trim())
      .filter(Boolean)

  async function run(action: () => Promise<void>) {
    setError(null)
    setNotice(null)
    try {
      await action()
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
    }
  }

  async function exportSuite(selectedIds: string[]) {
    const suite = parseObject(suiteText, 'Source suite')
    const exported = await api.evaluations.optimizeExport({ suite, selected_ids: selectedIds })
    const base = String(exported.suite.name ?? 'smoke-suite')
    download(`${base}.json`, exported.suite)
    download(`${base}.report.json`, exported.report)
    setReportText(JSON.stringify(exported.report, null, 2))
    setResult(null)
    setNotice(`Downloaded ${base}.json and ${base}.report.json. The source suite is unchanged.`)
  }

  const recheck = () =>
    run(async () => {
      const report = parseObject(reportText, 'Report')
      const suite = parseObject(suiteText, 'Current suite')
      setResult(await api.evaluations.optimizeRecheck({ report, suite }))
    })

  const refresh = () =>
    run(async () => {
      if (!result) return
      const missing = new Set(result.drift.missing_cases)
      const kept = result.selected_case_ids.filter(id => !missing.has(id))
      await exportSuite(kept)
    })

  function readFile(file: File | undefined, set: (text: string) => void) {
    if (!file) return
    void file.text().then(set)
  }

  return (
    <Card role="region" aria-labelledby="optimize-export-heading">
      <CardHeader>
        <h2 id="optimize-export-heading" className="card-title">
          Export a smoke suite
        </h2>
      </CardHeader>
      <CardBody className="space-y-4">
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Source suite (JSON)</span>
          <textarea
            className={`${inputClass} font-mono text-xs`}
            rows={4}
            data-testid="export-suite"
            value={suiteText}
            onChange={event => setSuiteText(event.target.value)}
          />
          <input
            type="file"
            accept=".json,application/json"
            aria-label="Load suite file"
            onChange={event => readFile(event.target.files?.[0], setSuiteText)}
          />
        </label>
        <div className="flex flex-wrap items-end gap-3">
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium">Selected case ids (comma separated)</span>
            <input
              className={inputClass}
              data-testid="export-selected"
              value={selected}
              onChange={event => setSelected(event.target.value)}
            />
          </label>
          <Button
            variant="secondary"
            size="sm"
            data-testid="export-btn"
            onClick={() => void run(() => exportSuite(ids(selected)))}
          >
            Download suite and report
          </Button>
        </div>

        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Optimization report (JSON)</span>
          <textarea
            className={`${inputClass} font-mono text-xs`}
            rows={4}
            data-testid="export-report"
            value={reportText}
            onChange={event => setReportText(event.target.value)}
          />
          <input
            type="file"
            accept=".json,application/json"
            aria-label="Load report file"
            onChange={event => readFile(event.target.files?.[0], setReportText)}
          />
        </label>
        <Button
          variant="secondary"
          size="sm"
          data-testid="recheck-btn"
          onClick={() => void recheck()}
        >
          Check for drift against the suite above
        </Button>

        {notice && <Alert variant="success">{notice}</Alert>}
        {error && (
          <Alert variant="error" data-testid="export-error">
            {error}
          </Alert>
        )}

        {result && (
          <div className="space-y-2" data-testid="recheck-result">
            {result.stale ? (
              <>
                <Alert variant="info">This report is stale.</Alert>
                <ul className="list-disc pl-5 text-sm">
                  {result.reasons.map(reason => (
                    <li key={reason}>{reason}</li>
                  ))}
                </ul>
                {result.refresh_offered && (
                  <Button size="sm" data-testid="refresh-btn" onClick={() => void refresh()}>
                    Refresh the selection
                  </Button>
                )}
              </>
            ) : (
              <p className="text-sm">No drift: the report still matches the suite.</p>
            )}
          </div>
        )}
      </CardBody>
    </Card>
  )
}
