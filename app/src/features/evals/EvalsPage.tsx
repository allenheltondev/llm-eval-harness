/**
 * The Evals tab: a determinism-evaluation launcher, a results panel for
 * whichever evaluation is selected, and the list of past evaluations, which
 * can be compared by model (`ModelComparisonView`) or searched for the ones of
 * a suite that can be read together (`OptimizeView`).
 *
 * Only one evaluation is ever "followed" client-side (`evalStore.activeEvaluationId`);
 * selecting a running/pending row attaches to it with `followEvaluation` so its
 * live progress shows here, while selecting a finished row just renders the
 * result already carried on its list entry (`EvaluationDetail.result`) — no
 * extra fetch needed, though `refreshEvaluation` is used to pick up the final
 * status right after a cancel.
 */

import { useEffect, useRef, useState, type MouseEvent } from 'react'
import {
  Alert,
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ErrorState,
  SkeletonLoader,
  StatusBadge
} from '@readysetcloud/ui'
import { statusTone } from '../../components/status'
import DeterminismLauncher from './DeterminismLauncher'
import EvalProgress from './EvalProgress'
import EvalResultView from './EvalResultView'
import EvaluationDetailView, { sourceLabel } from './EvaluationDetailView'
import EvaluationTags from './EvaluationTags'
import ModelComparisonView from './ModelComparisonView'
import OptimizeView from './OptimizeView'
import { useEvalStore } from '../../stores'
import { api } from '../../api'
import type { EvaluationDetail, EvaluationListParams, EvaluationStatus } from '../../api'

const STATUS_LABELS: Record<string, string> = {
  pending: 'Pending',
  running: 'Running',
  completed: 'Completed',
  error: 'Error',
  cancelled: 'Cancelled'
}

function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? status
}

function isCancellable(status: EvaluationStatus | string): boolean {
  return status === 'pending' || status === 'running'
}

function formatTs(ts: string): string {
  const date = new Date(ts)
  return Number.isNaN(date.getTime()) ? ts : date.toLocaleString()
}

interface EvalsPageProps {
  /** An evaluation to open on arrival — the `#/evals/<id>` link the CLI prints. */
  evaluationId?: string | null
  /** Told when the open evaluation changes, so the address bar can follow. */
  onSelectEvaluation?: (evaluationId: string | null) => void
  /** Suite evaluations to show side by side — the `#/evals/compare/<id>,<id>` link. */
  compareIds?: string[] | null
  /** Told when a comparison is opened (the ids) or closed (`null`), so the address bar follows. */
  onCompare?: (evaluationIds: string[] | null) => void
  /** Whether Optimize is open — the `#/evals/optimize` link. */
  optimize?: boolean
  /** Told when Optimize is opened or closed, so the address bar can follow. */
  onOptimize?: (open: boolean) => void
}

/** Most models one comparison may hold; the API refuses more. */
const MAX_COMPARED = 6

/** A suite evaluation that has stopped running, so it has a result to compare. */
function isComparable(row: EvaluationDetail): boolean {
  return row.kind === 'suite' && !isCancellable(row.status)
}

