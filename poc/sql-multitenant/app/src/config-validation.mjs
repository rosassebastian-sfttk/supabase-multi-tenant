const projectIdPattern = /^[a-z0-9]+(?:-[a-z0-9]+)*$/
const bucketPattern = /^[a-z0-9][a-z0-9._-]{0,62}$/
const projectFields = new Set(['id', 'label', 'url', 'anonKey', 'bucket'])

function publicKey(value) {
  if (/^sb_secret_/i.test(value) || /service[_ -]?role/i.test(value)) return false
  if (/^sb_publishable_[A-Za-z0-9_-]{20,}$/.test(value)) return true

  const parts = value.split('.')
  if (parts.length !== 3) return false

  try {
    const payload = JSON.parse(atob(parts[1].replace(/-/g, '+').replace(/_/g, '/')))
    return payload && typeof payload === 'object' && payload.role === 'anon'
  } catch {
    return false
  }
}

export function validateProjects(value) {
  if (!Array.isArray(value)) throw new Error('Invalid projects.json: expected an array')
  if (value.length > 100)
    throw new Error('Invalid projects.json: at most 100 projects are supported')

  const ids = new Set()

  return value.map((item, index) => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      throw new Error(`Invalid project at index ${index}`)
    }

    if (Object.keys(item).some((key) => !projectFields.has(key))) {
      throw new Error(`Project at index ${index} contains an unsupported field`)
    }

    const { id, label, url: inputUrl, anonKey, bucket } = item
    if (typeof id !== 'string' || !projectIdPattern.test(id)) {
      throw new Error(`Project at index ${index} has an invalid ID`)
    }
    if (ids.has(id)) throw new Error(`Duplicate project ID: ${id}`)
    ids.add(id)
    if (typeof label !== 'string' || !label.trim() || label.length > 80) {
      throw new Error(`Project ${id} has an invalid label`)
    }
    if (typeof inputUrl !== 'string' || !inputUrl.trim()) {
      throw new Error(`Project ${id} has an invalid URL`)
    }

    let url
    try {
      url = new URL(inputUrl)
    } catch {
      throw new Error(`Project ${id} has an invalid URL`)
    }

    const isLocalHost =
      ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname) ||
      url.hostname.endsWith('.localhost')
    if (!['http:', 'https:'].includes(url.protocol) || (url.protocol === 'http:' && !isLocalHost)) {
      throw new Error(`Project ${id} must use HTTPS, or HTTP on a loopback hostname`)
    }
    if (url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
      throw new Error(`Project ${id} URL must contain only the project origin`)
    }
    if (typeof anonKey !== 'string' || !publicKey(anonKey)) {
      throw new Error(`Project ${id} requires a public anon or publishable API key`)
    }
    if (typeof bucket !== 'string' || !bucketPattern.test(bucket)) {
      throw new Error(`Project ${id} has an invalid Storage bucket`)
    }

    return { id, label: label.trim(), url: url.origin, anonKey, bucket }
  })
}

export function isPermissionError(error) {
  if (!error || typeof error !== 'object') return false

  const item = error
  const status = Number(item.status ?? item.statusCode)
  const message = typeof item.message === 'string' ? item.message.toLowerCase() : ''
  if (item.name === 'PermissionDeniedError' || item.code === '42501' || status === 403) return true
  if (status === 401) return false
  return /accessdenied|permission denied|row-level security|not authorized|forbidden|object not found/.test(
    message
  )
}

export function sanitizeDiagnostic(value) {
  return String(value)
    .replace(/\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b/g, '[redacted token]')
    .replace(/\bsb_(?:secret|publishable)_[A-Za-z0-9_-]+\b/gi, '[redacted API key]')
    .replace(/\bBearer\s+[^\s,;]+/gi, 'Bearer [redacted]')
    .replace(
      /\b(password|service[_ -]?role|authorization)\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;]+)/gi,
      '$1=[redacted]'
    )
}
