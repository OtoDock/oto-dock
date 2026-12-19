import { describe, it, expect, vi } from 'vitest'
import { useState } from 'react'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'

import type { PinnedApp } from '@/api/apps'

// The overlay is about strip/approval composition here — stub the sandboxed
// frame and the registry hook. The stub numbers its mounts, so a test can
// tell a fresh frame from a reused instance.
const frameMounts = vi.hoisted(() => ({ n: 0 }))
const frameProps = vi.hoisted(() => ({ current: null as any }))
vi.mock('@/components/apps/AppFrame', async () => {
  const { useState } = await import('react')
  return {
    default: (props: { app: { slug: string }; agent: string; onSendPrompt?: unknown }) => {
      const [mount] = useState(() => ++frameMounts.n)
      frameProps.current = props
      return <div data-testid="app-frame" data-mount={mount} data-agent={props.agent}>{props.app.slug}</div>
    },
  }
})
const appsData = vi.hoisted(() => ({ current: [] as unknown[] }))
// A desktop (hover-capable) window, so the chips render draggable and the
// placed row's exclusion is a real assertion (the overlay reads matchMedia
// once at import).
vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: (query: string) => ({ matches: false, media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}, onchange: null, dispatchEvent: () => false }),
  })
})
const reorderMutate = vi.hoisted(() => vi.fn((_ids: string[]) => Promise.resolve()))
// The rollback mutation: the host passes per-call callbacks, a test fires them.
const rollbackMutate = vi.hoisted(() => vi.fn())
const unpinMutate = vi.hoisted(() => vi.fn((_id: string) => Promise.resolve()))
// An app that follows its source: the host passes per-call callbacks too.
const followCalls = vi.hoisted(() => ({ take: vi.fn(), send: vi.fn(), stop: vi.fn() }))
const copied = vi.hoisted(() => ({ current: '' }))
vi.mock('@/lib/copyText', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/copyText')>()),
  copyOrSay: async (text: string) => { copied.current = text; return true },
}))
// One mock of the module for the whole file: of two registrations for one
// module either can land last, so the second is never sure to win.
vi.mock('@/api/apps', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/apps')>()),
  useApps: () => ({ data: appsData.current, isLoading: false }),
  useUnpinApp: () => ({ mutateAsync: unpinMutate, isPending: false }),
  useRollbackApp: () => ({ mutate: rollbackMutate, isPending: false }),
  useReorderApps: () => ({ mutateAsync: reorderMutate, isPending: false }),
  useTakeRelease: () => ({ mutate: followCalls.take, isPending: false }),
  useSendToSource: () => ({ mutate: followCalls.send, isPending: false }),
  useStopFollowing: () => ({ mutate: followCalls.stop, isPending: false }),
}))
vi.mock('@/components/sharing/SharePopover', () => ({
  default: ({ app }: { app: { id: string } }) => <div data-testid="share-popover">{app.id}</div>,
}))
// The share mutations a placed row uses; the apps-route ones
// stay real so a plain row's hide still posts to its own route.
const shareCalls = vi.hoisted(() => ({ hide: vi.fn(async () => ({})), unhide: vi.fn(async () => ({})), patch: vi.fn(async () => ({})) }))
vi.mock('@/api/shares', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/shares')>()),
  useHideShare: () => ({ mutateAsync: shareCalls.hide }),
  useUnhideShare: () => ({ mutateAsync: shareCalls.unhide }),
  usePatchShare: () => ({ mutate: shareCalls.patch, mutateAsync: shareCalls.patch }),
}))

import AppsOverlay from '@/components/apps/AppsOverlay'
import { onAppToast } from '@/lib/appToasts'
import { appChipClass, unpinWords } from '@/components/apps/appRow'
import { rollbackNoticeText } from '@/api/apps'

// jsdom has no ResizeObserver (the strip's fade-edge recompute).
class RO {
  observe() {}
  unobserve() {}
  disconnect() {}
}
;(globalThis as { ResizeObserver?: unknown }).ResizeObserver ??= RO

function mkApp(slug: string, over: Partial<PinnedApp> = {}): PinnedApp {
  return {
    id: `id-${slug}`, slug, title: slug, scope: 'shared', position: 0,
    rel_path: `workspace/apps/${slug}.html`, updated_at: '', actions: [],
    actions_sig: '', actions_approved: true, approval_stale: false,
    can_approve: true, can_manage: true, hidden_for_me: false, ...over,
  }
}

function LocationProbe() {
  const loc = useLocation()
  return <div data-testid="loc">{loc.pathname + loc.search}</div>
}

