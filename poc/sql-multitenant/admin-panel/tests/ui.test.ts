import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AdminApiClient } from '../src/api'
import { AdminPanel } from '../src/ui'
import type { ProjectView } from '../src/types'
import { apiError, fakeFetch, json, project, readyProject, sessionView, type RecordedRequest } from './helpers'

const BASE = 'http://127.0.0.1:18040'
const base = (id: string, name: string): ProjectView => readyProject({ id, name, api_url: `http://${id}.localhost:18000` })

/** A small in-memory Admin API: enough behaviour to drive the panel end to end. */
function fakeServer() {
  const state = {
    signedIn: false,
    ttlMs: 8 * 60 * 60 * 1000,
    projects: [base('poc-a', 'Project A'), base('poc-b', 'Project B')] as ProjectView[],
    down: false,
    catalogDown: false,
    createAttempts: 0,
    gate: null as Promise<void> | null,
    createCalls: [] as Array<{ id: string; name: string }>,
    logoutDown: false,
  }
  const responder = async (request: RecordedRequest): Promise<Response> => {
    if (state.down) throw new TypeError('Failed to fetch')
    const path = new URL(request.url).pathname
    if (path === '/admin/v1/auth/login') {
      const body = request.body as { username: string; password: string }
      if (body.username !== 'admin' || body.password !== 'correct horse battery') return apiError(401, 'invalid_credentials')
      state.signedIn = true
      return json(200, sessionView({}, state.ttlMs))
    }
    if (path === '/admin/v1/auth/logout') {
      if (state.logoutDown) throw new TypeError('Failed to fetch')
      state.signedIn = false
      return new Response(null, { status: 204 })
    }
    if (!state.signedIn) return apiError(401, 'unauthorized')
    if (path === '/admin/v1/auth/me') return json(200, sessionView({}, state.ttlMs))
    if (path === '/admin/v1/projects' && request.method === 'GET') return json(200, { projects: state.projects })
    if (path === '/admin/v1/projects' && request.method === 'POST') {
      const input = request.body as { id: string; name: string }
      state.createAttempts += 1
      if (state.gate) await state.gate
      if (state.catalogDown) return apiError(503, 'catalog_unavailable')
      state.createCalls.push(input)
      const existing = state.projects.find((p) => p.id === input.id)
      if (existing && existing.name !== input.name) return apiError(409, 'project_name_conflict')
      if (existing?.state === 'ready') return json(200, existing)
      if (existing) {
        existing.state = 'queued'
        existing.error = null
        return json(202, existing)
      }
      const created = project({ id: input.id, name: input.name, state: 'queued', progress: { completed_steps: [], total_steps: 8 } })
      state.projects.push(created)
      return json(202, created)
    }
    return apiError(404, 'project_not_found')
  }
  return { state, responder }
}

let root: HTMLElement
const copied: string[] = []

async function settle() {
  for (let i = 0; i < 6; i += 1) await vi.advanceTimersByTimeAsync(0)
}

async function boot(
  server = fakeServer(),
  options: { hostname?: string; checkProjectApi?: (p: ProjectView) => Promise<string> } = {},
) {
  const fake = fakeFetch(server.responder)
  const api = new AdminApiClient({ baseUrl: BASE, fetchImpl: fake.impl })
  const panel = new AdminPanel({
    api,
    config: { apiUrl: BASE, pollIntervalMs: 1000, expiryWarningMs: 5 * 60 * 1000 },
    root,
    location: {
      origin: `http://${options.hostname ?? '127.0.0.1'}:5173`,
      hostname: options.hostname ?? '127.0.0.1',
      port: '5173',
    },
    copy: async (text) => {
      copied.push(text)
      return true
    },
    checkProjectApi: options.checkProjectApi ?? (async () => 'The project API answered (HTTP 200).'),
  })
  const started = panel.start()
  await settle()
  await started
  return { server, requests: fake.requests, panel }
}

