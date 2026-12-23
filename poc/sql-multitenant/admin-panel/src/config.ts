export interface PanelConfig {
  /** Base URL of the Admin API. */
  apiUrl: string
  /** How often the project list refreshes while a project is being created. */
  pollIntervalMs: number
  /** The panel warns when the administrator session has less than this left. */
  expiryWarningMs: number
}

export const DEFAULT_API_URL = 'http://127.0.0.1:18040'

export function readConfig(env: Record<string, string | undefined> = import.meta.env): PanelConfig {
  return {
    apiUrl: (env.VITE_ADMIN_API_URL || DEFAULT_API_URL).replace(/\/+$/, ''),
    pollIntervalMs: Number(env.VITE_POLL_INTERVAL_MS) > 0 ? Number(env.VITE_POLL_INTERVAL_MS) : 2000,
    expiryWarningMs: 5 * 60 * 1000,
  }
}
