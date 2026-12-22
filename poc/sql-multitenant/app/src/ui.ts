import type { ProjectConfig, ProjectStatus, SessionInfo } from './types'
import { getCurrentSession, isReachable, watchAuth } from './supabase'
import { refreshSession, signIn, signOut, signUp } from './auth'
import { deleteRecord, insertRecord, listRecords, updateRecord, type TenantRecord } from './crud'
import {
  changeMemberRole,
  createSignedUrl,
  downloadFile,
  isFolder,
  listBucketMembers,
  listFiles,
  removeFile,
  renameFile,
  replaceFile,
  uploadFile,
  type BucketMember,
  type StorageFile,
} from './storage'
import { clearErrors, formatErrorLine, getErrors, onErrorsChanged, reportError } from './errors'
import { testProjectConnection } from './diagnostics'

interface UIState {
  projects: ProjectConfig[]
  selectedProjectId: string | null
  sessionByProject: Map<string, SessionInfo | null>
  statusByProject: Map<string, ProjectStatus>
  /** Storage folder being viewed, per project (empty string = bucket root). */
  prefixByProject: Map<string, string>
}

const state: UIState = {
  projects: [],
  selectedProjectId: null,
  sessionByProject: new Map(),
  statusByProject: new Map(),
  prefixByProject: new Map(),
}

// The Errors panel is built once and re-attached on every render, so its content and its
// single change listener survive tab switches and sign-ins.
let errorPanel: HTMLElement | null = null
let expiryTimer: number | undefined

type Child = Node | string
type Notify = (message: string, link?: string) => void

/** Small element builder. `text` sets textContent, `class` sets the class list. */
function h<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  attributes: Record<string, string> = {},
  ...children: Child[]
): HTMLElementTagNameMap[K] {
  const element = document.createElement(tag)
  for (const [name, value] of Object.entries(attributes)) {
    if (name === 'class') element.className = value
    else if (name === 'text') element.textContent = value
    else element.setAttribute(name, value)
  }
  for (const child of children) element.append(child)
  return element
}

function button(
  label: string,
  onClick: () => void | Promise<void>,
  className = ''
): HTMLButtonElement {
  const element = h(
    'button',
    className ? { class: className, type: 'button' } : { type: 'button' },
    label
  )
  element.addEventListener('click', () => void onClick())
  return element
}

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;')
}

export function initUI(projects: ProjectConfig[]) {
  state.projects = projects
  state.selectedProjectId = projects[0]?.id ?? null
  for (const project of projects) {
    state.statusByProject.set(project.id, 'checking…')
    state.sessionByProject.set(project.id, null)
  }

  errorPanel = buildErrorSection()
  render()

  for (const project of projects) {
    watchAuth(project, (_event, session) => onAuthChange(project, session))
  }
  void refreshAllStatuses()
}

function getSelectedProject(): ProjectConfig | null {
  return state.projects.find((project) => project.id === state.selectedProjectId) ?? null
}

// Rendering

function render() {
  const app = document.getElementById('app')
  if (!app) return
  if (expiryTimer !== undefined) {
    window.clearInterval(expiryTimer)
    expiryTimer = undefined
  }
  app.replaceChildren(renderApp())
}

function renderApp(): HTMLElement {
  const container = h('div')
  container.append(renderHeader())

  const main = h('main')
  main.append(renderAuthSection(), renderDiagnosticsSection())
  main.append(h('div', { class: 'two-column' }, renderCrudSection(), renderStorageSection()))
  if (errorPanel) main.append(errorPanel)
  container.append(main)
  return container
}

function renderHeader(): HTMLElement {
  const titleRow = h(
    'div',
    { class: 'header-title-row' },
    h('h1', { text: 'Supabase Multi-tenant Local App' })
  )
  const tabs = h('div', { class: 'project-tabs' })
  tabs.append(...buildTabs())
  return h('header', {}, titleRow, tabs)
}

function buildTabs(): HTMLElement[] {
  return state.projects.map((project) => {
    const status = state.statusByProject.get(project.id) ?? 'checking…'
    const tab = h('button', { class: 'project-tab', type: 'button' })
    if (project.id === state.selectedProjectId) tab.classList.add('active')
    tab.innerHTML = `<span>${escapeHtml(project.label)}</span><span class="status ${status === 'unreachable' ? 'bad' : ''}">${escapeHtml(status)}</span>`
    tab.addEventListener('click', () => {
      state.selectedProjectId = project.id
      render()
    })
    return tab
  })
}

