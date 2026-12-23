import type { AdminApiClient } from './api'
import { copyText } from './clipboard'
import type { PanelConfig } from './config'
import { PROJECT_ID_MAX_LENGTH, PROJECT_NAME_MAX_LENGTH } from './contract'
import { button, h } from './dom'
import { ApiError, SessionLostError } from './errors'
import { Poller } from './poller'
import {
  abbreviateKey,
  currentStep,
  hasActiveProject,
  isActive,
  progressSummary,
  slugify,
  STEP_LABELS,
  stateLabel,
  stepLabel,
  validateNewProject,
} from './projects'
import { SessionManager, describeEnd, formatRemaining, type SessionEndReason, type SessionEvent } from './session'
import type { ProjectView } from './types'

export interface PanelDeps {
  api: AdminApiClient
  config: PanelConfig
  root: HTMLElement
  /** "Wrong address" warning. */
  location?: { origin: string; hostname: string; port: string }
  copy?: (text: string) => Promise<boolean>
  checkProjectApi?: (project: ProjectView) => Promise<string>
  now?: () => number
}

type NoticeKind = 'info' | 'success' | 'error'

/** The default "Check project API" action: asks the project's REST endpoint with its public anon key. */
export async function defaultCheckProjectApi(project: ProjectView): Promise<string> {
  if (!project.api_url || !project.anon_key) return 'The project has no public connection details yet.'
  const host = new URL(project.api_url).host
  try {
    const response = await fetch(`${project.api_url}/rest/v1/tenant_probe?select=project_id&limit=1`, {
      headers: { apikey: project.anon_key },
    })
    return response.ok
      ? `The project API answered (HTTP ${response.status}).`
      : `The project API answered HTTP ${response.status}; it is reachable, but the project may not be fully prepared.`
  } catch {
    return `Could not reach ${project.api_url}. Check that the stack is running and that ${host} resolves to 127.0.0.1 (on Windows add it to the hosts file).`
  }
}

export class AdminPanel {
  private readonly api: AdminApiClient
  private readonly config: PanelConfig
  private readonly root: HTMLElement
  private readonly location: { origin: string; hostname: string; port: string }
  private readonly copy: (text: string) => Promise<boolean>
  private readonly checkProjectApi: (project: ProjectView) => Promise<string>
  private readonly session: SessionManager
  private readonly poller: Poller<ProjectView[]>

  private projects: ProjectView[] = []
  private projectsLoaded = false
  private creating = false
  private connectionProblem: string | null = null
  private clockTimer: ReturnType<typeof setInterval> | undefined
  private readonly expanded = new Set<string>()
  private readonly keysShown = new Set<string>()
  private readonly retrying = new Set<string>()
  private readonly checkResults = new Map<string, string>()
  private idEdited = false

  // Dashboard elements.
  private projectsContainer: HTMLElement | null = null
  private noticeContainer: HTMLElement | null = null
  private bannerContainer: HTMLElement | null = null
  private sessionLabel: HTMLElement | null = null

  constructor(deps: PanelDeps) {
    this.api = deps.api
    this.config = deps.config
    this.root = deps.root
    this.location = deps.location ?? {
      origin: window.location.origin,
      hostname: window.location.hostname,
      port: window.location.port,
    }
    this.copy = deps.copy ?? copyText
    this.checkProjectApi = deps.checkProjectApi ?? defaultCheckProjectApi
    this.session = new SessionManager({ warnBeforeMs: deps.config.expiryWarningMs, now: deps.now })
    this.session.onEvent((event) => this.onSessionEvent(event))
    this.poller = new Poller<ProjectView[]>({
      intervalMs: deps.config.pollIntervalMs,
      load: () => this.api.listProjects(),
      shouldContinue: (projects) => hasActiveProject(projects),
      onData: (projects) => {
        this.connectionProblem = null
        this.setProjects(projects)
        this.renderBanners()
      },
      onError: (error) => this.onPollError(error),
    })
  }

  // Starting the panel.

  async start(): Promise<void> {
    this.root.replaceChildren(h('main', { class: 'center' }, h('p', { class: 'muted', text: 'Checking your session…' })))
    try {
      const restored = await this.api.restoreSession()
      if (restored) {
        this.session.start(restored)
        await this.enterDashboard()
        return
      }
      this.showLogin({ reason: null })
    } catch (error) {
      this.showLogin({ reason: null, problem: error instanceof ApiError ? error.message : 'Unexpected error.' })
    }
  }

  // Login.

