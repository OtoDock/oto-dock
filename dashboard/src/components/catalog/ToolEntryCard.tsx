/**
 * One card of the MCPs' or the skills' catalog, on the catalogs' one card:
 * the entry's panel with its facts, its status line, and its buttons by who
 * looks and where. On the admin's page: Install opens the install dialog,
 * Update acts at once, and a running install shows its bar. On an agent's
 * page: Enable turns on an installed entry the agent may use, an admin's
 * Install opens the dialog and installs and turns it on in one step, and
 * anyone else's Request opens the dialog with its reason; Cancel request
 * acts at once. A package whose files are gone offers Reinstall to an admin
 * and a request to anyone else. An entry this OtoDock is too old for loses
 * what would bring in the catalog's version: Install, Update, Reinstall, and
 * a request for an entry not installed here. The catalog's own lines
 * (`notes`) sit under the status line.
 */

import { useState, type ReactNode } from 'react'
import type { UseMutationResult } from '@tanstack/react-query'

import {
  type CatalogInstallJob,
  type InstallStartResponse,
  useCancelMcpRequest,
  useCreateMcpRequest,
} from '../../api/community'
import { useAuth } from '../../contexts/AuthContext'
import { isAdmin as isPlatformAdmin } from '../../lib/permissions'
import { Bar } from '../common/TransferBar'
import Button from '../ui/Button'
import CatalogCard from './CatalogCard'
import ToolEntryDialog, { Origin, type ToolEntryAction } from './ToolEntryDialog'
import {
  type StatusTone, type ToolEntry, type ToolKind, jobFailed, jobRunning, toolEntryPanel, toolStatusLine,
} from './toolEntry'

const TONE: Record<StatusTone, string> = {
  success: 'text-status-success-fg',
  warning: 'text-status-warning-fg',
  neutral: 'text-secondary',
}

