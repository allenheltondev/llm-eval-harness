/**
 * The typed API client: one thin function per backend endpoint.
 *
 * Nothing here holds state, caches, or retries — it maps arguments onto URLs
 * and response bodies onto the types in `./types`. Paths are relative to
 * `/api/v1` (see `http.apiUrl`).
 */

import { http } from './http'
import { getNdjson, streamNdjson, type StreamOptions } from './stream'
import type {
  ArmComparison,
  BenchGroupings,
  BenchSet,
  BenchSetSave,
  TaskTagChange,
  AttemptComparison,
  AttemptRef,
  BenchCreate,
  BenchDispatchResult,
  BenchmarkCatalog,
  BenchmarkComparison,
  BenchmarkList,
  BenchmarkReport,
  BenchTaskCreate,
  ProductionComparison,
  BenchPreflight,
  StoredBench,
  SuiteLaunch,
  SuiteRun,
  SuiteSave,
  SuiteSummary,
  SuiteVersion,
  EvalStreamEvent,
  EvaluationDetail,
  EvaluationListParams,
  EvaluationRequest,
  GuardrailConfig,
  GuardrailDetail,
  GuardrailListResponse,
  GuardrailVersionCreateRequest,
  GuardrailVersionListResponse,
  GuardrailVersionSummary,
  HealthResponse,
  McpKey,
  McpKeyCreate,
  McpKeyList,
  McpServer,
  MintedMcpKey,
  McpServerCreate,
  McpServerListResponse,
  McpServerUpdate,
  McpTestResult,
  ModelComparison,
  OptimizeHistoryParams,
  OptimizeHistoryPreview,
  OptimizeReliability,
  OptimizeReliabilityParams,
  ModelListResponse,
  Page,
  RunDetail,
  RunListFilters,
  RunListParams,
  RunRequest,
  RunStreamEvent,
  RunSummary,
  ToolsResponse,
  TrajectoryCompareParams,
  TrajectoryComparison,
  UpdraftSettings
} from './types'

/** Options accepted by every plain (non-streaming) call. */
export interface CallOptions {
  signal?: AbortSignal
}

const encode = encodeURIComponent

/* -------------------------------------------------------------------------- */
/* Models                                                                     */
/* -------------------------------------------------------------------------- */

const models = {
  /** `GET /models` -> `{models, cached}`. */
  list: (options: CallOptions = {}): Promise<ModelListResponse> =>
    http.get<ModelListResponse>('/models', { signal: options.signal })
}

/* -------------------------------------------------------------------------- */
/* Tools                                                                      */
/* -------------------------------------------------------------------------- */

/** `GET /tools` -> `{toolsets}`: the named toolsets a run can execute with. */
const tools = (options: CallOptions = {}): Promise<ToolsResponse> =>
  http.get<ToolsResponse>('/tools', { signal: options.signal })

/* -------------------------------------------------------------------------- */
/* MCP servers                                                                */
/* -------------------------------------------------------------------------- */

const mcpServers = {
  /** `GET /mcp-servers` -> `{servers}` (oldest first; header names only). */
  list: (options: CallOptions = {}): Promise<McpServerListResponse> =>
    http.get<McpServerListResponse>('/mcp-servers', { signal: options.signal }),

  /** `GET /mcp-servers/{id}`. */
  get: (serverId: string, options: CallOptions = {}): Promise<McpServer> =>
    http.get<McpServer>(`/mcp-servers/${encode(serverId)}`, { signal: options.signal }),

  /** `POST /mcp-servers` -> 201. A bad URL is a 400 `invalid_mcp_url`. */
  create: (body: McpServerCreate, options: CallOptions = {}): Promise<McpServer> =>
    http.post<McpServer>('/mcp-servers', body, { signal: options.signal }),

  /** `PUT /mcp-servers/{id}` — `headers` is a patch (`null` removes one). */
  update: (
    serverId: string,
    body: McpServerUpdate,
    options: CallOptions = {}
  ): Promise<McpServer> =>
    http.put<McpServer>(`/mcp-servers/${encode(serverId)}`, body, { signal: options.signal }),

  /** `DELETE /mcp-servers/{id}` -> 204. */
  remove: (serverId: string, options: CallOptions = {}): Promise<void> =>
    http.delete<void>(`/mcp-servers/${encode(serverId)}`, { signal: options.signal }),

  /**
   * `POST /mcp-servers/{id}/test` — connect and list the server's tools. An
   * unreachable server is a 200 with `ok: false`, not an HTTP error.
   */
  test: (serverId: string, options: CallOptions = {}): Promise<McpTestResult> =>
    http.post<McpTestResult>(`/mcp-servers/${encode(serverId)}/test`, undefined, {
      signal: options.signal
    })
}

