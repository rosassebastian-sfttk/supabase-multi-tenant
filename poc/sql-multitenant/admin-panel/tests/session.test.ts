import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { SessionManager, describeEnd, formatRemaining, type SessionEvent } from '../src/session'

const MIN = 60 * 1000

describe('SessionManager', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-21T10:00:00Z'))
  })
  afterEach(() => vi.useRealTimers())

  function make(ttlMs: number) {
    const manager = new SessionManager({ warnBeforeMs: 5 * MIN })
    const events: SessionEvent[] = []
    manager.onEvent((event) => events.push(event))
    manager.start({ username: 'admin', expiresAt: Date.now() + ttlMs })
    return { manager, events }
  }

  it('warns five minutes before the session ends, then reports it as expired', () => {
    const { manager, events } = make(10 * MIN)
    expect(events.map((e) => e.type)).toEqual(['started'])
    expect(manager.isWarning()).toBe(false)

    vi.advanceTimersByTime(5 * MIN)
    expect(events.at(-1)).toMatchObject({ type: 'warning' })
    expect(manager.isWarning()).toBe(true)

    vi.advanceTimersByTime(5 * MIN)
    expect(events.at(-1)).toEqual({ type: 'ended', reason: 'expired' })
    expect(manager.session).toBeNull()
  })

  it('warns immediately when the session is already inside the warning window', () => {
    const { events } = make(2 * MIN)
    expect(events.map((e) => e.type)).toEqual(['started', 'warning'])
  })

  it('treats a 401 near the end as expiry and an early 401 as a revoked session', () => {
    const early = make(60 * MIN)
    early.manager.sessionLost()
    expect(early.events.at(-1)).toEqual({ type: 'ended', reason: 'revoked' })

    const late = make(10 * MIN)
    vi.setSystemTime(Date.now() + 10 * MIN)
    late.manager.sessionLost()
    expect(late.events.some((e) => e.type === 'ended' && e.reason === 'expired')).toBe(true)
  })

  it('stops its timers when the administrator signs out', () => {
    const { manager, events } = make(60 * MIN)
    manager.end('signed-out')
    vi.advanceTimersByTime(2 * 60 * MIN)
    expect(events.filter((e) => e.type === 'ended')).toHaveLength(1)
  })
})

describe('messages', () => {
  it('formats the remaining time', () => {
    expect(formatRemaining(0)).toBe('expired')
    expect(formatRemaining(45 * 1000)).toBe('45 s')
    expect(formatRemaining(4 * MIN + 12 * 1000)).toBe('4 min 12 s')
    expect(formatRemaining(7 * 60 * MIN + 59 * MIN)).toBe('7 h 59 min')
  })

  it('explains each way a session can end', () => {
    expect(describeEnd('expired')).toContain('8 hours')
    expect(describeEnd('revoked')).toContain('restarted')
    expect(describeEnd('signed-out')).toBe('You signed out.')
    expect(describeEnd(null)).toBeNull()
  })
})
