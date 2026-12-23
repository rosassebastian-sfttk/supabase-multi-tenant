export interface PollerOptions<T> {
  intervalMs: number
  load: () => Promise<T>
  /** Keep polling while this returns true for the latest data. */
  shouldContinue: (data: T) => boolean
  onData: (data: T) => void
  /** Return 'stop' for errors that polling cannot recover from (for example a lost session). */
  onError: (error: unknown, consecutiveFailures: number) => 'retry' | 'stop'
  maxBackoffMs?: number
}

/**
 * Re-reads data on an interval until `shouldContinue` says it is settled. `kick()` starts it again
 * (after creating or retrying a project). Network failures back off instead of hammering the API.
 */
export class Poller<T> {
  private running = false
  private generation = 0
  private timer: ReturnType<typeof setTimeout> | undefined
  private wake: (() => void) | undefined

  constructor(private readonly options: PollerOptions<T>) {}

  get active(): boolean {
    return this.running
  }

  stop() {
    this.running = false
    this.generation += 1
    if (this.timer !== undefined) clearTimeout(this.timer)
    this.timer = undefined
    this.wake?.()
  }

  /** Starts polling when idle; when already running, it just makes the next read happen now. */
  kick() {
    if (this.running) {
      if (this.timer !== undefined) {
        clearTimeout(this.timer)
        this.timer = undefined
        this.wake?.()
      }
      return
    }
    this.running = true
    this.generation += 1
    void this.loop(this.generation)
  }

  private sleep(ms: number): Promise<void> {
    return new Promise((resolve) => {
      this.wake = resolve
      this.timer = setTimeout(() => {
        this.timer = undefined
        resolve()
      }, ms)
    })
  }

  private async loop(generation: number) {
    let failures = 0
    while (this.running && generation === this.generation) {
      let delay = this.options.intervalMs
      try {
        const data = await this.options.load()
        if (generation !== this.generation) return
        failures = 0
        this.options.onData(data)
        if (!this.options.shouldContinue(data)) {
          this.running = false
          return
        }
      } catch (error) {
        if (generation !== this.generation) return
        failures += 1
        if (this.options.onError(error, failures) === 'stop') {
          this.running = false
          return
        }
        const cap = this.options.maxBackoffMs ?? 15000
        delay = Math.min(cap, this.options.intervalMs * 2 ** Math.min(failures, 4))
      }
      await this.sleep(delay)
    }
  }
}