/* -------------------------------------------------------------------------- */
/* Runs                                                                       */
/* -------------------------------------------------------------------------- */

const runs = {
  /**
   * `POST /runs` with `stream: false` — executes the run and resolves with the
   * persisted `RunDetail`. In-band failures surface as an `ApiError` (the
   * server converts them to a 500/502 envelope carrying `run_id`).
   */
  create: (body: RunRequest, options: CallOptions = {}): Promise<RunDetail> =>
    http.post<RunDetail>('/runs', { ...body, stream: false }, { signal: options.signal }),

  /**
   * `POST /runs` with `stream: true` — NDJSON. `onEvent` fires per event in
   * order; the promise resolves when `run_complete` has been delivered and the
   * server closes the stream. Aborting rejects with `StreamAbortedError` and
   * disconnects, which persists the run as `cancelled`.
   */
  stream: (body: RunRequest, options: StreamOptions<RunStreamEvent>): Promise<void> =>
    streamNdjson<RunStreamEvent>('/runs', { ...body, stream: true }, options),

  /**
   * `GET /runs` -> `Page<RunSummary>` (newest first). `execution: 'cloud'`
   * reads the DynamoDB `RUN` GSI1 partition instead of SQLite.
   */
  list: (params: RunListParams = {}, options: CallOptions = {}): Promise<Page<RunSummary>> =>
    http.get<Page<RunSummary>>('/runs', {
      query: {
        model_id: params.model_id,
        status: params.status,
        since: params.since,
        cursor: params.cursor,
        limit: params.limit,
        execution: params.execution
      },
      signal: options.signal
    }),

  /** `GET /runs/{id}`. */
  get: (runId: string, options: CallOptions = {}): Promise<RunDetail> =>
    http.get<RunDetail>(`/runs/${encode(runId)}`, { signal: options.signal }),

  /** `DELETE /runs/{id}` -> 204. */
  remove: (runId: string, options: CallOptions = {}): Promise<void> =>
    http.delete<void>(`/runs/${encode(runId)}`, { signal: options.signal }),

  /**
   * `GET /runs` with `Accept: application/x-ndjson` — streams every matching
   * run as a full `RunDetail` per line, ignoring cursor/limit.
   */
  exportAll: (
    filters: RunListFilters,
    options: StreamOptions<RunDetail>
  ): Promise<void> =>
    getNdjson<RunDetail>('/runs', {
      ...options,
      query: {
        model_id: filters.model_id,
        status: filters.status,
        since: filters.since
      }
    })
}

/* -------------------------------------------------------------------------- */
/* Evaluations                                                                */
/* -------------------------------------------------------------------------- */

