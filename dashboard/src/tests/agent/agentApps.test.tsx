// Agent Settings → Apps (pages/agent/AgentApps, components/apps/CommunityAppList):
// a manager of the agent sees each app it has from the community catalog
// with its icon or first letter, its name, its Shared or Personal badge and
// its version. A newer version in the catalog says so, and Update opens the
// app dialog's update form fixed on this agent. An app added alone has
// Remove, asked in its own words by its kind before the DELETE. A
// template's app says it updates with its template and has no buttons.
// "Browse community" opens the store on its apps with this agent chosen; an
// agent with no app says so in one line and keeps that button. Anyone else
// gets a notice and no fetch.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { answerDialog, findAlertDialog, personClick, renderWithDialogs } from '../dialogsHarness'

const h = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  user: null as any,
  apps: [] as unknown[],
}))

vi.mock('@/api/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/auth')>()),
  apiFetch: h.apiFetch,
}))
vi.mock('@/api/agents', () => ({
  useAgentInfo: () => ({ data: { name: 'deck', display_name: 'Deck' } }),
  useAgents: () => ({ data: [{ name: 'deck', display_name: 'Deck' }], isLoading: false }),
}))
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: h.user }) }))
vi.mock('@/components/CommunityAgentsBrowser', () => ({
  default: (props: { section?: string; agent?: string; onClose: () => void }) => (
    <div data-testid="community-store" data-section={props.section} data-agent={props.agent}>
      <button type="button" onClick={props.onClose}>Close the store</button>
    </div>
  ),
}))

import AgentApps from '@/pages/agent/AgentApps'

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })

const board = {
  slug: 'crew-list', entry: 'crew-board', kind: 'agent', version: '1.1.0', title: 'Crew board',
  summary: 'Keeps the crew list.', has_icon: true, with_template: '', catalog_version: '1.2.0',
  update_available: true, can_update: true, can_remove: true,
}
const rota = {
  slug: 'rota', entry: 'rota', kind: 'user', version: '0.4.0', title: 'Rota', summary: '', has_icon: false,
  with_template: '', catalog_version: '0.4.0', update_available: false, can_update: true, can_remove: true,
}
const papers = {
  slug: 'papers', entry: 'crew-papers', kind: 'agent', version: '2.0.0', title: 'Papers', summary: '', has_icon: false,
  with_template: 'yacht-crew', catalog_version: '2.1.0', update_available: false, can_update: false, can_remove: false,
}

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return renderWithDialogs(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/agents/deck/apps']}>
        <Routes>
          <Route path="/agents/:name/apps" element={<AgentApps />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  h.user = { role: 'member', sub: 'u1', agent_roles: { deck: 'manager' } }
  h.apps = [board, rota, papers]
  h.apiFetch.mockReset()
  h.apiFetch.mockImplementation(async (path: string, init: RequestInit = {}) => {
    if (path === '/v1/agents/deck/community-apps') return json({ apps: h.apps })
    if (path.startsWith('/v1/agents/deck/apps/from-community/') && init.method === 'DELETE') return json({ slug: 'x', copies: 1 })
    return new Promise(() => {})
  })
})

