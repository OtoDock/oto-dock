/**
 * Browse Community Agents — centered modal + card grid.
 *
 * Mirrors `CommunityMcpsBrowser.tsx` layout (centered modal, not a side
 * drawer) so it renders well on phones and small screens. One list: the
 * departments first, then the agents, then the apps in groups by their
 * category, with a filter on top (All, Departments, Agents, Apps). Each
 * card is the catalogs' one card (`CatalogCard`), contracted until "Show
 * details" opens it whole with its folded lines (the tools by name, the
 * apps and checks). A member agent says which department it belongs to and
 * opens it; a department's Show details opens each agent of its team in
 * place. "Install" opens `AgentInstallModal` or `DepartmentInstallModal`,
 * which show the same panel. An app's Install opens
 * `CatalogAppInstallModal`, on the agent the store was opened for (an
 * agent's Apps panel, Agent Settings' Apps, the admin's Community Apps). A
 * person who manages an agent but creates none sees the apps alone.
 */

import { useMemo, useState, type ReactNode } from 'react'

import {
  CommunityAgentRegistryEntry,
  type CommunityAppEntry,
  type CommunityDepartmentSet,
  communityAppIcon,
  useCommunityAgents,
  useCommunityApps,
  useCommunitySets,
} from '../api/communityAgents'
import { useAuth } from '../contexts/AuthContext'
import { errorText } from '../lib/http/apiJson'
import { ROLE, isCreatorOrAbove } from '../lib/permissions'
import { safeHref } from '../lib/safeUrl'
import { memberOfLine } from '../lib/status/departmentSet'
import { DEPRECATED_FACT } from '../lib/status/catalogFacts'
import { appsCountLine, namesInProse, type TemplateApp } from '../lib/status/templateApps'
import AgentInstallModal from './AgentInstallModal'
import AgentUpdateModal from './AgentUpdateModal'
import CatalogAppInstallModal from './apps/CatalogAppInstallModal'
import CatalogCard from './catalog/CatalogCard'
import CatalogGroups from './catalog/CatalogGroups'
import DepartmentInstallModal from './departments/DepartmentInstallModal'
import RequiredTools from './RequiredTools'
import TemplateApps from './common/TemplateApps'
import CatalogPanel from './catalog/CatalogPanel'
import Dialog from './ui/Dialog'
import Button from './ui/Button'
import { Input, Select } from './ui/Field'
import { BUTTON_BASE, BUTTON_SIZE, DIALOG_PANEL, SEGMENT } from './ui/classes'

interface Props {
  open: boolean
  onClose: () => void
  /** `sets`: open on the departments (the Departments tab's link). `apps`:
   * open on the apps (an agent's Apps panel, Agent Settings' Apps, the
   * admin's Community Apps). */
  section?: 'agents' | 'sets' | 'apps'
  /** The agent the app install dialog starts on. */
  agent?: string
}

type View = 'all' | 'departments' | 'agents' | 'apps'

/** The list's filter, the first the default. */
const VIEWS: [View, string][] = [['all', 'All'], ['departments', 'Departments'], ['agents', 'Agents'], ['apps', 'Apps']]

/** The view a section opens on. */
const SECTION_VIEW: Record<NonNullable<Props['section']>, View> = { agents: VIEWS[0][0], sets: 'departments', apps: 'apps' }

/** The catalog's apps of a template, as the apps line reads them. */
function storeApps(entry: CommunityAgentRegistryEntry | undefined): TemplateApp[] {
  return (entry?.apps ?? []).map(a => ({
    slug: a.slug, title: a.title, visibility: a.visibility, description: a.description, adds_server: a.has_server,
    picture: a.picture_url
      ? `/v1/community/agents/${encodeURIComponent(entry!.slug)}/pictures/${encodeURIComponent(a.slug)}.png`
      : undefined,
  }))
}

/** The two folded lines of one template, as the store has them: the tools
 *  by name, the apps and checks. */
