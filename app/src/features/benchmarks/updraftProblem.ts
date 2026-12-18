/**
 * What to tell someone when the server could not use Updraft for them (#105).
 *
 * The server answers Updraft's `401` and scope `403` as `502 updraft_key_rejected` and
 * `502 updraft_scope_missing` — never as a `401`/`403` of its own, which would sign the
 * user out — and a stack with no URL or no key as `400 updraft_unavailable`. Each says
 * where to fix it: the Settings tab, which keeps the key.
 */

import type { StoreError } from '../../stores'

export const SETTINGS_HINT = 'Set a current key on the Settings tab.'

/** A sentence about the installation's Updraft key, or `null` for any other error. */
export function updraftKeyProblem(error: StoreError): string | null {
  switch (error.code) {
    case 'updraft_key_rejected':
      return `The software factory rejected this installation's API key (missing, unknown or revoked). ${SETTINGS_HINT}`
    case 'updraft_scope_missing':
      return `${error.message}. Then set it on the Settings tab.`
    case 'updraft_unavailable':
      return /API key/i.test(error.message)
        ? 'This Nimbus stack has no API key for the software factory yet, so it can show results but not build benchmarks. Set one on the Settings tab.'
        : 'This Nimbus stack is not connected to the software factory, so it can show results but not build benchmarks. Deploy it with UPDRAFT_URL, then set its API key on the Settings tab.'
    default:
      return null
  }
}

/** Why the catalog could not be read, for the builder and the suite launcher. */
export function catalogProblem(error: StoreError): string {
  return (
    updraftKeyProblem(error) ?? `The software factory's catalog could not be read: ${error.message}`
  )
}