function type(selector: string, value: string) {
  const input = root.querySelector<HTMLInputElement>(selector)!
  input.value = value
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

async function submit(selector: string) {
  root.querySelector<HTMLFormElement>(selector)!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  await settle()
}

async function signIn(server = fakeServer()) {
  const ctx = await boot(server)
  type('#login-username', 'admin')
  type('#login-password', 'correct horse battery')
  await submit('form.login')
  return ctx
}

const text = () => root.textContent ?? ''
const card = (id: string) => root.querySelector<HTMLElement>(`article[data-id="${id}"]`)
const buttonNamed = (scope: ParentNode, label: string) =>
  [...scope.querySelectorAll('button')].find((b) => b.textContent === label) as HTMLButtonElement | undefined

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
  vi.setSystemTime(new Date('2026-12-21T10:00:00Z'))
  document.body.innerHTML = ''
  root = document.createElement('div')
  document.body.append(root)
  copied.length = 0
  localStorage.clear()
  sessionStorage.clear()
})
afterEach(() => vi.useRealTimers())

describe('sign-in and sessions', () => {
  it('shows the sign-in form first and explains that application users cannot sign in', async () => {
    await boot()
    expect(root.querySelector('form.login')).toBeTruthy()
    expect(text()).toContain('Users of the projects (Supabase Auth accounts) cannot sign in here')
  })

  it('shows a clear message for wrong credentials and clears the password field', async () => {
    await boot()
    type('#login-username', 'admin')
    type('#login-password', 'wrong password')
    await submit('form.login')

    expect(root.querySelector('.form-error')?.textContent).toBe('Username or password is incorrect.')
    expect(root.querySelector<HTMLInputElement>('#login-password')!.value).toBe('')
    expect(root.querySelector('form.login')).toBeTruthy()
  })

  it('asks for both fields without calling the API', async () => {
    const { requests } = await boot()
    const before = requests.length
    await submit('form.login')
    expect(root.querySelector('.form-error')?.textContent).toMatch(/Enter the administrator username and password/)
    expect(requests.length).toBe(before)
  })

  it('signs in, shows the projects, and keeps no secret in the page or in browser storage', async () => {
    await signIn()

    expect(text()).toContain('Signed in as admin')
    expect(card('poc-a')).toBeTruthy()
    expect(card('poc-b')).toBeTruthy()
    expect(localStorage.length).toBe(0)
    expect(sessionStorage.length).toBe(0)
    expect(document.documentElement.innerHTML).not.toContain('correct horse battery')
    expect(document.documentElement.innerHTML).not.toContain('csrf-token-1')
  })

  it('recovers the session after a reload without asking for the password again', async () => {
    const server = fakeServer()
    server.state.signedIn = true // the browser still holds the session cookie
    await boot(server)
    expect(root.querySelector('form.login')).toBeNull()
    expect(text()).toContain('Signed in as admin')
    expect(card('poc-a')).toBeTruthy()
  })

  it('shows the time left and warns five minutes before the session ends', async () => {
    const server = fakeServer()
    server.state.ttlMs = 6 * 60 * 1000
    await signIn(server)
    expect(root.querySelector('[data-banner="session-expiring"]')).toBeNull()

    await vi.advanceTimersByTimeAsync(61 * 1000)
    const warning = root.querySelector('[data-banner="session-expiring"]')
    expect(warning?.textContent).toMatch(/expires in 4 min/)
    expect(warning?.textContent).toMatch(/sign in again/)
  })

  it('returns to sign-in with an "expired" explanation when the session runs out', async () => {
    const server = fakeServer()
    server.state.ttlMs = 2 * 60 * 1000
    await signIn(server)

    await vi.advanceTimersByTimeAsync(2 * 60 * 1000 + 100)

    expect(root.querySelector('form.login')).toBeTruthy()
    expect(text()).toMatch(/administrator session expired/)
    expect(text()).toMatch(/8 hours/)
  })

  it('explains a revoked session (API restarted) when a request is answered 401', async () => {
    const server = fakeServer()
    await signIn(server)

    server.state.signedIn = false // the API restarted and forgot every session
    await buttonNamed(root, 'Refresh')!.click()
    await settle()

    expect(root.querySelector('form.login')).toBeTruthy()
    expect(text()).toMatch(/no longer recognizes your session/)
    expect(text()).toMatch(/restarted/)
  })

  it('signs out, and still signs out locally when the API cannot be reached', async () => {
    const server = fakeServer()
    await signIn(server)
    await buttonNamed(root, 'Sign out')!.click()
    await settle()
    expect(root.querySelector('form.login')).toBeTruthy()
    expect(text()).toContain('You signed out.')

    const second = fakeServer()
    document.body.innerHTML = ''
    root = document.createElement('div')
    document.body.append(root)
    await signIn(second)
    second.state.logoutDown = true
    await buttonNamed(root, 'Sign out')!.click()
    await settle()
    expect(root.querySelector('form.login')).toBeTruthy()
    expect(text()).toMatch(/could not confirm the sign-out/)
  })

  it('warns when the panel is opened at a different host than the API (the cookie would not be sent)', async () => {
    await boot(fakeServer(), { hostname: 'localhost' })
    expect(text()).toMatch(/Open the panel at http:\/\/127\.0\.0\.1:5173/)
  })

  it('explains when the API cannot be reached', async () => {
    const server = fakeServer()
    server.state.down = true
    await boot(server)
    expect(text()).toMatch(/Cannot reach the Admin API/)
    expect(text()).toMatch(/ADMIN_API_ALLOWED_ORIGINS/)
  })
})

