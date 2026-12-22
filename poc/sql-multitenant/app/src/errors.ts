import type { ProjectConfig } from './types'
import { isPermissionError, sanitizeDiagnostic } from './config-validation.mjs'

export type ErrorKind = 'permission' | 'auth' | 'network' | 'other'

export interface AppError {
  message: string
  kind: ErrorKind
  operation?: string
  code?: string
  status?: number
  project?: Pick<ProjectConfig, 'id' | 'label'>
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
export function describeError(
  error: unknown
): Pick<AppError, 'message' | 'kind' | 'code' | 'status'> {
  if (typeof error === 'string') return { message: sanitizeDiagnostic(error), kind: 'other' }
  if (!error || typeof error !== 'object') return { message: 'Unknown error', kind: 'other' }

  const item = error as ErrorLike
  const message = sanitizeDiagnostic(
    typeof item.message === 'string' && item.message ? item.message : 'Unknown error'
  )
  const code = typeof item.code === 'string' ? item.code : undefined
  const status = toNumber(item.status) ?? toNumber(item.statusCode)
  const lower = message.toLowerCase()

  if (item.name === 'PermissionDeniedError' || isPermissionError(error)) {
    const permissionMessage = lower.includes('object not found')
      ? `${message}. Check that the file exists and that this user has bucket membership.`
      : message
    return { message: permissionMessage, kind: 'permission', code, status }
  }
  if (
    status === 401 ||
    lower.includes('invalid login') ||
    lower.includes('jwt') ||
    lower.includes('refresh token') ||
    lower.includes('already registered') ||
    lower.includes('email not confirmed')
  ) {
    return { message, kind: 'auth', code, status }
  }
  if (
    lower.includes('failed to fetch') ||
    lower.includes('networkerror') ||
    lower.includes('network request failed') ||
    lower.includes('load failed') ||
    lower.includes('abort')
  ) {
    return {
      message: `${message}. Check that the local stack is running and that *.localhost resolves to 127.0.0.1.`,
      kind: 'network',
      code,
      status,
    }
  }
  return { message, kind: 'other', code, status }
}

/** Records an error for the Errors panel. `operation` says what the user was doing. */
export function reportError(error: unknown, project?: ProjectConfig, operation?: string): AppError {
  const described = describeError(error)
  const entry: AppError = {
    ...described,
    operation: operation ? sanitizeDiagnostic(operation) : undefined,
    project: project ? { id: project.id, label: project.label } : undefined,
    timestamp: new Date(),
  }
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
