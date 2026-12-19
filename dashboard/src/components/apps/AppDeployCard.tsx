import { useState } from 'react'
import { SECRETS_REASON, useApproveDeploy, useDeployStatus, useRejectDeploy, type PinnedApp } from '../../api/apps'
import {
  AppCardShell, DetailsToggle, ExactManifest, ExactManifestToggle, ManifestBlocks, ManifestSummary, SecretsGroup,
  type SummaryLine,
} from './AppApprovalCard'
import { KEYS_SET_BY_MANAGER, addsServerLine, canSetSecrets, liveCopyLine } from './appRow'
import AppSettingsPanel from './AppSettingsPanel'
import Button from '../ui/Button'

/**
 * A folder app's release waiting for a person:
 * the agent deployed, but app.json changed (or the app's deploys always
 * wait, a required secret has no value yet, or the release brings a server
 * the live one has not: the plain list then shows what the app may do,
 * as for a changed manifest), so the copy sits next to
 * the live release until the owner or an editor approves it here — one
 * click that also approves the manifest it carries — or rejects it, which
 * removes the copy and keeps the live release and its manifest. Rendered in
 * the approval card's slot whenever `app.deploy_state === 'pending'`, in
 * the approval card's shell: pinned header, a body that opens with the
 * plain list (the files the release changes, then what the app may do),
 * the file names and the full groups behind "Details", pinned Approve /
 * Reject. While a required secret is not set (`status.waiting`), the card
 * says which, Approve stays off and "Set secrets" opens the settings panel.
 */

const MANAGER_APPROVES = 'A manager of this agent approves this release. The app can show files from your workspace or knowledge to people outside OtoDock.'

interface Props {
  app: PinnedApp
  agent: string
}

/** How many files of a kind "Details" names; it counts the rest. */
const FILES_NAMED = 40

function FileList({ label, files }: { label: string; files: string[] }) {
  if (!files.length) return null
  const rest = files.length - FILES_NAMED
  return (
    <li>
      <span className="font-medium text-primary">{files.length} {label}</span>
      <span className="text-tertiary">: {files.slice(0, FILES_NAMED).join(', ')}{rest > 0 ? ` and ${rest} more` : ''}</span>
    </li>
  )
}

/** "Adds 3 files, changes 2 and removes 1" — the counts alone, the first
 *  one with its noun ("Changes 1 file"). */
function changesLine(c: { added: string[]; changed: string[]; removed: string[] }): SummaryLine | null {
  const counts: [string, number][] = [['adds', c.added.length], ['changes', c.changed.length], ['removes', c.removed.length]]
  const parts = counts.filter(([, n]) => n > 0)
    .map(([verb, n], i) => (i === 0 ? `${verb} ${n} file${n > 1 ? 's' : ''}` : `${verb} ${n}`))
  if (!parts.length) return null
  const text = parts.length > 1 ? `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}` : parts[0]
  return { key: 'changes', testId: 'deploy-changes', text: text[0].toUpperCase() + text.slice(1) }
}

/** The files of the app's own program a release changes, for an app that
 *  holds secrets: such a release waits for a person whatever the approval
 *  switch says, so the card names them. A release that gives secrets to an
 *  app whose live release holds none (`whole`) names its whole program. */
function serverChangedLine(paths: string[], whole: boolean): SummaryLine | null {
  if (!paths.length) return null
  const more = paths.length > 3 ? ` and ${paths.length - 3} more` : ''
  const lead = whole ? 'Its whole program' : 'Changes its own program'
  return { key: 'server-changed', testId: 'deploy-server-changed', text: `${lead}: ${paths.slice(0, 3).join(', ')}${more}` }
}

