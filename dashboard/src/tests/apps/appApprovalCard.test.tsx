import { describe, it, expect } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import { type PinnedApp } from '@/api/apps'
import { meetsFloor } from '@/lib/permissions'
import AppApprovalCard, { CREATES_FOLDER } from '@/components/apps/AppApprovalCard'
import { appNeedsApproval } from '@/components/apps/AppApprovalCard.helpers'

// The per-action role floor: the card names it in
// words, and the host judges a feed's floor the way the server judges a
// button's.

function mkApp(over: Partial<PinnedApp> = {}): PinnedApp {
  return {
    id: 'id-a', slug: 'a', title: 'Ops', scope: 'shared', position: 0,
    rel_path: 'workspace/apps/a.html', updated_at: '', actions: [],
    actions_sig: 'sig', actions_approved: false, approval_stale: false,
    can_approve: true, can_manage: true, hidden_for_me: false, ...over,
  }
}

function renderCard(app: PinnedApp) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <AppApprovalCard app={app} agent="dev" />
    </QueryClientProvider>,
  )
}

/** The groups with every sentence sit behind the "Details" fold. */
function openDetails() {
  fireEvent.click(screen.getByTestId('details-toggle'))
}

const summaryText = () => screen.getByTestId('manifest-summary').textContent || ''

describe('AppApprovalCard — role floors', () => {
  it('names an action floor in words, and everyone for a button with none', () => {
    renderCard(mkApp({ actions: [
      { id: 'restart', label: 'Restart', type: 'send_prompt', prompt: 'restart it', min_role: 'editor' },
      { id: 'wipe', label: 'Wipe', type: 'send_prompt', prompt: 'wipe it', min_role: 'manager' },
      { id: 'stats', label: 'Stats', type: 'send_prompt', prompt: 'stats' },
      { id: 'me', label: 'Me', type: 'platform', method: 'viewer.me' },
      { id: 'feed', label: 'Feed', type: 'data_feed', feed: 'sessions' },
    ] }))
    openDetails()
    expect(screen.getByText('editors and up')).toBeTruthy()
    expect(screen.getByText('managers only')).toBeTruthy()
    expect(screen.getAllByText(/editors and up|managers only/)).toHaveLength(2)
    // A button that acts for the agent with no floor says who may press it;
    // platform data never does.
    const everyone = screen.getAllByText('members who open the app')
    expect(everyone).toHaveLength(1)
    expect(everyone[0].closest('li')?.textContent).toContain('Stats')
    expect(everyone[0].getAttribute('title')).toBe('Members who open the app can press it')
  })

  it('shows what the app is for under its headline, and nothing when it says nothing', () => {
    const { unmount } = renderCard(mkApp({ description: 'Shows the board.' }))
    expect(screen.getByTestId('app-description').textContent).toBe('Shows the board.')
    unmount()
    renderCard(mkApp({}))
    expect(screen.queryByTestId('app-description')).toBeNull()
  })

  it('says in the summary which calls external identities may use', () => {
    renderCard(mkApp({ exports: { methods: {
      book: { description: 'Book a time', min_role: 'external' },
      list: { description: 'Every booking', min_role: 'editor' },
    } } }))
    const line = screen.getByTestId('summary-outside-calls')
    expect(line.textContent).toBe('External identities may use the book call once a manager adds the app')
  })

  it('names the floor that opens a button to external identities', () => {
    renderCard(mkApp({ actions: [
      { id: 'book', label: 'Book', type: 'fire_task', task_id: 't1', min_role: 'external' },
    ] }))
    openDetails()
    expect(screen.queryByTestId('summary-outside-calls')).toBeNull()
    const chip = screen.getByText('external identities too')
    expect(chip.getAttribute('title')).toBe('Members and external identities can use it.')
  })

  it('names the contributor floor: the workspace tier, below editors', () => {
    renderCard(mkApp({ actions: [
      { id: 'log', label: 'Log the day', type: 'send_prompt', prompt: 'log it', min_role: 'contributor' },
    ] }))
    openDetails()
    expect(screen.getByText('contributors and up')).toBeTruthy()
  })
})

// The plain list (found on the phone 2026-09-18: the groups and two folds
// stacked left nothing readable): one short line per kind of thing the
// app may do, always open; the sentences behind "Details"; the JSON
// behind "Exact manifest"; both toggles in the pinned footer.
describe('AppApprovalCard — a list and a file field', () => {
  it('says how many changes a button may send and of which kinds, and names a file field', () => {
    renderCard(mkApp({ actions: [{
      id: 'edit', label: 'Edit', type: 'mcp_tool', mcp: 'video-tools', tool: 'edit_composition',
      min_role: 'contributor',
      args_schema: { properties: {
        operations: { type: 'array', maxItems: 8, items: { oneOf: [
          { properties: { op: { const: 'update_clip' } } },
          { properties: { op: { const: 'set_transition' } } }] } },
        path: { type: 'string', file: 'write' },
        source: { type: 'string', file: 'read' },
        note: { type: 'string' },
      } },
    }] }))
    openDetails()
    const line = screen.getAllByText('Edit').map((e) => e.closest('li')?.textContent || '').find((t) => t.includes('Calls')) || ''
    expect(line).toContain('Sends up to 8 changes of these kinds: update_clip, set_transition.')
    expect(line).toContain('path: a file the page names, to write')
    expect(line).toContain('source: a file the page names')
    expect(line).toContain('note: filled by the page')
    expect(line).not.toContain('operations: filled by the page')
  })

  it('names a file an operation of a list may name', () => {
    renderCard(mkApp({ actions: [{
      id: 'edit', label: 'Edit', type: 'mcp_tool', mcp: 'video-tools', tool: 'edit_composition',
      min_role: 'contributor',
      args_schema: { properties: {
        operations: { type: 'array', maxItems: 4, items: { oneOf: [
          { properties: { op: { const: 'update_clip' }, src: { type: 'string', file: 'write' } } },
          { properties: { op: { const: 'add_caption' }, font: { type: 'string', file: 'read' } } },
          { properties: { op: { const: 'set_transition' }, kind: { type: 'string' } } }] } },
      } },
    }] }))
    openDetails()
    const line = screen.getAllByText('Edit').map((e) => e.closest('li')?.textContent || '').find((t) => t.includes('Calls')) || ''
    expect(line).toContain('Sends up to 4 changes of these kinds: update_clip, add_caption, set_transition. '
      + 'update_clip names a file to write. add_caption names a file.')
  })
})

