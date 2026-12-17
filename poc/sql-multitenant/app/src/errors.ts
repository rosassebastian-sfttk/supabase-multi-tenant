import type { ProjectConfig } from './types'

export interface AppError {
  message: string
  project?: ProjectConfig
  timestamp: Date
}

const errors: AppError[] = []
const listeners = new Set<() => void>()

export function onErrorsChanged(listener: () => void) {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

export function getErrors(): AppError[] {
  return [...errors]
}

export function clearErrors(): void {
  errors.length = 0
  listeners.forEach((listener) => listener())
}

export function addError(message: string, project?: ProjectConfig): void {
  const prefix = project ? `[${project.label}] ` : ''
  errors.unshift({
    message: `${prefix}${message}`,
    project,
    timestamp: new Date(),
  })
  // Keep only the most recent 20 errors.
  if (errors.length > 20) errors.length = 20
  listeners.forEach((listener) => listener())
}

export function formatError(error: unknown): string {
  if (error instanceof Error) {
    const message = error.message.toLowerCase()
    if (message.includes('networkerror') || message.includes('fetch')) {
      return `${error.message}. Verify that the local stack is running and that *.localhost resolves to 127.0.0.1.`
    }
    return error.message
  }
  if (typeof error === 'string') return error
  try {
    return JSON.stringify(error)
  } catch {
    return 'Unknown error'
  }
}
