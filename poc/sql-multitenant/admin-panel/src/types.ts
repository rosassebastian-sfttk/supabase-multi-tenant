import type { ProjectState } from './contract'

export interface ProjectProgress {
  completed_steps: string[]
  total_steps: number
}

/** `ProjectView` of the Admin API contract. */
export interface ProjectView {
  id: string
  name: string
  state: ProjectState
  progress: ProjectProgress
  api_url: string | null
  anon_key: string | null
  error: string | null
}

/** `SessionView` of the Admin API contract. */
export interface SessionView {
  admin: { username: string }
  expires_at: string
  csrf_token: string
}

export interface CreateProjectInput {
  id: string
  name: string
}

export type CreateOutcome = 'accepted' | 'already-ready'