describe('AppApprovalCard — the plain list', () => {
  const wide = () => mkApp({
    manifest_empty: false, kind: 'folder',
    actions: [
      { id: 'tell', label: 'Tell the team', type: 'platform', method: 'notifications.create' },
      { id: 'tasks', label: 'Scheduled work', type: 'data_feed', feed: 'tasks' },
      { id: 'me', label: 'Me', type: 'platform', method: 'viewer.me' },
    ],
    files: { read: ['workspace/team-pulse/'], write: ['workspace/team-pulse/'] },
    egress: ['api.stripe.com'],
    external: { links: ['checkout.stripe.com'], challenge: ['/register'], session_days: 7 },
    handlers: {
      on_schedule: { snapshot: { cron: '*/30 * * * *' } },
      on_event: { 'record-snapshot': ['step:snapshot'], 'note-style': ['check:note-style'] },
    },
    steps: { snapshot: { run: 'scripts/snapshot.sh', timeout: 120 } },
    inbound: { stripe: { verify: 'stripe', secret: 'STRIPE_WEBHOOK_SECRET', handler: 'payment' } },
    secrets: [
      { name: 'STRIPE_SECRET_KEY', required: true, declared: true, set: false,
        sends_to: { host: 'api.stripe.com', header: 'Authorization', prefix: 'Bearer ' } },
      { name: 'STRIPE_WEBHOOK_SECRET', required: true, declared: true, set: true },
    ],
    exports: { snapshots: { board: { description: 'the board as JSON' } } },
    bindings: [{ name: 'crm', agent: 'sales', app: 'leads' }],
    requires_status: {
      mcps: [{ name: 'github-mcp', label: 'GitHub', assigned: true }],
      providers: [{ provider: 'github', mcp: 'github-mcp', connected: true, account: 'theodora', identity: 'the agent' }],
    },
  })

  it('says one short line per kind, in order, and keeps the sentences behind Details', () => {
    renderCard(wide())
    const lines = Array.from(screen.getByTestId('manifest-summary').querySelectorAll('li')).map((n) => n.textContent || '')
    expect(lines).toEqual([
      'Uses the platform for sending notifications, the live tasks feed and who you are',
      'Reads files under workspace/team-pulse/',
      'Writes files under workspace/team-pulse/',
      'Its program may reach api.stripe.com',
      'Its page may open checkout.stripe.com',
      'Bot check before /register',
      'Keeps a visitor’s login for 7 days',
      'Wakes every 30 minutes, when the snapshot step finishes, when the note-style check asks it to judge a turn and on Stripe-signed events',
      'Runs the script scripts/snapshot.sh where this agent runs',
      'Its scripts receive the github account of the agent, so approval needs a manager',
      'Needs the secrets STRIPE_SECRET_KEY, not set and STRIPE_WEBHOOK_SECRET, setSet',
      'Offers other apps the board snapshot',
      'Uses 1 app of another agent',
      'Needs the GitHub tool, which this agent has.',
      'Needs a github account, the agent’s own',
    ])
    // Nothing of the groups until the fold opens; the toggles sit in the footer.
    expect(screen.queryByTestId('manifest-blocks')).toBeNull()
    expect(screen.queryByTestId('exact-manifest')).toBeNull()
    const footer = screen.getByTestId('app-card-footer')
    expect(footer.contains(screen.getByTestId('details-toggle'))).toBe(true)
    expect(footer.contains(screen.getByTestId('exact-manifest-toggle'))).toBe(true)
    expect(footer.contains(screen.getByText('Approve'))).toBe(true)
    openDetails()
    const body = screen.getByTestId('app-card-body')
    expect(body.contains(screen.getByTestId('manifest-blocks'))).toBe(true)
    expect(screen.getByTestId('details-toggle').textContent).toBe('Hide details')
    expect(body.textContent).toContain('Wakes on the schedule */30 * * * * as snapshot')
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    expect(body.contains(screen.getByTestId('exact-manifest'))).toBe(true)
    expect(screen.getByTestId('exact-manifest-toggle').textContent).toBe('Hide declaration')
  })

  it("says which buttons send to their item's chat", () => {
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder',
      actions: [
        { id: 'note', label: 'Send note', type: 'send_prompt', prompt: 'About {{cand}}', chat_of: 'cand' },
        { id: 'ask', label: 'Ask', type: 'send_prompt', prompt: 'Look at this' },
      ],
    }))
    expect(screen.getByTestId('summary-item-chat').textContent)
      .toBe('Sends your note to the chat that works on that item: Send note')
    expect(screen.queryByTestId('summary-new-chat')).toBeNull()
  })

  it("names each button bound for its item's chat in its own line, a fifth too", () => {
    const notes = [1, 2, 3, 4, 5].map((i) => ({
      id: `n${i}`, label: `Note ${i}`, type: 'send_prompt' as const, prompt: `About {{cand}} ${i}`, chat_of: 'cand',
    }))
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder',
      actions: [...notes, { id: 'ask', label: 'Ask', type: 'send_prompt', prompt: 'Look at this' }],
    }))
    expect(screen.getByTestId('summary-item-chat').textContent)
      .toBe('Sends your note to the chat that works on that item: Note 1, Note 2, Note 3, Note 4 and 1 more')
    fireEvent.click(screen.getByTestId('details-toggle'))
    const body = screen.getByTestId('app-card-body').textContent || ''
    for (const i of [1, 2, 3, 4, 5]) {
      expect(body).toContain(`Sends your note to the chat that works on that item: “About {{cand}} ${i}”`)
    }
    expect(body.split('Sends to the chat:').length).toBe(2)             // the plain button alone
  })

  it('says which buttons start a new chat each time, and that a media page can read what it shows', () => {
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder',
      actions: [
        { id: 'edit', label: 'Edit a new video', type: 'send_prompt', prompt: 'Start a video edit', new_chat: true },
        { id: 'ask', label: 'Ask', type: 'send_prompt', prompt: 'Look at this' },
        { id: 'media', label: 'Show', type: 'platform', method: 'files.media' },
      ],
    }))
    expect(screen.getByTestId('summary-buttons').textContent).toBe('2 buttons: Edit a new video and Ask')
    expect(screen.getByTestId('summary-new-chat').textContent).toBe('Starts a new chat each time: Edit a new video')
    // Showing what it reads is no power of its own: the short list says nothing of it.
    expect(screen.queryByTestId('summary-data')).toBeNull()
    fireEvent.click(screen.getByTestId('details-toggle'))
    const body = screen.getByTestId('app-card-body').textContent || ''
    expect(body).toContain('Starts a new chat with: “Start a video edit”')
    expect(body).toContain('Sends to the chat: “Look at this”')
    expect(body.split('Sends to the chat:').length).toBe(2)             // never both for one button
    expect(body.split('Starts a new chat with:').length).toBe(2)        // only the button that asked for it
    expect(body).toContain('to show a video, an audio file or a picture from the folders it reads. The page can read what it shows.')
    // No server: nothing is said about one.
    expect(screen.queryByTestId('media-server-line')).toBeNull()
    expect(body).not.toContain('its program can get')
  })

  it('says what a server can do with the media a page shows, for the release that is judged', () => {
    const media = { id: 'media', label: 'Show', type: 'platform' as const, method: 'files.media' }
    const files = { read: ['workspace/videos'], write: [] }
    const handed = 'While the app is open, its program can get the videos, audio and pictures it shows you.'
    const sent = 'It can send them to the sites it may reach.'
    // The short list a person reads first leaves it to Details.
    const shortList = () => screen.getByTestId('manifest-summary').textContent || ''
    // A first release that waits: no live server yet, the waiting release has one.
    const first = renderCard(mkApp({
      manifest_empty: false, kind: 'folder', actions: [media], files, egress: ['api.example.com'],
      has_server: false, pending_release: 1, pending_has_server: true,
    }))
    expect(shortList()).not.toContain('pictures')
    fireEvent.click(screen.getByTestId('details-toggle'))
    expect(screen.getByTestId('media-server-line').textContent).toBe(`${handed} ${sent}`)
    first.unmount()
    // A live app with a server and no site it may reach: the first sentence alone.
    const live = renderCard(mkApp({ manifest_empty: false, kind: 'folder', actions: [media], files, has_server: true }))
    expect(shortList()).not.toContain('pictures')
    fireEvent.click(screen.getByTestId('details-toggle'))
    expect(screen.getByTestId('media-server-line').textContent).toBe(handed)
    live.unmount()
    // The waiting release dropped the server: the live one is not what is judged.
    const dropped = renderCard(mkApp({
      manifest_empty: false, kind: 'folder', actions: [media], files,
      has_server: true, pending_release: 3, pending_has_server: false,
    }))
    fireEvent.click(screen.getByTestId('details-toggle'))
    expect(screen.queryByTestId('media-server-line')).toBeNull()
    dropped.unmount()
    // A server and no media: nothing to hand over.
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder', files, has_server: true,
      actions: [{ id: 'read', label: 'Read', type: 'platform', method: 'files.read' }],
    }))
    fireEvent.click(screen.getByTestId('details-toggle'))
    expect(screen.queryByTestId('media-server-line')).toBeNull()
  })

  it('counts the buttons and names a few, warns in the warning colour, and offers one Set button', () => {
    const many = Array.from({ length: 7 }, (_, i) => ({
      id: `b${i}`, label: `Button ${i}`, type: 'fire_task' as const, task_id: `t${i}`, task_name: `Task ${i}`,
    }))
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder', actions: many,
      handlers: { on_trigger: ['github'] },
      secrets: [{ name: 'API_KEY', required: false, declared: true, set: false }],
      requires_status: { mcps: [{ name: 'slack-mcp', label: 'Slack', assigned: false }], providers: [] },
    }))
    expect(screen.getByTestId('summary-buttons').textContent).toBe('7 buttons: Button 0, Button 1, Button 2, Button 3 and 3 more')
    expect(screen.getByTestId('summary-wakes').textContent).toBe('Wakes on a github trigger')
    const warn = screen.getByText('Its wakes may press its buttons unattended')
    expect(warn.parentElement?.className).toContain('text-status-warning-fg')
    expect(screen.getByTestId('summary-secrets').textContent).toBe('Needs the secret API_KEY, optional, not setSet')
    expect(screen.getByTestId('summary-secrets').className).not.toContain('text-status-warning-fg')
    const mcp = screen.getByTestId('summary-mcp-slack-mcp')
    expect(mcp.textContent).toBe('Needs the Slack tool, which this agent does not have yet.')
    expect(mcp.className).toContain('text-status-warning-fg')
    fireEvent.click(screen.getByTestId('summary-secret-set'))
    expect(screen.getByTestId('app-settings-panel')).toBeTruthy()
  })

  it('names the tools a setup page only looks at in a line of their own, never as a need', () => {
    const state = (mcps: string[], labels?: Record<string, string>) => ({
      id: 's', label: 'Setup state', type: 'platform' as const, method: 'setup.status', mcps, mcp_labels: labels,
    })
    const { unmount } = renderCard(mkApp({
      manifest_empty: false, kind: 'folder', scope: 'personal',
      actions: [state(['schedules-mcp', 'google-workspace', 'slack-mcp'],
        { 'schedules-mcp': 'Schedules', 'google-workspace': 'Google Workspace', 'slack-mcp': 'Slack' })],
      requires_status: { mcps: [{ name: 'slack-mcp', label: 'Slack', assigned: true }], providers: [] },
    }))
    expect(screen.getByTestId('summary-graded').textContent).toBe('Checks whether 2 tools are ready for you')
    expect(screen.getByTestId('summary-mcp-slack-mcp').textContent).toBe('Needs the Slack tool, which this agent has.')
    expect(summaryText()).not.toContain('Needs the Schedules')
    openDetails()
    expect(screen.getByTestId('graded-tools-line').textContent)
      .toBe('It also checks whether these tools are ready for you: Schedules, Google Workspace and Slack.')
    unmount()
    // One tool, by its name when no label came with it; none, no line.
    const one = renderCard(mkApp({ manifest_empty: false, scope: 'personal', actions: [state(['schedules-mcp'])] }))
    expect(screen.getByTestId('summary-graded').textContent).toBe('Checks whether the schedules-mcp tool is ready for you')
    one.unmount()
    const none = renderCard(mkApp({ manifest_empty: false, scope: 'personal', actions: [state([])] }))
    expect(screen.queryByTestId('summary-graded')).toBeNull()
    none.unmount()
    // A list the card cannot read (a text, not a list) names nothing and breaks nothing.
    const odd = renderCard(mkApp({ manifest_empty: false, scope: 'personal',
      actions: [{ ...state([]), mcps: 'schedules-mcp' as unknown as string[] }] }))
    expect(screen.queryByTestId('summary-graded')).toBeNull()
    openDetails()
    expect(screen.queryByTestId('graded-tools-line')).toBeNull()
    odd.unmount()
  })

  it('counts the graded tools on the card and names every one behind Details', () => {
    const labels = { 'schedules-mcp': 'Schedules', 'notifications-mcp': 'Notifications', 'file-tools': 'File Tools',
      'memory-mcp': 'Memory', 'meetings-mcp': 'Meeting Rooms', 'triggers-mcp': 'Triggers' }
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder', scope: 'personal',
      actions: [{ id: 's', label: 'Setup state', type: 'platform', method: 'setup.status',
        mcps: Object.keys(labels), mcp_labels: labels }],
    }))
    const all = 'Schedules, Notifications, File Tools, Memory, Meeting Rooms and Triggers'
    // The card's own list stays short: the names wait behind Details.
    expect(screen.getByTestId('summary-graded').textContent).toBe('Checks whether 6 tools are ready for you')
    openDetails()
    expect(screen.getByTestId('graded-tools-line').textContent).toBe(`It also checks whether these tools are ready for you: ${all}.`)
    // A name of 64 letters with no break wraps at 390 wide instead of being cut.
    expect(screen.getByTestId('graded-tools-line').className).toContain('[overflow-wrap:anywhere]')
    expect(screen.getByTestId('summary-graded').querySelector('.\\[overflow-wrap\\:anywhere\\]')).not.toBeNull()
    // The declaration is the author's: no word the server added for the card.
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    const exact = JSON.parse(screen.getByTestId('exact-manifest').textContent || '{}')
    expect(exact.actions[0]).toEqual({ id: 's', label: 'Setup state', type: 'platform', method: 'setup.status',
      mcps: Object.keys(labels) })
  })

  it('leaves the words the server adds to a button out of the declaration', () => {
    renderCard(mkApp({
      manifest_empty: false,
      actions: [
        { id: 't', label: 'Tag', type: 'mcp_tool', mcp: 'github', tool: 'tag', mcp_available: true },
        { id: 'r', label: 'Run', type: 'fire_task', task_id: 'task-1', task_name: 'Weekly brief' },
      ],
    }))
    openDetails()
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    const exact = screen.getByTestId('exact-manifest').textContent || ''
    expect(exact).toContain('task-1')
    for (const added of ['mcp_available', 'task_name', 'Weekly brief']) expect(exact).not.toContain(added)
  })

  it('offers no Set button to a viewer who cannot manage the app', () => {
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder', can_manage: false,
      secrets: [{ name: 'API_KEY', required: true, declared: true, set: false }],
    }))
    expect(screen.getByTestId('summary-secrets').textContent).toBe('Needs the secret API_KEY, not set')
    expect(screen.queryByTestId('summary-secret-set')).toBeNull()
  })
})