const evaluations = {
  /**
   * `POST /evaluations` -> 202 with the `pending` row. The work then runs in
   * the background; follow it with `events(id)` and re-read it with `get(id)`.
   * A `determinism` body needs `run_config`, a `grade` body needs `run_ids` —
   * either missing is a 400 envelope, and an unknown `run_id` is a 404.
   */
  create: (body: EvaluationRequest, options: CallOptions = {}): Promise<EvaluationDetail> =>
    http.post<EvaluationDetail>('/evaluations', body, { signal: options.signal }),

  /**
   * `GET /evaluations` -> `Page<EvaluationDetail>`. `execution: 'cloud'` reads
   * the DynamoDB `EVAL` GSI1 partition instead of SQLite.
   */
  list: (
    params: EvaluationListParams = {},
    options: CallOptions = {}
  ): Promise<Page<EvaluationDetail>> =>
    http.get<Page<EvaluationDetail>>('/evaluations', {
      query: {
        kind: params.kind,
        status: params.status,
        tag: params.tags,
        cursor: params.cursor,
        limit: params.limit,
        execution: params.execution
      },
      signal: options.signal
    }),

  /**
   * `GET /evaluations/compare?ids=..` — one suite's evaluations as arms, ranked.
   * Two to twelve ids. `baseline` (an evaluation id or an arm's label) turns on
   * the fallback analysis; without it the arm tagged as baseline is used, if any.
   * A 400 names why a set cannot be compared (`compare_not_suite`,
   * `compare_different_suites`, `compare_duplicate_model`, `compare_duplicate_arm`,
   * `compare_unknown_baseline`).
   */
  compare: (
    ids: string[],
    options: CallOptions & { baseline?: string } = {}
  ): Promise<ModelComparison> =>
    http.get<ModelComparison>('/evaluations/compare', {
      query: { ids, baseline: options.baseline },
      signal: options.signal
    }),

  /**
   * `GET /evaluations/optimize-history` — the compatible history of one suite
   * for optimization, with exclusion reasons and optional paired arms (#115).
   */
  optimizeHistory: (
    params: OptimizeHistoryParams,
    options: CallOptions = {}
  ): Promise<OptimizeHistoryPreview> =>
    http.get<OptimizeHistoryPreview>('/evaluations/optimize-history', {
      query: { ...params },
      signal: options.signal
    }),

  /**
   * `GET /evaluations/optimize-reliability` — per-case reliability, regressions and
   * overlap for one reference/candidate arm pair, sorted server-side (#116).
   */
  optimizeReliability: (
    params: OptimizeReliabilityParams,
    options: CallOptions = {}
  ): Promise<OptimizeReliability> =>
    http.get<OptimizeReliability>('/evaluations/optimize-reliability', {
      query: { ...params },
      signal: options.signal
    }),

  /** `GET /evaluations/{id}`. */
  get: (evaluationId: string, options: CallOptions = {}): Promise<EvaluationDetail> =>
    http.get<EvaluationDetail>(`/evaluations/${encode(evaluationId)}`, { signal: options.signal }),

  /**
   * `GET /evaluations/{id}/events` — NDJSON progress stream. Events are
   * retained, so a late subscriber replays the log from the beginning; the
   * stream always ends with `eval_complete`.
   */
  events: (evaluationId: string, options: StreamOptions<EvalStreamEvent>): Promise<void> =>
    getNdjson<EvalStreamEvent>(`/evaluations/${encode(evaluationId)}/events`, options),

  /**
   * `DELETE /evaluations/{id}` — cancel a running evaluation (204). Resolves
   * only once `cancelled` is persisted. An already-finished evaluation is a
   * 409 `conflict` (`ApiError.detail.status` carries its final status).
   */
  cancel: (evaluationId: string, options: CallOptions = {}): Promise<void> =>
    http.delete<void>(`/evaluations/${encode(evaluationId)}`, { signal: options.signal })
}

/* -------------------------------------------------------------------------- */
/* Guardrails                                                                 */
/* -------------------------------------------------------------------------- */

const versions = {
  /** `GET /guardrails/{id}/versions` -> `{versions}` (includes DRAFT). */
  list: (guardrailId: string, options: CallOptions = {}): Promise<GuardrailVersionListResponse> =>
    http.get<GuardrailVersionListResponse>(`/guardrails/${encode(guardrailId)}/versions`, {
      signal: options.signal
    }),

  /** `POST /guardrails/{id}/versions` -> 201; publishes the current DRAFT. */
  create: (
    guardrailId: string,
    body: GuardrailVersionCreateRequest = {},
    options: CallOptions = {}
  ): Promise<GuardrailVersionSummary> =>
    http.post<GuardrailVersionSummary>(`/guardrails/${encode(guardrailId)}/versions`, body, {
      signal: options.signal
    })
}

