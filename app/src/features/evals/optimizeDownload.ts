/**
 * Saving and reopening the files the Optimize smoke suite works with (#120).
 * A smoke suite and its report are downloaded as JSON: the suite loader reads
 * JSON as it reads YAML, so `nimbus eval --suite` takes the file as it is.
 */

/** Save `value` as a JSON file named `filename`, through a temporary object URL. */
export function downloadJson(filename: string, value: unknown): void {
  const blob = new Blob([`${JSON.stringify(value, null, 2)}\n`], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}

/** The text of a file the user picked. `Blob.text` where it exists, else a FileReader. */
export function readFileText(file: File): Promise<string> {
  if (typeof file.text === 'function') return file.text()
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error ?? new Error(`could not read ${file.name}`))
    reader.readAsText(file)
  })
}