// The card is driven by the manifest's blocks:
// a manifest with no buttons still needs approval when it declares
// files, hosts, wakes, exports, bindings or needs, and each block is said
// in words behind the Details fold.
describe('AppApprovalCard — the folders an app needs', () => {
  it('says each folder it creates in the summary and the details', () => {
    const app = mkApp({
      manifest_empty: false,
      files: { read: ['workspace/videos/'], write: [], create: ['workspace/videos/projects'] },
    })
    renderCard(app)
    expect(CREATES_FOLDER).toBe('Creates the folder')
    expect(screen.getByTestId('summary-creates').textContent).toBe(`${CREATES_FOLDER} workspace/videos/projects`)
    openDetails()
    const text = screen.getByTestId('manifest-blocks').textContent || ''
    expect(text).toContain('Reads files under workspace/videos/')
    expect(text).toContain(`${CREATES_FOLDER} workspace/videos/projects`)
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    const exact = JSON.parse(screen.getByTestId('exact-manifest').textContent || '{}')
    expect(exact.files).toEqual({ read: ['workspace/videos/'], write: [], create: ['workspace/videos/projects'] })
  })

  it('leaves out an empty list of folders, as the manifest declares it', () => {
    renderCard(mkApp({ manifest_empty: false, files: { read: ['workspace/notes'], write: [], create: [] } }))
    expect(screen.queryByTestId('summary-creates')).toBeNull()
    openDetails()
    expect(screen.getByTestId('manifest-blocks').textContent).not.toContain(CREATES_FOLDER)
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    const exact = JSON.parse(screen.getByTestId('exact-manifest').textContent || '{}')
    expect(exact.files).toEqual({ read: ['workspace/notes'], write: [] })
  })
})

