import type { SessionData } from './api'

/** Why the administrator is no longer signed in. */
export type SessionEndReason =
  | 'signed-out'
  | 'expired'
  | 'revoked'

export type SessionEvent =
  | { type: 'started'; session: SessionData }
  | { type: 'warning'; remainingMs: number }
  | { type: 'ended'; reason: SessionEndReason }

export interface SessionManagerOptions {
  warnBeforeMs: number
  now?: () => number
}

/**
 * Tracks the lifetime of the administrator session (the API cannot extend it).
 * Only timestamps and the username are kept.
 */
export class SessionManager {
  private current: SessionData | null = null
  private warnTimer: ReturnType<typeof setTimeout> | undefined
  private expiryTimer: ReturnType<typeof setTimeout> | undefined
  private readonly listeners = new Set<(event: SessionEvent) => void>()
  private readonly now: () => number
  private readonly warnBeforeMs: number

  constructor(options: SessionManagerOptions) {
    this.warnBeforeMs = options.warnBeforeMs
    this.now = options.now ?? Date.now
  }

  get session(): SessionData | null {
    return this.current
  }

  onEvent(listener: (event: SessionEvent) => void): () => void {
    this.listeners.add(listener)
    return () => {
      this.listeners.delete(listener)
    }
  }

  private emit(event: SessionEvent) {
    for (const listener of [...this.listeners]) listener(event)
  }

  private clearTimers() {
    if (this.warnTimer !== undefined) clearTimeout(this.warnTimer)
    if (this.expiryTimer !== undefined) clearTimeout(this.expiryTimer)
    this.warnTimer = undefined
    this.expiryTimer = undefined
  }

  remainingMs(): number {
    return this.current ? Math.max(0, this.current.expiresAt - this.now()) : 0
  }

  isWarning(): boolean {
    return this.current !== null && this.remainingMs() <= this.warnBeforeMs
  }

  start(session: SessionData) {
    this.clearTimers()
    this.current = session
    this.emit({ type: 'started', session })

    const remaining = this.remainingMs()
    if (remaining <= 0) {
      this.end('expired')
      return
    }
    const untilWarning = remaining - this.warnBeforeMs
    if (untilWarning > 0) {
      this.warnTimer = setTimeout(() => this.emit({ type: 'warning', remainingMs: this.remainingMs() }), untilWarning)
    } else {
      this.emit({ type: 'warning', remainingMs: remaining })
    }
    this.expiryTimer = setTimeout(() => this.end('expired'), remaining)
  }

  end(reason: SessionEndReason) {
    if (!this.current) return
    this.clearTimers()
    this.current = null
    this.emit({ type: 'ended', reason })
  }

  /**
   * A protected request answered 401. Says whether that is the normal end of the 8-hour session
   * or something else (API restarted, or another sign-in replaced the cookie).
   */
  sessionLost() {
    if (!this.current) return
    this.end(this.now() >= this.current.expiresAt - 1000 ? 'expired' : 'revoked')
  }
}

export function formatRemaining(ms: number): string {
  if (ms <= 0) return 'expired'
  const totalSeconds = Math.ceil(ms / 1000)
  const hours = Math.floor(totalSeconds / 3600)
  const minutes = Math.floor((totalSeconds % 3600) / 60)
  const seconds = totalSeconds % 60
  if (hours > 0) return `${hours} h ${minutes} min`
  if (minutes > 0) return `${minutes} min ${seconds} s`
  return `${seconds} s`
}

export function describeEnd(reason: SessionEndReason | null): string | null {
  switch (reason) {
    case 'expired':
      return 'Your administrator session expired. Sessions last 8 hours and cannot be extended; sign in again.'
    case 'revoked':
      return (
        'The Admin API no longer recognizes your session. It was probably restarted (restarting the API ends ' +
        'every session) or you signed in again from another tab. Sign in again.'
      )
    case 'signed-out':
      return 'You signed out.'
    default:
      return null
  }
}