export default function EvalsPage({
  evaluationId = null,
  onSelectEvaluation,
  compareIds = null,
  onCompare,
  optimize = false,
  onOptimize
}: EvalsPageProps = {}) {
  const evaluations = useEvalStore(state => state.evaluations)
  const listLoading = useEvalStore(state => state.listLoading)
  const listError = useEvalStore(state => state.listError)
  const nextCursor = useEvalStore(state => state.nextCursor)
  const loadEvaluations = useEvalStore(state => state.loadEvaluations)
  const loadMoreEvaluations = useEvalStore(state => state.loadMoreEvaluations)
  const refreshEvaluation = useEvalStore(state => state.refreshEvaluation)

  const activeEvaluationId = useEvalStore(state => state.activeEvaluationId)
  const activeStatus = useEvalStore(state => state.status)
  const activeResult = useEvalStore(state => state.result)
  const followEvaluation = useEvalStore(state => state.followEvaluation)
  const cancelEvaluation = useEvalStore(state => state.cancelEvaluation)

  const [selectedId, setSelectedIdState] = useState<string | null>(evaluationId)
  const [cloudFilter, setCloudFilter] = useState(false)
  // Tags the list is narrowed to: an evaluation must carry every one.
  const [tagFilter, setTagFilter] = useState<string[]>([])
  // Suite evaluations ticked for a model comparison.
  const [checkedIds, setCheckedIds] = useState<string[]>([])
  const [optimizing, setOptimizingState] = useState(optimize)
  const optimizeButton = useRef<HTMLButtonElement>(null)
  // An evaluation opened by link need not be on the loaded page of the list
  // (an older one, or one from the other lane), so it is fetched on its own.
  const [linked, setLinked] = useState<EvaluationDetail | null>(null)
  const [linkedError, setLinkedError] = useState<string | null>(null)
  // The filter the list was last loaded under: a change is a switch, a repeat is not.
  const filterKey = JSON.stringify([cloudFilter, tagFilter])
  const loadedFilter = useRef(filterKey)

  function setSelectedId(id: string | null) {
    setSelectedIdState(id)
    onSelectEvaluation?.(id)
  }

  function setOptimizing(open: boolean) {
    setOptimizingState(open)
    onOptimize?.(open)
  }

  const listFilters: EvaluationListParams = {
    ...(cloudFilter ? { execution: 'cloud' as const } : {}),
    ...(tagFilter.length > 0 ? { tags: tagFilter } : {})
  }

  function addTagFilter(tag: string) {
    setTagFilter(current => (current.includes(tag) ? current : [...current, tag]))
  }

  function removeTagFilter(tag: string) {
    setTagFilter(current => current.filter(existing => existing !== tag))
  }

  useEffect(() => {
    void loadEvaluations(listFilters)
    // Switching the filter drops the previous selection: a cursor (and the
    // rows it paged in) is only valid for the filter set it was issued under.
    // Compared with the filter last loaded rather than flagged "first run",
    // so neither the page mounting nor React StrictMode's second effect pass
    // in development counts as a switch, and a selection that arrived by
    // link is kept.
    // Optimize stays open through a switch, since it reads the history the
    // filter names; with nothing selected, reporting so would route away from it.
    if (loadedFilter.current !== filterKey) {
      loadedFilter.current = filterKey
      if (selectedId !== null || !optimizing) setSelectedId(null)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterKey, loadEvaluations])

  // A link followed while already on this tab (or the back button).
  useEffect(() => {
    setSelectedIdState(evaluationId)
  }, [evaluationId])

  useEffect(() => {
    setOptimizingState(optimize)
  }, [optimize])

  const listed = evaluations.find(row => row.id === selectedId) ?? null

  useEffect(() => {
    setLinkedError(null)
    if (selectedId === null || listed !== null) {
      setLinked(null)
      return
    }
    if (linked?.id === selectedId) return
    let cancelled = false
    api.evaluations
      .get(selectedId)
      .then(detail => {
        if (!cancelled) setLinked(detail)
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setLinked(null)
          setLinkedError(error instanceof Error ? error.message : String(error))
        }
      })
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedId, listed === null])

  function toggleChecked(id: string, checked: boolean) {
    setCheckedIds(current =>
      checked ? (current.includes(id) ? current : [...current, id]) : current.filter(x => x !== id)
    )
  }

  function handleSelectRow(row: EvaluationDetail) {
    setSelectedId(row.id)
  }

  async function handleCancelRow(row: EvaluationDetail, event: MouseEvent) {
    event.stopPropagation()
    if (row.id !== activeEvaluationId) void followEvaluation(row.id)
    await cancelEvaluation()
    await refreshEvaluation(row.id)
  }

  const selectedRow = listed ?? (linked?.id === selectedId ? linked : null)
  const selectedStatus = selectedRow?.status ?? null

  // An evaluation still in flight is followed live, however it was selected --
  // a clicked row, or a link (the CLI prints one as it starts) that may only
  // resolve once the row has been fetched. The active id is read at the time,
  // not depended on: following sets it, and a newly launched evaluation
  // replacing it must not pull the selection's stream back.
  useEffect(() => {
    if (selectedId === null || selectedStatus === null || !isCancellable(selectedStatus)) return
    if (useEvalStore.getState().activeEvaluationId === selectedId) return
    void followEvaluation(selectedId)
  }, [selectedId, selectedStatus, followEvaluation])
  const isSelectedActive = selectedId !== null && selectedId === activeEvaluationId
  const showLiveProgress =
    isSelectedActive &&
    (activeStatus === 'starting' || activeStatus === 'running' || activeStatus === 'grading')
  const resultToShow = isSelectedActive
    ? (activeResult ?? selectedRow?.result ?? null)
    : (selectedRow?.result ?? null)

  return (
    <div className="space-y-6" data-testid="evals-page">
      {compareIds && compareIds.length >= 2 && (
        <ModelComparisonView
          evaluationIds={compareIds}
          onClose={() => {
            setCheckedIds([])
            onCompare?.(null)
          }}
        />
      )}

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 lg:gap-6">
        <DeterminismLauncher onStarted={id => setSelectedId(id)} />

        <Card role="region" aria-labelledby="eval-results-heading">
          <CardHeader>
            <h2 id="eval-results-heading" className="card-title">
              Results
            </h2>
          </CardHeader>

          <CardBody>
            {selectedId === null && (
              <EmptyState
                title="No evaluation selected"
                description="Start a new evaluation or select one from the list below to see its results."
              />
            )}

            {selectedId !== null && showLiveProgress && <EvalProgress />}

            {selectedId !== null && !showLiveProgress && resultToShow && (
              <EvalResultView result={resultToShow} />
            )}

            {selectedId !== null && linkedError && !selectedRow && (
              <Alert variant="error" data-testid="eval-link-error">
                Could not load evaluation {selectedId}: {linkedError}
              </Alert>
            )}

            {selectedId !== null && !showLiveProgress && !resultToShow && !linkedError && (
              <p className="text-sm text-muted-foreground" data-testid="eval-no-result">
                {isSelectedActive && activeStatus === 'error'
                  ? 'The evaluation failed before it produced a result.'
                  : isSelectedActive && activeStatus === 'cancelled'
                    ? 'The evaluation was cancelled before it produced a result.'
                    : 'This evaluation has no result yet.'}
              </p>
            )}
          </CardBody>
        </Card>
      </div>

      {selectedRow && (
        <EvaluationDetailView
          evaluation={selectedRow}
          result={resultToShow}
          onSelectTag={addTagFilter}
        />
      )}

      {optimizing && (
        <OptimizeView
          execution={cloudFilter ? 'cloud' : undefined}
          onClose={() => {
            setOptimizing(false)
            optimizeButton.current?.focus()
          }}
        />
      )}

      <Card role="region" aria-labelledby="eval-list-heading">
        <CardHeader className="flex flex-wrap items-center justify-between gap-3">
          <h2 id="eval-list-heading" className="card-title">
            Past evaluations
          </h2>
          <div className="flex flex-wrap items-center gap-3">
            {tagFilter.length > 0 && (
              <div className="flex flex-wrap items-center gap-1" data-testid="eval-tag-filter">
                <span className="text-xs font-medium text-muted-foreground">Tagged</span>
                {tagFilter.map(tag => (
                  <button
                    key={tag}
                    type="button"
                    className="inline-flex items-center gap-1 rounded-full border border-primary-600 bg-primary-50 px-2 py-0.5 text-xs font-mono text-foreground cursor-pointer"
                    aria-label={`Stop filtering by tag ${tag}`}
                    data-testid={`eval-tag-filter-${tag}`}
                    onClick={() => removeTagFilter(tag)}
                  >
                    {tag}
                    <span aria-hidden="true">×</span>
                  </button>
                ))}
              </div>
            )}
            {checkedIds.length > 0 && (
              <Button
                variant="secondary"
                size="sm"
                disabled={checkedIds.length < 2}
                onClick={() => onCompare?.(checkedIds)}
                data-testid="eval-compare-btn"
              >
                Compare models ({checkedIds.length})
              </Button>
            )}
            <Button
              ref={optimizeButton}
              variant="secondary"
              size="sm"
              aria-expanded={optimizing}
              aria-controls="optimize"
              onClick={() => setOptimizing(!optimizing)}
              data-testid="eval-optimize-btn"
            >
              Optimize
            </Button>
            {/* A lone filter checkbox sits inline in the header, so it keeps its
                wrapping label rather than a stacked Field. */}
            <label className="flex items-center gap-2 text-xs font-medium text-muted-foreground cursor-pointer">
              <input
                type="checkbox"
                data-testid="eval-cloud-filter"
                className="h-4 w-4 rounded border-border accent-primary-600"
                checked={cloudFilter}
                onChange={event => setCloudFilter(event.target.checked)}
              />
              Cloud
            </label>
          </div>
        </CardHeader>

        <CardBody>
          {listLoading && evaluations.length === 0 && (
            <div role="status" data-testid="eval-list-loading">
              <span className="sr-only">Loading evaluations…</span>
              <SkeletonLoader count={3} />
            </div>
          )}

          {listError && (
            <ErrorState
              className="mb-3"
              heading="Could not load evaluations"
              message={listError.message}
              action={{ label: 'Retry', onClick: () => void loadEvaluations(listFilters) }}
            />
          )}

          {!listLoading && evaluations.length === 0 && !listError && (
            <EmptyState
              title={tagFilter.length > 0 ? 'No evaluations with these tags' : 'No evaluations yet'}
              description={
                tagFilter.length > 0
                  ? nextCursor
                    ? 'None on this page. Load more to keep looking.'
                    : 'Remove a tag above to see more.'
                  : 'Evaluations started here or from the CLI will be listed here.'
              }
            />
          )}

          {evaluations.length > 0 && (
            <ul className="divide-y divide-border" data-testid="eval-list">
              {evaluations.map(row => (
                <li key={row.id}>
                  {/* A `div[role=button]`, not a real `<button>`: a Cancel button lives inside
                      it, and nesting interactive controls inside a `<button>` is invalid HTML. */}
                  <div
                    role="button"
                    tabIndex={0}
                    data-testid={`eval-row-${row.id}`}
                    onClick={() => handleSelectRow(row)}
                    onKeyDown={event => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault()
                        handleSelectRow(row)
                      }
                    }}
                    className={`w-full text-left py-2 px-2 -mx-2 rounded-lg flex flex-wrap items-center justify-between gap-2 hover:bg-muted/50 cursor-pointer ${
                      selectedId === row.id ? 'bg-primary-50' : ''
                    }`}
                  >
                    <div className="flex flex-wrap items-center gap-2 min-w-0">
                      <span className="text-xs font-medium text-muted-foreground uppercase">
                        {row.kind}
                      </span>
                      <Badge
                        variant={row.execution === 'cloud' ? 'primary' : 'neutral'}
                        data-testid={`eval-lane-${row.id}`}
                      >
                        {row.execution}
                      </Badge>
                      {row.config.arm && (
                        <Badge variant="neutral" data-testid={`eval-arm-${row.id}`}>
                          {row.config.arm.name}
                          {row.config.arm.baseline ? ' · baseline' : ''}
                        </Badge>
                      )}
                      {sourceLabel(row.source) && (
                        <Badge variant="primary" data-testid={`eval-source-${row.id}`}>
                          {sourceLabel(row.source)}
                        </Badge>
                      )}
                      <StatusBadge tone={statusTone(row.status)} role={undefined}>
                        {statusLabel(row.status)}
                      </StatusBadge>
                      <span className="text-xs text-muted-foreground">{formatTs(row.ts)}</span>
                      <EvaluationTags
                        tags={row.tags}
                        testId={`eval-tags-${row.id}`}
                        onSelect={addTagFilter}
                      />
                    </div>

                    <div className="flex items-center gap-2">
                      {isComparable(row) && (
                        <input
                          type="checkbox"
                          aria-label={`Compare evaluation ${row.id}`}
                          data-testid={`eval-compare-checkbox-${row.id}`}
                          className="h-4 w-4 rounded border-border accent-primary-600"
                          checked={checkedIds.includes(row.id)}
                          disabled={
                            checkedIds.length >= MAX_COMPARED && !checkedIds.includes(row.id)
                          }
                          onClick={event => event.stopPropagation()}
                          onKeyDown={event => event.stopPropagation()}
                          onChange={event => toggleChecked(row.id, event.target.checked)}
                        />
                      )}
                      {row.result?.grade && (
                        <span className="text-sm font-semibold text-foreground">
                          {row.result.grade}
                        </span>
                      )}
                      {row.result?.score !== null && row.result?.score !== undefined && (
                        <span className="text-xs text-muted-foreground">
                          {row.result.score}/100
                        </span>
                      )}
                      {isCancellable(row.status) && (
                        <Button
                          variant="secondary"
                          size="sm"
                          onClick={event => void handleCancelRow(row, event)}
                        >
                          Cancel
                        </Button>
                      )}
                    </div>
                  </div>
                </li>
              ))}
            </ul>
          )}

          {nextCursor && (
            <Button
              variant="secondary"
              size="sm"
              className="mt-3"
              loading={listLoading}
              loadingLabel="Loading…"
              onClick={() => void loadMoreEvaluations()}
            >
              Load more
            </Button>
          )}
        </CardBody>
      </Card>
    </div>
  )
}