describe('AppApprovalCard — every block in words', () => {
  it('needs approval for a manifest with blocks and no buttons, and says each block', () => {
    const app = mkApp({
      manifest_empty: false,
      files: { read: ['workspace/notes'], write: [] },
      egress: ['api.example.com'],
      handlers: {
        on_schedule: { digest: { cron: '0 7 * * 1-5' } },
        on_trigger: ['github'],
        on_event: { refresh: ['task_finished', 'app:crm:lead-created'] },
      },
      exports: { snapshots: { board: { description: 'the board as JSON', min_role: 'editor' } } },
      bindings: [{ name: 'crm', agent: 'sales', app: 'leads' }],
      requires: { mcps: ['github-mcp'], providers: ['github'] },
      requires_status: {
        mcps: [{ name: 'github-mcp', assigned: true }],
        providers: [{ provider: 'github', mcp: 'github-mcp', connected: false }],
      },
    })
    expect(appNeedsApproval(app)).toBe(true)
    expect(appNeedsApproval(mkApp({ manifest_empty: true }))).toBe(false)
    expect(appNeedsApproval(mkApp())).toBe(false)   // an older proxy: the actions decide
    renderCard(app)
    expect(document.body.textContent).toContain('declares what it may do')
    expect(summaryText()).toContain('Wakes on a 0 7 * * 1-5 schedule, on a github trigger, when a task finishes and when lead-created comes from the app behind crm')
    expect(summaryText()).toContain('Needs a github account, not connected for you')
    openDetails()
    const text = screen.getByTestId('manifest-blocks').textContent || ''
    expect(text).toContain('Reads files under workspace/notes')
    expect(text).toContain('Its program may reach api.example.com')
    // The carve opens an address: the line says what else answers there.
    expect(text).toContain('other sites at the same address')
    expect(text).toContain('never reach your local network or OtoDock itself')
    expect(text).not.toContain('and nothing else')
    expect(text).toContain('Wakes on the schedule 0 7 * * 1-5 as digest')
    expect(text).toContain('a trigger aimed at github')
    expect(text).toContain('a task finishes or lead-created comes from the app behind crm')
    expect(text).toContain('Publishes the snapshot board: the board as JSON')
    expect(text).toContain('leads, of the agent sales')
    expect(text).not.toContain('Calls the app')
    expect(text).toContain('The github-mcp tool, which this agent has')
    expect(text).toContain('not connected for you')
    expect(screen.queryByText(/press the app’s buttons unattended/)).toBeNull()
  })

  it('folds the apps it uses into one line per kind and names each in Details', () => {
    const app = mkApp({
      bindings: [
        { name: 'finance', agent: 'yacht-finance', app: 'finance-board' },
        { name: 'technical', agent: 'yacht-technical', app: 'maintenance' },
        { name: 'crm', agent: 'sales', app: 'leads' },
      ],
      bindings_follow: ['finance', 'technical'],
    })
    renderCard(app)
    const lines = Array.from(screen.getByTestId('manifest-summary').querySelectorAll('li')).map((n) => n.textContent || '')
    expect(lines).toContain('Uses 2 apps of other agents in its department')
    expect(lines).toContain('Uses 1 app of another agent')
    expect(summaryText()).not.toContain('finance-board')
    openDetails()
    const text = screen.getByTestId('manifest-blocks').textContent || ''
    expect(text).toContain('finance-board, of the yacht-finance agent in its department')
    expect(text).toContain('maintenance, of the yacht-technical agent in its department')
    expect(text).toContain('leads, of the agent sales')
    // The declaration stays the manifest as declared: no field the server added.
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    const exact = screen.getByTestId('exact-manifest').textContent || ''
    expect(exact).toContain('yacht-finance')
    expect(exact).not.toContain('bindings_follow')
  })

  it('says one app in its department in the singular', () => {
    renderCard(mkApp({ bindings: [{ name: 'finance', agent: 'yacht-finance', app: 'finance-board' }],
      bindings_follow: ['finance'] }))
    const lines = Array.from(screen.getByTestId('manifest-summary').querySelectorAll('li')).map((n) => n.textContent || '')
    expect(lines).toContain('Uses 1 app of another agent in its department')
    expect(lines.some((l) => l.startsWith('Uses 1 app of another agent') && !l.includes('department'))).toBe(false)
  })

  it('names the agent each binding reaches when the row says it, in its department or not', () => {
    renderCard(mkApp({
      bindings: [
        { name: 'finance', agent: 'yacht-finance', app: 'finance-board' },
        { name: 'crm', agent: 'sales', app: 'leads' },
        { name: 'ops', agent: 'ops', app: 'rota' },
      ],
      bindings_follow: ['finance'],
      bindings_reach: { finance: 'aurora-finance', crm: 'sales-eu' },
    }))
    openDetails()
    expect(screen.getByTestId('uses-finance').textContent).toBe('finance-board, of the agent aurora-finance in its department')
    expect(screen.getByTestId('uses-crm').textContent).toBe('leads, of the agent sales-eu')
    // No agent reached: the declaration's words, as before.
    expect(screen.getByTestId('uses-ops').textContent).toBe('rota, of the agent ops')
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    expect(screen.getByTestId('exact-manifest').textContent).not.toContain('bindings_reach')
  })

  it('names whose account a provider need runs with', () => {
    // A shared app's buttons run with the agent's service account: the
    // card says so, or says whose job the binding is — never "for you".
    renderCard(mkApp({
      manifest_empty: false,
      requires: { providers: ['github', 'google'] },
      requires_status: {
        mcps: [],
        providers: [
          { provider: 'github', mcp: 'github-mcp', connected: true, account: 'theodora', identity: 'the agent' },
          { provider: 'google', mcp: 'google-workspace', connected: false, account: '', identity: 'the agent' },
        ],
      },
    }))
    expect(summaryText()).toContain('Needs a github account, the agent’s own')
    expect(summaryText()).toContain('Needs a google account, but none is set for this agent')
    openDetails()
    const text = screen.getByTestId('manifest-blocks').textContent || ''
    expect(text).toContain("the agent's account theodora")
    expect(text).toContain('none is set for this agent. Choose a service account on the agent’s MCPs page')
    expect(text).not.toContain('not connected for you')
    document.body.innerHTML = ''
    renderCard(mkApp({
      manifest_empty: false, scope: 'personal',
      requires: { providers: ['google'] },
      requires_status: { mcps: [], providers: [
        { provider: 'google', mcp: 'google-workspace', connected: true, account: 'me@example.com', identity: 'you' },
      ] },
    }))
    expect(summaryText()).toContain('Needs a google account, connected for you')
    openDetails()
    expect(document.body.textContent).toContain('connected as me@example.com')
  })

  it('warns when wakes and buttons meet, and keeps the buttons-only headline otherwise', () => {
    renderCard(mkApp({
      manifest_empty: false,
      actions: [{ id: 'r', label: 'Refresh', type: 'fire_task', task_id: 't1', task_name: 'Refresh stats' }],
      handlers: { on_trigger: ['github'] },
    }))
    expect(screen.getByText('Its wakes may press its buttons unattended')).toBeTruthy()
    openDetails()
    expect(screen.getByText(/Wakes may press the app’s buttons unattended/)).toBeTruthy()
    expect(document.body.textContent).toContain('declares what it may do')
    document.body.innerHTML = ''
    renderCard(mkApp({ actions: [{ id: 's', label: 'Stats', type: 'send_prompt', prompt: 'stats' }] }))
    expect(document.body.textContent).toContain('declares 1 action button. Review it before use')
    expect(screen.getByTestId('summary-buttons').textContent).toBe('1 button: Stats')
  })
})

