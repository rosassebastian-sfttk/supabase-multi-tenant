/**
 * The whole panel (UI + client) against the REAL Admin API, with real timers: an administrator
 * signs in, creates a project from the form, watches it reach "ready", reloads the page, retries
 * a failed creation, and signs out. Provisioning is simulated (see support/contract_server.py).
 */
import { afterAll, beforeAll, beforeEach, describe, expect, it } from 'vitest'
import { AdminApiClient } from '../src/api'
import { AdminPanel } from '../src/ui'
import { browserFetch } from './support/browser-fetch'
import { findPython, startAdminApi, type RunningApi } from './support/server'

const ORIGIN = 'http://127.0.0.1:5173'
const python = findPython()
const suite = python ? describe : describe.skip
const unique = (prefix: string) => `${prefix}-${Date.now().toString(36)}${Math.floor(Math.random() * 1000)}`

async function until(condition: () => boolean, label: string, timeoutMs = 20_000) {
  const deadline = Date.now() + timeoutMs
  while (!condition()) {
    if (Date.now() > deadline) throw new Error(`Timed out waiting for: ${label}`)
    await new Promise((r) => setTimeout(r, 40))
  }
}

suite('Admin panel against the real Admin API', () => {
  let api: RunningApi
  let root: HTMLElement
  const copied: string[] = []

  beforeAll(async () => {
    api = await startAdminApi({ python: python!, stepDelay: 0.12 })
  }, 40_000)
  afterAll(async () => {
    await api?.stop()
  })
  beforeEach(() => {
    document.body.innerHTML = ''
    root = document.createElement('div')
    document.body.append(root)
    copied.length = 0
  })

  const card = (id: string) => root.querySelector<HTMLElement>(`article[data-id="${id}"]`)
  const text = () => root.textContent ?? ''
  const buttonNamed = (scope: ParentNode, label: string) =>
    [...scope.querySelectorAll('button')].find((b) => b.textContent === label) as HTMLButtonElement | undefined

  function type(selector: string, value: string) {
    const input = root.querySelector<HTMLInputElement>(selector)!
    input.value = value
    input.dispatchEvent(new Event('input', { bubbles: true }))
  }
  const submit = (selector: string) =>
    root.querySelector<HTMLFormElement>(selector)!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))

  function makePanel(browser: ReturnType<typeof browserFetch>) {
    return new AdminPanel({
      api: new AdminApiClient({ baseUrl: api.url, fetchImpl: browser.fetch }),
      config: { apiUrl: api.url, pollIntervalMs: 200, expiryWarningMs: 5 * 60 * 1000 },
      root,
      location: { origin: ORIGIN, hostname: '127.0.0.1', port: '5173' },
      copy: async (value) => {
        copied.push(value)
        return true
      },
      checkProjectApi: async () => 'checked',
    })
  }

  async function signIn(browser: ReturnType<typeof browserFetch>) {
    void makePanel(browser).start()
    await until(() => root.querySelector('form.login') !== null, 'sign-in form')
    type('#login-username', 'admin')
    type('#login-password', 'contract-test-password')
    submit('form.login')
    await until(() => card('poc-a') !== null, 'dashboard with the base projects')
  }

  it('rejects a wrong password with a clear message, then signs in', async () => {
    const browser = browserFetch(ORIGIN)
    void makePanel(browser).start()
    await until(() => root.querySelector('form.login') !== null, 'sign-in form')
    type('#login-username', 'admin')
    type('#login-password', 'wrong password')
    submit('form.login')
    await until(() => (root.querySelector('.form-error')?.textContent ?? '') !== '', 'sign-in error')
    expect(root.querySelector('.form-error')?.textContent).toBe('Username or password is incorrect.')
    expect(root.querySelector<HTMLInputElement>('#login-password')!.value).toBe('')
  })

  it('creates a project from the form, follows it to ready, and shows its public URL and key', async () => {
    const browser = browserFetch(ORIGIN)
    await signIn(browser)
    const id = unique('ui-e')

    type('#project-name', 'Panel UI E')
    type('#project-id', id)
    submit('form.create')

    await until(() => card(id) !== null, 'the new project card')
    expect(['queued', 'provisioning']).toContain(card(id)!.getAttribute('data-state'))
    await until(() => card(id)?.getAttribute('data-state') === 'ready', 'project ready')

    const ready = card(id)!
    expect(ready.querySelector('.api-url-value')?.textContent).toBe(`http://${id}.localhost:18000`)
    expect(ready.querySelector('.anon-key-value')?.textContent).toContain('…')
    await buttonNamed(ready, 'Copy API URL')!.click()
    await until(() => copied.length === 1, 'copy API URL')
    expect(copied[0]).toBe(`http://${id}.localhost:18000`)

    // Repeating the same request neither fails nor duplicates the project.
    type('#project-name', 'Panel UI E')
    type('#project-id', id)
    submit('form.create')
    await until(() => /already exists and is ready/.test(text()), 'repeat message')
    expect(root.querySelectorAll(`article[data-id="${id}"]`)).toHaveLength(1)
  })

  it('keeps the session after a page reload', async () => {
    const browser = browserFetch(ORIGIN)
    await signIn(browser)

    document.body.innerHTML = ''
    root = document.createElement('div')
    document.body.append(root)
    void makePanel(browser).start()
    await until(() => card('poc-a') !== null, 'dashboard after reload')
    expect(root.querySelector('form.login')).toBeNull()
    expect(text()).toContain('Signed in as admin')
  })

  it('shows a failed creation with its error and lets the administrator retry it', async () => {
    const browser = browserFetch(ORIGIN)
    await signIn(browser)
    const id = unique('fail-once-ui')

    type('#project-name', 'Fails once')
    type('#project-id', id)
    submit('form.create')

    await until(() => card(id)?.getAttribute('data-state') === 'failed', 'failed state')
    expect(card(id)!.textContent).toContain('Storage registration failed (simulated).')
    expect(card(id)!.textContent).toMatch(/3 of 8 steps/)

    await buttonNamed(card(id)!, 'Retry creation')!.click()
    await until(() => card(id)?.getAttribute('data-state') === 'ready', 'ready after retry')
    expect(root.querySelectorAll(`article[data-id="${id}"]`)).toHaveLength(1)
  })

  it('signs out, shows the sign-in form, and the old session no longer works', async () => {
    const browser = browserFetch(ORIGIN)
    await signIn(browser)
    const staleCookies = new Map(browser.cookies)

    await buttonNamed(root, 'Sign out')!.click()
    await until(() => root.querySelector('form.login') !== null, 'sign-in form after sign-out')
    expect(text()).toContain('You signed out.')
    expect(browser.cookies.has('admin_session')).toBe(false)

    const replay = new AdminApiClient({ baseUrl: api.url, fetchImpl: browserFetch(ORIGIN, staleCookies).fetch })
    expect(await replay.restoreSession()).toBeNull()
  })

  it('explains that the API cannot be reached when it is down', async () => {
    const browser = browserFetch(ORIGIN)
    void new AdminPanel({
      api: new AdminApiClient({ baseUrl: 'http://127.0.0.1:1', fetchImpl: browser.fetch }),
      config: { apiUrl: 'http://127.0.0.1:1', pollIntervalMs: 200, expiryWarningMs: 300000 },
      root,
      location: { origin: ORIGIN, hostname: '127.0.0.1', port: '5173' },
    }).start()
    await until(() => /Cannot reach the Admin API/.test(text()), 'network error message')
    expect(text()).toContain('ADMIN_API_ALLOWED_ORIGINS')
  })
})
