// The Browse page's apps (components/CommunityAgentsBrowser, on the catalogs'
// one card): an Apps view beside All, Departments and Agents, the apps in
// groups by their category, each app's card in the look of an agent's card
// (its icon or its first letter, its name, its Shared or Personal badge, its
// summary and up to four highlights, Show details, Install),
// the agents that hold it named in plain text with no Update and no Remove
// (those live in the Apps panels). A template card says which OtoDock it
// needs and offers no update this OtoDock cannot take.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, fireEvent, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import { renderWithDialogs } from '../dialogsHarness'

const h = vi.hoisted(() => ({
  agents: { data: undefined as any, isLoading: false, isError: false, error: null as Error | null },
  sets: { data: undefined as any, isLoading: false, isError: false },
  apps: { data: undefined as any, isLoading: false, isError: false, error: null as Error | null },
  apiFetch: vi.fn(),
  user: { role: 'admin', sub: 'u1', agent_roles: {} } as any,
}))

vi.mock('@/api/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/auth')>()),
  apiFetch: h.apiFetch,
}))
vi.mock('@/api/agents', () => ({
  useCreateAgent: () => ({ mutate: vi.fn(), isPending: false }),
  useAgents: () => ({ data: [{ name: 'deck', display_name: 'Deck' }], isLoading: false }),
}))
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: h.user, refreshUser: async () => {} }) }))
vi.mock('@/api/communityAgents', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/communityAgents')>()),
  useCommunityAgents: (enabled: boolean) => (enabled ? h.agents : { data: undefined, isLoading: false, isError: false }),
  useCommunitySets: (enabled: boolean) => (enabled ? h.sets : { data: undefined, isLoading: false, isError: false }),
  useCommunityApps: () => h.apps,
  useInstallCommunityAgent: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useInstallPreview: () => ({ data: undefined, isLoading: false }),
  useSetPreview: () => ({ data: undefined, isLoading: true, isError: false }),
  useInstallDepartmentSet: () => ({ mutate: vi.fn(), isPending: false }),
  useSetInstallStatus: () => ({ data: undefined }),
}))

import CommunityAgentsBrowser from '@/components/CommunityAgentsBrowser'

const crew = {
  slug: 'yacht-crew', display_name: 'Yacht Crew', description: 'The crew files.', long_description_url: '', color: '#1E3A8A',
  version: '0.3.0', category: 'productivity', tags: ['yacht'], author: 'OtoDock', author_url: null, license: 'Apache-2.0',
  icon_url: null, readme_url: '', manifest_url: '', required_mcps: [], has_triggers: false, has_tasks: true,
  has_notifications: false, has_setup: true, has_context: true, platform_min_version: '1.9.0', deprecated: false,
  deprecation_note: null, installed_as: [], installed: [], platform_compat_ok: true,
}

const board = {
  slug: 'crew-board', version: '1.2.0', kind: 'agent', title: 'Crew board', description: 'Who is on board.',
  summary: 'Keeps the crew list and their papers.', app_json: {}, blueprint_json: null, tree_sha: 't', sig: 's1',
  owner_approval: false, has_server: true, required_mcps: [{ name: 'ledger-mcp', label: 'Ledger' }],
  picture_url: 'pictures/crew-board.png', icon_url: 'apps/crew-board/icon.png',
  highlights: [
    { icon: 'users', text: 'Who is on board today' }, { icon: 'document', text: 'Each person’s papers' },
    { icon: 'calendar', text: 'Papers that run out soon' }, { icon: 'bell', text: 'A word to the captain' },
    { icon: 'chart', text: 'A fifth line the card leaves out' },
  ],
  platform_compat_ok: true, platform_min_version: '1.9.0', category: 'productivity',
  installed: [
    { agent_slug: 'deck', agent_name: 'Deck', slug: 'crew-board', version: '1.1.0', with_template: '', update_available: true, can_remove: true },
    { agent_slug: 'skipper', slug: 'crew-board', version: '1.2.0', with_template: 'yacht-crew', update_available: false, can_remove: false },
  ],
}

const rota = {
  ...board, slug: 'my rota', title: 'Rota', kind: 'user', summary: '', description: 'Your own watches.', has_server: false,
  required_mcps: [], installed: [], icon_url: undefined, highlights: [],
}

