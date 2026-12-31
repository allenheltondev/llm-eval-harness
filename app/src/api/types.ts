/**
 * Wire types for the Nimbus FastAPI backend (`/api/v1`).
 *
 * Every type here mirrors a server-side pydantic model or hand-written dict
 * response. Field *casing follows the wire*, which is not uniform across the
 * API:
 *
 * - runs / models / tools / health / evaluations -> snake_case
 *   (plain `BaseModel`s and plain dicts; no alias generator).
 * - guardrails -> camelCase
 *   (`routers/guardrails.py` returns `model_dump(mode="json", by_alias=True)`).
 *   Requests accept either casing (`populate_by_name=True`); we send camelCase.
 *
 * Source of truth:
 *   server/nimbus/engine/events.py     (run stream events)
 *   server/nimbus/engine/schemas.py    (RunRequest)
 *   server/nimbus/schemas/runs.py      (Page, RunSummary, RunDetail, EvaluationDetail)
 *   server/nimbus/guardrails/schemas.py
 *   server/nimbus/routers/*.py
 *   server/nimbus/errors.py            (error envelope)
 */

/* -------------------------------------------------------------------------- */
/* Errors                                                                     */
/* -------------------------------------------------------------------------- */

/** `{"error": {"code", "message", "detail"}}` — errors.py `_envelope`. */
export interface ApiErrorEnvelope {
  error: {
    code: string
    message: string
    detail?: unknown
  }
}

/** Error codes the server's own handlers emit (others are possible). */
export type ApiErrorCode =
  | 'not_found'
  | 'bad_request'
  | 'conflict'
  | 'upstream_error'
  | 'internal_error'
  | 'validation_error'
  | 'http_error'
  | (string & {})

/* -------------------------------------------------------------------------- */
/* Run stream events (NDJSON) — events.py                                     */
/* -------------------------------------------------------------------------- */

/** `RunStatus` in events.py / the persisted run row. */
export type RunStatus = 'completed' | 'error' | 'cancelled'

/**
 * Which lane an evaluation ran in — `local` (in-process, SQLite) or `cloud`
 * (AgentCore Runtime worker, DynamoDB). `local` is the default everywhere it
 * is omitted.
 *
 * contract: docs/cloud-evals.md "Request" / "Frontend" — server work landing
 * concurrently; typed from the doc, not from server code.
 */
export type EvaluationExecution = 'local' | 'cloud'

export interface RunStartEvent {
  type: 'run_start'
  run_id: string
  /** ISO-8601 instant, always tz-aware (the server stamps UTC on naive values). */
  ts: string
  model_id: string
}

export interface TextDeltaEvent {
  type: 'text_delta'
  text: string
}

export interface ReasoningDeltaEvent {
  type: 'reasoning_delta'
  text: string
}

export interface ToolUseStartEvent {
  type: 'tool_use_start'
  tool_use_id: string
  name: string
}

export interface ToolInputDeltaEvent {
  type: 'tool_input_delta'
  tool_use_id: string
  /**
   * Partial JSON text for the tool's input. Named `json` on the wire; the
   * server attribute is `json_text` (a field literally called `json` shadows
   * `BaseModel.json`), but the alias is what ships.
   */
  json: string
}

export interface ToolResultEvent {
  type: 'tool_result'
  tool_use_id: string
  name: string
  input: Record<string, unknown>
  output: unknown
  duration_ms: number
  error: Record<string, unknown> | null
}

export interface MessageEvent {
  type: 'message'
  role: string
  content: unknown[]
}

export interface GuardrailTraceEvent {
  type: 'guardrail_trace'
  assessment: Record<string, unknown>
}

export interface MetricsEvent {
  type: 'metrics'
  input_tokens: number
  output_tokens: number
  total_tokens: number
  /** Prompt-cache traffic, when the provider reports it. */
  cache_read_input_tokens?: number
  cache_write_input_tokens?: number
  latency_ms: number
  cycle_count: number
  /** Estimated USD (`server/nimbus/pricing.py`); `null` when the model has no known price. */
  cost_usd?: number | null
}

/** In-band failure. A streamed run stays HTTP 200 and reports errors here. */
export interface RunErrorEvent {
  type: 'error'
  code: string
  message: string
  retryable: boolean
}

export interface RunCompleteEvent {
  type: 'run_complete'
  run_id: string
  status: RunStatus
  final_text: string
}

/** The full `RunEvent` union from events.py, discriminated on `type`. */
export type RunStreamEvent =
  | RunStartEvent
  | TextDeltaEvent
  | ReasoningDeltaEvent
  | ToolUseStartEvent
  | ToolInputDeltaEvent
  | ToolResultEvent
  | MessageEvent
  | GuardrailTraceEvent
  | MetricsEvent
  | RunErrorEvent
  | RunCompleteEvent

/** Every `type` literal a run stream can carry. */
export type RunStreamEventType = RunStreamEvent['type']

/** Narrow a `RunStreamEvent` by its `type` tag. */
export type RunStreamEventOf<K extends RunStreamEventType> = Extract<RunStreamEvent, { type: K }>

/* -------------------------------------------------------------------------- */
/* Providers — routers/models.py                                              */
/* -------------------------------------------------------------------------- */

/**
 * Which backend a model is served from.
 *
 * contract: multi-provider model selection doc — server work landing
 * concurrently; typed from the doc, not from server code. `bedrock` is the
 * default everywhere a `provider`/`source` is omitted (older wire payloads,
 * fake-mode dev server).
 */
export type ModelSource = 'bedrock' | 'anthropic' | 'openai' | 'mistral' | 'ollama'

/* -------------------------------------------------------------------------- */
/* Runs — engine/schemas.py + schemas/runs.py                                 */
/* -------------------------------------------------------------------------- */

/** Sampling knobs (all optional; omitted keys are not forwarded). */
export interface InferenceConfig {
  /** 0.0 – 1.0 */
  temperature?: number
  /** 0.0 – 1.0 */
  top_p?: number
  /** >= 1 */
  max_tokens?: number
}

/** Bedrock guardrail selection for a run. */
export interface RunGuardrailConfig {
  id: string
  /** Defaults to `"DRAFT"` server-side. */
  version?: string
  /** Defaults to `true` server-side. */
  trace?: boolean
}

/** Body of `POST /api/v1/runs`. Unknown keys are ignored by the server. */
export interface RunRequest {
  model_id: string
  user_prompt: string
  system_prompt?: string
  inference?: InferenceConfig
  /**
   * Name of a toolset from `GET /api/v1/tools`; `null` (the default) runs
   * without tools. Non-null executes the run with that toolset's tools.
   */
  toolset?: string | null
  /**
   * Ids of saved MCP servers (`GET /api/v1/mcp-servers`) whose tools the run
   * may call, alongside `toolset`'s. At most 5; an unknown id is a 400
   * `unknown_mcp_server`. Omitted (or `[]`) means none.
   */
  mcp_servers?: string[]
  /** 1 – 100, defaults to 10. */
  max_tool_iterations?: number
  guardrail?: RunGuardrailConfig | null
  /**
   * Which backend `model_id` is served from. Defaults to `'bedrock'`
   * server-side when omitted. A `guardrail` with a non-`'bedrock'` provider is
   * a server-side 400 — the UI is responsible for never sending that
   * combination (see `runConfigStore.setProvider`).
   *
   * contract: multi-provider model selection doc — "RunRequest.provider?:
   * ... (default bedrock)".
   */
  provider?: ModelSource
  /** Defaults to `true` server-side. */
  stream?: boolean
}

/** Cursor-paginated page envelope: `{items, next_cursor}`. */
export interface Page<T> {
  items: T[]
  next_cursor: string | null
}

/** Lightweight run listing row (no large text blobs). */
export interface RunSummary {
  id: string
  /** ISO-8601 timestamp. */
  ts: string
  model_id: string
  status: string
  metrics: RunMetrics | null
}

/** The `metrics` JSON persisted on a run row (mirrors `MetricsEvent`). */
export interface RunMetrics {
  input_tokens?: number
  output_tokens?: number
  total_tokens?: number
  latency_ms?: number
  cycle_count?: number
  cache_read_input_tokens?: number
  cache_write_input_tokens?: number
  /**
   * Estimated USD. `null` means the model has no known price (unknown, not
   * free); absent on runs recorded before costs were tracked.
   */
  cost_usd?: number | null
  [key: string]: unknown
}

/** One entry of the persisted `tool_transcript` (a `tool_result` payload). */
export interface ToolTranscriptEntry {
  tool_use_id: string
  name: string
  input: Record<string, unknown>
  output: unknown
  duration_ms: number
  error: Record<string, unknown> | null
}

/** The `config` JSON persisted on a run row (`RunRequest.stored_config`). */
export interface RunStoredConfig {
  inference: InferenceConfig
  toolset: string | null
  /** Saved MCP server ids; present only when the run used any. */
  mcp_servers?: string[]
  max_tool_iterations: number
  guardrail: Required<RunGuardrailConfig> | null
  stream: boolean
  /** The signed-in user (their opaque id) whose run it is; absent with sign-in off. */
  user?: string
  /** The suite case the run answered; absent outside a suite. */
  case_id?: string
  [key: string]: unknown
}

/** The full run record. */
export interface RunDetail {
  id: string
  /** ISO-8601 timestamp. */
  ts: string
  model_id: string
  system_prompt: string
  user_prompt: string
  config: RunStoredConfig
  output: string | null
  tool_transcript: ToolTranscriptEntry[] | null
  metrics: RunMetrics | null
  guardrail_trace: unknown | null
  status: string
  error: unknown | null
}

/** Query filters for `GET /api/v1/runs`. */
export interface RunListFilters {
  model_id?: string
  status?: string
  /** ISO-8601 timestamp. */
  since?: string
}

