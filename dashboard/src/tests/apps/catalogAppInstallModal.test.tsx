// The install dialog of one catalog app (components/apps/CatalogAppInstallModal):
// in the look of a community agent's dialog (the icon, the name and badge,
// the summary and highlights), it offers the agents the person manages and
// no other, says so when there are none, reads the preview against the
// chosen agent (its refusals in view; the approval card's lines, the tools,
// the tasks and triggers, the program and the guide under one Details
// line), asks one consent worded by whose copies it covers, ticked as it
// opens, posts what it showed, and keeps the outcome in view. Its update
// form stays on the agent that holds the app, and both forms show the guide
// an app brings as text.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, within, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

const h = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  user: null as any,
  agents: [] as { name: string; display_name: string }[],
  preview: null as any,
  post: null as null | ((init: RequestInit) => Response),
}))

vi.mock('@/api/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/auth')>()),
  apiFetch: h.apiFetch,
}))
vi.mock('@/api/agents', () => ({ useAgents: () => ({ data: h.agents, isLoading: false }) }))
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: h.user }) }))

import CatalogAppInstallModal from '@/components/apps/CatalogAppInstallModal'
import type { CommunityAppEntry } from '@/api/communityAgents'

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })

const entry = {
  slug: 'crew-board', version: '1.2.0', kind: 'agent', title: 'Crew board', description: 'Who is on board.',
  app_json: {}, blueprint_json: null, tree_sha: 't', sig: 'sig-1', owner_approval: false, has_server: true,
  required_mcps: [{ name: 'ledger-mcp', label: 'Ledger' }], platform_compat_ok: true, installed: [],
} as unknown as CommunityAppEntry

function previewOf(over: Record<string, unknown> = {}) {
  return {
    entry: 'crew-board', version: '1.2.0', kind: 'agent', sig: 'sig-1', title: 'Crew board', description: 'Who is on board.',
    summary: '', has_server: true, owner_approval: false, mode_ok: true, slug_free: true, room_ok: true, consent_scope: 'own',
    platform_compat_ok: true, has_icon: false, highlights: [],
    row: {
      id: '', slug: 'crew-board', title: 'Crew board', scope: 'shared', position: 0, rel_path: '', updated_at: '',
      kind: 'folder', has_server: true, actions_sig: '', actions_approved: false, approval_stale: false,
      can_approve: false, can_manage: false, hidden_for_me: false, manifest_empty: false,
      actions: [{ id: 'list', label: 'List the crew', type: 'fire_task', task: 'list-crew' }],
      bindings: [{ name: 'fleet', agent: 'yacht-manager', app: 'fleet-board' }],
      bindings_reach: { fleet: 'skipper' },
    },
    required_mcps: [{
      name: 'ledger-mcp', label: 'Ledger', core: false, installed: true, request_type: 'access', blocked: false,
      needs_request: true, reason: '',
    }],
    blueprint_tasks: [{ slug: 'list-crew', description: 'List the crew', prompt: 'List everyone on board.' }],
    blueprint_triggers: [{ slug: 'crew-change', handler: 'on_change', description: 'A crew change' }],
    ...over,
  }
}

function renderModal(agent?: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <CatalogAppInstallModal app={entry} agent={agent} onClose={() => {}} />
    </QueryClientProvider>,
  )
}

const installButton = () => screen.getByRole('button', { name: 'Install' })

/** Opens the one Details line of the preview and gives its body. */
function openDetails(preview: ReturnType<typeof within>) {
  fireEvent.click(preview.getByTestId('catalog-app-details'))
  return within(preview.getByTestId('catalog-app-details-body'))
}

beforeEach(() => {
  h.user = { role: 'member', sub: 'u1', agent_roles: { deck: 'manager', crew: 'manager', ops: 'editor' } }
  h.agents = [
    { name: 'deck', display_name: 'Deck' }, { name: 'crew', display_name: 'Crew' },
    { name: 'ops', display_name: 'Ops' }, { name: 'sales', display_name: 'Sales' },
  ]
  h.preview = previewOf()
  h.post = () => json({ slug: 'crew-board', status: 'seeded', detail: '', created_requests: [], ready_mcps: [] })
  h.apiFetch.mockReset()
  h.apiFetch.mockImplementation(async (path: string, init: RequestInit = {}) => {
    if (path.startsWith('/v1/community/apps/crew-board/preview?')) return json(h.preview)
    if (path === '/v1/agents/deck/apps/from-community' && init.method === 'POST') return h.post!(init)
    throw new Error(`unexpected call ${path}`)
  })
})