/** Updates only the tab strip, so forms the user is filling in are never rebuilt. */
function updateTabs() {
  const tabs = document.querySelector('.project-tabs')
  if (tabs) tabs.replaceChildren(...buildTabs())
}

// Session state

function onAuthChange(project: ProjectConfig, session: SessionInfo | null) {
  const previous = state.sessionByProject.get(project.id) ?? null
  state.sessionByProject.set(project.id, session)
  if (state.statusByProject.get(project.id) !== 'unreachable') {
    state.statusByProject.set(project.id, session ? 'signed in' : 'anonymous')
  }
  updateTabs()
  if (project.id !== state.selectedProjectId) return
  // Rebuild the panels only when the signed-in user changed; a token refresh just updates the badges.
  if (previous?.userId !== session?.userId) render()
  else updateSessionDetails(project)
}

async function refreshProjectStatus(project: ProjectConfig) {
  if (!(await isReachable(project))) {
    state.statusByProject.set(project.id, 'unreachable')
    updateTabs()
    return
  }
  try {
    const session = await getCurrentSession(project)
    state.statusByProject.set(project.id, 'anonymous')
    onAuthChange(project, session)
  } catch {
    state.statusByProject.set(project.id, 'unreachable')
    updateTabs()
  }
}

/** Checks every project at the same time; one slow project never delays the others. */
async function refreshAllStatuses() {
  await Promise.all(state.projects.map((project) => refreshProjectStatus(project)))
}

function describeExpiry(session: SessionInfo): string {
  const seconds = Math.round((session.expiresAt - Date.now()) / 1000)
  return seconds > 0
    ? `expires in ${seconds}s`
    : 'expired (the SDK refreshes it on the next request)'
}

function updateSessionDetails(project: ProjectConfig) {
  const session = state.sessionByProject.get(project.id)
  const role = document.getElementById('session-role')
  const expiry = document.getElementById('session-expiry')
  if (!session || !role || !expiry) return
  role.textContent = `role: ${session.role}`
  expiry.textContent = describeExpiry(session)
}

// Auth section

function renderAuthSection(): HTMLElement {
  const section = h('section', {}, h('h2', { text: 'Authentication' }))
  const project = getSelectedProject()
  if (!project) {
    section.append(h('p', { class: 'empty-state', text: 'No projects configured.' }))
    return section
  }

  const notify: Notify = (message, link) => showMessage(section, message, link)
  const session = state.sessionByProject.get(project.id) ?? null

  if (session) {
    const info = h('div', { class: 'user-info' })
    info.innerHTML = `
      <span class="badge">authenticated</span>
      <span>${escapeHtml(session.email ?? session.userId)}</span>
      <code>${escapeHtml(session.userId)}</code>
      <span class="badge" id="session-role">role: ${escapeHtml(session.role)}</span>
      <span class="hint" id="session-expiry">${escapeHtml(describeExpiry(session))}</span>`
    section.append(info)

    expiryTimer = window.setInterval(() => updateSessionDetails(project), 1000)

    section.append(
      button(
        'Refresh session',
        async () => {
          try {
            const { error } = await refreshSession(project)
            if (error) throw error
            notify('Session refreshed. The role above comes from the new token.')
          } catch (error) {
            reportError(error, project, 'Refresh session')
          }
        },
        'secondary'
      ),
      button(
        'Sign out',
        async () => {
          try {
            const { error } = await signOut(project)
            if (error) throw error
          } catch (error) {
            reportError(error, project, 'Sign out')
          }
        },
        'secondary'
      )
    )
    return section
  }

  const emailInput = h('input', {
    type: 'email',
    id: 'auth-email',
    placeholder: 'user@example.test',
  })
  const passwordInput = h('input', {
    type: 'password',
    id: 'auth-password',
    placeholder: '••••••••',
  })
  section.append(
    h(
      'div',
      {},
      h('div', { class: 'form-row' }, h('label', { for: 'auth-email', text: 'Email' }), emailInput),
      h(
        'div',
        { class: 'form-row' },
        h('label', { for: 'auth-password', text: 'Password' }),
        passwordInput
      ),
      h(
        'div',
        { class: 'form-row' },
        button('Sign up', async () => {
          try {
            const { data, error } = await signUp(project, {
              email: emailInput.value,
              password: passwordInput.value,
            })
            if (error) throw error
            notify(
              data.session
                ? 'Account created and signed in (auto-confirm is on). New accounts are viewers: read-only, no bucket membership.'
                : 'Account created. Confirm the email, then sign in.'
            )
          } catch (error) {
            reportError(error, project, 'Sign up')
          }
        }),
        button('Sign in', async () => {
          try {
            const { error } = await signIn(project, {
              email: emailInput.value,
              password: passwordInput.value,
            })
            if (error) throw error
          } catch (error) {
            reportError(error, project, 'Sign in')
          }
        })
      )
    )
  )

  section.append(
    h('p', {
      class: 'hint',
      text: 'New accounts use this project’s Auth service and start with the viewer role.',
    })
  )
  return section
}