// Secrets: each declared name is said with where its
// value goes and whether a person has set one; the exact manifest shows
// the declaration and never a flag or a value; a Set button opens the
// settings panel for whoever may manage a folder app.
describe('AppApprovalCard — secrets', () => {
  const secretive = (over: Partial<PinnedApp> = {}) => mkApp({
    manifest_empty: false, kind: 'folder',
    egress: ['api.example.test'],
    secrets: [
      { name: 'STRIPE_SECRET_KEY', required: true, description: 'a restricted key', declared: true, set: false,
        sends_to: { host: 'api.example.test', header: 'Authorization', prefix: 'Bearer ' } },
      { name: 'STRIPE_WEBHOOK_SECRET', required: true, declared: true, set: true, set_by: 'alice' },
      { name: 'SMTP_PASSWORD', required: false, declared: true, set: false, env: true },
      { name: 'OLD_KEY', required: false, declared: false, set: true },
    ],
    ...over,
  })

  it('says each secret, its use and whether it is set, and keeps values and flags out of the exact manifest', () => {
    renderCard(secretive())
    expect(screen.getByTestId('summary-secrets').textContent)
      .toBe('Needs the secrets STRIPE_SECRET_KEY, not set, STRIPE_WEBHOOK_SECRET, set and SMTP_PASSWORD, optional, not setSet')
    expect(screen.getByTestId('summary-secrets').className).toContain('text-status-warning-fg')
    openDetails()
    const lines = screen.getAllByTestId('secret-line').map((n) => n.textContent || '')
    expect(lines).toHaveLength(3)
    expect(lines[0]).toContain('Needs the secret STRIPE_SECRET_KEY, a restricted key.')
    expect(lines[0]).toContain('The platform sends it to api.example.test as Authorization. The server never sees it.')
    expect(lines[0]).toContain('Not set, required before the release goes live')
    expect(lines[1]).toContain('Set')
    expect(lines[1]).not.toContain('Not set')
    expect(lines[2]).toContain('The server reads it itself')
    expect(lines[2]).toContain('Not set, optional')
    expect(screen.getByTestId('secret-set-STRIPE_SECRET_KEY').textContent).toBe('Set')
    expect(screen.getByTestId('secret-set-STRIPE_WEBHOOK_SECRET').textContent).toBe('Change')
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    const exact = JSON.parse(screen.getByTestId('exact-manifest').textContent || '{}')
    expect(exact.secrets).toEqual([
      { name: 'STRIPE_SECRET_KEY', required: true, description: 'a restricted key',
        sends_to: { host: 'api.example.test', header: 'Authorization', prefix: 'Bearer ' } },
      { name: 'STRIPE_WEBHOOK_SECRET', required: true },
      { name: 'SMTP_PASSWORD', required: false, env: true },
    ])
    expect(JSON.stringify(exact)).not.toContain('OLD_KEY')
    expect(JSON.stringify(exact)).not.toContain('"set"')
  })

  it('offers no Set button to a viewer who cannot manage the app, and opens the panel for one who can', () => {
    renderCard(secretive({ can_manage: false }))
    openDetails()
    expect(screen.queryByTestId('secret-set-STRIPE_SECRET_KEY')).toBeNull()
    document.body.innerHTML = ''
    renderCard(secretive())
    openDetails()
    fireEvent.click(screen.getByTestId('secret-set-STRIPE_SECRET_KEY'))
    expect(screen.getByTestId('app-settings-panel')).toBeTruthy()
    expect(screen.getByRole('dialog').getAttribute('aria-label')).toBe('Settings of Ops')
  })
})

