import type { ProjectConfig } from './types'
import { getClient } from './supabase'

export interface AuthCredentials {
  email: string
  password: string
}

export async function signUp(project: ProjectConfig, credentials: AuthCredentials) {
  const client = getClient(project)
  return client.auth.signUp({
    email: credentials.email,
    password: credentials.password,
  })
}

export async function signIn(project: ProjectConfig, credentials: AuthCredentials) {
  const client = getClient(project)
  return client.auth.signInWithPassword({
    email: credentials.email,
    password: credentials.password,
  })
}

export async function signOut(project: ProjectConfig) {
  const client = getClient(project)
  return client.auth.signOut()
}

export async function getSession(project: ProjectConfig) {
  const client = getClient(project)
  const { data, error } = await client.auth.getSession()
  return { session: data.session, error }
}
