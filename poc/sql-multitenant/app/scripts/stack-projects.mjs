/**
 * Reads the projects that exist in the stack by running ../scripts/export_public_projects.py.
 * Shared by generate-config.mjs (public data only) and ensure-test-users.mjs (adds service keys,
 * kept in memory and never written to a file).
 */
import { execFileSync } from 'node:child_process'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const projectDir = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..')
const script = resolve(projectDir, 'scripts', 'export_public_projects.py')

// Windows usually has `python` or `py`, Linux and macOS `python3`. Set PYTHON to force one.
const candidates = process.env.PYTHON ? [process.env.PYTHON] : ['python3', 'python', 'py']

export function listStackProjects({ withServiceKeys = false } = {}) {
  const args = [script, ...(withServiceKeys ? ['--with-service-keys'] : [])]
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
      throw new Error(`Could not list the stack projects: ${detail}\nRun "./scripts/full-stack.sh env" if .env.dev is missing.`)
    }
  }
  throw new Error(`Python was not found (tried ${candidates.join(', ')}). Install Python 3 or set PYTHON. ${lastError ?? ''}`)
}
