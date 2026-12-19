import { describe, it, expect } from 'vitest'
import { isWebHref } from '@/lib/safeUrl'

describe('isWebHref', () => {
  it('is an absolute http or https address, and nothing else', () => {
    expect(isWebHref('https://otodock.io/docs')).toBe(true)
    expect(isWebHref(' http://192.168.1.5:8400 ')).toBe(true)
    expect(isWebHref('https-notes.md')).toBe(false)
    expect(isWebHref('/chat/agent')).toBe(false)
    expect(isWebHref('#top')).toBe(false)
    expect(isWebHref('mailto:a@b.c')).toBe(false)
    expect(isWebHref(undefined)).toBe(false)
  })
})