// What a link may do: the hosts the page may
// open sit under Hosts even without a server host; the list of what outside
// people reach, the bot-check paths and a non-default login lifetime make an
// "Outside people" group; the exact manifest carries the declaration, not the
// defaults.
describe('AppApprovalCard — what a link may do', () => {
  it('says the hosts the page may open, the bot-check paths and the login lifetime', () => {
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder',
      external: { reach: null, links: ['checkout.stripe.com'], challenge: ['/register'], session_days: 7 },
    }))
    openDetails()
    expect(screen.getByTestId('external-links-line').textContent).toContain('Its page may open checkout.stripe.com in a new tab')
    expect(screen.getByTestId('external-challenge-line').textContent).toContain('pass a bot check before /register')
    expect(screen.getByTestId('external-session-line').textContent).toContain('login for 7 days')
    expect(document.body.textContent).toContain('Outside people')
    expect(screen.queryByTestId('outside-routes-line')).toBeNull()
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    const exact = JSON.parse(screen.getByTestId('exact-manifest').textContent || '{}')
    expect(exact.external).toEqual({ links: ['checkout.stripe.com'], challenge: ['/register'], session_days: 7 })
    document.body.innerHTML = ''
    renderCard(mkApp({ manifest_empty: false, kind: 'folder', external: { reach: null, links: [], challenge: [], session_days: 30 } }))
    openDetails()
    expect(screen.queryByTestId('external-links-line')).toBeNull()
    expect(document.body.textContent).not.toContain('Outside people')
  })

  it('says what outside people reach, in words, and that the program decides what it shows', () => {
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder',
      files: { read: ['workspace/films'], write: [] },
      external: { reach: { routes: ['/slots', '/book'], state: ['public'] }, links: [], challenge: ['/book'], session_days: 30 },
    }))
    openDetails()
    expect(screen.getByTestId('outside-routes-line').textContent)
      .toBe('Visitors of a link can use these addresses of its program, and no other: /slots, /book')
    expect(screen.getByTestId('outside-state-line').textContent).toBe('They see this part of its shared data: public')
    expect(screen.getByTestId('outside-folders-line').textContent).toContain('What it shows outside people comes from its own program.')
    expect(screen.getByTestId('summary-outside').textContent).toContain('Visitors of a link reach only /slots and /book')
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    const exact = JSON.parse(screen.getByTestId('exact-manifest').textContent || '{}')
    expect(exact.external).toEqual({ reach: { routes: ['/slots', '/book'], state: ['public'] }, challenge: ['/book'] })
    document.body.innerHTML = ''
    // An empty list: nothing of the program and nothing of the data.
    renderCard(mkApp({ manifest_empty: false, kind: 'folder',
      external: { reach: { routes: [], state: [] }, links: [], challenge: [], session_days: 30 } }))
    openDetails()
    expect(screen.getByTestId('outside-routes-line').textContent).toBe('Visitors of a link can use none of its program')
    expect(screen.getByTestId('outside-state-line').textContent).toBe('They see none of its shared data')
    expect(screen.queryByTestId('outside-folders-line')).toBeNull()
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    expect(JSON.parse(screen.getByTestId('exact-manifest').textContent || '{}').external).toEqual({ reach: {} })
  })

  it('says a manager approves each release of an app that shows outside people your folders', () => {
    const external = { reach: { routes: [], state: [] }, links: [], challenge: [], session_days: 30, manager_approves: true }
    renderCard(mkApp({ manifest_empty: false, kind: 'folder', files: { read: ['workspace/films'], write: [] },
      external, can_approve: false }))
    expect(screen.getByTestId('summary-outside-manager').textContent).toBe('A manager of this agent approves each release')
    expect(screen.queryByText('Approve')).toBeNull()
    expect(document.body.textContent).toContain(
      'Approval needs a manager of this agent. This app can show files from your workspace or knowledge to people outside OtoDock.')
    openDetails()
    expect(screen.getByTestId('outside-manager-line').textContent).toBe(
      'A manager of this agent approves each release. This app can show files from your workspace or knowledge to people outside OtoDock.')
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    expect(JSON.parse(screen.getByTestId('exact-manifest').textContent || '{}').external).toEqual({ reach: {} })
  })
})

// Inbound hooks: each hook is a Wakes line with
// the vendor's scheme, the address, the handler and the secret, plus the
// server-only note; an inbound wake alone never makes the "may press the
// buttons unattended" line, since it never may.
describe('AppApprovalCard — the app\'s own media', () => {
  it('says a link\'s visitors see its media, where its copies came from, and who removes them all', () => {
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder',
      actions: [{ id: 'put', label: 'Copy', type: 'platform', method: 'media.put', min_role: 'editor' }],
      external: { reach: { routes: [], state: [], media: true }, links: [], challenge: [], session_days: 30,
                  media_from: ['workspace/films', 'knowledge/clips'], media_damaged: false, may_clear_media: true },
    }))
    expect(summaryText()).toContain('Visitors of a link can be shown its media')
    expect(summaryText()).toContain('Holds media copied from workspace/films and knowledge/clips')
    openDetails()
    expect(screen.getByTestId('outside-media-line').textContent).toBe('Visitors of a link can see the app’s media and download its documents.')
    expect(screen.getByTestId('media-held-line').textContent).toBe('It holds media copied from workspace/films, knowledge/clips.')
    expect(document.body.textContent).toContain('to copy a file you choose into its own media. Its program, and the sites it reaches, can read the copy.')
    expect(screen.getByTestId('media-clear')).toBeTruthy()
    expect(screen.queryByTestId('media-damaged-line')).toBeNull()
  })

  it('says a record it cannot read, and shows the button to a manager alone', () => {
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder',
      external: { reach: null, links: [], challenge: [], session_days: 30, media_from: [], media_damaged: true,
                  may_clear_media: false },
    }))
    expect(summaryText()).toContain('Its media cannot be read')
    openDetails()
    expect(screen.getByTestId('media-damaged-line').textContent).toBe('Its media cannot be read. A manager can remove them all.')
    expect(screen.queryByTestId('media-clear')).toBeNull()
    expect(screen.queryByTestId('outside-media-line')).toBeNull()
  })
})

describe('AppApprovalCard — inbound hooks', () => {
  it('says each hook with its scheme, address, handler and secret, and the server-only note', () => {
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder',
      actions: [{ id: 'r', label: 'Refresh', type: 'fire_task', task_id: 't1', task_name: 'Refresh' }],
      inbound: {
        stripe: { verify: 'stripe', secret: 'STRIPE_WEBHOOK_SECRET', handler: 'payment' },
        gh: { verify: 'github', secret: 'GH_SECRET', handler: 'push' },
        generic: { verify: 'hmac_sha256', secret: 'HMAC_SECRET', handler: 'generic', header: 'X-Signature' },
        token: { verify: 'bearer', secret: 'BEARER_SECRET', handler: 'poke' },
      },
    }))
    expect(screen.getByTestId('summary-wakes').textContent)
      .toBe('Wakes on Stripe-signed events, on GitHub-signed events, on HMAC-signed events with the X-Signature header and on bearer-authenticated events')
    expect(screen.queryByText(/press its buttons unattended/)).toBeNull()
    openDetails()
    const lines = screen.getAllByTestId('inbound-line').map((n) => n.textContent || '')
    expect(lines).toHaveLength(4)
    expect(lines[0]).toContain('Receives Stripe-signed events at /v1/apps/id-a/inbound/stripe as payment, verified with the secret STRIPE_WEBHOOK_SECRET')
    expect(lines[1]).toContain('GitHub-signed events')
    expect(lines[2]).toContain('HMAC-signed events with the X-Signature header')
    expect(lines[3]).toContain('bearer-authenticated events')
    expect(screen.getByTestId('inbound-note').textContent).toContain('never reaches files, buttons or a chat')
    expect(document.body.textContent).toContain('Wakes (4)')
    expect(screen.queryByText(/press the app’s buttons unattended/)).toBeNull()
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    const exact = JSON.parse(screen.getByTestId('exact-manifest').textContent || '{}')
    expect(exact.inbound.stripe).toEqual({ verify: 'stripe', secret: 'STRIPE_WEBHOOK_SECRET', handler: 'payment' })
  })
})