  private addressWarning(): HTMLElement | null {
    const apiHost = new URL(this.config.apiUrl).hostname
    if (this.location.hostname === apiHost) return null
    const port = this.location.port ? `:${this.location.port}` : ''
    return h(
      'div',
      { class: 'banner warning', role: 'alert' },
      `This page is open at ${this.location.origin}, but the Admin API is at ${this.config.apiUrl}. The session cookie only ` +
        `travels between the same host, so sign-in will not work. Open the panel at http://${apiHost}${port}.`,
    )
  }

  private showLogin(options: { reason: SessionEndReason | null; problem?: string }) {
    this.stopClock()
    this.poller.stop()
    this.projects = []
    this.projectsLoaded = false

    const username = h('input', {
      id: 'login-username',
      type: 'text',
      autocomplete: 'username',
      maxlength: '80',
      required: 'required',
    })
    const password = h('input', {
      id: 'login-password',
      type: 'password',
      autocomplete: 'current-password',
      maxlength: '1024',
      required: 'required',
    })
    const message = h('p', { class: 'form-error', role: 'alert' })
    const submit = h('button', { type: 'submit', class: 'primary' }, 'Sign in')

    const form = h(
      'form',
      { class: 'card login', novalidate: 'novalidate' },
      h('h1', { text: 'Administrator sign-in' }),
      h('p', {
        class: 'muted',
        text:
          'Use the administrator account created with "./scripts/admin-api.sh configure-admin". ' +
          'Users of the projects (Supabase Auth accounts) cannot sign in here.',
      }),
      h('label', { for: 'login-username', text: 'Username' }),
      username,
      h('label', { for: 'login-password', text: 'Password' }),
      password,
      message,
      submit,
    )

    const reasonText = describeEnd(options.reason)
    const banners = [
      this.addressWarning(),
      reasonText
        ? h('div', { class: `banner ${options.reason === 'signed-out' ? 'info' : 'warning'}`, role: 'status' }, reasonText)
        : null,
      options.problem ? h('div', { class: 'banner error', role: 'alert' }, options.problem) : null,
    ]

    form.addEventListener('submit', (event) => {
      event.preventDefault()
      void (async () => {
        message.textContent = ''
        if (!username.value.trim() || !password.value) {
          message.textContent = 'Enter the administrator username and password.'
          return
        }
        submit.disabled = true
        submit.textContent = 'Signing in…'
        try {
          const session = await this.api.login(username.value.trim(), password.value)
          // Remove the password when not needed.
          password.value = ''
          this.session.start(session)
          await this.enterDashboard()
        } catch (error) {
          password.value = ''
          message.textContent = error instanceof ApiError ? error.message : 'Unexpected error while signing in.'
          submit.disabled = false
          submit.textContent = 'Sign in'
          password.focus()
        }
      })()
    })

    this.root.replaceChildren(h('main', { class: 'center' }, ...banners, form))
    username.focus()
  }

  // Dashboard.

  private async enterDashboard() {
    this.projects = []
    this.projectsLoaded = false
    this.connectionProblem = null
    this.idEdited = false
    this.renderDashboard()
    this.startClock()
    await this.refreshProjects()
  }

  private renderDashboard() {
    const session = this.session.session
    this.sessionLabel = h('span', { class: 'session-label' })
    this.bannerContainer = h('div', { class: 'banners' })
    this.noticeContainer = h('div', { class: 'notice-slot', 'aria-live': 'polite' })
    this.projectsContainer = h('div', { class: 'project-list' })

    const header = h(
      'header',
      { class: 'topbar' },
      h('div', {}, h('h1', { text: 'Supabase Multi-tenant Admin Panel' }), h('span', { class: 'api-url', text: this.config.apiUrl })),
      h(
        'div',
        { class: 'session' },
        h('span', { text: `Signed in as ${session?.username ?? ''}` }),
        this.sessionLabel,
        button('Sign out', () => this.signOut(), 'secondary'),
      ),
    )

    this.root.replaceChildren(
      header,
      h(
        'main',
        {},
        this.bannerContainer,
        this.noticeContainer,
        this.buildCreateForm(),
        h(
          'section',
          { class: 'card' },
          h(
            'div',
            { class: 'section-title' },
            h('h2', { text: 'Projects' }),
            button('Refresh', () => this.refreshProjects(), 'secondary'),
          ),
          this.projectsContainer,
        ),
      ),
    )
    this.renderBanners()
    this.renderProjects()
    this.updateClock()
  }

