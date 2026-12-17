import type { ProjectConfig } from './types'
import { getCurrentUser } from './supabase'
import { signUp, signIn, signOut } from './auth'
import { listRecords, insertRecord, updateRecord, deleteRecord, type TenantRecord } from './crud'
import {
  listFiles,
  uploadFile,
  downloadFile,
  getPublicUrl,
  removeFile,
  type StorageFile,
} from './storage'
import { addError, clearErrors, formatError, getErrors, onErrorsChanged } from './errors'
import { testProjectConnection } from './diagnostics'


interface UIState {
  projects: ProjectConfig[]
  selectedProjectId: string | null
  userByProject: Map<string, { id: string; email?: string } | null>
  statusByProject: Map<string, string>
}

const state: UIState = {
  projects: [],
  selectedProjectId: null,
  userByProject: new Map(),
  statusByProject: new Map(),
}

export function initUI(projects: ProjectConfig[]) {
  state.projects = projects
  state.selectedProjectId = projects[0]?.id ?? null
  for (const project of projects) {
    state.statusByProject.set(project.id, 'checking…')
  }
  const app = document.getElementById('app')
  if (!app) return
  app.innerHTML = ''
  app.appendChild(renderApp())
  refreshSessions()
}

function getSelectedProject(): ProjectConfig | null {
  if (!state.selectedProjectId) return null
  return state.projects.find((p) => p.id === state.selectedProjectId) ?? null
}

function renderApp(): HTMLElement {
  const container = document.createElement('div')
  container.appendChild(renderHeader())

  const main = document.createElement('main')

  main.appendChild(renderAuthSection())
  main.appendChild(renderDiagnosticsSection())

  const columns = document.createElement('div')
  columns.className = 'two-column'
  columns.appendChild(renderCrudSection())
  columns.appendChild(renderStorageSection())
  main.appendChild(columns)

  main.appendChild(renderErrorSection())
  container.appendChild(main)

  return container
}

function renderHeader(): HTMLElement {
  const header = document.createElement('header')

  const titleRow = document.createElement('div')
  titleRow.className = 'header-title-row'

  const title = document.createElement('h1')
  title.textContent = 'Supabase Multi-tenant Local App'
  titleRow.appendChild(title)
  header.appendChild(titleRow)

  const tabs = document.createElement('div')
  tabs.className = 'project-tabs'
  for (const project of state.projects) {
    const button = document.createElement('button')
    button.className = 'project-tab'
    if (project.id === state.selectedProjectId) button.classList.add('active')
    const status = state.statusByProject.get(project.id) ?? 'checking…'
    button.innerHTML = `<span>${escapeHtml(project.label)}</span><span class="status">${escapeHtml(status)}</span>`
    button.addEventListener('click', () => {
      state.selectedProjectId = project.id
      rerender()
    })
    tabs.appendChild(button)
  }
  header.appendChild(tabs)

  return header
}

function renderAuthSection(): HTMLElement {
  const section = document.createElement('section')
  section.innerHTML = '<h2>Authentication</h2>'

  const project = getSelectedProject()
  if (!project) {
    section.innerHTML += '<p class="empty-state">No projects configured.</p>'
    return section
  }

  const user = state.userByProject.get(project.id)

  const info = document.createElement('div')
  info.className = 'user-info'
  if (user) {
    info.innerHTML = `<span class="badge">authenticated</span><span>${escapeHtml(user.email ?? user.id)}</span><code>${user.id}</code>`
  } else {
    info.innerHTML = `<span class="badge anon">anonymous</span><span>Not signed in to ${escapeHtml(project.label)}</span>`
  }
  section.appendChild(info)

  if (user) {
    const signOutBtn = document.createElement('button')
    signOutBtn.className = 'secondary'
    signOutBtn.textContent = 'Sign out'
    signOutBtn.addEventListener('click', async () => {
      try {
        const { error } = await signOut(project)
        if (error) throw error
        state.userByProject.set(project.id, null)
        rerender()
      } catch (error) {
        addError(formatError(error), project)
      }
    })
    section.appendChild(signOutBtn)
  } else {
    const form = document.createElement('div')

    const emailRow = document.createElement('div')
    emailRow.className = 'form-row'
    emailRow.innerHTML = '<label for="auth-email">Email</label>'
    const emailInput = document.createElement('input')
    emailInput.type = 'email'
    emailInput.id = 'auth-email'
    emailInput.placeholder = 'user@example.test'
    emailRow.appendChild(emailInput)
    form.appendChild(emailRow)

    const passwordRow = document.createElement('div')
    passwordRow.className = 'form-row'
    passwordRow.innerHTML = '<label for="auth-password">Password</label>'
    const passwordInput = document.createElement('input')
    passwordInput.type = 'password'
    passwordInput.id = 'auth-password'
    passwordInput.placeholder = '••••••••'
    passwordRow.appendChild(passwordInput)
    form.appendChild(passwordRow)

    const actions = document.createElement('div')
    actions.className = 'form-row'

    const signUpBtn = document.createElement('button')
    signUpBtn.textContent = 'Sign up'
    signUpBtn.addEventListener('click', async () => {
      try {
        const { error } = await signUp(project, {
          email: emailInput.value,
          password: passwordInput.value,
        })
        if (error) throw error
        showMessage(section, 'Sign-up successful. You can now sign in.')
      } catch (error) {
        addError(formatError(error), project)
        rerenderErrors()
      }
    })
    actions.appendChild(signUpBtn)

    const signInBtn = document.createElement('button')
    signInBtn.textContent = 'Sign in'
    signInBtn.addEventListener('click', async () => {
      try {
        const { data, error } = await signIn(project, {
          email: emailInput.value,
          password: passwordInput.value,
        })
        if (error) throw error
        state.userByProject.set(project.id, data.user)
        rerender()
      } catch (error) {
        addError(formatError(error), project)
        rerenderErrors()
      }
    })
    actions.appendChild(signInBtn)

    form.appendChild(actions)
    section.appendChild(form)

    const hint = document.createElement('p')
    hint.className = 'hint'
    hint.textContent = 'Pre-created users for Storage tests are listed in the README.'
    section.appendChild(hint)
  }

  return section
}

