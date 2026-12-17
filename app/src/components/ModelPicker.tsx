/**
 * Model picker, shared by the Workbench's Model card and the Evals launcher.
 *
 * Reads the catalog from `modelStore` (one idempotent `loadModels()` on
 * mount, so mounting this twice still issues a single request) and writes the
 * choice straight into `runConfigStore.model_id` / `.provider`.
 *
 * Options are grouped by `ModelInfo.source` (Bedrock / Anthropic / OpenAI /
 * Mistral / Ollama (local)) rather than the free-text `provider` display string, so an
 * unconfigured or unreachable backend can be flagged consistently regardless
 * of what its models happen to be named. See `groupModelsBySource`.
 */

import { useEffect, useMemo, type ReactNode } from 'react'
import { Alert, Field, Input, Select } from '@readysetcloud/ui'
import { findModel, groupModelsBySource, useRunConfigStore, useModelStore } from '../stores'
import type { ModelSource } from '../api'

const PROVIDER_OPTIONS: Array<{ value: ModelSource; label: string }> = [
  { value: 'bedrock', label: 'Bedrock' },
  { value: 'anthropic', label: 'Anthropic' },
  { value: 'openai', label: 'OpenAI' },
  { value: 'mistral', label: 'Mistral' },
  { value: 'ollama', label: 'Ollama' }
]

export interface ModelPickerProps {
  /** The select's label (visible, or wrapped in `sr-only` under a heading). */
  label: ReactNode
}

export default function ModelPicker({ label }: ModelPickerProps) {
  const models = useModelStore(state => state.models)
  const loading = useModelStore(state => state.modelsLoading)
  const loaded = useModelStore(state => state.modelsLoaded)
  const error = useModelStore(state => state.modelsError)
  const providers = useModelStore(state => state.modelProviders)
  const loadModels = useModelStore(state => state.loadModels)

  const modelId = useRunConfigStore(state => state.model_id)
  const provider = useRunConfigStore(state => state.provider)
  const setModelId = useRunConfigStore(state => state.setModelId)
  const setProvider = useRunConfigStore(state => state.setProvider)
  const selectModel = useRunConfigStore(state => state.selectModel)

  useEffect(() => {
    void loadModels()
  }, [loadModels])

  const { groups, unavailable } = useMemo(
    () => groupModelsBySource(models, providers),
    [models, providers]
  )
  const selected = findModel(models, modelId)
  // A model id the catalog does not list -- typed by hand while the catalog
  // was unavailable, then persisted -- is still what a run or evaluation will
  // send, so it stays visible (as its own option, and editable below) rather
  // than leaving the select on its placeholder.
  // Only once the catalog has resolved (or failed): while it loads, `models`
  // is empty and every persisted id would look unlisted for a moment.
  const catalogSettled = (loaded && !loading) || error !== null
  const unlisted = modelId !== '' && !selected && catalogSettled
  const showManual = error !== null || (!loading && models.length === 0) || unlisted

  function handleSelect(id: string) {
    const model = id === '' ? null : findModel(models, id)
    if (model) selectModel(model.model_id, model.source)
    else setModelId(id)
  }

  return (
    <div className="space-y-2">
      <Field label={label}>
        {field => (
          <select
            {...field}
            className="input"
            value={modelId}
            onChange={event => handleSelect(event.target.value)}
          >
            <option value="">
              {loading && models.length === 0 ? 'Loading models…' : 'Select a model…'}
            </option>
            {unlisted && <option value={modelId}>{modelId} (entered manually)</option>}
            {groups.map(group => (
              <optgroup key={group.source} label={group.label} disabled={group.disabled}>
                {group.models.map(model => (
                  <option key={model.model_id} value={model.model_id} disabled={group.disabled}>
                    {model.name}
                  </option>
                ))}
              </optgroup>
            ))}
          </select>
        )}
      </Field>

      {unavailable.length > 0 && !loading && (
        <p className="text-xs text-muted-foreground">
          Not shown: {unavailable.map(entry => `${entry.label} (not configured)`).join(', ')}
        </p>
      )}

      {selected && (
        <p className="text-xs text-muted-foreground break-all">
          <span className="font-mono">{selected.model_id}</span>
          {' · '}
          {selected.kind === 'inference-profile' ? 'inference profile' : 'foundation model'}
          {selected.supports_streaming ? ' · streaming' : ' · no streaming'}
        </p>
      )}

      {showManual && (
        <div className="space-y-2">
          {error ? (
            <Alert variant="error">Could not load models: {error.message}</Alert>
          ) : !loading && models.length === 0 ? (
            <Alert variant="info">No models available from any configured provider.</Alert>
          ) : (
            <Alert variant="info">
              <span className="font-mono break-all">{modelId}</span> is not in the model list; it
              runs as entered, with the provider below.
            </Alert>
          )}
          {/* Fallback affordance: the catalog degrades to empty rather than
                erroring when a provider listing fails (expired AWS session,
                NIMBUS_FAKE_MODEL runs, no providers configured), so let a
                model id be typed directly rather than blocking on the dropdown.
                A provider select sits next to it since a manually-typed id
                carries no `source`. */}
          <div className="flex gap-2 items-end">
            <div className="flex-1">
              <Input
                label="Enter model id manually"
                type="text"
                className="font-mono text-xs"
                placeholder="e.g. anthropic.claude-3-5-sonnet-20241022-v2:0"
                value={modelId}
                onChange={event => setModelId(event.target.value)}
              />
            </div>
            <div>
              <Select
                label="Provider"
                className="text-xs"
                value={provider}
                onChange={event => setProvider(event.target.value as ModelSource)}
              >
                {PROVIDER_OPTIONS.map(option => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </Select>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
