import { createClient, SupabaseClient } from '@supabase/supabase-js'
import type { ProjectConfig } from './types'

const clients = new Map<string, SupabaseClient>()

export function getClient(project: ProjectConfig): SupabaseClient {
  if (!clients.has(project.id)) {
    const client = createClient(project.url, project.anonKey, {
      auth: {
        autoRefreshToken: true,
        persistSession: true,
        detectSessionInUrl: false,
        storageKey: `sb-session-${project.id}`,
      },
      realtime: {
        params: { eventsPerSecond: 10 },
      },
    })
    clients.set(project.id, client)
  }
  return clients.get(project.id)!
}

export async function getCurrentUser(project: ProjectConfig, timeoutMs = 5000) {
  const client = getClient(project)
  const timeout = new Promise<never>((_, reject) =>
    setTimeout(() => reject(new Error('timeout')), timeoutMs)
  )
  try {
    const result = await Promise.race([client.auth.getUser(), timeout])
    if (result.error) return null
    return result.data.user
  } catch {
    return null
  }
}

export function clearClient(project: ProjectConfig): void {
  clients.delete(project.id)
}
