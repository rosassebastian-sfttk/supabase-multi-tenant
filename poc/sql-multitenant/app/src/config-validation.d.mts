import type { ProjectConfig } from './types'

export function validateProjects(value: unknown): ProjectConfig[]
export function isPermissionError(error: unknown): boolean
export function sanitizeDiagnostic(value: unknown): string
