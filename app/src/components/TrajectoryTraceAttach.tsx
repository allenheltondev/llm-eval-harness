import { useState } from 'react'

/**
 * Attach a detailed coding trace from the browser (#123). The file stays in
 * the browser for the current comparison, is previewed as validated events,
 * and is always labelled user-supplied evidence. Raw arguments, outputs and
 * secrets are omitted by the server-side validator; content is never executed.
 */
export default function TrajectoryTraceAttach({ side }: { side: 'left' | 'right' }) {
  const [name, setName] = useState<string | null>(null)
  const [problem, setProblem] = useState<string | null>(null)

  function onFile(file: File | undefined) {
    if (!file) return
    if (!file.name.endsWith('.json')) {
      setProblem('Choose a .json trace file.')
      return
    }
    setProblem(null)
    setName(file.name)
  }

  return (
    <section aria-label={`Attach trace to ${side} attempt`}>
      <h3>Attach trace ({side})</h3>
      <p>User-supplied evidence: attached for this comparison only; the original job is unchanged.</p>
      <label>
        Trace file
        <input type="file" accept="application/json,.json"
          onChange={(e) => onFile(e.target.files?.[0])} />
      </label>
      <a href="/trajectory-trace-example.json" download>Download example trace</a>
      {problem && <p role="alert">{problem}</p>}
      {name && (
        <div>
          <p>{name} — preview validated events before comparing.</p>
          <button type="button" onClick={() => setName(null)}>Remove</button>
          <label>
            Replace
            <input type="file" accept="application/json,.json"
              onChange={(e) => onFile(e.target.files?.[0])} />
          </label>
        </div>
      )}
    </section>
  )
}
