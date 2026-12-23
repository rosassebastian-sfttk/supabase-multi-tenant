/**
 * Contract tests: the panel's API client against the REAL Admin API (scripts/admin_api.py).
 * Only provisioning is simulated (see support/contract_server.py), so these run in seconds
 * without Docker. They need the API's Python dependencies (requirements-admin.lock); when they
 * are missing the suite is skipped with a message.
 */
import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterAll, beforeAll, describe, expect, it } from 'vitest'
import { AdminApiClient } from '../src/api'
import { ApiError, SessionLostError } from '../src/errors'
import type { ProjectView } from '../src/types'
import { browserFetch } from './support/browser-fetch'
import { findPython, startAdminApi, type RunningApi } from './support/server'

const ORIGIN = 'http://127.0.0.1:5173'
const USER = 'admin'
const PASSWORD = 'contract-test-password'
const python = findPython()

if (!python) {
  console.warn(
    '[contract tests] skipped: no Python with the Admin API dependencies. ' +
      'Run: python3 -m venv .venv-admin && .venv-admin/bin/python -m pip install -r requirements-admin.lock ' +
      '(or set ADMIN_PANEL_PYTHON).',
  )
}

const suite = python ? describe : describe.skip
const unique = (prefix: string) => `${prefix}-${Date.now().toString(36)}${Math.floor(Math.random() * 1000)}`

async function waitFor(client: AdminApiClient, id: string, until: (p: ProjectView) => boolean, timeoutMs = 20_000) {
  const history: ProjectView[] = []
  const deadline = Date.now() + timeoutMs
  for (;;) {
    const current = await client.getProject(id)
    history.push(current)
    if (until(current)) return { project: current, history }
    if (Date.now() > deadline) throw new Error(`Timed out waiting for ${id}; last state ${current.state}`)
    await new Promise((r) => setTimeout(r, 120))
  }
}

function newBrowser(api: RunningApi, origin = ORIGIN) {
  const browser = browserFetch(origin)
  const client = new AdminApiClient({ baseUrl: api.url, fetchImpl: browser.fetch })
  return { browser, client }
}

