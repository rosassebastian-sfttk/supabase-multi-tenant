import type { ProjectView, SessionView } from '../src/types'

export interface RecordedRequest {
  url: string
  method: string
  headers: Record<string, string>
  credentials: RequestCredentials | undefined
  body: unknown
}

export type Responder = (request: RecordedRequest) => Response | Promise<Response>

export function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(body === null ? null : JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', ...headers },
  })
}

export function apiError(status: number, code: string, message = 'The API refused the request for a documented reason.'): Response {
  return json(status, { error: { code, message } })
}

/** A fetch stand-in that records every request and answers with `responder`. */
export function fakeFetch(responder: Responder) {
  const requests: RecordedRequest[] = []
  const impl = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const headers: Record<string, string> = {}
    new Headers(init.headers).forEach((value, key) => {
      headers[key.toLowerCase()] = value
    })
    const request: RecordedRequest = {
      url: String(input),
      method: init.method ?? 'GET',
      headers,
      credentials: init.credentials,
      body: typeof init.body === 'string' ? JSON.parse(init.body) : undefined,
    }
    requests.push(request)
    return responder(request)
  }) as typeof fetch
  return { impl, requests }
}

export function sessionView(overrides: Partial<SessionView> = {}, ttlMs = 8 * 60 * 60 * 1000): SessionView {
  return {
    admin: { username: 'admin' },
    expires_at: new Date(Date.now() + ttlMs).toISOString(),
    csrf_token: 'csrf-token-1',
    ...overrides,
  }
}

export function project(overrides: Partial<ProjectView> = {}): ProjectView {
  return {
    id: 'poc-e',
    name: 'Project E',
    state: 'provisioning',
    progress: { completed_steps: ['dedicated-services', 'project-features'], total_steps: 8 },
    api_url: null,
    anon_key: null,
    error: null,
    ...overrides,
  }
}

export function readyProject(overrides: Partial<ProjectView> = {}): ProjectView {
  return project({
    state: 'ready',
    progress: {
      completed_steps: [
        'dedicated-services',
        'project-features',
        'supavisor-registration',
        'storage-registration',
        'storage-permissions',
        'realtime-registration',
        'gateway-publication',
        'functional-verification',
      ],
      total_steps: 8,
    },
    api_url: 'http://poc-e.localhost:18000',
    anon_key: 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.public-anon-payload.signature',
    ...overrides,
  })
}