export default function AppDeployCard({ app, agent }: Props) {
  const { data: status } = useDeployStatus(app.id)
  const approve = useApproveDeploy(agent)
  const reject = useRejectDeploy(agent)
  const [showManifest, setShowManifest] = useState(false)
  const [details, setDetails] = useState(false)
  const [settings, setSettings] = useState(false)
  const pending = status?.pending_release ?? app.pending_release ?? 0
  const live = status?.release ?? app.release ?? 0
  const changes = status?.changes
  const waiting = status?.waiting ?? ''
  const lowersApproval = status?.lowers_approval === true
  const addsServer = status?.adds_server === true
  const serverChanged = status?.server_changed ?? []
  // A release an update from the source cut is held whatever the app's
  // setting says (services/apps/app_follow.py), so the card says where it came from.
  const heldFrom = pending && app.follows?.held_release === pending
    ? app.follows.agent_name || app.follows.agent
    : ''
  const requiresApproval = status ? status.deploy_requires_approval : true
  // Each release of an app that can show files from the workspace or
  // knowledge to outside people is a manager's (services/apps/outside_reach.py).
  const managerApproves = app.external?.manager_approves === true
  // An editor still rejects and sets secrets: only the approval is a manager's.
  const managerOnly = managerApproves && !app.can_approve
  // Turning the app's approval off, and bringing the app's secrets to a
  // changed program, are a manager's or an admin's (the owner's, on a
  // personal app), always.
  const lowersByManager = lowersApproval && !app.can_approve
  const keysByManager = status?.brings_secrets === true && !app.can_approve
  const secretsReason = status?.secrets_reason
  const approvedBy = `${app.scope === 'personal' ? 'The owner of this app' : 'A manager of this agent'} needs to approve this release.`
  const keysApprovedBy = app.scope === 'personal'
    ? 'This app holds secrets, so its owner approves this release.'
    : 'This app holds secrets, so a manager of this agent approves this release.'
  const canSet = canSetSecrets(app)
  const manifestChanged = status ? !status.manifest_approved : !app.actions_approved
  // A release that changes only how the secrets reach the program shows
  // them, so the person sees what changed.
  const showsManifest = (manifestChanged || addsServer || secretsReason === SECRETS_REASON.DECLARED)
    && !(app.manifest_empty ?? app.actions.length === 0)
  const busy = approve.isPending || reject.isPending
  const error = (approve.error || reject.error) as Error | null
  // The card's row carries the declared names; the status carries the set
  // flags a moment fresher, so the lines read them from there when it has them.
  // The server the release brings follows the status too, so the media line
  // and this card's own line agree.
  const cardApp = {
    ...app,
    ...(status?.secrets ? { secrets: status.secrets } : {}),
    ...(addsServer ? { pending_has_server: true } : {}),
  }
  const onSetSecret = canSet ? () => setSettings(true) : undefined
  const before = [
    changes ? changesLine(changes) : null,
    addsServer ? addsServerLine('deploy-adds-server') : null,
    serverChangedLine(serverChanged, secretsReason === SECRETS_REASON.GIVEN),
  ].filter((l): l is SummaryLine => l !== null)

  return (
    <AppCardShell
      testId="app-deploy-card"
      header={(
        <>
          <p className="font-medium text-primary">
            Release {pending} of “{app.title || app.slug}” is waiting for approval
            {live ? `. Viewers keep release ${live} until then.` : '. The app is not live until then.'}
          </p>
          <p className="mt-0.5 text-secondary">
            {/* A release that gives secrets anew, or declares them otherwise,
                changes its app.json too: the secrets are the reason a person
                reads first, as the notice says. */}
            {secretsReason === SECRETS_REASON.GIVEN
              ? 'This release gives secrets to an app whose live release holds none, so it needs approval.'
              : secretsReason === SECRETS_REASON.DECLARED
              ? 'This release changes how the app’s secrets reach its program, so it needs approval.'
              : manifestChanged
              ? 'What the app may do changed with this release: review it before it goes live.'
              : waiting
                ? 'What the app may do is approved. A secret it needs has no value yet.'
                : lowersApproval
                  ? 'Deploys of this app wait for a person until this release is approved.'
                  : heldFrom
                    ? `This release came from ${heldFrom}’s app, so it waits for a person here.`
                    : managerApproves
                      ? 'A manager of this agent approves each release. This app can show files from your workspace or knowledge to people outside OtoDock.'
                      : requiresApproval
                        ? 'Deploys of this app always wait for a person.'
                        : addsServer
                          ? 'This release runs its own program on your OtoDock, so it needs approval.'
                          : serverChanged.length
                            ? 'This release changes the program of an app that holds secrets, so it needs approval.'
                            : 'This release waits for a person before it goes live.'}
          </p>
          {lowersApproval && (
            <p className="mt-0.5 text-status-warning-fg" data-testid="deploy-lowers-approval">
              {lowersByManager
                ? approvedBy
                : 'Approving this release also turns off approval: later deploys of this app go live without asking.'}
            </p>
          )}
          {keysByManager && !lowersApproval && (
            <p className="mt-0.5 text-status-warning-fg" data-testid="deploy-keys-manager">{keysApprovedBy}</p>
          )}
          {status && liveCopyLine(status) && (
            <p className="mt-0.5 text-status-warning-fg" data-testid="deploy-live-copy">{liveCopyLine(status)}</p>
          )}
          {waiting && (
            <p className="mt-0.5 text-status-warning-fg" data-testid="deploy-waiting">
              Waiting for a secret: {waiting}. {canSet ? 'Set it in the app’s settings, then approve.' : KEYS_SET_BY_MANAGER}
            </p>
          )}
          {(app.follows?.pending_prompts ?? []).map((p) => (
            <div key={p.name} className="mt-0.5 text-secondary" data-testid="deploy-task-prompt">
              {p.kept ? <p>{p.kept}</p> : (
                <details>
                  <summary className="cursor-pointer">
                    This release changes the prompt of the task {p.name}. Show the words.
                  </summary>
                  <p className="mt-1 text-tertiary">Now:</p>
                  <p className="max-h-32 overflow-y-auto whitespace-pre-wrap rounded-card border border-subtle px-2 py-1" data-testid="deploy-task-prompt-old">{p.old}</p>
                  <p className="mt-1 text-tertiary">After this release:</p>
                  <p className="max-h-32 overflow-y-auto whitespace-pre-wrap rounded-card border border-subtle px-2 py-1 text-primary" data-testid="deploy-task-prompt-new">{p.new}</p>
                </details>
              )}
            </div>
          ))}
          {status?.sent_back && (
            <p className="mt-0.5 text-secondary" data-testid="deploy-sent-back">
              A copy in {status.sent_back.agent_name || status.sent_back.agent} sent this release back.
            </p>
          )}
        </>
      )}
      body={(
        <>
          <ManifestSummary
            app={cardApp}
            onSetSecret={onSetSecret}
            before={before}
            only={showsManifest ? undefined : waiting ? ['secrets'] : []}
          />
          {details && (
            <>
              {changes && (
                <ul className="mt-1.5 space-y-0.5 text-secondary" data-testid="deploy-files">
                  <FileList label="added" files={changes.added} />
                  <FileList label="changed" files={changes.changed} />
                  <FileList label="removed" files={changes.removed} />
                </ul>
              )}
              {showsManifest ? (
                <ManifestBlocks app={cardApp} onSetSecret={onSetSecret} />
              ) : waiting ? (
                <div className="mt-1.5 space-y-1.5 text-secondary">
                  <SecretsGroup app={cardApp} onSetSecret={onSetSecret} />
                </div>
              ) : null}
            </>
          )}
          {showsManifest && showManifest && <ExactManifest app={cardApp} />}
          {settings && <AppSettingsPanel app={app} agent={agent} onClose={() => setSettings(false)} />}
        </>
      )}
      footer={(
        <>
          {app.can_manage ? (
            <>
              {!managerOnly && !lowersByManager && !keysByManager && (
                <Button
                  variant="primary"
                  size="xs"
                  onClick={() => approve.mutate({ appId: app.id, release: pending, sig: app.actions_sig, sha: status?.pending_sha })}
                  disabled={busy || !!waiting}
                  title={waiting ? `${waiting}. Set it first.` : undefined}
                >
                  {approve.isPending ? 'Starting…' : 'Approve and go live'}
                </Button>
              )}
              <Button size="xs" onClick={() => reject.mutate({ appId: app.id })} disabled={busy}>
                Reject
              </Button>
              {waiting && canSet && (
                <Button size="xs" onClick={() => setSettings(true)} data-testid="deploy-set-secrets">
                  Set secrets
                </Button>
              )}
              {managerOnly && <span className="text-tertiary" data-testid="deploy-manager-approves">{MANAGER_APPROVES}</span>}
            </>
          ) : (
            <span className="text-tertiary">
              {managerApproves ? MANAGER_APPROVES : app.scope === 'shared' ? 'An editor of this agent decides.' : 'The owner decides.'}
            </span>
          )}
          {(changes || showsManifest || waiting) && (
            <DetailsToggle open={details} onToggle={() => setDetails((v) => !v)} />
          )}
          {showsManifest && (
            <ExactManifestToggle open={showManifest} onToggle={() => setShowManifest((v) => !v)} />
          )}
          {error && <span className="text-status-danger-fg">{error.message}</span>}
        </>
      )}
    />
  )
}