const guardrails = {
  /** `GET /guardrails` -> `{guardrails}`. */
  list: (
    params: { max_results?: number } = {},
    options: CallOptions = {}
  ): Promise<GuardrailListResponse> =>
    http.get<GuardrailListResponse>('/guardrails', {
      query: { max_results: params.max_results },
      signal: options.signal
    }),

  /** `GET /guardrails/{id}` (defaults to the DRAFT working copy). */
  get: (
    guardrailId: string,
    params: { version?: string } = {},
    options: CallOptions = {}
  ): Promise<GuardrailDetail> =>
    http.get<GuardrailDetail>(`/guardrails/${encode(guardrailId)}`, {
      query: { version: params.version },
      signal: options.signal
    }),

  /** `POST /guardrails` -> 201 `GuardrailDetail`. */
  create: (body: GuardrailConfig, options: CallOptions = {}): Promise<GuardrailDetail> =>
    http.post<GuardrailDetail>('/guardrails', body, { signal: options.signal }),

  /** `PUT /guardrails/{id}` — updates the DRAFT working copy. */
  update: (
    guardrailId: string,
    body: GuardrailConfig,
    options: CallOptions = {}
  ): Promise<GuardrailDetail> =>
    http.put<GuardrailDetail>(`/guardrails/${encode(guardrailId)}`, body, {
      signal: options.signal
    }),

  /** `DELETE /guardrails/{id}` -> 204 (a numbered `version` deletes just it). */
  remove: (
    guardrailId: string,
    params: { version?: string } = {},
    options: CallOptions = {}
  ): Promise<void> =>
    http.delete<void>(`/guardrails/${encode(guardrailId)}`, {
      query: { version: params.version },
      signal: options.signal
    }),

  versions
}

/* -------------------------------------------------------------------------- */

/* -------------------------------------------------------------------------- */
/* Agent-job benchmarks                                                       */
/* -------------------------------------------------------------------------- */

const benchmarks = {
  /** `GET /agent-jobs/benchmarks` -> the benchmarks with jobs finished in the window (30 days). */
  list: (options: CallOptions = {}): Promise<BenchmarkList> =>
    http.get<BenchmarkList>('/agent-jobs/benchmarks', { signal: options.signal }),

  /** `GET /agent-jobs/benchmarks/{benchmark_id}` -> the benchmark's paired report. */
  get: (benchmarkId: string, options: CallOptions = {}): Promise<BenchmarkReport> =>
    http.get<BenchmarkReport>(`/agent-jobs/benchmarks/${encode(benchmarkId)}`, {
      signal: options.signal
    }),

  /**
   * `GET /agent-jobs/benchmark-comparison?benchmark=A&benchmark=B` -> whether the benchmarks
   * compare: the same tasks, run on the same base and issue text, under one reviewer.
   */
  compare: (benchmarkIds: string[], options: CallOptions = {}): Promise<BenchmarkComparison> =>
    http.get<BenchmarkComparison>(
      `/agent-jobs/benchmark-comparison?${benchmarkIds.map(id => `benchmark=${encode(id)}`).join('&')}`,
      { signal: options.signal }
    ),

  /**
   * `GET /agent-jobs/benchmarks/{benchmark_id}/production` -> its tier routes beside production
   * outcomes in the window (default: the last 30 days). Read-only: proposals are never applied.
   */
  production: (benchmarkId: string, options: CallOptions = {}): Promise<ProductionComparison> =>
    http.get<ProductionComparison>(`/agent-jobs/benchmarks/${encode(benchmarkId)}/production`, {
      signal: options.signal
    }),

  /**
   * `GET /agent-jobs/trajectory-compare` — two attempts (native runs, Updraft
   * jobs, or benchmark case/arm/trial selections) side by side (#122).
   */
  trajectoryCompare: (
    params: TrajectoryCompareParams,
    options: CallOptions = {}
  ): Promise<TrajectoryComparison> =>
    http.get<TrajectoryComparison>('/agent-jobs/trajectory-compare', {
      query: { ...params },
      signal: options.signal
    })
}

/* -------------------------------------------------------------------------- */
/* Two attempts side by side (#122)                                           */
/* -------------------------------------------------------------------------- */

const attempts = {
  /**
   * `GET /attempts/compare` -> what two attempts recorded, how they match, and what the pair
   * supports. Either side may be a run or an agent job. Mismatched attempts are an answer, not
   * an error; one the signed-in user may not see is a 403 `trajectory_restricted`.
   */
  compare: (
    left: AttemptRef,
    right: AttemptRef,
    options: CallOptions = {}
  ): Promise<AttemptComparison> =>
    http.get<AttemptComparison>('/attempts/compare', {
      query: {
        left_source: left.source,
        left: left.id,
        right_source: right.source,
        right: right.id
      },
      signal: options.signal
    })
}