export interface RunListParams extends RunListFilters {
  cursor?: string
  /** 1 – 100, defaults to 25. */
  limit?: number
  /**
   * `cloud` reads the DynamoDB `RUN` GSI1 partition instead of SQLite.
   * Omitted (the default) is the existing local/SQLite listing.
   *
   * contract: docs/cloud-evals.md "Reader rules" — `GET /runs?execution=cloud`.
   */
  execution?: 'cloud'
}

/* -------------------------------------------------------------------------- */
/* Evaluations                                                                */
/* -------------------------------------------------------------------------- */

/** `determinism` executes `n` runs then grades them; `grade` judges stored runs. */
export type EvaluationKind = 'determinism' | 'grade'

/** Lifecycle of an evaluation row. */
export type EvaluationStatus = 'pending' | 'running' | 'completed' | 'error' | 'cancelled'

/**
 * The full evaluation record (used for both list rows and detail fetches).
 * `schemas/runs.py::EvaluationDetail`.
 */
export interface EvaluationDetail {
  id: string
  /** ISO-8601 timestamp. */
  ts: string
  kind: EvaluationKind | string
  status: EvaluationStatus | string
  config: EvaluationStoredConfig
  run_ids: string[]
  result: EvaluationResult | null
  progress: unknown | null
  error: unknown | null
  /** Which lane this evaluation ran in (docs/cloud-evals.md "Request"). */
  execution: EvaluationExecution
  /** Where it was started, from its stored config; `null` on older rows. */
  source?: EvaluationSource | string | null
  /**
   * Labels to slice the history by: the request's, then its suite's
   * (`evals/tags.py`). `[]` on older rows; absent from servers that predate tags.
   */
  tags?: string[]
}

/** Which front door started an evaluation. */
export type EvaluationSource = 'cli' | 'ui' | 'api'

/** The `config` JSON persisted on an evaluation row (`stored_config`). */
export interface EvaluationStoredConfig {
  kind: EvaluationKind | string
  /** Planned run count: `n` for determinism, `run_ids.length` for grade. */
  n: number
  run_config: RunRequest | null
  rubric: string | null
  grader: { model_id: string; system_prompt: string | null; provider?: ModelSource }
  /** Where it was started (absent on rows recorded before sources existed). */
  source?: EvaluationSource
  /** `kind: 'suite'` only — which arm of a comparison this was, when it was one. */
  arm?: { name: string; baseline?: boolean; axes?: Record<string, string> }
  /** `kind: 'suite'` only — the whole suite, exactly as it was run. */
  suite?: StoredSuite
  [key: string]: unknown
}

/**
 * One deterministic check in a suite case's `assert:` list, in its canonical
 * form (`evals/assertions.py`): `type` plus that type's own fields.
 */
export interface SuiteAssertion {
  type: string
  [field: string]: unknown
}

/** A test suite as stored on its evaluation (`docs/suites.md`). */
export interface StoredSuite {
  name: string | null
  run_config: RunRequest
  cases: Array<{
    id: string
    input: string
    expected?: string | null
    criteria?: string | null
    /** Absent when the case has no checks. */
    assert?: SuiteAssertion[]
    /** Present (and `false`) only when the case skips the judge. */
    judge?: boolean
    /** The kind of work, as the suite's author gave it; absent when unset. */
    category?: string
  }>
  repeats: number
  pass_threshold: number
  /** The suite's own category list; absent when it uses the default one. */
  categories?: string[]
  /** Present (and `false`) only when the suite opted out of classification. */
  classify?: boolean
}

/** How one check came out on one repeat. */
export interface AssertionVerdict {
  type: string
  passed: boolean
  /** What the check saw; `null` when dropped to fit the stored result. */
  detail: string | null
}

/** One repeat of a suite case (`evals/engine.py::_suite_case_result`). */
export interface SuiteCaseRepeat {
  run_id: string | null
  ran: boolean
  score: number | null
  /** Cases with checks only: one per check, in order; `null` if the repeat did not run. */
  assertions?: AssertionVerdict[] | null
  /** Cases with checks only: every check passed; `null` if the repeat did not run. */
  assertions_passed?: boolean | null
}

/** How one suite case came out (`evals/engine.py::_suite_case_result`). */
export interface SuiteCaseResult {
  id: string
  status: 'passed' | 'failed' | 'error' | 'judge_error' | string
  passed: boolean
  /** Mean over every repeat, 0 – 1; `null` unless every repeat was scored. */
  score: number | null
  /** One per repeat, in run order: `0` for a repeat that failed to run, `null` if unjudged. */
  scores: Array<number | null>
  reasoning: string | null
  error: Record<string, unknown> | null
  /** The successful runs only. */
  run_ids: string[]
  /**
   * One per repeat, in run order (aligned with `scores`): its run, if one was
   * recorded, and whether it answered. Absent on results stored before it existed.
   */
  repeats?: SuiteCaseRepeat[]
  runs: { total: number; succeeded: number }
  /** Cases with checks only: `false` when the case skipped the judge. */
  judged?: boolean
  /** Cases with checks only: every check on every repeat that answered. */
  assertions?: { total: number; passed: number; failed: number }
  /** The kind of work the case is; `null` when it has none. Absent on older results. */
  category?: string | null
  /** Who gave the category: the suite's `author`, or the `judge`; `null` when none. */
  category_source?: 'author' | 'judge' | null
}

/** How a suite did on one category of work (`evals/engine.py::_categorize`). */
export interface CategorySummary {
  category: string
  cases: number
  cases_passed: number
  /** 0 – 1. */
  pass_rate: number
  /** Over the cases that have a score; `null` when none has. */
  mean_score: number | null
}

/** Who classified a suite's cases, and what went wrong (`evals/engine.py::_categorize`). */
export interface ClassificationSummary {
  /** `false` when the suite set `classify: false`. */
  enabled: boolean
  /** The judge that classified; `null` when nothing was sent to one. */
  model_id: string | null
  /** The suite's category list, in its order. */
  categories: string[]
  /** Cases whose author gave a category. */
  author: number
  /** Cases sent to the judge, and how many came back with a category. */
  requested: number
  classified: number
  uncategorized: number
  errors: Array<{ id: string; message: string }>
  /** Answers off the list that were counted as `other`. */
  remapped: Array<{ id: string; answer: string }>
}

/**
 * One model's run of a suite in a comparison (`evals/compare.py::_summarize`).
 * Only an arm whose evaluation `completed` is ranked; the figures of any other
 * are shown but never compared.
 */
export interface ComparisonArm {
  /** `provider:model_id` — what names the arm everywhere in the comparison. */
  label: string
  provider: string
  model_id: string
  evaluation_id: string | null
  status: EvaluationStatus | string
  /** 0 – 100; `null` when nothing was scored. */
  score: number | null
  grade: string | null
  /** 0 – 1; `null` when the evaluation produced no result. */
  pass_rate: number | null
  cases_passed: number | null
  cases_total: number | null
  cases_errored: number | null
  repeats: number | null
  /** `null` when the model is unpriced. */
  cost_usd: number | null
  budget_exhausted: boolean
  /** The arm's own name (`ArmTag.name`); `null` for an arm identified only by its model. */
  name: string | null
  /** A short id of the arm's system prompt, so arms with the same prompt are recognisable. */
  prompt_id: string | null
  /** Whether this is the arm the others are measured against. */
  baseline: boolean
  /** Failed deterministic checks across the suite; `null` when it has none. */
  assertions_failed: number | null
  /** Run latency percentiles over the runs that answered; `null` on results that predate them. */
  latency_p50_ms: number | null
  latency_p95_ms: number | null
  /** What this arm changes from the baseline: `model`, `prompt`, `inference`, `tools`. */
  changes: string[]
  /** Absent on the baseline itself and when no baseline is set; `null` if it cannot be measured. */
  vs_baseline?: BaselineAssessment | null
}

/** Whether a candidate can stand in for the baseline. */
export type ReadinessStatus = 'ready' | 'not_ready' | 'inconclusive'

/** One arm measured against the baseline (`evals/compare.py::_against_baseline`). */
export interface BaselineAssessment {
  status: ReadinessStatus
  /** Why, in words: every failure, or what is not yet known. */
  reasons: string[]
  /** Cases the baseline passes and this arm does not. */
  regressions: string[]
  /** Cases this arm passes and the baseline does not. */
  improvements: string[]
  /** The regressions that were marked critical. */
  critical_regressions: string[]
  /** Cases the baseline passes: the population a regression can happen in. */
  baseline_passed: number
  /** `null` when the baseline passes nothing. */
  regression_rate: number | null
  /** Exact one-sided 95% bound on the true regression rate. */
  regression_upper_bound: number
  /** Baseline-passing cases that would certify the limit with no regressions; `null` if never. */
  cases_needed: number | null
  /** Two-sided exact sign test of "no difference" between regressions and improvements. */
  sign_test_p: number
  pass_rate_delta: number | null
  score_delta: number | null
  /** This arm's p95 latency over the baseline's. */
  latency_ratio: number | null
  /** This arm's estimated cost over the baseline's. */
  cost_ratio: number | null
  changes: string[]
}

/** The bar a candidate is judged by, and where it came from. */
export interface ComparisonBar {
  max_regression_rate: number
  max_latency_ratio: number | null
  max_cost_ratio: number | null
  /** `suite` (stored with the evaluations), `default`, or `requested`. */
  source: 'suite' | 'default' | 'requested'
}

/** Something a reader should know before trusting the comparison. */
export interface ComparisonWarning {
  code: string
  message: string
  /** The arms it concerns; empty when it concerns the whole comparison. */
  arms: string[]
  /** The cases it concerns, when it is about particular cases. */
  cases?: string[]
}

