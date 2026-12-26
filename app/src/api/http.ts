/**
 * Base fetch wrapper for the Nimbus API.
 *
 * JSON in, JSON out; every non-2xx becomes an `ApiError` built from the
 * server's error envelope (falling back to the raw body / status text), and
 * aborts become `StreamAbortedError`. No retries, no caching, no state — the
 * stores above this layer own all of that.
 */

import { ApiError, StreamAbortedError, isAbortError } from './errors'

/** Routers are mounted under this prefix (see server/nimbus/main.py). */
export const API_PREFIX = '/api/v1'

const DEFAULT_BASE_URL = 'http://localhost:8000'

export const NDJSON_MEDIA_TYPE = 'application/x-ndjson'

export type QueryValue = string | number | boolean | null | undefined
export type QueryParams = Record<string, QueryValue | QueryValue[]>

/**
 * The configured API origin, without a trailing slash and without the
 * `/api/v1` prefix (which `apiUrl` adds).
 */
export function baseUrl(): string {
  const configured = import.meta.env?.VITE_API_URL
  const raw = typeof configured === 'string' && configured.trim() !== '' ? configured : DEFAULT_BASE_URL
  const trimmed = raw.trim().replace(/\/+$/, '')
  // Tolerate a base that already carries the version prefix.
  return trimmed.endsWith(API_PREFIX) ? trimmed.slice(0, -API_PREFIX.length) : trimmed
}

/**
 * Serialize query params, dropping `undefined`/`null` and expanding arrays into
 * repeated keys. Returns `""` when nothing survives.
 */
export function buildQuery(params?: QueryParams): string {
  if (!params) return ''
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    const values = Array.isArray(value) ? value : [value]
    for (const item of values) {
      if (item === undefined || item === null) continue
      search.append(key, String(item))
    }
  }
  const query = search.toString()
  return query === '' ? '' : `?${query}`
}

/** Absolute URL for an API path (path is relative to `/api/v1`). */
export function apiUrl(path: string, params?: QueryParams): string {
  const suffix = path.startsWith('/') ? path : `/${path}`
  return `${baseUrl()}${API_PREFIX}${suffix}${buildQuery(params)}`
}

/**
 * Where this stack's MCP server answers (#128): the API's own `/api/v1/mcp`, on the
 * same base every other call uses. The one place the app derives it; the Settings
 * page's AI assistant keys show it in their connection steps.
 */
export function mcpServerUrl(): string {
  return apiUrl('/mcp')
}

/* -------------------------------------------------------------------------- */
/* Bearer tokens                                                              */
/* -------------------------------------------------------------------------- */

export interface AuthTokenProvider {
  /** A valid token to send, or `null` to send the request unauthenticated. */
  getToken: () => Promise<string | null>
  /**
   * Called when the server answers 401 — the session is gone as far as the
   * server is concerned (revoked user, rotated pool). The request still
   * rejects with the `ApiError`; this is the hook the auth layer uses to
   * drop the local session and show the sign-in screen.
   */
  onUnauthorized?: () => void
  /**
   * Called when the server answers 403: signed in, but this account has not
   * been granted the stack (it is not in the required Cognito group). The
   * auth layer shows a no-access screen rather than a broken app.
   */
  onForbidden?: () => void
}

let tokenProvider: AuthTokenProvider | null = null

/**
 * Install (or, with `null`, remove) the provider every request asks for a
 * bearer token. Set by `AuthGate` once `/health` says the deployment
 * requires sign-in; never set locally, so requests stay exactly as before.
 */
export function setAuthTokenProvider(provider: AuthTokenProvider | null): void {
  tokenProvider = provider
}

/** `headers` plus `authorization` when a provider hands back a token. */
export async function withAuthHeader(
  headers: Record<string, string>
): Promise<Record<string, string>> {
  if (!tokenProvider || 'authorization' in headers) return headers
  let token: string | null = null
  try {
    token = await tokenProvider.getToken()
  } catch {
    token = null
  }
  return token ? { ...headers, authorization: `Bearer ${token}` } : headers
}

/**
 * A 403 that is not about the account: `reauth_required` asks a signed-in, granted user
 * to sign in again before one action (minting an MCP key), so it must not lock them out.
 */
const NOT_ABOUT_THE_ACCOUNT = new Set(['reauth_required'])

/** Let the auth layer know the server rejected the session, or the account. */
export function noteResponseStatus(status: number, code?: string): void {
  if (status === 401) tokenProvider?.onUnauthorized?.()
  if (status === 403 && !(code && NOT_ABOUT_THE_ACCOUNT.has(code))) tokenProvider?.onForbidden?.()
}

export interface RequestOptions {
  /** Query string parameters. */
  query?: QueryParams
  /** JSON request body. Omit for bodyless methods. */
  body?: unknown
  /** A body sent exactly as given (a user's file), for a route that reads the bytes itself. */
  rawBody?: Blob
  /** Extra headers merged over the defaults. */
  headers?: Record<string, string>
  signal?: AbortSignal
}

/** Perform a JSON request, returning the parsed body (`undefined` for 204). */
export async function request<T>(
  method: string,
  path: string,
  options: RequestOptions = {}
): Promise<T> {
  let headers: Record<string, string> = { accept: 'application/json', ...options.headers }
  let body: string | Blob | undefined = options.rawBody

  if (options.rawBody !== undefined) {
    headers['content-type'] = headers['content-type'] ?? 'application/json'
  }
  if (options.body !== undefined) {
    headers['content-type'] = headers['content-type'] ?? 'application/json'
    body = JSON.stringify(options.body)
  }
  headers = await withAuthHeader(headers)

  let response: Response
  try {
    response = await fetch(apiUrl(path, options.query), {
      method,
      headers,
      body,
      signal: options.signal
    })
  } catch (error) {
    if (isAbortError(error) || options.signal?.aborted) throw new StreamAbortedError()
    throw new ApiError(error instanceof Error ? error.message : 'Network request failed', {
      code: 'network_error'
    })
  }

  if (!response.ok) {
    const error = ApiError.fromBody(response.status, response.statusText, await readText(response))
    noteResponseStatus(response.status, error.code)
    throw error
  }

  return (await readJson<T>(response)) as T
}

/** Read a successful response's body as JSON; `undefined` when empty/204. */
async function readJson<T>(response: Response): Promise<T | undefined> {
  if (response.status === 204 || response.status === 205) return undefined
  const text = await readText(response)
  if (text === null || text.trim() === '') return undefined
  try {
    return JSON.parse(text) as T
  } catch {
    throw new ApiError('Response body was not valid JSON', {
      code: 'invalid_response',
      status: response.status,
      body: text
    })
  }
}

async function readText(response: Response): Promise<string | null> {
  try {
    return await response.text()
  } catch {
    return null
  }
}

export const http = {
  get: <T>(path: string, options: Omit<RequestOptions, 'body'> = {}): Promise<T> =>
    request<T>('GET', path, options),
  post: <T>(path: string, body?: unknown, options: Omit<RequestOptions, 'body'> = {}): Promise<T> =>
    request<T>('POST', path, { ...options, body }),
  put: <T>(path: string, body?: unknown, options: Omit<RequestOptions, 'body'> = {}): Promise<T> =>
    request<T>('PUT', path, { ...options, body }),
  patch: <T>(path: string, body?: unknown, options: Omit<RequestOptions, 'body'> = {}): Promise<T> =>
    request<T>('PATCH', path, { ...options, body }),
  delete: <T = void>(path: string, options: RequestOptions = {}): Promise<T> =>
    request<T>('DELETE', path, options)
}
