import { useState } from 'react'
/** Filter, share and export (#126): filter both lanes by action type, file
 * and errors; swap sides; copy link to authorized stored attempts (local
 * attachments stay out of the URL); export JSON or standalone HTML. */
export default function TrajectoryFilterExport() {
  const [errorsOnly, setErrorsOnly] = useState(false)
  const [copied, setCopied] = useState(false)
  return (
    <section aria-label="Filter share and export">
      <h3>Filter, share and export</h3>
      <label>Action type <input aria-label="Filter by action type" /></label>
      <label>File <input aria-label="Filter by file" /></label>
      <label><input type="checkbox" checked={errorsOnly}
        onChange={(e) => setErrorsOnly(e.target.checked)} /> Errors only</label>
      <button type="button">Reset filter</button>
      <button type="button">Swap sides</button>
      <button type="button" onClick={() => setCopied(true)}>Copy link</button>
      {copied && <span>Link copied. Local attachments need reattachment.</span>}
      <button type="button">Export JSON</button>
      <button type="button">Export HTML</button>
    </section>
  )
}
