import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Poller } from '../src/poller'

describe('Poller', () => {
  beforeEach(() => vi.useFakeTimers())
  afterEach(() => vi.useRealTimers())

  it('keeps reading while work remains and stops by itself when everything settled', async () => {
    const states = ['provisioning', 'verifying', 'ready']
    let reads = 0
    const seen: string[] = []
    const poller = new Poller<string>({
      intervalMs: 1000,
      load: async () => states[Math.min(reads++, states.length - 1)],
      shouldContinue: (state) => state !== 'ready',
      onData: (state) => seen.push(state),
      onError: () => 'stop',
    })

    poller.kick()
    await vi.advanceTimersByTimeAsync(0)
    expect(seen).toEqual(['provisioning'])
    await vi.advanceTimersByTimeAsync(1000)
    await vi.advanceTimersByTimeAsync(1000)

    expect(seen).toEqual(['provisioning', 'verifying', 'ready'])
    expect(poller.active).toBe(false)
    await vi.advanceTimersByTimeAsync(10_000)
    expect(reads).toBe(3)
  })

  it('backs off after failures and recovers', async () => {
    let calls = 0
    const failures: number[] = []
    const poller = new Poller<string>({
      intervalMs: 1000,
      load: async () => {
        calls += 1
        if (calls <= 2) throw new Error('down')
        return 'ready'
      },
      shouldContinue: () => false,
      onData: () => {},
      onError: (_error, count) => {
        failures.push(count)
        return 'retry'
      },
    })

    poller.kick()
    await vi.advanceTimersByTimeAsync(0)
    expect(calls).toBe(1)
    await vi.advanceTimersByTimeAsync(1000)
    expect(calls).toBe(1) // first retry waits longer than one interval
    await vi.advanceTimersByTimeAsync(1000)
    expect(calls).toBe(2)
    await vi.advanceTimersByTimeAsync(4000)
    expect(calls).toBe(3)
    expect(failures).toEqual([1, 2])
    expect(poller.active).toBe(false)
  })

  it('stops on errors it cannot recover from, such as a lost session', async () => {
    const poller = new Poller<string>({
      intervalMs: 1000,
      load: async () => {
        throw new Error('401')
      },
      shouldContinue: () => true,
      onData: () => {},
      onError: () => 'stop',
    })
    poller.kick()
    await vi.advanceTimersByTimeAsync(5000)
    expect(poller.active).toBe(false)
  })

  it('kick() while running reads immediately instead of starting a second loop', async () => {
    let reads = 0
    const poller = new Poller<string>({
      intervalMs: 60_000,
      load: async () => `read-${++reads}`,
      shouldContinue: () => true,
      onData: () => {},
      onError: () => 'stop',
    })
    poller.kick()
    await vi.advanceTimersByTimeAsync(0)
    expect(reads).toBe(1)
    poller.kick()
    await vi.advanceTimersByTimeAsync(0)
    expect(reads).toBe(2)
    poller.stop()
  })

  it('stop() ends the loop', async () => {
    let reads = 0
    const poller = new Poller<string>({
      intervalMs: 1000,
      load: async () => `read-${++reads}`,
      shouldContinue: () => true,
      onData: () => {},
      onError: () => 'stop',
    })
    poller.kick()
    await vi.advanceTimersByTimeAsync(0)
    poller.stop()
    await vi.advanceTimersByTimeAsync(10_000)
    expect(reads).toBe(1)
  })
})
