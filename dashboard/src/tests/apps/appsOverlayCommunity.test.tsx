// The agent's Apps panel opens the community store on its apps
// (components/apps/AppsOverlay): a manager of the agent finds "Add from the
// community" in the empty panel, and the store opens on the apps for this
// agent. Once the agent has apps the entry leaves the strip and the app's
// own menu: Agent Settings' Apps tab is the door then. Anyone else finds no
// such entry.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

import type { PinnedApp } from '@/api/apps'

const h = vi.hoisted(() => ({ apps: [] as unknown[], user: null as any }))

vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: (query: string) => ({ matches: false, media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}, onchange: null, dispatchEvent: () => false }),
  })
})
vi.mock('@/components/apps/AppFrame', () => ({ default: () => <div data-testid="app-frame" /> }))
vi.mock('@/api/apps', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/apps')>()),
  useApps: () => ({ data: h.apps, isLoading: false }),
}))
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: h.user }) }))
vi.mock('@/components/CommunityAgentsBrowser', () => ({
  default: (props: { section?: string; agent?: string; onClose: () => void }) => (
    <div data-testid="community-store" data-section={props.section} data-agent={props.agent}>
      <button type="button" onClick={props.onClose}>Close the store</button>
    </div>
  ),
}))

import AppsOverlay from '@/components/apps/AppsOverlay'

class RO {
  observe() {}
  unobserve() {}
  disconnect() {}
}
;(globalThis as { ResizeObserver?: unknown }).ResizeObserver ??= RO

function mkApp(slug: string): PinnedApp {
  return {
    id: `id-${slug}`, slug, title: slug, scope: 'shared', position: 0,
    rel_path: `workspace/apps/${slug}.html`, updated_at: '', actions: [],
    actions_sig: '', actions_approved: true, approval_stale: false,
    can_approve: true, can_manage: true, hidden_for_me: false,
  }
}

function renderOverlay() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/chat/dev']}>
        <AppsOverlay agent="dev" />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

async function expectStoreOnApps() {
  const store = await screen.findByTestId('community-store')
  expect(store.getAttribute('data-section')).toBe('apps')
  expect(store.getAttribute('data-agent')).toBe('dev')
}

beforeEach(() => {
  h.user = { role: 'member', sub: 'u1', agent_roles: { dev: 'manager' } }
  h.apps = []
})

describe('AppsOverlay — add from the community', () => {
  it('offers the store in the empty panel to a manager, on this agent’s apps', async () => {
    renderOverlay()
    fireEvent.click(screen.getByRole('button', { name: 'Add from the community' }))
    await expectStoreOnApps()
    fireEvent.click(screen.getByRole('button', { name: 'Close the store' }))
    expect(screen.queryByTestId('community-store')).toBeNull()
  })

  it('leaves the entry out of the strip once the agent has apps', () => {
    h.apps = [mkApp('brief'), mkApp('ops')]
    renderOverlay()
    expect(screen.getByText('brief')).toBeTruthy()
    expect(screen.queryByTestId('apps-add-from-community')).toBeNull()
    expect(screen.queryByText('Add from the community')).toBeNull()
  })

  it('leaves the entry out of an app’s own menu', () => {
    h.apps = [mkApp('brief')]
    renderOverlay()
    fireEvent.click(screen.getByLabelText('Options for brief'))
    expect(screen.getAllByRole('menuitem').length).toBeGreaterThan(0)
    expect(screen.queryByRole('menuitem', { name: 'Add from the community' })).toBeNull()
  })

  it('offers nothing to a person who does not manage the agent', () => {
    h.user = { role: 'member', sub: 'u1', agent_roles: { dev: 'editor' } }
    const { unmount } = renderOverlay()
    expect(screen.queryByRole('button', { name: 'Add from the community' })).toBeNull()
    unmount()
    h.apps = [mkApp('brief'), mkApp('ops')]
    const second = renderOverlay()
    expect(screen.queryByTestId('apps-add-from-community')).toBeNull()
    second.unmount()
    h.apps = [mkApp('brief')]
    renderOverlay()
    fireEvent.click(screen.getByLabelText('Options for brief'))
    expect(screen.queryByRole('menuitem', { name: 'Add from the community' })).toBeNull()
  })
})
