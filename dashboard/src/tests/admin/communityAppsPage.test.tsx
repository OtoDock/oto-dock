// Admin → Community Apps (pages/admin/CommunityAppsPage): every agent is a
// row, in the MCP Servers page's look, with how many community apps it has
// and how many updates wait. A row opens to its apps (the icon, the name
// and badge, the version, Update and Remove with the Apps tab's confirms).
// "Add an app" on each row opens the store's Apps view with that agent
// chosen and leaves the row as it was. The search finds an agent by its
// name or by an app's.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import { answerDialog, findAlertDialog, personClick, renderWithDialogs } from '../dialogsHarness'

const h = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  agents: [] as unknown[],
}))

vi.mock('@/api/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/auth')>()),
  apiFetch: h.apiFetch,
}))
vi.mock('@/api/agents', () => ({ useAgents: () => ({ data: [], isLoading: false }) }))
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: { role: 'admin', sub: 'a1', agent_roles: {} } }) }))
vi.mock('@/components/CommunityAgentsBrowser', () => ({
  default: (props: { section?: string; agent?: string; onClose: () => void }) => (
    <div data-testid="community-store" data-section={props.section} data-agent={props.agent}>
      <button type="button" onClick={props.onClose}>Close the store</button>
    </div>
  ),
}))

import CommunityAppsPage from '@/pages/admin/CommunityAppsPage'

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })

const board = {
  slug: 'crew-list', entry: 'crew-board', kind: 'agent', version: '1.1.0', title: 'Crew board', summary: '',
  has_icon: true, with_template: '', catalog_version: '1.2.0', update_available: true, can_update: true, can_remove: true,
}
const rota = {
  slug: 'rota', entry: 'rota', kind: 'user', version: '0.4.0', title: 'Rota', summary: '', has_icon: false,
  with_template: '', catalog_version: '0.4.0', update_available: false, can_update: true, can_remove: true,
}

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return renderWithDialogs(
    <QueryClientProvider client={qc}>
      <CommunityAppsPage />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  h.agents = [
    { agent_slug: 'deck', agent_name: 'Deck', apps: [board, rota] },
    { agent_slug: 'ops', agent_name: 'Ops', apps: [] },
  ]
  h.apiFetch.mockReset()
  h.apiFetch.mockImplementation(async (path: string, init: RequestInit = {}) => {
    if (path === '/v1/admin/community-apps') return json({ agents: h.agents })
    if (path.startsWith('/v1/agents/deck/apps/from-community/') && init.method === 'DELETE') return json({ slug: 'x', copies: 1 })
    return new Promise(() => {})
  })
})

