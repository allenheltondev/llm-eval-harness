/** The pure parts of the AI assistant keys section: scopes, labels, connection steps. */

import { describe, expect, it } from 'vitest'
import {
  addServerCommand,
  describeScopes,
  guessPlatform,
  labelProblem,
  scopesFor,
  setupSteps
} from '../mcpSetup'

const AREAS = ['runs', 'evals', 'bench']
const URL = 'https://api.example.com/api/v1/mcp'

describe('scopesFor', () => {
  it('passes all:read and all:write through', () => {
    expect(scopesFor('all:read', {}, AREAS)).toEqual(['all:read'])
    expect(scopesFor('all:write', { runs: 'none' }, AREAS)).toEqual(['all:write'])
  })

  it('names each chosen area at its level, skipping none', () => {
    expect(scopesFor('custom', { runs: 'read', bench: 'write', evals: 'none' }, AREAS)).toEqual([
      'runs:read',
      'bench:write'
    ])
    expect(scopesFor('custom', {}, AREAS)).toEqual([])
  })
})

describe('describeScopes', () => {
  it('reads as a few words', () => {
    expect(describeScopes(['runs:write', 'evals:write', 'bench:write'], AREAS)).toBe(
      'Read and change everything'
    )
    expect(describeScopes(['runs:read', 'evals:read', 'bench:read'], AREAS)).toBe('Read everything')
    expect(describeScopes(['bench:write', 'runs:read', 'runs:write', 'evals:read'], AREAS)).toBe(
      'Read and change runs, bench; read evals'
    )
    expect(describeScopes(['runs:read'], AREAS)).toBe('Read runs')
    expect(describeScopes([], AREAS)).toBe('No access')
    expect(describeScopes([], [])).toBe('No access')
  })
})

describe('labelProblem', () => {
  it("follows the server's rule", () => {
    expect(labelProblem(' laptop claude ')).toBeNull()
    expect(labelProblem('ci/runner-1.prod:main_x')).toBeNull()
    expect(labelProblem('  ')).toMatch(/Name the key/)
    expect(labelProblem('x'.repeat(61))).toMatch(/at most 60/)
    expect(labelProblem('$(whoami)')).toMatch(/letters, digits/)
  })
})

describe('setupSteps', () => {
  it('keeps the key in NIMBUS_MCP_KEY, never in a command', () => {
    const command = addServerCommand(URL)
    expect(command).toBe(
      `claude mcp add --transport http --scope user nimbus ${URL} --header 'Authorization: Bearer \${NIMBUS_MCP_KEY}'`
    )
    for (const platform of ['windows', 'unix'] as const) {
      const steps = setupSteps(platform, URL)
      const commands = steps.map(step => step.command).filter(Boolean)
      expect(commands).toContain(command)
      expect(commands.join('\n')).not.toMatch(/nimbusmcp_[0-9a-f]{16}\./)
    }
  })

  it('reads the key at a prompt on Windows and from the profile elsewhere', () => {
    expect(setupSteps('windows', URL)[0].command).toBe(
      "[Environment]::SetEnvironmentVariable('NIMBUS_MCP_KEY', (Read-Host 'Paste your MCP key'), 'User')"
    )
    expect(setupSteps('unix', URL)[0].command).toBe("export NIMBUS_MCP_KEY='nimbusmcp_…'")
  })
})

describe('guessPlatform', () => {
  it('guesses from the user agent', () => {
    expect(guessPlatform('Mozilla/5.0 (Windows NT 10.0; Win64; x64)')).toBe('windows')
    expect(guessPlatform('Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)')).toBe('unix')
    expect(['windows', 'unix']).toContain(guessPlatform())
  })
})