describe('creating projects', () => {
  it('validates the form and never calls the API with invalid data', async () => {
    const { server } = await signIn()
    type('#project-name', '')
    type('#project-id', 'Bad ID')
    await submit('form.create')

    expect(root.querySelector('#project-name-error')?.textContent).toMatch(/Enter a project name/)
    expect(root.querySelector('#project-id-error')?.textContent).toMatch(/lowercase letters/)
    expect(server.state.createCalls).toHaveLength(0)
  })

  it('suggests the identifier from the name until the administrator edits it', async () => {
    await signIn()
    type('#project-name', 'My New Project')
    expect(root.querySelector<HTMLInputElement>('#project-id')!.value).toBe('my-new-project')
    type('#project-id', 'custom-id')
    type('#project-name', 'Something else')
    expect(root.querySelector<HTMLInputElement>('#project-id')!.value).toBe('custom-id')
  })

  it('creates a project, follows it through the steps, and shows its URL and key when ready', async () => {
    const { server } = await signIn()
    type('#project-name', 'Project E')
    type('#project-id', 'poc-e')
    await submit('form.create')

    expect(server.state.createCalls).toEqual([{ id: 'poc-e', name: 'Project E' }])
    expect(card('poc-e')?.getAttribute('data-state')).toBe('queued')
    expect(text()).toMatch(/"Project E" was queued/)
    expect(card('poc-e')?.querySelector('progress')).toBeTruthy()

    const stored = server.state.projects.find((p) => p.id === 'poc-e')!
    Object.assign(stored, { state: 'provisioning', progress: { completed_steps: ['dedicated-services', 'project-features', 'supavisor-registration'], total_steps: 8 } })
    await vi.advanceTimersByTimeAsync(1100)
    expect(card('poc-e')?.getAttribute('data-state')).toBe('provisioning')
    expect(card('poc-e')?.textContent).toMatch(/3 of 8 steps/)
    expect(card('poc-e')?.textContent).toMatch(/now: Storage registration/)
    expect(card('poc-e')?.querySelector('.anon-key-value')).toBeNull()

    Object.assign(stored, base('poc-e', 'Project E'))
    await vi.advanceTimersByTimeAsync(1100)
    expect(card('poc-e')?.getAttribute('data-state')).toBe('ready')
    expect(card('poc-e')?.querySelector('.api-url-value')?.textContent).toBe('http://poc-e.localhost:18000')
    expect(card('poc-e')?.querySelector('progress')).toBeNull()
  })

  it('stops polling once nothing is being created', async () => {
    const { server, requests } = await signIn()
    server.state.projects.push(project({ id: 'poc-e', name: 'Project E' }))
    await buttonNamed(root, 'Refresh')!.click()
    await settle()
    await vi.advanceTimersByTimeAsync(1100)
    Object.assign(server.state.projects.at(-1)!, base('poc-e', 'Project E'))
    await vi.advanceTimersByTimeAsync(1100)
    const listCalls = () => requests.filter((r) => r.method === 'GET' && r.url.endsWith('/admin/v1/projects')).length
    const after = listCalls()
    await vi.advanceTimersByTimeAsync(10_000)
    expect(listCalls()).toBe(after)
  })

  it('does not send a second request while the first one is in flight', async () => {
    const server = fakeServer()
    let release!: () => void
    server.state.gate = new Promise<void>((resolve) => {
      release = resolve
    })
    await signIn(server)
    type('#project-name', 'Project E')
    type('#project-id', 'poc-e')
    const form = root.querySelector<HTMLFormElement>('form.create')!
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    await settle()

    expect(server.state.createAttempts).toBe(1)
    expect(root.querySelector<HTMLButtonElement>('form.create button[type="submit"]')!.disabled).toBe(true)

    release()
    await settle()
    expect(server.state.createCalls).toHaveLength(1)
    expect(root.querySelector<HTMLButtonElement>('form.create button[type="submit"]')!.disabled).toBe(false)
  })

  it('repeating the same request does not duplicate the project', async () => {
    const { server } = await signIn()
    for (let i = 0; i < 2; i += 1) {
      type('#project-name', 'Project E')
      type('#project-id', 'poc-e')
      await submit('form.create')
    }
    expect(server.state.projects.filter((p) => p.id === 'poc-e')).toHaveLength(1)
    expect(root.querySelectorAll('article[data-id="poc-e"]')).toHaveLength(1)
  })

  it('says so when the same project already exists and is ready, and creates nothing new', async () => {
    const server = fakeServer()
    server.state.projects.push(base('poc-e', 'Project E'))
    await signIn(server)

    type('#project-name', 'Project E')
    type('#project-id', 'poc-e')
    await submit('form.create')

    expect(root.querySelector('#project-id-hint')?.textContent).toMatch(/already exists and is ready/)
    expect(text()).toMatch(/"Project E" already exists and is ready\./)
    expect(server.state.projects.filter((p) => p.id === 'poc-e')).toHaveLength(1)
  })

  it('refuses the reserved identifiers of the base projects before calling the API', async () => {
    const { server } = await signIn()
    type('#project-name', 'Project A')
    type('#project-id', 'poc-a')
    await submit('form.create')
    expect(root.querySelector('#project-id-error')?.textContent).toMatch(/reserved/)
    expect(server.state.createAttempts).toBe(0)
  })

  it('refuses an existing identifier with another name before calling the API', async () => {
    const server = fakeServer()
    server.state.projects.push(project({ id: 'poc-e', name: 'Original name', state: 'failed' }))
    await signIn(server)
    type('#project-name', 'Another name')
    type('#project-id', 'poc-e')
    await submit('form.create')
    expect(root.querySelector('#project-id-error')?.textContent).toMatch(/already exists with the name "Original name"/)
    expect(server.state.createAttempts).toBe(0)
  })

  it('shows a 409 from the API (a project created elsewhere meanwhile) next to the identifier', async () => {
    const server = fakeServer()
    await signIn(server)
    server.state.projects.push(project({ id: 'poc-z', name: 'Created from the CLI', state: 'provisioning' }))
    type('#project-name', 'My name')
    type('#project-id', 'poc-z')
    await submit('form.create')
    expect(root.querySelector('#project-id-error')?.textContent).toMatch(/already used with a different name/)
    expect(root.querySelector<HTMLInputElement>('#project-id')!.value).toBe('poc-z')
  })

  it('reports an unavailable catalog clearly and keeps what was typed', async () => {
    const server = fakeServer()
    await signIn(server)
    server.state.catalogDown = true
    type('#project-name', 'Project E')
    type('#project-id', 'poc-e')
    await submit('form.create')

    expect(root.querySelector('.notice-slot .banner.error')?.textContent).toMatch(/project catalog is unavailable/)
    expect(root.querySelector<HTMLInputElement>('#project-name')!.value).toBe('Project E')
    expect(root.querySelector<HTMLInputElement>('#project-id')!.value).toBe('poc-e')
    expect(card('poc-e')).toBeNull()
  })
})