function renderOverlay(path = '/chat/dev', fold: { folded?: boolean; onUnfold?: () => void; onSendText?: (text: string) => void } = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <AppsOverlay agent="dev" {...fold} />
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const openMenu = (title: string) => fireEvent.click(screen.getByLabelText(`Options for ${title}`))
const loc = () => screen.getByTestId('loc').textContent

describe('AppsOverlay — chip strip visibility', () => {
  it('a single PERSONAL app renders frame-only (no tab chrome)', () => {
    appsData.current = [mkApp('brief', { scope: 'personal' })]
    renderOverlay()
    expect(screen.getByTestId('app-frame')).toBeTruthy()
    // No chip for the app — the strip is hidden entirely; the menu sits in
    // the frame's corner.
    expect(screen.queryByRole('button', { name: 'brief' })).toBeNull()
    expect(screen.getByLabelText('Options for brief')).toBeTruthy()
  })

  it('two apps bring the strip back', () => {
    appsData.current = [mkApp('brief'), mkApp('ops')]
    renderOverlay()
    expect(screen.getByRole('button', { name: 'brief' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'ops' })).toBeTruthy()
  })

  it('a single SHARED app hides the strip too — the menu moves to the corner', () => {
    appsData.current = [mkApp('team')]
    renderOverlay()
    expect(screen.getByTestId('app-frame')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'team' })).toBeNull()
    expect(screen.getByLabelText('Options for team')).toBeTruthy()
  })

  it('the menu lives on the ACTIVE chip with 2+ apps or when hidden apps keep the strip', () => {
    appsData.current = [mkApp('brief'), mkApp('ops')]
    const { unmount } = renderOverlay()
    expect(screen.getByRole('button', { name: 'brief' })).toBeTruthy()
    expect(screen.getAllByLabelText(/Options for /)).toHaveLength(1)
    expect(screen.getByLabelText('Options for brief')).toBeTruthy()
    unmount()
    appsData.current = [mkApp('team'), mkApp('parked', { hidden_for_me: true })]
    renderOverlay()
    // One visible app but hidden ones exist → strip stays (restore chips
    // need a home) and the chip carries the menu.
    expect(screen.getByRole('button', { name: 'team' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '+1 hidden' })).toBeTruthy()
    expect(screen.getAllByLabelText(/Options for /)).toHaveLength(1)
  })

  it('the menu opens full screen, and Share opens the popover for whoever may manage the row', () => {
    appsData.current = [mkApp('brief')]
    const { unmount } = renderOverlay()
    openMenu('brief')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Share' }))
    expect(screen.getByTestId('share-popover').textContent).toBe('id-brief')
    openMenu('brief')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Open full screen' }))
    expect(loc()).toBe('/apps/id-brief')
    unmount()
    // A viewer of the row (or a grantee) has no Share; a granted personal
    // app can be hidden from the viewer's own list.
    appsData.current = [mkApp('theirs', { scope: 'personal', can_manage: false, granted: true })]
    renderOverlay()
    openMenu('theirs')
    expect(screen.queryByRole('menuitem', { name: 'Share' })).toBeNull()
    expect(screen.getByRole('menuitem', { name: 'Hide for me' })).toBeTruthy()
  })

  it('offers Roll back only while a previous release exists', () => {
    appsData.current = [mkApp('brief', { has_previous_release: true })]
    const { unmount } = renderOverlay()
    openMenu('brief')
    expect(screen.getByRole('menuitem', { name: 'Roll back' })).toBeTruthy()
    unmount()
    appsData.current = [mkApp('brief', { has_previous_release: false })]
    renderOverlay()
    openMenu('brief')
    expect(screen.queryByRole('menuitem', { name: 'Roll back' })).toBeNull()
  })

  it('the active tab rides ?app= — read on arrival, written on switch', () => {
    appsData.current = [mkApp('brief'), mkApp('ops')]
    renderOverlay('/chat/dev?app=id-ops')
    expect(screen.getByTestId('app-frame').textContent).toBe('ops')
    fireEvent.click(screen.getByRole('button', { name: 'brief' }))
    expect(screen.getByTestId('app-frame').textContent).toBe('brief')
    expect(loc()).toBe('/chat/dev?app=id-brief')
  })

  it('Roll back asks first, then reports which release serves and what happened to the data', () => {
    rollbackMutate.mockClear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 4, has_previous_release: true })]
    renderOverlay()
    openMenu('board')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Roll back' }))
    const confirm = screen.getByTestId('app-rollback-confirm')
    expect(confirm.textContent).toContain('Roll back “board” to the previous release?')
    expect(confirm.textContent).toContain('Roll back “board” to the previous release? Everyone switches at once. Its data goes back too. The newer data is kept as a backup.')
    expect(confirm.textContent).not.toContain('server')
    // Cancel: nothing moves.
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByTestId('app-rollback-confirm')).toBeNull()
    expect(rollbackMutate).not.toHaveBeenCalled()
    // Confirm: one mutation, and the result lands on the card slot.
    openMenu('board')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Roll back' }))
    fireEvent.click(screen.getByRole('button', { name: 'Roll back' }))
    expect(rollbackMutate).toHaveBeenCalledTimes(1)
    const [id, callbacks] = rollbackMutate.mock.calls[0]
    expect(id).toBe('id-board')
    act(() => { callbacks.onSuccess({ release: 3, screens: 2, db_restored: true, snapshot: 'rollback-x.sqlite' }) })
    const notice = screen.getByTestId('app-rollback-notice')
    expect(notice.textContent).toContain('Release 3 serves again.')
    expect(notice.textContent).toContain('Its data went back to before release 4. The newer data is kept as a backup.')
    fireEvent.click(screen.getByLabelText('Dismiss'))
    expect(screen.queryByTestId('app-rollback-notice')).toBeNull()
    // A refusal shows its reason the same way.
    openMenu('board')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Roll back' }))
    fireEvent.click(screen.getByRole('button', { name: 'Roll back' }))
    act(() => { rollbackMutate.mock.calls[1][1].onError(new Error('a release is waiting for approval')) })
    expect(screen.getByTestId('app-rollback-notice').textContent).toContain('Roll back failed: a release is waiting for approval')
  })

  it('the rollback sentence has three outcomes', () => {
    const file = mkApp('brief')
    const folder = mkApp('board', { kind: 'folder' })
    expect(rollbackNoticeText(file, 2, { release: 1, screens: 0 })).toBe('Release 1 serves again.')
    expect(rollbackNoticeText(folder, 5, { release: 4, screens: 1, db_restored: true, snapshot: 's' }))
      .toContain('Its data went back to before release 5. The newer data is kept as a backup.')
    expect(rollbackNoticeText(folder, 5, { release: 4, screens: 1, db_restored: false }))
      .toContain('No copy from before release 5 exists, so the app keeps its current data.')
  })

  it('a tab switch mounts a fresh frame — one instance never serves two apps', () => {
    appsData.current = [mkApp('brief'), mkApp('ops', { kind: 'folder', release_sha: 'abc' })]
    renderOverlay()
    const first = screen.getByTestId('app-frame').getAttribute('data-mount')
    fireEvent.click(screen.getByRole('button', { name: 'ops' }))
    const second = screen.getByTestId('app-frame').getAttribute('data-mount')
    expect(screen.getByTestId('app-frame').textContent).toBe('ops')
    expect(second).not.toBe(first)
    // Back again: another fresh instance, not the first one revived.
    fireEvent.click(screen.getByRole('button', { name: 'brief' }))
    expect(screen.getByTestId('app-frame').getAttribute('data-mount')).not.toBe(first)
  })
})

describe('AppsOverlay — folded while the app has the focus', () => {
  it('the strip folds to a bar with no words, named for a screen reader; a tap opens it and the focus lands on the tab', () => {
    appsData.current = [mkApp('brief'), mkApp('ops')]
    const onUnfold = vi.fn()
    function Folding() {
      const [folded, setFolded] = useState(true)
      return <AppsOverlay agent="dev" folded={folded} onUnfold={() => { onUnfold(); setFolded(false) }} />
    }
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><MemoryRouter initialEntries={['/chat/dev']}><Folding /></MemoryRouter></QueryClientProvider>)
    const handle = screen.getByTestId('apps-strip-handle')
    expect(handle.textContent).toBe('')
    expect(handle.getAttribute('aria-label')).toBe('brief')
    expect(handle.getAttribute('aria-expanded')).toBeNull()
    expect(screen.getByText('ops').closest('[inert]')).toBeTruthy()
    // The menu stays on its folded chip: no second one over the app's own bar.
    expect(screen.getAllByLabelText('Options for brief')).toHaveLength(1)
    expect(screen.getByLabelText('Options for brief').closest('[inert]')).toBeTruthy()
    fireEvent.click(handle)
    expect(onUnfold).toHaveBeenCalledTimes(1)
    expect(screen.queryByTestId('apps-strip-handle')).toBeNull()
    expect(document.activeElement?.getAttribute('title')).toBe('brief, shared')
    expect(document.activeElement?.closest('[inert]')).toBeNull()
  })

  it('a single app has no strip to fold, and an open strip has no handle', () => {
    appsData.current = [mkApp('team')]
    const { unmount } = renderOverlay('/chat/dev', { folded: true })
    expect(screen.queryByTestId('apps-strip-handle')).toBeNull()
    unmount()
    appsData.current = [mkApp('brief'), mkApp('ops')]
    renderOverlay()
    expect(screen.queryByTestId('apps-strip-handle')).toBeNull()
    expect(screen.getByRole('button', { name: 'ops' }).closest('[inert]')).toBeNull()
  })
})