// Steps: a handler that runs a script where the agent
// runs is said with its file, its hash, its bound and its place; the
// scripts' accounts and the manager-only approval of a shared app; the
// "link input is data" line when a live link reaches the app; a step's
// finish is an event a server handler may wake on.
describe('AppApprovalCard — steps', () => {
  const stepped = (over: Partial<PinnedApp> = {}) => mkApp({
    manifest_empty: false,
    handlers: { on_schedule: { 'docs-sync': { cron: '0 * * * *' } }, on_event: { 'docs-synced': ['step:docs-sync'] } },
    steps: { 'docs-sync': { run: 'scripts/sync-docs.sh', timeout: 300, sha256: '3f9a1b2c3d4e5f60718293a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4' } },
    ...over,
  })

  it('says the script, its hash, its bound and where it runs, and counts the lines', () => {
    renderCard(stepped({ step_target: { kind: 'machine', name: 'Workshop-server' } }))
    expect(screen.getByTestId('summary-wakes').textContent).toBe('Wakes every hour and when the docs-sync step finishes')
    expect(screen.getByTestId('summary-steps').textContent).toBe('Runs the script scripts/sync-docs.sh on Workshop-server')
    openDetails()
    const text = document.body.textContent || ''
    expect(text).toContain('Runs the script scripts/sync-docs.sh on Workshop-server when docs-sync wakes')
    expect(text).toContain('up to 5 minutes, sha256 3f9a1b2c3d4e')
    expect(text).toContain('Wakes when the docs-sync step finishes, as docs-synced')
    expect(screen.queryByTestId('step-link-warning')).toBeNull()
    expect(screen.queryByTestId('step-accounts')).toBeNull()
    // The exact manifest carries the block with the full hash.
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    expect(screen.getByTestId('exact-manifest').textContent).toContain('3f9a1b2c3d4e5f60718293a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4')
    document.body.innerHTML = ''
    renderCard(stepped({ step_target: { kind: 'local' } }))
    expect(screen.getByTestId('summary-steps').textContent).toBe('Runs the script scripts/sync-docs.sh on the OtoDock platform')
    openDetails()
    expect(document.body.textContent).toContain('on the OtoDock platform when docs-sync wakes')
  })

  it('names the accounts the scripts receive, the manager-only approval and the link warning', () => {
    renderCard(stepped({
      requires: { providers: ['github'] },
      requires_status: { mcps: [], providers: [
        { provider: 'github', mcp: 'github-mcp', connected: true, account: 'theodora', identity: 'the agent' },
      ] },
      has_live_link: true, steps_need_manager: true, can_approve: false,
    }))
    expect(screen.getByTestId('summary-step-accounts').textContent).toBe('Its scripts receive the github account of the agent, so approval needs a manager')
    expect(screen.getByTestId('summary-step-accounts').className).toContain('text-status-warning-fg')
    expect(screen.getByTestId('summary-step-link').textContent).toContain('reachable by a link')
    openDetails()
    const text = document.body.textContent || ''
    expect(screen.getByTestId('step-accounts').textContent).toContain('The scripts receive the github account of the agent')
    expect(text).toContain('a manager of this agent must approve this')
    expect(screen.getByTestId('step-link-warning').textContent).toContain('reachable by a link')
    expect(text).toContain('Approval needs a manager of this agent: its scripts receive the agent’s accounts.')
    document.body.innerHTML = ''
    // A personal app's scripts get the owner's own account: no manager line.
    renderCard(stepped({
      scope: 'personal', requires: { providers: ['github'] },
      requires_status: { mcps: [], providers: [
        { provider: 'github', mcp: 'github-mcp', connected: true, account: 'me', identity: 'you' },
      ] },
    }))
    expect(screen.getByTestId('summary-step-accounts').textContent).toBe('Its scripts receive the github account of the owner')
    expect(screen.getByTestId('summary-step-accounts').className).not.toContain('text-status-warning-fg')
    openDetails()
    expect(screen.getByTestId('step-accounts').textContent).toContain('of the owner')
    expect(document.body.textContent).not.toContain('a manager of this agent must approve this')
  })
})

// Checks: a button that fires a task names the checks it
// attaches to the run; a handler may be a check's handler section, and
// may wake on a turn's end or a verdict.
describe('AppApprovalCard — checks', () => {
  it('names the checks a fire_task button attaches, and the check events a handler wakes on', () => {
    renderCard(mkApp({
      manifest_empty: false,
      actions: [{ id: 'r', label: 'Release', type: 'fire_task', task_id: 't1', task_name: 'Release', checks: ['coding', 'style'] }],
      handlers: { on_event: { lint: ['check:coding'], tally: ['turn_finished', 'check_verdict'] } },
    }))
    expect(screen.getByTestId('summary-wakes').textContent)
      .toBe('Wakes when the coding check asks it to judge a turn, when a chat turn ends and when a check gives a verdict')
    openDetails()
    const text = document.body.textContent || ''
    expect(text).toContain('Runs the task “Release”.')
    expect(text).toContain('It also runs the checks coding, style on its result')
    expect(text).toContain('the coding check asks it to judge a turn')
    expect(text).toContain('a chat turn ends or a check gives a verdict')
  })
})