function storeLines(entry: CommunityAgentRegistryEntry | undefined): ReactNode {
  if (!entry) return null
  return (
    <>
      <RequiredTools names={entry.required_mcps} />
      <TemplateApps store apps={storeApps(entry)} checks={entry.checks ?? []} />
    </>
  )
}

export default function CommunityAgentsBrowser({ open, onClose, section = 'agents', agent: forAgent }: Props) {
  const { user } = useAuth()
  // The templates are a creator's; the apps a creator's too, and those of
  // anyone who manages an agent (the proxy's community_apps readers).
  const readsTemplates = isCreatorOrAbove(user)
  const readsApps = readsTemplates || Object.values(user?.agent_roles ?? {}).includes(ROLE.MANAGER)
  const { data, isLoading, isError, error } = useCommunityAgents(open && readsTemplates)
  const sets = useCommunitySets(open && readsTemplates)
  const apps = useCommunityApps(open && readsApps)
  const [search, setSearch] = useState('')
  const [categoryFilter, setCategoryFilter] = useState<string>('all')
  const [statusFilter, setStatusFilter] = useState<string>('all')
  const [chosenView, setView] = useState<View>(SECTION_VIEW[section])
  const view: View = readsTemplates ? chosenView : 'apps'
  const views = readsTemplates ? VIEWS : VIEWS.filter(([v]) => v === 'apps')
  const [expandedSet, setExpandedSet] = useState<string | null>(null)
  const [selectedTemplate, setSelectedTemplate] = useState<CommunityAgentRegistryEntry | null>(null)
  const [selectedSet, setSelectedSet] = useState<CommunityDepartmentSet | null>(null)
  const [selectedApp, setSelectedApp] = useState<CommunityAppEntry | null>(null)
  const [updateSlug, setUpdateSlug] = useState<string | null>(null)
  const onlyInstalled = statusFilter === 'installed'
  const onlyNew = statusFilter === 'not_installed'
  const setsOf = useMemo(() => {
    const out: Record<string, CommunityDepartmentSet[]> = {}
    for (const s of sets.data?.departments ?? []) {
      for (const m of s.members) (out[m.template] ??= []).push(s)
    }
    return out
  }, [sets.data])
  const templatesBySlug = useMemo(
    () => Object.fromEntries((data?.agents ?? []).map((a) => [a.slug, a])), [data])
  const setList = useMemo(() => {
    const q = search.trim().toLowerCase()
    return (sets.data?.departments ?? []).filter((s) => {
      if (onlyInstalled && s.installed.length === 0) return false
      if (onlyNew && s.installed.length > 0) return false
      if (!q) return true
      const hay = `${s.slug} ${s.name} ${s.description} ${s.tags.join(' ')} ${s.members.map((m) => m.display_name).join(' ')}`.toLowerCase()
      return hay.includes(q)
    })
  }, [sets.data, search, onlyInstalled, onlyNew])

  const filtered = useMemo(() => {
    const agents = data?.agents ?? []
    const q = search.trim().toLowerCase()
    return agents.filter(a => {
      if (categoryFilter !== 'all' && a.category !== categoryFilter) return false
      if (onlyInstalled && (a.installed_as ?? []).length === 0) return false
      if (onlyNew && (a.installed_as ?? []).length > 0) return false
      if (q) {
        const hay = `${a.slug} ${a.display_name} ${a.description} ${a.tags.join(' ')} ${a.author}`.toLowerCase()
        if (!hay.includes(q)) return false
      }
      return true
    })
  }, [data, search, categoryFilter, onlyInstalled, onlyNew])

  const appList = useMemo(() => {
    const q = search.trim().toLowerCase()
    return (apps.data?.apps ?? []).filter(a => {
      if (categoryFilter !== 'all' && a.category !== categoryFilter) return false
      if (onlyInstalled && a.installed.length === 0) return false
      if (onlyNew && a.installed.length > 0) return false
      if (!q) return true
      const hay = `${a.slug} ${a.title} ${a.summary ?? ''} ${a.description} ${(a.tags ?? []).join(' ')} ${a.author ?? ''}`.toLowerCase()
      return hay.includes(q)
    })
  }, [apps.data, search, categoryFilter, onlyInstalled, onlyNew])

  const categories = useMemo(() => {
    const seen = new Set<string>()
    ;(data?.agents ?? []).forEach(a => seen.add(a.category))
    ;(apps.data?.apps ?? []).forEach(a => { if (a.category) seen.add(a.category) })
    return Array.from(seen).sort()
  }, [data, apps.data])

  if (!open) return null

  const showSets = (view === 'all' || view === 'departments') && setList.length > 0
  const showAgents = view === 'all' || view === 'agents'
  const showApps = readsApps && (view === 'all' || view === 'apps')
  // A person who sees the apps alone browses apps.
  const heading = readsTemplates ? 'Browse Community Agents' : 'Browse Community Apps'
  const counts = [
    view !== 'apps' && data ? `${filtered.length} of ${data.agents.length} agents` : '',
    showApps && apps.data ? `${appList.length} of ${apps.data.apps.length} apps` : '',
  ].filter(Boolean).join(', ')
  // A member agent's link: the department's card, opened and in view.
  const openDepartment = (s: CommunityDepartmentSet) => {
    if (view === 'agents') setView('all')
    setExpandedSet(s.slug)
    setTimeout(() => document.querySelector(`[data-testid="set-card-${s.slug}"]`)?.scrollIntoView?.({ block: 'start' }), 0)
  }
  const installDepartmentOf = (template: CommunityAgentRegistryEntry | null) => {
    const s = template ? setsOf[template.slug]?.[0] : undefined
    return s ? { name: s.name, onInstall: () => { setSelectedTemplate(null); setSelectedSet(s) } } : null
  }

  return (
    <>
      <Dialog
        onClose={onClose}
        placement="top"
        aria-label={heading}
        panelClassName={`${DIALOG_PANEL} max-w-6xl max-h-[calc(100vh-4rem)] flex flex-col overflow-hidden`}
      >
          {/* Header */}
          <div className="flex items-center justify-between px-5 py-4 border-b border-subtle">
            <div>
              <h3 className="text-base font-semibold text-primary">{heading}</h3>
              <p className="text-xs text-tertiary mt-0.5">
                {readsTemplates ? 'Ready-made agents and departments to install.' : 'Ready-made apps for the agents you manage.'}
                {data?.updated_at && (
                  <> Updated {new Date(data.updated_at).toLocaleString()}.</>
                )}
              </p>
            </div>
            <button
              onClick={onClose}
              className="text-tertiary hover:text-primary text-lg leading-none"
            >
              &times;
            </button>
          </div>

          {/* Filters — the view on its own line, then search and the two
              dropdowns: mobile wraps them, desktop keeps one row. */}
          <div className="flex flex-wrap items-center gap-2 px-5 py-3 border-b border-subtle">
            {views.length > 1 && (
              <div className="flex gap-1 w-full" role="group" aria-label="Show" data-testid="store-view">
                {views.map(([v, label]) => (
                  <button
                    key={v}
                    type="button"
                    aria-pressed={view === v}
                    onClick={() => setView(v)}
                    className={`${BUTTON_BASE} ${BUTTON_SIZE.xs} ${view === v ? SEGMENT.on : SEGMENT.off}`}
                  >
                    {label}
                  </button>
                ))}
              </div>
            )}
            <Input
              type="text"
              value={search}
              onChange={e => setSearch(e.target.value)}
              placeholder="Search by name, description, tag, author..."
              className="sm:flex-1 sm:min-w-[200px]"
            />
            <div className="flex gap-2 w-full sm:w-auto">
              <Select
                value={categoryFilter}
                onChange={e => setCategoryFilter(e.target.value)}
                className="flex-1 sm:flex-none sm:w-auto"
              >
                <option value="all">All categories</option>
                {categories.map(c => (
                  <option key={c} value={c}>{c}</option>
                ))}
              </Select>
              <Select
                value={statusFilter}
                onChange={e => setStatusFilter(e.target.value)}
                className="flex-1 sm:flex-none sm:w-auto"
              >
                <option value="all">All statuses</option>
                <option value="installed">Installed</option>
                <option value="not_installed">Not installed</option>
              </Select>
            </div>
          </div>

          {/* Body */}
          <div className="flex-1 overflow-y-auto px-5 py-4 bg-surface-page">
            {isLoading && view !== 'apps' && (
              <div className="text-sm text-tertiary">Loading the community list...</div>
            )}
            {isError && view !== 'apps' && (
              <div className="rounded-card border border-status-danger-border bg-status-danger-bg p-3 text-sm text-status-danger-fg" data-testid="catalog-unread">
                {errorText(error)}
              </div>
            )}

            {showSets && (
              <section className="mb-5" data-testid="community-sets" aria-labelledby="community-sets-heading">
                <h4 id="community-sets-heading" className="text-sm font-semibold text-primary">Departments</h4>
                <p className="text-xs text-tertiary mt-0.5 mb-2">
                  A department is several agents installed together as one team.
                </p>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3 items-start">
                  {setList.map(s => (
                    <SetCard
                      key={s.slug}
                      set={s}
                      templates={templatesBySlug}
                      expanded={expandedSet === s.slug}
                      onToggle={() => setExpandedSet(e => (e === s.slug ? null : s.slug))}
                      onInstall={() => setSelectedSet(s)}
                      onInstallAgent={(t) => setSelectedTemplate(t)}
                    />
                  ))}
                </div>
              </section>
            )}

            {showAgents && (
              <section aria-labelledby="community-agents-heading">
                {showSets && <h4 id="community-agents-heading" className="text-sm font-semibold text-primary mb-2">Agents</h4>}
                {data && filtered.length === 0 && (
                  <div className="text-sm text-tertiary">No agents match the current filters.</div>
                )}
                {/* items-start: an expanded card grows on its own — its row-mates
                    keep their natural height instead of stretching to match. */}
                <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3 items-start">
                  {filtered.map(agent => (
                    <AgentCard
                      key={agent.slug}
                      agent={agent}
                      memberOf={setsOf[agent.slug]?.[0]}
                      onOpenDepartment={openDepartment}
                      onInstall={() => setSelectedTemplate(agent)}
                      onInstallDepartment={(s) => setSelectedSet(s)}
                      onUpdate={slug => setUpdateSlug(slug)}
                    />
                  ))}
                </div>
              </section>
            )}

            {showApps && (
              <section
                className={view === 'all' ? 'mt-5' : ''}
                data-testid="community-apps"
                {...(view === 'all' ? { 'aria-labelledby': 'community-apps-heading' } : { 'aria-label': 'Apps' })}
              >
                {view === 'all' && <h4 id="community-apps-heading" className="text-sm font-semibold text-primary">Apps</h4>}
                <p className="text-xs text-tertiary mt-0.5 mb-2">Add an app to an agent you manage.</p>
                {apps.isLoading && <div className="text-sm text-tertiary">Loading the apps...</div>}
                {apps.isError && (
                  <div className="rounded-card border border-status-danger-border bg-status-danger-bg p-3 text-sm text-status-danger-fg" data-testid="apps-unread">
                    {errorText(apps.error)}
                  </div>
                )}
                {apps.data && appList.length === 0 && (
                  <div className="text-sm text-tertiary">No apps match the current filters.</div>
                )}
                <CatalogGroups
                  items={appList}
                  groupOf={a => a.category}
                  keyOf={a => a.slug}
                  testId="app-group"
                  render={a => <AppCard app={a} onInstall={() => setSelectedApp(a)} />}
                />
              </section>
            )}
          </div>

          {/* Footer */}
          <div className="flex items-center justify-between px-5 py-3 border-t border-subtle">
            <p className="text-2xs text-tertiary">
              {counts}
              {data?.fetched_from && (
                <>
                  {' · '}<a
                    className="underline"
                    href="https://github.com/OtoDock/community-agents"
                    target="_blank" rel="noreferrer"
                  >
                    community list on GitHub
                  </a>
                </>
              )}
            </p>
            <Button onClick={onClose}>
              Close
            </Button>
          </div>
      </Dialog>

      <AgentInstallModal
        open={!!selectedTemplate}
        mode="install"
        template={selectedTemplate}
        memberOf={installDepartmentOf(selectedTemplate)}
        onClose={() => setSelectedTemplate(null)}
      />
      {updateSlug && (
        <AgentUpdateModal open agentSlug={updateSlug} onClose={() => setUpdateSlug(null)} />
      )}
      <DepartmentInstallModal
        open={!!selectedSet}
        set={selectedSet}
        templates={templatesBySlug}
        onClose={() => setSelectedSet(null)}
      />
      {selectedApp && (
        <CatalogAppInstallModal app={selectedApp} agent={forAgent} onClose={() => setSelectedApp(null)} />
      )}
    </>
  )
}


