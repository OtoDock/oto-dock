/**
 * Install a tool or a skill package from its catalog, or ask an admin for
 * one, in the catalogs' one dialog: the entry's panel in full with what it
 * needs, the agent it is for on an agent's page, the folded lines of where
 * it comes from, what the action does in one sentence, and for a request
 * the reason the admin reads (optional). Nothing in such an install waits
 * for a person's yes beyond the admin's own Install, so the dialog shows no
 * approval box; `approval` adds one.
 */

import { useState } from 'react'

import { safeHref } from '../../lib/safeUrl'
import Button from '../ui/Button'
import { FIELD, FIELD_BORDER, FIELD_REGULAR } from '../ui/classes'
import CatalogDialog, { type CatalogApproval } from './CatalogDialog'
import CatalogPanel from './CatalogPanel'
import { type ToolEntry, type ToolKind, toolEntryPanel } from './toolEntry'

/** What the dialog does: an admin's install, or a request to an admin (a
 *  first one, or one to reinstall a package whose files are missing). */
export type ToolEntryAction = 'install' | 'request' | 'reinstall'

/** The longest reason a request carries, as the request's route takes it. */
const REASON_MAX = 500

function titleOf(action: ToolEntryAction, label: string): string {
  if (action === 'install') return `Install ${label}`
  return action === 'reinstall' ? `Ask to reinstall ${label}` : `Ask for ${label}`
}

/** The one sentence of what the action does. */
function actionSentence(action: ToolEntryAction, agentName?: string): string {
  if (action !== 'install') return 'An admin sees your request and your reason.'
  return agentName
    ? `OtoDock installs it and turns it on for ${agentName}.`
    : 'OtoDock installs it now. Its progress shows on its card.'
}

export default function ToolEntryDialog({ kind, entry, action, agentName, pending, error, approval, onSubmit, onClose }: {
  kind: ToolKind
  entry: ToolEntry
  action: ToolEntryAction
  /** The agent's name on an agent's page. */
  agentName?: string
  pending: boolean
  error: string | null
  /** An approval box, for an entry that one day asks one. */
  approval?: CatalogApproval | null
  onSubmit: (reason: string) => void
  onClose: () => void
}) {
  const [reason, setReason] = useState('')
  const asks = action !== 'install'
  return (
    <CatalogDialog
      titleId="tool-entry-title"
      title={titleOf(action, entry.label)}
      onClose={onClose}
      busy={pending}
      testId="tool-entry-dialog"
      approval={approval}
      after={error && (
        <p className="text-xs text-status-danger-fg mb-3 whitespace-pre-wrap" data-testid="tool-entry-error">{error}</p>
      )}
      footer={(
        <>
          <Button size="md" onClick={onClose} disabled={pending}>Cancel</Button>
          <Button variant="primary" size="md" onClick={() => onSubmit(reason.trim())} disabled={pending}>
            {asks ? (pending ? 'Sending…' : 'Send request') : (pending ? 'Installing…' : 'Install')}
          </Button>
        </>
      )}
    >
      <div className="mb-3">
        <CatalogPanel {...toolEntryPanel(kind, entry)} variant="full" folded={<Origin entry={entry} />} testId="tool-entry-panel" />
      </div>
      {agentName && <p className="text-xs text-secondary mb-2" data-testid="tool-entry-agent">For {agentName}.</p>}
      <p className="text-xs text-primary mb-3" data-testid="tool-entry-action">{actionSentence(action, agentName)}</p>
      {asks && (
        <label className="block mb-4">
          <span className="text-xs text-secondary">
            Reason<span className="text-tertiary">, optional</span>
          </span>
          <textarea
            value={reason}
            onChange={e => setReason(e.target.value)}
            rows={3}
            maxLength={REASON_MAX}
            className={`${FIELD} ${FIELD_REGULAR} ${FIELD_BORDER} mt-1`}
            data-testid="tool-entry-reason"
          />
        </label>
      )}
    </CatalogDialog>
  )
}

/** Where an entry comes from, folded: its author, its license, the change
 *  OtoDock made to it, its tags. */
export function Origin({ entry }: { entry: ToolEntry }) {
  const href = safeHref(entry.author_url ?? null)
  const note = 'patch_note' in entry && entry.patched ? entry.patch_note : null
  const tags = entry.tags ?? []
  if (!entry.author && !entry.license && !note && tags.length === 0) return null
  return (
    <ul className="space-y-0.5 text-xs text-secondary" data-testid="tool-entry-origin">
      {entry.author && (
        <li>
          By {href ? <a href={href} target="_blank" rel="noreferrer" className="underline">{entry.author}</a> : entry.author}.
        </li>
      )}
      {entry.license && <li>License: {entry.license}.</li>}
      {note && <li>{note}</li>}
      {tags.length > 0 && <li>Tags: {tags.join(', ')}.</li>}
    </ul>
  )
}