describe('failed projects and retry', () => {
  it('shows the error and retries with the same ID and name', async () => {
    const server = fakeServer()
    server.state.projects.push(
      project({ id: 'poc-e', name: 'Project E', state: 'failed', error: 'Storage registration failed (simulated).' }),
    )
    await signIn(server)

    const failed = card('poc-e')!
    expect(failed.textContent).toContain('Storage registration failed (simulated).')
    await buttonNamed(failed, 'Retry creation')!.click()
    await settle()

    expect(server.state.createCalls).toEqual([{ id: 'poc-e', name: 'Project E' }])
    expect(card('poc-e')?.getAttribute('data-state')).toBe('queued')
    expect(text()).toMatch(/Retry requested for "Project E"/)
  })

  it('offers no retry for projects that are not failed', async () => {
    await signIn()
    expect(buttonNamed(card('poc-a')!, 'Retry creation')).toBeUndefined()
  })
})

describe('connection details', () => {
  it('shows the public URL and key, abbreviates the key, and copies the full values', async () => {
    const server = fakeServer()
    server.state.projects.push(base('poc-e', 'Project E'))
    await signIn(server)
    const ready = card('poc-e')!
    const fullKey = server.state.projects.find((p) => p.id === 'poc-e')!.anon_key!

    expect(ready.querySelector('.anon-key-value')?.textContent).toContain('…')
    expect(ready.querySelector('.anon-key-value')?.textContent).not.toBe(fullKey)

    await buttonNamed(ready, 'Copy API URL')!.click()
    await settle()
    await buttonNamed(card('poc-e')!, 'Copy anon key')!.click()
    await settle()
    expect(copied).toEqual(['http://poc-e.localhost:18000', fullKey])
    expect(text()).toMatch(/anon key copied/)

    await buttonNamed(card('poc-e')!, 'Show key')!.click()
    expect(card('poc-e')?.querySelector('.anon-key-value')?.textContent).toBe(fullKey)
  })

  it('tells the administrator how to use the project from the test app', async () => {
    await signIn()
    const howTo = card('poc-a')!.querySelector('.howto')!
    expect(howTo.textContent).toContain('npm run config && npm run test-users')
    await buttonNamed(howTo as HTMLElement, 'Copy command')!.click()
    await settle()
    expect(copied).toContain('npm run config && npm run test-users')
  })

  it('checks that the project API answers', async () => {
    await signIn()
    await buttonNamed(card('poc-a')!, 'Check project API')!.click()
    await settle()
    expect(card('poc-a')?.querySelector('.check-result')?.textContent).toBe('The project API answered (HTTP 200).')
  })

  it('only ever renders public values: no passwords, service keys, or secrets', async () => {
    await signIn()
    const html = root.innerHTML.toLowerCase()
    for (const forbidden of ['service_role', 'password_hash', 'jwt_secret', 'admin_password']) {
      expect(html).not.toContain(forbidden)
    }
  })
})

describe('resilience and safety', () => {
  it('shows a connection banner while the API is unreachable and recovers on its own', async () => {
    const server = fakeServer()
    server.state.projects.push(project({ id: 'poc-e', name: 'Project E' }))
    await signIn(server)

    server.state.down = true
    await vi.advanceTimersByTimeAsync(3000)
    expect(root.querySelector('[data-banner="connection"]')?.textContent).toMatch(/Cannot reach the Admin API/)

    server.state.down = false
    await vi.advanceTimersByTimeAsync(20_000)
    expect(root.querySelector('[data-banner="connection"]')).toBeNull()
  })

  it('renders project names and errors as text, never as markup', async () => {
    const server = fakeServer()
    server.state.projects.push(
      project({ id: 'poc-x', name: '<img src=x onerror=alert(1)>', state: 'failed', error: '<script>alert(2)</script>' }),
    )
    await signIn(server)
    expect(root.querySelector('img')).toBeNull()
    expect(root.querySelector('script')).toBeNull()
    expect(card('poc-x')?.textContent).toContain('<img src=x onerror=alert(1)>')
  })
})
