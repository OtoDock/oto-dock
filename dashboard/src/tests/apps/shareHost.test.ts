import { afterEach, describe, it, expect, vi } from 'vitest'
import { attachmentsLine, CHALLENGE_OVERLAY_STYLE, classify, downloadAllowed, frameSrc, linkQuery, listPlaceholder, openAllowed, pickTheme, readConfig, resultMessage, sendLinkBatch, sessionUrl, settingsPlaceholder, settleBatch, snapshotMediaUrl, snapshotUiUrl, snapshotUrl, webUrl, type ActionCall } from '@/sharehost/host'

// The external link's host is a smaller AppFrame: a link is a viewer of one
// page. The pure half is pinned here; the DOM half needs a real browser.

const cfg = { token: 'tok', share_id: 's1', kind: 'app' as const, title: 'Ops', needs_password: false, actions: false, turnstile_site_key: '', folder: false, release_sha: '', external_links: [] as string[], session_days: 30 }
// The served config never carries the token: the host takes it from the
// page's own address, so nothing request-derived is written into the HTML.
const { token: _t, ...served } = cfg

describe('share host', () => {
  it("dims the frame behind the bot check with the kit's scrim, in the person's theme", () => {
    expect(CHALLENGE_OVERLAY_STYLE).toContain('background:var(--p-scrim)')
    expect(CHALLENGE_OVERLAY_STYLE).not.toMatch(/rgba?\(/)
  })

  it("counts a person's photos and files for a snapshot bubble", () => {
    expect(attachmentsLine(undefined)).toBe('')
    expect(attachmentsLine({ photos: 0, files: 0 })).toBe('')
    expect(attachmentsLine({ photos: 1, files: 0 })).toBe('1 photo attached')
    expect(attachmentsLine({ photos: 3, files: 2 })).toBe('3 photos and 2 files attached')
  })

  it("names the setting behind a settings card's placeholder, never a value", () => {
    expect(settingsPlaceholder('Wake word')).toBe('A settings card for Wake word. It shows in the chat only.')
    expect(settingsPlaceholder(undefined)).toBe('A settings card for a setting. It shows in the chat only.')
  })

  it("names the list behind a list card's placeholder, never a row", () => {
    expect(listPlaceholder('Your scheduled tasks')).toBe('A list card: Your scheduled tasks. It shows in the chat only.')
    expect(listPlaceholder(undefined)).toBe('A list card: a list. It shows in the chat only.')
  })

  it('reads its config from the page and the token from the address, and refuses a malformed one', () => {
    expect(readConfig(JSON.stringify(served), '/s/tok')).toEqual(cfg)
    expect(readConfig(JSON.stringify(served), '/s/t%2Fok/')?.token).toBe('t/ok')
    expect(readConfig(JSON.stringify({ ...served, kind: 'chat' }), '/s/tok')?.kind).toBe('chat')
    expect(readConfig(JSON.stringify({ title: 'x' }), '/s/tok')).toBeNull()
    expect(readConfig(JSON.stringify(served), '/shared/x')).toBeNull()
    expect(readConfig('not json', '/s/tok')).toBeNull()
    expect(readConfig(null, '/s/tok')).toBeNull()
  })

  it('addresses only the link\'s own routes', () => {
    expect(frameSrc(cfg, 'dark', 2)).toBe('/s/tok/html?theme=dark&v=2')
    expect(snapshotUrl(cfg)).toBe('/s/tok/snapshot')
    expect(snapshotUiUrl(cfg, 'a b', 'dark')).toBe('/s/tok/ui/a%20b?theme=dark')
    expect(snapshotUiUrl(cfg, 'a b', 'light')).toBe('/s/tok/ui/a%20b?theme=light')
    expect(snapshotMediaUrl(cfg, 'img-1')).toBe('/s/tok/media/img-1')
  })

  it("takes the dashboard's stored theme, else the device's, and nothing else", () => {
    for (const prefersDark of [false, true]) {
      const device = prefersDark ? 'dark' : 'light'
      expect(pickTheme('light', prefersDark)).toBe('light')
      expect(pickTheme('dark', prefersDark)).toBe('dark')
      expect(pickTheme('system', prefersDark)).toBe(device)
      expect(pickTheme(null, prefersDark)).toBe(device)
      expect(pickTheme('dark x" onload', prefersDark)).toBe(device)
    }
  })

  it('runs declared actions, sizes on content_height, and answers everything else as unavailable', () => {
    expect(classify({ source: 'otodock-artifact', type: 'content_height', height: 120.4 })).toEqual({ kind: 'height', height: 121 })
    expect(classify({ source: 'otodock-artifact', type: 'app_actions', calls: [{ call_id: 'c1', id: 'go' }] }))
      .toEqual({ kind: 'actions', calls: [{ call_id: 'c1', id: 'go', args: null }] })
    expect(classify({ source: 'otodock-artifact', type: 'feed_subscribe', feed: 'sessions' }))
      .toEqual({ kind: 'ack', type: 'feed_update', payload: { feed: 'sessions', error: 'not available on shared links' } })
    expect(classify({ source: 'otodock-artifact', type: 'open_target', target: { kind: 'chat' } }).kind).toBe('ack')
    expect(classify({ source: 'otodock-artifact', type: 'action', payload: {} })).toEqual({ kind: 'ack', type: 'action_ack', payload: {
      status: 'unavailable', reason: 'not available on shared links', sentence: 'This does not work on a shared link.' } })
    expect(classify({ source: 'otodock-artifact', type: 'share_link', call_id: 's1' })).toEqual({
      kind: 'ack', type: 'share_link_result', payload: { call_id: 's1', ok: false, reason: 'not available on shared links' } })
    for (const type of ['media_share', 'media_remove']) {
      expect(classify({ source: 'otodock-artifact', type, call_id: 'm1', path: 'films/a.mp4' })).toEqual({
        kind: 'ack', type: 'media_result', payload: { call_id: 'm1', ok: false, reason: 'not available on shared links' } })
    }
    expect(classify({ source: 'otodock-artifact', type: 'open_url', url: 'https://x', call_id: 'o1' }))
      .toEqual({ kind: 'open', url: 'https://x', call_id: 'o1' })
    expect(classify({ source: 'otodock-artifact', type: 'media_download', url: '/s/t/app-media?v=a&t=b', call_id: 'd1' }))
      .toEqual({ kind: 'download', url: '/s/t/app-media?v=a&t=b', call_id: 'd1' })
    expect(classify({ source: 'otodock-artifact', type: 'action', payload: {} }).kind).toBe('ack')
    // otodock.platform on a link ends in its terminal result, never a wait.
    expect(classify({ source: 'otodock-artifact', type: 'platform_call', call_id: 'p1', method: 'viewer.me' }))
      .toEqual({ kind: 'ack', type: 'platform_result', payload: { call_id: 'p1', ok: false, reason: 'not available on shared links' } })
    // A link's page is never offered dictation: its field reports get no answer.
    expect(classify({ source: 'otodock-artifact', type: 'dictation_field', rect: { x: 1, y: 2, w: 3, h: 4 } }))
      .toEqual({ kind: 'ignore' })
    // Not from an artifact frame: ignored, never answered.
    expect(classify({ source: 'other', type: 'app_actions' })).toEqual({ kind: 'ignore' })
    expect(classify(null)).toEqual({ kind: 'ignore' })
  })

  it('keeps a snapshot URL only when it is absolute http(s)', () => {
    expect(webUrl('https://example.com/a?b=1')).toBe('https://example.com/a?b=1')
    expect(webUrl('http://example.com')).toBe('http://example.com/')
    expect(webUrl('javascript:alert(1)')).toBe('')
    expect(webUrl('JAVASCRIPT:alert(1)')).toBe('')
    expect(webUrl('data:text/html,<b>x</b>')).toBe('')
    expect(webUrl('/v1/auth/me')).toBe('')
    expect(webUrl(undefined)).toBe('')
  })

  it('settles every call of a batch, a torn or missing line as denied', () => {
    const calls = [{ call_id: 'a', id: 'go' }, { call_id: 'b', id: 'stop' }, { call_id: 'c', id: 'x' }]
    const settled = settleBatch(calls, [
      JSON.stringify({ call_id: 'a', status: 'ok', run_id: 'r1' }),
      '{"call_id":"b",',
    ])
    expect(settled.a.status).toBe('ok')
    expect(settled.b).toEqual({ status: 'denied', reason: 'no answer' })
    expect(settled.c).toEqual({ status: 'denied', reason: 'no answer' })
    expect(resultMessage(calls[0], settled.a)).toMatchObject({ type: 'action_result', id: 'go', call_id: 'a', ok: true })
    expect(resultMessage(calls[1], settled.b)).toMatchObject({ ok: false, result: 'no answer' })
    // A tool button that ran answers done (with its text); a call that ran out of time is an error.
    expect(resultMessage(calls[0], { status: 'done', result: 'rendered' })).toMatchObject({ ok: true, result: 'rendered' })
    // A tool's structured answer rides beside its text; a refusal carries none.
    expect(resultMessage(calls[0], { status: 'done', result: 'r', structured: { n: 2 } })).toMatchObject({ structured: { n: 2 } })
    expect(resultMessage(calls[1], { status: 'error', reason: 'x', structured: { n: 2 } })).not.toHaveProperty('structured')
    expect(resultMessage(calls[0], { status: 'error', reason: 'The tool did not finish within 60 seconds.' }))
      .toMatchObject({ ok: false, result: 'The tool did not finish within 60 seconds.' })
  })
})

describe('share host — folder apps', () => {
  it('addresses a folder app\'s document by its release hash and asks for the claim on ready', () => {
    const folder = { ...cfg, folder: true, release_sha: 'abc123' }
    expect(frameSrc(folder, 'light', 1)).toBe('/s/tok/client/abc123/?theme=light&v=1')
    expect(frameSrc({ ...folder, release_sha: '' }, 'light')).toBe('/s/tok/html?theme=light&v=0')
    expect(readConfig(JSON.stringify({ ...served, folder: true, release_sha: 'abc123' }), '/s/tok')).toEqual(folder)
    expect(classify({ source: 'otodock-artifact', type: 'ready' })).toEqual({ kind: 'token' })
    expect(classify({ source: 'otodock-artifact', type: 'viewer_token_expired' })).toEqual({ kind: 'token' })
    expect(classify({ source: 'otodock-artifact', type: 'server_status', state: 'starting' })).toEqual({ kind: 'ignore' })
  })

  // Accounts kept by the host: the page's
  // session asks and its challenge ask are the host's to answer; the
  // config carries the hosts the page may open and the session's lifetime,
  // with defaults for an older proxy.
  it('classifies the session and challenge asks, and reads the link\'s external config with defaults', () => {
    expect(classify({ source: 'otodock-artifact', type: 'session_set', token: 'abc' })).toEqual({ kind: 'session', token: 'abc' })
    expect(classify({ source: 'otodock-artifact', type: 'session_set', token: 'x'.repeat(600) })).toEqual({ kind: 'session', token: 'x'.repeat(512) })
    expect(classify({ source: 'otodock-artifact', type: 'session_set' })).toEqual({ kind: 'session', token: '' })
    expect(classify({ source: 'otodock-artifact', type: 'session_clear' })).toEqual({ kind: 'session', token: '' })
    expect(classify({ source: 'otodock-artifact', type: 'challenge', call_id: 'h1' })).toEqual({ kind: 'challenge', call_id: 'h1' })
    expect(sessionUrl(cfg)).toBe('/s/tok/session')
    const rich = readConfig(JSON.stringify({ ...served, external_links: ['checkout.stripe.com', 7], session_days: 7 }), '/s/tok')
    expect(rich?.external_links).toEqual(['checkout.stripe.com'])
    expect(rich?.session_days).toBe(7)
    expect(readConfig(JSON.stringify({ ...served, session_days: 0 }), '/s/tok')?.session_days).toBe(30)
  })

  // The host-mediated open: a link opens only
  // an absolute http(s) URL on a host its manifest declares, never our own
  // origin, never a port; the page's query string rides to the page capped.
  it('opens a declared host only, and hands the page the link\'s query', () => {
    const declared = { ...cfg, external_links: ['checkout.stripe.com'] }
    expect(openAllowed(declared, 'https://checkout.stripe.com/pay/x?y=1', 'https://dock.example'))
      .toEqual({ url: 'https://checkout.stripe.com/pay/x?y=1' })
    expect(openAllowed(declared, 'https://CHECKOUT.stripe.com/', 'https://dock.example')).toEqual({ url: 'https://checkout.stripe.com/' })
    expect(openAllowed(declared, 'https://other.example/', 'https://dock.example')).toEqual({ error: 'host not declared by the app' })
    expect(openAllowed(cfg, 'https://checkout.stripe.com/', 'https://dock.example')).toEqual({ error: 'this app opens no sites from a link' })
    expect(openAllowed(declared, 'https://dock.example/v1/agents', 'https://dock.example')).toEqual({ error: 'platform URLs never open from a link' })
    expect(openAllowed(declared, 'https://checkout.stripe.com:8443/', 'https://dock.example')).toEqual({ error: 'a declared host has no port' })
    expect(openAllowed(declared, 'javascript:alert(1)', 'https://dock.example')).toEqual({ error: 'not an http(s) URL' })
    expect(openAllowed(declared, '/relative', 'https://dock.example')).toEqual({ error: 'not an absolute URL' })
    expect(linkQuery('?paid=1&b=2')).toBe('paid=1&b=2')
    expect(linkQuery('')).toBe('')
    expect(linkQuery('?' + 'x'.repeat(600))).toHaveLength(512)
  })
})

// A link's visitor presses as a member does: a call the platform paced goes
// once more after the wait it names (a batch refused whole, a tool call
// inside its gap), through the dashboard's own sendPaced; a refusal that
// names no wait (a task pressed twice) never again.
describe('share host — a document saved from a visitor\'s click', () => {
  const ORIGIN = 'https://office.example'
  const PLACE = { origin: ORIGIN, base: '/s/tok123' }
  const DOC = `${ORIGIN}/s/tok123/app-media?v=0a1b2c&t=${'doc-part-'.repeat(3)}`
  const CLICK = { isActive: true }

  it('saves the address it rebuilt from a click, and nothing else', () => {
    expect(downloadAllowed(DOC, CLICK, [], 1000, PLACE)).toEqual({ url: DOC })
    expect(downloadAllowed(DOC, undefined, [], 1000, PLACE)).toEqual({ error: 'no user gesture' })
    expect(downloadAllowed(DOC, { isActive: false }, [], 1000, PLACE)).toEqual({ error: 'no user gesture' })
    expect(downloadAllowed(DOC.replace('/app-media', '/state'), CLICK, [], 1000, PLACE))
      .toEqual({ error: 'not a document of this app' })
    expect(downloadAllowed(DOC.replace('tok123', 'tok999'), CLICK, [], 1000, PLACE))
      .toEqual({ error: 'not a document of this app' })
  })

  it('shares the opens\' three in ten seconds', () => {
    const times = [0, 4000]                                 // two opens a moment ago
    expect(downloadAllowed(DOC, CLICK, times, 5000, PLACE)).toEqual({ url: DOC })
    expect(downloadAllowed(DOC, CLICK, times, 6000, PLACE)).toEqual({ error: 'rate limited' })
    expect(times).toEqual([0, 4000, 5000])
    expect(downloadAllowed(DOC, CLICK, times, 10_001, PLACE)).toEqual({ url: DOC })
  })
})

describe('share host — a paced press', () => {
  afterEach(() => { vi.useRealTimers() })
  const lines = (...rows: Record<string, unknown>[]) => new Response(rows.map((r) => JSON.stringify(r)).join('\n'))
  const tooFast = { status: 'denied', reason: 'Too fast — try again in a moment', code: 429 }

  it('sends a batch refused whole once more after its wait', async () => {
    vi.useFakeTimers()
    const sent: string[][] = []
    const send = vi.fn(async (calls: ActionCall[]) => {
      sent.push(calls.map((k) => k.call_id))
      return sent.length === 1
        ? new Response(JSON.stringify({ detail: tooFast.reason, retry_after_ms: 300 }), { status: 429 })
        : lines({ call_id: 'a', status: 'ok' }, { call_id: 'b', status: 'done', result: 'x' })
    })
    const done = sendLinkBatch([{ call_id: 'a', id: 'go' }, { call_id: 'b', id: 'tool' }], send)
    await vi.advanceTimersByTimeAsync(200)
    expect(sent).toEqual([['a', 'b']])
    await vi.advanceTimersByTimeAsync(200)
    const settled = await done
    expect(sent).toEqual([['a', 'b'], ['a', 'b']])
    expect([settled.a.status, settled.b.status]).toEqual(['ok', 'done'])
  })

  it('sends only the calls that name a wait, once, and keeps a second refusal', async () => {
    vi.useFakeTimers()
    const sent: string[][] = []
    const send = vi.fn(async (calls: ActionCall[]) => {
      sent.push(calls.map((k) => k.call_id))
      return sent.length === 1
        ? lines({ call_id: 'a', ...tooFast }, { call_id: 'b', ...tooFast, retry_after_ms: 120 }, { call_id: 'c', status: 'ok' })
        : lines({ call_id: 'b', ...tooFast, retry_after_ms: 90 })
    })
    const done = sendLinkBatch([{ call_id: 'a', id: 'go' }, { call_id: 'b', id: 'tool' }, { call_id: 'c', id: 'go2' }], send)
    await vi.advanceTimersByTimeAsync(5000)
    const settled = await done
    expect(sent).toEqual([['a', 'b', 'c'], ['b']])
    expect(settled.a).toMatchObject({ status: 'denied', code: 429 })
    expect(settled.b).toMatchObject({ status: 'denied', retry_after_ms: 90 })
    expect(settled.c.status).toBe('ok')
  })
})

describe("the link's page saves a file in one place", () => {
  it('calls clickDownload once, with what downloadAllowed answered', () => {
    const sources = import.meta.glob('/src/sharehost/*.ts', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
    const calling = Object.entries(sources).filter(([, text]) => /\bclickDownload\(/.test(text))
    expect(calling.map(([path]) => path)).toEqual(['/src/sharehost/main.ts'])
    const main = calling[0][1]
    expect(main.match(/\bclickDownload\(/g)?.length).toBe(1)
    const at = main.indexOf('clickDownload(')
    const asked = main.lastIndexOf('const v = downloadAllowed(', at)
    expect(asked).toBeGreaterThan(-1)
    expect(main.slice(asked, at)).toContain("if ('error' in v) return")
    expect(main.startsWith('clickDownload(v.url,', at)).toBe(true)
  })
})