// Diagnostics

function renderDiagnosticsSection(): HTMLElement {
  const section = h('section', {}, h('h2', { text: 'Connection diagnostics' }))
  const project = getSelectedProject()
  if (!project) {
    section.append(h('p', { class: 'empty-state', text: 'No project selected.' }))
    return section
  }

  const info = h('p', { class: 'hint' })
  info.innerHTML = `Testing against <code>${escapeHtml(project.url)}</code> (bucket <code>${escapeHtml(project.bucket)}</code>)`
  const output = h('div', { class: 'diagnostic-result' })

  section.append(
    info,
    output,
    button(
      'Test connection',
      async () => {
        output.textContent = 'Testing…'
        output.className = 'diagnostic-result'
        const results = await testProjectConnection(project)
        output.innerHTML = results
          .map((item) => {
            const detail = item.error
              ? ` (${escapeHtml(item.error)})`
              : item.status
                ? ` (HTTP ${item.status})`
                : ''
            const note = item.note ? ` <em>${escapeHtml(item.note)}</em>` : ''
            return `<div>${item.ok ? '✅' : '❌'} <strong>${escapeHtml(item.endpoint)}</strong>${detail}${note}</div>`
          })
          .join('')
        output.className = `diagnostic-result ${results.every((item) => item.ok) ? 'success' : 'error'}`
      },
      'secondary'
    )
  )
  return section
}

// CRUD

function renderCrudSection(): HTMLElement {
  const section = h('section', {}, h('h2', { text: 'CRUD Test Records' }))
  const project = getSelectedProject()
  if (!project) {
    section.append(h('p', { class: 'empty-state', text: 'No project selected.' }))
    return section
  }

  const session = state.sessionByProject.get(project.id)
  if (!session) {
    section.append(h('p', { class: 'empty-state', text: 'Sign in to create and view records.' }))
    return section
  }

  const notify: Notify = (message, link) => showMessage(section, message, link)
  const tableBody = h('tbody')
  const payloadInput = h('input', {
    type: 'text',
    id: 'record-payload',
    placeholder: 'Record content',
  })

  section.append(
    h('p', {
      class: 'hint',
      text: `Signed in with role "${session.role}". Only editors can write; each user sees only their own records.`,
    }),
    h(
      'div',
      {},
      h(
        'div',
        { class: 'form-row' },
        h('label', { for: 'record-payload', text: 'Payload' }),
        payloadInput
      ),
      button('Create record', async () => {
        try {
          const { data, error } = await insertRecord(project, payloadInput.value, session.userId)
          if (error) throw error
          payloadInput.value = ''
          notify(`Created record ${data?.id ?? ''}`)
          await refreshCrudTable(tableBody, project)
        } catch (error) {
          reportError(error, project, 'Create record')
        }
      })
    )
  )

  const table = h('table')
  table.innerHTML =
    '<thead><tr><th>Payload</th><th>ID</th><th>Owner</th><th>Actions</th></tr></thead>'
  table.append(tableBody)
  section.append(table)

  // Records of other users are invisible (Row Level Security), so there is no row to click on.
  // This panel sends the request for an id you paste, to check that it is refused.
  const idInput = h('input', {
    type: 'text',
    id: 'by-id',
    placeholder: 'record id (copy it from another user)',
  })
  const idPayload = h('input', { type: 'text', id: 'by-id-payload', placeholder: 'new payload' })
  section.append(
    h(
      'div',
      { class: 'test-users' },
      h('strong', { text: 'Test by ID' }),
      h('p', {
        class: 'hint',
        text: 'Create a record as one user, copy its ID, sign in as another user and try to change it here. Both buttons must be refused.',
      }),
      h('div', { class: 'form-row' }, h('label', { for: 'by-id', text: 'Record ID' }), idInput),
      h(
        'div',
        { class: 'form-row' },
        h('label', { for: 'by-id-payload', text: 'Payload' }),
        idPayload
      ),
      h(
        'div',
        { class: 'form-row' },
        button(
          'Update by ID',
          async () => {
            try {
              const { error } = await updateRecord(project, idInput.value.trim(), idPayload.value)
              if (error) throw error
              notify('Update succeeded (this user owns that record).')
              await refreshCrudTable(tableBody, project)
            } catch (error) {
              reportError(error, project, 'Update by ID')
            }
          },
          'secondary'
        ),
        button(
          'Delete by ID',
          async () => {
            try {
              const { error } = await deleteRecord(project, idInput.value.trim())
              if (error) throw error
              notify('Delete succeeded (this user owns that record).')
              await refreshCrudTable(tableBody, project)
            } catch (error) {
              reportError(error, project, 'Delete by ID')
            }
          },
          'danger'
        )
      )
    )
  )

  void refreshCrudTable(tableBody, project)
  return section
}

