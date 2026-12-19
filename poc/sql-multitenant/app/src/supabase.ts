import { createClient, SupabaseClient } from '@supabase/supabase-js'
import type { ProjectConfig, SessionInfo } from './types'

const clients = new Map<string, SupabaseClient>()

/** One client per project, each with its own storage key, so sessions never mix. */
export function getClient(project: ProjectConfig): SupabaseClient {
  let client = clients.get(project.id)
  if (!client) {
    client = createClient(project.url, project.anonKey, {
      auth: {
        autoRefreshToken: true,
        persistSession: true,
        detectSessionInUrl: false,
        storageKey: `sb-session-${project.id}`,
      },
    })
    clients.set(project.id, client)
  }
  return client
}

export function decodeJwtPayload(token: string): Record<string, unknown> {
  try {
    const payload = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
    return JSON.parse(atob(payload.padEnd(Math.ceil(payload.length / 4) * 4, '=')))
  } catch {
    return {}
  }
}

export function sessionInfoFrom(session: {
  access_token: string
  expires_at?: number
  user: { id: string; email?: string }
} | null): SessionInfo | null {
  if (!session) return null
  const claims = decodeJwtPayload(session.access_token)
  const exp = typeof claims.exp === 'number' ? claims.exp : session.expires_at ?? 0
  return {
    userId: session.user.id,
    email: session.user.email,
    role: typeof claims.role === 'string' ? claims.role : 'unknown',
    expiresAt: exp * 1000,
  }
}

/** True when the project answers HTTP at all (even 401), false when the connection fails. */
export async function isReachable(project: ProjectConfig, timeoutMs = 4000): Promise<boolean> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    await fetch(`${project.url}/rest/v1/tenant_probe?select=project_id&limit=1`, {
      signal: controller.signal,
      headers: { apikey: project.anonKey },
    })
    return true
  } catch {
    return false
  } finally {
    clearTimeout(timer)
  }
}

/** Reads the stored session locally, then confirms it with the project's Auth. */
export async function getCurrentSession(project: ProjectConfig): Promise<SessionInfo | null> {
  const client = getClient(project)
  const { data } = await client.auth.getSession()
  if (!data.session) return null
  const { data: userData, error } = await client.auth.getUser()
  if (error || !userData.user) {
    // Auth answered and rejected the stored token (revoked, expired, user deleted): drop it locally.
    const status = (error as { status?: number } | null)?.status
    if (typeof status === 'number' && status >= 400 && status < 500) {
      await client.auth.signOut({ scope: 'local' })
    }
    return null
  }
  return sessionInfoFrom(data.session)
}

/** Calls `listener` for every auth change of this project's client; returns the unsubscribe function. */
export function watchAuth(
  project: ProjectConfig,
  listener: (event: string, session: SessionInfo | null) => void,
): () => void {
  const { data } = getClient(project).auth.onAuthStateChange((event, session) => {
    // Never call another Supabase method inside this callback; defer instead.
    setTimeout(() => listener(event, sessionInfoFrom(session)), 0)
  })
  return () => data.subscription.unsubscribe()
}