describe('the catalog app install dialog', () => {
  it('offers only the agents the person manages', () => {
    renderModal()
    const select = screen.getByLabelText('Agent') as HTMLSelectElement
    expect(Array.from(select.options).map((o) => o.textContent)).toEqual(['Choose an agent', 'Deck', 'Crew'])
    expect(installButton()).toBeDisabled()
    expect(h.apiFetch).not.toHaveBeenCalled()
  })

  it('says so when the person manages no agent', () => {
    h.user = { role: 'member', sub: 'u1', agent_roles: { ops: 'editor' } }
    renderModal()
    expect(screen.getByTestId('catalog-app-no-agent').textContent).toBe('You manage no agent that can take this app.')
    expect(screen.queryByLabelText('Agent')).toBeNull()
    expect(installButton()).toBeDisabled()
  })

  it('reads the preview against the agent it starts on, and against one picked', async () => {
    renderModal('deck')
    expect((screen.getByLabelText('Agent') as HTMLSelectElement).value).toBe('deck')
    await screen.findByTestId('catalog-app-preview')
    expect(h.apiFetch.mock.calls[0][0]).toBe('/v1/community/apps/crew-board/preview?agent=deck')
    fireEvent.change(screen.getByLabelText('Agent'), { target: { value: 'crew' } })
    await waitFor(() => expect(h.apiFetch.mock.calls.map((c) => c[0])).toContain('/v1/community/apps/crew-board/preview?agent=crew'))
  })

  it('names a tool the page only looks at in its own line, never among the tools it asks for', async () => {
    const base = previewOf()
    h.preview = previewOf({
      required_mcps: [],
      row: { ...base.row, actions: [{
        id: 'state', label: 'Setup state', type: 'platform', method: 'setup.status',
        mcps: ['ledger-mcp', 'notes-mcp', 'projects-mcp', 'forms-mcp', 'weather-mcp'],
        mcp_labels: { 'ledger-mcp': 'Ledger', 'notes-mcp': 'Notes', 'projects-mcp': 'Projects', 'forms-mcp': 'Forms',
          'weather-mcp': 'Weather' },
      }] },
    })
    renderModal('deck')
    const body = openDetails(within(await screen.findByTestId('catalog-app-preview')))
    // The dialog's list sits behind its Details line: every graded tool is named there.
    expect(body.getByTestId('summary-graded').textContent)
      .toBe('Checks whether these tools are ready for you: Ledger, Notes, Projects, Forms and Weather')
    expect(body.queryByTestId('required-tools')).toBeNull()
  })

  it('says why the agent cannot take the app, and offers no install', async () => {
    h.preview = previewOf({ mode_ok: false })
    const { unmount } = renderModal('deck')
    expect((await screen.findByTestId('catalog-app-refused')).textContent).toBe('This agent cannot take this app.')
    expect(screen.queryByTestId('catalog-app-preview')).toBeNull()
    expect(installButton()).toBeDisabled()
    unmount()
    h.preview = previewOf({ slug_free: false })
    const second = renderModal('deck')
    expect((await screen.findByTestId('catalog-app-refused')).textContent).toBe('This agent already has an app with this name.')
    expect(installButton()).toBeDisabled()
    second.unmount()
    // The agent holds this entry already, under another name or its own: the
    // one sentence names the app it has.
    for (const slugFree of [true, false]) {
      h.preview = previewOf({ held_as: 'Home', slug_free: slugFree })
      const held = renderModal('deck')
      expect((await screen.findByTestId('catalog-app-refused')).textContent).toBe('This agent already has this app, called Home.')
      expect(installButton()).toBeDisabled()
      held.unmount()
    }
    h.preview = previewOf({ room_ok: false })
    renderModal('deck')
    expect((await screen.findByTestId('catalog-app-refused')).textContent).toBe('This agent holds as many apps as it can. Remove one first.')
    expect(installButton()).toBeDisabled()
  })

  it('shows the app as a community agent’s dialog: its icon, its name and badge, what it does and its highlights', async () => {
    h.preview = previewOf({
      has_icon: true, summary: 'Keeps the crew list and their papers.',
      highlights: [{ icon: 'calendar', text: 'Who is on board today' }, { icon: 'document', text: 'Each person’s papers' }],
    })
    renderModal('deck')
    await screen.findByTestId('catalog-app-preview')
    expect(screen.getByTestId('catalog-mark').getAttribute('src')).toBe('/v1/community/apps/crew-board/icon.png')
    expect(screen.getByRole('heading', { name: 'Install Crew board' })).toBeTruthy()
    expect(screen.getByTestId('app-kind-badge').textContent).toBe('Shared')
    expect(screen.getByTestId('catalog-app-text').textContent).toBe('Keeps the crew list and their papers.')
    const rows = within(screen.getByTestId('catalog-app-features')).getAllByRole('listitem')
    expect(rows.map((r) => r.textContent)).toEqual(['Who is on board today', 'Each person’s papers'])
    // Each line with its icon, from the agents' set.
    expect(rows.map((r) => r.querySelector('svg')?.getAttribute('data-icon'))).toEqual(['calendar', 'document'])
    expect(screen.getByTestId('catalog-app-description').textContent).toBe('Who is on board.')
  })

  it('draws the first letter with no icon, and badges an app for each member Personal', async () => {
    h.preview = previewOf({ kind: 'user' })
    renderModal('deck')
    await screen.findByTestId('catalog-app-preview')
    expect(screen.queryByTestId('catalog-mark')).toBeNull()
    expect(screen.getByTestId('catalog-mark-letter').textContent).toBe('C')
    expect(screen.getByTestId('app-kind-badge').textContent).toBe('Personal')
    // No summary: the description says what it does, once, and no lines are drawn.
    expect(screen.getByTestId('catalog-app-text').textContent).toBe('Who is on board.')
    expect(screen.queryByTestId('catalog-app-features')).toBeNull()
    expect(screen.queryByTestId('catalog-app-description')).toBeNull()
  })

  it('keeps the approval box in view, ticked, and folds the whole technical list under one Details line', async () => {
    renderModal('deck')
    const preview = within(await screen.findByTestId('catalog-app-preview'))
    // The one dialog's box, under the preview.
    const consent = screen.getByTestId('catalog-app-consent')
    expect(consent).toBeChecked()
    expect(consent.closest('label')?.textContent).toBe('Approve it for the team.')
    expect(screen.getByText('Unticked, the app waits for approval on its card.')).toBeTruthy()
    for (const id of ['required-tools', 'consent-app-crew-board', 'consent-app-details-crew-board']) {
      expect(preview.queryByTestId(id)).toBeNull()
    }
    // Who gets it and its own program stay in view beside the box: a consent
    // covers a program only where its dialog showed it.
    expect(preview.getByTestId('catalog-app-who')).toHaveTextContent(
      'Crew board is shared by everyone who uses this agent, with its own program on your OtoDock.')
    expect(preview.queryByText('What Crew board may do')).toBeNull()
    const toggle = preview.getByTestId('catalog-app-details')
    expect(toggle.textContent).toBe('Details')
    expect(toggle).toHaveAttribute('aria-expanded', 'false')

    const details = openDetails(preview)
    expect(toggle.textContent).toBe('Hide details')
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(details.getByTestId('consent-app-crew-board')).toBeTruthy()
    expect(details.getByText('What Crew board may do')).toBeTruthy()
    expect(details.getByTestId('manifest-summary')).toHaveTextContent('1 button: List the crew')
    expect(details.getByText('The tasks its buttons run:')).toBeTruthy()
    expect(details.getByText(/List everyone on board\./)).toBeTruthy()
    expect(details.getByTestId('consent-app-triggers-crew-board')).toHaveTextContent('Comes with a trigger: A crew change')
    expect(details.getByTestId('tool-ledger-mcp')).toHaveTextContent("Ledger It waits for an admin's approval.")
    fireEvent.click(within(details.getByTestId('consent-app-details-crew-board')).getByTestId('details-toggle'))
    expect(details.getByTestId('uses-fleet').textContent).toBe('fleet-board, of the agent skipper')

    fireEvent.click(toggle)
    expect(preview.queryByTestId('catalog-app-details-body')).toBeNull()
    expect(screen.getByTestId('catalog-app-consent')).toBeChecked()
  })

  it('words the consent by whose copies it covers', async () => {
    const cases: [Record<string, unknown>, string][] = [
      [{}, 'Approve it for the team.'],
      [{ consent_scope: 'everyone' }, 'Approve it for the team.'],
      [{ kind: 'user' }, 'Approve your own copy. Members approve theirs.'],
      [{ kind: 'user', consent_scope: 'everyone' }, 'Approve it for everyone who gets a copy.'],
      [{ kind: 'user', consent_scope: 'everyone', owner_approval: true }, 'Approve your own copy. Members approve theirs.'],
    ]
    for (const [over, words] of cases) {
      h.preview = previewOf(over)
      const { unmount } = renderModal('deck')
      const consent = await screen.findByTestId('catalog-app-consent')
      expect(consent.closest('label')?.textContent).toBe(words)
      unmount()
    }
  })

  it('keeps what the app may do folded on an install, whoever its box approves', async () => {
    h.preview = previewOf({ kind: 'user', consent_scope: 'everyone' })
    renderModal('deck')
    const preview = within(await screen.findByTestId('catalog-app-preview'))
    expect(preview.queryByTestId('catalog-app-details-body')).toBeNull()
    expect(preview.getByTestId('catalog-app-details').textContent).toBe('Details')
  })

  it('posts the signature and the kind it showed, with the consent and its program', async () => {
    renderModal('deck')
    await screen.findByTestId('catalog-app-preview')
    fireEvent.click(installButton())
    await screen.findByTestId('catalog-app-outcome')
    const [path, init] = h.apiFetch.mock.calls.find((c) => c[1]?.method === 'POST')!
    expect(path).toBe('/v1/agents/deck/apps/from-community')
    expect(JSON.parse(init.body)).toEqual({ entry: 'crew-board', sig: 'sig-1', kind: 'agent', approve: true, approve_server: true })
  })

  it('posts no approval when the box is unticked, and none of a program it does not have', async () => {
    h.preview = previewOf({ has_server: false })
    renderModal('deck')
    fireEvent.click(await screen.findByTestId('catalog-app-consent'))
    fireEvent.click(installButton())
    await screen.findByTestId('catalog-app-outcome')
    const init = h.apiFetch.mock.calls.find((c) => c[1]?.method === 'POST')![1]
    expect(JSON.parse(init.body)).toMatchObject({ approve: false, approve_server: false })
  })

  it('says where the app is when it is on the agent', async () => {
    renderModal('deck')
    await screen.findByTestId('catalog-app-preview')
    fireEvent.click(installButton())
    expect((await screen.findByTestId('catalog-app-outcome')).textContent).toBe('Crew board is on Deck.')
    expect(screen.queryByRole('button', { name: 'Install' })).toBeNull()
  })

  it('says it waits for approval when it does', async () => {
    h.post = () => json({ slug: 'crew-board', status: 'pending', detail: '', created_requests: [], ready_mcps: [] })
    renderModal('deck')
    await screen.findByTestId('catalog-app-preview')
    fireEvent.click(installButton())
    expect((await screen.findByTestId('catalog-app-outcome')).textContent)
      .toBe('Crew board is on Deck. It waits for approval on its card.')
  })

  it('offers an admin who gets no copy no box when each member approves their own', async () => {
    h.preview = previewOf({ kind: 'user', consent_scope: 'everyone', owner_approval: true, own_copy: false })
    renderModal('deck')
    // Said once, by the line of who gets it, and no box.
    expect((await screen.findByTestId('catalog-app-who')).textContent)
      .toBe('Every member of this agent gets their own Crew board, with its own program on your OtoDock. Each member approves their own copy.')
    expect(screen.getByTestId('catalog-app-preview').textContent?.split('Each member approves their own copy.').length).toBe(2)
    expect(screen.queryByTestId('catalog-app-consent')).toBeNull()
    expect(screen.queryByText(/Unticked/)).toBeNull()
    fireEvent.click(installButton())
    expect((await screen.findByTestId('catalog-app-outcome')).textContent).toBe('Crew board is on Deck. Each member gets a copy.')
    // The admin's yes is recorded: it approves no member's copy, and keeps the weekly update.
    const init = h.apiFetch.mock.calls.find((c) => c[1]?.method === 'POST')![1]
    expect(JSON.parse(init.body)).toMatchObject({ approve: true, approve_server: true })
  })

  it('names the agent an admin is no member of, never by its slug', async () => {
    h.user = { role: 'admin', sub: 'a1', agent_roles: {} }
    h.preview = previewOf({ kind: 'user', consent_scope: 'everyone', own_copy: false, agent_name: 'Front Office' })
    h.apiFetch.mockImplementation(async (path: string, init: RequestInit = {}) => {
      if (path.startsWith('/v1/community/apps/crew-board/preview?')) return json(h.preview)
      if (path === '/v1/agents/walk-team/apps/from-community' && init.method === 'POST') return h.post!(init)
      throw new Error(`unexpected call ${path}`)
    })
    renderModal('walk-team')
    await screen.findByTestId('catalog-app-preview')
    const field = screen.getByLabelText('Agent') as HTMLSelectElement
    expect(field.selectedOptions[0].textContent).toBe('Front Office')
    expect(screen.queryByText('walk-team')).toBeNull()
    fireEvent.click(installButton())
    expect((await screen.findByTestId('catalog-app-outcome')).textContent).toBe('Crew board is on Front Office. Each member gets a copy.')
  })

  it('keeps the box for an admin who gets no copy of an app they approve for everyone', async () => {
    h.preview = previewOf({ kind: 'user', consent_scope: 'everyone', own_copy: false })
    renderModal('deck')
    const consent = await screen.findByTestId('catalog-app-consent')
    expect(consent.closest('label')?.textContent).toBe('Approve it for everyone who gets a copy.')
    fireEvent.click(installButton())
    expect((await screen.findByTestId('catalog-app-outcome')).textContent).toBe('Crew board is on Deck. Each member gets a copy.')
  })

  it('shows why a first copy failed', async () => {
    h.post = () => json({ slug: 'crew-board', status: 'failed', detail: 'The app could not be copied.', created_requests: [], ready_mcps: [] })
    renderModal('deck')
    await screen.findByTestId('catalog-app-preview')
    fireEvent.click(installButton())
    expect((await screen.findByTestId('catalog-app-error')).textContent).toBe('The app could not be copied.')
    expect(screen.queryByTestId('catalog-app-outcome')).toBeNull()
  })

  it('shows the sentence of a refusal', async () => {
    h.post = () => json({ detail: 'This app changed in the catalog. Open it again.' }, 409)
    renderModal('deck')
    await screen.findByTestId('catalog-app-preview')
    fireEvent.click(installButton())
    expect((await screen.findByTestId('catalog-app-error')).textContent).toBe('This app changed in the catalog. Open it again.')
  })
})