async function refreshCrudTable(body: HTMLTableSectionElement, project: ProjectConfig) {
  body.innerHTML = '<tr><td colspan="4" class="empty-state">Loading…</td></tr>'
  try {
    const { data, error } = await listRecords(project)
    if (error) throw error
    body.replaceChildren()
    if (!data || data.length === 0) {
      body.innerHTML = '<tr><td colspan="4" class="empty-state">No records found.</td></tr>'
      return
    }
    for (const record of data as TenantRecord[]) {
      const row = h('tr')
      row.innerHTML = `
        <td>${escapeHtml(record.payload)}</td>
        <td><code title="${escapeHtml(record.id)}">${escapeHtml(record.id.slice(0, 8))}…</code></td>
        <td><code>${escapeHtml(record.owner_id.slice(0, 8))}…</code></td>`
      const actions = h('td', { class: 'actions' })
      actions.append(
        button(
          'Copy ID',
          async () => {
            await navigator.clipboard.writeText(record.id)
          },
          'secondary'
        ),
        button(
          'Edit',
          async () => {
            const newPayload = prompt('New payload:', record.payload)
            if (newPayload === null) return
            try {
              const { error: updateError } = await updateRecord(project, record.id, newPayload)
              if (updateError) throw updateError
              await refreshCrudTable(body, project)
            } catch (error) {
              reportError(error, project, 'Edit record')
            }
          },
          'secondary'
        ),
        button(
          'Delete',
          async () => {
            if (!confirm('Delete this record?')) return
            try {
              const { error: deleteError } = await deleteRecord(project, record.id)
              if (deleteError) throw deleteError
              await refreshCrudTable(body, project)
            } catch (error) {
              reportError(error, project, 'Delete record')
            }
          },
          'danger'
        )
      )
      row.append(actions)
      body.append(row)
    }
  } catch (error) {
    reportError(error, project, 'List records')
    body.innerHTML =
      '<tr><td colspan="4" class="empty-state">Could not load records. See the Errors panel.</td></tr>'
  }
}

// Storage