/** The main effect of each axis of a complete models-by-prompts grid. */
export interface ComparisonEffects {
  axes: Record<string, Array<{ value: string; mean_pass_rate: number; arms: number }>>
  /** Best value's mean pass rate minus the worst's, per axis (0 – 1). */
  spread: Record<string, number>
  /** The axis that moves the pass rate clearly more, or `null` when neither does. */
  dominant: string | null
}

/** How the arms fared on one case: the same, differently, or not all decided. */
export type CaseAgreement = 'all_passed' | 'all_failed' | 'split' | 'incomplete'

/** One suite case across every arm (`evals/compare.py::_case_rows`). */
export interface ComparisonCaseRow {
  id: string
  /** A fallback that breaks this case is never ready. */
  critical: boolean
  /** Keyed by arm label; `null` when that arm's result has no such case. */
  results: Record<string, { status: SuiteCaseResult['status']; score: number | null } | null>
  agreement: CaseAgreement
  /** The one category the case is counted under for every arm; `null` when it has none. */
  category?: string | null
}

/** How one arm did on one category's cases (`evals/compare.py::_category_breakdown`). */
export interface ComparisonCategoryFigures {
  /** The arm's cases in the category that have a result. */
  cases: number
  cases_passed: number
  pass_rate: number | null
  mean_score: number | null
  /** Against a baseline that completed, on every other arm; `null` when a side has no figure. */
  pass_rate_delta?: number | null
  score_delta?: number | null
}

/** One category of work across every arm. */
export interface ComparisonCategory {
  category: string
  cases: number
  /** Keyed by arm label. */
  arms: Record<string, ComparisonCategoryFigures>
}

/** `GET /evaluations/compare` — one suite, several models (`docs/cli.md#comparing-models`). */
export interface ModelComparison {
  /** In the order the evaluations were requested. */
  arms: ComparisonArm[]
  /** Arm labels, best first; only completed arms. */
  ranking: string[]
  /** The single best arm, or `null` on a tie or when nothing is comparable. */
  winner: string | null
  /** The arms level at the top when there is no single winner. */
  tied: string[]
  cases: ComparisonCaseRow[]
  /** The case ids the arms disagree on. */
  split_cases: string[]
  suite: { name: string | null; cases: number }
  /** The arm the others are measured against; `null` when the comparison only ranks. */
  baseline: string | null
  warnings: ComparisonWarning[]
  /** Present with a baseline. */
  bar?: ComparisonBar
  /** Present when the arms are a complete grid of completed runs. */
  effects?: ComparisonEffects
  /** Per category with at least one case, in the suite's order. Absent on older servers. */
  categories?: ComparisonCategory[]
}

/** One case outcome in compatible history (`evals/optimize_history.py`). */
export interface OptimizeCaseOutcome {
  id: string
  outcome: 'passed' | 'failed' | 'error' | 'missing'
  status: string | null
  score: number | null
  scores: Array<number | null>
  repeats: SuiteCaseRepeat[]
  run_ids: string[]
}

/** `GET /evaluations/optimize-history` — compatible suite history (#115). */
export interface OptimizeHistoryPreview {
  source: {
    suite_name: string
    definition_fingerprint: string
    case_ids: string[]
    pass_threshold: number
    rubric_fingerprint: string
    canonical_evaluation_id: string | null
  } | null
  window: { since: string | null; until: string | null }
  compatible: Array<{
    evaluation_id: string
    ts: string
    arm: string
    status: string
    repeats: number
    cases: OptimizeCaseOutcome[]
    counts: Record<'passed' | 'failed' | 'error' | 'missing', number>
  }>
  exclusions: Array<{
    evaluation_id: string | null
    reason: string
    message: string
    detail?: { changed_cases?: string[] }
  }>
  arms: Array<{ arm: string; evaluations: string[]; count: number }>
  paired?: {
    reference_arm: string
    candidate_arm: string
    reference_evaluations: string[]
    candidate_evaluations: string[]
    cases: Array<{
      id: string
      reference: Array<OptimizeCaseOutcome & { evaluation_id: string }>
      candidate: Array<OptimizeCaseOutcome & { evaluation_id: string }>
      paired: boolean
    }>
    paired_cases: number
  }
  truncated: boolean
}

export interface OptimizeHistoryParams {
  suite_name: string
  since?: string
  until?: string
  reference_arm?: string
  candidate_arm?: string
  execution?: 'cloud'
}

/** One arm's pass rate: passes over the verdicts it was computed on (#116). */
export interface OptimizeRate {
  passed: number
  denominator: number
  /** `null` when no comparison gave this arm a verdict for the case. */
  rate: number | null
}

/** Columns the server can sort the reliability table by. */
export type OptimizeSortKey =
  | 'id'
  | 'candidate_pass_rate'
  | 'regressions_caught'
  | 'cost_mean'
  | 'evidence'

/** Cost or duration of one case: totals over the comparisons where it was recorded. */
export interface OptimizeMeasure {
  total: number | null
  mean: number | null
  denominator: number
  /** Comparisons where it was not recorded. Never counted as zero. */
  missing: number
}

/** One case's reliability over the paired comparisons (`evals/optimize_reliability.py`). */
export interface OptimizeCaseReliability {
  id: string
  tags: string[]
  category: string | null
  critical: boolean
  evidence: {
    comparisons: number
    paired: number
    reference: number
    candidate: number
    errors: number
    missing: number
    low_evidence: boolean
  }
  pass_rate: { reference: OptimizeRate; candidate: OptimizeRate }
  /** Candidate rate minus reference rate, or `null` when either is unknown. */
  arm_difference: number | null
  repeat_disagreement: { disagreements: number; observations: number; rate: number | null }
  cost: OptimizeMeasure
  duration: OptimizeMeasure
  regressions: {
    caught: number
    unique: number
    comparison_ids: string[]
    unique_comparison_ids: string[]
  }
  failure_patterns: Array<{ pattern: string; count: number; comparison_ids: string[] }>
}

/** Overlap between two cases, on the comparisons where both are paired. */
export interface OptimizeOverlapPair {
  left: string
  right: string
  shared_denominator: number
  both_caught: number
  only_left: number
  only_right: number
  jaccard: number | null
}

/** `GET /evaluations/optimize-reliability` — per-case reliability for one arm pair (#116). */
export interface OptimizeReliability {
  cases: OptimizeCaseReliability[]
  overlap: OptimizeOverlapPair[]
  exclusions: Array<{
    evaluation_id: string | null
    reason: string
    message: string
  }>
  sort: { by: OptimizeSortKey; descending: boolean }
  totals: { cases: number; comparisons: number; excluded: number; regressions: number }
  source: OptimizeHistoryPreview['source']
  reference_arm: string
  candidate_arm: string
  truncated: boolean
}

export interface OptimizeReliabilityParams {
  suite_name: string
  reference_arm: string
  candidate_arm: string
  since?: string
  until?: string
  execution?: 'cloud'
  sort_by?: OptimizeSortKey
  descending?: boolean
}

/** Local determinism metrics merged with the judge's metrics (`evals/metrics.py`). */
export interface EvaluationMetrics {
  runs_analyzed?: number
  exact_match_count?: number
  unique_outputs?: number
  output_length_variance?: number
  tool_sequence_consistency?: number
  modal_tool_sequence?: string[]
  judge_overall_score?: number
  judge_scores?: number[]
  judge_pass_rate?: number
  tool_consistency_judge_score?: number
  /** Suites with checks only: assertion verdicts recorded, and how many failed. */
  assertions_total?: number
  assertions_failed?: number
  [key: string]: unknown
}

/** The assembled evaluation result (`evals/engine.py::_build_result`). */
export interface EvaluationResult {
  grade: string | null
  /** 0 – 100. */
  score: number | null
  reasoning: string | null
  judge: {
    model_id: string
    system_prompt_used: boolean
    rubric_used: boolean
  }
  metrics: EvaluationMetrics
  /** Ids of the runs that completed successfully. */
  run_ids: string[]
  failed_runs: Array<{
    index: number
    /** The failed run, when it got far enough to be recorded (absent on older results). */
    run_id?: string | null
    error: Record<string, unknown> | null
    /** Suites only: the case the failed run belonged to. */
    case_id?: string
  }>
  /** Suites only: one entry per case, in suite order. */
  cases?: SuiteCaseResult[]
  /** Suites only. */
  suite?: { name: string | null; repeats: number; pass_threshold: number }
  /** Suites only: per category with at least one case, in the suite's order. */
  categories?: CategorySummary[]
  /** Suites only: who classified the cases. Absent on results from before categories. */
  classification?: ClassificationSummary
  /** Set when judge prose was shortened to fit the stored result. */
  truncated?: boolean
  /** Present only when the judge itself failed (local metrics still stand). */
  judge_error?: string
  /** Estimated spend (`evals/budget.py`); absent on results recorded before costs were tracked. */
  cost?: EvaluationCost
  /** True when `max_cost_usd` stopped new runs from starting. */
  budget_exhausted?: boolean
  /** Runs not started because the budget was reached. */
  skipped_runs?: number
}

/** An evaluation's estimated spend. Every `*_usd` is `null` when a model involved is unpriced. */
export interface EvaluationCost {
  currency: 'USD'
  estimate: boolean
  pricing_as_of: string
  /** The model under test, every attempt included. */
  runs_usd: number | null
  judge_usd: number | null
  total_usd: number | null
  judge_tokens?: Record<string, number>
  max_cost_usd: number | null
}

export interface EvaluationListParams {
  kind?: string
  status?: string
  cursor?: string
  /** 1 – 100, defaults to 25. */
  limit?: number
  /**
   * Only evaluations carrying every one of these tags (`?tag=a&tag=b`). On
   * DynamoDB a page can be short, or empty, with `next_cursor` still set.
   */
  tags?: string[]
  /**
   * `cloud` reads the DynamoDB `EVAL` GSI1 partition instead of SQLite.
   * Omitted (the default) is the existing local/SQLite listing.
   *
   * contract: docs/cloud-evals.md "Reader rules" — cloud evals appear in
   * `GET /evaluations` only when queried with `?execution=cloud`.
   */
  execution?: 'cloud'
}

