import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DIALOG_MARGIN_PX, dialog, mount, renderChecks, renderLanes, renderTasks, runsWords, when } from '@/uikit/widgets'

// The widget kit rides the runtime the
// host injects: feeds arrive through `otodock.feed`, the connect button
// asks `integrations.status`, and every click moves the viewer through
// `otodock.open` by kind — the kit itself never talks to the platform.

type Cb = (rows: Record<string, unknown>[], error: string | null) => void

function stubRuntime(providers: Record<string, unknown>[] = []) {
  const feeds = new Map<string, Cb>()
  const opened: Record<string, unknown>[] = []
  window.otodock = {
    feed: (name: string, cb: Cb) => { feeds.set(name, cb) },
    platform: vi.fn(async (method: string) => method === 'integrations.status' ? { providers } : {}),
    open: (target: Record<string, unknown>) => { opened.push(target) },
  }
  return { feeds, opened }
}

describe('widgets', () => {
  let el: HTMLElement
  beforeEach(() => { el = document.createElement('div'); document.body.appendChild(el) })
  afterEach(() => { el.remove(); delete (window as { otodock?: unknown }).otodock })

  it('subscribes a session list to the feed, renders the rows and opens a chat on click', async () => {
    const { feeds, opened } = stubRuntime()
    mount(el, { widget: 'sessions', title: 'Chats' })
    expect(el.textContent).toContain('Loading')
    expect(feeds.has('sessions')).toBe(true)
    feeds.get('sessions')!([
      { id: 'c1', title: 'Plan the launch', status: 'generating', updated_at: new Date().toISOString() },
      { id: 'c2', title: '', status: 'idle' },
    ], null)
    expect(el.querySelector('h3')?.textContent).toBe('Chats')
    expect(el.textContent).toContain('Plan the launch')
    expect(el.textContent).toContain('Untitled chat')
    ;(el.querySelector('a.odw-row') as HTMLElement).click()
    expect(opened).toEqual([{ kind: 'chat', id: 'c1' }])
    expect(document.getElementById('otodock-widgets-style')).toBeTruthy()
    // The pill says a word and keeps the raw status for the sheet.
    const pills = [...el.querySelectorAll('.odw-pill')] as HTMLElement[]
    expect(pills.map((p) => [p.textContent, p.dataset.s])).toEqual([['Working', 'generating'], ['Idle', 'idle']])
    // The sheet: the kit's font at 14 px, every pill by meaning (the run's
    // tones as the dashboard's status badge), the tables folded under 768 px
    // with a cell rule that ties the column rules and wins by source order,
    // and no text faded under AA.
    const css = document.getElementById('otodock-widgets-style')!.textContent!
    expect(css).toContain('.odw{font:14px/20px var(--p-font,')
    expect(css).toContain('[data-s="awaiting_user"],.odw .odw-pill[data-s="limit_exceeded"]{background:var(--p-status-warning-bg,')
    expect(css).toContain('[data-s="generating"]{background:var(--p-brand-surface,')
    expect(css).toContain('[data-s="pending"]{background:var(--p-status-info-bg,')
    expect(css).toContain('[data-s="completed"]{background:var(--p-status-success-bg,')
    // In a row the pill and the time keep their width; the title gives way.
    expect(css).toContain('.odw li>.odw-pill,.odw li>.odw-muted{flex:none;white-space:nowrap}')
    expect(css).toContain('.odw li>a.odw-row{display:flex;min-width:0}')
    expect(css).toContain('@media (max-width:767px){.odw table.odw-tasks thead{display:none}')
    expect(css).toContain('.odw table.odw-tasks td:nth-child(n){display:block;')
    expect(css).not.toContain('opacity:.8')
  })

  it('shows the host refusal in place when a feed is not declared', () => {
    const { feeds } = stubRuntime()
    mount(el, { widget: 'tasks' })
    feeds.get('tasks')!([], 'feed not declared by this app')
    expect(el.textContent).toContain('feed not declared')
  })

  it('renders lanes grouped by project and a task table with the last run', () => {
    const lanes = renderLanes([
      { id: 'a', title: 'Researcher', status: 'generating', project_id: 'proj-1234-5678', project_title: 'Launch plan' },
      { id: 'b', title: 'Writer', status: 'idle', project_id: 'proj-1234-5678' },
      { id: 'c', title: 'Side chat', status: 'idle' },
    ])
    expect(lanes.querySelectorAll('.odw-card')).toHaveLength(2)
    // The project's title when the feed carries one, never its id.
    expect(lanes.textContent).toContain('Launch plan')
    expect(lanes.textContent).not.toContain('proj-123')
    expect(lanes.textContent).toContain('Chats')
    expect(renderLanes([{ id: 'd', title: 'Lane', status: 'idle', project_id: 'p2' }]).textContent).toContain('A project')
    expect(renderLanes([]).textContent).toBe('No project work right now.')
    const soon = new Date(Date.now() + 3 * 3600_000).toISOString()
    const tasks = renderTasks([
      { id: 't1', name: 'Digest', schedule: '0 7 * * *', enabled: false,
        schedule_text: 'Daily at 07:00 (Europe/Athens)', next_run_time: soon,
        last_run: { id: 'r1', status: 'completed', completed_at: '2026-01-01T07:00:00Z' } },
      { id: 't2', name: 'Sync', task_type: 'trigger', enabled: true, last_run: null },
      { id: 't3', name: 'Old page', schedule: '*/5 * * * *', enabled: true, last_run: null },
      { id: 't4', name: 'Nightly', enabled: true, last_run: { id: 'r4', status: 'pending' } },
      { id: 't5', name: 'Report', enabled: true, last_run: { id: 'r5', status: 'cancelled' } },
    ])
    expect(tasks.textContent).toContain('Digest')
    // A run a person stopped reads Stopped, on the grey pill no other run takes.
    expect(tasks.textContent).toContain('Stopped')
    expect(tasks.textContent).not.toContain('Cancelled')
    expect(tasks.textContent).toContain(', paused')
    expect(tasks.textContent).toContain('Done')
    expect(tasks.textContent).toContain('Queued')
    expect(tasks.textContent).toContain('Not run yet')
    expect((tasks.querySelector('.odw-pill') as HTMLElement).dataset.s).toBe('completed')
    // The schedule column prints the feed's words with the next run under
    // it; a row without them (an older proxy, a partial delta) says only
    // what kind of task it is, never the raw cron.
    const cells = [...tasks.querySelectorAll('tbody tr')].map((tr) => tr.querySelectorAll('td')[1])
    expect(cells[0].textContent).toBe(`Daily at 07:00 (Europe/Athens)Next run ${when(soon)}`)
    expect(cells[0].querySelector('.odw-next')?.textContent).toMatch(/^Next run /)
    expect(cells[1].textContent).toBe('On trigger')
    expect(cells[2].textContent).toBe('On a schedule')
    // The table wraps its name column and scrolls inside its own box, so a
    // phone never scrolls the page sideways (seen on a dashboard's Stats tab).
    expect(tasks.className).toBe('odw-scroll')
    expect(tasks.querySelector('table')?.className).toBe('odw-tasks')
  })

  it('opens targets the host knows: the agent\'s tasks for a task, the notification\'s own agent for its chat', () => {
    const { feeds, opened } = stubRuntime()
    mount(el, { widget: 'tasks' })
    feeds.get('tasks')!([{ id: 't1', name: 'Digest', schedule: '0 7 * * *', enabled: true,
      last_run: { id: 'r1', status: 'completed', completed_at: '2026-01-01T07:00:00Z' } }], null)
    const [task, run] = [...el.querySelectorAll('a.odw-row')] as HTMLElement[]
    task.click()
    run.click()
    expect(opened).toEqual([{ kind: 'agent_settings', tab: 'scheduled-tasks' }, { kind: 'run', id: 'r1' }])
    const el2 = document.createElement('div')
    mount(el2, { widget: 'notifications' })
    feeds.get('notifications')!([
      { id: 'n1', title: 'From another agent', chat_id: 'c9', agent_slug: 'hr-agent', severity: 'danger', read: true },
      { id: 'n2', title: 'Older proxy row', chat_id: 'c8' },
    ], null)
    for (const a of el2.querySelectorAll('a.odw-row')) (a as HTMLElement).click()
    expect(opened.slice(2)).toEqual([{ kind: 'chat', id: 'c9', agent: 'hr-agent' }, { kind: 'chat', id: 'c8' }])
    // The severity is a word; an unread row is bold, a read one plain.
    expect([...el2.querySelectorAll('.odw-pill')].map((p) => p.textContent)).toEqual(['Problem', 'Note'])
    expect([...el2.querySelectorAll('.odw-title')].map((t) => (t as HTMLElement).style.fontWeight)).toEqual(['', '600'])
  })

  // The checks widget (the `checks` feed): one row per check
  // with its standing, when it runs and the last verdict as a pill that
  // opens the judged chat — the same table shape as the tasks widget.
  it('lists the checks with their last verdict and opens the judged chat', () => {
    const { feeds, opened } = stubRuntime()
    mount(el, { widget: 'checks', title: 'Checks' })
    expect(feeds.has('checks')).toBe(true)
    feeds.get('checks')!([
      { id: 'agent:code-hygiene', name: 'code-hygiene', owner: '', mandatory: true, condition: { kinds: ['code', 'text'] },
        last_verdict: { id: 'cv-1', status: 'fail', pass: false, score: 0.4, chat_id: 'c1', run_id: '', created_at: new Date().toISOString() } },
      { id: 'user:review', name: 'review', owner: 'alice', mandatory: false, condition: { always: true }, last_verdict: null },
      { id: 'agent:lint', name: 'lint', owner: '', broken: true, condition: {}, last_verdict: null },
    ], null)
    expect(el.querySelector('h3')?.textContent).toBe('Checks')
    const rows = [...el.querySelectorAll('tbody tr')].map((tr) => [...tr.querySelectorAll('td')].map((td) => td.textContent))
    expect(rows).toEqual([
      ['code-hygiene, mandatory', 'Writes code, text', expect.stringMatching(/^Failed Score 40% /)],
      ['review, yours', 'Every turn', 'Not run yet'],
      ['lint, broken', 'Any change', 'Not run yet'],
    ])
    const pill = el.querySelector('.odw-pill') as HTMLElement
    expect(pill.dataset.s).toBe('fail')
    ;(el.querySelector('a.odw-row') as HTMLElement).click()
    expect(opened).toEqual([{ kind: 'chat', id: 'c1' }])
    expect(el.querySelector('.odw-scroll table')?.className).toBe('odw-tasks')
    expect(renderChecks([]).textContent).toBe('No checks.')
    expect(runsWords({ events: ['commit', 'tool:mcp__x__y'], globs: ['src/**'] })).toBe('On commit, mcp__x__y, under src/**')
    expect(runsWords(undefined)).toBe('Any change')
  })

  it('offers a connect button per provider and opens the integrations tab', async () => {
    const { opened } = stubRuntime([
      { mcp: 'github-mcp', provider: 'github', connected: false },
      { mcp: 'm365-mcp', provider: 'microsoft', connected: true },
    ])
    mount(el, { widget: 'connect', provider: 'github' })
    await new Promise((r) => setTimeout(r, 0))
    const btn = el.querySelector('button') as HTMLButtonElement
    expect(btn.textContent).toBe('Connect github')
    btn.click()
    expect(opened).toEqual([{ kind: 'user_settings', tab: 'integrations', provider: 'github' }])
    const el2 = document.createElement('div')
    mount(el2, { widget: 'connect' })
    await new Promise((r) => setTimeout(r, 0))
    // A connected account is a line, never a dead button.
    expect([...el2.querySelectorAll('button')].map((b) => b.textContent)).toEqual(['Connect github'])
    expect([...el2.querySelectorAll('div.odw-muted')].map((d) => d.textContent)).toEqual(['microsoft connected'])
  })

  it("says whose account a shared app's buttons use and sends a manager to the agent's MCPs", async () => {
    // A shared app runs with the agent's service account (identity since
    // 1.7): the viewer is never told to connect their own.
    const { opened } = stubRuntime([
      { mcp: 'github-mcp', provider: 'github', connected: true, account: 'theodora', identity: 'the agent' },
      { mcp: 'google-workspace', provider: 'google', connected: false, account: '', identity: 'the agent' },
      { mcp: 'm365-mcp', provider: 'microsoft', connected: true, account: 'me@x.io', identity: 'you' },
    ])
    mount(el, { widget: 'connect' })
    await new Promise((r) => setTimeout(r, 0))
    const buttons = [...el.querySelectorAll('button')] as HTMLButtonElement[]
    expect(buttons.map((b) => b.textContent)).toEqual(['Connect a google account for this agent'])
    expect([...el.querySelectorAll('div.odw-muted')].map((d) => d.textContent)).toEqual([
      "github: the agent's account theodora", 'microsoft connected as me@x.io',
    ])
    buttons[0].click()
    expect(opened).toEqual([{ kind: 'agent_settings', tab: 'mcps' }])
  })

  it('opens a file by path and says when it changed; without the runtime it says so', () => {
    const { feeds, opened } = stubRuntime()
    mount(el, { widget: 'file', path: 'workspace/reports/q3.md', label: 'Q3 report' })
    ;(el.querySelector('button') as HTMLElement).click()
    expect(opened).toEqual([{ kind: 'file', path: 'workspace/reports/q3.md' }])
    feeds.get('file_changes')!([{ rel_path: 'workspace/reports/q3.md', at: new Date().toISOString() }], null)
    expect(el.textContent).toContain('updated')
    delete (window as { otodock?: unknown }).otodock
    const bare = document.createElement('div')
    mount(bare, { widget: 'notifications' })
    expect(bare.textContent).toContain('Open the page as an app, or wait a moment for it to load.')
    expect(when('')).toBe('')
    expect(when('not a date')).toBe('not a date')
  })
})

