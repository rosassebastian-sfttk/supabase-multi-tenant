import { beforeEach, describe, expect, it } from 'vitest'
import { AdminApiClient } from '../src/api'
import { ApiError, SessionLostError } from '../src/errors'
import { apiError, fakeFetch, json, project, readyProject, sessionView } from './helpers'

const BASE = 'http://127.0.0.1:18040'

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
})

describe('login', () => {
  it('sends the login protection header, the credentials, and asks the browser to include cookies', async () => {
    const { impl, requests } = fakeFetch(() => json(200, sessionView()))
    const client = new AdminApiClient({ baseUrl: BASE, fetchImpl: impl })

    const session = await client.login('admin', 'a long password')

    expect(requests).toHaveLength(1)
    expect(requests[0].url).toBe(`${BASE}/admin/v1/auth/login`)
    expect(requests[0].method).toBe('POST')
    expect(requests[0].credentials).toBe('include')
    expect(requests[0].headers['x-admin-login']).toBe('1')
    expect(requests[0].headers['content-type']).toBe('application/json')
    expect(requests[0].body).toEqual({ username: 'admin', password: 'a long password' })
    expect(session.username).toBe('admin')
    expect(session.expiresAt).toBeGreaterThan(Date.now())
    expect(client.hasSession).toBe(true)
  })

  it('does not keep the password or the CSRF token in browser storage or on the client object', async () => {
    const { impl } = fakeFetch(() => json(200, sessionView({ csrf_token: 'secret-csrf-value' })))
    const client = new AdminApiClient({ baseUrl: BASE, fetchImpl: impl })

    await client.login('admin', 'super-secret-password')

    expect(localStorage.length).toBe(0)
    expect(sessionStorage.length).toBe(0)
    expect(document.cookie).toBe('')
    const dump = JSON.stringify(client)
    expect(dump).not.toContain('super-secret-password')
    expect(Object.keys(client)).not.toContain('password')
  })

  it('reports wrong credentials as a sign-in problem, not as an expired session', async () => {
    const { impl } = fakeFetch(() => apiError(401, 'invalid_credentials'))
    const client = new AdminApiClient({ baseUrl: BASE, fetchImpl: impl })

    const error = await client.login('admin', 'nope').catch((e) => e)

    expect(error).toBeInstanceOf(ApiError)
    expect(error).not.toBeInstanceOf(SessionLostError)
    expect(error.kind).toBe('invalid-credentials')
    expect(error.message).toBe('Username or password is incorrect.')
    expect(client.hasSession).toBe(false)
  })

  it('explains rate limiting and a refused origin', async () => {
    const limited = new AdminApiClient({ baseUrl: BASE, fetchImpl: fakeFetch(() => apiError(429, 'rate_limited')).impl })
    expect((await limited.login('a', 'b').catch((e) => e)).kind).toBe('rate-limited')

    const origin = new AdminApiClient({ baseUrl: BASE, fetchImpl: fakeFetch(() => apiError(403, 'origin_forbidden')).impl })
    const error = await origin.login('a', 'b').catch((e) => e)
    expect(error.kind).toBe('origin')
    expect(error.message).toContain('ADMIN_API_ALLOWED_ORIGINS')
  })

  it('turns a failed fetch (API down or blocked by CORS) into a clear network error', async () => {
    const { impl } = fakeFetch(() => {
      throw new TypeError('Failed to fetch')
    })
    const client = new AdminApiClient({ baseUrl: BASE, fetchImpl: impl })

    const error = await client.login('admin', 'x').catch((e) => e)

    expect(error.kind).toBe('network')
    expect(error.message).toContain(BASE)
    expect(error.message).toContain('ADMIN_API_ALLOWED_ORIGINS')
  })
})

describe('session recovery and logout', () => {
  it('recovers the session after a reload with GET /auth/me and takes the CSRF token from it', async () => {
    const { impl, requests } = fakeFetch(() => json(200, sessionView({ csrf_token: 'after-reload' })))
    const client = new AdminApiClient({ baseUrl: BASE, fetchImpl: impl })

    const session = await client.restoreSession()

    expect(session?.username).toBe('admin')
    expect(requests[0].url).toBe(`${BASE}/admin/v1/auth/me`)
    expect(requests[0].credentials).toBe('include')
    expect(client.hasSession).toBe(true)
  })

  it('returns null when there is no valid session', async () => {
    const { impl } = fakeFetch(() => apiError(401, 'unauthorized'))
    const client = new AdminApiClient({ baseUrl: BASE, fetchImpl: impl })

    expect(await client.restoreSession()).toBeNull()
    expect(client.hasSession).toBe(false)
  })

  it('sends the CSRF token on logout and forgets it even when the request fails', async () => {
    let fail = false
    const { impl, requests } = fakeFetch((request) => {
      if (request.url.endsWith('/login')) return json(200, sessionView({ csrf_token: 'csrf-A' }))
      if (fail) throw new TypeError('Failed to fetch')
      return new Response(null, { status: 204 })
    })
    const client = new AdminApiClient({ baseUrl: BASE, fetchImpl: impl })
    await client.login('admin', 'x')

    await client.logout()
    expect(requests.at(-1)?.headers['x-admin-csrf']).toBe('csrf-A')
    expect(requests.at(-1)?.credentials).toBe('include')
    expect(client.hasSession).toBe(false)

    await client.login('admin', 'x')
    fail = true
    await expect(client.logout()).rejects.toMatchObject({ kind: 'network' })
    expect(client.hasSession).toBe(false)
  })
})

