import { describe, expect, it } from 'vitest'
import { TOOL_FILTER, toolEntryShown, toolStatusLine } from '@/components/catalog/toolEntry'

// ─── A tool's or a skill package's status line in plain words, where the
//     store once showed pills, and the search and the status filter ───

const entry = (extra: Record<string, unknown> = {}) => ({
  name: 'linear', label: 'Linear', description: 'Issues', version: '', tags: ['issues'], author: 'Acme',
  installed: false, installed_version: null, update_available: false, enabled_for_agents: [] as string[],
  pending_request: null as number | null, pending_request_count: 0, platform_compat_ok: true, ...extra,
}) as never

const line = (extra: Record<string, unknown>, ctx: Partial<Parameters<typeof toolStatusLine>[1]> = {}) =>
  toolStatusLine(entry(extra), { agentScoped: false, enabledHere: false, canEnable: false, ...ctx }).text
const tone = (extra: Record<string, unknown>) =>
  toolStatusLine(entry(extra), { agentScoped: false, enabledHere: false, canEnable: false }).tone

describe('the status line on the admin’s page', () => {
  it('counts the agents and the requests, one and many', () => {
    expect(line({ installed: true, enabled_for_agents: ['a'] })).toBe('Installed. Used by 1 agent.')
    expect(line({ installed: true, enabled_for_agents: ['a', 'b'], pending_request_count: 1 })).toBe('Installed. Used by 2 agents. 1 request waits.')
    expect(line({ installed: true })).toBe('Installed.')
    expect(line({ pending_request_count: 3 })).toBe('Not installed. 3 requests wait.')
    expect(line({})).toBe('Not installed.')
  })

  it('takes the warning tone while a request waits for the admin', () => {
    expect(tone({ pending_request_count: 3 })).toBe('warning')
    expect(tone({ installed: true, enabled_for_agents: ['a'], pending_request_count: 1 })).toBe('warning')
    expect(tone({})).toBe('neutral')
    expect(tone({ installed: true })).toBe('success')
  })

  it('names the catalog’s newer version, or a newer setup under the same version', () => {
    expect(line({ installed: true, update_available: true, installed_version: '1.0.2', version: '1.0.3' })).toBe('Version 1.0.3 is in the community list.')
    expect(line({ installed: true, update_available: true, installed_version: '1.0.3', version: '1.0.3' })).toBe('A newer setup is in the community list.')
  })
})

describe('the status line on an agent’s page', () => {
  it('says how the entry stands for the agent', () => {
    const on = { agentScoped: true }
    expect(line({}, { ...on, filesMissing: true })).toBe('Its files are missing. Reinstall it to use it again.')
    expect(line({}, { ...on, enabledHere: true })).toBe('This agent uses it.')
    expect(line({ pending_request: 4 }, on)).toBe('Your request waits for an admin.')
    expect(line({ installed: true }, { ...on, canEnable: true })).toBe('Installed. Turn it on for this agent with Enable.')
    expect(line({ installed: true }, on)).toBe('Installed. An admin must give this agent access.')
    expect(line({}, on)).toBe('Not installed yet.')
  })
})

describe('the search and the status filter', () => {
  it('keep what matches', () => {
    expect(toolEntryShown(entry(), 'issue', TOOL_FILTER.ALL)).toBe(true)
    expect(toolEntryShown(entry(), 'acme', TOOL_FILTER.ALL)).toBe(true)
    expect(toolEntryShown(entry(), 'zebra', TOOL_FILTER.ALL)).toBe(false)
    expect(toolEntryShown(entry({ installed: true }), '', TOOL_FILTER.NOT_INSTALLED)).toBe(false)
    expect(toolEntryShown(entry({ installed: true }), '', TOOL_FILTER.INSTALLED)).toBe(true)
    expect(toolEntryShown(entry({ enabled_for_agents: ['dev'] }), '', TOOL_FILTER.ENABLED_HERE, 'dev')).toBe(true)
    expect(toolEntryShown(entry(), '', TOOL_FILTER.PENDING_REQUEST, 'dev')).toBe(false)
  })
})