  private buildCreateForm(): HTMLElement {
    const name = h('input', {
      id: 'project-name',
      type: 'text',
      maxlength: String(PROJECT_NAME_MAX_LENGTH),
      autocomplete: 'off',
      placeholder: 'Project E',
    })
    const id = h('input', {
      id: 'project-id',
      type: 'text',
      maxlength: String(PROJECT_ID_MAX_LENGTH),
      autocomplete: 'off',
      placeholder: 'poc-e',
      spellcheck: 'false',
    })
    const nameError = h('p', { class: 'field-error', id: 'project-name-error', role: 'alert' })
    const idError = h('p', { class: 'field-error', id: 'project-id-error', role: 'alert' })
    const hint = h('p', { class: 'muted', id: 'project-id-hint' })
    const submit = h('button', { type: 'submit', class: 'primary' }, 'Create project')

    name.addEventListener('input', () => {
      if (!this.idEdited) id.value = slugify(name.value)
    })
    id.addEventListener('input', () => {
      this.idEdited = true
    })

    const form = h(
      'form',
      { class: 'card create', novalidate: 'novalidate' },
      h('h2', { text: 'Create a project' }),
      h('p', {
        class: 'muted',
        text:
          'Creating a project starts several local services and can take a few minutes. Sending the same request again never ' +
          'creates a second project.',
      }),
      h('label', { for: 'project-name', text: 'Name' }),
      name,
      nameError,
      h('label', { for: 'project-id', text: 'Identifier' }),
      id,
      idError,
      hint,
      submit,
    )

    form.addEventListener('submit', (event) => {
      event.preventDefault()
      void (async () => {
        if (this.creating) return
        nameError.textContent = ''
        idError.textContent = ''
        hint.textContent = ''
        name.removeAttribute('aria-invalid')
        id.removeAttribute('aria-invalid')

        const check = validateNewProject(id.value, name.value, this.projects)
        if (check.errors.name) {
          nameError.textContent = check.errors.name
          name.setAttribute('aria-invalid', 'true')
        }
        if (check.errors.id) {
          idError.textContent = check.errors.id
          id.setAttribute('aria-invalid', 'true')
        }
        if (check.errors.name || check.errors.id) return
        if (check.existing) {
          hint.textContent =
            check.existing.state === 'ready'
              ? `"${check.existing.id}" already exists and is ready.`
              : `"${check.existing.id}" already exists (${stateLabel(check.existing.state).toLowerCase()}); sending the request again resumes it instead of creating another.`
        }

        this.creating = true
        submit.disabled = true
        submit.textContent = 'Sending…'
        try {
          const { project, outcome } = await this.api.createProject(check.input)
          this.upsertProject(project)
          this.setNotice(
            outcome === 'already-ready'
              ? `"${project.name}" already exists and is ready.`
              : `"${project.name}" was queued. Its progress appears below.`,
            'success',
          )
          if (outcome === 'accepted') {
            name.value = ''
            id.value = ''
            this.idEdited = false
          }
          this.poller.kick()
        } catch (error) {
          if (error instanceof ApiError && error.kind === 'conflict') {
            idError.textContent = error.message
            id.setAttribute('aria-invalid', 'true')
          } else {
            this.handleError(error, 'Could not create the project')
          }
        } finally {
          this.creating = false
          submit.disabled = false
          submit.textContent = 'Create project'
        }
      })()
    })
    return form
  }

  // Projects list.

  private setProjects(projects: ProjectView[]) {
    this.projects = projects
    this.projectsLoaded = true
    this.renderProjects()
  }

  private upsertProject(project: ProjectView) {
    const index = this.projects.findIndex((item) => item.id === project.id)
    if (index >= 0) this.projects[index] = project
    else this.projects.push(project)
    this.projectsLoaded = true
    this.renderProjects()
  }

  private async refreshProjects() {
    try {
      this.setProjects(await this.api.listProjects())
      this.connectionProblem = null
      this.renderBanners()
      if (hasActiveProject(this.projects)) this.poller.kick()
    } catch (error) {
      this.handleError(error, 'Could not load the projects')
    }
  }

  private onPollError(error: unknown): 'retry' | 'stop' {
    if (error instanceof SessionLostError) {
      this.session.sessionLost()
      return 'stop'
    }
    if (error instanceof ApiError && error.kind === 'network') {
      this.connectionProblem = `${error.message} Retrying…`
      this.renderBanners()
      return 'retry'
    }
    if (error instanceof ApiError && (error.kind === 'server' || error.kind === 'catalog')) {
      this.connectionProblem = `${error.message} Retrying…`
      this.renderBanners()
      return 'retry'
    }
    this.handleError(error, 'Could not refresh the projects')
    return 'stop'
  }