// The update form: the agent that holds the app, the new version read
// against it with no install refusal, the same consent, and the update's
// own answer.
const held = {
  agent_slug: 'deck', agent_name: 'Deck', slug: 'crew-list', version: '1.1.0', with_template: '',
  update_available: true, can_remove: true, can_update: true,
} as CommunityAppEntry['installed'][number]
const UPDATE_PATH = '/v1/agents/deck/apps/from-community/crew-list/update'

function renderUpdate() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  const invalidated = vi.spyOn(qc, 'invalidateQueries')
  render(
    <QueryClientProvider client={qc}>
      <CatalogAppInstallModal app={entry} update={held} onClose={() => {}} />
    </QueryClientProvider>,
  )
  return invalidated
}

const updateButton = () => screen.getByRole('button', { name: 'Update' })
const updated = (over: Record<string, unknown> = {}) => json({
  slug: 'crew-list', version: '1.2.0', replaced: ["the app 'crew-list'"], added: [], kept: [], unchanged: 0, pending_apps: [], ...over,
})

describe('the catalog app dialog in its update form', () => {
  beforeEach(() => {
    const install = h.apiFetch.getMockImplementation()!
    h.apiFetch.mockImplementation(async (path: string, init: RequestInit = {}) => {
      if (path === UPDATE_PATH && init.method === 'POST') return h.post!(init)
      return install(path, init)
    })
    h.post = () => updated()
  })

  it('keeps the agent that holds the app and reads the new version against it, with no install refusal', async () => {
    h.preview = previewOf({ slug_free: false, held_as: 'Crew board', room_ok: false, mode_ok: false })
    renderUpdate()
    expect(screen.getByRole('heading', { name: 'Update Crew board' })).toBeTruthy()
    expect(screen.queryByLabelText('Agent')).toBeNull()
    expect(screen.getByTestId('catalog-app-update-agent').textContent).toBe('Deck has version 1.1.0. The catalog has version 1.2.0.')
    const preview = within(await screen.findByTestId('catalog-app-preview'))
    expect(h.apiFetch.mock.calls[0][0]).toBe('/v1/community/apps/crew-board/preview?agent=deck')
    expect(screen.queryByTestId('catalog-app-refused')).toBeNull()
    expect(preview.getByTestId('catalog-app-who')).toHaveTextContent('Crew board is shared by everyone who uses this agent, with its own program on your OtoDock.')
    expect(screen.getByTestId('catalog-app-consent').closest('label')?.textContent).toBe('Approve it for the team.')
    expect(updateButton()).toBeEnabled()
    expect(screen.queryByRole('button', { name: 'Install' })).toBeNull()
  })

  it("sends back the scope its box said, a manager's own too", async () => {
    h.preview = previewOf({ kind: 'user', consent_scope: 'own' })
    renderUpdate()
    await screen.findByTestId('catalog-app-preview')
    expect(screen.getByTestId('catalog-app-consent').closest('label')?.textContent).toBe('Approve your own copy. Members approve theirs.')
    fireEvent.click(updateButton())
    await screen.findByTestId('catalog-app-outcome')
    const [, init] = h.apiFetch.mock.calls.find((c) => c[1]?.method === 'POST')!
    expect(JSON.parse(init.body).consent_scope).toBe('own')
  })

  it('sends back every member when its box said so, and shows what the app may do from the start', async () => {
    h.preview = previewOf({ kind: 'user', consent_scope: 'everyone' })
    renderUpdate()
    const preview = within(await screen.findByTestId('catalog-app-preview'))
    expect(screen.getByTestId('catalog-app-consent').closest('label')?.textContent).toBe('Approve it for everyone who gets a copy.')
    expect(preview.getByTestId('catalog-app-details').textContent).toBe('Hide details')
    expect(preview.getByTestId('catalog-app-details-body')).toBeTruthy()
    fireEvent.click(updateButton())
    await screen.findByTestId('catalog-app-outcome')
    const [, init] = h.apiFetch.mock.calls.find((c) => c[1]?.method === 'POST')!
    expect(JSON.parse(init.body).consent_scope).toBe('everyone')
  })

  it('keeps what the app may do folded where each member approves their own copy', async () => {
    for (const over of [{ kind: 'user', consent_scope: 'everyone', owner_approval: true }, { kind: 'agent', consent_scope: 'everyone' }]) {
      h.preview = previewOf(over)
      const { unmount } = render(
        <QueryClientProvider client={new QueryClient()}>
          <CatalogAppInstallModal app={entry} update={held} onClose={() => {}} />
        </QueryClientProvider>,
      )
      const preview = within(await screen.findByTestId('catalog-app-preview'))
      expect(preview.queryByTestId('catalog-app-details-body')).toBeNull()
      unmount()
    }
  })

  it('says on its update form who approves each copy, as the preview says it', async () => {
    const cases: [boolean, string][] = [
      [true, 'Approve your own copy. Members approve theirs.'],
      [false, 'Approve it for everyone who gets a copy.'],
    ]
    for (const [owner, words] of cases) {
      h.preview = previewOf({ kind: 'user', consent_scope: 'everyone', owner_approval: owner })
      const { unmount } = render(
        <QueryClientProvider client={new QueryClient()}>
          <CatalogAppInstallModal app={entry} update={held} onClose={() => {}} />
        </QueryClientProvider>,
      )
      await screen.findByTestId('catalog-app-preview')
      expect(screen.getByTestId('catalog-app-consent').closest('label')?.textContent).toBe(words)
      unmount()
    }
  })

  it('still says which OtoDock the new version needs', async () => {
    h.preview = previewOf({ platform_compat_ok: false })
    renderUpdate()
    expect((await screen.findByTestId('catalog-app-refused')).textContent).toBe('This app needs a newer OtoDock.')
    expect(updateButton()).toBeDisabled()
  })

  it('posts what it showed to the update route, says the version the app is at, and refreshes the lists', async () => {
    const invalidated = renderUpdate()
    await screen.findByTestId('catalog-app-preview')
    fireEvent.click(updateButton())
    expect((await screen.findByTestId('catalog-app-outcome')).textContent).toBe('“Crew board” is at version 1.2.0.')
    const [path, init] = h.apiFetch.mock.calls.find((c) => c[1]?.method === 'POST')!
    expect(path).toBe(UPDATE_PATH)
    expect(JSON.parse(init.body)).toEqual({
      sig: 'sig-1', kind: 'agent', approve: true, approve_server: true, consent_scope: 'own' })
    const keys = invalidated.mock.calls.map((c) => (c[0] as { queryKey: unknown[] }).queryKey)
    expect(keys).toEqual(expect.arrayContaining([['community-apps'], ['community-app-preview'], ['apps', 'deck'], ['admin-mcp-requests']]))
    expect(screen.queryByRole('button', { name: 'Update' })).toBeNull()
  })

  it('posts no approval when the box is unticked', async () => {
    renderUpdate()
    fireEvent.click(await screen.findByTestId('catalog-app-consent'))
    fireEvent.click(updateButton())
    await screen.findByTestId('catalog-app-outcome')
    const init = h.apiFetch.mock.calls.find((c) => c[1]?.method === 'POST')![1]
    expect(JSON.parse(init.body)).toEqual({
      sig: 'sig-1', kind: 'agent', approve: false, approve_server: false, consent_scope: 'own' })
  })

  it('says a changed copy keeps its version and its card offers a merge', async () => {
    h.post = () => updated({ replaced: [], kept: [
      { what: "the app 'crew-list' of ana", reason: 'edited, its card offers a merge', path: '', new_path: '' },
    ] })
    renderUpdate()
    await screen.findByTestId('catalog-app-preview')
    fireEvent.click(updateButton())
    expect((await screen.findByTestId('catalog-app-outcome')).textContent)
      .toBe('“Crew board” is at version 1.2.0. A changed copy keeps its version. Its card offers a merge.')
  })

  it('shows the sentence of a refused update', async () => {
    h.post = () => json({ detail: 'The catalog has no newer version of this app.' }, 409)
    renderUpdate()
    await screen.findByTestId('catalog-app-preview')
    fireEvent.click(updateButton())
    expect((await screen.findByTestId('catalog-app-error')).textContent).toBe('The catalog has no newer version of this app.')
    expect(screen.queryByTestId('catalog-app-outcome')).toBeNull()
  })

  it('says the new version brings a guide for the agent', async () => {
    h.preview = previewOf({ guide: 'Read the crew list before a change.' })
    renderUpdate()
    const preview = openDetails(within(await screen.findByTestId('catalog-app-preview')))
    expect(preview.getByText('It brings a guide for the agent.')).toBeTruthy()
    fireEvent.click(preview.getByRole('button', { name: 'Read it' }))
    expect(preview.getByTestId('app-guide-text').textContent).toBe('Read the crew list before a change.')
  })
})