function renderBrowser(props: { section?: 'agents' | 'sets' | 'apps'; agent?: string } = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return renderWithDialogs(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <CommunityAgentsBrowser open onClose={() => {}} {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

/** `later` comes after `first` in the page. */
const follows = (first: Element, later: Element) => (first.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0

beforeEach(() => {
  h.user = { role: 'admin', sub: 'u1', agent_roles: {} }
  h.agents.data = { registry_version: '1', updated_at: '', platform_min_version: null, fetched_from: '', agents: [crew] }
  h.agents.isError = false
  h.agents.error = null
  h.sets.data = { departments: [] }
  h.apps.data = { apps: [board, rota] }
  h.apps.isError = false
  h.apps.error = null
  h.apiFetch.mockReset()
})

describe('the Browse page with apps', () => {
  it('offers an Apps view, and All lists the apps after the agents', () => {
    renderBrowser()
    const view = within(screen.getByTestId('store-view'))
    expect(view.getAllByRole('button').map((b) => b.textContent)).toEqual(['All', 'Departments', 'Agents', 'Apps'])
    const agent = screen.getByTestId('agent-card-yacht-crew')
    const app = screen.getByTestId('app-card-crew-board')
    expect(agent.compareDocumentPosition(app) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Apps' })).toBeTruthy()
    fireEvent.click(view.getByRole('button', { name: 'Apps' }))
    expect(screen.queryByTestId('agent-card-yacht-crew')).toBeNull()
    expect(screen.getByTestId('app-card-crew-board')).toBeTruthy()
    fireEvent.click(view.getByRole('button', { name: 'Agents' }))
    expect(screen.queryByTestId('app-card-crew-board')).toBeNull()
  })

  it('opens on the apps for an agent’s Apps panel', () => {
    renderBrowser({ section: 'apps', agent: 'deck' })
    expect(within(screen.getByTestId('store-view')).getByRole('button', { name: 'Apps' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByTestId('agent-card-yacht-crew')).toBeNull()
  })

  it('shows an app as an agent’s card: its icon, its name, its badge, its summary and four highlights', () => {
    renderBrowser({ section: 'apps' })
    const card = within(screen.getByTestId('app-card-crew-board'))
    expect(card.getByTestId('catalog-mark').getAttribute('src')).toBe('/v1/community/apps/crew-board/icon.png')
    expect(card.getByText('Crew board')).toBeTruthy()
    expect(card.getByTestId('app-kind-badge').textContent).toBe('Shared')
    expect(card.getByTestId('app-card-text').textContent).toBe('Keeps the crew list and their papers.')
    // The highlights as an agent's card draws them: an icon and words each, four at most.
    const rows = within(card.getByTestId('app-card-features')).getAllByRole('listitem')
    expect(rows.map((r) => r.textContent)).toEqual([
      'Who is on board today', 'Each person’s papers', 'Papers that run out soon', 'A word to the captain',
    ])
    expect(rows.every((r) => r.querySelector('svg'))).toBe(true)
    // The picture and the technical lines are the install dialog's.
    expect(card.queryByTestId('app-card-picture')).toBeNull()
    expect(card.queryByTestId('required-tools')).toBeNull()
    expect(card.queryByText('Has its own program')).toBeNull()
    expect(card.getByRole('button', { name: 'Install' })).toBeTruthy()

    const other = within(screen.getByTestId('app-card-my rota'))
    expect(other.getByTestId('app-kind-badge').textContent).toBe('Personal')
    expect(other.getByTestId('app-card-text').textContent).toBe('Your own watches.')
    expect(other.queryByTestId('app-card-features')).toBeNull()
    // No icon in the catalog: the first letter, and no request.
    expect(other.queryByTestId('catalog-mark')).toBeNull()
    expect(other.getByTestId('catalog-mark-letter').textContent).toBe('R')
  })

  it('draws the first letter when the icon does not load', () => {
    renderBrowser({ section: 'apps' })
    const card = within(screen.getByTestId('app-card-crew-board'))
    fireEvent.error(card.getByTestId('catalog-mark'))
    expect(card.queryByTestId('catalog-mark')).toBeNull()
    expect(card.getByTestId('catalog-mark-letter').textContent).toBe('C')
  })

  it('colours the badge by kind: the team’s accent for Shared, the action blue for Personal', () => {
    renderBrowser({ section: 'apps' })
    const shared = within(screen.getByTestId('app-card-crew-board')).getByTestId('app-kind-badge')
    expect(shared.className).toContain('bg-accent-agent-bg')
    // The card's own line says what the kind means: no hover title on the badge.
    expect(shared.getAttribute('title')).toBeNull()
    expect(within(screen.getByTestId('app-card-crew-board')).getByTestId('panel-what').textContent).toContain('One for the team')
    const personal = within(screen.getByTestId('app-card-my rota')).getByTestId('app-kind-badge')
    expect(personal.className).toContain('bg-action-subtle')
    expect(within(screen.getByTestId('app-card-my rota')).getByTestId('panel-what').textContent).toContain('One for each member')
  })

  it('says which OtoDock an app needs, and offers no install then', () => {
    h.apps.data = { apps: [{ ...board, platform_compat_ok: false, platform_min_version: '2.3.0' }] }
    renderBrowser({ section: 'apps' })
    const card = within(screen.getByTestId('app-card-crew-board'))
    expect(card.getByTestId('app-card-needs').textContent).toBe('Needs OtoDock 2.3.0')
    expect(card.queryByRole('button', { name: 'Install' })).toBeNull()
  })

  it('names the agents that hold the app in plain text, with no Update and no Remove', () => {
    h.apps.data = { apps: [{ ...board, installed: [{ ...board.installed[0], can_update: true }, board.installed[1]] }, rota] }
    renderBrowser({ section: 'apps' })
    const card = within(screen.getByTestId('app-card-crew-board'))
    expect(card.getByTestId('app-card-holders').textContent).toBe('Installed on Deck and skipper')
    expect(card.queryByTestId('app-installed-deck')).toBeNull()
    // Show details opens what it needs: the tools by name. No Update, no Remove.
    expect(card.getAllByRole('button').map((b) => b.textContent)).toEqual(['Show details', 'Install'])
    expect(within(screen.getByTestId('app-card-my rota')).queryByTestId('app-card-holders')).toBeNull()
  })

  it('opens the install dialog on the agent the store was opened for', () => {
    renderBrowser({ section: 'apps', agent: 'deck' })
    h.apiFetch.mockReturnValue(new Promise(() => {}))
    fireEvent.click(within(screen.getByTestId('app-card-crew-board')).getByRole('button', { name: 'Install' }))
    expect(screen.getByRole('heading', { name: 'Install Crew board' })).toBeTruthy()
    expect((screen.getByLabelText('Agent') as HTMLSelectElement).value).toBe('deck')
  })

  it('shows a manager who creates no agent the apps alone', () => {
    h.user = { role: 'member', sub: 'u2', agent_roles: { deck: 'manager' } }
    renderBrowser()
    expect(screen.queryByTestId('store-view')).toBeNull()
    expect(screen.queryByTestId('agent-card-yacht-crew')).toBeNull()
    expect(screen.getByTestId('app-card-crew-board')).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Browse Community Apps' })).toBeTruthy()
    expect(screen.getByText(/^Ready-made apps for the agents you manage\./)).toBeTruthy()
  })

  it('puts the apps in groups by their category, the rest last under Other', () => {
    h.apps.data = { apps: [
      { ...board, category: 'productivity' }, { ...rota, category: 'crew' }, { ...board, slug: 'loose', title: 'Loose', category: '' },
    ] }
    renderBrowser({ section: 'apps' })
    expect(screen.getAllByRole('heading', { level: 5 }).map(e => e.textContent)).toEqual(['Crew', 'Productivity', 'Other'])
    expect(within(screen.getByTestId('app-group-crew')).getByTestId('app-card-my rota')).toBeTruthy()
    expect(within(screen.getByTestId('app-group-other')).getByTestId('app-card-loose')).toBeTruthy()
  })

  it('takes a category "other" into the one Other group, with one heading', () => {
    h.apps.data = { apps: [
      { ...board, category: 'Other' }, { ...rota, category: 'crew' }, { ...board, slug: 'loose', title: 'Loose', category: '' },
    ] }
    renderBrowser({ section: 'apps' })
    expect(screen.getAllByRole('heading', { level: 5 }).map(e => e.textContent)).toEqual(['Crew', 'Other'])
    const other = screen.getAllByTestId('app-group-other')
    expect(other).toHaveLength(1)
    expect(within(other[0]).getByTestId('app-card-crew-board')).toBeTruthy()
    expect(within(other[0]).getByTestId('app-card-loose')).toBeTruthy()
  })

  it('says the OtoDock an app needs right under its panel, before the agents that hold it', () => {
    h.apps.data = { apps: [{ ...board, platform_compat_ok: false, platform_min_version: '2.3.0' }] }
    renderBrowser({ section: 'apps' })
    const card = within(screen.getByTestId('app-card-crew-board'))
    expect(follows(card.getByTestId('app-card-needs'), card.getByTestId('app-card-holders'))).toBe(true)
  })

  it('filters the apps with the search and the installed filter', () => {
    renderBrowser({ section: 'apps' })
    fireEvent.change(screen.getByPlaceholderText(/Search by name/), { target: { value: 'watches' } })
    expect(screen.queryByTestId('app-card-crew-board')).toBeNull()
    expect(screen.getByTestId('app-card-my rota')).toBeTruthy()
    fireEvent.change(screen.getByPlaceholderText(/Search by name/), { target: { value: '' } })
    fireEvent.change(screen.getByDisplayValue('All statuses'), { target: { value: 'installed' } })
    expect(screen.getByTestId('app-card-crew-board')).toBeTruthy()
    expect(screen.queryByTestId('app-card-my rota')).toBeNull()
  })
})

describe('a template card and the OtoDock it needs', () => {
  it('says which OtoDock a template needs', () => {
    h.agents.data.agents = [{ ...crew, platform_compat_ok: false, platform_min_version: '2.3.0' }]
    renderBrowser({ section: 'agents' })
    expect(screen.getByTestId('needs-version-yacht-crew').textContent).toBe('Needs OtoDock 2.3.0')
    expect(within(screen.getByTestId('agent-card-yacht-crew')).queryByRole('button', { name: 'Install' })).toBeNull()
  })

  it('says a template its catalog no longer keeps in its first icon row', () => {
    h.agents.data.agents = [{ ...crew, deprecated: true }]
    renderBrowser({ section: 'agents' })
    const rows = within(within(screen.getByTestId('agent-card-yacht-crew')).getByTestId('panel-features')).getAllByRole('listitem')
    expect(rows[0].textContent).toBe('No longer kept up to date.')
    expect(screen.queryByText(/Deprecated/)).toBeNull()
  })

  it('says the OtoDock a template needs right under its panel, before what it comes with and its apps', () => {
    h.agents.data.agents = [{ ...crew, platform_compat_ok: false, platform_min_version: '2.3.0', apps: [
      { slug: 'crew-board', title: 'Crew board', visibility: 'agent', description: 'Who is on board.' },
    ] }]
    renderBrowser({ section: 'agents' })
    const card = within(screen.getByTestId('agent-card-yacht-crew'))
    const needs = card.getByTestId('needs-version-yacht-crew')
    expect(follows(needs, card.getByText('· a setup guide'))).toBe(true)
    expect(follows(needs, card.getByTestId('apps-of-yacht-crew'))).toBe(true)
  })

  it('says nothing of a version this OtoDock takes', () => {
    renderBrowser({ section: 'agents' })
    expect(screen.queryByTestId('needs-version-yacht-crew')).toBeNull()
  })

  it('offers no Update this OtoDock cannot take', () => {
    h.agents.data.agents = [{ ...crew, installed_as: ['deck', 'ops'], installed: [
      { agent_slug: 'deck', version: '0.2.0', update_available: true, compat_ok: false },
      { agent_slug: 'ops', version: '0.2.0', update_available: true, compat_ok: true },
    ] }]
    renderBrowser({ section: 'agents' })
    expect(within(screen.getByTestId('update-row-deck')).queryByRole('button', { name: 'Update' })).toBeNull()
    expect(within(screen.getByTestId('update-row-ops')).getByRole('button', { name: 'Update' })).toBeTruthy()
  })

  it('builds the address of a template app’s picture with each name encoded', () => {
    h.agents.data.agents = [{ ...crew, slug: 'yacht crew', apps: [
      { slug: 'crew/board', title: 'Crew board', visibility: 'agent', description: 'Who is on board.', picture_url: 'p.png' },
    ] }]
    renderBrowser({ section: 'agents' })
    const card = within(screen.getByTestId('agent-card-yacht crew'))
    fireEvent.click(card.getByRole('button', { name: 'Show details' }))
    fireEvent.click(within(card.getByTestId('template-apps')).getByTestId('details-toggle'))
    expect(card.getByTestId('consent-app-about-crew/board').querySelector('img')?.getAttribute('src'))
      .toBe('/v1/community/agents/yacht%20crew/pictures/crew%2Fboard.png')
  })
})

describe('a list the server would not give', () => {
  it('shows the server’s own sentence over the agents', () => {
    Object.assign(h.agents, { data: undefined, isError: true, error: new Error('The community list did not pass its check.') })
    renderBrowser({ section: 'agents' })
    expect(screen.getByTestId('catalog-unread').textContent).toBe('The community list did not pass its check.')
  })

  it('shows the server’s own sentence over the apps', () => {
    Object.assign(h.apps, { data: undefined, isError: true, error: new Error('The apps list did not pass its check.') })
    renderBrowser({ section: 'apps' })
    expect(screen.getByTestId('apps-unread').textContent).toBe('The apps list did not pass its check.')
  })
})
