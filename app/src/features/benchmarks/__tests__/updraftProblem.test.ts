/** updraftProblem: what to say when the server could not use Updraft's key (#105). */

import { describe, expect, it } from 'vitest'
import { catalogProblem, updraftKeyProblem } from '../updraftProblem'

describe('updraftKeyProblem', () => {
  it('points every key problem at the Settings tab', () => {
    expect(updraftKeyProblem({ code: 'updraft_key_rejected', message: 'x' })).toMatch(
      /rejected this installation's API key.*Settings tab/
    )
    expect(
      updraftKeyProblem({
        code: 'updraft_scope_missing',
        message: "Updraft's API key lacks the benchmark:read scope"
      })
    ).toBe("Updraft's API key lacks the benchmark:read scope. Then set it on the Settings tab.")
    expect(
      updraftKeyProblem({
        code: 'updraft_unavailable',
        message: "This stack knows Updraft's URL but has no API key: set one under Settings"
      })
    ).toMatch(/no API key for the software factory yet/)
    expect(updraftKeyProblem({ code: 'updraft_unavailable', message: 'not connected' })).toMatch(
      /Deploy it with UPDRAFT_URL/
    )
    expect(updraftKeyProblem({ code: 'updraft_error', message: 'x' })).toBeNull()
  })
})

describe('catalogProblem', () => {
  it('falls back to the catalog read failing', () => {
    expect(catalogProblem({ code: 'updraft_error', message: 'timeout' })).toBe(
      "The software factory's catalog could not be read: timeout"
    )
    expect(catalogProblem({ code: 'updraft_key_rejected', message: 'x' })).toMatch(/Settings/)
  })
})