/**
 * Which model judges an evaluation, and with what system prompt.
 * `evals/schemas.py::GraderConfig` — both fields are optional (the server
 * defaults `model_id` to its own judge model).
 */
export interface EvaluationGraderConfig {
  model_id?: string
  system_prompt?: string | null
  /**
   * Which backend the grader `model_id` is served from. Defaults to
   * `'bedrock'` server-side when omitted (the built-in judge stays
   * `bedrock`/nova unless overridden).
   *
   * contract: multi-provider model selection doc — "Grader config gains the
   * same [provider field]".
   */
  provider?: ModelSource
}

/**
 * Body of `POST /api/v1/evaluations` -> 202 `EvaluationDetail`.
 * `evals/schemas.py::EvaluationRequest`.
 *
 * - `kind: "determinism"` requires `run_config`; it is executed `n` times
 *   (clamped server-side into `[2, 25]`, default 10) with `stream` forced off.
 * - `kind: "grade"` requires `run_ids`; already-stored runs are judged as-is.
 *
 * Unknown fields are ignored, and a missing requirement is a 400 envelope.
 */
export interface EvaluationRequest {
  kind: EvaluationKind
  /** Required for `determinism`; the run replayed `n` times. */
  run_config?: RunRequest | null
  /** Defaults to 10, clamped into `[2, 25]`. */
  n?: number
  /** Required for `grade`. */
  run_ids?: string[]
  rubric?: string | null
  grader?: EvaluationGraderConfig
  /**
   * Which lane to run in. Defaults to `'local'` server-side when omitted. A
   * `'cloud'` request 400s with `cloud_lane_unavailable` if the server has no
   * AgentCore runtime configured.
   *
   * contract: docs/cloud-evals.md "Request".
   */
  execution?: EvaluationExecution
  /** Which front door started it; stored with the evaluation. Defaults to `'api'`. */
  source?: EvaluationSource
  /** Labels to find it by later; at most 20 (`evals/tags.py`). */
  tags?: string[]
}

/* -------------------------------------------------------------------------- */
/* Evaluation stream events (NDJSON) — evals/events.py                        */
/* -------------------------------------------------------------------------- */

/**
 * `GET /api/v1/evaluations/{id}/events`.
 *
 * Unlike the run stream these events are retained in the job's event log: a
 * subscriber that connects mid-run (or after the job finished) replays the
 * exact same lines a live subscriber saw. The stream is always terminated by
 * `eval_complete`.
 */
export interface EvalStartEvent {
  type: 'eval_start'
  evaluation_id: string
  kind: string
  /** Number of runs this evaluation will report on. */
  n: number
  /** The evaluation's tags; absent when it has none. */
  tags?: string[]
}

export interface EvalRunStartedEvent {
  type: 'run_started'
  /** 0-based position in the batch; stable across retries. */
  index: number
}

/** Per-run rollup carried by `run_completed`. */
export interface EvalRunSummary {
  output_chars: number
  tool_calls: number
  duration_ms: number
}

export interface EvalRunCompletedEvent {
  type: 'run_completed'
  index: number
  run_id: string
  status: string
  summary: EvalRunSummary
}

export interface EvalRunFailedEvent {
  type: 'run_failed'
  index: number
  error: Record<string, unknown> | null
}

export interface EvalGradingStartedEvent {
  type: 'grading_started'
}

export interface EvalGradingCompletedEvent {
  type: 'grading_completed'
  result: EvaluationResult
}

export interface EvalCompleteEvent {
  type: 'eval_complete'
  status: 'completed' | 'error' | 'cancelled'
  result: EvaluationResult | null
}

/** The full `EvalEvent` union from evals/events.py, discriminated on `type`. */
export type EvalStreamEvent =
  | EvalStartEvent
  | EvalRunStartedEvent
  | EvalRunCompletedEvent
  | EvalRunFailedEvent
  | EvalGradingStartedEvent
  | EvalGradingCompletedEvent
  | EvalCompleteEvent

export type EvalStreamEventType = EvalStreamEvent['type']

export type EvalStreamEventOf<K extends EvalStreamEventType> = Extract<
  EvalStreamEvent,
  { type: K }
>

/* -------------------------------------------------------------------------- */
/* Models — routers/models.py + awscat/catalog.py                             */
/* -------------------------------------------------------------------------- */

export type ModelKind = 'foundation-model' | 'inference-profile'

export interface ModelInfo {
  model_id: string
  name: string
  /** Human-readable provider label for display (e.g. "Amazon", "Anthropic"). */
  provider: string
  supports_streaming: boolean
  kind: ModelKind
  /**
   * Which backend serves this model — the machine-readable counterpart to
   * `provider`, and the value to send back as `RunRequest.provider`.
   */
  source: ModelSource
}

/** `GET /api/v1/models` -> `providers[source]`. */
export interface ProviderStatus {
  configured: boolean
}

/** `providers.ollama` additionally reports whether the local daemon answered. */
export interface OllamaProviderStatus extends ProviderStatus {
  /** `null` when configured but not yet (or unable to be) probed. */
  reachable: boolean | null
}

/** `GET /api/v1/models` -> `providers`. */
export interface ModelProviders {
  bedrock: ProviderStatus
  anthropic: ProviderStatus
  openai: ProviderStatus
  mistral: ProviderStatus
  ollama: OllamaProviderStatus
}

/** `GET /api/v1/models`: every model across every provider, plus which providers are configured. */
export interface ModelListResponse {
  models: ModelInfo[]
  providers: ModelProviders
  cached: boolean
}

/* -------------------------------------------------------------------------- */
/* Tools — routers/tools.py                                                   */
/* -------------------------------------------------------------------------- */

/** One named bundle of tools a run can execute with (`RunRequest.toolset`). */
export interface Toolset {
  name: string
  /** Tool names in the set, for display. */
  tools: string[]
}

/** `GET /api/v1/tools`. */
export interface ToolsResponse {
  toolsets: Toolset[]
}

/* -------------------------------------------------------------------------- */
/* MCP servers — routers/mcp.py, mcp/schemas.py                               */
/* -------------------------------------------------------------------------- */

/**
 * A saved remote MCP server. Header *values* are write-only: the API returns
 * only their names, so a secret set here is never read back.
 */
export interface McpServer {
  id: string
  name: string
  url: string
  /** Sorted names of the headers sent to the server (e.g. `Authorization`). */
  header_names: string[]
  /** ISO-8601 timestamp. */
  created_at: string
  /** ISO-8601 timestamp. */
  updated_at: string
}

/** `GET /api/v1/mcp-servers` (oldest first). */
export interface McpServerListResponse {
  servers: McpServer[]
}

/**
 * Body of `POST /api/v1/mcp-servers`. `name` is 1 – 64 chars; a deployed
 * stack only accepts public `https` URLs (400 `invalid_mcp_url`).
 */
export interface McpServerCreate {
  name: string
  url: string
  headers?: Record<string, string>
}

/**
 * Body of `PUT /api/v1/mcp-servers/{id}`. `headers` is a patch: a string sets
 * or replaces that header, `null` removes it, and a header not mentioned is
 * kept unchanged.
 */
export interface McpServerUpdate {
  name?: string
  url?: string
  headers?: Record<string, string | null>
}

/** One tool a server offers, as reported by a connection test. */
export interface McpToolInfo {
  name: string
  description: string | null
}

/**
 * `POST /api/v1/mcp-servers/{id}/test`. An unreachable server is still a
 * 200: `ok: false` with `error` set.
 */
export interface McpTestResult {
  ok: boolean
  tools: McpToolInfo[]
  error: string | null
}

/* -------------------------------------------------------------------------- */
/* Health — routers/health.py                                                 */
/* -------------------------------------------------------------------------- */

export type CredentialStatus = 'ok' | 'missing' | 'error'

export interface HealthResponse {
  status: string
  aws: {
    region: string
    credentials: CredentialStatus
  }
  /**
   * Whether the server has an AgentCore runtime configured for the cloud eval
   * lane (`NIMBUS_EVAL_RUNTIME_ARN`). A failed health check reads as
   * unconfigured.
   */
  cloud_evals: {
    configured: boolean
  }
  /**
   * Whether the server can execute an evaluation in its own process. `false`
   * on a deployed (Lambda) server, where the cloud lane is the only one — the
   * launcher disables "This machine" and defaults to cloud when it is.
   *
   * contract: docs/serverless-deploy.md — "Health gains "local_evals":
   * {"available": bool}".
   */
  local_evals: {
    available: boolean
  }
  /**
   * Whether every other route requires a bearer token, and — when it does —
   * the Cognito user pool the SPA signs in against. `/health` is the one
   * route a deployed server leaves open precisely so this can be read
   * signed out.
   *
   * contract: server/nimbus/auth.py `health_block`.
   */
  auth: HealthAuth
}

export type HealthAuth =
  | { required: false; supports_required_group?: boolean }
  | {
      required: true
      provider: 'cognito'
      region: string
      user_pool_id: string
      client_id: string
      /** The Cognito group access takes; `null` when any signed-in user may use the stack. */
      required_group?: string | null
      supports_required_group?: boolean
    }

/* -------------------------------------------------------------------------- */
/* Guardrails (camelCase wire) — guardrails/schemas.py                        */
/* -------------------------------------------------------------------------- */

export type ContentFilterType =
  | 'SEXUAL'
  | 'VIOLENCE'
  | 'HATE'
  | 'INSULTS'
  | 'MISCONDUCT'
  | 'PROMPT_ATTACK'

