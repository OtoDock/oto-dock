/**
 * A socket the health check finds dead is dropped at once: the page reconnects
 * without waiting for a close event a dead socket may never send, and the old
 * socket's late close leaves the newer socket in place.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act } from '@testing-library/react'
import { connectDashboardWs } from '../dashboardWsHarness'
import { FakeWebSocket } from '../fakeWebSocket'

function healthCheck() {
  act(() => { window.dispatchEvent(new Event('otodock:force-health-check')) })
}

describe('a socket the health check finds dead', () => {
  beforeEach(() => {
    FakeWebSocket.instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket as unknown as typeof WebSocket)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('is dropped and replaced with no close event from it', () => {
    const { hook } = connectDashboardWs(() => ({}))
    healthCheck()
    act(() => { vi.advanceTimersByTime(4000) })
    expect(hook.result.current.connected).toBe(false)
    act(() => { vi.advanceTimersByTime(1000) })
    expect(FakeWebSocket.instances).toHaveLength(2)
  })

  it("leaves the newer socket in place when the dead one's close comes late", () => {
    const { hook, ws: dead } = connectDashboardWs(() => ({}))
    healthCheck()
    act(() => { vi.advanceTimersByTime(5000) })
    const fresh = FakeWebSocket.instances[1]
    act(() => { fresh.onopen?.() })
    expect(hook.result.current.connected).toBe(true)
    act(() => { dead.onclose?.({ code: 1006, reason: '' }) })
    expect(hook.result.current.connected).toBe(true)
    act(() => { vi.advanceTimersByTime(60_000) })
    expect(FakeWebSocket.instances).toHaveLength(2)
  })

  it('a socket that answers stays', () => {
    const { hook, ws } = connectDashboardWs(() => ({}))
    healthCheck()
    act(() => { ws.onmessage?.({ data: JSON.stringify({ type: 'pong' }) }) })
    act(() => { vi.advanceTimersByTime(5000) })
    expect(hook.result.current.connected).toBe(true)
    expect(FakeWebSocket.instances).toHaveLength(1)
  })
})