describe('AppsOverlay — per-user hide of shared pins (S2)', () => {
  it('a viewer gets Hide-for-me but no team-wide unpin', () => {
    appsData.current = [mkApp('team', { can_manage: false, can_approve: false })]
    renderOverlay()
    openMenu('team')
    expect(screen.getByRole('menuitem', { name: 'Hide for me' })).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: /Unpin/ })).toBeNull()
  })

  it('an editor gets BOTH Hide-for-me and Unpin-for-everyone, unpin behind a confirm', () => {
    appsData.current = [mkApp('team')]
    renderOverlay()
    openMenu('team')
    expect(screen.getByRole('menuitem', { name: 'Hide for me' })).toBeTruthy()
    fireEvent.click(screen.getByRole('menuitem', { name: 'Unpin for everyone' }))
    expect(screen.getByText(/Unpin “team” for everyone\?/)).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Unpin for everyone' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeTruthy()
  })

  it('a personal row keeps the single Unpin (no hide entry)', () => {
    appsData.current = [mkApp('mine', { scope: 'personal' }), mkApp('team')]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: 'mine' }))
    openMenu('mine')
    expect(screen.getByRole('menuitem', { name: 'Unpin' })).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: 'Hide for me' })).toBeNull()
  })

  it('hidden rows leave the strip and surface under "+N hidden" → restore', () => {
    appsData.current = [mkApp('team'), mkApp('parked', { hidden_for_me: true })]
    renderOverlay()
    // Parked chip is off the strip…
    expect(screen.queryByRole('button', { name: 'parked' })).toBeNull()
    // …and the hidden affordance expands to a restore chip.
    fireEvent.click(screen.getByRole('button', { name: '+1 hidden' }))
    expect(screen.getByRole('button', { name: /parked ↺/ })).toBeTruthy()
  })

  it('all shared apps hidden → restore chips render in the empty state', () => {
    appsData.current = [mkApp('parked', { hidden_for_me: true })]
    renderOverlay()
    expect(screen.getByText('All shared apps are hidden')).toBeTruthy()
    expect(screen.getByRole('button', { name: /parked ↺/ })).toBeTruthy()
  })
})

