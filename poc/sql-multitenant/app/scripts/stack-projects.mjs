/**
 * Reads the projects that exist in the stack by running ../scripts/export_public_projects.py.
 * Shared by generate-config.mjs (public data only) and ensure-test-users.mjs (adds service keys,
 * kept in memory and never written to a file).
 */
import { execFileSync } from 'node:child_process'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { readFileSync } from 'node:fs'
import { sanitizeDiagnostic } from '../src/config-validation.mjs'

const appDir = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const projectDir = resolve(appDir, '..')
const script = resolve(projectDir, 'scripts', 'export_public_projects.py')

// Windows usually has `python` or `py`, Linux and macOS `python3`. Set PYTHON to force one.
const candidates = process.env.PYTHON ? [process.env.PYTHON] : ['python3', 'python', 'py']

export function listStackProjects() {
  const args = [script]
  let lastError
  for (const command of candidates) {
    try {
      const output = execFileSync(command, args, {
        cwd: projectDir,
        encoding: 'utf8',
        stdio: ['ignore', 'pipe', 'pipe'],
      })
      return JSON.parse(output)
    } catch (error) {
      if (error && error.code === 'ENOENT') {
        lastError = error
        continue
      }
      const detail = error && error.stderr ? String(error.stderr).trim() : String(error)
      throw new Error(
        `Could not list the stack projects: ${sanitizeDiagnostic(detail)}\nRun "./scripts/full-stack.sh env" if .env.dev is missing.`
      )
    }
  }
  throw new Error(
    `Python was not found (tried ${candidates.join(', ')}). Install Python 3 or set PYTHON. ${lastError ?? ''}`
  )
}

/** Read one service key from ignored local stack files without sending it through child-process output. */
export function loadLocalServiceKey(projectId) {
  if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(projectId)) {
    throw new Error('Invalid local project ID')
  }

  let key
  if (projectId === 'poc-a' || projectId === 'poc-b') {
    const suffix = projectId === 'poc-a' ? 'A' : 'B'
    const envFile = readFileSync(join(projectDir, '.env.dev'), 'utf8')
    key = envFile
      .split(/\r?\n/)
      .map((line) => line.trim())
      .find((line) => line.startsWith(`TENANT_${suffix}_SERVICE_ROLE_KEY=`))
      ?.slice(`TENANT_${suffix}_SERVICE_ROLE_KEY=`.length)
  } else {
    const credentialPath = join(projectDir, '.projects', 'secrets', `${projectId}.json`)
    const credentials = JSON.parse(readFileSync(credentialPath, 'utf8'))
    const prefix = `TENANT_${projectId.replaceAll('-', '_').toUpperCase()}`
    key = credentials[`${prefix}_SERVICE_ROLE_KEY`]
  }

  if (typeof key !== 'string' || !key.trim()) {
    throw new Error(`Missing local service key for ${projectId}`)
  }
  return key.trim()
}