// The media widget and `mediaLink`: a file's
// short lease is kept only while it is used, a lapsed one is asked again
// on the same address, and the player's own API is what a timeline drives.
describe('widgets: media', () => {
  let el: HTMLElement
  let asked: unknown[]
  let answer: (args: Record<string, unknown>) => unknown
  const link = (n: number, lease = 120) => ({ path: `workspace/m/${n}`, url: `/v1/apps/a/client/media?t=secret-${n}`, expires_in: lease, kind: 'video' as const, mime: 'video/mp4', size: 9 })

  beforeEach(async () => {
    vi.useFakeTimers()
    el = document.createElement('div')
    document.body.appendChild(el)
    asked = []
    answer = () => link(1)
    window.otodock = {
      platform: vi.fn(async (_method: string, args?: unknown) => { asked.push(args); return answer(args as Record<string, unknown>) }),
      open: () => {},
    }
    // jsdom plays nothing: the element's verbs are stubs the test drives.
    for (const proto of [HTMLMediaElement.prototype]) {
      proto.play = vi.fn(async function (this: HTMLMediaElement) {
        Object.defineProperty(this, 'paused', { value: false, configurable: true })
        this.dispatchEvent(new Event('play'))
      })
      proto.pause = vi.fn(function (this: HTMLMediaElement) {
        Object.defineProperty(this, 'paused', { value: true, configurable: true })
        this.dispatchEvent(new Event('pause'))
      })
      proto.load = vi.fn()
    }
  })
  afterEach(() => { vi.useRealTimers(); el.remove(); delete (window as { otodock?: unknown }).otodock })

  const tick = async (ms = 0) => {
    await vi.advanceTimersByTimeAsync(ms)
    for (let i = 0; i < 8; i++) await Promise.resolve()
  }

  it('asks the page\'s own server for a copy of the app\'s media, and puts the link\'s address in front', async () => {
    const { mediaLink } = await import('@/uikit/widgets')
    const ask = vi.fn(async () => ({ ...link(1), url: 'app-media?v=1&t=secret-v' }))
    const l = mediaLink('a1b2.mp4', { ask })
    const video = document.createElement('video')
    l.attach(video)
    l.refresh().catch(() => {})
    await tick()
    expect(ask).toHaveBeenCalledTimes(1)
    expect(asked).toEqual([])                                 // no files.media for the app's own copy
    expect(l.url).toBe('')                                    // it waits for the link's own address
    ;(window.otodock as { sharedLink?: unknown }).sharedLink = { url: 'https://ex.test/s/tok/' }
    window.dispatchEvent(new CustomEvent('otodock:shared-link'))
    await tick()
    expect(l.url).toBe('https://ex.test/s/tok/app-media?v=1&t=secret-v')
    // A member's address is already whole.
    const member = mediaLink('a1b2.mp4', { ask: async () => link(2) })
    member.refresh().catch(() => {})
    await tick()
    expect(member.url).toBe('/v1/apps/a/client/media?t=secret-2')
    l.release()
    member.release()
  })

  it('asks the host for a link and hears its address', async () => {
    const { shareLink } = await import('@/uikit/widgets')
    const sent: Record<string, unknown>[] = []
    const post = vi.spyOn(window.parent, 'postMessage').mockImplementation((m: unknown) => { sent.push(m as Record<string, unknown>) })
    const asked = shareLink()
    expect(sent.map((m) => m.type)).toEqual(['share_link'])
    window.dispatchEvent(new MessageEvent('message', {
      data: { source: 'otodock-host', type: 'share_link_result', call_id: sent[0].call_id, ok: true, url: 'https://ex.test/s/t' },
      source: window.parent,
    }))
    await expect(asked).resolves.toEqual({ url: 'https://ex.test/s/t' })
    post.mockRestore()
  })

  it('asks the host before a copy and a removal, and hears its answer', async () => {
    const { media } = await import('@/uikit/widgets')
    const sent: Record<string, unknown>[] = []
    const post = vi.spyOn(window.parent, 'postMessage').mockImplementation((m: unknown) => { sent.push(m as Record<string, unknown>) })
    const copied = media.share('films/cut.mp4')
    const removed = media.remove('abc.mp4')
    expect(sent.map((m) => [m.type, m.path ?? m.name])).toEqual([['media_share', 'films/cut.mp4'], ['media_remove', 'abc.mp4']])
    const answer = (call_id: unknown, body: Record<string, unknown>) => window.dispatchEvent(new MessageEvent('message', {
      data: { source: 'otodock-host', type: 'media_result', call_id, ...body }, source: window.parent,
    }))
    answer(sent[0].call_id, { ok: true, result: { name: 'n.mp4', kind: 'video', size: 3, title: 'cut.mp4' } })
    answer(sent[1].call_id, { ok: false, reason: 'cancelled' })
    await expect(copied).resolves.toMatchObject({ name: 'n.mp4' })
    await expect(removed).rejects.toThrow('cancelled')
    post.mockRestore()
  })

  it('hands the host a document to save, its address made whole on a link', async () => {
    const { media } = await import('@/uikit/widgets')
    const sent: Record<string, unknown>[] = []
    const post = vi.spyOn(window.parent, 'postMessage').mockImplementation((m: unknown) => { sent.push(m as Record<string, unknown>) })
    const w = window as unknown as { otodock?: { sharedLink?: { url: string } } }
    const before = w.otodock
    w.otodock = { ...(before ?? {}), sharedLink: { url: 'https://ex.test/s/tok/' } }
    try {
      void media.download({ url: 'app-media?v=0a&t=secret' })
      void media.download('/v1/apps/a1/client/media?v=0a&t=secret')
      await Promise.resolve()
      await Promise.resolve()
      expect(sent.map((m) => [m.type, m.url]).sort()).toEqual([
        ['media_download', '/v1/apps/a1/client/media?v=0a&t=secret'],
        ['media_download', 'https://ex.test/s/tok/app-media?v=0a&t=secret'],
      ])
    } finally {
      w.otodock = before
      post.mockRestore()
    }
  })

  it('asks in one call for every file of a tick, and gives each its link or its reason', async () => {
    const { mediaLink } = await import('@/uikit/widgets')
    answer = (args) => ({ links: (args.paths as string[]).map((p, i) => (p.endsWith('missing.png') ? { path: p, error: 'not a file' } : { ...link(i), kind: 'image' })) })
    const links = ['a.png', 'missing.png', 'c.png'].map((n) => mediaLink(`workspace/m/${n}`))
    const failed = links[1].ready.then(() => 'ok', (e: Error) => e.message)
    await tick()
    expect(asked).toEqual([{ paths: ['workspace/m/a.png', 'workspace/m/missing.png', 'workspace/m/c.png'] }])
    expect(await failed).toBe('not a file')
    expect([links[0].url, links[2].url]).toEqual(['/v1/apps/a/client/media?t=secret-0', '/v1/apps/a/client/media?t=secret-2'])
    links.forEach((l) => l.release())
    // One file alone is asked by its path.
    const one = mediaLink('workspace/m/v.mp4')
    await tick()
    expect(asked[1]).toEqual({ path: 'workspace/m/v.mp4' })
    one.release()
  })

  it('keeps the lease only while the file plays or was just touched, never in a hidden tab', async () => {
    const { mediaLink } = await import('@/uikit/widgets')
    const video = document.createElement('video')
    const l = mediaLink('workspace/m/v.mp4')
    l.attach(video)
    await tick()
    expect(video.getAttribute('src')).toBe(link(1).url)
    expect(video.crossOrigin).toBe('anonymous')
    expect(video.getAttribute('controlslist')).toBe('nodownload noremoteplayback')
    expect(video.hasAttribute('playsinline') && video.hasAttribute('disableremoteplayback')).toBe(true)
    await tick(30_000)
    video.dispatchEvent(new Event('pointerdown'))        // the person touches it
    await tick(42_000)                                   // 60 % of the lease, touched under a minute ago
    expect(asked.length).toBe(2)
    await tick(72_000)                                   // idle and paused for over a minute: it is left to lapse
    expect(asked.length).toBe(2)
    await tick(60_000)                                   // the lease ran out
    await video.play()                                   // played again: asked at once
    await tick()
    expect(asked.length).toBe(3)
    await tick(72_000)                                   // still playing: kept
    expect(asked.length).toBe(4)
    Object.defineProperty(document, 'hidden', { value: true, configurable: true })
    await tick(72_000)
    expect(asked.length).toBe(5)                         // it plays on in a hidden tab (a song): kept
    video.pause()
    video.dispatchEvent(new Event('pointerdown'))
    await tick(144_000)
    expect(asked.length).toBe(5)                         // paused in a hidden tab: nothing is kept
    Object.defineProperty(document, 'hidden', { value: false, configurable: true })
    // Touched again with time left on no lease at all: asked at once.
    video.dispatchEvent(new Event('pointerdown'))
    await tick()
    expect(asked.length).toBe(6)
    l.release()
    await tick(500_000)
    expect(asked.length).toBe(6)
  })

  it('swaps a new address at a pause and puts the time, the speed and the playing state back', async () => {
    const { mediaLink } = await import('@/uikit/widgets')
    const video = document.createElement('video')
    const changes: string[] = []
    const l = mediaLink('workspace/m/v.mp4')
    l.onchange = (url) => changes.push(url)
    l.attach(video)
    await tick()
    await video.play()
    video.currentTime = 42
    video.playbackRate = 1.5
    answer = () => link(2)                               // half an hour on: the address changed
    const again = l.refresh()
    await tick()
    await again
    expect(changes).toEqual([link(1).url, link(2).url])
    expect(video.getAttribute('src')).toBe(link(1).url)  // it plays on: nothing reloads under it
    video.pause()
    expect(video.getAttribute('src')).toBe(link(2).url)
    video.currentTime = 0
    video.dispatchEvent(new Event('loadedmetadata'))
    expect([video.currentTime, video.playbackRate]).toEqual([42, 1.5])
    // An error asks again, at most once in three seconds, and reloads on the address it gets.
    const before = asked.length
    video.dispatchEvent(new Event('error'))
    video.dispatchEvent(new Event('error'))
    await tick()
    expect(asked.length).toBe(before + 1)
    expect(HTMLMediaElement.prototype.load).toHaveBeenCalled()
    l.release()
  })

  it('mounts a player a timeline can drive, with its own bar', async () => {
    const handle = mount(el, { widget: 'media', path: 'workspace/m/v.mp4', fps: 25 }) as import('@/uikit/widgets').MediaHandle
    await tick()
    const video = el.querySelector('video') as HTMLVideoElement
    expect(video.getAttribute('src')).toBe(link(1).url)
    expect(el.querySelector('.odw-media')?.getAttribute('data-kind')).toBe('video')
    Object.defineProperty(video, 'duration', { value: 120, configurable: true })
    const times: number[] = []
    const seen: string[] = []
    handle.on('time', (t) => times.push(t))
    for (const name of ['ready', 'play', 'pause'] as const) handle.on(name, () => seen.push(name))
    video.dispatchEvent(new Event('loadedmetadata'))
    handle.seek(90)
    video.dispatchEvent(new Event('seeked'))
    expect([handle.currentTime, handle.duration, handle.paused]).toEqual([90, 120, true])
    expect(times).toEqual([90])
    expect(el.querySelector('.odw-time')?.textContent).toBe('1:30 / 2:00')
    handle.step(1)                                       // one frame at 25 a second
    expect(handle.currentTime).toBeCloseTo(90.04)
    handle.step(-2)
    expect(handle.currentTime).toBeCloseTo(89.96)
    handle.seek(500)
    expect(handle.currentTime).toBe(120)                 // never past the end
    expect(handle.rate(2)).toBe(2)
    expect(handle.rate()).toBe(2)
    handle.play()
    await tick()
    handle.pause()
    expect(seen).toEqual(['ready', 'play', 'pause'])
    // The scrubber gives way on a phone: its own width never widens the app's layout.
    expect(document.getElementById('otodock-widgets-style')!.textContent).toContain('input.odw-seek{flex:1 1 0;width:0;min-width:40px;')
    const [playBtn, , , rateBtn] = [...el.querySelectorAll('.odw-bar > *')] as HTMLElement[]
    expect(playBtn.getAttribute('aria-label')).toBe('Play')
    video.playbackRate = 1
    rateBtn.click()
    expect(video.playbackRate).toBe(1.5)
    const stop = handle.on('ended', () => seen.push('ended'))
    stop()
    video.dispatchEvent(new Event('ended'))
    expect(seen).not.toContain('ended')
    handle.destroy()
    expect(el.children.length).toBe(0)
    // No bar for an app that draws its own; audio has no picture.
    mount(el, { widget: 'media', path: 'workspace/m/v.mp4', controls: false })
    expect(el.querySelector('.odw-bar')).toBeNull()
    mount(el, { widget: 'media', path: 'workspace/m/song.mp3' })
    expect(el.querySelector('audio')).toBeTruthy()
    expect(el.querySelector('.odw-media')?.getAttribute('data-kind')).toBe('audio')
  })

  it('loops a range while it plays', async () => {
    const handle = mount(el, { widget: 'media', path: 'workspace/m/v.mp4' }) as import('@/uikit/widgets').MediaHandle
    await tick()
    const video = el.querySelector('video') as HTMLVideoElement
    Object.defineProperty(video, 'duration', { value: 120, configurable: true })
    handle.loop(10, 20)
    handle.play()
    video.currentTime = 20.5
    await tick(50)                                       // the next frame the screen draws
    expect(video.currentTime).toBe(10)
    handle.loop(null)
    video.currentTime = 30
    await tick(50)
    expect(video.currentTime).toBe(30)
    handle.destroy()
  })

  it('shows a picture, two with a split, and says when a file is not available', async () => {
    answer = (args) => ({ links: (args.paths as string[]).map((_p, i) => ({ ...link(i), kind: 'image' })) })
    const handle = mount(el, { widget: 'media', path: 'workspace/m/before.jpg', compare: 'workspace/m/after.jpg', fit: 'cover' }) as import('@/uikit/widgets').MediaHandle
    await tick()
    const [under, over] = [...el.querySelectorAll('img')] as HTMLImageElement[]
    expect([under.getAttribute('src'), over.getAttribute('src')]).toEqual([link(0).url, link(1).url])
    expect(el.querySelector('.odw-media')?.getAttribute('data-fit')).toBe('cover')
    expect(over.style.clipPath).toBe('inset(0 0 0 50%)')
    handle.split(0.25)
    expect(over.style.clipPath).toBe('inset(0 0 0 25%)')
    expect((el.querySelector('.odw-line') as HTMLElement).style.left).toBe('25%')
    const drag = el.querySelector('input.odw-split') as HTMLInputElement
    drag.value = '800'
    drag.dispatchEvent(new Event('input'))
    expect(over.style.clipPath).toBe('inset(0 0 0 80%)')
    handle.zoom(2)
    expect([under.style.transform, over.style.transform]).toEqual(['scale(2)', 'scale(2)'])
    handle.destroy()
    answer = () => { throw new Error('not available: the agent\'s files are for its members') }
    const errors: number[] = []
    const gone = mount(el, { widget: 'media', path: 'workspace/m/x.png' }) as import('@/uikit/widgets').MediaHandle
    gone.on('error', () => errors.push(1))
    await tick()
    expect(el.textContent).toContain('not available')
    expect(errors).toEqual([1])
    delete (window as { otodock?: unknown }).otodock
    mount(el, { widget: 'media', path: 'workspace/m/y.png' })
    await tick()
    expect(el.textContent).toContain('not ready')
  })

  it('names the place and the speed for a screen reader, and keeps the speed button at every width', async () => {
    const handle = mount(el, { widget: 'media', path: 'workspace/m/v.mp4' }) as import('@/uikit/widgets').MediaHandle
    await tick()
    const video = el.querySelector('video') as HTMLVideoElement
    Object.defineProperty(video, 'duration', { value: 120, configurable: true })
    handle.seek(90)
    video.dispatchEvent(new Event('seeked'))
    expect((el.querySelector('input.odw-seek') as HTMLElement).getAttribute('aria-valuetext')).toBe('1:30 of 2:00')
    const rateBtn = el.querySelector('.odw-rate') as HTMLElement
    expect(rateBtn.getAttribute('aria-label')).toBe('Speed 1x')
    rateBtn.click()
    video.dispatchEvent(new Event('ratechange'))
    expect(rateBtn.getAttribute('aria-label')).toBe('Speed 1.5x')
    expect(document.getElementById('otodock-widgets-style')!.textContent).not.toContain('odw-rate{display:none}')
  })

  it('says when a file a person was watching is no longer theirs, and stays quiet on a passing failure', async () => {
    const handle = mount(el, { widget: 'media', path: 'workspace/m/v.mp4' }) as import('@/uikit/widgets').MediaHandle
    await tick()
    const video = el.querySelector('video') as HTMLVideoElement
    const errors: number[] = []
    handle.on('error', () => errors.push(1))
    // The network drops: the element fails, so does the ask, and nothing is said.
    answer = () => { throw new Error('network error') }
    video.dispatchEvent(new Event('error'))
    await tick()
    expect(el.textContent).not.toContain('no longer available')
    // The platform is busy for longer than the kit asks again: nothing is said either.
    answer = () => { throw Object.assign(new Error('Too fast — try again in a moment'), { retry_after_ms: 300 }) }
    await tick(3100)
    video.dispatchEvent(new Event('error'))
    for (let i = 0; i < 5; i++) await tick(400)
    expect(el.textContent).not.toContain('no longer available')
    expect(el.querySelector('video')).toBeTruthy()
    expect(errors).toEqual([])
    // The person was removed from the agent: the platform refuses the ask.
    answer = () => { throw new Error("not available: the agent's files are for its members") }
    await tick(3100)
    video.dispatchEvent(new Event('error'))
    await tick()
    expect(el.textContent).toContain('This file is no longer available to you.')
    expect(el.querySelector('video')).toBeNull()
    expect(el.querySelector('.odw-media')?.hasAttribute('data-gone')).toBe(true)
    expect(errors).toEqual([1])
  })

  it('asks again when the platform says to wait, three times at most, and in one call', async () => {
    const { mediaLink } = await import('@/uikit/widgets')
    let refusals = 2
    answer = (args) => {
      if (refusals-- > 0) throw Object.assign(new Error('Too fast — try again in a moment'), { retry_after_ms: 400 })
      return { links: (args.paths as string[]).map((_p, i) => ({ ...link(i), kind: 'image' })) }
    }
    const links = ['a.png', 'b.png'].map((n) => mediaLink(`workspace/m/${n}`))
    await tick()
    expect(asked.length).toBe(1)
    await tick(460)                                      // the wait it was told, then both again in one call
    expect(asked.length).toBe(2)
    expect(asked[1]).toEqual({ paths: ['workspace/m/a.png', 'workspace/m/b.png'] })
    await tick(460)
    expect(links.map((l) => l.url)).toEqual([link(0).url, link(1).url])
    links.forEach((l) => l.release())
    // Told to wait every time: it gives up after three more asks and says why.
    refusals = 99
    const never = mediaLink('workspace/m/c.png')
    const said = never.ready.then(() => 'ok', (e: Error) => e.message)
    for (let i = 0; i < 6; i++) await tick(500)
    expect(await said).toContain('Too fast')
    expect(asked.length).toBe(3 + 4)
    // A refusal with no wait in it (not a member, not a file) is not asked again.
    answer = () => { throw new Error('not a file') }
    const gone = mediaLink('workspace/m/d.png')
    const why = gone.ready.then(() => 'ok', (e: Error) => e.message)
    await tick(2000)
    expect(await why).toBe('not a file')
    expect(asked.length).toBe(3 + 4 + 1)
  })

  it('is version 6', async () => {
    const { api } = await import('@/uikit/widgets')
    expect(api.version).toBe(6)
    expect(typeof api.dialog).toBe('function')
    expect(typeof api.mediaLink).toBe('function')
    expect(typeof api.media.share).toBe('function')
  })
})