/* -------------------------------------------------------------------------- */
/* Benches: benchmarks built in the app                                       */
/* -------------------------------------------------------------------------- */

const benches = {
  /** `GET /benchmark-catalog` -> what Updraft can benchmark (400 `updraft_unavailable` when not connected). */
  catalog: (repository?: string, options: CallOptions = {}): Promise<BenchmarkCatalog> =>
    http.get<BenchmarkCatalog>('/benchmark-catalog', {
      query: { repository },
      signal: options.signal
    }),

  /** `GET /benches/{benchmark_id}` -> the stored bench (404 for a benchmark not built in the app). */
  get: (benchmarkId: string, options: CallOptions = {}): Promise<StoredBench> =>
    http.get<StoredBench>(`/benches/${encode(benchmarkId)}`, { signal: options.signal }),

  /** `POST /benches` -> 201, the new empty bench (409 when the benchmark id is taken). */
  create: (body: BenchCreate, options: CallOptions = {}): Promise<StoredBench> =>
    http.post<StoredBench>('/benches', body, { signal: options.signal }),

  /** `POST /benches/{benchmark_id}/teams` -> the bench with the Updraft team (pool) added. */
  addTeam: (
    benchmarkId: string,
    body: { name: string },
    options: CallOptions = {}
  ): Promise<StoredBench> =>
    http.post<StoredBench>(`/benches/${encode(benchmarkId)}/teams`, body, {
      signal: options.signal
    }),

  /** `POST /benches/{benchmark_id}/tasks` -> the bench with the task added (or its tags changed). */
  addTask: (
    benchmarkId: string,
    body: BenchTaskCreate,
    options: CallOptions = {}
  ): Promise<StoredBench> =>
    http.post<StoredBench>(`/benches/${encode(benchmarkId)}/tasks`, body, {
      signal: options.signal
    }),

  /** `POST /benches/{benchmark_id}/preflight` -> what a dispatch now would do; writes nothing. */
  preflight: (benchmarkId: string, options: CallOptions = {}): Promise<BenchPreflight> =>
    http.post<BenchPreflight>(`/benches/${encode(benchmarkId)}/preflight`, undefined, {
      signal: options.signal
    }),

  /**
   * `POST /benches/{benchmark_id}/dispatch` -> one batch of cells sent. Call again with the same
   * `pass` while `remaining`: a pass tries each cell once.
   */
  dispatch: (
    benchmarkId: string,
    pass: string,
    options: CallOptions = {}
  ): Promise<BenchDispatchResult> =>
    http.post<BenchDispatchResult>(
      `/benches/${encode(benchmarkId)}/dispatch`,
      { pass },
      { signal: options.signal }
    )
}

/* -------------------------------------------------------------------------- */
/* Benchmarks read together                                                   */
/* -------------------------------------------------------------------------- */

const benchGroupings = {
  /** `GET /bench-groupings` -> the canonical sets, the arms and the tagged tasks. */
  get: (options: CallOptions = {}): Promise<BenchGroupings> =>
    http.get<BenchGroupings>('/bench-groupings', { signal: options.signal }),

  /** `PUT /bench-groupings/set` -> the set as stored; `not_stored` names unknown members. */
  saveSet: (body: BenchSetSave, options: CallOptions = {}): Promise<BenchSet> =>
    http.put<BenchSet>('/bench-groupings/set', body, { signal: options.signal }),

  /** `POST /bench-groupings/tasks` -> a person's corrections of tasks' tags. */
  tag: (tasks: TaskTagChange[], options: CallOptions = {}): Promise<unknown> =>
    http.post<unknown>('/bench-groupings/tasks', { tasks }, { signal: options.signal }),

  /** `GET /bench-arm-comparison?set=` -> every arm over the set's benchmarks, and each cell. */
  compare: (setId: string, options: CallOptions = {}): Promise<ArmComparison> =>
    http.get<ArmComparison>('/bench-arm-comparison', {
      query: { set: setId, include_cells: true },
      signal: options.signal
    })
}

/* -------------------------------------------------------------------------- */
/* Suite versions: immutable, launched from (#96)                             */
/* -------------------------------------------------------------------------- */

