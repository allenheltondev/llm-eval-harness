/**
 * Public surface of the store layer.
 *
 * Independent slices, each a plain zustand store:
 *
 *   runConfigStore   workbench form state (persisted)
 *   runStore         the active run: stream, tools, metrics
 *   modelStore       the model catalog
 *   historyStore     paged past runs + detail cache
 *   evalStore        evaluations list + the followed evaluation
 *   optimizeStore    a suite's comparable past evaluations + two arms' outcomes
 *   guardrailStore   guardrail list, details, versions, CRUD
 *   mcpServerStore   saved MCP servers, CRUD, connection tests
 *   settingsStore    UI preferences (persisted)
 *   benchmarkStore   Updraft benchmarks + the open benchmark's report
 *   productionStore  the open benchmark's tier routes beside production outcomes
 *   suiteStore       immutable benchmark suite versions + benchmarks launched from them
 *   installationStore  installation settings: the Updraft connection and its key
 *   mcpKeyStore      AI assistant keys for this stack's MCP server
 *
 * Stores never import React and never import each other's hooks for reading —
 * the only cross-store traffic is an action calling another store's
 * `getState()`:
 *
 *   runStore  -> historyStore.invalidate()   on run_complete / cancel / error
 *   evalStore -> historyStore.invalidate()   on eval_complete
 *
 * Both are one-way (historyStore imports nothing), so there is no cycle.
 */

export { type StoreError, isAborted, toStoreError } from './errors'

export {
  useRunConfigStore,
  toRunRequest,
  selectCanRun,
  DEFAULT_RUN_CONFIG,
  RUN_CONFIG_STORAGE_KEY,
  mergePersistedRunConfig,
  type RunConfigData,
  type RunConfigActions,
  type RunConfigStore
} from './runConfigStore'

export {
  useRunStore,
  reduceRunEvent,
  phaseForWireStatus,
  isTerminalPhase,
  elapsedMs,
  activeRunController,
  selectIsRunning,
  selectElapsedMs,
  selectHasOutput,
  INITIAL_RUN_STATE,
  type RunPhase,
  type ToolEventEntry,
  type RunMessage,
  type RunStateData,
  type RunActions,
  type RunStore
} from './runStore'

export {
  useModelStore,
  findModel,
  groupModelsBySource,
  INITIAL_MODEL_STATE,
  type ModelStateData,
  type ModelActions,
  type ModelStore,
  type ModelSourceGroup,
  type GroupedModels
} from './modelStore'

export {
  useHistoryStore,
  selectHasMore,
  selectNeedsRefresh,
  selectHasFilters,
  HISTORY_PAGE_SIZE,
  INITIAL_HISTORY_STATE,
  type HistoryFilters,
  type HistoryStateData,
  type HistoryActions,
  type HistoryStore
} from './historyStore'

export {
  useEvalStore,
  reduceEvalEvent,
  computeProgress,
  phaseForEvalStatus,
  progressFraction,
  activeEvalController,
  selectIsEvaluating,
  selectProgressFraction,
  EMPTY_PROGRESS,
  INITIAL_EVAL_STATE,
  type EvalPhase,
  type EvalProgress,
  type EvalStateData,
  type EvalActions,
  type EvalStore
} from './evalStore'

export {
  useOptimizeStore,
  isInverted,
  windowOf,
  INITIAL_OPTIMIZE_STATE,
  type OptimizeWindow,
  type OptimizeQuestion,
  type OptimizeStateData,
  type OptimizeActions,
  type OptimizeStore
} from './optimizeStore'

export {
  useGuardrailStore,
  guardrailCacheKey,
  toSummary,
  readyGuardrails,
  selectGuardrailDetail,
  INITIAL_GUARDRAIL_STATE,
  type GuardrailStateData,
  type GuardrailActions,
  type GuardrailStore
} from './guardrailStore'

export {
  useMcpServerStore,
  knownMcpServerIds,
  MAX_RUN_MCP_SERVERS,
  INITIAL_MCP_SERVER_STATE,
  type McpServerStateData,
  type McpServerActions,
  type McpServerStore
} from './mcpServerStore'

export {
  useSettingsStore,
  resolveTheme,
  DEFAULT_SETTINGS,
  DEFAULT_GRADER_MODEL_ID,
  DEFAULT_EVAL_N,
  SETTINGS_STORAGE_KEY,
  type ThemePreference,
  type EvalExecutionPreference,
  type SettingsData,
  type SettingsActions,
  type SettingsStore
} from './settingsStore'

export {
  useBenchmarkStore,
  selectBaseline,
  INITIAL_BENCHMARK_STATE,
  type BenchmarkStateData,
  type BenchmarkActions,
  type BenchmarkStore
} from './benchmarkStore'

export {
  useProductionStore,
  INITIAL_PRODUCTION_STATE,
  type ProductionStateData,
  type ProductionActions,
  type ProductionStore
} from './productionStore'

export {
  useSuiteStore,
  INITIAL_SUITE_STATE,
  type SuiteStateData,
  type SuiteActions,
  type SuiteStore
} from './suiteStore'

export {
  useInstallationStore,
  INITIAL_INSTALLATION_STATE,
  type InstallationStateData,
  type InstallationActions,
  type InstallationStore
} from './installationStore'

export {
  useMcpKeyStore,
  INITIAL_MCP_KEY_STATE,
  type McpKeyStateData,
  type McpKeyActions,
  type McpKeyStore
} from './mcpKeyStore'
