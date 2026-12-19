import { useState } from 'react'
import { type AgentCommunityApps, useAdminCommunityApps } from '../../api/communityAgents'
import CommunityAgentsBrowser from '../../components/CommunityAgentsBrowser'
import { errorText } from '../../lib/http/apiJson'
import CommunityAppList from '../../components/apps/CommunityAppList'
import Button from '../../components/ui/Button'
import { Input } from '../../components/ui/Field'
import { BADGE_BASE, BADGE_TONE, CARD, PAGE_TITLE } from '../../components/ui/classes'

// ---------------------------------------------------------------------------
// Admin → Community Apps: every agent with the apps it has from the
// community catalog, in the MCP Servers page's look. Each agent is a row
// that opens to its apps (`CommunityAppList`: the icon, the name and badge,
// the version, Update and Remove with their confirms). "Add an app" on the
// row opens the store's Apps view with that agent chosen.
// ---------------------------------------------------------------------------

const appsCount = (n: number) => (n === 1 ? '1 app' : `${n} apps`)
const updatesCount = (n: number) => (n === 1 ? '1 update' : `${n} updates`)

/** The apps an admin may update now. */
const updatable = (a: AgentCommunityApps) => a.apps.filter(x => x.update_available && x.can_update).length

export default function CommunityAppsPage() {
  const { data, isLoading, error } = useAdminCommunityApps()
  const [query, setQuery] = useState('')
  const [adding, setAdding] = useState<string | null>(null)

  if (isLoading) return <div className="text-sm text-tertiary">Loading the community apps...</div>
  if (!data) return <div className="text-sm text-status-danger-fg" data-testid="community-apps-unread">{errorText(error) || 'Could not load the community apps. Try again in a minute.'}</div>

  const q = query.trim().toLowerCase()
  const agents = data.agents.filter(a =>
    !q ||
    a.agent_name.toLowerCase().includes(q) ||
    a.agent_slug.toLowerCase().includes(q) ||
    a.apps.some(x => x.title.toLowerCase().includes(q)),
  )
  const total = data.agents.reduce((n, a) => n + a.apps.length, 0)
  const updates = data.agents.reduce((n, a) => n + updatable(a), 0)

  return (
    <div>
      <div className="flex flex-wrap items-center gap-2 sm:gap-3 mb-4">
        <h1 className={PAGE_TITLE}>Community Apps</h1>
        <span className={`${BADGE_BASE} ${BADGE_TONE.neutral}`}>{appsCount(total)}</span>
        <div className="flex-1 min-w-0" />
        {updates > 0 && (
          <span className={`${BADGE_BASE} ${BADGE_TONE.info}`}>{updatesCount(updates)}</span>
        )}
      </div>

      {/* Search */}
      <div className="mb-4 max-w-md">
        <div className="relative">
          <svg className="w-4 h-4 absolute left-2.5 top-1/2 -translate-y-1/2 text-tertiary pointer-events-none" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M21 21l-4.35-4.35M11 19a8 8 0 100-16 8 8 0 000 16z" />
          </svg>
          <Input
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search agents and apps…"
            className="pl-8 pr-8"
          />
          {query && (
            <button
              onClick={() => setQuery('')}
              aria-label="Clear search"
              className="absolute right-2 top-1/2 -translate-y-1/2 w-5 h-5 flex items-center justify-center rounded-control text-tertiary hover:text-primary hover:bg-surface-hover"
            >
              ×
            </button>
          )}
        </div>
      </div>

      <p className="text-xs text-tertiary mb-4">
        The apps each agent has from the community catalog. A template's apps
        update with their template.
      </p>

      {agents.length === 0 && (
        <p className="text-sm text-tertiary py-4">
          {q ? `No agent or app matches "${query}".` : 'No agents yet.'}
        </p>
      )}

      <div className="space-y-2">
        {agents.map(a => (
          <AgentRow key={a.agent_slug} agent={a} onAdd={() => setAdding(a.agent_slug)} />
        ))}
      </div>

      {adding && (
        <CommunityAgentsBrowser open onClose={() => setAdding(null)} section="apps" agent={adding} />
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// One agent: its name, how many apps and updates, Add an app, and its apps
// once opened.
// ---------------------------------------------------------------------------

function AgentRow({ agent, onAdd }: { agent: AgentCommunityApps; onAdd: () => void }) {
  const [expanded, setExpanded] = useState(false)
  const updates = updatable(agent)
  return (
    <div className={`${CARD} overflow-hidden`} data-testid={`community-agent-${agent.agent_slug}`}>
      {/* Header row */}
      <div
        role="button"
        tabIndex={0}
        aria-expanded={expanded}
        className="flex items-center gap-3 px-4 py-3 cursor-pointer hover:bg-surface-hover transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-focus-ring"
        onClick={() => setExpanded(!expanded)}
        onKeyDown={(e) => {
          if (e.target !== e.currentTarget) return
          if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setExpanded(!expanded) }
        }}
      >
        <span className="w-8 h-8 text-sm rounded-control bg-surface-muted text-secondary flex items-center justify-center shrink-0 font-semibold" aria-hidden="true">
          {agent.agent_name.charAt(0).toUpperCase()}
        </span>

        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="font-medium text-sm text-primary">{agent.agent_name}</span>
            <span className={`${BADGE_BASE} ${BADGE_TONE.neutral}`}>{appsCount(agent.apps.length)}</span>
            {updates > 0 && (
              <span className={`${BADGE_BASE} ${BADGE_TONE.info}`}>{updatesCount(updates)}</span>
            )}
          </div>
        </div>

        {/* Its click stays here, or the row would fold. */}
        <span className="inline-flex shrink-0" onClick={(e) => e.stopPropagation()}>
          <Button size="xs" onClick={onAdd} data-testid={`community-agent-add-${agent.agent_slug}`}>
            Add an app
          </Button>
        </span>

        {/* Expand chevron */}
        <svg className={`w-4 h-4 text-tertiary transition-transform shrink-0 ${expanded ? 'rotate-180' : ''}`} fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
        </svg>
      </div>

      {/* Its apps */}
      {expanded && (
        <div className="px-4 pb-4 pt-3 border-t border-subtle">
          {agent.apps.length === 0 ? (
            <p className="text-sm text-tertiary" data-testid="community-agent-none">This agent has no app from the community yet.</p>
          ) : (
            <CommunityAppList agent={agent.agent_slug} agentName={agent.agent_name} apps={agent.apps} />
          )}
        </div>
      )}
    </div>
  )
}
