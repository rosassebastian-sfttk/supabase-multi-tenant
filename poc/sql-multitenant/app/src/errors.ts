import type { ProjectConfig } from './types'

export type ErrorKind = 'permission' | 'auth' | 'network' | 'other'

export interface AppError {
  message: string
  kind: ErrorKind
  operation?: string
  code?: string
  status?: number
  project?: ProjectConfig
  timestamp: Date
}

/**
 * Thrown by the app when an operation "succeeds" but changed nothing. Row Level Security
 * hides rows instead of failing: a DELETE or UPDATE on a row you cannot touch returns
 * success with zero rows, and Storage `remove` returns an empty list.
 */
export class PermissionDeniedError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'PermissionDeniedError'
  }
}

interface ErrorLike {
  message?: unknown
  code?: unknown
  status?: unknown
  statusCode?: unknown
  details?: unknown
  hint?: unknown
  name?: unknown
}

const errors: AppError[] = []
const listeners = new Set<() => void>()

export function onErrorsChanged(listener: () => void): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function getErrors(): AppError[] {
  return [...errors]
}

export function clearErrors(): void {
  errors.length = 0
  listeners.forEach((listener) => listener())
}

function toNumber(value: unknown): number | undefined {
  const parsed = typeof value === 'string' ? Number(value) : value
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : undefined
}

/** Turns an SDK error (PostgREST, Storage, Auth, network, or this app) into a readable record. */
export function describeError(error: unknown): Pick<AppError, 'message' | 'kind' | 'code' | 'status'> {
  if (typeof error === 'string') return { message: error, kind: 'other' }
  if (!error || typeof error !== 'object') return { message: 'Unknown error', kind: 'other' }

  const item = error as ErrorLike
  const message = typeof item.message === 'string' && item.message ? item.message : 'Unknown error'
  const code = typeof item.code === 'string' ? item.code : undefined
  const status = toNumber(item.status) ?? toNumber(item.statusCode)
  const lower = message.toLowerCase()
  const details = typeof item.details === 'string' && item.details ? ` — ${item.details}` : ''
  const hint = typeof item.hint === 'string' && item.hint ? ` (hint: ${item.hint})` : ''

  if (item.name === 'PermissionDeniedError' || code === '42501' || lower.includes('row-level security') ||
      lower.includes('permission denied') || lower.includes('not authorized') || lower.includes('unauthorized') ||
      status === 403) {
    return { message: `${message}${details}${hint}`, kind: 'permission', code, status }
  }
  if (status === 401 || lower.includes('invalid login') || lower.includes('jwt') || lower.includes('refresh token') ||
      lower.includes('already registered') || lower.includes('email not confirmed')) {
    return { message: `${message}${details}${hint}`, kind: 'auth', code, status }
  }
  if (lower.includes('failed to fetch') || lower.includes('networkerror') || lower.includes('network request failed') ||
      lower.includes('load failed') || lower.includes('abort')) {
    return {
      message: `${message}. Check that the local stack is running and that *.localhost resolves to 127.0.0.1.`,
      kind: 'network',
      code,
      status,
    }
  }
  return { message: `${message}${details}${hint}`, kind: 'other', code, status }
}

/** Records an error for the Errors panel. `operation` says what the user was doing. */
export function reportError(error: unknown, project?: ProjectConfig, operation?: string): AppError {
  const described = describeError(error)
  const entry: AppError = { ...described, operation, project, timestamp: new Date() }
  errors.unshift(entry)
  // Keep only the most recent 30 errors.
  if (errors.length > 30) errors.length = 30
  listeners.forEach((listener) => listener())
  return entry
}

export function formatErrorLine(error: AppError): string {
  const head = [
    error.project ? `[${error.project.label}]` : '',
    error.operation ? `${error.operation}:` : '',
    error.kind === 'permission' ? 'PERMISSION DENIED —' : '',
  ]
    .filter(Boolean)
    .join(' ')
  const meta: string[] = []
  if (error.status !== undefined) meta.push(`HTTP ${error.status}`)
  if (error.code) meta.push(`code ${error.code}`)
  return `${head} ${error.message}${meta.length ? ` (${meta.join(', ')})` : ''}`.trim()
}
