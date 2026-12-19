// Two live bubbles made in one millisecond never share an id, and an id keeps
// the shape the history reads (its kind, then digits).
import { describe, it, expect, vi, afterEach } from 'vitest'
import { liveBubbleId } from '@/lib/chat/liveBubbleId'

describe('a live bubble id', () => {
  afterEach(() => { vi.restoreAllMocks() })

  it('differs for two bubbles of one millisecond and keeps its shape', () => {
    vi.spyOn(Date, 'now').mockReturnValue(1_800_000_000_000)
    const a = liveBubbleId('stream')
    const b = liveBubbleId('stream')
    expect(a).not.toBe(b)
    expect(a).toMatch(/^stream-\d+$/)
    expect(liveBubbleId('user')).toMatch(/^user-\d+$/)
  })
})
