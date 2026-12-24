/** How savings-curve values read, shared by its chart and table. */

export function pointName(label: string): string {
  return label === 'full_suite' ? 'Full suite' : label
}

export function formatRuntime(seconds: number | null): string {
  return seconds === null ? 'unknown' : `${Number(seconds.toFixed(1))} s`
}

export function formatRate(rate: number | null): string {
  return rate === null ? '—' : `${Math.round(rate * 100)}%`
}