function renderStorageSection(): HTMLElement {
  const section = h('section', {}, h('h2', { text: 'Storage' }))
  const project = getSelectedProject()
  if (!project) {
    section.append(h('p', { class: 'empty-state', text: 'No project selected.' }))
    return section
  }

  const session = state.sessionByProject.get(project.id)
  if (!session) {
    section.append(h('p', { class: 'empty-state', text: 'Sign in to use Storage.' }))
    return section
  }

  const notify: Notify = (message, link) => showMessage(section, message, link)
  const roleLabel = h('span', { class: 'badge', text: 'bucket role: …' })
  section.append(h('p', { class: 'hint' }, `Bucket ${project.bucket} — `, roleLabel))

  const tableBody = h('tbody')
  const pathLabel = h('code')
  const fileInput = h('input', { type: 'file', id: 'storage-file' })
  const pathInput = h('input', {
    type: 'text',
    id: 'storage-path',
    placeholder: 'folder/file.txt (empty = file name in the current folder)',
  })

  const currentPrefix = () => state.prefixByProject.get(project.id) ?? ''
  const targetPath = (file: File) => pathInput.value.trim() || `${currentPrefix()}${file.name}`
  const reload = () => refreshStorageTable(tableBody, pathLabel, project, notify)

  section.append(
    h(
      'div',
      {},
      h('div', { class: 'form-row' }, h('label', { for: 'storage-file', text: 'File' }), fileInput),
      h('div', { class: 'form-row' }, h('label', { for: 'storage-path', text: 'Path' }), pathInput),
      h(
        'div',
        { class: 'form-row' },
        button('Upload (new file)', async () => {
          const file = fileInput.files?.[0]
          if (!file) return notify('Choose a file first.')
          const path = targetPath(file)
          try {
            const { data, error } = await uploadFile(project, path, file)
            if (error) throw error
            notify(`Uploaded ${data?.path ?? path}`)
            fileInput.value = ''
            await reload()
          } catch (error) {
            reportError(error, project, `Upload ${path}`)
          }
        }),
        button(
          'Replace (overwrite)',
          async () => {
            const file = fileInput.files?.[0]
            if (!file) return notify('Choose a file first.')
            const path = targetPath(file)
            try {
              const { data, error } = await replaceFile(project, path, file)
              if (error) throw error
              notify(`Replaced ${data?.path ?? path}`)
              fileInput.value = ''
              await reload()
            } catch (error) {
              reportError(error, project, `Replace ${path}`)
            }
          },
          'secondary'
        )
      )
    ),
    h(
      'div',
      { class: 'form-row' },
      button(
        'Up one folder',
        async () => {
          const parts = currentPrefix().split('/').filter(Boolean)
          parts.pop()
          state.prefixByProject.set(project.id, parts.length ? `${parts.join('/')}/` : '')
          await reload()
        },
        'secondary'
      ),
      button('Refresh file list', reload, 'secondary'),
      h('span', { class: 'hint' }, 'Folder: ', pathLabel)
    )
  )

  const table = h('table')
  table.innerHTML = '<thead><tr><th>Name</th><th>Size</th><th>Actions</th></tr></thead>'
  table.append(tableBody)
  section.append(table)

  section.append(renderMembersPanel(project, session, roleLabel))

  void reload()
  return section
}

async function refreshStorageTable(
  body: HTMLTableSectionElement,
  pathLabel: HTMLElement,
  project: ProjectConfig,
  notify: Notify
) {
  const prefix = state.prefixByProject.get(project.id) ?? ''
  pathLabel.textContent = `/${prefix}`
  body.innerHTML = '<tr><td colspan="3" class="empty-state">Loading…</td></tr>'
  const reload = () => refreshStorageTable(body, pathLabel, project, notify)
  try {
    const { data, error } = await listFiles(project, prefix)
    if (error) throw error
    body.replaceChildren()
    if (!data || data.length === 0) {
      body.innerHTML =
        '<tr><td colspan="3" class="empty-state">No files here. A user who is not a bucket member also sees an empty list, because Storage hides the bucket.</td></tr>'
      return
    }
    for (const file of data as StorageFile[]) {
      const row = h('tr')
      if (isFolder(file)) {
        const open = button(
          `${file.name}/`,
          async () => {
            state.prefixByProject.set(project.id, `${prefix}${file.name}/`)
            await reload()
          },
          'secondary'
        )
        row.append(h('td', {}, open), h('td', { text: 'folder' }), h('td'))
        body.append(row)
        continue
      }

      const path = `${prefix}${file.name}`
      row.append(
        h('td', { text: file.name }),
        h('td', { text: String(file.metadata?.size ?? '-') })
      )
      const actions = h('td', { class: 'actions' })
      actions.append(
        button(
          'Download',
          async () => {
            try {
              const { data: blob, error: downloadError } = await downloadFile(project, path)
              if (downloadError) throw downloadError
              if (!blob) throw new Error('No file data returned')
              const url = URL.createObjectURL(blob)
              const link = h('a', { href: url, download: file.name })
              link.click()
              URL.revokeObjectURL(url)
            } catch (error) {
              reportError(error, project, `Download ${path}`)
            }
          },
          'secondary'
        ),
        button(
          'Signed URL',
          async () => {
            try {
              const { data: signed, error: signError } = await createSignedUrl(project, path, 60)
              if (signError) throw signError
              notify(
                `Signed URL for ${path} (valid 60 s, opens without any key):`,
                signed.signedUrl
              )
            } catch (error) {
              reportError(error, project, `Signed URL ${path}`)
            }
          },
          'secondary'
        ),
        button(
          'Replace…',
          async () => {
            const picker = h('input', { type: 'file' })
            picker.addEventListener('change', async () => {
              const chosen = picker.files?.[0]
              if (!chosen) return
              try {
                const { error: replaceError } = await replaceFile(project, path, chosen)
                if (replaceError) throw replaceError
                notify(`Replaced ${path}`)
                await reload()
              } catch (error) {
                reportError(error, project, `Replace ${path}`)
              }
            })
            picker.click()
          },
          'secondary'
        ),
        button(
          'Rename…',
          async () => {
            const newName = prompt(`Rename ${file.name} to:`, file.name)
            if (!newName || newName === file.name) return
            const newPath = `${prefix}${newName.trim()}`
            if (!newPath || newPath === path) return
            try {
              const { error: renameError } = await renameFile(project, path, newPath)
              if (renameError) throw renameError
              notify(`Renamed ${path} to ${newPath}`)
              await reload()
            } catch (error) {
              reportError(error, project, `Rename ${path}`)
            }
          },
          'secondary'
        ),
        button(
          'Delete',
          async () => {
            if (!confirm(`Delete ${path}?`)) return
            try {
              const { error: removeError } = await removeFile(project, path)
              if (removeError) throw removeError
              await reload()
            } catch (error) {
              reportError(error, project, `Delete ${path}`)
            }
          },
          'danger'
        )
      )
      row.append(actions)
      body.append(row)
    }
  } catch (error) {
    reportError(error, project, 'List files')
    body.innerHTML =
      '<tr><td colspan="3" class="empty-state">Could not list files. See the Errors panel.</td></tr>'
  }
}

