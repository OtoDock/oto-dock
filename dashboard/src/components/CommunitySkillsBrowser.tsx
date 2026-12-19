/**
 * Browse Community Skills drawer.
 *
 * Sibling of CommunityMcpsBrowser over the community-skills catalog
 * (standalone SKILL.md packages), on the catalogs' one card
 * (`ToolEntryCard`), in groups by the word the catalog writes on each
 * package (`group`), as the store's departments group agents. Admin cards
 * install through the one install dialog with install-progress polling
 * (skill installs share the MCP catalog job registry); on an agent's page an
 * installed package is turned on directly (the agent-skills PATCH, which
 * assigns the package), or asked for through the shared MCP request queue
 * (`kind: 'skill'`).
 *
 * One deliberate difference from the MCP catalog: an unreachable, uncached
 * skills registry degrades to an EMPTY catalog with `catalog_unreachable`
 * set — rendered here as a banner, never an error page. A list OtoDock
 * refused carries its sentence in `catalog_refused`, shown where the MCP
 * catalog shows its refusal.
 */

import { useMemo, useState } from 'react'
import {
  useCommunitySkills,
  useInstallCommunitySkill,
  type CatalogInstallJob,
  type CommunitySkillEntry,
} from '../api/community'
import { useAgentSkills, useSetAgentSkill } from '../api/mcps'
import { errorText } from '../lib/http/apiJson'
import { serverSentence } from '../lib/http/serverSentence'
import CatalogGroups from './catalog/CatalogGroups'
import ToolEntryCard from './catalog/ToolEntryCard'
import { TOOL_FILTER, toolEntryShown, useToolInstallJobs } from './catalog/toolEntry'
import Dialog from './ui/Dialog'
import Button from './ui/Button'
import { Input, Select } from './ui/Field'
import { DIALOG_PANEL } from './ui/classes'

interface Props {
  open: boolean
  onClose: () => void
  /** The agent's name as people know it, for the dialog's "For <agent>." */
  agentName?: string
  /** When set, each card says how the package stands for this agent. Otherwise admin/global. */
  agentSlug?: string
}

export default function CommunitySkillsBrowser({ open, onClose, agentSlug, agentName }: Props) {
  const { data, isLoading, isError, error } = useCommunitySkills(open, agentSlug)
  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState<string>(TOOL_FILTER.ALL)
  // The admin's installs, polled while the store is open: skill packages
  // ride the MCP catalog's job registry (jobs by name, names unique across
  // both catalogs).
  const installJobs = useToolInstallJobs(open && !agentSlug, 'community-skills')

  const filtered = useMemo(
    () => (data?.skills ?? []).filter(pkg => toolEntryShown(pkg, search, statusFilter, agentSlug)),
    [data, search, statusFilter, agentSlug],
  )

  // The MCP catalog's refusal box: a list that could not be read, or one
  // OtoDock refused (the skills answer carries that one's sentence).
  const unread = isError ? errorText(error) : data?.catalog_refused ? serverSentence(data.catalog_refused) : ''

  if (!open) return null

  return (
    <Dialog
      onClose={onClose}
      placement="top"
      aria-label="Browse Community Skills"
      panelClassName={`${DIALOG_PANEL} max-w-6xl max-h-[calc(100vh-4rem)] flex flex-col overflow-hidden`}
    >
        {/* Header */}
        <div className="flex items-center justify-between gap-3 px-5 py-4 border-b border-subtle">
          <div>
            <h3 className="text-base font-semibold text-primary">Browse Community Skills</h3>
            <p className="text-xs text-tertiary mt-0.5">
              {agentSlug
                ? `Showing skill packages available for ${agentName || agentSlug}.`
                : 'Skill packages you can install, from the OtoDock community.'}
              {data?.fetched_from && !data?.catalog_unreachable && (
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
          {unread && (
            <div className="rounded-card border border-status-danger-border bg-status-danger-bg p-3 text-sm text-status-danger-fg" data-testid="catalog-unread">
              {unread}
            </div>
          )}
          {data?.catalog_unreachable && !data.catalog_refused && (
            <div className="mb-3 rounded-card border border-status-warning-border bg-status-warning-bg p-3 text-sm text-status-warning-fg">
              Could not reach the community skills list. Check the network or try again later.
            </div>
          )}
          {data && !data.catalog_unreachable && filtered.length === 0 && (
            <div className="text-sm text-tertiary">No skill packages match the current filters.</div>
          )}

          <CatalogGroups
            items={filtered}
            groupOf={pkg => pkg.group}
            keyOf={pkg => pkg.name}
            testId="skill-group"
            render={pkg => <SkillCard pkg={pkg} agentSlug={agentSlug} agentName={agentName} job={installJobs.get(pkg.name)} />}
          />
        </div>

        {/* Footer */}
        <div className="flex items-center justify-between px-5 py-3 border-t border-subtle">
          <p className="text-2xs text-tertiary">
            {data ? `${filtered.length} of ${data.skills.length} skill packages` : ''}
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

/** One package: the shared card with this catalog's own enable (each of the
 *  package's skills turned on, the first of which assigns the package) and
 *  its own state of a package the agent uses whose files are gone. */
function SkillCard({ pkg, agentSlug, agentName, job }: { pkg: CommunitySkillEntry; agentSlug?: string; agentName?: string; job?: CatalogInstallJob }) {
  const install = useInstallCommunitySkill()
  const enabledHere = !!agentSlug && pkg.enabled_for_agents.includes(agentSlug)
  // Enablement rows live in the database and can outlive the package files
  // (a container recreated before the skills volume existed, a folder
  // deleted by hand). "Enabled but not installed" offers a reinstall, never
  // a dead card: the install links the surviving rows again.
  const filesMissing = enabledHere && !pkg.installed
  // The package's skills in the agent's list (a visible package lists even
  // unassigned): installed, visible and not on, a manager turns it on.
  const agentSkills = useAgentSkills(agentSlug || '')
  const setSkill = useSetAgentSkill()
  const [enabling, setEnabling] = useState(false)
  const pkgSkills = agentSlug ? (agentSkills.data ?? []).filter(s => s.mcp_name === pkg.name) : []
  const canEnable = pkg.installed && pkgSkills.length > 0 && !enabledHere
  // One skill after another; the card shows a failure, so the calls go back to it.
  const enable = () => {
    if (!agentSlug || pkgSkills.length === 0) return Promise.resolve()
    setEnabling(true)
    return pkgSkills.reduce<Promise<unknown>>(
      (done, s) => done.then(() => setSkill.mutateAsync({ agent: agentSlug, skillId: s.id, enabled: true, exclude_from: s.exclude_from })),
      Promise.resolve(),
    ).then(() => {}).finally(() => setEnabling(false))
  }
  return (
    <ToolEntryCard
      kind="skill"
      entry={pkg}
      agentSlug={agentSlug}
      agentName={agentName}
      job={job}
      install={install}
      enable={{ can: canEnable, run: enable, pending: enabling, waiting: agentSkills.isLoading }}
      filesMissing={filesMissing}
      testId={`skill-card-${pkg.name}`}
    />
  )
}
