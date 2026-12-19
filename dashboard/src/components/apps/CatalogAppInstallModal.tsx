/**
 * Install one app of the community catalog into an agent the person
 * manages, in the catalogs' one dialog (`CatalogDialog`) with the one
 * panel: the app's icon, its name and badge, what it does and its
 * highlights. They pick the agent (an
 * Apps panel starts on it), and every reason that agent cannot take the app
 * stays in view. What the app would do there is folded under one Details
 * line: the tools the agent lacks, who gets it with its own program, the
 * guide it brings for the agent, the approval card's short list from the
 * preview's row with its groups behind their own Details, and the tasks and
 * triggers it brings. One checkbox approves it, ticked as it opens, and the
 * outcome stays in the dialog. Its update form (`update`) stays on the agent
 * that holds the app and reads the new version against it the same way,
 * with no install refusal: the agent holds the app already.
 */

import { useMemo, useState } from 'react'

import { useAgents } from '../../api/agents'
import {
  APP_KEPT,
  COMMUNITY_APP_STATUS,
  type CommunityAppEntry,
  type CommunityAppInstalled,
  type CommunityAppPreview,
  type CommunityAppUpdateResult,
  communityAppIcon,
  useCommunityAppPreview,
  useInstallCommunityApp,
  useUpdateCommunityApp,
} from '../../api/communityAgents'
import { useAuth } from '../../contexts/AuthContext'
import { errorText } from '../../lib/http/apiJson'
import { canManageAgent } from '../../lib/permissions'
import {
  type TemplateApp, appWhoSentence, catalogApprovalSentence, tickReachesEveryMember,
} from '../../lib/status/templateApps'
import RequiredTools from '../RequiredTools'
import { AppGuide, TemplateAppDetails } from '../common/TemplateApps'
import Button from '../ui/Button'
import { Label, Select } from '../ui/Field'
import CatalogDialog from '../catalog/CatalogDialog'
import CatalogPanel from '../catalog/CatalogPanel'
import { DetailsToggle, ManifestBlocks } from './AppApprovalCard'
import { detailSentence } from '../../lib/http/serverSentence'

/** The app as the dialog reads it: the store's entry, or an Apps panel's
 *  record of it with the catalog's version (`version`) for its update. */
export type CatalogAppSubject = Pick<CommunityAppEntry, 'slug' | 'title' | 'kind' | 'version'>
  & Partial<Pick<CommunityAppEntry, 'platform_min_version' | 'summary' | 'description' | 'highlights' | 'icon_url'>>

interface Props {
  app: CatalogAppSubject
  /** The agent to start on: an Apps panel opens the store for its agent. */
  agent?: string
  /** The update form: the agent that holds the app, with the app's name there. */
  update?: CommunityAppInstalled
  onClose: () => void
}

/** The app as the template dialogs' app rows read it: who gets it says
 *  its own program too, as the template dialogs say it. */
function previewApp(p: CommunityAppPreview): TemplateApp {
  return {
    slug: p.entry, title: p.title, visibility: p.kind, sig: p.sig, owner_approval: p.owner_approval,
    adds_server: p.has_server, row: p.row, blueprint_tasks: p.blueprint_tasks,
    blueprint_triggers: p.blueprint_triggers,
  }
}

/** Why this agent cannot take the app, each a sentence; none when it can.
 *  An agent that holds the app (`holds`, the update) is asked the OtoDock
 *  version alone. */
function refusals(p: CommunityAppPreview, minVersion: string | null | undefined, holds = false): string[] {
  const out: string[] = []
  if (!p.platform_compat_ok) out.push(minVersion ? `This app needs OtoDock ${minVersion}.` : 'This app needs a newer OtoDock.')
  if (holds) return out
  if (!p.mode_ok) out.push('This agent cannot take this app.')
  if (p.held_as) out.push(`This agent already has this app, called ${p.held_as}.`)
  else if (!p.slug_free) out.push('This agent already has an app with this name.')
  if (!p.room_ok) out.push('This agent holds as many apps as it can. Remove one first.')
  return out
}

/** An update's outcome: the version the app is at, and that a copy changed
 *  here kept its own (its card offers the merge). */
function updatedLine(title: string, r: CommunityAppUpdateResult): string {
  const at = `“${title}” is at version ${r.version}.`
  return r.kept.some(k => k.reason === APP_KEPT.EDITED) ? `${at} A changed copy keeps its version. Its card offers a merge.` : at
}