const suites = {
  /** `GET /suites` -> each suite's latest version, without tasks. */
  list: (options: CallOptions = {}): Promise<{ items: SuiteSummary[] }> =>
    http.get<{ items: SuiteSummary[] }>('/suites', { signal: options.signal }),

  /** `GET /suites/{id}/revisions/{rev}` -> one whole version (the export document). */
  get: (suiteId: string, revision: number | 'latest', options: CallOptions = {}): Promise<SuiteVersion> =>
    http.get<SuiteVersion>(`/suites/${encode(suiteId)}/revisions/${revision}`, {
      signal: options.signal
    }),

  /** `POST /suites` -> 201, the new revision (or the latest, `created: false`, when unchanged). */
  save: (body: SuiteSave, options: CallOptions = {}): Promise<SuiteVersion> =>
    http.post<SuiteVersion>('/suites', body, { signal: options.signal }),

  /** `GET /suites/{id}/revisions/{rev}/runs` -> the benchmarks launched from its tasks. */
  runs: (
    suiteId: string,
    revision: number,
    options: CallOptions = {}
  ): Promise<{ hash: string; items: SuiteRun[] }> =>
    http.get<{ hash: string; items: SuiteRun[] }>(
      `/suites/${encode(suiteId)}/revisions/${revision}/runs`,
      { signal: options.signal }
    ),

  /** `POST /suites/{id}/revisions/{rev}/launch` -> 201, the new benchmark (a bench). */
  launch: (
    suiteId: string,
    revision: number,
    body: SuiteLaunch,
    options: CallOptions = {}
  ): Promise<StoredBench> =>
    http.post<StoredBench>(`/suites/${encode(suiteId)}/revisions/${revision}/launch`, body, {
      signal: options.signal
    })
}

/* -------------------------------------------------------------------------- */
/* Installation settings (#105)                                               */
/* -------------------------------------------------------------------------- */

const settings = {
  /** `GET /settings/updraft` -> the Updraft connection; the key's prefix, never the key. */
  updraft: (options: CallOptions = {}): Promise<UpdraftSettings> =>
    http.get<UpdraftSettings>('/settings/updraft', { signal: options.signal }),

  /**
   * `PUT /settings/updraft/api-key` -> the connection with the new key set (write-only).
   * 409 when the key comes from the server's environment, 400
   * `updraft_key_store_unavailable` on a server with no secret to keep it in.
   */
  setUpdraftKey: (apiKey: string, options: CallOptions = {}): Promise<UpdraftSettings> =>
    http.put<UpdraftSettings>(
      '/settings/updraft/api-key',
      { api_key: apiKey },
      { signal: options.signal }
    )
}

/* -------------------------------------------------------------------------- */
/* AI assistant keys (#131)                                                   */
/* -------------------------------------------------------------------------- */

const mcpKeys = {
  /** `GET /mcp-keys` -> every key (never the key itself) and what minting takes. */
  list: (options: CallOptions = {}): Promise<McpKeyList> =>
    http.get<McpKeyList>('/mcp-keys', { signal: options.signal }),

  /**
   * `POST /mcp-keys` -> 201 `{key, info}`, the key's only appearance. 403
   * `reauth_required` past 15 minutes from sign-in, 409 `key_limit`, 400 for a bad
   * label, scope or lifetime, 400 `keys_unavailable` where sign-in is off.
   */
  create: (body: McpKeyCreate, options: CallOptions = {}): Promise<MintedMcpKey> =>
    http.post<MintedMcpKey>('/mcp-keys', body, { signal: options.signal }),

  /** `DELETE /mcp-keys/{id}` -> 204, also when it was already gone. */
  revoke: (keyId: McpKey['id'], options: CallOptions = {}): Promise<void> =>
    http.delete<void>(`/mcp-keys/${encode(keyId)}`, { signal: options.signal })
}

/* -------------------------------------------------------------------------- */

/** `GET /health` — never raises server-side. */
const health = (options: CallOptions = {}): Promise<HealthResponse> =>
  http.get<HealthResponse>('/health', { signal: options.signal })

export const api = {
  health,
  models,
  tools,
  mcpServers,
  mcpKeys,
  runs,
  evaluations,
  guardrails,
  attempts,
  benchmarks,
  benches,
  benchGroupings,
  suites,
  settings
}

export type Api = typeof api
