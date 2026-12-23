import { ApiError, SessionLostError, errorFromResponse, networkError } from './errors'
import type { CreateOutcome, CreateProjectInput, ProjectView, SessionView } from './types'

export interface AdminApiOptions {
  /** Base URL of the Admin API, e.g. http://127.0.0.1:18040 */
  baseUrl: string
  /** Defaults to the browser `fetch`. Tests inject a stand-in. */
  fetchImpl?: typeof fetch
}

export interface SessionData {
  username: string
  /** Milliseconds since the epoch. */
  expiresAt: number
}

const JSON_HEADERS = { 'Content-Type': 'application/json' }

function toSession(view: SessionView): SessionData {
  return { username: view.admin.username, expiresAt: Date.parse(view.expires_at) }
}

/**
 * Client of the Admin API (docs/admin-api.openapi.json).
 * Every request sends `credentials: 'include'`, so the browser attaches the HttpOnly session cookie.
 * Login sends `X-Admin-Login: 1`; logout and project creation send the CSRF token in `X-Admin-CSRF`.
 * The password is used for the login request and is not kept anywhere.
 */
export class AdminApiClient {
  private readonly baseUrl: string
  private readonly fetchImpl: typeof fetch
  private csrfToken: string | null = null

  constructor(options: AdminApiOptions) {
    this.baseUrl = options.baseUrl.replace(/\/+$/, '')
    this.fetchImpl = options.fetchImpl ?? ((...args) => fetch(...args))
  }

  get apiUrl(): string {
    return this.baseUrl
  }

  /** True while the client holds a CSRF token (that is, after a login or a restored session). */
  get hasSession(): boolean {
    return this.csrfToken !== null
  }

  forgetSession(): void {
    this.csrfToken = null
  }

  private async send(path: string, init: RequestInit): Promise<Response> {
    try {
      return await this.fetchImpl(`${this.baseUrl}${path}`, { ...init, credentials: 'include' })
    } catch {
      // fetch rejects (TypeError) when the API is down or the browser blocks the request (CORS).
      throw networkError(this.baseUrl)
    }
  }

  private async readJson(response: Response): Promise<unknown> {
    const text = await response.text()
    if (!text) return null
    try {
      return JSON.parse(text)
    } catch {
      return null
    }
  }

  private async fail(response: Response, context: { login?: boolean } = {}): Promise<never> {
    throw errorFromResponse(response.status, await this.readJson(response), context)
  }

  async login(username: string, password: string): Promise<SessionData> {
    const response = await this.send('/admin/v1/auth/login', {
      method: 'POST',
      headers: { ...JSON_HEADERS, 'X-Admin-Login': '1' },
      body: JSON.stringify({ username, password }),
    })
    if (!response.ok) return this.fail(response, { login: true })
    const view = (await this.readJson(response)) as SessionView
    this.csrfToken = view.csrf_token
    return toSession(view)
  }

  /** Recovers the session after a page reload. Returns null when there is no valid session. */
  async restoreSession(): Promise<SessionData | null> {
    const response = await this.send('/admin/v1/auth/me', { method: 'GET' })
    if (response.status === 401) {
      this.csrfToken = null
      return null
    }
    if (!response.ok) return this.fail(response)
    const view = (await this.readJson(response)) as SessionView
    this.csrfToken = view.csrf_token
    return toSession(view)
  }

  async logout(): Promise<void> {
    try {
      if (!this.csrfToken) return
      const response = await this.send('/admin/v1/auth/logout', {
        method: 'POST',
        headers: { 'X-Admin-CSRF': this.csrfToken },
      })
      // 401 means the session was already gone
      if (!response.ok && response.status !== 401) await this.fail(response)
    } finally {
      this.csrfToken = null
    }
  }

  async listProjects(): Promise<ProjectView[]> {
    const response = await this.send('/admin/v1/projects', { method: 'GET' })
    if (!response.ok) return this.fail(response)
    return ((await this.readJson(response)) as { projects: ProjectView[] }).projects
  }

  async getProject(id: string): Promise<ProjectView> {
    const response = await this.send(`/admin/v1/projects/${encodeURIComponent(id)}`, { method: 'GET' })
    if (!response.ok) return this.fail(response)
    return (await this.readJson(response)) as ProjectView
  }

  /**
   * Queues a project, or resumes a failed one. The request is idempotent: repeating the same
   * `id` and `name` never creates a second project (202 while work remains, 200 once ready).
   */
  async createProject(input: CreateProjectInput): Promise<{ project: ProjectView; outcome: CreateOutcome }> {
    const attempt = async (): Promise<Response> => {
      if (!this.csrfToken) throw new SessionLostError()
      return this.send('/admin/v1/projects', {
        method: 'POST',
        headers: { ...JSON_HEADERS, 'X-Admin-CSRF': this.csrfToken },
        body: JSON.stringify({ id: input.id, name: input.name }),
      })
    }

    let response = await attempt()
    if (response.status === 403) {
      const body = await this.readJson(response)
      const error = errorFromResponse(403, body)
      // A stale CSRF token (the cookie was replaced by another sign-in) is fixed by reading it again.
      if (error.kind === 'csrf') {
        const session = await this.restoreSession()
        if (!session) throw new SessionLostError()
        response = await attempt()
      } else {
        throw error
      }
    }
    if (response.status !== 202 && response.status !== 200) return this.fail(response)
    return {
      project: (await this.readJson(response)) as ProjectView,
      outcome: response.status === 200 ? 'already-ready' : 'accepted',
    }
  }
}

export { ApiError }
