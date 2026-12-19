/**
 * The settings pages' shared pieces: the save indication, the badge and
 * the role chip, the collapsible section card and the two row shapes. A
 * row's label stands alone; `description` is the one visible hint (a
 * cost, a risk, a restart, who else is affected) and `info` the longer
 * text behind the InfoTip beside the label. Pure presentational
 * components, no data fetching.
 */

import { useId, useState, type ReactNode } from 'react'

import type { SaveStatus } from '../../hooks/useSaveState'
import { BADGE_BASE, BADGE_TONE } from './classes'
import CollapsedCard from './CollapsedCard'
import InfoTip from './InfoTip'

/** The state `useSaveState` keeps for one field. The region is always
 *  mounted and empty at rest: a live region that mounts with its text is
 *  often not announced. Never inside a `<label>`, whose control would take
 *  the word into its name. `besideButton`: a Save button that says
 *  Saving… itself, so only Saved shows here. */
export function SaveState({ state, besideButton = false }: { state: SaveStatus; besideButton?: boolean }) {
  const saving = state === 'saving' && !besideButton
  const saved = state === 'saved'
  return (
    <span
      role="status"
      className={`${saving || saved ? 'ml-2 ' : ''}inline-flex items-center gap-1 text-xs font-medium ${saved ? 'text-status-success-fg' : 'text-secondary'}`}
    >
      {saving && 'Saving…'}
      {saved && (
        <>
          <svg className="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2.5} d="M5 13l4 4L19 7" />
          </svg>
          Saved
        </>
      )}
    </span>
  )
}

type BadgeTone = keyof typeof BADGE_TONE

/** A badge: a short word in one tone. `info` is what it means, behind an
 *  info button beside it that a tap opens, never a hover title. The button
 *  is named by the badge's word, or by `infoLabel` where the word is not
 *  plain text or repeats down a page (each row's button names its row).
 *  `className` adds to the badge itself (a margin, a smaller size). */
export function Badge({ children, variant = 'neutral', info, infoLabel, className, testId }: {
  children: ReactNode
  variant?: BadgeTone
  info?: ReactNode
  infoLabel?: string
  className?: string
  testId?: string
}) {
  const badge = (
    <span className={`${BADGE_BASE} ${BADGE_TONE[variant]}${className ? ` ${className}` : ''}`} data-testid={testId}>
      {children}
    </span>
  )
  if (!info) return badge
  return (
    <span className="inline-flex items-center">
      {badge}
      <InfoTip label={infoLabel ?? String(children)}>{info}</InfoTip>
    </span>
  )
}

/** A role's chip: one quiet tone for every role, so the word alone says the
 *  role and no role wears a status or an accent. `small` is the agents
 *  popover's chip beside an agent's name. */
export function RoleChip({ children, small = false, className }: { children: ReactNode; small?: boolean; className?: string }) {
  if (small) {
    return <span className={`px-1 py-px rounded-sm text-3xs font-medium leading-none ${BADGE_TONE.neutral}`}>{children}</span>
  }
  return <Badge className={className}>{children}</Badge>
}

/** A settings group that folds: the collapsed card, its title as the header. */
export function SectionCard({ title, children, defaultOpen = true }: { title: string; children: React.ReactNode; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(defaultOpen)
  return (
    <CollapsedCard
      open={open}
      onToggle={() => setOpen(!open)}
      header={<h3 className="text-sm font-semibold text-primary">{title}</h3>}
      buttonClassName="p-4"
      bodyClassName="px-4 pb-4 space-y-4"
    >
      {children}
    </CollapsedCard>
  )
}

// A label's info button never starts a line alone. Chromium breaks before an
// inline button whatever white-space holds around it, so the label keeps room
// for the button as its own end padding, which wraps with its last word, and
// the button is pulled back over that room by as much: it takes no width on
// the line and always sits where the label ended.
const LABEL_TIP_ROOM = 'pr-6'
const TIP_OVER_ROOM = '-ml-6'

/** Label and hint on the left, the control on the right. The label keeps
 *  at least 40 percent of the row, and the control gives way first: a wide
 *  select shows less of its value before the label wraps word by word. */
export function SettingRow({ label, description, info, save, htmlFor, labelId, children }: {
  label: string
  /** The one visible hint, one short sentence. */
  description?: ReactNode
  /** The longer text, behind the info button. */
  info?: ReactNode
  /** The row's save state (`useSaveState().stateOf(key)`), shown after
   *  the label and its info button. */
  save?: SaveStatus
  htmlFor?: string
  /** For a Switch's `aria-labelledby`. */
  labelId?: string
  children: ReactNode
}) {
  return (
    <div className="flex items-center justify-between gap-4">
      <div className="flex-1 min-w-[40%] break-words">
        <p className="text-sm font-medium text-primary">
          <label id={labelId} htmlFor={htmlFor} className={info ? LABEL_TIP_ROOM : undefined}>{label}</label>
          {info && <span className={TIP_OVER_ROOM}><InfoTip label={label}>{info}</InfoTip></span>}
          {save !== undefined && <SaveState state={save} />}
        </p>
        {description && <p className="text-xs text-tertiary">{description}</p>}
      </div>
      <div className="flex items-center gap-2 min-w-0 max-w-[60%]">{children}</div>
    </div>
  )
}

/** A checkbox on the left, its label, info button and hint beside it. The
 *  label is stretched over the row, so a tap anywhere on it toggles the box
 *  (the hint too); the info button sits above that layer and never does. */
export function CheckboxRow({ label, description, info, save, checked, onChange, disabled, id }: {
  label: string
  description?: ReactNode
  info?: ReactNode
  save?: SaveStatus
  checked: boolean
  onChange: (next: boolean) => void
  disabled?: boolean
  id?: string
}) {
  const autoId = useId()
  const inputId = id ?? autoId
  const hintId = `${inputId}-hint`
  return (
    <div className="relative flex items-start gap-3">
      <input
        id={inputId}
        type="checkbox"
        checked={checked}
        disabled={disabled}
        aria-describedby={description ? hintId : undefined}
        onChange={(e) => onChange(e.target.checked)}
        className="mt-0.5 h-4 w-4 shrink-0 cursor-pointer accent-action rounded-control disabled:cursor-not-allowed"
      />
      <div className="min-w-0 break-words">
        <p className="text-sm font-medium text-primary">
          <label htmlFor={inputId} className={`${info ? `${LABEL_TIP_ROOM} ` : ''}after:absolute after:inset-0 ${disabled ? 'cursor-not-allowed after:cursor-not-allowed' : 'cursor-pointer after:cursor-pointer'}`}>{label}</label>
          {info && <span className={`relative z-10 ${TIP_OVER_ROOM}`}><InfoTip label={label}>{info}</InfoTip></span>}
          {save !== undefined && <SaveState state={save} />}
        </p>
        {description && <p id={hintId} className="text-xs text-tertiary">{description}</p>}
      </div>
    </div>
  )
}