describe('Admin, Community Apps', () => {
  it('lists every agent as a row with its apps and updates counted, shut until opened', async () => {
    renderPage()
    const deck = within(await screen.findByTestId('community-agent-deck'))
    expect(screen.getByRole('heading', { name: 'Community Apps' })).toBeTruthy()
    expect(deck.getByText('Deck')).toBeTruthy()
    expect(deck.getByText('2 apps')).toBeTruthy()
    expect(deck.getByText('1 update')).toBeTruthy()
    expect(within(screen.getByTestId('community-agent-ops')).getByText('0 apps')).toBeTruthy()
    expect(deck.queryByTestId('community-app-crew-list')).toBeNull()

    const header = deck.getByRole('button', { expanded: false })
    fireEvent.click(header)
    expect(header).toHaveAttribute('aria-expanded', 'true')
    const app = within(deck.getByTestId('community-app-crew-list'))
    expect(app.getByTestId('catalog-mark').getAttribute('src')).toBe('/v1/community/apps/crew-board/icon.png')
    expect(app.getByText('Crew board')).toBeTruthy()
    expect(app.getByTestId('app-kind-badge').textContent).toBe('Shared')
    expect(app.getByText('Version 1.1.0')).toBeTruthy()
    expect(app.getByTestId('community-app-newer').textContent).toBe('Version 1.2.0 is in the catalog.')
    expect(within(deck.getByTestId('community-app-rota')).getByTestId('app-kind-badge').textContent).toBe('Personal')
  })

  it('says so for an agent with no app once opened', async () => {
    renderPage()
    const ops = within(await screen.findByTestId('community-agent-ops'))
    fireEvent.click(ops.getByRole('button', { expanded: false }))
    expect(ops.getByTestId('community-agent-none').textContent).toBe('This agent has no app from the community yet.')
  })

  it('opens the store’s Apps view with the agent chosen from its Add an app, and leaves the row shut', async () => {
    renderPage()
    const ops = within(await screen.findByTestId('community-agent-ops'))
    fireEvent.click(ops.getByRole('button', { name: 'Add an app' }))
    const store = await screen.findByTestId('community-store')
    expect(store.getAttribute('data-section')).toBe('apps')
    expect(store.getAttribute('data-agent')).toBe('ops')
    expect(ops.getByRole('button', { expanded: false })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Close the store' }))
    expect(screen.queryByTestId('community-store')).toBeNull()
  })

  it('opens the update form on the agent of the row', async () => {
    renderPage()
    const deck = within(await screen.findByTestId('community-agent-deck'))
    fireEvent.click(deck.getByRole('button', { expanded: false }))
    fireEvent.click(within(deck.getByTestId('community-app-crew-list')).getByRole('button', { name: 'Update' }))
    expect(screen.getByRole('heading', { name: 'Update Crew board' })).toBeTruthy()
    expect(screen.getByTestId('catalog-app-update-agent').textContent).toBe('Deck has version 1.1.0. The catalog has version 1.2.0.')
    await waitFor(() => expect(h.apiFetch.mock.calls.map((c) => c[0])).toContain('/v1/community/apps/crew-board/preview?agent=deck'))
  })

  it('removes with the same confirms, by the app’s kind', async () => {
    renderPage()
    const deck = within(await screen.findByTestId('community-agent-deck'))
    fireEvent.click(deck.getByRole('button', { expanded: false }))
    personClick(within(deck.getByTestId('community-app-rota')).getByRole('button', { name: 'Remove' }))
    expect(await findAlertDialog('Remove Rota?')).toHaveTextContent('Each member keeps Rota with its data. It gets no more updates, and new members do not get it.')
    await answerDialog('Cancel')
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())

    personClick(within(deck.getByTestId('community-app-crew-list')).getByRole('button', { name: 'Remove' }))
    expect(await findAlertDialog('Remove Crew board?')).toHaveTextContent('Crew board stays on Deck with its data. It gets no more updates from the community.')
    await answerDialog('Remove', 'Remove Crew board?')
    await waitFor(() => expect(h.apiFetch.mock.calls.some((c) => c[1]?.method === 'DELETE')).toBe(true))
    expect(h.apiFetch.mock.calls.find((c) => c[1]?.method === 'DELETE')![0]).toBe('/v1/agents/deck/apps/from-community/crew-list')
  })

  it('counts the updates in the header, and finds an agent by its name or an app’s', async () => {
    renderPage()
    await screen.findByTestId('community-agent-deck')
    expect(screen.getAllByText('1 update')).toHaveLength(2)
    expect(screen.getAllByText('2 apps')).toHaveLength(2)
    fireEvent.change(screen.getByPlaceholderText('Search agents and apps…'), { target: { value: 'rota' } })
    expect(screen.getByTestId('community-agent-deck')).toBeTruthy()
    expect(screen.queryByTestId('community-agent-ops')).toBeNull()
    fireEvent.change(screen.getByPlaceholderText('Search agents and apps…'), { target: { value: 'ops' } })
    expect(screen.queryByTestId('community-agent-deck')).toBeNull()
    expect(screen.getByTestId('community-agent-ops')).toBeTruthy()
  })
})

describe('Admin, Community Apps, refused', () => {
  it('says the server’s sentence when the list was refused', async () => {
    h.apiFetch.mockImplementation(async () => json({ detail: 'Only an admin sees the community apps.' }, 403))
    renderPage()
    expect((await screen.findByTestId('community-apps-unread')).textContent).toBe('Only an admin sees the community apps.')
  })

  it('says its own sentence when the refusal carries none', async () => {
    h.apiFetch.mockImplementation(async () => new Response('', { status: 500 }))
    renderPage()
    expect((await screen.findByTestId('community-apps-unread')).textContent).toBe('Could not load the community apps. Try again in a minute.')
  })
})