describe('Agent Settings, the Apps tab', () => {
  it('lists each community app with its icon or first letter, its name, its badge and its version', async () => {
    renderPage()
    expect(screen.getByRole('heading', { name: 'Apps' })).toBeTruthy()
    const row = within(await screen.findByTestId('community-app-crew-list'))
    expect(row.getByTestId('catalog-mark').getAttribute('src')).toBe('/v1/community/apps/crew-board/icon.png')
    expect(row.getByText('Crew board')).toBeTruthy()
    expect(row.getByTestId('app-kind-badge').textContent).toBe('Shared')
    expect(row.getByText('Version 1.1.0')).toBeTruthy()
    const member = within(screen.getByTestId('community-app-rota'))
    expect(member.queryByTestId('catalog-mark')).toBeNull()
    expect(member.getByTestId('catalog-mark-letter').textContent).toBe('R')
    expect(member.getByTestId('app-kind-badge').textContent).toBe('Personal')
    expect(member.getByText('Version 0.4.0')).toBeTruthy()
    expect(h.apiFetch.mock.calls[0][0]).toBe('/v1/agents/deck/community-apps')
  })

  it('says a newer version is in the catalog, and Update opens the update form fixed on this agent', async () => {
    renderPage()
    const row = within(await screen.findByTestId('community-app-crew-list'))
    expect(row.getByTestId('community-app-newer').textContent).toBe('Version 1.2.0 is in the catalog.')
    // A current app says nothing of a version and offers no Update.
    const member = within(screen.getByTestId('community-app-rota'))
    expect(member.queryByTestId('community-app-newer')).toBeNull()
    expect(member.queryByRole('button', { name: 'Update' })).toBeNull()

    fireEvent.click(row.getByRole('button', { name: 'Update' }))
    expect(screen.getByRole('heading', { name: 'Update Crew board' })).toBeTruthy()
    expect(screen.queryByLabelText('Agent')).toBeNull()
    expect(screen.getByTestId('catalog-app-update-agent').textContent).toBe('Deck has version 1.1.0. The catalog has version 1.2.0.')
    await waitFor(() => expect(h.apiFetch.mock.calls.map((c) => c[0])).toContain('/v1/community/apps/crew-board/preview?agent=deck'))
  })

  it('offers no Update to a viewer who may not update', async () => {
    h.apps = [{ ...board, can_update: false }]
    renderPage()
    const row = within(await screen.findByTestId('community-app-crew-list'))
    expect(row.getByTestId('community-app-newer')).toBeTruthy()
    expect(row.queryByRole('button', { name: 'Update' })).toBeNull()
  })

  it('says a template’s app updates with its template, with no buttons', async () => {
    renderPage()
    const row = within(await screen.findByTestId('community-app-papers'))
    expect(row.getByTestId('community-app-template').textContent).toBe('Updates with its agent')
    // No action, only the kind badge's info button.
    expect(row.queryAllByRole('button').map((b) => b.getAttribute('aria-label'))).toEqual(['About Shared'])
    expect(row.queryByTestId('community-app-newer')).toBeNull()
  })

  it('asks in plain words before it removes a team’s app, then calls DELETE', async () => {
    renderPage()
    const row = within(await screen.findByTestId('community-app-crew-list'))
    personClick(row.getByRole('button', { name: 'Remove' }))
    const dialog = await findAlertDialog('Remove Crew board?')
    expect(dialog).toHaveTextContent('Crew board stays on Deck with its data. It gets no more updates from the community.')
    await answerDialog('Cancel')
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    expect(h.apiFetch.mock.calls.some((c) => c[1]?.method === 'DELETE')).toBe(false)

    personClick(row.getByRole('button', { name: 'Remove' }))
    await answerDialog('Remove', 'Remove Crew board?')
    await waitFor(() => expect(h.apiFetch.mock.calls.some((c) => c[1]?.method === 'DELETE')).toBe(true))
    const [path] = h.apiFetch.mock.calls.find((c) => c[1]?.method === 'DELETE')!
    expect(path).toBe('/v1/agents/deck/apps/from-community/crew-list')
  })

  it('tells a manager that each member keeps an app for each member', async () => {
    renderPage()
    personClick(within(await screen.findByTestId('community-app-rota')).getByRole('button', { name: 'Remove' }))
    const dialog = await findAlertDialog('Remove Rota?')
    expect(dialog).toHaveTextContent('Each member keeps Rota with its data. It gets no more updates, and new members do not get it.')
    await answerDialog('Cancel')
  })

  it('opens the store on its apps with this agent chosen', async () => {
    renderPage()
    await screen.findByTestId('community-app-crew-list')
    fireEvent.click(screen.getByRole('button', { name: 'Browse community' }))
    const store = await screen.findByTestId('community-store')
    expect(store.getAttribute('data-section')).toBe('apps')
    expect(store.getAttribute('data-agent')).toBe('deck')
    fireEvent.click(screen.getByRole('button', { name: 'Close the store' }))
    expect(screen.queryByTestId('community-store')).toBeNull()
  })

  it('says so in one line for an agent with no app, and keeps Browse community', async () => {
    h.apps = []
    renderPage()
    expect((await screen.findByTestId('apps-none')).textContent).toBe('This agent has no app from the community yet.')
    fireEvent.click(screen.getByTestId('apps-browse-community'))
    expect((await screen.findByTestId('community-store')).getAttribute('data-agent')).toBe('deck')
  })

  it('shows a notice and reads nothing for a person who does not manage the agent', () => {
    h.user = { role: 'member', sub: 'u1', agent_roles: { deck: 'editor' } }
    renderPage()
    expect(screen.getByText('Only a manager of this agent sees its apps from the community.')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Browse community' })).toBeNull()
    expect(h.apiFetch).not.toHaveBeenCalled()
  })
})