describe('AppsOverlay — a row placed here by a share', () => {
  const placement = {
    kind: 'agent' as const, share_id: 'sh-1', from_agent: 'ops', from_agent_name: 'Ops Desk',
    agent: 'dev', role_cap: 'editor' as const, shared_by: 'u-nora', shared_by_name: 'Nora', can_remove: false,
  }
  const placed = (over: Partial<PinnedApp> = {}) => mkApp('register', {
    agent: 'ops', can_manage: false, can_approve: false, viewer_role: 'viewer', placement, ...over,
  })

  it('the frame gets the row\'s own agent and no send_prompt; the chip carries the mark', () => {
    appsData.current = [mkApp('brief'), placed()]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    expect(frameProps.current.agent).toBe('ops')
    expect(frameProps.current.onSendPrompt).toBeUndefined()
    expect(screen.getByTestId('placed-mark')).toBeTruthy()
    expect(screen.getByTitle('register · from Ops Desk')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /^brief$/ }))
    expect(frameProps.current.agent).toBe('dev')
  })

  it('the menu is the reduced one: hide through the share, where it comes from, no management', () => {
    appsData.current = [mkApp('brief'), placed()]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    expect(screen.queryByRole('menuitem', { name: 'Share' })).toBeNull()
    expect(screen.queryByRole('menuitem', { name: /Unpin/ })).toBeNull()
    expect(screen.queryByRole('menuitem', { name: 'Remove from this agent' })).toBeNull()
    expect(screen.queryByRole('menuitem', { name: 'Remove for me' })).toBeNull()
    fireEvent.click(screen.getByRole('menuitem', { name: 'Where it comes from' }))
    expect(screen.getByTestId('app-where-from').textContent).toContain('comes from Ops Desk, shared by Nora with this agent')
    openMenu('register')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Hide for me' }))
    expect(shareCalls.hide).toHaveBeenCalledWith({ id: 'sh-1', agent: 'dev' })
  })

  it('says which sessions may call a placed app\'s exported methods, from the share\'s kind and cap', () => {
    const exports = { methods: { status: { description: 's' }, 'update-project': { description: 'w', min_role: 'editor' as const } } }
    appsData.current = [mkApp('brief'), placed({ exports, viewer_role: 'manager' })]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Where it comes from' }))
    expect(screen.getByTestId('app-where-from').textContent).toContain(
      'You use it as manager. Chats and tasks of this agent may call its 2 exported methods, up to editor. A task with no person may call only the methods open to every role.')
    cleanup()
    appsData.current = [mkApp('brief'), placed({ exports, placement: { ...placement, kind: 'person', role_cap: 'viewer' } })]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Where it comes from' }))
    expect(screen.getByTestId('app-where-from').textContent).toContain('with you. You use it as viewer. Your own chats and tasks here may call its 2 exported methods as viewer. This works in your personal space only, never on a Shared-only agent.')
    cleanup()
    appsData.current = [mkApp('brief'), placed()]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Where it comes from' }))
    expect(screen.getByTestId('app-where-from').textContent).not.toContain('may call')
  })

  it('an editor of this agent removes it behind a confirm, which revokes the share', () => {
    appsData.current = [mkApp('brief'), placed({ placement: { ...placement, can_remove: true } })]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove from this agent' }))
    expect(shareCalls.patch).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Remove from this agent' }))
    expect(shareCalls.patch).toHaveBeenCalledWith({ id: 'sh-1', revoke: true })
  })

  it('a removal the server refuses says so in a toast and the chip comes back with the list', async () => {
    shareCalls.patch.mockRejectedValueOnce(new Error('Share not found'))
    const toasts: unknown[] = []
    const off = onAppToast((t) => toasts.push(t))
    appsData.current = [mkApp('brief'), placed({ placement: { ...placement, can_remove: true } })]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove from this agent' }))
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Remove from this agent' })) })
    off()
    expect(toasts).toEqual([{ title: '“register” was not removed', body: 'Share not found', severity: 'warning' }])
  })

  it('a hidden placed row restores through the share, and a placed row is never dragged', () => {
    appsData.current = [mkApp('brief'), mkApp('ops'), placed({ hidden_for_me: true })]
    const first = renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: '+1 hidden' }))
    fireEvent.click(screen.getByRole('button', { name: 'register ↺' }))
    expect(shareCalls.unhide).toHaveBeenCalledWith({ id: 'sh-1', agent: 'dev' })
    first.unmount()
    appsData.current = [mkApp('brief'), placed()]
    const { unmount } = renderOverlay()
    unmount()
    renderOverlay()
    expect(screen.getByRole('button', { name: /^brief$/ }).getAttribute('draggable')).toBe('true')
    expect(screen.getByRole('button', { name: /register/ }).getAttribute('draggable')).toBe('false')
  })

  it('a drop reorders the agent\'s own rows only; the placed row stays last in the cache and out of the payload', () => {
    reorderMutate.mockClear()
    appsData.current = [mkApp('brief'), mkApp('ops'), placed()]
    renderOverlay()
    fireEvent.dragStart(screen.getByRole('button', { name: /^brief$/ }))
    fireEvent.drop(screen.getByRole('button', { name: /^ops$/ }))
    expect(reorderMutate).toHaveBeenCalledWith(['id-ops', 'id-brief'])
    expect(reorderMutate.mock.calls[0][0]).not.toContain(placed().id)
    // A drop onto the placed row, or dragging it, moves nothing.
    reorderMutate.mockClear()
    fireEvent.dragStart(screen.getByRole('button', { name: /register/ }))
    fireEvent.drop(screen.getByRole('button', { name: /^brief$/ }))
    fireEvent.dragStart(screen.getByRole('button', { name: /^brief$/ }))
    fireEvent.drop(screen.getByRole('button', { name: /register/ }))
    expect(reorderMutate).not.toHaveBeenCalled()
  })

  it('beside a team\'s row the person\'s own share is theirs to remove, and the app stays', () => {
    shareCalls.hide.mockClear()
    shareCalls.patch.mockClear()
    appsData.current = [mkApp('brief'), placed({ placement: { ...placement, own_share_id: 'mine-1' } })]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    expect(screen.getByRole('menuitem', { name: 'Hide for me' })).toBeTruthy()
    expect(screen.getByRole('menuitem', { name: 'Remove for me' }).getAttribute('title')).toBe(
      'Ends your own share. The app stays here because it is shared with this agent.')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove for me' }))
    expect(screen.getByTestId('app-remove-confirm').textContent).toBe(
      'End your own share of “register”? The app stays here because it is shared with this agent.Remove for meCancel')
    fireEvent.click(screen.getByRole('button', { name: 'Remove for me' }))
    expect(shareCalls.patch).toHaveBeenCalledWith({ id: 'mine-1', revoke: true })
    // The app stays through the team's share: so does its tab.
    expect(frameProps.current.agent).toBe('ops')
  })

  it('beside a department\'s row the confirm names the department that keeps the app', () => {
    appsData.current = [mkApp('brief'), placed({ placement: { ...placement, kind: 'department', own_share_id: 'mine-2' } })]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    expect(screen.getByRole('menuitem', { name: 'Remove for me' }).getAttribute('title')).toBe(
      'Ends your own share. The app stays here because it is shared with this agent’s department.')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove for me' }))
    expect(screen.getByTestId('app-remove-confirm').textContent).toBe(
      'End your own share of “register”? The app stays here because it is shared with this agent’s department.Remove for meCancel')
  })

  it('a person\'s own placement offers Remove for me in place of hide, which revokes their share behind a confirm', () => {
    shareCalls.hide.mockClear()
    shareCalls.patch.mockClear()
    appsData.current = [mkApp('brief'), placed({ placement: { ...placement, kind: 'person', role_cap: 'viewer' } })]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    expect(screen.queryByRole('menuitem', { name: 'Hide for me' })).toBeNull()
    expect(screen.queryByRole('menuitem', { name: 'Remove from this agent' })).toBeNull()
    expect(screen.getByRole('menuitem', { name: 'Where it comes from' })).toBeTruthy()
    expect(screen.getByRole('menuitem', { name: 'Remove for me' }).getAttribute('title')).toBe(
      'Removes the share. The person who shared it can share it again.')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove for me' }))
    expect(shareCalls.patch).not.toHaveBeenCalled()
    expect(screen.getByTestId('app-remove-confirm').textContent).toBe(
      'Remove “register” from your apps? Nora can share it again.Remove for meCancel')
    fireEvent.click(screen.getByRole('button', { name: 'Remove for me' }))
    expect(shareCalls.patch).toHaveBeenCalledWith({ id: 'sh-1', revoke: true })
    expect(shareCalls.hide).not.toHaveBeenCalled()
    expect(screen.queryByTestId('app-remove-confirm')).toBeNull()
    // Without the sharer's name the sentence still reads whole.
    cleanup()
    appsData.current = [mkApp('brief'), placed({ placement: { ...placement, kind: 'person', shared_by_name: '' } })]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove for me' }))
    expect(screen.getByTestId('app-remove-confirm').textContent).toContain(
      'from your apps? The person who shared it can share it again.')
  })

  it('the remove confirm acts on the share it was opened for: a new identity hides it, a tab switch cancels it', () => {
    shareCalls.patch.mockClear()
    const person = { ...placement, kind: 'person' as const, role_cap: 'viewer' as const }
    appsData.current = [mkApp('brief'), placed({ placement: person })]
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    // A fresh element each time, so a rerender reads the list again.
    const tree = () => (
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/chat/dev']}>
          <AppsOverlay agent="dev" />
        </MemoryRouter>
      </QueryClientProvider>
    )
    const { rerender } = render(tree())
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove for me' }))
    expect(screen.getByTestId('app-remove-confirm')).toBeTruthy()
    // A refetch: a team share made meanwhile now owns the row.
    appsData.current = [mkApp('brief'), placed({ placement: { ...placement, share_id: 'sh-2', can_remove: true } })]
    rerender(tree())
    expect(screen.queryByTestId('app-remove-confirm')).toBeNull()
    expect(shareCalls.patch).not.toHaveBeenCalled()
    // Back to the person's own row: a tab switch drops an armed confirm.
    appsData.current = [mkApp('brief'), placed({ placement: person })]
    rerender(tree())
    openMenu('register')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove for me' }))
    expect(screen.getByTestId('app-remove-confirm')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /^brief$/ }))
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    expect(screen.queryByTestId('app-remove-confirm')).toBeNull()
  })

  it('a hidden person placement restores through its share', () => {
    shareCalls.unhide.mockClear()
    appsData.current = [mkApp('brief'), placed({ hidden_for_me: true, placement: { ...placement, kind: 'person' } })]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: '+1 hidden' }))
    fireEvent.click(screen.getByRole('button', { name: 'register ↺' }))
    expect(shareCalls.unhide).toHaveBeenCalledWith({ id: 'sh-1', agent: 'dev' })
  })

  it('a department placement\'s remove names the whole department', () => {
    shareCalls.patch.mockClear()
    appsData.current = [mkApp('brief'), placed({ placement: { ...placement, kind: 'department', can_remove: true } })]
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: /register/ }))
    openMenu('register')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove from this agent' }))
    expect(screen.getByTestId('app-remove-confirm').textContent).toContain('from every agent of the department')
    fireEvent.click(screen.getByRole('button', { name: 'Remove from the department' }))
    expect(shareCalls.patch).toHaveBeenCalledWith({ id: 'sh-1', revoke: true })
  })
})

