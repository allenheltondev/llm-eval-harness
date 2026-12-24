/**
 * Whether a suite's held-out results have been seen in this browser tab. Once
 * they have, computing under any other split, budget, pin or tag is tuning on
 * them, and stays so: the results can no longer pass for independent
 * validation.
 */

interface Seen {
  /** The first settings whose results were shown. */
  settings: string
  tuned: boolean
}

const key = (suite: string) => `nimbus.optimize.seen.${suite}`

function read(suite: string): Seen | null {
  try {
    return JSON.parse(sessionStorage.getItem(key(suite)) ?? 'null') as Seen | null
  } catch {
    return null
  }
}

export function wasTunedOnHeldout(suite: string, settings: string): boolean {
  const seen = read(suite)
  return seen !== null && (seen.tuned || seen.settings !== settings)
}

export function rememberResults(suite: string, settings: string, tuned: boolean): void {
  const seen = read(suite)
  try {
    sessionStorage.setItem(
      key(suite),
      JSON.stringify({ settings: seen?.settings ?? settings, tuned: tuned || !!seen?.tuned })
    )
  } catch {
    // No storage: the label still follows this request's own flag.
  }
}
