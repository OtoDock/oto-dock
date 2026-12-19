/**
 * An agent's community apps, as Agent Settings' Apps panel and the admin's
 * Community Apps list them, in the look of an agent's MCPs and skills: each
 * app with its icon, its name and badge, and its version. A newer version in
 * the catalog says so, with Update for whoever may (the update form of
 * `CatalogAppInstallModal`, fixed on this agent). An app added alone has
 * Remove, asked first in plain words by its kind. A template's app updates
 * with its template and offers neither.
 */

import { useState } from 'react'

import {
  type AgentCommunityApp,
  communityAppIcon,
  useRemoveCommunityApp,
} from '../../api/communityAgents'
import { toastError } from '../../lib/http/apiJson'
import { catalogRemoveSentence } from '../../lib/status/templateApps'
import Button from '../ui/Button'
import { useDialogs } from '../ui/dialogs'
import { CARD } from '../ui/classes'
import CatalogAppInstallModal from './CatalogAppInstallModal'
import { CatalogAppBadge, CatalogMark } from '../catalog/CatalogMark'

export default function CommunityAppList({ agent, agentName, apps }: {
  agent: string
  /** The agent's name as people know it: the removal's words name it. */
  agentName: string
  apps: AgentCommunityApp[]
}) {
  const remove = useRemoveCommunityApp()
  const dialogs = useDialogs()
  const [updating, setUpdating] = useState<AgentCommunityApp | null>(null)

  const askRemove = async (a: AgentCommunityApp) => {
    if (!(await dialogs.confirm({
      title: `Remove ${a.title}?`,
      body: catalogRemoveSentence(a.kind, a.title, agentName),
      confirmLabel: 'Remove',
      tone: 'danger',
    }))) return
    remove.mutateAsync({ agent, slug: a.slug }).catch(toastError('The app was not removed'))
  }

  return (
    <div className="space-y-2">
      {apps.map(a => (
        <div key={a.slug} className={`${CARD} px-3 py-2.5`} data-testid={`community-app-${a.slug}`}>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <div className="flex min-w-0 flex-1 items-center gap-3">
              <CatalogMark title={a.title} src={a.has_icon ? communityAppIcon(a.entry) : undefined} />
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-sm text-primary">{a.title}</span>
                  <CatalogAppBadge kind={a.kind} explain />
                </div>
                {a.version && <p className="text-xs text-tertiary">Version {a.version}</p>}
              </div>
            </div>
            {!a.with_template && ((a.update_available && a.can_update) || a.can_remove) && (
              <div className="ml-auto flex shrink-0 items-center gap-1.5">
                {a.update_available && a.can_update && (
                  <Button variant="primary" size="xs" onClick={() => setUpdating(a)}>Update</Button>
                )}
                {a.can_remove && (
                  <Button size="xs" onClick={() => void askRemove(a)} disabled={remove.isPending}>Remove</Button>
                )}
              </div>
            )}
          </div>
          {a.with_template ? (
            <p className="mt-1 text-xs text-secondary" data-testid="community-app-template">Updates with its agent</p>
          ) : a.update_available && (
            <p className="mt-1 text-xs text-status-info-fg" data-testid="community-app-newer">
              Version {a.catalog_version} is in the catalog.
            </p>
          )}
        </div>
      ))}
      {updating && (
        <CatalogAppInstallModal
          app={{
            slug: updating.entry, title: updating.title, kind: updating.kind, version: updating.catalog_version,
            summary: updating.summary, icon_url: updating.has_icon ? communityAppIcon(updating.entry) : undefined,
          }}
          update={{
            agent_slug: agent, agent_name: agentName, slug: updating.slug, version: updating.version,
            with_template: updating.with_template, update_available: updating.update_available,
            can_remove: updating.can_remove, can_update: updating.can_update,
          }}
          onClose={() => setUpdating(null)}
        />
      )}
    </div>
  )
}