describe('AppsOverlay — the chip of a row a share brought here', () => {
  const placement = {
    kind: 'agent' as const, share_id: 'sh-1', from_agent: 'ops', from_agent_name: 'Ops Desk',
    agent: 'dev', role_cap: 'viewer' as const, shared_by: 'u-nora', shared_by_name: 'Nora', can_remove: false,
  }
  const chip = (name: RegExp) => screen.getByRole('button', { name })
  const classes = (el: HTMLElement) => el.className.split(/\s+/)

  it('fills by whose it is and borders every shared-in row in the information colour, the home rows unchanged', () => {
    appsData.current = [
      mkApp('team'),
      mkApp('mine', { scope: 'personal' }),
      mkApp('person', { agent: 'ops', can_manage: false, placement: { ...placement, kind: 'person' } }),
      mkApp('board', { agent: 'ops', can_manage: false, placement }),
      mkApp('dept', { agent: 'ops', can_manage: false, placement: { ...placement, kind: 'department' } }),
      mkApp('colleague', { scope: 'personal', can_manage: false, granted: true }),
    ]
    renderOverlay()
    // The active home row (the first) is the agent fill with its own border.
    expect(classes(chip(/^team$/))).toEqual(expect.arrayContaining(['bg-accent-agent-fill', 'text-on-solid', 'border-accent-agent-fill']))
    expect(classes(chip(/^mine$/))).toEqual(expect.arrayContaining(['bg-action-subtle', 'text-link', 'border-transparent']))
    expect(classes(chip(/^person$/))).toEqual(expect.arrayContaining(['bg-action-subtle', 'text-link', 'border-status-info-solid']))
    expect(classes(chip(/^board$/))).toEqual(expect.arrayContaining(['bg-accent-agent-bg', 'border-status-info-solid']))
    expect(classes(chip(/^dept$/))).toEqual(expect.arrayContaining(['bg-accent-agent-bg', 'border-status-info-solid']))
    expect(classes(chip(/^colleague$/))).toEqual(expect.arrayContaining(['bg-action-subtle', 'border-status-info-solid']))
    expect(chip(/^team$/).className).not.toContain('status-info')
    expect(chip(/^mine$/).className).not.toContain('status-info')
    // The share mark on every shared-in row, never on a home row.
    expect(screen.getAllByTestId('placed-mark')).toHaveLength(4)
    expect(chip(/^team$/).querySelector('[data-testid="placed-mark"]')).toBeNull()
    // Active, a shared-in chip keeps its fill and adds the ring.
    fireEvent.click(chip(/^person$/))
    expect(classes(chip(/^person$/))).toEqual(expect.arrayContaining(['bg-action', 'text-action-fg', 'border-status-info-solid', 'ring-2', 'ring-status-info-solid']))
    fireEvent.click(chip(/^board$/))
    expect(classes(chip(/^board$/))).toEqual(expect.arrayContaining(['bg-accent-agent-fill', 'text-on-solid', 'border-status-info-solid', 'ring-2']))
  })

  it('appChipClass: the fill follows ownership, the information border follows the share', () => {
    const p = (kind: 'person' | 'agent' | 'department') => ({ scope: 'shared' as const, placement: { ...placement, kind } })
    expect(appChipClass({ scope: 'shared' }, false)).toBe('bg-accent-agent-bg text-accent-agent-fg border-accent-agent-border hover:text-primary')
    expect(appChipClass({ scope: 'personal' }, true)).toBe('bg-action text-action-fg border-action')
    expect(appChipClass(p('person'), false)).toBe('bg-action-subtle text-link border-status-info-solid hover:bg-action-subtle-hover hover:text-primary')
    expect(appChipClass(p('agent'), false)).toBe('bg-accent-agent-bg text-accent-agent-fg border-status-info-solid hover:text-primary')
    expect(appChipClass(p('department'), true)).toBe('bg-accent-agent-fill text-on-solid border-status-info-solid ring-2 ring-status-info-solid ring-offset-1 ring-offset-surface-page')
    expect(appChipClass({ scope: 'personal', granted: true }, true)).toBe('bg-action text-action-fg border-status-info-solid ring-2 ring-status-info-solid ring-offset-1 ring-offset-surface-page')
  })
})

describe('AppsOverlay — the soft unpin of an app that runs a server says Stop app', () => {
  const server = { kind: 'folder' as const, has_server: true }

  it('a shared server app reads Stop app for everyone, and the confirm says what is kept', () => {
    unpinMutate.mockClear()
    appsData.current = [mkApp('board', server)]
    renderOverlay()
    openMenu('board')
    expect(screen.queryByRole('menuitem', { name: /Unpin/ })).toBeNull()
    fireEvent.click(screen.getByRole('menuitem', { name: 'Stop app for everyone' }))
    expect(unpinMutate).not.toHaveBeenCalled()
    expect(screen.getByTestId('app-unpin-confirm').textContent).toBe(
      'Stop “board” for everyone? Stops the app and keeps its data. To start it, ask the agent to pin it again. Pinning it again deploys the working copy, which may need an approval. If it is shared, its shares stay paused until they are resumed.Stop app for everyoneCancel')
    fireEvent.click(screen.getByRole('button', { name: 'Stop app for everyone' }))
    expect(unpinMutate).toHaveBeenCalledWith('id-board')
  })

  it('a personal server app reads Stop app; a folder app with no live server and a single-file app unpin', () => {
    appsData.current = [mkApp('mine', { ...server, scope: 'personal' })]
    renderOverlay()
    openMenu('mine')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Stop app' }))
    expect(screen.getByTestId('app-unpin-confirm').textContent).toContain('Stop “mine”? Stops the app and keeps its data.')
    cleanup()
    appsData.current = [mkApp('static', { kind: 'folder', has_server: false })]
    renderOverlay()
    openMenu('static')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Unpin for everyone' }))
    expect(screen.getByTestId('app-unpin-confirm').textContent).toBe(
      'Unpin “static” for everyone? The workspace file and the approved actions are kept. Ask the agent to pin it back anytime. If it is shared, its shares stay paused until they are resumed.Unpin for everyoneCancel')
    cleanup()
    appsData.current = [mkApp('page', { scope: 'personal', has_server: true })]
    renderOverlay()
    openMenu('page')
    expect(screen.getByRole('menuitem', { name: 'Unpin' })).toBeTruthy()
  })

  it('unpinWords: Stop only for a folder app whose live release runs a server', () => {
    const row = { title: 'Board', slug: 'board' }
    expect(unpinWords({ ...row, scope: 'shared', kind: 'folder', has_server: true }).action).toBe('Stop app for everyone')
    expect(unpinWords({ ...row, scope: 'personal', kind: 'folder', has_server: true }).question).toBe('Stop “Board”?')
    expect(unpinWords({ ...row, scope: 'shared', kind: 'folder', has_server: false }).action).toBe('Unpin for everyone')
    expect(unpinWords({ ...row, scope: 'shared', kind: 'folder' }).action).toBe('Unpin for everyone')
    expect(unpinWords({ ...row, scope: 'personal', kind: 'file', has_server: true }).action).toBe('Unpin')
  })
})