function renderDiagnosticsSection(): HTMLElement {
  const section = document.createElement('section')
  section.innerHTML = '<h2>Connection diagnostics</h2>'

  const project = getSelectedProject()
  if (!project) {
    section.innerHTML += '<p class="empty-state">No project selected.</p>'
    return section
  }

  const info = document.createElement('p')
  info.className = 'hint'
  info.innerHTML = `Testing against <code>${escapeHtml(project.url)}</code>`
  section.appendChild(info)

  const result = document.createElement('div')
  result.className = 'diagnostic-result'
  section.appendChild(result)

  const testBtn = document.createElement('button')
  testBtn.className = 'secondary'
  testBtn.textContent = 'Test connection'
  testBtn.addEventListener('click', async () => {
    result.textContent = 'Testing…'
    result.className = 'diagnostic-result'
    const results = await testProjectConnection(project)
    result.innerHTML = results
      .map((r) => {
        const icon = r.ok ? '✅' : '❌'
        const detail = r.error ? ` (${escapeHtml(r.error)})` : r.status ? ` (HTTP ${r.status})` : ''
        return `<div>${icon} <strong>${escapeHtml(r.endpoint)}</strong>${detail}</div>`
      })
      .join('')
    const allOk = results.every((r) => r.ok)
    result.className = `diagnostic-result ${allOk ? 'success' : 'error'}`
  })
  section.appendChild(testBtn)

  return section
}

function renderCrudSection(): HTMLElement {
  const section = document.createElement('section')
  section.innerHTML = '<h2>CRUD Test Records</h2>'

  const project = getSelectedProject()
  if (!project) {
    section.innerHTML += '<p class="empty-state">No project selected.</p>'
    return section
  }

  const user = state.userByProject.get(project.id)
  if (!user) {
    section.innerHTML += '<p class="empty-state">Sign in to create and view records.</p>'
    return section
  }

  const form = document.createElement('div')

  const payloadRow = document.createElement('div')
  payloadRow.className = 'form-row'
  payloadRow.innerHTML = '<label for="record-payload">Payload</label>'
  const payloadInput = document.createElement('input')
  payloadInput.type = 'text'
  payloadInput.id = 'record-payload'
  payloadInput.placeholder = 'Record content'
  payloadRow.appendChild(payloadInput)
  form.appendChild(payloadRow)

  const createBtn = document.createElement('button')
  createBtn.textContent = 'Create record'
  createBtn.addEventListener('click', async () => {
    if (!user) return
    try {
      const { data, error } = await insertRecord(project, payloadInput.value, user.id)
      if (error) throw error
      payloadInput.value = ''
      showMessage(section, `Created record ${data?.id ?? ''}`)
      await refreshCrudTable(tableBody, project)
    } catch (error) {
      addError(formatError(error), project)
      rerenderErrors()
    }
  })
  form.appendChild(createBtn)
  section.appendChild(form)

  const table = document.createElement('table')
  table.innerHTML = '<thead><tr><th>Payload</th><th>Project</th><th>Owner</th><th>Actions</th></tr></thead>'
  const tableBody = document.createElement('tbody')
  table.appendChild(tableBody)
  section.appendChild(table)

  refreshCrudTable(tableBody, project)

  return section
}

