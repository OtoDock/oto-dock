import { useState } from 'react'
import { useTakeRelease, type FollowMove, type PinnedApp } from '../../api/apps'
import { AppCardShell } from './AppApprovalCard'
import { FOLLOW_CONFIRM, FOLLOW_MODE, dismiss, dismissVersion, noticeWaits, type FollowConfirmKind, type FollowNoticeState } from './AppFollowCard.helpers'
import { CopyButton } from '../CopyButton'
import Button from '../ui/Button'
import { CARD } from '../ui/classes'

/**
 * An app that follows another agent's app, when its source released past
 * the release this copy took (services/apps/app_follow.py):
 * one card in the approval card's slot, for whoever may manage the row and
 * may take the source's releases. Three states from the row's `follows`:
 * `update` (this copy never released on its own since: Update puts the
 * source's files here, held for approval, the data stays), `merge` (it did:
 * the agent is asked to merge the two) and `asked` (the merge is staged;
 * the agent's release settles it). Not now hides the card until the source
 * releases again (the release number is kept per app in localStorage). The
 * result of a press is the host's notice (`FollowNotice`). Where a chat may
 * take the person's message (`onSendText`: the agent's chat or its home,
 * which starts one), a pressed merge sends the request to the agent as the
 * person's own message; elsewhere the notice carries it with a Copy button.
 *
 * A copy of a community catalog app (`follows.catalog`) is offered the
 * catalog's newer version by its number: Update alone for an untouched
 * copy; for one changed here the merge, or Replace, which asks first in
 * the card (the catalog's version over the changes, held for approval; an
 * earlier release keeps them). Not now hides that version, under its own key.
 */

interface Props {
  app: PinnedApp
  agent: string
  onResult: (notice: FollowNoticeState) => void
  /** Sends a text as the person's message in the open chat (a new one from
   *  the agent's home); absent where no chat may take it. */
  onSendText?: (text: string) => void
}

/** One form of a day on every browser, with its year: "28 November 2026". */
const DAY = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'long', year: 'numeric' })

/** Who approved the source's buttons, and the day when it is known. */
function approvedLine(name: string, at?: string): string {
  const when = at ? new Date(at) : null
  const day = when && !Number.isNaN(when.getTime()) ? DAY.format(when) : ''
  return day ? `Its buttons were approved by ${name} on ${day}.` : `Its buttons were approved by ${name}.`
}

export default function AppFollowCard({ app, agent, onResult, onSendText }: Props) {
  const take = useTakeRelease(agent)
  const [hidden, setHidden] = useState(false)
  // Replace's two steps: the question takes the body, its answers the footer.
  const [replacing, setReplacing] = useState(false)
  const f = app.follows
  if (!f?.update || hidden) return null
  const { release, mode } = f.update
  const catalog = !!f.catalog
  const version = f.update.version ?? ''
  const source = f.agent_name || f.agent
  const title = app.title || app.slug
  const busy = take.isPending || !!app.deploying

  const run = (wanted: FollowMove) => {
    take.mutate({ appId: app.id, mode: wanted }, {
      onSuccess: (r) => {
        if (wanted !== 'merge' || !r.ask) return onResult({ text: r.text, error: false, release: r.release })
        if (onSendText) return onSendText(r.ask)
        onResult({ text: r.text, error: false, copy: r.ask })
      },
      onError: (e) => onResult({ text: (e as Error).message, error: true }),
    })
  }
  const notNow = () => {
    if (catalog) dismissVersion(app.id, version)
    else dismiss(app.id, release)
    setHidden(true)
  }
  const replace = () => {
    setReplacing(false)
    run('replace')
  }

  return (
    <AppCardShell
      testId="app-follow-card"
      header={(
        <p className="font-medium text-primary">
          {catalog
            ? (mode === FOLLOW_MODE.ASKED
              ? `Version ${version} from the community catalog is unpacked beside “${title}”.`
              : `Version ${version} of “${title}” is in the community catalog.`)
            : (mode === FOLLOW_MODE.ASKED
              ? `Release ${release} of ${source}’s app is unpacked beside “${title}”.`
              : `Release ${release} of ${source}’s app is available for “${title}”.`)}
        </p>
      )}
      body={replacing ? (
        <p className="mt-0.5 text-primary" data-testid="follow-replace-confirm">
          Replace “{title}” with version {version}? The changes made here are replaced. An earlier release keeps them, so a roll back brings them back. Its data stays.
        </p>
      ) : (
        <p className="mt-0.5 text-secondary">
          {f.approved_by_name && (
            <span className="block" data-testid="follow-approved-by">{approvedLine(f.approved_by_name, f.approved_at)}</span>
          )}
          {mode === FOLLOW_MODE.UPDATE && (catalog
            ? <>Update brings version {version} to this app. Its data stays. A version no manager approved for this agent waits for approval here.</>
            : <>Update replaces this app’s files with release {release}. Its data stays. The new release waits for approval here.</>
          )}
          {mode === FOLLOW_MODE.MERGE && (catalog
            ? <>This app was changed here since its version came from the catalog. Ask the agent to merge the two, or replace this app with version {version}.</>
            : <>This app released on its own since it was copied. Ask the agent to merge the two and deploy one release.</>
          )}
          {mode === FOLLOW_MODE.ASKED && (
            <>Give the agent the request to merge it and deploy one release.</>
          )}
        </p>
      )}
      footer={replacing ? (
        <>
          <Button variant="primary" size="xs" onClick={replace} disabled={busy}>
            Replace
          </Button>
          <Button size="xs" onClick={() => setReplacing(false)}>
            Cancel
          </Button>
        </>
      ) : (
        <>
          {mode === FOLLOW_MODE.UPDATE && (
            <Button variant="primary" size="xs" onClick={() => run('update')} disabled={busy} data-testid="follow-update">
              {take.isPending ? 'Updating…' : catalog ? `Update to version ${version}` : `Update to release ${release}`}
            </Button>
          )}
          {/* An untouched catalog copy has nothing of its own to merge. */}
          {(catalog ? mode === FOLLOW_MODE.MERGE : mode !== FOLLOW_MODE.ASKED) && (
            <Button size="xs" onClick={() => run('merge')} disabled={busy} data-testid="follow-merge">
              Ask the agent to merge
            </Button>
          )}
          {catalog && mode === FOLLOW_MODE.MERGE && (
            <Button size="xs" onClick={() => setReplacing(true)} disabled={busy} data-testid="follow-replace">
              {`Replace with version ${version}`}
            </Button>
          )}
          {mode === FOLLOW_MODE.ASKED && f.update.ask && (onSendText
            ? (
              <Button variant="primary" size="xs" onClick={() => onSendText(f.update!.ask!)} data-testid="follow-send">
                Ask the agent to merge
              </Button>
            )
            : <CopyButton text={f.update.ask} />)}
          <Button size="xs" onClick={notNow} disabled={take.isPending} data-testid="follow-not-now">
            Not now
          </Button>
        </>
      )}
    />
  )
}