// ─── An app that follows another agent's app (services/apps/app_follow.py): the card's three states, Not now, the menu rows ───

import { showsFollowCard } from '@/components/apps/AppFollowCard.helpers'

const follows = (over: Partial<NonNullable<PinnedApp['follows']>> = {}): NonNullable<PinnedApp['follows']> => ({
  agent: 'head', agent_name: 'Head Office', slug: 'board', release: 1, exists: true, can_take: true,
  update: { release: 2, mode: 'update' }, ...over,
})

describe('AppsOverlay — an app that follows its source', () => {
  it('offers Update and Merge when the copy never released on its own, and reports the press', () => {
    window.localStorage.clear()
    followCalls.take.mockClear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 1, follows: follows() })]
    renderOverlay()
    const card = screen.getByTestId('app-follow-card')
    expect(card.textContent).toContain('Release 2 of Head Office’s app is available for “board”.')
    expect(card.textContent).toContain('Update replaces this app’s files with release 2. Its data stays.')
    fireEvent.click(screen.getByTestId('follow-update'))
    expect(followCalls.take).toHaveBeenCalledTimes(1)
    const [args, callbacks] = followCalls.take.mock.calls[0]
    expect(args).toEqual({ appId: 'id-board', mode: 'update' })
    act(() => { callbacks.onSuccess({ status: 'ok', mode: 'update', release: 2, source_release: 2, text: 'Release 2 of "board" waits for approval here.' }) })
    expect(screen.getByTestId('app-follow-notice').textContent).toContain('Release 2 of "board" waits for approval here.')
    expect(screen.queryByRole('button', { name: 'Copy' })).toBeNull()
    fireEvent.click(screen.getByLabelText('Dismiss'))
    // A refusal shows its reason the same way.
    fireEvent.click(screen.getByTestId('follow-update'))
    act(() => { followCalls.take.mock.calls[1][1].onError(new Error('The files of this app changed since its last release.')) })
    expect(screen.getByTestId('app-follow-notice').textContent).toContain('The files of this app changed')
  })

  it('names who approved the buttons of the source, and the day when it is known', () => {
    window.localStorage.clear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 1,
      follows: follows({ approved_by_name: 'Maria', approved_at: '2026-11-28T10:00:00+00:00' }) })]
    renderOverlay()
    expect(screen.getByTestId('follow-approved-by').textContent).toBe('Its buttons were approved by Maria on 28 November 2026.')
    cleanup()
    appsData.current = [mkApp('board', { kind: 'folder', release: 1, follows: follows({ approved_by_name: 'Maria', approved_at: '' }) })]
    renderOverlay()
    expect(screen.getByTestId('follow-approved-by').textContent).toBe('Its buttons were approved by Maria.')
  })

  it('a copy that released on its own gets Merge alone, and the merge hands the person the platform\'s request to copy', () => {
    window.localStorage.clear()
    followCalls.take.mockClear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 3, follows: follows({ update: { release: 2, mode: 'merge' } }) })]
    renderOverlay()
    const card = screen.getByTestId('app-follow-card')
    expect(card.textContent).toContain('This app released on its own since it was copied. Ask the agent to merge the two and deploy one release.')
    expect(screen.queryByTestId('follow-update')).toBeNull()
    fireEvent.click(screen.getByTestId('follow-merge'))
    expect(followCalls.take.mock.calls[0][0]).toEqual({ appId: 'id-board', mode: 'merge' })
    const answer = { status: 'ok', mode: 'merge', release: 2, path: '/workspace/apps/board.source-r2',
      text: 'Release 2 of Head Office’s app is unpacked at /workspace/apps/board.source-r2.', ask: 'Merge release 2 as the platform asks.' }
    act(() => { followCalls.take.mock.calls[0][1].onSuccess(answer) })
    const notice = screen.getByTestId('app-follow-notice')
    expect(notice.textContent).toContain('is unpacked at /workspace/apps/board.source-r2')
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    expect(copied.current).toBe('Merge release 2 as the platform asks.')
  })

  it('a pressed merge sends the request to the agent where a chat may take it, naming the kept base', () => {
    window.localStorage.clear()
    followCalls.take.mockClear()
    const sent: string[] = []
    appsData.current = [mkApp('board', { kind: 'folder', release: 3, follows: follows({ update: { release: 5, mode: 'merge' } }) })]
    renderOverlay('/chat/dev', { onSendText: (text) => sent.push(text) })
    fireEvent.click(screen.getByTestId('follow-merge'))
    act(() => {
      followCalls.take.mock.calls[0][1].onSuccess({ status: 'ok', mode: 'merge', release: 5, path: '/workspace/apps/board.source-r5',
        base_release: 1, base_path: '/workspace/apps/board.source-base-r1', text: 'Release 5 of Head Office’s app is unpacked.',
        ask: 'Merge release 5, comparing it with release 1.' })
    })
    // The request is the platform's own, sent as it wrote it.
    expect(sent).toEqual(['Merge release 5, comparing it with release 1.'])
    expect(screen.queryByRole('button', { name: 'Copy' })).toBeNull()
    // Staged already: the card asks the agent again in place of Copy.
    cleanup()
    sent.length = 0
    appsData.current = [mkApp('board', { kind: 'folder', release: 3, follows: follows({ update: { release: 5, mode: 'asked', path: '/workspace/apps/board.source-r5', ask: 'Merge release 5 again.' } }) })]
    renderOverlay('/chat/dev', { onSendText: (text) => sent.push(text) })
    expect(screen.queryByRole('button', { name: 'Copy' })).toBeNull()
    fireEvent.click(screen.getByTestId('follow-send'))
    expect(sent).toEqual(['Merge release 5 again.'])
  })

  it('a staged merge says where the release is unpacked, hands the request over again, and Not now hides it', () => {
    window.localStorage.clear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 3, follows: follows({ update: { release: 2, mode: 'asked', path: '/workspace/apps/board.source-r2', ask: 'Merge release 2.' } }) })]
    const { unmount } = renderOverlay()
    const card = screen.getByTestId('app-follow-card')
    expect(card.textContent).toContain('Release 2 of Head Office’s app is unpacked beside “board”.')
    expect(card.textContent).toContain('Give the agent the request to merge it and deploy one release.')
    expect(card.textContent).not.toContain('was asked')
    expect(screen.getByRole('button', { name: 'Copy' })).toBeTruthy()
    expect(screen.queryByTestId('follow-update')).toBeNull()
    expect(screen.queryByTestId('follow-merge')).toBeNull()
    fireEvent.click(screen.getByTestId('follow-not-now'))
    expect(screen.queryByTestId('app-follow-card')).toBeNull()
    unmount()
    // The same release stays hidden; a newer one brings the card back.
    renderOverlay()
    expect(screen.queryByTestId('app-follow-card')).toBeNull()
    cleanup()
    appsData.current = [mkApp('board', { kind: 'folder', release: 3, follows: follows({ update: { release: 3, mode: 'update' } }) })]
    renderOverlay()
    expect(screen.getByTestId('app-follow-card')).toBeTruthy()
  })

  it('shows no card without an update, for a viewer, or when the person may not take the source\'s releases', () => {
    window.localStorage.clear()
    expect(showsFollowCard(mkApp('a', { follows: follows({ update: null }) }))).toBe(false)
    expect(showsFollowCard(mkApp('a', { can_manage: false, follows: follows() }))).toBe(false)
    expect(showsFollowCard(mkApp('a', { follows: follows({ can_take: false }) }))).toBe(false)
    expect(showsFollowCard(mkApp('a', { follows: follows({ exists: false }) }))).toBe(false)
    expect(showsFollowCard(mkApp('a', { follows: follows() }))).toBe(true)
    expect(showsFollowCard(mkApp('a', { follows: follows() }), 2)).toBe(false)
    // A pending release of the copy's own takes the slot instead.
    appsData.current = [mkApp('board', { kind: 'folder', release: 1, deploy_state: 'pending', pending_release: 2, follows: follows() })]
    renderOverlay()
    expect(screen.queryByTestId('app-follow-card')).toBeNull()
  })

  it('the menu offers Send this release to the source and Stop following behind a confirm', () => {
    window.localStorage.clear()
    followCalls.send.mockClear()
    followCalls.stop.mockClear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 2, follows: follows({ update: null }) })]
    renderOverlay()
    openMenu('board')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Send this release to the source' }))
    // Send replaces the source's files: it asks first, like Stop following.
    const ask = screen.getByTestId('app-send-to-source-confirm')
    expect(ask.textContent).toContain('Send release 2 of “board” to Head Office’s app? It replaces that app’s files and waits for approval there. Its data stays.')
    expect(followCalls.send).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Send this release' }))
    expect(screen.queryByTestId('app-send-to-source-confirm')).toBeNull()
    expect(followCalls.send).toHaveBeenCalledWith('id-board', expect.anything())
    act(() => { followCalls.send.mock.calls[0][1].onSuccess({ status: 'ok', release: 4, text: 'Release 4 of Head Office’s app waits for approval there.' }) })
    expect(screen.getByTestId('app-follow-notice').textContent).toContain('Release 4 of Head Office’s app waits for approval there.')
    openMenu('board')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Stop following' }))
    const confirm = screen.getByTestId('app-stop-following-confirm')
    expect(confirm.textContent).toContain('Stop following Head Office’s app?')
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByTestId('app-stop-following-confirm')).toBeNull()
    expect(followCalls.stop).not.toHaveBeenCalled()
    openMenu('board')
    fireEvent.click(screen.getByRole('menuitem', { name: 'Stop following' }))
    fireEvent.click(screen.getByRole('button', { name: 'Stop following' }))
    expect(followCalls.stop).toHaveBeenCalledWith('id-board', expect.anything())
    act(() => { followCalls.stop.mock.calls[0][1].onSuccess() })
    expect(screen.getByTestId('app-follow-notice').textContent).toContain('“board” no longer follows Head Office’s app.')
    // No rights on the source: no Send; a row that follows nothing: neither row.
    cleanup()
    appsData.current = [mkApp('board', { kind: 'folder', release: 2, follows: follows({ update: null, can_take: false }) })]
    renderOverlay()
    openMenu('board')
    expect(screen.queryByRole('menuitem', { name: 'Send this release to the source' })).toBeNull()
    expect(screen.getByRole('menuitem', { name: 'Stop following' })).toBeTruthy()
    // A source that is gone: no Send, Stop following still ends it.
    cleanup()
    appsData.current = [mkApp('board', { kind: 'folder', release: 2, follows: follows({ update: null, exists: false }) })]
    renderOverlay()
    openMenu('board')
    expect(screen.queryByRole('menuitem', { name: 'Send this release to the source' })).toBeNull()
    expect(screen.getByRole('menuitem', { name: 'Stop following' })).toBeTruthy()
    cleanup()
    appsData.current = [mkApp('board', { kind: 'folder', release: 2 })]
    renderOverlay()
    openMenu('board')
    expect(screen.queryByRole('menuitem', { name: 'Stop following' })).toBeNull()
  })

  const overlayTree = () => (
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/chat/dev']}>
        <AppsOverlay agent="dev" />
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>
  )

  it('the update notice stays until the list shows the release waiting, then goes once it is decided', () => {
    window.localStorage.clear()
    followCalls.take.mockClear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 1, follows: follows() })]
    const { rerender } = renderOverlay()
    fireEvent.click(screen.getByTestId('follow-update'))
    act(() => { followCalls.take.mock.calls[0][1].onSuccess({ status: 'ok', mode: 'update', release: 2, source_release: 2, text: 'Release 2 of "board" waits for approval here.' }) })
    // Before the list catches up the notice stands, and a long path wraps on a phone.
    const span = screen.getByTestId('app-follow-notice').querySelector('span')
    expect(span?.className).toContain('min-w-0')
    expect(span?.className).toContain('break-words')
    appsData.current = [mkApp('board', { kind: 'folder', release: 1, deploy_state: 'pending', pending_release: 2, follows: follows({ held_release: 2 }) })]
    rerender(overlayTree())
    expect(screen.getByTestId('app-follow-notice')).toBeTruthy()
    // Approved: the release went live and the notice goes with the wait.
    appsData.current = [mkApp('board', { kind: 'folder', release: 2, deploy_state: 'idle', pending_release: 0, follows: follows({ release: 2, update: null }) })]
    rerender(overlayTree())
    expect(screen.queryByTestId('app-follow-notice')).toBeNull()
  })

  it('Not now hides one release: a newer one brings the card back without a reload', () => {
    window.localStorage.clear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 1, follows: follows() })]
    const { rerender } = renderOverlay()
    fireEvent.click(screen.getByTestId('follow-not-now'))
    expect(screen.queryByTestId('app-follow-card')).toBeNull()
    appsData.current = [mkApp('board', { kind: 'folder', release: 1, follows: follows({ update: { release: 3, mode: 'update' } }) })]
    rerender(overlayTree())
    expect(screen.getByTestId('app-follow-card').textContent).toContain('Release 3 of Head Office’s app is available')
  })

  it('a deploy in progress turns the card\'s buttons off', () => {
    window.localStorage.clear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 1, deploying: true, follows: follows() })]
    renderOverlay()
    expect((screen.getByTestId('follow-update') as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByTestId('follow-merge') as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByTestId('follow-not-now') as HTMLButtonElement).disabled).toBe(false)
  })
})