// ---------------------------------------------------------------------------
// A department's card
// ---------------------------------------------------------------------------

function SetCard({ set, templates, expanded, onToggle, onInstall, onInstallAgent }: {
  set: CommunityDepartmentSet
  templates: Record<string, CommunityAgentRegistryEntry>
  expanded: boolean
  onToggle: () => void
  onInstall: () => void
  onInstallAgent: (template: CommunityAgentRegistryEntry) => void
}) {
  const [member, setMember] = useState<string | null>(null)
  // An OtoDock too old for the set: the card's own rule takes its Install away.
  const blocked = set.problems.length > 0 || set.missing_members.length > 0
  const entries = set.members.map(m => templates[m.template]).filter((e): e is CommunityAgentRegistryEntry => Boolean(e))
  const tools = [...new Map(entries.flatMap(e => e.required_mcps).map(t => [t.name, t])).values()]
  const groups = set.members.map(m => ({
    key: m.template, title: m.display_name, apps: storeApps(templates[m.template]), checks: templates[m.template]?.checks ?? [],
  }))
  const opened = expanded && member ? templates[member] : undefined
  return (
    <CatalogCard
      testId={`set-card-${set.slug}`}
      expanded={expanded}
      onToggle={() => { setMember(null); onToggle() }}
      replace={opened && (
        <div className="flex flex-col gap-3" data-testid={`set-member-panel-${opened.slug}`}>
          <button type="button" className="self-start text-xs text-secondary underline" onClick={() => setMember(null)}>
            Back to {set.name}
          </button>
          <CatalogPanel
            kind="agent"
            variant="full"
            name={opened.display_name}
            color={opened.color}
            version={opened.version}
            author={opened.author}
            summary={opened.summary}
            description={opened.description}
            features={opened.highlights ?? []}
            facts={opened.deprecated ? [DEPRECATED_FACT] : []}
            memberOf={<p className="text-xs text-secondary">{memberOfLine(set.name)}</p>}
            folded={storeLines(opened)}
          />
          <Button size="xs" className="self-start" onClick={() => onInstallAgent(opened)}>Install only this agent</Button>
        </div>
      )}
      panel={{
        kind: 'department',
        name: set.name,
        color: set.color || set.members[0]?.color,
        version: set.version,
        author: set.author,
        agents: set.members.length,
        summary: set.summary,
        description: set.description,
        features: set.highlights ?? [],
        facts: set.deprecated ? [DEPRECATED_FACT] : [],
        team: {
          members: set.members, levels: set.levels, colors: templates,
          onOpen: expanded ? (t) => setMember(t) : undefined,
        },
        folded: (
          <>
            <RequiredTools names={tools} />
            <TemplateApps store apps={groups.flatMap(g => g.apps)} checks={groups.flatMap(g => g.checks)} groups={groups} />
          </>
        ),
      }}
      tooOld={set.platform_compat_ok === false ? { minVersion: set.platform_min_version } : null}
      lines={(
        <>
          {set.installed.length > 0 && (
            <div className="text-2xs text-status-success-fg truncate">✓ Installed as: {set.installed.map(d => d.name).join(', ')}</div>
          )}
          {blocked && (
            <div className="text-2xs text-status-danger-fg">
              {set.problems.length > 0 ? 'This department has errors in the catalog.' : 'An agent of this department is not in the catalog.'}
            </div>
          )}
        </>
      )}
      install={(
        <Button variant="primary" size="xs" className="flex-1" onClick={onInstall} disabled={blocked}>
          Install the department
        </Button>
      )}
    />
  )
}