/** What a press did, or why it was refused, until dismissed; the merge's
 * notice carries the prompt for the agent with a Copy button. A notice that
 * says a release waits here goes once the app showed that release waiting
 * and no longer does (approved or rejected); before the list catches up it
 * stays. The host keys it by the notice, so a new one starts unseen. */
export function FollowNotice({ notice, app, onClose }: { notice: FollowNoticeState; app: PinnedApp; onClose: () => void }) {
  const waits = noticeWaits(notice, app)
  const [seen, setSeen] = useState(false)
  if (waits && !seen) setSeen(true)
  if (seen && !waits) return null
  return (
    <div
      className={`mx-3 mt-2 flex items-start gap-2 rounded-card border px-3 py-2.5 text-xs ${notice.error ? 'border-status-danger-border bg-status-danger-bg' : 'border-status-success-border bg-status-success-bg'}`}
      data-testid="app-follow-notice"
      role="status"
    >
      <span className="min-w-0 flex-1 break-words text-primary">{notice.text}</span>
      {notice.copy && <CopyButton text={notice.copy} />}
      <button
        onClick={onClose}
        aria-label="Dismiss"
        className="shrink-0 rounded-full px-1.5 text-secondary transition-colors hover:bg-surface-hover hover:text-primary"
      >
        ×
      </button>
    </div>
  )
}

/** The two-step confirm of the menu's follow rows: Send this release to the
 * source (it replaces the source's files, held for approval there) and Stop
 * following (this app keeps its files and its data). A catalog copy has no
 * Send row, and its Stop following names the catalog. */
export function FollowConfirm({ app, kind, busy, onConfirm, onCancel }: {
  app: PinnedApp
  kind: FollowConfirmKind
  busy: boolean
  onConfirm: () => void
  onCancel: () => void
}) {
  const source = app.follows?.agent_name || app.follows?.agent || 'the source'
  const title = app.title || app.slug
  return (
    <div
      className={`mx-3 mt-2 flex flex-wrap items-center gap-2 px-3 py-2.5 text-xs ${CARD}`}
      data-testid={kind === FOLLOW_CONFIRM.SEND ? 'app-send-to-source-confirm' : 'app-stop-following-confirm'}
    >
      <span className="min-w-0 break-words text-primary">
        {kind === FOLLOW_CONFIRM.SEND
          ? `Send release ${app.release ?? 0} of “${title}” to ${source}’s app? It replaces that app’s files and waits for approval there. Its data stays.`
          : app.follows?.catalog
            ? 'Stop following the community catalog? This app keeps its files and its data, and no newer version is offered here.'
            : `Stop following ${source}’s app? This app keeps its files and its data, and no newer release is offered here.`}
      </span>
      <div className="ml-auto flex shrink-0 items-center gap-2">
        <Button variant="primary" size="xs" onClick={onConfirm} disabled={busy}>
          {kind === FOLLOW_CONFIRM.SEND ? 'Send this release' : 'Stop following'}
        </Button>
        <Button size="xs" onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </div>
  )
}