// ─── A copy of a community catalog app: the catalog's version by its number, Replace beside the merge, Not now by version ───

import { dismissedRelease } from '@/components/apps/AppFollowCard.helpers'

const catalogFollows = (over: Partial<NonNullable<PinnedApp['follows']>> = {}): NonNullable<PinnedApp['follows']> => follows({
  catalog: true, agent: '', agent_name: 'the community catalog', slug: 'board', release: 0, version: '1.2.0',
  held_release: 0, update: { release: 0, version: '1.3.0', mode: 'update' }, ...over,
})

describe('AppsOverlay — a copy of a community catalog app', () => {
  const tree = () => (
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/chat/dev']}>
        <AppsOverlay agent="dev" />
      </MemoryRouter>
    </QueryClientProvider>
  )

  it('offers an untouched copy the catalog\'s new version by its number, with Update alone', () => {
    window.localStorage.clear()
    followCalls.take.mockClear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 1, follows: catalogFollows() })]
    renderOverlay()
    const card = within(screen.getByTestId('app-follow-card'))
    expect(card.getByTestId('app-card-header').textContent).toBe('Version 1.3.0 of “board” is in the community catalog.')
    expect(card.getByTestId('app-card-body').textContent)
      .toBe('Update brings version 1.3.0 to this app. Its data stays. A version no manager approved for this agent waits for approval here.')
    expect(screen.getByTestId('follow-update').textContent).toBe('Update to version 1.3.0')
    expect(screen.queryByTestId('follow-merge')).toBeNull()
    expect(screen.queryByTestId('follow-replace')).toBeNull()
    fireEvent.click(screen.getByTestId('follow-update'))
    expect(followCalls.take.mock.calls[0][0]).toEqual({ appId: 'id-board', mode: 'update' })
    act(() => { followCalls.take.mock.calls[0][1].onSuccess({ status: 'ok', mode: 'update', release: 2, version: '1.3.0', text: 'Release 2 of "board" waits for approval here.' }) })
    expect(screen.getByTestId('app-follow-notice').textContent).toContain('Release 2 of "board" waits for approval here.')
  })

  it('a copy changed here offers the merge, or Replace behind a confirm in the card', () => {
    window.localStorage.clear()
    followCalls.take.mockClear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 3,
      follows: catalogFollows({ version: '', update: { release: 0, version: '1.3.0', mode: 'merge' } }) })]
    renderOverlay()
    const card = within(screen.getByTestId('app-follow-card'))
    expect(card.getByTestId('app-card-header').textContent).toBe('Version 1.3.0 of “board” is in the community catalog.')
    expect(card.getByTestId('app-card-body').textContent)
      .toBe('This app was changed here since its version came from the catalog. Ask the agent to merge the two, or replace this app with version 1.3.0.')
    expect(screen.queryByTestId('follow-update')).toBeNull()
    expect(screen.getByTestId('follow-merge').textContent).toBe('Ask the agent to merge')
    // Replace asks first, in the card: the changes made here go.
    fireEvent.click(card.getByRole('button', { name: 'Replace with version 1.3.0' }))
    expect(screen.getByTestId('follow-replace-confirm').textContent)
      .toBe('Replace “board” with version 1.3.0? The changes made here are replaced. An earlier release keeps them, so a roll back brings them back. Its data stays.')
    expect(followCalls.take).not.toHaveBeenCalled()
    fireEvent.click(card.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByTestId('follow-replace-confirm')).toBeNull()
    expect(card.getByTestId('app-card-body').textContent).toContain('This app was changed here')
    fireEvent.click(card.getByRole('button', { name: 'Replace with version 1.3.0' }))
    fireEvent.click(card.getByRole('button', { name: 'Replace' }))
    expect(followCalls.take.mock.calls[0][0]).toEqual({ appId: 'id-board', mode: 'replace' })
    expect(screen.queryByTestId('follow-replace-confirm')).toBeNull()
    act(() => {
      followCalls.take.mock.calls[0][1].onSuccess({ status: 'ok', mode: 'replace', release: 4, version: '1.3.0',
        text: 'Release 4 of "board" waits for approval here. It carries version 1.3.0 from the community catalog. The app\'s data stays.' })
    })
    expect(screen.getByTestId('app-follow-notice').textContent).toContain('It carries version 1.3.0 from the community catalog.')
    // The merge is asked for as for any app that follows another.
    fireEvent.click(screen.getByTestId('follow-merge'))
    expect(followCalls.take.mock.calls[1][0]).toEqual({ appId: 'id-board', mode: 'merge' })
  })

  it('a staged merge says the catalog\'s version is unpacked beside the copy', () => {
    window.localStorage.clear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 3, follows: catalogFollows({ version: '',
      update: { release: 0, version: '1.3.0', mode: 'asked', path: '/workspace/apps/board.catalog-v1.3.0', ask: 'Merge version 1.3.0.' } }) })]
    renderOverlay()
    const card = within(screen.getByTestId('app-follow-card'))
    expect(card.getByTestId('app-card-header').textContent).toBe('Version 1.3.0 from the community catalog is unpacked beside “board”.')
    expect(card.getByRole('button', { name: 'Copy' })).toBeTruthy()
    expect(screen.queryByTestId('follow-update')).toBeNull()
    expect(screen.queryByTestId('follow-merge')).toBeNull()
    expect(card.queryByRole('button', { name: /^Replace/ })).toBeNull()
  })

  it('Not now hides one catalog version under its own key: a newer one brings the card back without a reload', () => {
    window.localStorage.clear()
    const app = mkApp('board', { kind: 'folder', release: 1, follows: catalogFollows() })
    expect(showsFollowCard(app)).toBe(true)
    appsData.current = [app]
    const { rerender } = renderOverlay()
    fireEvent.click(screen.getByTestId('follow-not-now'))
    expect(screen.queryByTestId('app-follow-card')).toBeNull()
    expect(showsFollowCard(app)).toBe(false)
    // The release numbers' key stays as it was: a catalog copy has none.
    expect(dismissedRelease('id-board')).toBe(0)
    appsData.current = [mkApp('board', { kind: 'folder', release: 1,
      follows: catalogFollows({ update: { release: 0, version: '1.4.0', mode: 'update' } }) })]
    rerender(tree())
    expect(screen.getByTestId('app-follow-card').textContent).toContain('Version 1.4.0 of “board” is in the community catalog.')
  })

  it('the menu has no Send row, and Stop following names the catalog', () => {
    window.localStorage.clear()
    followCalls.stop.mockClear()
    appsData.current = [mkApp('board', { kind: 'folder', release: 2, follows: catalogFollows({ update: null }) })]
    renderOverlay()
    openMenu('board')
    expect(screen.queryByRole('menuitem', { name: 'Send this release to the source' })).toBeNull()
    fireEvent.click(screen.getByRole('menuitem', { name: 'Stop following' }))
    expect(screen.getByTestId('app-stop-following-confirm').querySelector('span')?.textContent)
      .toBe('Stop following the community catalog? This app keeps its files and its data, and no newer version is offered here.')
    fireEvent.click(screen.getByRole('button', { name: 'Stop following' }))
    expect(followCalls.stop).toHaveBeenCalledWith('id-board', expect.anything())
    act(() => { followCalls.stop.mock.calls[0][1].onSuccess() })
    expect(screen.getByTestId('app-follow-notice').textContent).toContain('“board” no longer follows the community catalog.')
  })
})
