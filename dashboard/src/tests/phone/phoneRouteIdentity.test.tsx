/**
 * Route identity UI (RouteModal + routes table): the identity modes (the
 * agent's own line has its own file, phoneRouteAgentLine.test.tsx), the
 * tied-user picker with its PIN advisory, the remember-callers toggle
 * (callers are always viewers — no role control), the MCP preview, the
 * server-computed warnings surfaced on save and in the table, and the
 * acknowledgement a user-mode inbound route needs to save without a PIN.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import * as authApi from '@/api/auth'
import PhoneServersTab from '@/pages/admin/PhoneServersTab'
import { answerDialog, findAlertDialog, renderWithDialogs } from '../dialogsHarness'

const fetchSpy = vi.spyOn(authApi, 'apiFetch')

function makeRoute(over: Record<string, unknown> = {}) {
  return {
    id: 'r1', direction: 'inbound', name: 'Main Line', agent: 'assistant',
    language: 'en', llm_mode: 'proxy', phone_server_id: 1,
    stt_provider_id: null, tts_provider_id: null, greeting: '',
    phone_context_override: '', backchannel_mode: 'on',
    thinking_filler_mode: 'on', background_sound: 'off', enabled: true,
    audiosocket_uuid: null, did: '+16083191947', ami_caller_id: '',
    ami_outbound_context: '', dial_prefix: '', trigger_slug: null,
    identity_mode: 'caller', identity_user_sub: null, role: 'viewer', remember_callers: true,
    pin_configured: false, warnings: [], created_at: '', updated_at: '', ...over,
  }
}

const PREVIEW = {
  attached: [{ name: 'memory-mcp', label: 'Memory' }],
  excluded: [{ name: 'schedules-mcp', label: 'Schedules', reason: 'Not available to external callers' }],
}

const NO_PIN_NOTE = 'This line has no PIN. Anyone who calls it acts as Alice. Set a PIN on this line.'
const ADMIN_NOTE = 'Alice is an admin, and the agent is for admins only. Calls on this line run with manager rights, the most a phone line gets.'

function mockApi(routes: unknown[], opts: {
  engine?: string; saveResponse?: Record<string, unknown>; pinDeleteResponse?: Record<string, unknown>
  sharedOnly?: boolean
} = {}) {
  fetchSpy.mockImplementation(async (path: string, init?: RequestInit) => {
    const ok = (body: unknown) => ({ ok: true, json: async () => body }) as Response
    if (path.startsWith('/v1/admin/phone/routes/mcp-preview')) return ok(PREVIEW)
    if (path.startsWith('/v1/admin/phone/routes')) {
      if (init?.method === 'PUT' || init?.method === 'POST') return ok({ id: 'r1', ...(opts.saveResponse ?? {}) })
      if (init?.method === 'DELETE') return ok(opts.pinDeleteResponse ?? {})
      return ok({ routes })
    }
    if (path.startsWith('/v1/admin/phone-servers')) {
      return ok({ servers: [{ id: 1, name: 'twil', adapter_type: 'twilio', is_default: true }] })
    }
    if (path.startsWith('/v1/agents/assistant/users')) {
      return ok({ users: [{ sub: 'u-alice', name: 'Alice', email: 'alice@x', role: 'editor' }] })
    }
    if (path.startsWith('/v1/agents')) {
      return ok({ agents: [{ name: 'assistant', execution_path: opts.engine ?? 'claude-code-cli',
        ...(opts.sharedOnly ? { collaborative: false, default_scope: 'agent' } : {}) }] })
    }
    if (path.startsWith('/v1/triggers')) return ok({ triggers: [] })
    return ok({})
  })
}

function renderTab() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return renderWithDialogs(<QueryClientProvider client={qc}><PhoneServersTab /></QueryClientProvider>)
}

async function openEdit() {
  fireEvent.click(await screen.findByText('Edit'))
}

// The confirm names the picked user, so a test waits for the picker's list.
async function pickerWithAlice() {
  const picker = await screen.findByLabelText('Platform user')
  await within(picker).findByText(/Alice/)
  return picker
}

function routePut() {
  return fetchSpy.mock.calls.find(([p, i]) => p === '/v1/admin/phone/routes/r1' && i?.method === 'PUT')
}

/** No dialog on screen says this (the routes table's own marker may). */
function noDialogSays(text: string) {
  for (const d of screen.queryAllByRole('alertdialog')) expect(d.textContent).not.toContain(text)
}

