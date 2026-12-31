/**
 * Saves text the app already holds as a file.
 *
 * Through a `Blob`, not a `data:` link: browsers cap the length of a link, and a run's
 * recorded calls can pass it.
 */
export function downloadText(filename: string, text: string, type: string): void {
  const url = URL.createObjectURL(new Blob([text], { type }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}
