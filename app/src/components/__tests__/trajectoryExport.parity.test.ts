/**
 * UI versus CLI parity (#126). Every expected value in
 * ./trajectoryExport.parity was produced by the Python engine
 * (server/nimbus/agentjobs/trajectory_export.py) run on the fixture
 * document, so these assertions pin the browser engine in
 * ../trajectoryExport.ts to the CLI's exact outputs.
 */

import { describe, expect, it } from 'vitest'
import {
  exportHtml,
  exportJson,
  filterComparison,
  shareLink,
  swapComparison
} from '../trajectoryExport'
import { parityCases, parityDocument, type ParityCase } from './trajectoryExport.parity'

interface CliPayload {
  comparison: unknown
  filters?: Record<string, unknown>
  swap?: unknown
}

function runCase(testCase: ParityCase): unknown {
  const document = testCase.document ?? parityDocument
  switch (testCase.kind) {
    case 'filter':
      return filterComparison(document, testCase.criteria ?? {})
    case 'swap':
      return swapComparison(document)
    case 'filter_swap':
      return swapComparison(filterComparison(document, testCase.criteria ?? {}))
    case 'share':
      return shareLink(testCase.base_url ?? '', document)
    case 'export_json':
      return exportJson(document)
    case 'export_html':
      return exportHtml(document)
    case 'cli': {
      // Mirror main(): filter (when given), then swap (when truthy),
      // then write the redacted JSON plus a newline.
      const payload = testCase.payload as CliPayload
      let result = payload.comparison
      if (payload.filters) result = filterComparison(result, payload.filters)
      if (payload.swap) result = swapComparison(result)
      return exportJson(result) + '\n'
    }
    default:
      throw new Error(`unknown parity kind: ${testCase.kind}`)
  }
}

describe('trajectoryExport matches the Python CLI engine', () => {
  for (const testCase of parityCases) {
    const label = `${testCase.kind}${testCase.name ? ` ${testCase.name}` : ''}`
    it(`matches the Python engine: ${label}`, () => {
      const actual = runCase(testCase)
      if (
        testCase.kind === 'export_json' ||
        testCase.kind === 'export_html' ||
        testCase.kind === 'cli'
      ) {
        // Byte-exact: the JSON and HTML spellings mirror Python's.
        expect(actual).toBe(testCase.expected)
      } else {
        expect(actual).toEqual(testCase.expected)
      }
      if (testCase.kind === 'cli') {
        expect(testCase.rc).toBe(0)
        expect(testCase.stderr).toBe('')
        expect(JSON.parse(actual as string)).toEqual(JSON.parse(testCase.expected as string))
      }
    })
  }
})
