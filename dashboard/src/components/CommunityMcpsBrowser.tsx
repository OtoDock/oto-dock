/**
 * Browse Community MCPs drawer.
 *
 * Reusable across the admin MCP Servers page and the agent MCP tab. Pass an
 * `agentSlug` to say how each MCP stands for that agent; without one the
 * store is the admin's (how many agents use each MCP, the requests that
 * wait). Each MCP is the catalogs' one card (`ToolEntryCard`): what it is,
 * its facts in plain lines, its status line and its buttons. Install and
 * Request open the one install dialog.
 */

import { useMemo, useState } from 'react'
import {
  useCommunityMcps,
  useInstallCommunityMcp,
  type CatalogInstallJob,
  type CommunityMcpEntry,
} from '../api/community'
import { useAgentMcps, useSetAgentMcps } from '../api/mcps'
import { errorText } from '../lib/http/apiJson'
import ToolEntryCard from './catalog/ToolEntryCard'
import { TOOL_FILTER, jobRunning, toolEntryShown, useToolInstallJobs } from './catalog/toolEntry'
import Dialog from './ui/Dialog'
import Button from './ui/Button'
import { Input, Select } from './ui/Field'
import { DIALOG_PANEL } from './ui/classes'

interface Props {
  open: boolean
  onClose: () => void
  /** The agent's name as people know it, for the dialog's "For <agent>." */
  agentName?: string
  /** When set, each card says how the MCP stands for this agent. Otherwise admin/global. */
  agentSlug?: string
}

export default function CommunityMcpsBrowser({ open, onClose, agentSlug, agentName }: Props) {
  const { data, isLoading, isError, error } = useCommunityMcps(open, agentSlug)
  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState<string>(TOOL_FILTER.ALL)
  // The admin's installs, polled while the store is open.
  const installJobs = useToolInstallJobs(open && !agentSlug, 'community-mcps')

  const filtered = useMemo(
    () => (data?.mcps ?? []).filter(mcp => toolEntryShown(mcp, search, statusFilter, agentSlug)),
    [data, search, statusFilter, agentSlug],
  )

  if (!open) return null

  return (
    <Dialog
      onClose={onClose}
      placement="top"
      aria-label="Browse Community MCPs"
      panelClassName={`${DIALOG_PANEL} max-w-6xl max-h-[calc(100vh-4rem)] flex flex-col overflow-hidden`}
    >
        {/* Header */}
        <div className="flex items-center justify-between gap-3 px-5 py-4 border-b border-subtle">
          <div>
            <h3 className="text-base font-semibold text-primary">Browse Community MCPs</h3>
            <p className="text-xs text-tertiary mt-0.5">
              {agentSlug
                ? `Showing MCPs available for ${agentName || agentSlug}.`
                : 'MCPs you can install, from the OtoDock community.'}
              {data?.fetched_from && (
                <>
                  {' '}Community list updated {data.updated_at ? new Date(data.updated_at).toLocaleString() : ''}.
                </>
              )}
            </p>
          </div>
          <button onClick={onClose} className="text-tertiary hover:text-primary text-lg leading-none">&times;</button>
        </div>

        {/* Filters */}
        <div className="flex flex-wrap items-center gap-2 px-5 py-3 border-b border-subtle">
          <Input
            type="text"
            value={search}
            onChange={e => setSearch(e.target.value)}
            placeholder="Search by name, description or tag"
            className="flex-1 min-w-[200px]"
          />
          <Select
            value={statusFilter}
            onChange={e => setStatusFilter(e.target.value)}
            className="sm:w-auto"
          >
            <option value={TOOL_FILTER.ALL}>All statuses</option>
            <option value={TOOL_FILTER.INSTALLED}>Installed</option>
            <option value={TOOL_FILTER.NOT_INSTALLED}>Not installed</option>
            {agentSlug && <option value={TOOL_FILTER.ENABLED_HERE}>Used by this agent</option>}
            {agentSlug && <option value={TOOL_FILTER.PENDING_REQUEST}>Waiting for an admin</option>}
          </Select>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-5 py-4 bg-surface-page">
          {isLoading && (
            <div className="text-sm text-tertiary">Loading the community list...</div>
          )}
          {isError && (
            <div className="rounded-card border border-status-danger-border bg-status-danger-bg p-3 text-sm text-status-danger-fg" data-testid="catalog-unread">
              {errorText(error)}
            </div>
          )}
          {data && filtered.length === 0 && (
            <div className="text-sm text-tertiary">No MCPs match the current filters.</div>
          )}

          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3 items-start">
            {filtered.map(mcp => (
              <McpCard key={mcp.name} mcp={mcp} agentSlug={agentSlug} agentName={agentName} job={installJobs.get(mcp.name)} />
            ))}
          </div>
        </div>

        {/* Footer */}
        <div className="flex items-center justify-between px-5 py-3 border-t border-subtle">
          <p className="text-2xs text-tertiary">
            {data ? `${filtered.length} of ${data.mcps.length} MCPs` : ''}
          </p>
          <Button onClick={onClose}>
            Close
          </Button>
        </div>
    </Dialog>
  )
}

// ---------------------------------------------------------------------------
// Card
// ---------------------------------------------------------------------------

/** One MCP: the shared card with this catalog's own enable (the MCP added to
 *  the agent's list when the agent may see it already) and its own two
 *  lines for the admin, a source that moved and a version not pinned. */
function McpCard({ mcp, agentSlug, agentName, job }: { mcp: CommunityMcpEntry; agentSlug?: string; agentName?: string; job?: CatalogInstallJob }) {
  const install = useInstallCommunityMcp()
  // The agent's MCP list, shared with the agent's MCPs tab: an MCP in it and
  // not on yet is one a manager turns on with no admin.
  const agentMcps = useAgentMcps(agentSlug || '')
  const setAgentMcps = useSetAgentMcps()
  const visibleEntry = agentSlug ? agentMcps.data?.mcps.find(m => m.name === mcp.name) : undefined
  const canEnable = !!visibleEntry && !visibleEntry.enabled
  // The card shows a failure: the call goes back to it.
  const enable = () => {
    if (!agentSlug || !agentMcps.data) return Promise.resolve()
    const next = agentMcps.data.mcps.filter(m => m.enabled || m.name === mcp.name).map(m => m.name)
    if (!next.includes(mcp.name)) next.push(mcp.name)
    return setAgentMcps.mutateAsync({ agent: agentSlug, mcps: next }).then(() => {})
  }
  const installing = install.isPending || jobRunning(job)
  const adminNotes = !agentSlug && !installing && (mcp.source_changed || mcp.catalog_unpinned)
  return (
    <ToolEntryCard
      kind="tool"
      entry={mcp}
      agentSlug={agentSlug}
      agentName={agentName}
      job={job}
      install={install}
      enable={{ can: canEnable, run: enable, pending: setAgentMcps.isPending, waiting: agentMcps.isLoading }}
      testId={`mcp-card-${mcp.name}`}
      notes={adminNotes && (
        <>
          {mcp.source_changed && (
            <p className="text-2xs text-status-warning-fg" data-testid="mcp-source-changed">Its source moved. Change it on the MCP Servers page.</p>
          )}
          {mcp.catalog_unpinned && (
            <p className="text-2xs text-status-warning-fg" data-testid="mcp-unpinned">No update until the community list names an exact version.</p>
          )}
        </>
      )}
    />
  )
}