async function refreshCrudTable(body: HTMLTableSectionElement, project: ProjectConfig) {
  body.innerHTML = '<tr><td colspan="4" class="empty-state">Loading…</td></tr>'
  try {
    const { data, error } = await listRecords(project)
    if (error) throw error
    body.innerHTML = ''
    if (!data || data.length === 0) {
      body.innerHTML = '<tr><td colspan="4" class="empty-state">No records found.</td></tr>'
      return
    }
    for (const record of data as TenantRecord[]) {
      const row = document.createElement('tr')
      row.innerHTML = `
        <td>${escapeHtml(record.payload)}</td>
        <td><code>${escapeHtml(record.project_id)}</code></td>
        <td><code>${escapeHtml(record.owner_id)}</code></td>
      `
      const actions = document.createElement('td')
      actions.className = 'actions'

      const updateBtn = document.createElement('button')
      updateBtn.className = 'secondary'
      updateBtn.textContent = 'Edit'
      updateBtn.addEventListener('click', async () => {
        const newPayload = prompt('New payload:', record.payload)
        if (newPayload === null) return
        try {
          const { error } = await updateRecord(project, record.id, newPayload)
          if (error) throw error
          await refreshCrudTable(body, project)
        } catch (error) {
          addError(formatError(error), project)
          rerenderErrors()
        }
      })
      actions.appendChild(updateBtn)

      const deleteBtn = document.createElement('button')
      deleteBtn.className = 'danger'
      deleteBtn.textContent = 'Delete'
      deleteBtn.addEventListener('click', async () => {
        if (!confirm('Delete this record?')) return
        try {
          const { error } = await deleteRecord(project, record.id)
          if (error) throw error
          await refreshCrudTable(body, project)
        } catch (error) {
          addError(formatError(error), project)
          rerenderErrors()
        }
      })
      actions.appendChild(deleteBtn)

      row.appendChild(actions)
      body.appendChild(row)
    }
  } catch (error) {
    body.innerHTML = `<tr><td colspan="4" class="empty-state">Error: ${escapeHtml(formatError(error))}</td></tr>`
  }
}

function renderStorageSection(): HTMLElement {
  const section = document.createElement('section')
  section.innerHTML = '<h2>Storage</h2>'

  const project = getSelectedProject()
  if (!project) {
    section.innerHTML += '<p class="empty-state">No project selected.</p>'
    return section
  }

  const user = state.userByProject.get(project.id)
  if (!user) {
    section.innerHTML += '<p class="empty-state">Sign in to use Storage.</p>'
    return section
  }

  const uploadForm = document.createElement('div')

  const fileRow = document.createElement('div')
  fileRow.className = 'form-row'
  fileRow.innerHTML = '<label for="storage-file">File</label>'
  const fileInput = document.createElement('input')
  fileInput.type = 'file'
  fileInput.id = 'storage-file'
  fileRow.appendChild(fileInput)
  uploadForm.appendChild(fileRow)

  const pathRow = document.createElement('div')
  pathRow.className = 'form-row'
  pathRow.innerHTML = '<label for="storage-path">Path</label>'
  const pathInput = document.createElement('input')
  pathInput.type = 'text'
  pathInput.id = 'storage-path'
  pathInput.placeholder = 'folder/file.txt'
  pathRow.appendChild(pathInput)
  uploadForm.appendChild(pathRow)

  const uploadBtn = document.createElement('button')
  uploadBtn.textContent = 'Upload / Replace'
  uploadBtn.addEventListener('click', async () => {
    const file = fileInput.files?.[0]
    if (!file) return
    const path = pathInput.value || file.name
    try {
      const { data, error } = await uploadFile(project, path, file, { upsert: true })
      if (error) throw error
      showMessage(section, `Uploaded ${data?.path ?? path}`)
      fileInput.value = ''
      await refreshStorageTable(tableBody, project)
    } catch (error) {
      addError(formatError(error), project)
      rerenderErrors()
    }
  })
  uploadForm.appendChild(uploadBtn)
  section.appendChild(uploadForm)

  const listBtn = document.createElement('button')
  listBtn.className = 'secondary'
  listBtn.textContent = 'Refresh file list'
  listBtn.addEventListener('click', () => refreshStorageTable(tableBody, project))
  section.appendChild(listBtn)

  const table = document.createElement('table')
  table.innerHTML = '<thead><tr><th>Name</th><th>Size</th><th>Actions</th></tr></thead>'
  const tableBody = document.createElement('tbody')
  table.appendChild(tableBody)
  section.appendChild(table)

  refreshStorageTable(tableBody, project)

  return section
}