  private renderProjects() {
    const container = this.projectsContainer
    if (!container) return
    if (!this.projectsLoaded) {
      container.replaceChildren(h('p', { class: 'muted', text: 'Loading projects…' }))
      return
    }
    if (this.projects.length === 0) {
      container.replaceChildren(h('p', { class: 'muted', text: 'There are no projects yet.' }))
      return
    }
    container.replaceChildren(...this.projects.map((project) => this.renderProject(project)))
  }

  private renderProject(project: ProjectView): HTMLElement {
    const card = h('article', { class: `project state-${project.state}`, 'data-id': project.id, 'data-state': project.state })
    card.append(
      h(
        'div',
        { class: 'project-head' },
        h('h3', { text: project.name }),
        h('code', { text: project.id }),
        h('span', { class: `badge ${project.state}`, text: stateLabel(project.state) }),
      ),
    )

    if (project.state !== 'ready') {
      const total = project.progress.total_steps
      const done = project.progress.completed_steps.length
      const bar = h('progress', { max: String(total), value: String(done), 'aria-label': `${project.name} creation progress` })
      const working = isActive(project.state) ? currentStep(project) : null
      card.append(
        h(
          'div',
          { class: 'progress' },
          bar,
          h('span', {
            class: 'muted',
            text: `${progressSummary(project)}${working ? ` · now: ${working}` : ''}`,
          }),
        ),
      )
    }

    const steps = h('details', { class: 'steps' }, h('summary', { text: 'Steps' }))
    if (this.expanded.has(project.id)) steps.setAttribute('open', '')
    steps.addEventListener('toggle', () => {
      if (steps.open) this.expanded.add(project.id)
      else this.expanded.delete(project.id)
    })
    const list = h('ol')
    const done = new Set(project.progress.completed_steps)
    for (const step of Object.keys(STEP_LABELS)) {
      list.append(h('li', { class: done.has(step) ? 'done' : '', text: `${done.has(step) ? '✓' : '○'} ${stepLabel(step)}` }))
    }
    steps.append(list)
    card.append(steps)

    if (project.state === 'failed') {
      card.append(
        h('p', {
          class: 'project-error',
          role: 'alert',
          text: project.error ?? 'Provisioning failed. Retry the request to resume it.',
        }),
        button(
          this.retrying.has(project.id) ? 'Retrying…' : 'Retry creation',
          () => this.retry(project),
          'primary',
          this.retrying.has(project.id) ? { disabled: 'disabled' } : {},
        ),
        h('span', {
          class: 'muted',
          text: ' Retrying sends the same request again and resumes from the last completed step.',
        }),
      )
    }

    if (project.state === 'ready' && project.api_url && project.anon_key) {
      card.append(this.renderConnection(project, project.api_url, project.anon_key))
    }
    return card
  }

  private renderConnection(project: ProjectView, apiUrl: string, anonKey: string): HTMLElement {
    const shown = this.keysShown.has(project.id)
    const result = this.checkResults.get(project.id)
    const copyButton = (label: string, value: string) =>
      button(`Copy ${label}`, async () => {
        const copied = await this.copy(value)
        this.setNotice(copied ? `${label} copied.` : `Could not copy automatically. Select the ${label} and copy it manually.`, copied ? 'success' : 'error')
      }, 'secondary small')

    return h(
      'div',
      { class: 'connection' },
      h(
        'dl',
        {},
        h('dt', { text: 'API URL' }),
        h('dd', {}, h('code', { class: 'api-url-value', text: apiUrl }), copyButton('API URL', apiUrl)),
        h('dt', { text: 'Public (anon) key' }),
        h(
          'dd',
          {},
          h('code', { class: 'anon-key-value', title: 'Public key: safe to use in a browser', text: shown ? anonKey : abbreviateKey(anonKey) }),
          button(shown ? 'Hide key' : 'Show key', () => {
            if (this.keysShown.has(project.id)) this.keysShown.delete(project.id)
            else this.keysShown.add(project.id)
            this.renderProjects()
          }, 'secondary small'),
          copyButton('anon key', anonKey),
        ),
      ),
      h('p', { class: 'muted', text: 'Only public values are shown. Passwords, database credentials, and service-role keys never leave the stack.' }),
      h(
        'div',
        { class: 'actions' },
        button('Check project API', async () => {
          this.checkResults.set(project.id, 'Checking…')
          this.renderProjects()
          this.checkResults.set(project.id, await this.checkProjectApi(project))
          this.renderProjects()
        }, 'secondary small'),
        result ? h('span', { class: 'check-result', role: 'status', text: result }) : null,
      ),
      h(
        'details',
        { class: 'howto' },
        h('summary', { text: 'Use it from the test app' }),
        h(
          'ol',
          {},
          h('li', {}, 'In a terminal: ', h('code', { text: 'cd app' })),
          h('li', {}, 'Run ', h('code', { text: 'npm run config && npm run test-users' }), ' to add the project and its test users.'),
          h('li', {}, `Reload the test app: "${project.name}" appears as a tab.`),
          h('li', {}, `If ${new URL(apiUrl).hostname} does not resolve (Windows), add "127.0.0.1 ${new URL(apiUrl).hostname}" to the hosts file.`),
        ),
        button('Copy command', async () => {
          const copied = await this.copy('npm run config && npm run test-users')
          this.setNotice(copied ? 'Command copied.' : 'Could not copy automatically.', copied ? 'success' : 'error')
        }, 'secondary small'),
      ),
    )
  }

