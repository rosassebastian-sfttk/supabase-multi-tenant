import type { ProjectConfig } from './types'

export interface EndpointResult {
  endpoint: string
  ok: boolean
  status?: number
  error?: string
}

export async function testProjectConnection(project: ProjectConfig): Promise<EndpointResult[]> {
  const endpoints = [
    { path: '/auth/v1/health', label: 'Auth health' },
    { path: '/rest/v1/tenant_probe?select=project_id&limit=1', label: 'REST (PostgREST)' },
  ]

  const results: EndpointResult[] = []

  for (const { path, label } of endpoints) {
    try {
      const controller = new AbortController()
      const timeout = setTimeout(() => controller.abort(), 5000)
      const response = await fetch(`${project.url}${path}`, {
        signal: controller.signal,
        headers: { apikey: project.anonKey },
      })
      clearTimeout(timeout)
      results.push({ endpoint: label, ok: response.ok, status: response.status })
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      results.push({ endpoint: label, ok: false, error: message })
    }
  }

  // Test CORS preflights with the exact headers the Supabase JS client uses for
  // GET (list) and POST (insert) requests.
  const preflightHeaders = [
    'apikey',
    'authorization',
    'content-type',
    'accept-profile',
    'content-profile',
    'prefer',
    'x-client-info',
    'x-supabase-api-version',
  ].join(',')

  for (const method of ['GET', 'POST']) {
    try {
      const controller = new AbortController()
      const timeout = setTimeout(() => controller.abort(), 5000)
      const response = await fetch(`${project.url}/rest/v1/tenant_owned_records`, {
        method: 'OPTIONS',
        signal: controller.signal,
        headers: {
          origin: window.location.origin,
          'access-control-request-method': method,
          'access-control-request-headers': preflightHeaders,
        },
      })
      clearTimeout(timeout)
      results.push({
        endpoint: `CORS preflight for ${method} /rest/v1/tenant_owned_records`,
        ok: response.ok,
        status: response.status,
      })
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      results.push({
        endpoint: `CORS preflight for ${method} /rest/v1/tenant_owned_records`,
        ok: false,
        error: message,
      })
    }
  }

  return results
}