describe('projects', () => {
  async function signedIn(responder: Parameters<typeof fakeFetch>[0]) {
    const fake = fakeFetch((request) => (request.url.endsWith('/auth/login') ? json(200, sessionView()) : responder(request)))
    const client = new AdminApiClient({ baseUrl: BASE, fetchImpl: fake.impl })
    await client.login('admin', 'x')
    return { client, requests: fake.requests }
  }

  it('lists projects with the cookie and without any CSRF header', async () => {
    const { client, requests } = await signedIn(() => json(200, { projects: [readyProject()] }))

    const projects = await client.listProjects()

    expect(projects).toHaveLength(1)
    const request = requests.at(-1)!
    expect(request.url).toBe(`${BASE}/admin/v1/projects`)
    expect(request.credentials).toBe('include')
    expect(request.headers['x-admin-csrf']).toBeUndefined()
  })

  it('creates a project with CSRF and exactly the fields the contract allows', async () => {
    const { client, requests } = await signedIn(() => json(202, project()))

    const result = await client.createProject({ id: 'poc-e', name: 'Project E' })

    expect(result.outcome).toBe('accepted')
    const request = requests.at(-1)!
    expect(request.method).toBe('POST')
    expect(request.headers['x-admin-csrf']).toBe('csrf-token-1')
    expect(request.credentials).toBe('include')
    expect(request.body).toEqual({ id: 'poc-e', name: 'Project E' })
  })

  it('tells a project that is already ready (200) apart from one being created (202)', async () => {
    const { client } = await signedIn(() => json(200, readyProject()))
    const result = await client.createProject({ id: 'poc-e', name: 'Project E' })
    expect(result.outcome).toBe('already-ready')
    expect(result.project.anon_key).toBeTruthy()
  })

  it('maps 409, 422 and 503 to messages an administrator can act on', async () => {
    for (const [status, code, kind] of [
      [409, 'project_name_conflict', 'conflict'],
      [422, 'invalid_project', 'validation'],
      [503, 'catalog_unavailable', 'catalog'],
    ] as const) {
      const { client } = await signedIn(() => apiError(status, code))
      const error = await client.createProject({ id: 'poc-e', name: 'Project E' }).catch((e) => e)
      expect(error.kind).toBe(kind)
      expect(error.message.length).toBeGreaterThan(20)
    }
  })

  it('treats 401 on a protected route as a lost session', async () => {
    const { client } = await signedIn(() => apiError(401, 'unauthorized'))
    await expect(client.listProjects()).rejects.toBeInstanceOf(SessionLostError)
  })

  it('refreshes a stale CSRF token once and repeats the (idempotent) creation', async () => {
    let creates = 0
    const { client, requests } = await signedIn((request) => {
      if (request.url.endsWith('/auth/me')) return json(200, sessionView({ csrf_token: 'fresh-token' }))
      creates += 1
      return creates === 1 ? apiError(403, 'csrf_failed') : json(202, project())
    })

    const result = await client.createProject({ id: 'poc-e', name: 'Project E' })

    expect(result.outcome).toBe('accepted')
    expect(creates).toBe(2)
    expect(requests.at(-1)?.headers['x-admin-csrf']).toBe('fresh-token')
  })

  it('does not retry forever when the CSRF check keeps failing', async () => {
    let creates = 0
    const { client } = await signedIn((request) => {
      if (request.url.endsWith('/auth/me')) return json(200, sessionView())
      creates += 1
      return apiError(403, 'csrf_failed')
    })

    const error = await client.createProject({ id: 'poc-e', name: 'Project E' }).catch((e) => e)

    expect(creates).toBe(2)
    expect(error.kind).toBe('csrf')
  })

  it('refuses to create without a session', async () => {
    const client = new AdminApiClient({ baseUrl: BASE, fetchImpl: fakeFetch(() => json(202, project())).impl })
    await expect(client.createProject({ id: 'poc-e', name: 'Project E' })).rejects.toBeInstanceOf(SessionLostError)
  })

  it('reads one project, encoding the id in the path', async () => {
    const { client, requests } = await signedIn(() => json(200, readyProject()))
    await client.getProject('poc-e')
    expect(requests.at(-1)?.url).toBe(`${BASE}/admin/v1/projects/poc-e`)
  })
})