  private async retry(project: ProjectView) {
    if (this.retrying.has(project.id)) return
    this.retrying.add(project.id)
    this.renderProjects()
    try {
      const { project: updated } = await this.api.createProject({ id: project.id, name: project.name })
      this.upsertProject(updated)
      this.setNotice(`Retry requested for "${project.name}". It resumes from the last completed step.`, 'success')
      this.poller.kick()
    } catch (error) {
      this.handleError(error, `Could not retry "${project.name}"`)
    } finally {
      this.retrying.delete(project.id)
      this.renderProjects()
    }
  }

  // Error handling and notices.

  private handleError(error: unknown, context: string) {
    if (error instanceof SessionLostError) {
      this.session.sessionLost()
      return
    }
    if (error instanceof ApiError) {
      this.setNotice(`${context}: ${error.message}`, 'error')
      if (error.kind === 'network') {
        this.connectionProblem = error.message
        this.renderBanners()
      }
      return
    }
    this.setNotice(`${context}: unexpected error.`, 'error')
  }

  private setNotice(text: string, kind: NoticeKind) {
    if (!this.noticeContainer) return
    this.noticeContainer.replaceChildren(
      h('div', { class: `banner ${kind}`, role: kind === 'error' ? 'alert' : 'status' }, text),
    )
  }

  private renderBanners() {
    if (!this.bannerContainer) return
    const banners: HTMLElement[] = []
    const address = this.addressWarning()
    if (address) banners.push(address)
    if (this.session.session && this.session.isWarning()) {
      banners.push(
        h(
          'div',
          { class: 'banner warning', role: 'alert', 'data-banner': 'session-expiring' },
          `Your administrator session expires in ${formatRemaining(this.session.remainingMs())}. The API cannot extend it: ` +
            'finish what you are doing, then sign in again.',
        ),
      )
    }
    if (this.connectionProblem) {
      banners.push(h('div', { class: 'banner error', role: 'alert', 'data-banner': 'connection' }, this.connectionProblem))
    }
    this.bannerContainer.replaceChildren(...banners)
  }

  // Session management.

  private async signOut() {
    this.poller.stop()
    let note: string | null = null
    try {
      await this.api.logout()
    } catch (error) {
      note = error instanceof ApiError ? error.message : null
    }
    this.session.end('signed-out')
    if (note) {
      const problem = h('div', { class: 'banner warning', role: 'status' }, `The API could not confirm the sign-out (${note}). The session ends on its own when it expires.`)
      this.root.querySelector('main')?.prepend(problem)
    }
  }

  private onSessionEvent(event: SessionEvent) {
    if (event.type === 'warning') {
      this.renderBanners()
    } else if (event.type === 'ended') {
      this.api.forgetSession()
      this.showLogin({ reason: event.reason })
    }
  }

  private startClock() {
    this.stopClock()
    this.clockTimer = setInterval(() => this.updateClock(), 1000)
  }

  private stopClock() {
    if (this.clockTimer !== undefined) clearInterval(this.clockTimer)
    this.clockTimer = undefined
  }

  private updateClock() {
    if (this.sessionLabel && this.session.session) {
      this.sessionLabel.textContent = `Session expires in ${formatRemaining(this.session.remainingMs())}`
      this.sessionLabel.classList.toggle('expiring', this.session.isWarning())
    }
    if (this.session.isWarning()) this.renderBanners()
  }
}
