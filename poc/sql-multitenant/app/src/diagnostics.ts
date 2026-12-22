import type { ProjectConfig } from './types'

export interface EndpointResult {
  endpoint: string
  ok: boolean
  status?: number
  error?: string
  note?: string
}

const TIMEOUT_MS = 5000

/**
 * Sends a real browser request. When the request has non-simple headers the browser sends the
 * CORS preflight itself, so a response (any status) proves the preflight passed. A thrown
 * TypeError means the preflight was refused or the project is unreachable.
 */
async function send(
  url: string,
  init: RequestInit = {}
): Promise<{ status: number } | { error: string }> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS)
  try {
    const response = await fetch(url, { ...init, signal: controller.signal })
    await response.body?.cancel()
    return { status: response.status }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    return { error: `${message} (blocked by CORS, or the project is unreachable)` }
  } finally {
    clearTimeout(timer)
  }
}

function result(
  endpoint: string,
  outcome: { status: number } | { error: string },
  accept: (status: number) => boolean,
  note?: string
): EndpointResult {
  if ('error' in outcome) return { endpoint, ok: false, error: outcome.error }
  const ok = accept(outcome.status)
  return { endpoint, ok, status: outcome.status, note: ok ? undefined : note }
}

export async function testProjectConnection(project: ProjectConfig): Promise<EndpointResult[]> {
  const jsonHeaders = { apikey: project.anonKey, 'content-type': 'application/json' }
  const probePath = 'diagnostics-probe.txt'

  const [auth, restRead, restWrite, storageHeaders, publicLink] = await Promise.all([
    // 400 = GoTrue answered the invalid credentials, so Auth is reachable and CORS allowed it.
    send(`${project.url}/auth/v1/token?grant_type=password`, {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({ email: 'probe@example.test', password: 'probe' }),
    }),
    send(`${project.url}/rest/v1/tenant_probe?select=project_id&limit=1`, {
      headers: { apikey: project.anonKey },
    }),
    // Same headers the SDK sends on an insert. The empty body can never create a row.
    send(`${project.url}/rest/v1/tenant_owned_records`, {
      method: 'POST',
      headers: { ...jsonHeaders, prefer: 'return=representation', 'content-profile': 'public' },
      body: '{}',
    }),
    // Storage upload headers (x-upsert, cache-control). A GET with them triggers the same preflight.
    send(`${project.url}/storage/v1/object/${project.bucket}/${probePath}`, {
      headers: {
        apikey: project.anonKey,
        authorization: `Bearer ${project.anonKey}`,
        'x-upsert': 'false',
        'cache-control': 'no-cache',
        'x-client-info': 'local-test-app',
      },
    }),
    // A public link must open with no key at all: Storage answers (400/404 for a missing or private
    // object). A 401 or 403 would mean the gateway asks for an API key on public links.
    send(`${project.url}/storage/v1/object/public/${project.bucket}/${probePath}`),
  ])

  return [
    result(
      'Auth (token endpoint, CORS)',
      auth,
      (s) => s === 400 || s === 401,
      'Auth did not return the expected invalid-credentials response.'
    ),
    result('REST read (CORS, apikey)', restRead, (s) => s >= 200 && s < 300),
    result(
      'REST write headers (CORS preflight for POST)',
      restWrite,
      (s) => [400, 401, 403].includes(s),
      'Expected a client-side rejection after the browser CORS preflight.'
    ),
    result(
      'Storage upload headers (CORS: x-upsert, cache-control)',
      storageHeaders,
      (s) => [400, 401, 403, 404].includes(s),
      'Expected a client-side response after the browser CORS preflight.'
    ),
    result(
      'Public Storage link needs no key',
      publicLink,
      (s) => [200, 400, 404].includes(s),
      'HTTP 401/403: the gateway is asking for an API key on public links.'
    ),
  ]
}