/** Bucket members: shows this user's bucket role and lets a bucket admin change another member's role. */
function renderMembersPanel(
  project: ProjectConfig,
  session: SessionInfo,
  roleLabel: HTMLElement
): HTMLElement {
  const panel = h('div', { class: 'test-users' }, h('strong', { text: 'Bucket members' }))
  const list = h('ul')
  panel.append(
    h('p', {
      class: 'hint',
      text: "Members see their bucket's members. Only a bucket admin can change another member's role, and nobody can change their own.",
    }),
    list
  )

  const load = async () => {
    list.replaceChildren()
    const { data, error } = await listBucketMembers(project)
    if (error) {
      roleLabel.textContent = 'bucket role: unknown'
      reportError(error, project, 'List bucket members')
      return
    }
    const members = (data ?? []) as BucketMember[]
    const mine = members.find((member) => member.user_id === session.userId)
    roleLabel.textContent = mine ? `bucket role: ${mine.role}` : 'not a bucket member'
    if (members.length === 0)
      list.append(h('li', { class: 'empty-state', text: 'No memberships visible to this user.' }))
    for (const member of members) {
      const select = h('select')
      for (const role of ['viewer', 'editor', 'admin']) {
        const option = h('option', { value: role, text: role })
        if (role === member.role) option.selected = true
        select.append(option)
      }
      const item = h('li')
      item.append(
        h('code', { title: member.user_id, text: `${member.user_id.slice(0, 8)}…` }),
        member.user_id === session.userId ? h('span', { class: 'badge', text: 'you' }) : '',
        select,
        button(
          'Change role',
          async () => {
            try {
              const { error: changeError } = await changeMemberRole(
                project,
                member.user_id,
                select.value
              )
              if (changeError) throw changeError
              showMessage(panel, `Role of ${member.user_id.slice(0, 8)}… is now ${select.value}.`)
              await load()
            } catch (changeError) {
              reportError(changeError, project, 'Change member role')
            }
          },
          'small'
        )
      )
      list.append(item)
    }
  }
  void load()
  return panel
}

// Errors

function buildErrorSection(): HTMLElement {
  const section = h('section', {}, h('h2', { text: 'Errors' }))
  const log = h('div', { class: 'error-log' })
  section.append(
    button('Clear errors', () => clearErrors(), 'secondary'),
    log
  )

  const draw = () => {
    const errors = getErrors()
    if (errors.length === 0) {
      log.innerHTML = '<p class="empty-state">No errors yet.</p>'
      return
    }
    log.innerHTML = errors
      .map(
        (error) => `
        <div class="error-log-entry ${error.kind}">
          <time>${error.timestamp.toLocaleTimeString()}</time>
          <div>${escapeHtml(formatErrorLine(error))}</div>
        </div>`
      )
      .join('')
  }
  draw()
  onErrorsChanged(draw)
  return section
}

function showMessage(container: HTMLElement, message: string, link?: string) {
  container.querySelector('.success-message')?.remove()
  const box = h('div', { class: 'success-message' }, message)
  if (link) {
    box.append(' ', h('a', { href: link, target: '_blank', rel: 'noopener', text: 'Open' }))
  }
  container.insertBefore(box, container.children[1] ?? null)
  window.setTimeout(() => box.remove(), link ? 30000 : 5000)
}
