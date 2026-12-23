import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import { existsSync } from 'node:fs'
import { createServer } from 'node:net'
import { resolve } from 'node:path'

const PANEL_DIR = resolve(__dirname, '../..')
const HARNESS = resolve(__dirname, 'contract_server.py')

/** The Python that has the Admin API dependencies (requirements-admin.lock), or null. */
export function findPython(): string | null {
  const candidates = [
    process.env.ADMIN_PANEL_PYTHON,
    resolve(PANEL_DIR, '../.venv-admin/bin/python'),
    resolve(PANEL_DIR, '../.venv-admin/Scripts/python.exe'),
    'python3',
    'python',
  ].filter((candidate): candidate is string => Boolean(candidate))
  for (const candidate of candidates) {
    if (candidate.includes('/') || candidate.includes('\\')) {
      if (!existsSync(candidate)) continue
    }
    const probe = spawnSync(candidate, ['-c', 'import fastapi, uvicorn, argon2'], { stdio: 'ignore' })
    if (probe.status === 0) return candidate
  }
  return null
}

export function freePort(): Promise<number> {
  return new Promise((resolvePort, reject) => {
    const server = createServer()
    server.listen(0, '127.0.0.1', () => {
      const address = server.address()
      server.close(() => (typeof address === 'object' && address ? resolvePort(address.port) : reject(new Error('no port'))))
    })
    server.on('error', reject)
  })
}

export interface RunningApi {
  url: string
  port: number
  stateDir: string | undefined
  stop: () => Promise<void>
}

export interface StartOptions {
  python: string
  origin?: string
  ttlSeconds?: number
  stepDelay?: number
  stateDir?: string
  port?: number
}

export async function startAdminApi(options: StartOptions): Promise<RunningApi> {
  const port = options.port ?? (await freePort())
  const args = [
    HARNESS,
    '--port',
    String(port),
    '--origin',
    options.origin ?? 'http://127.0.0.1:5173',
    '--ttl',
    String(options.ttlSeconds ?? 8 * 60 * 60),
    '--step-delay',
    String(options.stepDelay ?? 0.15),
    ...(options.stateDir ? ['--state-dir', options.stateDir] : []),
  ]
  const child: ChildProcess = spawn(options.python, args, { stdio: ['ignore', 'ignore', 'pipe'] })
  let stderr = ''
  child.stderr?.on('data', (chunk) => {
    stderr += String(chunk)
  })

  const url = `http://127.0.0.1:${port}`
  const deadline = Date.now() + 25_000
  for (;;) {
    if (child.exitCode !== null) throw new Error(`Admin API test server exited early:\n${stderr}`)
    try {
      const response = await fetch(`${url}/openapi.json`)
      if (response.ok) break
    } catch {
      // not listening yet
    }
    if (Date.now() > deadline) {
      child.kill()
      throw new Error(`Admin API test server did not start:\n${stderr}`)
    }
    await new Promise((r) => setTimeout(r, 150))
  }

  return {
    url,
    port,
    stateDir: options.stateDir,
    stop: () =>
      new Promise<void>((resolveStop) => {
        if (child.exitCode !== null) return resolveStop()
        child.once('exit', () => resolveStop())
        child.kill('SIGTERM')
        setTimeout(() => child.kill('SIGKILL'), 3000).unref()
      }),
  }
}