// ---------------------------------------------------------------------------
// An agent's card
// ---------------------------------------------------------------------------

function AgentCard({
  agent,
  memberOf,
  onOpenDepartment,
  onInstall,
  onInstallDepartment,
  onUpdate,
}: {
  agent: CommunityAgentRegistryEntry
  memberOf?: CommunityDepartmentSet
  onOpenDepartment: (s: CommunityDepartmentSet) => void
  onInstall: () => void
  onInstallDepartment: (s: CommunityDepartmentSet) => void
  onUpdate: (agentSlug: string) => void
}) {
  const installedAs = agent.installed_as ?? []
  const installed = installedAs.length > 0
  const updatable = (agent.installed ?? []).filter(i => i.update_available)
  const [expanded, setExpanded] = useState(false)
  const author = safeHref(agent.author_url) ? (
    <a href={safeHref(agent.author_url)} target="_blank" rel="noreferrer" className="hover:underline" title="Template author">
      {agent.author}
    </a>
  ) : agent.author

  const memberLine = memberOf && (expanded ? (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs" data-testid={`sets-of-${agent.slug}`}>
      <span className="text-secondary">{memberOfLine(memberOf.name)}</span>
      <Button size="xs" onClick={() => onInstallDepartment(memberOf)}>Install the whole department</Button>
    </div>
  ) : (
    <button type="button" onClick={() => onOpenDepartment(memberOf)} data-testid={`sets-of-${agent.slug}`}
            className="self-start text-2xs text-secondary underline decoration-dotted underline-offset-2">
      {memberOfLine(memberOf.name)}
    </button>
  ))

  return (
    <CatalogCard
      testId={`agent-card-${agent.slug}`}
      expanded={expanded}
      onToggle={() => setExpanded(e => !e)}
      panel={{
        kind: 'agent',
        name: agent.display_name,
        color: agent.color,
        version: agent.version,
        author,
        summary: agent.summary,
        description: agent.description,
        features: agent.highlights ?? [],
        facts: agent.deprecated ? [DEPRECATED_FACT] : [],
        memberOf: memberLine,
        folded: storeLines(agent),
      }}
      tooOld={agent.platform_compat_ok === false ? { minVersion: agent.platform_min_version } : null}
      needsTestId={`needs-version-${agent.slug}`}
      lines={(
        <>
          {/* Tags, when no highlights say what it does */}
          {!expanded && agent.tags.length > 0 && !(agent.highlights?.length) && (
            <div className="flex flex-wrap gap-1">
              {agent.tags.slice(0, 6).map(tag => (
                <span
                  key={tag}
                  className="px-1.5 py-0.5 rounded-sm text-3xs bg-surface-muted text-secondary"
                >
                  {tag}
                </span>
              ))}
            </div>
          )}

          {/* What it comes with; the tools, apps and checks have their own lines once opened */}
          <div className="text-2xs text-secondary flex flex-wrap items-center gap-x-3 gap-y-1">
            {!expanded && (
              <span>
                <span className="font-medium text-primary">{agent.required_mcps.length}</span>{' '}
                tool{agent.required_mcps.length !== 1 ? 's' : ''}
              </span>
            )}
            {agent.has_setup && <span>· a setup guide</span>}
            {agent.has_tasks && <span>· scheduled tasks</span>}
            {agent.has_triggers && <span>· triggers</span>}
            {agent.has_notifications && <span>· reminders</span>}
            {!expanded && agent.has_apps && <span>· shared apps</span>}
            {!expanded && agent.has_user_apps && <span>· an app for each member</span>}
            {!expanded && agent.has_checks && <span>· checks of its work</span>}
            {agent.has_context && <span>· notes it always reads</span>}
          </div>

          {/* A closed card names its apps in one line; each app's line and picture are under Show details */}
          {!expanded && (agent.apps?.length ?? 0) > 0 && (
            <p className="text-xs font-medium text-primary" data-testid={`apps-of-${agent.slug}`}>
              {appsCountLine(storeApps(agent))}
            </p>
          )}
          {expanded && agent.category && (
            <div className="text-3xs text-tertiary">Category: {agent.category}</div>
          )}

          {installed && (
            <div className="text-2xs text-status-success-fg truncate">
              ✓ Installed as: {installedAs.join(', ')}
            </div>
          )}
          {updatable.map(i => (
            <div key={i.agent_slug} className="flex items-center justify-between gap-2 text-2xs" data-testid={`update-row-${i.agent_slug}`}>
              <span className="text-secondary truncate">
                <span className="font-mono">{i.agent_slug}</span>: {i.version || 'unknown'} → {agent.version}
              </span>
              {/* A version this OtoDock cannot take is no update. */}
              {i.compat_ok !== false && (
                <Button variant="secondary" size="xs" onClick={() => onUpdate(i.agent_slug)} className="whitespace-nowrap">
                  Update
                </Button>
              )}
            </div>
          ))}
        </>
      )}
      install={(
        <Button variant="primary" size="xs" className="flex-1" onClick={onInstall}>
          Install
        </Button>
      )}
    />
  )
}