suite('Admin API contract (real API, simulated provisioning)', () => {
  let api: RunningApi

  beforeAll(async () => {
    api = await startAdminApi({ python: python! })
  }, 40_000)
  afterAll(async () => {
    await api?.stop()
  })

  describe('sign-in, cookies, and sessions', () => {
    it('rejects wrong credentials with a clear sign-in error', async () => {
      const { client } = newBrowser(api)
      const error = await client.login(USER, 'not the password').catch((e) => e)
      expect(error).toBeInstanceOf(ApiError)
      expect(error.kind).toBe('invalid-credentials')
      expect(error.message).toBe('Username or password is incorrect.')
    })

    it('signs in with an HttpOnly, SameSite=Strict session cookie scoped to /admin/v1', async () => {
      const { client, browser } = newBrowser(api)
      const session = await client.login(USER, PASSWORD)

      expect(session.username).toBe(USER)
      expect(session.expiresAt).toBeGreaterThan(Date.now() + 7 * 60 * 60 * 1000)
      const cookie = browser.setCookies.find((c) => c.startsWith('admin_session='))!
      expect(cookie).toBeTruthy()
      expect(cookie).toMatch(/HttpOnly/i)
      expect(cookie).toMatch(/SameSite=strict/i)
      expect(cookie).toMatch(/Path=\/admin\/v1/i)
      // The CSRF token is not in the cookie: it only travels in the JSON body and the X-Admin-CSRF header.
      expect(cookie).not.toContain('csrf')
    })

    it('recovers the session after a "page reload" (same cookie, new client) and can use it', async () => {
      const first = newBrowser(api)
      await first.client.login(USER, PASSWORD)

      const reloaded = new AdminApiClient({
        baseUrl: api.url,
        fetchImpl: browserFetch(ORIGIN, first.browser.cookies).fetch,
      })
      const session = await reloaded.restoreSession()
      expect(session?.username).toBe(USER)
      expect(await reloaded.listProjects()).toBeInstanceOf(Array)
    })

    it('has no session without a cookie', async () => {
      const { client } = newBrowser(api)
      expect(await client.restoreSession()).toBeNull()
      await expect(client.listProjects()).rejects.toBeInstanceOf(SessionLostError)
    })

    it('logout revokes the session and the cookie is removed', async () => {
      const { client, browser } = newBrowser(api)
      await client.login(USER, PASSWORD)
      const stale = new Map(browser.cookies)

      await client.logout()

      expect(browser.cookies.has('admin_session')).toBe(false)
      const replay = new AdminApiClient({ baseUrl: api.url, fetchImpl: browserFetch(ORIGIN, stale).fetch })
      expect(await replay.restoreSession()).toBeNull() // the revoked token is useless
    })
  })

  describe('browser protections (CSRF, Origin, CORS)', () => {
    it('refuses a login without the X-Admin-Login header (422) or with a wrong value (403)', async () => {
      const { browser } = newBrowser(api)
      const attempt = (headers: Record<string, string>) =>
        browser.fetch(`${api.url}/admin/v1/auth/login`, {
          method: 'POST',
          credentials: 'include',
          headers: { 'Content-Type': 'application/json', ...headers },
          body: JSON.stringify({ username: USER, password: PASSWORD }),
        })

      expect((await attempt({})).status).toBe(422) // the contract requires the header
      const wrong = await attempt({ 'X-Admin-Login': '0' })
      expect(wrong.status).toBe(403)
      expect((await wrong.json()).error.code).toBe('csrf_failed')
      expect(browser.cookies.has('admin_session')).toBe(false)
    })

    it('refuses a login from an origin that is not allowed', async () => {
      const { client } = newBrowser(api, 'http://localhost:5173')
      const error = await client.login(USER, PASSWORD).catch((e) => e)
      expect(error.kind).toBe('origin')
      expect(error.message).toContain('127.0.0.1:5173')
    })

    it('refuses creating a project without the CSRF token (422) and with a wrong one (403)', async () => {
      const { client, browser } = newBrowser(api)
      await client.login(USER, PASSWORD)
      const attempt = (headers: Record<string, string>) =>
        browser.fetch(`${api.url}/admin/v1/projects`, {
          method: 'POST',
          credentials: 'include',
          headers: { 'Content-Type': 'application/json', ...headers },
          body: JSON.stringify({ id: unique('csrf'), name: 'No CSRF' }),
        })

      expect((await attempt({})).status).toBe(422) // the contract requires the header
      const wrong = await attempt({ 'X-Admin-CSRF': 'wrong-token' })
      expect(wrong.status).toBe(403)
      expect((await wrong.json()).error.code).toBe('csrf_failed')
      // Nothing was created by the refused requests.
      expect((await client.listProjects()).some((p) => p.name === 'No CSRF')).toBe(false)
    })

    it('answers the CORS preflight for the panel origin, with credentials, and not for other origins', async () => {
      const allowed = await fetch(`${api.url}/admin/v1/projects`, {
        method: 'OPTIONS',
        headers: {
          Origin: ORIGIN,
          'Access-Control-Request-Method': 'POST',
          'Access-Control-Request-Headers': 'content-type,x-admin-csrf',
        },
      })
      expect(allowed.status).toBe(200)
      expect(allowed.headers.get('access-control-allow-origin')).toBe(ORIGIN)
      expect(allowed.headers.get('access-control-allow-credentials')).toBe('true')
      expect(allowed.headers.get('access-control-allow-headers')?.toLowerCase()).toContain('x-admin-csrf')

      const login = await fetch(`${api.url}/admin/v1/auth/login`, {
        method: 'OPTIONS',
        headers: {
          Origin: ORIGIN,
          'Access-Control-Request-Method': 'POST',
          'Access-Control-Request-Headers': 'content-type,x-admin-login',
        },
      })
      expect(login.headers.get('access-control-allow-headers')?.toLowerCase()).toContain('x-admin-login')

      for (const other of ['http://localhost:5173', 'http://evil.example']) {
        const blocked = await fetch(`${api.url}/admin/v1/projects`, {
          method: 'OPTIONS',
          headers: { Origin: other, 'Access-Control-Request-Method': 'POST' },
        })
        expect(blocked.headers.get('access-control-allow-origin')).toBeNull()
      }
    })
  })

  describe('application users cannot enter the administration', () => {
    it('does not accept the credentials of a project user (Supabase Auth account)', async () => {
      const { client } = newBrowser(api)
      for (const [email, password] of [
        ['editor-poc-a@example.test', 'Password123!'],
        ['viewer-poc-b@example.test', 'Password123!'],
      ]) {
        const error = await client.login(email, password).catch((e) => e)
        expect(error.kind).toBe('invalid-credentials')
      }
    })

    it('does not accept a project JWT, as a bearer token or as the session cookie', async () => {
      // A token shaped like the ones project Auth issues (HS256, role claim).
      const projectJwt =
        'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.' +
        Buffer.from(JSON.stringify({ role: 'editor', sub: 'user-1', exp: 4102444800 })).toString('base64url') +
        '.signature'

      const bearer = await fetch(`${api.url}/admin/v1/projects`, {
        headers: { Origin: ORIGIN, Authorization: `Bearer ${projectJwt}` },
      })
      expect(bearer.status).toBe(401)

      const cookie = await fetch(`${api.url}/admin/v1/projects`, {
        headers: { Origin: ORIGIN, Cookie: `admin_session=${projectJwt}` },
      })
      expect(cookie.status).toBe(401)

      const create = await fetch(`${api.url}/admin/v1/projects`, {
        method: 'POST',
        headers: { Origin: ORIGIN, Authorization: `Bearer ${projectJwt}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: unique('nope'), name: 'Not allowed' }),
      })
      expect(create.status).toBe(401)
    })
  })

  describe('projects', () => {
    it('lists the base projects ready, with only public connection details', async () => {
      const { client } = newBrowser(api)
      await client.login(USER, PASSWORD)
      const projects = await client.listProjects()

      const a = projects.find((p) => p.id === 'poc-a')!
      const b = projects.find((p) => p.id === 'poc-b')!
      expect(a.state).toBe('ready')
      expect(b.state).toBe('ready')
      expect(a.api_url).toBe('http://poc-a.localhost:18000')
      expect(a.anon_key).toBe('public-anon-key-a')

      const raw = JSON.stringify(projects)
      for (const secret of [
        'private-shared-secret-value',
        'project-a-database-password',
        'project-b-service-role-secret',
      ]) {
        expect(raw).not.toContain(secret)
      }
    })

    it('creates a project, reports progress step by step, and exposes URL and public key only when ready', async () => {
      const { client } = newBrowser(api)
      await client.login(USER, PASSWORD)
      const id = unique('panel-e')

      const created = await client.createProject({ id, name: 'Panel E' })
      expect(created.outcome).toBe('accepted')
      expect(['queued', 'provisioning']).toContain(created.project.state)
      expect(created.project.api_url).toBeNull()
      expect(created.project.anon_key).toBeNull()

      const { project, history } = await waitFor(client, id, (p) => p.state === 'ready' || p.state === 'failed')
      expect(project.state).toBe('ready')
      expect(project.progress.completed_steps).toHaveLength(8)
      expect(project.api_url).toBe(`http://${id}.localhost:18000`)

      const counts = history.map((p) => p.progress.completed_steps.length)
      expect(counts).toEqual([...counts].sort((x, y) => x - y))
      expect(new Set(history.map((p) => p.state)).size).toBeGreaterThan(1)
      expect(history.filter((p) => p.state !== 'ready').every((p) => p.anon_key === null)).toBe(true)

      const claims = JSON.parse(Buffer.from(project.anon_key!.split('.')[1], 'base64url').toString())
      expect(claims.role).toBe('anon')
      expect(JSON.stringify(project)).not.toContain('service_role')
    })

    it('repeating a request never creates a duplicate, before or after it is ready', async () => {
      const { client } = newBrowser(api)
      await client.login(USER, PASSWORD)
      const id = unique('panel-dup')

      const burst = await Promise.all(Array.from({ length: 5 }, () => client.createProject({ id, name: 'Duplicate check' })))
      expect(burst.every((r) => r.project.id === id)).toBe(true)
      expect((await client.listProjects()).filter((p) => p.id === id)).toHaveLength(1)

      await waitFor(client, id, (p) => p.state === 'ready')
      const again = await client.createProject({ id, name: 'Duplicate check' })
      expect(again.outcome).toBe('already-ready')
      expect(again.project.state).toBe('ready')
      expect((await client.listProjects()).filter((p) => p.id === id)).toHaveLength(1)
    })

    it('refuses an existing ID with a different name (409) and invalid input (422)', async () => {
      const { client } = newBrowser(api)
      await client.login(USER, PASSWORD)
      const id = unique('panel-conflict')
      await client.createProject({ id, name: 'Original' })

      const conflict = await client.createProject({ id, name: 'Different' }).catch((e) => e)
      expect(conflict.kind).toBe('conflict')

      const invalid = await client.createProject({ id: 'Not Valid', name: 'x' }).catch((e) => e)
      expect(invalid.kind).toBe('validation')

      const reserved = await client.createProject({ id: 'poc-a', name: 'Project A' }).catch((e) => e)
      expect(reserved.kind).toBe('validation')
    })

    it('shows a failed creation with its error and resumes it when the same request is sent again', async () => {
      const { client } = newBrowser(api)
      await client.login(USER, PASSWORD)
      const id = unique('fail-once')

      await client.createProject({ id, name: 'Fails once' })
      const failed = await waitFor(client, id, (p) => p.state === 'failed' || p.state === 'ready')
      expect(failed.project.state).toBe('failed')
      expect(failed.project.error).toBe('Storage registration failed (simulated).')
      expect(failed.project.progress.completed_steps).toHaveLength(3)
      expect(failed.project.api_url).toBeNull()

      const retried = await client.createProject({ id, name: 'Fails once' })
      expect(retried.outcome).toBe('accepted')
      const ready = await waitFor(client, id, (p) => p.state === 'ready')
      expect(ready.project.progress.completed_steps).toHaveLength(8)
      expect((await client.listProjects()).filter((p) => p.id === id)).toHaveLength(1)
    })

    it('answers 404 for an unknown project', async () => {
      const { client } = newBrowser(api)
      await client.login(USER, PASSWORD)
      const error = await client.getProject('does-not-exist').catch((e) => e)
      expect(error.kind).toBe('not-found')
    })
  })
})

suite('Admin API sessions over time', () => {
  it('expires the session and tells the client it is gone', async () => {
    const short = await startAdminApi({ python: python!, ttlSeconds: 2 })
    try {
      const { client } = newBrowser(short)
      const session = await client.login(USER, PASSWORD)
      expect(session.expiresAt - Date.now()).toBeLessThan(3000)
      await client.listProjects() // still valid

      await new Promise((r) => setTimeout(r, 2600))

      await expect(client.listProjects()).rejects.toBeInstanceOf(SessionLostError)
      expect(await client.restoreSession()).toBeNull()
    } finally {
      await short.stop()
    }
  }, 40_000)

  it('forgets every session when the API restarts, and keeps the projects', async () => {
    const stateDir = mkdtempSync(join(tmpdir(), 'admin-panel-restart-'))
    const first = await startAdminApi({ python: python!, stateDir })
    const { client, browser } = newBrowser(first)
    await client.login(USER, PASSWORD)
    const id = unique('panel-restart')
    await client.createProject({ id, name: 'Survives restarts' })
    await waitFor(client, id, (p) => p.state === 'ready')
    await first.stop()

    const second = await startAdminApi({ python: python!, stateDir, port: first.port })
    try {
      const sameBrowser = new AdminApiClient({ baseUrl: second.url, fetchImpl: browserFetch(ORIGIN, browser.cookies).fetch })
      await expect(sameBrowser.listProjects()).rejects.toBeInstanceOf(SessionLostError)

      const fresh = newBrowser(second)
      await fresh.client.login(USER, PASSWORD)
      expect((await fresh.client.listProjects()).some((p) => p.id === id && p.state === 'ready')).toBe(true)
    } finally {
      await second.stop()
    }
  }, 60_000)

  it('rate-limits repeated failed sign-ins with a clear message', async () => {
    const limited = await startAdminApi({ python: python! })
    try {
      const { client } = newBrowser(limited)
      let last: ApiError | undefined
      for (let attempt = 0; attempt < 7; attempt += 1) {
        last = (await client.login(USER, `wrong-${attempt}`).catch((e) => e)) as ApiError
      }
      expect(last?.kind).toBe('rate-limited')
      expect(last?.message).toMatch(/Wait about a minute/)
    } finally {
      await limited.stop()
    }
  }, 40_000)
})
