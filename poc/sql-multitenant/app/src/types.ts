export interface ProjectConfig {
  id: string
  label: string
  url: string
  anonKey: string
  bucket: string
}

export interface StoredSession {
  access_token: string
  refresh_token: string
  user: {
    id: string
    email?: string
  }
}

export interface AppState {
  projects: ProjectConfig[]
  selectedProjectId: string | null
  errors: string[]
}