export type GuardrailStrength = 'NONE' | 'LOW' | 'MEDIUM' | 'HIGH'

export type BlockAction = 'BLOCK' | 'NONE'

export type SensitiveInfoAction = 'BLOCK' | 'ANONYMIZE' | 'NONE'

export type ManagedWordListType = 'PROFANITY'

export type PiiEntityType =
  | 'ADDRESS'
  | 'AGE'
  | 'AWS_ACCESS_KEY'
  | 'AWS_SECRET_KEY'
  | 'CA_HEALTH_NUMBER'
  | 'CA_SOCIAL_INSURANCE_NUMBER'
  | 'CREDIT_DEBIT_CARD_CVV'
  | 'CREDIT_DEBIT_CARD_EXPIRY'
  | 'CREDIT_DEBIT_CARD_NUMBER'
  | 'DRIVER_ID'
  | 'EMAIL'
  | 'INTERNATIONAL_BANK_ACCOUNT_NUMBER'
  | 'IP_ADDRESS'
  | 'LICENSE_PLATE'
  | 'MAC_ADDRESS'
  | 'NAME'
  | 'PASSWORD'
  | 'PHONE'
  | 'PIN'
  | 'SWIFT_CODE'
  | 'UK_NATIONAL_HEALTH_SERVICE_NUMBER'
  | 'UK_NATIONAL_INSURANCE_NUMBER'
  | 'UK_UNIQUE_TAXPAYER_REFERENCE_NUMBER'
  | 'URL'
  | 'USERNAME'
  | 'US_BANK_ACCOUNT_NUMBER'
  | 'US_BANK_ROUTING_NUMBER'
  | 'US_INDIVIDUAL_TAX_IDENTIFICATION_NUMBER'
  | 'US_PASSPORT_NUMBER'
  | 'US_SOCIAL_SECURITY_NUMBER'
  | 'VEHICLE_IDENTIFICATION_NUMBER'

export type GuardrailLifecycleStatus =
  | 'CREATING'
  | 'UPDATING'
  | 'VERSIONING'
  | 'READY'
  | 'FAILED'
  | 'DELETING'

export interface ContentFilter {
  type: ContentFilterType
  inputStrength?: GuardrailStrength
  outputStrength?: GuardrailStrength
  inputAction?: BlockAction
  outputAction?: BlockAction
}

export interface ContentPolicy {
  filters: ContentFilter[]
}

export interface DeniedTopic {
  /** 1 – 100 chars, `^[0-9a-zA-Z-_ !?.]+$`. */
  name: string
  /** 1 – 200 chars. */
  definition: string
  /** Max 5 entries. */
  examples?: string[]
  inputAction?: BlockAction
  outputAction?: BlockAction
}

export interface WordPolicy {
  words?: string[]
  managedWordLists?: ManagedWordListType[]
  inputAction?: BlockAction
  outputAction?: BlockAction
}

export interface PiiEntity {
  type: PiiEntityType
  action?: SensitiveInfoAction
}

export interface PiiPolicy {
  entities: PiiEntity[]
}

export interface ContextualGrounding {
  /** 0 – 1. */
  groundingThreshold?: number | null
  /** 0 – 1. */
  relevanceThreshold?: number | null
}

/** The simplified guardrail configuration accepted by create/update. */
export interface GuardrailConfig {
  /** 1 – 50 chars, `^[0-9a-zA-Z-_]+$`. */
  name: string
  /** 1 – 200 chars. */
  description?: string | null
  contentPolicy?: ContentPolicy | null
  deniedTopics?: DeniedTopic[]
  wordPolicy?: WordPolicy | null
  piiPolicy?: PiiPolicy | null
  contextualGrounding?: ContextualGrounding | null
  /** 1 – 500 chars; server-defaulted when omitted. */
  blockedInputMessage?: string
  /** 1 – 500 chars; server-defaulted when omitted. */
  blockedOutputMessage?: string
}

export interface GuardrailSummary {
  id: string
  arn: string
  name: string
  description: string | null
  version: string
  status: GuardrailLifecycleStatus
  /** ISO-8601 timestamp. */
  createdAt: string
  /** ISO-8601 timestamp. */
  updatedAt: string | null
}

export interface GuardrailDetail extends GuardrailSummary {
  contentPolicy: ContentPolicy | null
  deniedTopics: DeniedTopic[]
  wordPolicy: WordPolicy | null
  piiPolicy: PiiPolicy | null
  contextualGrounding: ContextualGrounding | null
  blockedInputMessage: string | null
  blockedOutputMessage: string | null
}

/** `GET /api/v1/guardrails`. */
export interface GuardrailListResponse {
  guardrails: GuardrailSummary[]
}

export interface GuardrailVersionSummary {
  id: string
  version: string
  description: string | null
}

/** `GET /api/v1/guardrails/{id}/versions`. */
export interface GuardrailVersionListResponse {
  versions: GuardrailVersionSummary[]
}

/** Body of `POST /api/v1/guardrails/{id}/versions`. */
export interface GuardrailVersionCreateRequest {
  /** 1 – 200 chars. */
  description?: string | null
}

/* -------------------------------------------------------------------------- */
/* Agent-job benchmarks (Updraft jobs tagged with a benchmark, `GET /agent-jobs/benchmarks`) */
/* -------------------------------------------------------------------------- */

/** One benchmark among the jobs finished in a window. */
export interface BenchmarkSummary {
  benchmark_id: string
  arms: string[]
  task_count: number
  trials: number
  jobs: number
  first_finished_at: string | null
  last_finished_at: string | null
  /** Built in the app: a stored bench, listed before any of its jobs finished. */
  stored?: boolean
  created_at?: string
}

export interface BenchmarkList {
  items: BenchmarkSummary[]
  window: { since: string; until: string }
  truncated: boolean
}

/** A rate with its 95% Wilson interval; `rate` is `null` with no trials. */
export interface BenchmarkRate {
  rate: number | null
  interval: [number, number] | null
  successes: number
  trials: number
}

/**
 * The report's headline: the hidden-test pass rate once Nimbus has graded a job, else merge
 * readiness where the jobs report it, else success.
 */
export type BenchmarkHeadline = 'hidden_test_pass_rate' | 'merge_ready_rate' | 'success_rate'

export interface BenchmarkInputBucket {
  bucket: string
  jobs: number
  success_rate: BenchmarkRate | null
  merge_ready_rate: BenchmarkRate | null
  hidden_test_pass_rate?: BenchmarkRate | null
}

/** One arm over the benchmark (or a tier's tasks): rates, cost, speed and what ran it. */
export interface BenchmarkArmSummary {
  headline?: BenchmarkHeadline
  success_rate: BenchmarkRate | null
  merge_ready_rate: BenchmarkRate | null
  /** Nimbus's own grade: the task's hidden tests run on the job's pull request head. */
  hidden_test_pass_rate?: BenchmarkRate | null
  acceptance_met_rate?: BenchmarkRate | null
  ci_pass_rate?: BenchmarkRate | null
  cost_per_success: number | null
  cost_per_merge_ready?: number | null
  cost_coverage?: { costed: number; decided: number }
  mean_cost_usd?: number | null
  mean_step_cost_usd?: number | null
  /** How many decided jobs reported their own step's cost (`mean_step_cost_usd` is over those). */
  step_cost_coverage?: { costed: number; jobs: number }
  decided: number
  pending: number
  small_sample: boolean
  model?: string | null
  model_family?: string | null
  adapter?: string | null
  effort?: string | null
  agent?: string | null
  tool_error_rate?: { rate: number | null; tool_errors: number; tool_calls: number; jobs: number }
  mean_input_tokens?: number | null
  mean_output_tokens?: number | null
  mean_cached_input_tokens?: number | null
  duration_ms_p50?: number | null
  duration_ms_p90?: number | null
  input_size?: { buckets: BenchmarkInputBucket[]; unreported: number }
}

export interface BenchmarkPair {
  a: string
  b: string
  metric: 'success' | 'merge_ready' | 'hidden_tests'
  a_only: number
  b_only: number
  both: number
  neither: number
  tasks: number
  ties?: number
  pending_tasks?: number
  mcnemar_p: number | null
  adjusted_p?: number | null
  distinguishable?: boolean
  small_sample: boolean
  ranking_eligible?: boolean
  /** rate(a) - rate(b) per task, averaged, with a bootstrap 95% interval. */
  pass_rate_difference: { mean: number; interval: [number, number] | null; tasks: number } | null
  cost_per_success?: { a: number | null; b: number | null; tasks: number }
}

export interface BenchmarkTrialResult {
  outcome: 'success' | 'failure' | 'pending' | 'excluded'
  job_id?: string | null
  id?: string | null
  /** Why the report left it out, when it did (`not_attributable`, `tied_trials`, ...). */
  excluded_reason?: string | null
  acceptance?: Record<string, number> | null
  acceptance_met?: boolean | null
  requirements_coverage?: number | null
  findings?: Record<string, number> | null
  verdict?: string | null
  ci_passed?: boolean | null
  /** Decided, CI passed, the review ready to merge and its acceptance met; `null` when unknown. */
  merge_ready?: boolean | null
  reviewer?: string | null
  base_sha?: string | null
  issue_fingerprint?: string | null
  rounds?: number | null
  cost_usd?: number | null
  duration_ms?: number | null
  trial?: number
}

export interface BenchmarkCellResult extends BenchmarkTrialResult {
  trials?: BenchmarkTrialResult[]
  passes?: number
  decided?: number
  pass_rate?: number | null
}

/**
 * What a task's jobs reported they ran with (`ran.baseSha`, `ran.issueFingerprint`): its arms
 * compare when every job started from one commit and was given one issue title and body.
 */
