import type { ProjectConfig } from './types'
import { getClient } from './supabase'

export interface AuthCredentials {
  email: string
  password: string
}

export async function signUp(project: ProjectConfig, credentials: AuthCredentials) {
  return getClient(project).auth.signUp({
    email: credentials.email,
    password: credentials.password,
  })
}

export async function signIn(project: ProjectConfig, credentials: AuthCredentials) {
  return getClient(project).auth.signInWithPassword({
    email: credentials.email,
    password: credentials.password,
  })
}

export async function signOut(project: ProjectConfig) {
  return getClient(project).auth.signOut()
}

/** Gets a new access token now. A role change or a ban only applies after a refresh. */
export async function refreshSession(project: ProjectConfig) {
  return getClient(project).auth.refreshSession()
}