export default function ToolEntryCard({ kind, entry, agentSlug, agentName, job, install, enable, filesMissing = false, notes, testId }: {
  kind: ToolKind
  entry: ToolEntry
  /** The agent's page the store opened from; none: the admin's page. */
  agentSlug?: string
  agentName?: string
  /** The admin's install of this entry, while the store is open. */
  job?: CatalogInstallJob
  /** The admin's install of an entry of this catalog. */
  install: UseMutationResult<InstallStartResponse, Error, string>
  /** Turning the entry on for the agent with no admin: whether it may, and how. */
  enable: { can: boolean; run: () => Promise<void>; pending: boolean; waiting?: boolean }
  /** An entry the agent uses whose files are gone. */
  filesMissing?: boolean
  notes?: ReactNode
  testId: string
}) {
  const { user, loading: authLoading } = useAuth()
  const isAdmin = isPlatformAdmin(user)
  const adminPage = !agentSlug
  const enabledHere = !!agentSlug && entry.enabled_for_agents.includes(agentSlug)
  // Hooks run whatever the page: the admin's page never calls these two.
  const createRequest = useCreateMcpRequest(agentSlug || '')
  const cancelRequest = useCancelMcpRequest(agentSlug || '')
  const requestKind = kind === 'skill' ? 'skill' : undefined
  // The card is installing while the start is sent or the polled job runs:
  // driven by the poll, it holds across a close and a reopen of the store.
  const installing = install.isPending || jobRunning(job)
  const [dialog, setDialog] = useState<ToolEntryAction | null>(null)
  const [dialogError, setDialogError] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  // A failed install shows until the next attempt sets it aside.
  const [dismissedJob, setDismissedJob] = useState<CatalogInstallJob | null>(null)
  const jobError = jobFailed(job) && job?.error && job !== dismissedJob ? job.error : null
  const shownError = error ?? jobError
  const clearError = () => {
    setError(null)
    setDismissedJob(job ?? null)
  }
  const fail = (fallback: string) => (e: unknown) => setError((e as Error)?.message || fallback)

  const startInstall = (onError: (e: unknown) => void, onStarted?: () => void) => {
    clearError()
    install.mutate(entry.name, { onSuccess: () => onStarted?.(), onError })
  }
  const openDialog = (action: ToolEntryAction) => {
    clearError()
    setDialogError(null)
    setDialog(action)
  }
  const submitDialog = (reason: string) => {
    setDialogError(null)
    const done = () => setDialog(null)
    const failed = (e: unknown) => setDialogError((e as Error)?.message || 'It did not work. Try again.')
    if (dialog === 'install' && adminPage) {
      startInstall(failed, done)
      return
    }
    // On an agent's page an admin's install goes through the request, which
    // the server approves at once: install, give access, turn on.
    createRequest.mutate({ mcp_name: entry.name, reason: dialog === 'install' ? '' : reason, kind: requestKind },
      { onSuccess: done, onError: failed })
  }
  const enableDirect = () => {
    clearError()
    enable.run().catch(fail('It was not turned on'))
  }
  // An admin's one press on an agent's page for an installed entry the agent
  // may not use yet: the request the server approves at once.
  const adminEnable = () => {
    clearError()
    createRequest.mutate({ mcp_name: entry.name, reason: '', kind: requestKind }, { onError: fail('It was not turned on') })
  }
  const cancel = () => {
    if (!entry.pending_request) return
    clearError()
    cancelRequest.mutate(entry.pending_request, { onError: fail('The request was not cancelled') })
  }

  const tooOld = entry.platform_compat_ok === false
  const status = toolStatusLine(entry, { agentScoped: !adminPage, enabledHere, canEnable: enable.can, filesMissing, tooOld })
  const settled = !authLoading && !entry.pending_request
  const asks = !adminPage && !enabledHere && settled && !enable.can

  const installButtons: ReactNode[] = []
  const actionButtons: ReactNode[] = []
  if (adminPage && !installing) {
    if (!entry.installed) {
      installButtons.push(<Button key="install" variant="primary" size="xs" className="flex-1" onClick={() => openDialog('install')}>Install</Button>)
    }
    if (entry.update_available) {
      installButtons.push(<Button key="update" variant="secondary" size="xs" onClick={() => startInstall(fail('It was not updated'))}>Update</Button>)
    }
  }
  if (!adminPage) {
    if (!enabledHere && !entry.pending_request && authLoading) {
      actionButtons.push(<span key="loading" className="text-3xs text-tertiary italic">Loading…</span>)
    }
    if (!enabledHere && settled && enable.can) {
      actionButtons.push(
        <Button key="enable" variant="primary" size="xs" className="flex-1" onClick={enableDirect} disabled={enable.pending}>
          {enable.pending ? 'Enabling…' : 'Enable'}
        </Button>,
      )
    }
    if (filesMissing && isAdmin && !installing) {
      installButtons.push(<Button key="reinstall" variant="primary" size="xs" className="flex-1" onClick={() => startInstall(fail('It was not reinstalled'))}>Reinstall</Button>)
    }
    // A request to reinstall asks for the catalog's version: it goes where Install goes.
    if (filesMissing && !isAdmin && settled) {
      installButtons.push(<Button key="ask-reinstall" variant="primary" size="xs" className="flex-1" onClick={() => openDialog('reinstall')}>Request reinstall</Button>)
    }
    if (asks && isAdmin) {
      if (entry.installed) {
        actionButtons.push(
          <Button key="admin-enable" variant="primary" size="xs" className="flex-1" onClick={adminEnable}
                  disabled={createRequest.isPending || enable.waiting}>
            {createRequest.isPending ? 'Enabling…' : 'Enable'}
          </Button>,
        )
      } else {
        installButtons.push(<Button key="install" variant="primary" size="xs" className="flex-1" onClick={() => openDialog('install')} disabled={enable.waiting}>Install</Button>)
      }
    }
    // A request for an entry installed here asks for access and stays; one for an entry
    // not installed asks for the catalog's version, and goes where Install goes.
    if (asks && !isAdmin) {
      const request = <Button key="request" variant="primary" size="xs" className="flex-1" onClick={() => openDialog('request')} disabled={enable.waiting}>Request</Button>
      if (entry.installed) actionButtons.push(request)
      else installButtons.push(request)
    }
    if (entry.pending_request) {
      actionButtons.push(
        <Button key="cancel" size="xs" onClick={cancel} disabled={cancelRequest.isPending}>
          {cancelRequest.isPending ? 'Cancelling…' : 'Cancel request'}
        </Button>,
      )
    }
  }

  return (
    <CatalogCard
      testId={testId}
      panel={{ ...toolEntryPanel(kind, entry), folded: <Origin entry={entry} /> }}
      tooOld={tooOld ? { minVersion: entry.platform_min_version } : null}
      lines={(
        <>
          <p className={`text-2xs ${TONE[status.tone]}`} data-testid={`${testId}-status`}>{status.text}</p>
          {notes}
        </>
      )}
      install={installButtons.length > 0 ? installButtons : null}
      actions={actionButtons.length > 0 ? actionButtons : null}
      below={(
        <>
          {adminPage && installing && <InstallProgress job={job} />}
          {shownError && (
            <div className="rounded-card border border-status-danger-border bg-status-danger-bg px-2 py-1.5">
              <p className="text-2xs text-status-danger-fg whitespace-pre-wrap">{shownError}</p>
            </div>
          )}
          {dialog && (
            <ToolEntryDialog
              kind={kind}
              entry={entry}
              action={dialog}
              agentName={adminPage ? undefined : agentName || agentSlug}
              pending={install.isPending || createRequest.isPending}
              error={dialogError}
              onSubmit={submitDialog}
              onClose={() => setDialog(null)}
            />
          )}
        </>
      )}
    />
  )
}

/** A running install's bar and its step. The image's download has no
 *  percentage: the bar pulses; every other step shows its share. */
function InstallProgress({ job }: { job?: CatalogInstallJob }) {
  const pct = job?.pct ?? 0
  const indeterminate = job?.phase === 'image'
  return (
    <div className="flex flex-col gap-1 text-2xs text-tertiary" data-testid="tool-entry-progress">
      <Bar value={pct} indeterminate={indeterminate} />
      <div className="flex items-center justify-between gap-2">
        <span className="truncate min-w-0">{job?.message || 'Starting…'}</span>
        {!indeterminate && <span className="shrink-0 tabular-nums opacity-60">{pct}%</span>}
      </div>
    </div>
  )
}