export interface BenchmarkTaskRan {
  status: 'comparable' | 'differs' | 'unreported' | 'pending'
  base_sha: string | null
  issue_fingerprint: string | null
  base_shas: string[]
  issue_fingerprints: string[]
}

export interface BenchmarkTask {
  task_id: string
  tier?: string | null
  ran: BenchmarkTaskRan
  results: Record<string, BenchmarkCellResult>
}

/** One normalized attempt in a trajectory comparison (#122). */
export interface TrajectoryAttempt {
  source: 'native_run' | 'updraft_job'
  evidence_level: 'detailed' | 'step_summary' | 'aggregate' | 'identity_only'
  identity: {
    attempt_id: string | null
    task_id: string | null
    benchmark_id: string | null
    arm: string | null
    trial: number | null
    repository: string | null
    issue: number | null
    kind: string | null
  }
  starting_revision: string | null
  task_fingerprint: string | null
  outcome: {
    status: string | null
    outcome_class: string
    verification_passed: boolean | null
    error: unknown
  }
  credited_step: {
    index: number
    source_id: string | null
    kind: string | null
    agent: string | null
    model: string | null
    effort: string | null
  } | null
  steps: Array<{
    index: number
    kind: string | null
    source_id: string | null
    name?: string | null
    agent?: string | null
    model?: string | null
    outcome?: string | null
    error?: unknown
    credited: boolean
    missing_fields: string[]
  }>
  usage: Record<string, unknown> | null
  missing_fields: string[]
}

export type TrajectoryCoverage = 'full' | 'partial' | 'unavailable'

/** One row of the effort/cost/recovery table (#124). `null` means unavailable, never 0. */
export interface TrajectoryMetricRow {
  metric: string
  unit: string
  left: number | string | null
  right: number | string | null
  delta: number | null
  delta_percent: number | null
  source: { left: string; right: string }
  coverage: { left: TrajectoryCoverage; right: TrajectoryCoverage }
  explanation: string
}

export interface TrajectoryMetrics {
  rows: TrajectoryMetricRow[]
  action_mapping: Record<string, unknown>
  usage_aliases: Record<string, string[]>
  path_normalization: string[]
  notes: string[]
}

/** `GET /agent-jobs/trajectory-compare` — two attempts side by side (#122). */
export interface TrajectoryComparison {
  attempts: [TrajectoryAttempt, TrajectoryAttempt]
  metrics?: TrajectoryMetrics
  flags: Array<{ code: string; severity: string; message: string }>
  paired_conclusion: {
    level: 'detailed' | 'outcome_only' | 'none'
    allowed: boolean
    reasons: string[]
  }
}

export type TrajectorySource = 'run' | 'job' | 'benchmark'

export interface TrajectoryCompareParams {
  left_source: TrajectorySource
  right_source: TrajectorySource
  left_id?: string
  right_id?: string
  left_benchmark_id?: string
  left_case_id?: string
  left_arm?: string
  left_trial?: number
  right_benchmark_id?: string
  right_case_id?: string
  right_arm?: string
  right_trial?: number
}

export interface BenchmarkTierRecommendation {
  metric: 'success' | 'merge_ready' | 'hidden_tests'
  margin?: number
  best: string | null
  arm: string | null
  candidates: string[]
  basis: string
  issues?: string[]
  shortfall_bounds?: Record<string, number>
  /** Never applied automatically until the reviewer is calibrated (#95). */
  advisory?: boolean
  cost_usd?: number | null
  model?: string | null
}

export interface BenchmarkTier {
  tasks: number
  arms: Record<string, Partial<BenchmarkArmSummary>>
  recommendation: BenchmarkTierRecommendation | null
}

export interface BenchmarkReport {
  benchmark_id: string
  basis?: 'paired'
  primary_metric: BenchmarkHeadline
  grading_issues?: string[]
  /**
   * The tasks hidden tests grade (the metric is theirs from the first job on), and those
   * whose jobs were graded under more than one grading definition (not comparable).
   */
  grading?: { required_tasks: string[]; mixed_tasks: string[] }
  ranking_eligible?: boolean
  arms: string[]
  trials: number
  tasks: BenchmarkTask[]
  /** Tasks whose arms all ran one base and one issue body. */
  comparable_tasks?: number
  summary: Record<string, BenchmarkArmSummary>
  families?: Record<string, BenchmarkArmSummary & { arms: string[] }>
  tiers?: Record<string, BenchmarkTier>
  pairs: BenchmarkPair[]
  pending: number
  complete: boolean
  warnings: string[]
  /** For a bench built in the app: how far dispatching got, and each tag's rates. */
  stored?: boolean
  progress?: { dispatched: number; refused: number; unsent: number }
  tags?: Record<
    string,
    {
      tasks: number
      arms: Record<
        string,
        {
          success_rate: BenchmarkRate | null
          merge_ready_rate: BenchmarkRate | null
          hidden_test_pass_rate?: BenchmarkRate | null
        }
      >
    }
  >
}

/** `GET /agent-jobs/benchmark-comparison?benchmark=A&benchmark=B`: whether they compare. */
export interface BenchmarkComparison {
  comparable: boolean
  reasons: string[]
  benchmarks: {
    benchmark_id: string
    /** Each task's `[baseSha, issueFingerprint]`, `null` when its jobs did not agree on one. */
    tasks: Record<string, [string, string] | null>
    reviewer: string | null
    complete: boolean
  }[]
}

/* -------------------------------------------------------------------------- */
/* Two attempts side by side (`/attempts/compare`, #122) — trajectory.py       */
/* -------------------------------------------------------------------------- */

/** Where an attempt was recorded: a run Nimbus made, or a finished Updraft job. */
export type AttemptSource = 'native_run' | 'updraft_job'

/** One attempt to compare: a run's id, or a job's `{stack}#{jobId}` id. */
export interface AttemptRef {
  source: AttemptSource
  id: string
}

/**
 * How much an attempt recorded: every tool call, a summary per step, its totals, or only what
 * it was. Only two `detailed` attempts can be set against each other in full.
 */
export type EvidenceLevel = 'detailed' | 'step_summary' | 'aggregate' | 'identity_only'

/** What an attempt, or one step of a job, used, as its source recorded it. */
export interface AttemptUsage {
  /** Always present: `null` when nobody reported a cost, which is unknown and not free. */
  cost_usd: number | null
  input_tokens?: number | null
  output_tokens?: number | null
  /** A run's time in the model. */
  latency_ms?: number | null
  /** A job's time, over its steps. */
  duration_ms?: number | null
  [key: string]: unknown
}

/** Every field an attempt or a step does not have is `null` and named here. */
interface MissingFields {
  missing_fields: string[]
}

/** One tool call of a run, in the order it was recorded. */
export interface NativeAttemptStep extends MissingFields {
  /** The call's `tool_use_id`. */
  source_id: string | null
  name: string | null
  input: unknown
  output: unknown
  duration_ms: number | null
  /** `null` for a call that worked. */
  error: unknown
  credited: false
}

/** One step of an Updraft job: a summary of one agent run, not of what it called. */
export interface UpdraftAttemptStep extends MissingFields {
  /** The agent run's `run_id`. */
  source_id: string | null
  kind: string | null
  agent: string | null
  adapter: string | null
  model: string | null
  effort: string | null
  model_source: string | null
  usage: AttemptUsage | null
  outcome: string | null
  verification_passed: boolean | null
  publication: string | null
  review: Record<string, unknown> | null
  /** Whether the job is credited to this step. */
  credited: boolean
}

interface AttemptBase extends MissingFields {
  evidence_level: EvidenceLevel
  identity: {
    attempt_id: string | null
    /** A benchmark's task, or the suite case a run answered. */
    task_id: string | null
    benchmark_id: string | null
    /** A benchmark's team, or a run's model. */
    arm: string | null
    trial: number | null
    repository: string | null
    issue: number | null
    kind: string | null
  }
  starting_revision: string | null
  task_fingerprint: string | null
  task_fingerprint_kind: 'prompt' | 'issue'
  outcome: {
    status: string | null
    outcome: string | null
    verification_passed: boolean | null
    /** `not_attributable`: the job ended for a reason that was not its agent's. */
    outcome_class: 'success' | 'failure' | 'unresolved' | 'not_attributable'
  }
  usage: AttemptUsage | null
}

export interface NativeAttempt extends AttemptBase {
  source: 'native_run'
  credited_step: null
  steps: NativeAttemptStep[]
}

export interface UpdraftAttempt extends AttemptBase {
  source: 'updraft_job'
  /** The step that did the job's work, and who ran it. */
  credited_step: {
    index: number
    source_id: string | null
    kind: string | null
    agent: string | null
    model: string | null
    effort: string | null
  } | null
  steps: UpdraftAttemptStep[]
}

export type Attempt = NativeAttempt | UpdraftAttempt

export type AttemptFlagCode =
  | 'same_attempt'
  | 'different_task'
  | 'unverifiable_task'
  | 'different_starting_revision'
  | 'unverifiable_starting_revision'
  | 'mixed_evidence_levels'
  | 'outcome_unresolved'

/** Something mismatched (`error`), or that cannot be shown to match (`warning`). */
export interface AttemptFlag {
  code: AttemptFlagCode
  severity: 'error' | 'warning'
  message: string
}

/** `GET /attempts/compare`. Also the export document, exactly as answered. */
export interface AttemptComparison {
  /** Left, then right. */
  attempts: [Attempt, Attempt]
  flags: AttemptFlag[]
  paired_conclusion: {
    /** The most the pair supports: everything recorded, only how the two ended, or nothing. */
    level: 'detailed' | 'outcome_only' | 'none'
    allowed: boolean
    /** The codes of the flags that refused a conclusion; empty when one is allowed. */
    reasons: AttemptFlagCode[]
  }
}

