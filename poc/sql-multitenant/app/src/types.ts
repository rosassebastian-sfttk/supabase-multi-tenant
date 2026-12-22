export interface ProjectConfig {
  id: string
  label: string
  url: string
  anonKey: string
  bucket: string
}

export type ProjectStatus = 'checking…' | 'signed in' | 'anonymous' | 'unreachable'

export interface SessionInfo {
  userId: string
  email?: string
  /** `role` claim of the access token (viewer, editor, ...). */
  role: string
  /** Access token expiry, in milliseconds since the epoch. */
  expiresAt: number
}
