import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '..'

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('trajectory trace endpoints', () => {
  it('sends the file as it is, with the attempt identifiers in the query', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => new Response('{"ok":true}'))
    vi.stubGlobal('fetch', fetchMock)
    const file = new Blob(['{"format":"x"}'])

    await api.benchmarks.validateTrace(file, { attempt_id: 'prod#job-1', trial: 2 })
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toContain('/api/v1/agent-jobs/trajectory-trace?attempt_id=prod%23job-1&trial=2')
    expect(init.method).toBe('POST')
    expect(init.body).toBe(file)
    expect(init.headers['content-type']).toBe('application/octet-stream')

    await api.benchmarks.traceExample()
    expect(fetchMock.mock.calls[1][0]).toContain('/agent-jobs/trajectory-trace/example')
  })
})