/* -------------------------------------------------------------------------- */
/* Benchmark vs production (`/agent-jobs/benchmarks/{id}/production`, #98)     */
/* -------------------------------------------------------------------------- */

/** A mean and median over the jobs that reported the value, and how many did. */
export interface ProductionMeasure {
  mean: number | null
  median: number | null
  reported: number
  of: number
}

export interface ProductionDifference {
  difference: number
  interval: [number, number]
  distinguishable: boolean
}

export interface ProductionBenchmarkSide {
  arm: string
  tasks: number
  decided: number
  pending: number
  success_rate: BenchmarkRate | null
  quality: { metric: string; rate: BenchmarkRate | null }
  cost_usd: ProductionMeasure
  duration_seconds: ProductionMeasure
  small_sample: boolean
}

export interface ProductionSide {
  decided: number
  success_rate: BenchmarkRate | null
  /** A person merged the pull request. */
  approval_rate: BenchmarkRate | null
  cost_usd: ProductionMeasure
  duration_seconds: ProductionMeasure
  routing_sources: Record<string, number>
  config_versions: Record<string, number>
  off_config: number
  repositories: Record<string, number>
  agents: Record<string, number>
  trend: {
    split_at: string
    early: BenchmarkRate | null
    late: BenchmarkRate | null
    change: ProductionDifference | null
  } | null
  small_sample: boolean
}

export type ProductionFlag =
  | 'sparse'
  | 'config_drift'
  | 'selection_bias'
  | 'workload_mismatch'
  | 'trend_shift'
  | 'inconsistent'
  | 'ambiguous_join'

export interface ProductionRow {
  tier: string
  model: string
  population: 'both' | 'benchmark_only' | 'production_only'
  benchmark_arms: string[]
  recommended: boolean
  benchmark: ProductionBenchmarkSide | null
  production: ProductionSide | null
  /** Production minus benchmark success rate. */
  difference: ProductionDifference | null
  flags: ProductionFlag[]
}

export interface ProductionProposal {
  tier: string
  recommended: {
    arm: string | null
    agent: string | null
    model: string | null
    basis: string | null
    advisory: boolean | null
  }
  current: { model: string; jobs: number; of: number; share: number } | null
  status: 'proposed' | 'hold' | 'no_change' | 'none'
  reasons: string[]
  /** Always true: a person decides. */
  requires_human_approval: boolean
  /** Always false: nothing here changes a routing config. */
  applied: boolean
  rollback: {
    min_jobs: number
    success_rate_floor: number | null
    floor_basis: string
    max_cost_per_job_usd: number | null
    config_versions: number[]
    criteria: string[]
  } | null
}

export interface ProductionComparison {
  basis: 'observational'
  caveat: string
  benchmark_id: string
  kind: string
  benchmark: {
    benchmark_id: string
    jobs: number
    config_versions: number[]
    repositories: string[]
    workflow: string | null
    kind: string
  }
  production: { jobs_read: number; excluded: Record<string, number> }
  coverage: {
    decided: number
    tiered: number
    joinable: number
    benchmarked: number
    rate: number | null
  }
  rows: ProductionRow[]
  proposals: ProductionProposal[]
  warnings: string[]
  window: { since: string; until: string }
  benchmark_window: { since: string; until: string }
  truncated: boolean
}

/* -------------------------------------------------------------------------- */
/* Benches: benchmarks built in the app (`/benches`, `/benchmark-catalog`)     */
/* -------------------------------------------------------------------------- */

export interface CatalogAgent {
  name: string
  adapter: string
  model: string
  effort?: string
  /** Only in `pools`; absent means enabled. */
  enabled?: boolean
}

/**
 * What Updraft can run (its `GET /api/team-runs/catalog`). `repository`, `workflows` and
 * `issues` describe one repository: the one asked for, or the only one Updraft has. With
 * several and none asked for they are absent, and `repositories` is what to pick from.
 */
export interface BenchmarkCatalog {
  repository?: string
  private?: boolean
  /** `actors`: the logins allowed to dispatch the workflow. */
  workflows?: { id: string; builders: CatalogAgent[]; actors: string[] }[]
  issues?: { number: number; title: string }[]
  issuesTruncated?: boolean
  repositories?: { repository: string }[]
  /** The teams (pools with an enabled agent) a team run can name, with those agents. */
  teams?: { name: string; agents?: CatalogAgent[] }[]
  /** Every pool with every agent, `enabled` or not; absent from an older Updraft. */
  pools?: { name: string; agents: CatalogAgent[] }[]
}

export interface BenchTask {
  id: string
  issue: number
  tags: string[]
  difficulty?: SuiteDifficulty | null
}

/** A benchmark stored on the stack, and how far dispatching it got. */
export interface StoredBench {
  benchmark_id: string
  repository: string
  workflow: string
  /** The login Updraft dispatches as. */
  actor: string
  trials: number
  /** The Updraft teams (pools) it runs: each is an arm of the report. */
  teams: string[]
  tasks: BenchTask[]
  created_at: string
  updated_at: string
  version: number
  progress: { dispatched: number; refused: number; unsent: number }
  /** The suite version a benchmark was launched from (#96): nothing can be added to it. */
  suite?: SuiteRef
}

export interface BenchCreate {
  benchmark_id?: string
  /** Required when Updraft has several repositories. */
  repository?: string
  workflow: string
  /** Required unless the workflow allows exactly one login. */
  actor?: string
  trials?: number
}

export interface BenchTaskCreate {
  id: string
  issue: number
  tags?: string[]
}

export interface BenchCellResult {
  task_id: string
  team: string
  trial: number | null
  status: number | null
  disposition: string | null
  /** Updraft's own words for a refusal, and whether only a new benchmark helps. */
  message?: string | null
  job_id?: string | null
  base_sha?: string | null
}

/** One thing the preflight found: what it is, in words, and the tasks or teams it is about. */
export interface BenchPreflightIssue {
  code: string
  message: string
  subjects: string[]
}

/** One team's share of a preflight's estimate (`null` costs are unknown, never zero). */
export interface BenchTeamEstimate {
  cells: number
  cost_usd: number | null
  /** A 95% interval for the team's cost; `null` from fewer than two costed jobs. */
  interval: [number, number] | null
  /** The stored jobs it rests on, and how many of them reported a cost. */
  coverage: { jobs: number; costed: number }
  source: 'benchmark' | 'all' | null
  mean_cost_usd: number | null
  job_ms: number | null
  duration_ms_p50: number | null
  duration_ms_p90: number | null
}

/** `POST /benches/{benchmark_id}/preflight`: what a dispatch now would do. Informational. */
export interface BenchPreflight {
  benchmark_id: string
  ready: boolean
  /** The Updraft config version checked; `null` when its catalog could not be read. */
  config_version?: number | null
  cells: {
    total: number
    dispatched: number
    refused: number
    unsent: number
    to_send: number
    per_team: Record<string, { total: number; to_send: number }>
  }
  sample: { tasks: number; teams: number; trials: number; trials_per_team: number }
  estimates: {
    total: {
      cost_usd: number | null
      known_cost_usd: number
      unknown_teams: string[]
      interval: [number, number] | null
    }
    per_team: Record<string, BenchTeamEstimate>
    coverage: { cells: number; cells_estimated: number; jobs: number; costed: number }
    job_ms: number | null
    history_days: number
  }
  blockers: BenchPreflightIssue[]
  warnings: BenchPreflightIssue[]
}

/** A cell that was not sent, and why: its team has no enabled agent, for one. */
export interface BenchBlockedCell {
  task_id: string
  team: string
  trial: number
  reasons: { code: string; message: string }[]
}

export interface BenchDispatchResult {
  benchmark_id: string
  sent: BenchCellResult[]
  refused: BenchCellResult[]
  remaining: number
  /** Cells waiting for an unanswered trial of their task to name its base, or that another
   *  dispatch is sending: settled in a later pass. */
  held: number
  total: number
  /** Cells Nimbus did not send, the same ones on every call of a pass; absent with none. */
  blocked?: BenchBlockedCell[]
}

/* -------------------------------------------------------------------------- */
/* Suite versions (#96)                                                        */
/* -------------------------------------------------------------------------- */

export type SuiteDifficulty = 'easy' | 'medium' | 'hard'

/** A suite version, by id, revision and content hash. */
export interface SuiteRef {
  suite_id: string
  revision: number
  hash: string
}

/** One task of a suite version. */
export interface SuiteTask {
  id: string
  issue: number
  issue_title: string | null
  tags: string[]
  difficulty: SuiteDifficulty | null
}

/** An immutable suite version, as listed (no tasks). */
export interface SuiteSummary extends SuiteRef {
  format: string
  repository: string
  parent: SuiteRef | null
  source: 'bench' | 'import' | 'clone'
  source_ref: string | null
  description: string | null
  created_at: string
  task_count: number
  /** How many revisions the suite has (the listing only). */
  revisions?: number
}

/** A whole suite version: also its export document. */
export interface SuiteVersion extends Omit<SuiteSummary, 'task_count' | 'revisions'> {
  tasks: SuiteTask[]
  /** On a save: `false` when the content was already the latest revision. */
  created?: boolean
}

/** `POST /suites`: exactly one of `bench`, `from` or `document`. */
export interface SuiteSave {
  suite_id: string
  bench?: string
  from?: { suite_id: string; revision?: number | 'latest' }
  document?: unknown
  difficulty?: Record<string, SuiteDifficulty>
  tags?: Record<string, string[]>
  drop?: string[]
  description?: string
}

export interface SuiteLaunch extends BenchCreate {
  /** The Updraft teams (pools) to run. */
  teams: string[]
}