// The card is a shrinkable column (found on the phone 2026-09-16: an
// expanded card ran past the screen with no way to scroll it): pinned
// header, a body that scrolls when the card is clamped, pinned Approve
// with the two fold toggles.
describe('AppApprovalCard — a shrinkable card', () => {
  const many = Array.from({ length: 7 }, (_, i) => ({
    id: `b${i}`, label: `Button ${i}`, type: 'send_prompt' as const, prompt: `p${i}`,
  }))

  it('pins the headline and Approve, scrolls the body, and opens both folds inside it', () => {
    renderCard(mkApp({ actions: many }))
    const card = screen.getByTestId('app-approval-card')
    expect(card.className).toContain('min-h-0')
    expect(card.className).toContain('shrink')
    expect(card.className).toContain('flex-col')
    const header = screen.getByTestId('app-card-header')
    const body = screen.getByTestId('app-card-body')
    const footer = screen.getByTestId('app-card-footer')
    expect(header.className).toContain('shrink-0')
    expect(body.className).toContain('overflow-y-auto')
    expect(body.className).toContain('min-h-0')
    expect(footer.className).toContain('shrink-0')
    expect(header.textContent).toContain('declares 7 action buttons')
    expect(body.contains(screen.getByTestId('manifest-summary'))).toBe(true)
    expect(footer.contains(screen.getByText('Approve'))).toBe(true)
    expect(footer.contains(screen.getByTestId('details-toggle'))).toBe(true)
    expect(footer.contains(screen.getByTestId('exact-manifest-toggle'))).toBe(true)
    openDetails()
    expect(body.contains(screen.getByTestId('manifest-blocks'))).toBe(true)
    expect(screen.getByTestId('manifest-blocks').className).not.toContain('overflow-hidden')
    fireEvent.click(screen.getByTestId('exact-manifest-toggle'))
    expect(body.contains(screen.getByTestId('exact-manifest'))).toBe(true)
    expect(screen.getByTestId('exact-manifest').className).not.toContain('max-h-')
    fireEvent.click(screen.getByTestId('details-toggle'))
    expect(screen.queryByTestId('manifest-blocks')).toBeNull()
  })
})

describe('meetsFloor', () => {
  it('ranks viewer < editor < manager < admin and defaults to every viewer', () => {
    expect(meetsFloor({}, 'viewer')).toBe(true)
    expect(meetsFloor({}, undefined)).toBe(true)
    expect(meetsFloor({ min_role: 'editor' }, 'viewer')).toBe(false)
    expect(meetsFloor({ min_role: 'editor' }, 'editor')).toBe(true)
    expect(meetsFloor({ min_role: 'manager' }, 'editor')).toBe(false)
    expect(meetsFloor({ min_role: 'manager' }, 'admin')).toBe(true)
  })

  // Several needed MCPs make ONE line (a template app lists every tool its
  // cards describe), the missing ones named; one MCP keeps its own line.
  it('folds the MCPs an app needs into one line and names the missing ones', () => {
    renderCard(mkApp({
      requires: { mcps: ['schedules-mcp', 'notifications-mcp', 'file-tools', 'memory-mcp', 'meetings-mcp'] },
      requires_status: {
        mcps: [
          { name: 'schedules-mcp', assigned: true }, { name: 'notifications-mcp', assigned: true },
          { name: 'file-tools', label: 'File Tools', assigned: false }, { name: 'memory-mcp', assigned: true },
          { name: 'meetings-mcp', assigned: true },
        ],
        providers: [],
      },
    }))
    const line = screen.getByTestId('summary-mcps')
    expect(line.textContent).toBe('Needs the tools schedules-mcp, notifications-mcp, File Tools, memory-mcp and 1 more. This agent does not have File Tools yet.')
    expect(line.className).toContain('text-status-warning-fg')
    expect(screen.queryByTestId('summary-mcp-file-tools')).toBeNull()
  })

  it('says all assigned in one line, and nothing of assignment before a row exists', () => {
    renderCard(mkApp({
      requires: { mcps: ['a-mcp', 'b-mcp'] },
      requires_status: { mcps: [{ name: 'a-mcp', assigned: true }, { name: 'b-mcp', assigned: true }], providers: [] },
    }))
    expect(screen.getByTestId('summary-mcps').textContent).toBe('Needs the tools a-mcp and b-mcp, which this agent has.')
  })
})

describe('AppApprovalCard — placed apps and the audience', () => {
  const exports = {
    methods: { status: { description: 'the status' }, 'update-project': { description: 'write one', min_role: 'editor' as const } },
    snapshots: { board: { description: 'the board' } },
  }

  it('words the audience and the per-viewer methods, and names the agents the calls answer', () => {
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder',
      actions: [
        { id: 'who', label: 'Who', type: 'platform', method: 'app.audience', min_role: 'editor' },
        { id: 'r', label: 'R', type: 'platform', method: 'viewer.data.read' },
        { id: 'w', label: 'W', type: 'platform', method: 'viewer.data.write' },
      ],
      exports,
    }))
    expect(screen.getByTestId('summary-data').textContent).toBe('Uses the platform for who uses it, your saved data and saving your data')
    expect(screen.getByTestId('summary-placed-calls').textContent).toBe('Answers the agents it is placed in with the status call and the update-project call')
    openDetails()
    const body = screen.getByTestId('manifest-blocks').textContent || ''
    expect(body).toContain('Asks the platform for app.audience: who uses this app and with what role. That is its members and the people it is shared with. It also lists the agents it is placed in')
    expect(body).toContain('Asks the platform for viewer.data.write: to save your own data in this app')
    expect(body).toContain('Offers to other apps and to the agents it is placed in')
    expect(body).toContain('Other apps can call update-project: write one')
    expect(screen.getByTestId('offers-placed-note').textContent).toContain('also answer chats and tasks in agents a share places this app in')
    expect(screen.getAllByText('editors and up').length).toBeGreaterThanOrEqual(2)
  })

  it('words the old-copies method on the card', () => {
    renderCard(mkApp({
      manifest_empty: false, kind: 'folder',
      actions: [{ id: 'forget', label: 'Forget', type: 'platform', method: 'app.forget_copies' }],
    }))
    openDetails()
    expect(screen.getByTestId('manifest-blocks').textContent || '')
      .toContain('Asks the platform for app.forget_copies: to remove the older copies of its database')
  })

  it('keeps the plain Offers words for an app that exports no call', () => {
    renderCard(mkApp({ manifest_empty: false, kind: 'folder', exports: { snapshots: exports.snapshots } }))
    expect(screen.queryByTestId('summary-placed-calls')).toBeNull()
    openDetails()
    const body = screen.getByTestId('manifest-blocks').textContent || ''
    expect(body).toContain('Offers to other apps')
    expect(body).not.toContain('placed in')
    expect(screen.queryByTestId('offers-placed-note')).toBeNull()
  })
})

describe('AppApprovalCard — scripts that wait for a manager', () => {
  const steps = { sync: { run: 'scripts/sync.sh', timeout: 60, sha256: 'x' } }
  const waiting = (over: Partial<PinnedApp> = {}) => mkApp({
    actions: [{ id: 'go', label: 'Go', type: 'send_prompt', prompt: 'go' }], manifest_empty: false,
    actions_approved: true, steps, steps_need_manager: true, steps_wait: true, ...over,
  })

  it('asks a person who may approve as a manager, in one plain line', () => {
    const app = waiting()
    expect(appNeedsApproval(app)).toBe(true)
    renderCard(app)
    expect(screen.getByTestId('app-card-header').textContent)
      .toBe('Until a manager approves “Ops”, it cannot use the agent’s accounts.')
    expect(screen.getByRole('button', { name: 'Approve' })).toBeTruthy()
  })

  it('asks nobody who may not approve it, and nothing once a manager approved', () => {
    expect(appNeedsApproval(waiting({ can_approve: false }))).toBe(false)
    expect(appNeedsApproval(waiting({ steps_wait: false }))).toBe(false)
  })
})