/** The no-PIN confirm: it names the tied user; answer it. */
async function answerNoPin(button: 'Save without a PIN' | 'Cancel') {
  const ask = await findAlertDialog('Save without a PIN?')
  expect(ask.textContent).toMatch(/Anyone who calls this line acts as Alice, with all their tools and credentials\./)
  await act(async () => { await answerDialog(button, 'Save without a PIN?') })
}

function pinCard() {
  return screen.getByText('Require a PIN').closest('div')!.parentElement!
}

describe('route identity', () => {
  afterEach(() => { fetchSpy.mockReset() })

  it('defaults to per-caller with the remember control and the tool preview', async () => {
    mockApi([makeRoute({ role: 'manager' })])   // a legacy column value: never shown
    renderTab()
    // The table names the identity without a role suffix.
    const cell = await screen.findByText('per caller')
    expect(cell).not.toHaveTextContent('manager')
    await openEdit()
    const group = screen.getByRole('radiogroup', { name: 'Caller identity' })
    expect((within(group).getByRole('radio', { name: /Per caller/ }) as HTMLInputElement).checked).toBe(true)
    // Callers are always external identities: no role control anywhere in the form.
    expect(screen.queryByLabelText('Role on the agent')).not.toBeInTheDocument()
    expect(screen.queryByText(/Editor|Manager —/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'About Per caller, recommended' }), { detail: 0 })
    expect(screen.getByRole('tooltip')).toHaveTextContent(
      "Each phone number gets its own private notes and files. Each caller is an external identity and gets only the tools a manager picks in the agent's settings.")
    expect(screen.getByRole('tooltip')).not.toHaveTextContent(/viewer|shared space/)
    expect(screen.getByText('Remember callers')).toBeInTheDocument()
    expect(screen.queryByLabelText('Platform user')).not.toBeInTheDocument()
    // The preview names what reaches the line and what never does.
    const preview = await screen.findByTestId('route-mcp-preview')
    expect(preview).toHaveTextContent('Available on this line: Memory')
    expect(preview).toHaveTextContent('Not on calls: Schedules')
    expect(fetchSpy.mock.calls.some(([p]) =>
      String(p).startsWith('/v1/admin/phone/routes/mcp-preview?') && String(p).includes('identity_mode=caller'))).toBe(true)
  })

  it('drops the private folder sentence for a Shared-only agent, from the list the tab loads', async () => {
    mockApi([makeRoute()], { sharedOnly: true })
    renderTab()
    await openEdit()
    await waitFor(() => expect(fetchSpy.mock.calls.some(([p]) => String(p).startsWith('/v1/agents'))).toBe(true))
    fireEvent.click(screen.getByRole('button', { name: 'About Per caller, recommended' }), { detail: 0 })
    await waitFor(() => expect(screen.getByRole('tooltip')).toHaveTextContent(
      /^Each caller is an external identity and gets only the tools a manager picks in the agent's settings\.$/))
    expect(screen.getByRole('tooltip')).not.toHaveTextContent(/private notes|shared space/)
  })

  it('a user-tied route shows the attached-user picker, the PIN advisory, and hides remember-callers', async () => {
    mockApi([makeRoute()])
    renderTab()
    await openEdit()
    fireEvent.click(screen.getByRole('radio', { name: /A platform user/ }))
    const picker = await pickerWithAlice()
    expect(screen.getByText(/anyone who calls this number acts as that user/)).toBeInTheDocument()
    expect(screen.queryByText('Remember callers')).not.toBeInTheDocument()
    // No user picked yet → cannot save.
    expect(screen.getByText('Save').closest('button')).toBeDisabled()
    fireEvent.change(picker, { target: { value: 'u-alice' } })
    expect(screen.getByText('Save').closest('button')).not.toBeDisabled()
    // Saving without a PIN asks first and sends the acknowledgement.
    fireEvent.click(screen.getByText('Save'))
    expect(routePut()).toBeUndefined()
    await answerNoPin('Save without a PIN')
    await waitFor(() => {
      const put = routePut()
      expect(put).toBeTruthy()
      const body = JSON.parse(String(put![1]!.body))
      expect(body.identity_mode).toBe('user')
      expect(body.identity_user_sub).toBe('u-alice')
      expect(body.acknowledge_no_pin).toBe(true)
      expect(body).not.toHaveProperty('warnings')
      expect(body).not.toHaveProperty('pin')
    })
  })

  it('offers exactly three identities: per caller, a platform user, the agent itself', async () => {
    mockApi([makeRoute()])
    renderTab()
    await openEdit()
    const group = screen.getByRole('radiogroup', { name: 'Caller identity' })
    expect(within(group).getAllByRole('radio')).toHaveLength(3)
    expect(within(group).getByRole('radio', { name: /The agent itself/ })).toBeInTheDocument()
    expect(within(group).queryByLabelText(/^Shared/)).not.toBeInTheDocument()
  })

  it('shows no engine warning of its own for a Codex agent (the server decides)', async () => {
    // Codex takes per-caller calls in the local sandbox (2026-09-08); the
    // one remaining case (a remote execution target) arrives as a server
    // warning on the row, like every other advisory.
    mockApi([makeRoute()], { engine: 'codex-cli' })
    renderTab()
    await openEdit()
    await screen.findByTestId('route-mcp-preview')
    expect(screen.queryByText(/cannot take external calls/)).not.toBeInTheDocument()
    expect(screen.queryByText(/runs on Codex/)).not.toBeInTheDocument()
  })

  it('surfaces the server warnings on save and marks the row, minus the note just confirmed', async () => {
    mockApi([makeRoute({ identity_mode: 'user', identity_user_sub: 'u-alice', warnings: [NO_PIN_NOTE] })],
      { saveResponse: { warnings: [NO_PIN_NOTE, ADMIN_NOTE] } })
    renderTab()
    expect(await screen.findByLabelText('Route warnings')).toBeInTheDocument()
    await openEdit()
    await pickerWithAlice()
    fireEvent.click(screen.getByText('Save'))
    await answerNoPin('Save without a PIN')
    const notes = await findAlertDialog('Route saved. Please note:')
    expect(notes.textContent).toContain(ADMIN_NOTE)
    noDialogSays('no PIN')
  })

  it('Cancel on the confirm sends nothing and keeps the modal open', async () => {
    mockApi([makeRoute({ identity_mode: 'user', identity_user_sub: 'u-alice', warnings: [NO_PIN_NOTE] })])
    renderTab()
    await openEdit()
    await pickerWithAlice()
    fireEvent.click(screen.getByText('Save'))
    await answerNoPin('Cancel')
    expect(routePut()).toBeUndefined()
    expect(screen.getByText('Save')).toBeInTheDocument()
    expect(screen.getByLabelText('Platform user')).toBeInTheDocument()
  })

  it('setting a PIN in the same save sends it with the route and asks nothing', async () => {
    mockApi([makeRoute({ identity_mode: 'user', identity_user_sub: 'u-alice', warnings: [NO_PIN_NOTE] })],
      { saveResponse: { warnings: [] } })
    renderTab()
    await openEdit()
    await pickerWithAlice()
    fireEvent.click(pinCard().querySelector('[role="switch"]')!)
    fireEvent.change(screen.getByPlaceholderText('6 digits'), { target: { value: '471125' } })
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => {
      const put = routePut()
      expect(put).toBeTruthy()
      const body = JSON.parse(String(put![1]!.body))
      expect(body.pin).toBe('471125')
      expect(body).not.toHaveProperty('acknowledge_no_pin')
    })
    expect(fetchSpy.mock.calls.some(([p]) => String(p).startsWith('/v1/admin/phone/routes/r1/pin'))).toBe(false)
    expect(screen.queryByRole('alertdialog')).toBeNull()
  })

  it('turning the PIN off on a user-mode route asks, flags the removal, and does not repeat the note', async () => {
    mockApi([makeRoute({ identity_mode: 'user', identity_user_sub: 'u-alice', pin_configured: true })],
      { saveResponse: { warnings: [] }, pinDeleteResponse: { warnings: [NO_PIN_NOTE] } })
    renderTab()
    await openEdit()
    await pickerWithAlice()
    fireEvent.click(pinCard().querySelector('[role="switch"]')!)
    expect(screen.getByText('The PIN will be removed when you save.')).toBeInTheDocument()
    fireEvent.click(screen.getByText('Save'))
    await answerNoPin('Save without a PIN')
    await waitFor(() => {
      expect(fetchSpy.mock.calls.some(
        ([p, i]) => p === '/v1/admin/phone/routes/r1/pin?acknowledge_no_pin=true' && i?.method === 'DELETE')).toBe(true)
    })
    expect(JSON.parse(String(routePut()![1]!.body)).acknowledge_no_pin).toBe(true)
    noDialogSays('no PIN')
  })

  it('a caller-mode save never asks', async () => {
    mockApi([makeRoute()])
    renderTab()
    await openEdit()
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => { expect(routePut()).toBeTruthy() })
    expect(screen.queryByRole('alertdialog')).toBeNull()
    expect(JSON.parse(String(routePut()![1]!.body))).not.toHaveProperty('acknowledge_no_pin')
  })
})