/** A benchmark launched from a suite version. */
export interface SuiteRun {
  benchmark_id: string
  suite: SuiteRef
  workflow: string
  teams: string[]
  trials: number
  created_at: string
}
/* -------------------------------------------------------------------------- */
/* Installation settings (#105)                                               */
/* -------------------------------------------------------------------------- */

/** How the server reaches Updraft: its API key, or not at all. */
export type UpdraftAuth = 'api_key' | 'none'

/** `GET /api/v1/settings/updraft`. The key itself is never returned. */
export interface UpdraftSettings {
  /** Updraft's base URL (`https://updraft.<domain>`), `null` when not set. */
  url: string | null
  auth: UpdraftAuth
  api_key: {
    configured: boolean
    /** Whether the stored value can be a key (one that cannot is never sent); `null` with none. */
    valid: boolean | null
    /** The key's first characters, for recognising it; `null` for an invalid value. */
    prefix: string | null
    /** ISO-8601; `null` for a key from the server's environment. */
    set_at: string | null
    source: 'secret' | 'environment' | null
  }
  /** Whether a key can be set here (kept in the stack's secret, not the environment). */
  can_set_key: boolean
  /** The scopes Nimbus needs on the key. */
  scopes: string[]
}

/* -------------------------------------------------------------------------- */
/* AI assistant keys (#131)                                                   */
/* -------------------------------------------------------------------------- */

/** One MCP key as `GET /mcp-keys` shows it: never the key, nor anyone's Cognito ids. */
export interface McpKey {
  id: string
  /** Who holds it, e.g. `laptop claude`. */
  label: string
  scopes: string[]
  /** The email of the person it acts as; `null` when the pool had none. */
  owner_email: string | null
  /** Whether it acts as the signed-in user. */
  mine: boolean
  created_at: string
  expires_at: string
  last_used_at: string | null
  expired: boolean
}

/** `GET /mcp-keys`: every key (newest first) and what it takes to make one. */
export interface McpKeyList {
  keys: McpKey[]
  /** The server's own idea of its MCP address (the app derives it: `mcpServerUrl`). */
  server_url: string
  /** Tool areas: each takes `<area>:read` or `<area>:write`. */
  areas: string[]
  /** Live keys one person may hold. */
  max_live_keys: number
  default_days: number
  max_days: number
  /** Until when this session may mint; `null` when it must sign in again first. */
  mint_allowed_until: string | null
}

/** `POST /mcp-keys`. The key always acts as the signed-in user. */
export interface McpKeyCreate {
  label: string
  scopes: string[]
  days: number
}

/** `201` from `POST /mcp-keys`: `key` is in this response and nowhere else, ever. */
export interface MintedMcpKey {
  key: string
  info: McpKey
}

/** Result of `backtest_selection` (`evals/optimize_backtest.py`, #118). A historical estimate. */
export interface OptimizeBacktest {
  split_at: string
  training: { count: number; comparison_ids: string[]; from: string | null; to: string | null }
  heldout: { count: number; comparison_ids: string[]; from: string | null; to: string | null }
  feasible: boolean
  selection: { selected_ids: string[] }
  reasons: Array<{ code: string; message: string }>
  exclusions: Array<{ evaluation_id: string | null; reason: string; link: string | null }>
  heldout_results: {
    regressions_total: number
    detected: number
    missed: number
    detection_rate: number | null
    detected_comparison_ids: string[]
    missed_comparison_ids: string[]
    missed_links: Array<{ evaluation_id: string; link: string }>
  }
  label: 'historical estimate'
  is_estimate: true
}

/* -------------------------------------------------------------------------- */
/* Benchmarks read together (`/bench-groupings`, `/bench-arm-comparison`)     */
/* -------------------------------------------------------------------------- */

export type BenchTier = 'easy' | 'medium' | 'hard'
export type BenchTagField = 'repo' | 'tier' | 'issue_type'

/** A canonical set: the finished benchmarks that are one result. */
export interface BenchSet {
  set_id: string
  label: string | null
  description: string | null
  benchmark_ids: string[]
  supersedes: {
    benchmark_id: string
    by: string
    task_ids: string[] | null
    reason: string | null
  }[]
  excluded: { benchmark_id: string; reason: string }[]
  updated_at: string
  /** On the answer to a save: members that are no bench built in the app. */
  not_stored?: string[]
}

export interface BenchSetSave {
  set_id: string
  label?: string
  benchmark_ids: string[]
  excluded?: { benchmark_id: string; reason: string }[]
}

export interface BenchGroupings {
  sets: BenchSet[]
  tiers: BenchTier[]
  /** Issue type id -> its name. */
  issue_types: Record<string, string>
}

/** What to set on a task; `clear` leaves fields untagged, with nothing inferred in their place. */
export interface TaskTagChange {
  task_id: string
  repo?: string
  tier?: string
  issue_type?: string
  clear?: BenchTagField[]
}

export interface ArmMean {
  value: number | null
  n: number
}

/** A mean that counts cells with no submission as 0. */
export interface ArmAdjustedMean extends ArmMean {
  zero_filled: number
  /** Pending or ungraded cells, in neither the sum nor `n`. */
  left_out: number
}

export type ArmCellState =
  'submitted' | 'failed' | 'not_run' | 'not_attributable' | 'unresolved' | 'pending'

export interface ArmSummary {
  tasks: number
  cells: number
  states: Record<ArmCellState, number>
  /** Per state but `submitted`: why, with how many. */
  reasons: Partial<Record<ArmCellState, Record<string, number>>>
  outcomes: {
    full_pass: number
    partial: number
    no_submission: number
    ungraded: number
    pending: number
  }
  submitted_mean: ArmMean
  reliability_adjusted: ArmAdjustedMean
  attributable_adjusted: ArmAdjustedMean
  full_pass: ArmMean & { passes: number; of_submitted: number | null }
  cost: {
    mean_usd: number | null
    total_usd: number | null
    reported: number
    jobs: number
    coverage: number | null
  }
  duration: { median_ms: number | null; mean_ms: number | null; reported: number; jobs: number }
  merge_wins: number
}

export interface ComparedArm extends ArmSummary {
  id: string
  label: string
  family: string
  paired_tier: BenchTier | null
  teams: Record<string, 'mapped' | 'inferred' | 'unmapped'>
  ranking_eligible: boolean
  ineligible_reasons: { code: string; cells: number }[]
  models: string[]
  efforts: string[]
}

export interface ComparedFamily extends ArmSummary {
  id: string
  label: string
  arms: string[]
  ranking_eligible: boolean
}

export interface ArmSlice {
  key: string
  label: string
  tasks: number
  cells: number
  families: Record<string, ArmSummary>
}

export interface ArmPairMetric {
  mean_difference: number | null
  interval: [number, number] | null
  tasks: number
  left_out: number
  a_better: number
  b_better: number
  tied: number
  small_sample: boolean
}

export interface ArmPair {
  a: string
  b: string
  shared_tasks: number
  not_comparable_tasks: number
  ranking_eligible: boolean
  metrics: Record<'reliability_adjusted' | 'submitted_mean' | 'full_pass', ArmPairMetric>
}

export interface TaggedValue {
  value: string | null
  source: 'manual' | 'backfill' | 'inferred' | 'untagged'
}

export interface ComparedTask {
  task_id: string
  benchmark_ids: string[]
  issue: number | null
  repo: TaggedValue
  tier: TaggedValue
  issue_type: TaggedValue
  comparable: boolean
  winner: string | null
}

export interface ComparedCell {
  benchmark_id: string
  task_id: string
  arm: string
  family: string
  team: string
  trial: number
  job: string | null
  state: ArmCellState
  /** Why, for every state but `submitted`. */
  reason: string | null
  /** The state found before anybody reclassified the cell. */
  reported_state: ArmCellState
  /** `grade`: submitted by its grade, though its job ended without a review. */
  attribution: 'reported' | 'grade' | 'manual'
  /** What Updraft, then its runner, said of the whole job. */
  job_outcomes: string[]
  graded: boolean
  full_pass: boolean | null
  score: number | null
  tests_passed?: number
  tests_total?: number
  cost_usd: number | null
  duration_ms: number | null
  model: string | null
  effort: string | null
  pull_request: number | null
  pull_request_url: string | null
}

export interface AttributedCell {
  benchmark_id: string
  task_id: string
  arm: string
  team: string
  trial: number
  job: string | null
  job_outcomes: string[]
}

export interface ReclassifiedCell extends AttributedCell {
  from: ArmCellState
  to: ArmCellState
  reason: string
  by: string | null
  at: string
}

export interface ArmComparison {
  type: 'arm_comparison'
  benchmark_ids: string[]
  set: Pick<BenchSet, 'set_id' | 'label' | 'description' | 'excluded'> | null
  totals: Omit<ArmSummary, 'merge_wins'> & { all_cells: number }
  duplicates: {
    superseded_cells: number
    superseded: {
      benchmark_id: string
      by: string
      basis: 'declared' | 'latest_bench'
      reason: string | null
      cells: number
      task_ids: string[]
    }[]
  }
  arms: ComparedArm[]
  families: ComparedFamily[]
  slices: Record<BenchTagField, ArmSlice[]>
  merges: {
    tasks: number
    merged: number
    all_failed: number
    undecided: string[]
    by_arm: Record<string, number>
    by_family: Record<string, number>
    unattributed: { task_id: string; arm: string | null }[]
    /** Decided on grades by hidden tests that were replaced since. */
    decided_on_replaced_tests?: string[]
  }
  pairs: { arms: ArmPair[]; families: ArmPair[]; method: string }
  tasks: ComparedTask[]
  attribution: {
    by_grade: AttributedCell[]
    manual: ReclassifiedCell[]
    /** On record, for a cell that has since changed. */
    not_applied: (ReclassifiedCell & { why: string })[]
  }
  cells: ComparedCell[]
  warnings: string[]
}
