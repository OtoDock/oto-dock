/**
 * The one install dialog of the community catalogs: its title, the entry's
 * panel in full with the catalog's own fields (`children`), the approval
 * box when the entry asks one, then the buttons. The agent's, the
 * department's, the app's and the tool's or skill package's installs all
 * open in it; each brings its own fields, folded lines and outcome.
 */

import type { ReactNode } from 'react'
import Dialog from '../ui/Dialog'
import { DIALOG_PANEL } from '../ui/classes'

/** The one box that approves what the entry brings, ticked as the dialog opens. */
export interface CatalogApproval {
  checked: boolean
  onChange: (checked: boolean) => void
  sentence: string
  hint: string
  testId: string
}

export default function CatalogDialog({ titleId, title, onClose, busy, testId, approval, after, footer, children }: {
  titleId: string
  title: ReactNode
  onClose: () => void
  busy?: boolean
  testId?: string
  approval?: CatalogApproval | null
  /** Between the approval and the buttons: an install's refusal. */
  after?: ReactNode
  footer: ReactNode
  children?: ReactNode
}) {
  return (
    <Dialog
      onClose={onClose}
      busy={busy}
      aria-labelledby={titleId}
      panelClassName={`${DIALOG_PANEL} p-6 max-w-lg max-h-[90vh] overflow-y-auto`}
      data-testid={testId}
    >
      <h3 id={titleId} className="text-sm font-semibold text-primary mb-3">{title}</h3>
      {children}
      {approval && (
        <div className="mb-4 space-y-1 text-xs" data-testid="catalog-approval">
          <label className="flex items-start gap-2 cursor-pointer">
            <input
              type="checkbox"
              checked={approval.checked}
              onChange={e => approval.onChange(e.target.checked)}
              className="mt-0.5 accent-action"
              data-testid={approval.testId}
            />
            <span className="text-primary font-medium">{approval.sentence}</span>
          </label>
          <p className="text-tertiary">{approval.hint}</p>
        </div>
      )}
      {after}
      <div className="flex justify-end gap-2">{footer}</div>
    </Dialog>
  )
}