describe('the guide an app brings for the agent', () => {
  it('says so in one line, and shows the text as text behind Read it, until Hide', async () => {
    const guide = '# Crew board\n\n<b>Ask</b> before you change a watch.\n  - one\n  - two'
    h.preview = previewOf({ guide })
    renderModal('deck')
    const outer = within(await screen.findByTestId('catalog-app-preview'))
    expect(outer.queryByText('It brings a guide for the agent.')).toBeNull()
    const preview = openDetails(outer)
    expect(preview.getByText('It brings a guide for the agent.')).toBeTruthy()
    expect(preview.queryByTestId('app-guide-text')).toBeNull()
    fireEvent.click(preview.getByRole('button', { name: 'Read it' }))
    const text = preview.getByTestId('app-guide-text')
    // Whitespace kept, the markup shown as written: never HTML.
    expect(text.textContent).toBe(guide)
    expect(text.querySelector('b')).toBeNull()
    expect(text.className).toContain('whitespace-pre-wrap')
    fireEvent.click(preview.getByRole('button', { name: 'Hide' }))
    expect(preview.queryByTestId('app-guide-text')).toBeNull()
  })

  it('says nothing of a guide when the app brings none', async () => {
    h.preview = previewOf({ guide: '' })
    const { unmount } = renderModal('deck')
    openDetails(within(await screen.findByTestId('catalog-app-preview')))
    expect(screen.queryByText('It brings a guide for the agent.')).toBeNull()
    unmount()
    // An older proxy sends no guide at all.
    h.preview = previewOf()
    renderModal('deck')
    openDetails(within(await screen.findByTestId('catalog-app-preview')))
    expect(screen.queryByText('It brings a guide for the agent.')).toBeNull()
  })
})