export default function CatalogAppInstallModal({ app, agent: startOn, update, onClose }: Props) {
  const { user } = useAuth()
  const agents = useAgents()
  const install = useInstallCommunityApp()
  const updateApp = useUpdateCommunityApp()
  const pending = install.isPending || updateApp.isPending
  const [picked, setPicked] = useState('')
  const [approve, setApprove] = useState(true)
  // The one Details line, and the approval card's groups inside it. Unset
  // until the person toggles it: open where an update's tick approves every
  // member's copy.
  const [details, setDetails] = useState<boolean | null>(null)
  const [blocks, setBlocks] = useState(false)
  const [error, setError] = useState('')
  const [done, setDone] = useState('')

  // The agents this person manages, by name; the agent the panel opened on
  // stays a choice even when the list leaves it out.
  const choices = useMemo(() => {
    const out = (agents.data ?? [])
      .filter(a => canManageAgent(user, a.name))
      .map(a => ({ slug: a.name, name: a.display_name || a.name }))
    if (startOn && canManageAgent(user, startOn) && !out.some(a => a.slug === startOn)) {
      out.unshift({ slug: startOn, name: startOn })
    }
    return out
  }, [agents.data, user, startOn])
  const agent = update?.agent_slug
    || picked
    || (startOn && choices.some(a => a.slug === startOn) ? startOn : '')
    || (choices.length === 1 ? choices[0].slug : '')
  const preview = useCommunityAppPreview(app.slug, agent || null)
  const p = preview.data
  // An agent the person is no member of (an admin's panel) is in the list by
  // its slug alone: its preview carries the agent's name.
  const nameOf = (a: { slug: string; name: string }) =>
    a.slug === agent && a.name === a.slug && p?.agent_name ? p.agent_name : a.name
  const chosen = choices.find(a => a.slug === agent)
  const agentName = update
    ? update.agent_name || update.agent_slug
    : chosen ? nameOf(chosen) : agent
  const refused = p ? refusals(p, app.platform_min_version, !!update) : []
  const ready = !!p && refused.length === 0
  const shown = details ?? (!!update && !!p && tickReachesEveryMember(p.consent_scope, [previewApp(p)]))
  // An admin who is no member gets no copy of an app for each member, and
  // a copy that each member approves takes no yes of theirs: no box (the
  // who line already says each member approves their own copy). The yes is
  // recorded all the same, so the weekly update still takes a new page.
  const noCopy = !!p && p.kind === 'user' && p.own_copy === false
  const noBox = !update && noCopy && !!p?.owner_approval
  // What it does, from the version read against the agent once it is read.
  const summary = ((p ? p.summary : app.summary) ?? '').trim()
  const description = ((p ? p.description : app.description) ?? '').trim()
  const features = p?.highlights ?? app.highlights ?? []

  const choose = (slug: string) => {
    setPicked(slug)
    setError('')
    setDetails(null)
    setBlocks(false)
  }

  const submit = async () => {
    if (!p || !ready) return
    setError('')
    if (update) {
      try {
        const r = await updateApp.mutateAsync({
          agent, slug: update.slug, sig: p.sig, kind: p.kind,
          approve, approve_server: approve && p.has_server,
          consent_scope: p.consent_scope === 'everyone' ? 'everyone' : 'own',
        })
        setDone(updatedLine(p.title, r))
      } catch (e) {
        setError(errorText(e) || 'The app was not updated.')
      }
      return
    }
    try {
      const r = await install.mutateAsync({
        agent, entry: p.entry, sig: p.sig, kind: p.kind,
        approve: approve || noBox, approve_server: (approve || noBox) && p.has_server,
      })
      if (r.status === COMMUNITY_APP_STATUS.FAILED) {
        setError(detailSentence(r.detail) || 'The app was not added.')
        return
      }
      setDone(noCopy
        ? `${p.title} is on ${agentName}. Each member gets a copy.`
        : r.status === COMMUNITY_APP_STATUS.PENDING
          ? `${p.title} is on ${agentName}. It waits for approval on its card.`
          : `${p.title} is on ${agentName}.`)
    } catch (e) {
      setError(errorText(e) || 'The app was not added.')
    }
  }

  // The box asks only once the agent can take the app and nothing is done yet.
  const asks = !done && !!p && ready && !noBox

  return (
    <CatalogDialog
      titleId="catalog-app-install-title"
      title={`${update ? 'Update' : 'Install'} ${app.title}`}
      onClose={onClose}
      busy={pending}
      testId="catalog-app-install"
      approval={asks ? {
        checked: approve,
        onChange: setApprove,
        sentence: catalogApprovalSentence(p.consent_scope, p.kind, p.owner_approval),
        hint: approve ? 'Unticked, the app waits for approval on its card.' : 'The app will wait for approval on its card.',
        testId: 'catalog-app-consent',
      } : null}
      after={!done && error && <p className="text-xs text-status-danger-fg mb-3" data-testid="catalog-app-error">{error}</p>}
      footer={done ? (
        <Button variant="primary" size="md" onClick={onClose}>Close</Button>
      ) : (
        <>
          <Button size="md" onClick={onClose}>Cancel</Button>
          <Button variant="primary" size="md" onClick={() => void submit()} disabled={!ready || pending}>
            {update
              ? (updateApp.isPending ? 'Updating…' : 'Update')
              : (install.isPending ? 'Installing…' : 'Install')}
          </Button>
        </>
      )}
    >
      <div className="mb-3">
        <CatalogPanel
          kind="app"
          variant="full"
          appKind={p?.kind ?? app.kind}
          name={app.title}
          icon={(p ? p.has_icon : app.icon_url) ? communityAppIcon(app.slug) : undefined}
          summary={summary}
          description={description}
          features={features}
          ids={{ text: 'catalog-app-text', features: 'catalog-app-features', description: 'catalog-app-description' }}
          testId="catalog-app-panel"
        />
      </div>

      {done ? (
        <p className="text-sm text-primary mb-4" data-testid="catalog-app-outcome" role="status">{done}</p>
      ) : (
        <>
          {update ? (
            <p className="text-xs text-secondary mb-3" data-testid="catalog-app-update-agent">
              {update.version ? `${agentName} has version ${update.version}.` : `${agentName} has this app.`} The catalog has version {app.version}.
            </p>
          ) : agents.isLoading ? (
            <p className="text-xs text-secondary mb-3">Loading your agents…</p>
          ) : choices.length === 0 ? (
            <p className="text-xs text-secondary mb-3" data-testid="catalog-app-no-agent">
              You manage no agent that can take this app.
            </p>
          ) : (
            <div className="mb-3">
              <Label htmlFor="catalog-app-agent">Agent</Label>
              <Select id="catalog-app-agent" value={agent} onChange={e => choose(e.target.value)}>
                {!agent && <option value="">Choose an agent</option>}
                {choices.map(a => <option key={a.slug} value={a.slug}>{nameOf(a)}</option>)}
              </Select>
            </div>
          )}

          {agent && preview.isLoading && (
            <p className="text-xs text-secondary mb-3">Reading what the app needs on this agent…</p>
          )}
          {agent && preview.isError && (
            <p className="text-xs text-status-danger-fg mb-3">{errorText(preview.error) || 'Could not read the app.'}</p>
          )}
          {refused.length > 0 && (
            <ul className="text-xs text-status-danger-fg mb-3 space-y-0.5" data-testid="catalog-app-refused">
              {refused.map(r => <li key={r}>{r}</li>)}
            </ul>
          )}

          {p && ready && (
            <div className="mb-4 space-y-3 text-xs" data-testid="catalog-app-preview">
              <div>
                <button
                  type="button"
                  onClick={() => setDetails(!shown)}
                  aria-expanded={shown}
                  className="text-secondary underline decoration-dotted underline-offset-2 hover:text-primary"
                  data-testid="catalog-app-details"
                >
                  {shown ? 'Hide details' : 'Details'}
                </button>
                {shown && (
                  <div className="mt-2 space-y-3 rounded-card border border-subtle p-3" data-testid="catalog-app-details-body">
                    <RequiredTools tools={p.required_mcps} />
                    <div data-testid={`consent-app-${p.entry}`}>
                      <AppGuide guide={p.guide} />
                      <TemplateAppDetails app={previewApp(p)} row={p.row}>
                        {!p.row.manifest_empty && (
                          <div className="mt-1.5">
                            <DetailsToggle open={blocks} onToggle={() => setBlocks(b => !b)} />
                          </div>
                        )}
                        {blocks && <ManifestBlocks app={p.row} />}
                      </TemplateAppDetails>
                    </div>
                  </div>
                )}
              </div>
              {/* Who gets it and whether it brings its own program stay in view:
                  a consent covers a program only where its dialog showed it. */}
              <p className={p.has_server ? 'text-primary' : 'text-secondary'} data-testid="catalog-app-who">
                {appWhoSentence(previewApp(p))}
              </p>
            </div>
          )}
        </>
      )}
    </CatalogDialog>
  )
}