// ---------------------------------------------------------------------------
// An app's card
// ---------------------------------------------------------------------------

/** How many highlights a closed app card shows; more open Show details. */
const APP_CARD_FEATURES = 4

/** One app of the catalog: its icon, its name with its badge (Shared or
 *  Personal), its version and author, what it does and its highlights. The
 *  agents that hold it are named in plain text: their updates and removals
 *  live in Agent Settings' Apps panel and in the admin's Community Apps.
 *  Show details opens its longer text and the tools it needs by name. */
function AppCard({ app, onInstall }: { app: CommunityAppEntry; onInstall: () => void }) {
  const holders = app.installed.map(i => i.agent_name || i.agent_slug)
  const tools = app.required_mcps ?? []
  const more = Boolean(app.summary?.trim() && app.description)
    || tools.length > 0 || (app.highlights?.length ?? 0) > APP_CARD_FEATURES
  return (
    <CatalogCard
      testId={`app-card-${app.slug}`}
      details={more}
      panel={{
        kind: 'app',
        appKind: app.kind,
        name: app.title,
        icon: app.icon_url ? communityAppIcon(app.slug) : undefined,
        version: app.version,
        author: app.author,
        summary: app.summary,
        description: app.description,
        features: app.highlights ?? [],
        ids: { text: 'app-card-text', features: 'app-card-features' },
        folded: tools.length > 0 ? <RequiredTools names={tools} /> : undefined,
      }}
      tooOld={app.platform_compat_ok === false ? { minVersion: app.platform_min_version } : null}
      needsTestId="app-card-needs"
      lines={holders.length > 0 && (
        <p className="text-2xs text-status-success-fg" data-testid="app-card-holders">
          Installed on {namesInProse(holders)}
        </p>
      )}
      install={(
        <Button variant="primary" size="xs" className="flex-1" onClick={onInstall}>
          Install
        </Button>
      )}
    />
  )
}
