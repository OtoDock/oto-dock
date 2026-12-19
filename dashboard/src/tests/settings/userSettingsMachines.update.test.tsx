/**
 * User Settings → My machines, a person's own computer's Updates block: its
 * version, the automatic-update switch and Update now, through the person's
 * own routes. An admin's computer in the same list shows none: an admin
 * updates it from the admin page.
 */
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'

const h = vi.hoisted(() => ({
  layers: undefined as unknown,
  presses: [] as unknown[],
  mine: [] as boolean[],
  machines: [] as unknown[],
}))

const idle = { mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve()), isPending: false, error: null }
vi.mock('@/api/remoteMachines', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/remoteMachines')>()),
  useMyRemoteMachines: () => ({ data: { machines: h.machines, targets: [] }, isLoading: false }),
  usePairMyMachine: () => idle,
  useDeleteMyMachine: () => idle,
  useSetMyRemoteTarget: () => idle,
  useRemoveMyRemoteTarget: () => idle,
  useSetMyAllowFullFs: () => idle,
  useSetMyDeviceGrants: () => idle,
  useSetBrowserMode: () => idle,
  useSetBrowserToken: () => idle,
  useSetAutoUpdate: (mine: boolean) => { h.mine.push(mine); return idle },
  useTriggerUpdateNow: (mine: boolean) => {
    h.mine.push(mine)
    return { ...idle, mutateAsync: async (args: unknown) => { h.presses.push(args) } }
  },
}))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { sub: 'u1', role: 'admin', agent_roles: {}, feature_flags: {} } }),
}))
vi.mock('@/components/RemoteBadge', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/RemoteBadge')>()),
  default: () => null,
}))
vi.mock('@/components/PairInstallCommand', () => ({ default: () => null }))
vi.mock('@/api/agents', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/agents')>()),
  useExecutionLayers: () => ({ data: h.layers }),
}))

import { MyMachinesSection } from '@/pages/UserSettings.machines'

const machine = (id: string, name: string, scope: string, extra = {}) => ({
  id, name, pairing_scope: scope, registered_by: 'u1', status: 'online', last_seen: null,
  last_heartbeat_age_s: 2, capabilities: { os: 'linux' }, assigned_agents: [], allow_full_fs: false,
  browser_mode: 'dedicated', satellite_version: '0.5.201', auto_update_enabled: false, ...extra,
})

beforeEach(() => { h.presses = []; h.mine = []; h.layers = undefined })

describe('A person\'s own computer in User Settings', () => {
  it('the person sees the version, the switch and Update now on their own computer', () => {
    h.machines = [machine('m-own', 'Work laptop', 'user', { update_state: 'available' })]
    render(<MyMachinesSection />)
    fireEvent.click(screen.getByText('Work laptop'))
    expect(screen.getByText('0.5.201')).toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'Auto-update' })).not.toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: 'Update now' }))
    expect(h.presses).toEqual([{ machine_id: 'm-own', anyway: false }])
    expect(h.mine.length).toBeGreaterThan(0)
    expect(h.mine.every(Boolean)).toBe(true)
  })

  it('the card names an engine its computer has no program for, by the page\'s engine list', () => {
    h.layers = { 'codex-cli': { name: 'codex-cli', display_name: 'Codex', identity: { vendor_label: '' },
    runtime: { installed_name: 'codex', binary: 'codex' } } }
    h.machines = [machine('m-own', 'Work laptop', 'user', {
      capabilities: { os: 'linux', engines: ['codex-cli'], installed_clis: [] } })]
    render(<MyMachinesSection />)
    expect(screen.getByText('Codex is not installed on this computer, so chats that use it cannot run here.'))
      .toBeInTheDocument()
  })

  it('an admin\'s computer in the person\'s list shows no update control', () => {
    h.machines = [machine('m-rack', 'Rack', 'admin', { update_state: 'available' })]
    render(<MyMachinesSection />)
    fireEvent.click(screen.getByText('Rack'))
    expect(screen.queryByText(/OtoDock version/)).toBeNull()
    expect(screen.queryByRole('button', { name: 'Update now' })).toBeNull()
  })

  it('the confirm of Update now anyway asks without a count', async () => {
    h.machines = [machine('m-own', 'Work laptop', 'user', { update_state: 'waiting' })]
    render(<MyMachinesSection />)
    fireEvent.click(screen.getByText('Work laptop'))
    fireEvent.click(screen.getByRole('button', { name: 'Update now anyway' }))
    const dialog = await screen.findByRole('alertdialog')
    expect(within(dialog).getByText(
      'The update stops the sessions on this machine. Chats that are working continue by themselves after it. Idle chats start again at their next message.')).toBeInTheDocument()
    expect(h.presses).toEqual([])
  })
})
