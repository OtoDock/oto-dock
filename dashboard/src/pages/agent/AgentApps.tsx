/**
 * Agent Settings → Apps tab.
 *
 * The apps this agent has from the community catalog, for a manager of the
 * agent, in the look of the MCPs and Skills tabs: each with its icon, its
 * badge and its version, Update when the catalog has a newer one, Remove
 * for an app added alone, and "Updates with" for a template's app
 * (`CommunityAppList`). "Browse community" opens the store on its apps with
 * this agent chosen, the same store the chat's Apps panel opens.
 */

import { lazy, Suspense, useState } from 'react'
import { useParams } from 'react-router-dom'
import { useAgentInfo } from '../../api/agents'
import { useAgentCommunityApps } from '../../api/communityAgents'
import CommunityAppList from '../../components/apps/CommunityAppList'
import { useAuth } from '../../contexts/AuthContext'
import { canManageAgent } from '../../lib/permissions'
import Button from '../../components/ui/Button'

/** The community store, loaded when the manager opens it. */
const CommunityAgentsBrowser = lazy(() => import('../../components/CommunityAgentsBrowser'))

export default function AgentApps() {
  const { name = '' } = useParams<{ name: string }>()
  const { user } = useAuth()
  const canManage = canManageAgent(user, name)
  // The list is a manager's: anyone else who opens the URL gets the notice,
  // not a fetch that 403s.
  const { data, isLoading, isError } = useAgentCommunityApps(name, canManage)
  const { data: info } = useAgentInfo(name)
  const [showBrowse, setShowBrowse] = useState(false)

  if (!canManage) {
    return (
      <div className="bg-status-warning-bg border border-status-warning-border rounded-card px-4 py-3 text-xs text-status-warning-fg">
        Only a manager of this agent sees its apps from the community.
      </div>
    )
  }

  const apps = data?.apps ?? []

  return (
    <div>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center mb-4">
        <h2 className="text-base font-bold text-primary">Apps</h2>
        <Button onClick={() => setShowBrowse(true)} className="shrink-0 sm:ml-auto" data-testid="apps-browse-community">
          <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2H6a2 2 0 01-2-2V6zM14 6a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2h-2a2 2 0 01-2-2V6zM4 16a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2H6a2 2 0 01-2-2v-2zM14 16a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2h-2a2 2 0 01-2-2v-2z" />
          </svg>
          Browse community
        </Button>
      </div>

      <p className="text-xs text-tertiary mb-4">
        Apps this agent has from the community catalog. A template's apps
        update with their template.
      </p>

      {isLoading ? (
        <div className="text-sm text-tertiary">Loading...</div>
      ) : isError ? (
        <p className="text-sm text-status-danger-fg py-4">Could not load the apps. Try again in a minute.</p>
      ) : apps.length === 0 ? (
        <p className="text-sm text-tertiary py-4" data-testid="apps-none">This agent has no app from the community yet.</p>
      ) : (
        <CommunityAppList agent={name} agentName={info?.display_name || name} apps={apps} />
      )}

      {showBrowse && (
        <Suspense fallback={null}>
          <CommunityAgentsBrowser open onClose={() => setShowBrowse(false)} section="apps" agent={name} />
        </Suspense>
      )}
    </div>
  )
}