async function refreshStorageTable(body: HTMLTableSectionElement, project: ProjectConfig) {
  body.innerHTML = '<tr><td colspan="3" class="empty-state">Loading…</td></tr>'
  try {
    const { data, error } = await listFiles(project)
    if (error) throw error
    body.innerHTML = ''
    if (!data || data.length === 0) {
      body.innerHTML = '<tr><td colspan="3" class="empty-state">No files found.</td></tr>'
      return
    }
    for (const file of data as StorageFile[]) {
      const row = document.createElement('tr')
      row.innerHTML = `
        <td>${escapeHtml(file.name)}</td>
        <td>${file.metadata?.size ?? '-'}</td>
      `
      const actions = document.createElement('td')
      actions.className = 'actions'

      const downloadBtn = document.createElement('button')
      downloadBtn.className = 'secondary'
      downloadBtn.textContent = 'Download'
      downloadBtn.addEventListener('click', async () => {
        try {
          const { data: blob, error: downloadError } = await downloadFile(project, file.name)
          if (downloadError) throw downloadError
          if (!blob) throw new Error('No file data returned')
          const url = URL.createObjectURL(blob)
          const a = document.createElement('a')
          a.href = url
          a.download = file.name
          a.click()
          URL.revokeObjectURL(url)
        } catch (error) {
          addError(formatError(error), project)
          rerenderErrors()
        }
      })
      actions.appendChild(downloadBtn)

      const publicBtn = document.createElement('button')
      publicBtn.className = 'secondary'
      publicBtn.textContent = 'Public URL'
      publicBtn.addEventListener('click', () => {
        const { data } = getPublicUrl(project, file.name)
        alert(data.publicUrl)
      })
      actions.appendChild(publicBtn)

      const deleteBtn = document.createElement('button')
      deleteBtn.className = 'danger'
      deleteBtn.textContent = 'Delete'
      deleteBtn.addEventListener('click', async () => {
        if (!confirm(`Delete ${file.name}?`)) return
        try {
          const { error } = await removeFile(project, file.name)
          if (error) throw error
          await refreshStorageTable(body, project)
        } catch (error) {
          addError(formatError(error), project)
          rerenderErrors()
        }
      })
      actions.appendChild(deleteBtn)

      row.appendChild(actions)
      body.appendChild(row)
    }
  } catch (error) {
    body.innerHTML = `<tr><td colspan="3" class="empty-state">Error: ${escapeHtml(formatError(error))}</td></tr>`
  }
}

function renderErrorSection(): HTMLElement {
  const section = document.createElement('section')
  section.innerHTML = '<h2>Errors</h2>'

  const clearBtn = document.createElement('button')
  clearBtn.className = 'secondary'
  clearBtn.textContent = 'Clear errors'
  clearBtn.addEventListener('click', () => {
    clearErrors()
    rerenderErrors()
  })
  section.appendChild(clearBtn)

  const log = document.createElement('div')
  log.className = 'error-log'
  log.id = 'error-log'
  section.appendChild(log)

  renderErrors(log)
  onErrorsChanged(() => renderErrors(log))

  return section
}

function renderErrors(container: HTMLElement) {
  const errors = getErrors()
  if (errors.length === 0) {
    container.innerHTML = '<p class="empty-state">No errors yet.</p>'
    return
  }
  container.innerHTML = errors
    .map(
      (error) => `
        <div class="error-item">
          <time>${error.timestamp.toLocaleTimeString()}</time>
          <div>${escapeHtml(error.message)}</div>
        </div>
      `
    )
    .join('')
}

function rerender() {
  const app = document.getElementById('app')
  if (!app) return
  app.innerHTML = ''
  app.appendChild(renderApp())
}

function rerenderErrors() {
  const log = document.getElementById('error-log')
  if (log) renderErrors(log)
}

async function refreshSessions() {
  for (const project of state.projects) {
    try {
      const user = await getCurrentUser(project)
      state.userByProject.set(project.id, user)
      state.statusByProject.set(project.id, user ? 'signed in' : 'anonymous')
    } catch {
      state.userByProject.set(project.id, null)
      state.statusByProject.set(project.id, 'unreachable')
    }
  }
  rerender()
}

function showMessage(container: HTMLElement, message: string) {
  const existing = container.querySelector('.success-message')
  if (existing) existing.remove()
  const div = document.createElement('div')
  div.className = 'success-message'
  div.textContent = message
  container.insertBefore(div, container.children[1] ?? null)
  setTimeout(() => div.remove(), 4000)
}

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;')
}


