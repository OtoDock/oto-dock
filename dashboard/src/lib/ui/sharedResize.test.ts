import { describe, it, expect, vi, afterEach } from 'vitest'

afterEach(() => {
  vi.unstubAllGlobals()
  vi.resetModules()
})

describe('observeResize', () => {
  it('serves every element from one observer, each with its own callback', async () => {
    const made: Array<{ cb: (e: Array<{ target: Element }>) => void; watched: Set<Element> }> = []
    vi.stubGlobal('ResizeObserver', class {
      watched = new Set<Element>()
      constructor(public cb: (e: Array<{ target: Element }>) => void) { made.push(this) }
      observe(el: Element) { this.watched.add(el) }
      unobserve(el: Element) { this.watched.delete(el) }
      disconnect() { this.watched.clear() }
    })
    const { observeResize } = await import('./sharedResize')
    const a = document.createElement('p')
    const b = document.createElement('p')
    const onA = vi.fn()
    const onB = vi.fn()
    const stopA = observeResize(a, onA)
    observeResize(b, onB)
    expect(made).toHaveLength(1)
    made[0].cb([{ target: b }])
    expect(onB).toHaveBeenCalledTimes(1)
    expect(onA).not.toHaveBeenCalled()
    stopA()
    expect(made[0].watched.has(a)).toBe(false)
    made[0].cb([{ target: a }])
    expect(onA).not.toHaveBeenCalled()
  })

  it('lets the observer go with the last element, and makes a new one for the next', async () => {
    const made: Array<{ disconnected: boolean }> = []
    vi.stubGlobal('ResizeObserver', class {
      disconnected = false
      constructor() { made.push(this) }
      observe() {}
      unobserve() {}
      disconnect() { this.disconnected = true }
    })
    const { observeResize } = await import('./sharedResize')
    const stop = observeResize(document.createElement('p'), () => {})
    stop()
    expect(made[0].disconnected).toBe(true)
    observeResize(document.createElement('p'), () => {})
    expect(made).toHaveLength(2)
  })

  it('does nothing without a ResizeObserver', async () => {
    vi.stubGlobal('ResizeObserver', undefined)
    const { observeResize } = await import('./sharedResize')
    expect(() => observeResize(document.createElement('p'), () => {})()).not.toThrow()
  })
})