describe('the kit dialog', () => {
  afterEach(() => {
    Object.defineProperty(window, 'visualViewport', { value: undefined, configurable: true })
    document.body.replaceChildren()
  })
  const tab = (shiftKey = false) => {
    const e = new KeyboardEvent('keydown', { key: 'Tab', shiftKey, cancelable: true })
    document.dispatchEvent(e)
    return e.defaultPrevented
  }

  it('is never taller than the visible area, follows it when the keyboard opens, and resolves with the button', async () => {
    const handlers: Record<string, () => void> = {}
    const view = { height: 600, offsetTop: 0,
      addEventListener: (t: string, cb: () => void) => { handlers[t] = cb },
      removeEventListener: (t: string) => { delete handlers[t] } }
    Object.defineProperty(window, 'visualViewport', { value: view, configurable: true })
    const answer = dialog({ title: 'Remove the booking?', body: 'It cannot come back.',
      actions: [{ label: 'Cancel', tone: 'ghost', value: 'no' }, { label: 'Remove', tone: 'danger', value: 'yes' }] })
    const box = document.querySelector('[role="dialog"]') as HTMLElement
    expect(box.getAttribute('aria-modal')).toBe('true')
    expect(document.activeElement).toBe(box)
    expect(box.style.maxHeight).toBe(`${600 - 2 * DIALOG_MARGIN_PX}px`)
    // The keyboard opens: the visible area is 280 px tall, 300 px down.
    view.height = 280
    view.offsetTop = 300
    handlers.resize()
    expect(box.style.maxHeight).toBe(`${280 - 2 * DIALOG_MARGIN_PX}px`)
    expect((box.parentElement as HTMLElement).style.top).toBe('300px')
    const buttons = [...box.querySelectorAll('button')]
    expect(buttons.map((b) => [b.textContent, b.className])).toEqual([['Cancel', 'btn sm ghost'], ['Remove', 'btn sm danger']])
    buttons[1].click()
    await expect(answer).resolves.toBe('yes')
    expect(document.querySelector('[role="dialog"]')).toBeNull()
    expect(handlers.resize).toBeUndefined()
  })

  it('keeps the keyboard inside: Tab and Shift+Tab wrap between its buttons', async () => {
    const answer = dialog({ title: 'Remove the booking?',
      actions: [{ label: 'Cancel', tone: 'ghost', value: 'no' }, { label: 'Remove', tone: 'danger', value: 'yes' }] })
    const box = document.querySelector('[role="dialog"]') as HTMLElement
    const [cancel, remove] = [...box.querySelectorAll('button')]
    // From the box itself, Shift+Tab goes to the last button, Tab from the
    // last to the first: the focus never leaves for the page behind.
    expect(tab(true)).toBe(true)
    expect(document.activeElement).toBe(remove)
    expect(tab()).toBe(true)
    expect(document.activeElement).toBe(cancel)
    expect(tab(true)).toBe(true)
    expect(document.activeElement).toBe(remove)
    // Between two buttons the browser's own Tab moves it.
    cancel.focus()
    expect(tab()).toBe(false)
    remove.click()
    await expect(answer).resolves.toBe('yes')
  })

  it('brings Tab in from outside its box: Tab to the first control, Shift+Tab to the last', async () => {
    const outside = document.createElement('button')
    document.body.appendChild(outside)
    const answer = dialog({ title: 'Remove the booking?',
      actions: [{ label: 'Cancel', tone: 'ghost', value: 'no' }, { label: 'Remove', tone: 'danger', value: 'yes' }] })
    const [cancel, remove] = [...document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')]
    outside.focus()
    expect(tab()).toBe(true)
    expect(document.activeElement).toBe(cancel)
    outside.focus()
    expect(tab(true)).toBe(true)
    expect(document.activeElement).toBe(remove)
    remove.click()
    await expect(answer).resolves.toBe('yes')
  })

  it('answers keys in the top dialog alone: Tab moves inside it and one Escape closes it', async () => {
    const under = dialog({ title: 'Booking', actions: [{ label: 'Close', value: 'close' }] })
    const top = dialog({ title: 'Guests',
      actions: [{ label: 'One', value: '1' }, { label: 'Two', value: '2' }, { label: 'Three', value: '3' }] })
    const [underBox, topBox] = [...document.querySelectorAll<HTMLElement>('[role="dialog"]')]
    const [one, , three] = [...topBox.querySelectorAll('button')]
    one.focus()
    expect(tab()).toBe(false)
    expect(document.activeElement).toBe(one)
    three.focus()
    expect(tab()).toBe(true)
    expect(document.activeElement).toBe(one)
    expect(tab(true)).toBe(true)
    expect(document.activeElement).toBe(three)
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }))
    await expect(top).resolves.toBe('')
    expect(topBox.isConnected).toBe(false)
    expect(underBox.isConnected).toBe(true)
    // The focus is back on the one under it, which answers again.
    expect(document.activeElement).toBe(underBox)
    expect(tab(true)).toBe(true)
    expect(document.activeElement).toBe(underBox.querySelector('button'))
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }))
    await expect(under).resolves.toBe('')
  })

  it('changes nothing on a second close: the dialog under it still answers Tab and Escape', async () => {
    const under = dialog({ title: 'Booking', actions: [{ label: 'Close', value: 'close' }] })
    const top = dialog({ title: 'Guests', actions: [{ label: 'Done', value: 'done' }] })
    const [underBox, topBox] = [...document.querySelectorAll<HTMLElement>('[role="dialog"]')]
    const done = topBox.querySelector('button')!
    done.click()
    done.click()
    await expect(top).resolves.toBe('done')
    expect(document.activeElement).toBe(underBox)
    expect(tab(true)).toBe(true)
    expect(document.activeElement).toBe(underBox.querySelector('button'))
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }))
    await expect(under).resolves.toBe('')
  })

  it('skips a control that cannot take the focus: a hidden field first in a form', async () => {
    const form = document.createElement('form')
    const secret = document.createElement('input')
    secret.hidden = true
    const name = document.createElement('input')
    form.append(secret, name)
    const answer = dialog({ title: 'Your name', body: form,
      actions: [{ label: 'Cancel', value: 'no' }, { label: 'Save', tone: 'primary', value: 'yes' }] })
    const save = [...document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')][1]
    name.focus()
    expect(tab(true)).toBe(true)
    expect(document.activeElement).toBe(save)
    expect(tab()).toBe(true)
    expect(document.activeElement).toBe(name)
    save.click()
    await expect(answer).resolves.toBe('yes')
  })

  it('names two dialogs opened at once by two titles', async () => {
    const first = dialog({ title: 'One' })
    const second = dialog({ title: 'Two' })
    const boxes = [...document.querySelectorAll('[role="dialog"]')]
    const titles = boxes.map((b) => b.getAttribute('aria-labelledby'))
    expect(new Set(titles).size).toBe(2)
    expect(boxes.map((b) => document.getElementById(b.getAttribute('aria-labelledby')!)?.textContent)).toEqual(['One', 'Two'])
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await Promise.all([first, second])
  })

  it('closes on Escape and on a press outside with an empty answer', async () => {
    const first = dialog({ title: 'Note' })
    expect(document.querySelector('.ot-dialog-actions button')?.textContent).toBe('OK')
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await expect(first).resolves.toBe('')
    const second = dialog({ title: 'Note' })
    ;(document.querySelector('.ot-dialog-back') as HTMLElement).click()
    await expect(second).resolves.toBe('')
  })
})
