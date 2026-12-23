import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { AdminApiClient } from '../src/api'
import {
  API_PATHS,
  LOGIN_PASSWORD_MAX_LENGTH,
  LOGIN_USERNAME_MAX_LENGTH,
  PROJECT_ID_MAX_LENGTH,
  PROJECT_NAME_MAX_LENGTH,
  PROJECT_STATES,
  SESSION_COOKIE_NAME,
} from '../src/contract'
import { STEP_LABELS, stateLabel } from '../src/projects'
import { fakeFetch, json, project, sessionView } from './helpers'

const contract = JSON.parse(readFileSync(resolve(__dirname, '../../docs/admin-api.openapi.json'), 'utf8'))

type Operation = { parameters?: Array<{ name: string; in: string; required?: boolean }>; security?: unknown[] }

function operations(): Array<{ method: string; path: string; op: Operation }> {
  return Object.entries(contract.paths as Record<string, Record<string, Operation>>).flatMap(([path, item]) =>
    Object.entries(item).map(([method, op]) => ({ method: method.toUpperCase(), path, op })),
  )
}

describe('the panel follows docs/admin-api.openapi.json', () => {
  it('reads its limits and states from the contract', () => {
    expect(PROJECT_ID_MAX_LENGTH).toBe(48)
    expect(PROJECT_NAME_MAX_LENGTH).toBe(80)
    expect(LOGIN_USERNAME_MAX_LENGTH).toBe(80)
    expect(LOGIN_PASSWORD_MAX_LENGTH).toBe(1024)
    expect(SESSION_COOKIE_NAME).toBe('admin_session')
    expect(API_PATHS.sort()).toEqual(Object.keys(contract.paths).sort())
  })

  it('has a label for every project state of the contract', () => {
    for (const state of PROJECT_STATES) {
      expect(stateLabel(state as never)).toBeTruthy()
    }
  })

  it('knows as many provisioning steps as the contract example reports', () => {
    expect(Object.keys(STEP_LABELS)).toHaveLength(8)
  })

  it('calls every operation of the contract and sends every required header', async () => {
    const used: string[] = []
    const { impl, requests } = fakeFetch((request) => {
      const path = new URL(request.url).pathname
      used.push(`${request.method} ${path}`)
      if (path.endsWith('/auth/logout')) return new Response(null, { status: 204 })
      if (path.endsWith('/auth/login') || path.endsWith('/auth/me')) return json(200, sessionView())
      if (request.method === 'POST') return json(202, project())
      if (path === '/admin/v1/projects') return json(200, { projects: [] })
      return json(200, project())
    })
    const client = new AdminApiClient({ baseUrl: 'http://127.0.0.1:18040', fetchImpl: impl })

    await client.login('admin', 'x')
    await client.restoreSession()
    await client.listProjects()
    await client.getProject('poc-e')
    await client.createProject({ id: 'poc-e', name: 'Project E' })
    await client.logout()

    for (const { method, path, op } of operations()) {
      const pattern = new RegExp(`^${method} ${path.replace('{id}', '[^/]+')}$`)
      expect(used.some((entry) => pattern.test(entry)), `${method} ${path} is never called`).toBe(true)

      const required = (op.parameters ?? []).filter((p) => p.in === 'header' && p.required).map((p) => p.name.toLowerCase())
      const matching = requests.filter((r) => pattern.test(`${r.method} ${new URL(r.url).pathname}`))
      for (const header of required) {
        for (const request of matching) {
          expect(request.headers[header], `${method} ${path} must send ${header}`).toBeTruthy()
        }
      }
      // Operations behind the session cookie are called with credentials: 'include'.
      for (const request of matching) expect(request.credentials).toBe('include')
    }
  })

  it('never sends a field the contract does not allow in a project request', async () => {
    const { impl, requests } = fakeFetch(() => json(202, project()))
    const client = new AdminApiClient({ baseUrl: 'http://127.0.0.1:18040', fetchImpl: impl })
    ;(client as unknown as { csrfToken: string }).csrfToken = 'x'
    await client.createProject({ id: 'poc-e', name: 'Project E' })
    const allowed = Object.keys(contract.components.schemas.CreateProjectInput.properties)
    expect(Object.keys(requests[0].body as object).sort()).toEqual(allowed.sort())
    expect(contract.components.schemas.CreateProjectInput.additionalProperties).toBe(false)
  })
})
