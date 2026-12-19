import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { buildOpenTarget } from '../../lib/openTarget'
import {
  useKeptPersonaText,
  usePersona,
  useSetPersonaWeekly,
  type AgentPersona,
  type KeptPersonaText,
} from '../../api/communityAgents'
import Button from '../../components/ui/Button'
import Dialog from '../../components/ui/Dialog'
import InfoTip from '../../components/ui/InfoTip'
import Switch from '../../components/ui/Switch'
import Difference from '../../components/ui/Difference'
import Pre from '../../components/ui/Pre'
import { DIALOG_PANEL } from '../../components/ui/classes'
import { toastError } from '../../lib/http/apiJson'
import { keptLabel, partLine } from '../../lib/persona'

export const PERSONA_LABEL = 'Persona'
/** The persona's dialogs: the standard panel, wide enough for a persona's lines. */
export const PERSONA_PANEL = `${DIALOG_PANEL} max-w-2xl`
export const PERSONA_HINT = "The agent reads the community's text first, then your own instructions. "
  + "Only an update changes the community's text. Your own instructions are the file agent.md."
export const EARLIER_LABEL = 'Earlier versions'
/** Opens the earlier versions past the newest one, and closes them. */
export const SHOW_OLDER = 'Show older'
export const HIDE_OLDER = 'Hide older'
/** The per-agent switch of the weekly update, and its one line. */
export const WEEKLY_LABEL = 'Update this agent automatically'
export const WEEKLY_HELP = 'Once a week, OtoDock updates this agent to its new version. '
  + 'It never overwrites what your team changed.'
/** The managers' own part: the file agent.md, opened where it is edited. */
export const OWN_LABEL = 'Your own instructions'
export const OWN_OPEN = 'Open'
export const OWN_FILE = 'config/agent.md'

/** The persona's row under the Template row: the community's part, read
 *  only, and its earlier versions. A manager's and an admin's, as `config/`
 *  is. */
export function PersonaRow({ name }: { name: string }) {
  const persona = usePersona(name)
  const [showPart, setShowPart] = useState(false)
  const [keptId, setKeptId] = useState<number | null>(null)
  const p = persona.data
  if (!p || p.parts !== 'two') return null
  return (
    <div className="flex flex-col gap-2" data-testid="persona-row">
      <p className="text-sm font-medium text-primary">
        {PERSONA_LABEL}
        <InfoTip label={PERSONA_LABEL}>{PERSONA_HINT}</InfoTip>
      </p>
      <PersonaLines persona={p} onShow={() => setShowPart(true)} />
      <OwnLine name={name} />
      <WeeklySwitch name={name} on={p.weekly} />
      {p.kept.length > 0 && (
        <KeptList kept={p.kept} onShow={setKeptId} />
      )}
      {showPart && p.community !== null && (
        <Dialog onClose={() => setShowPart(false)} title={partLine(p.version)} panelClassName={PERSONA_PANEL}
          data-testid="persona-part-dialog">
          <div className="px-5 py-4 text-xs"><Pre>{p.community}</Pre></div>
        </Dialog>
      )}
      {keptId !== null && <KeptDialog name={name} id={keptId} onClose={() => setKeptId(null)} />}
    </div>
  )
}

function WeeklySwitch({ name, on }: { name: string; on: boolean }) {
  const setWeekly = useSetPersonaWeekly()
  return (
    <div className="text-xs text-secondary" data-testid="persona-weekly">
      <div className="flex items-center gap-2">
        <Switch aria-label={WEEKLY_LABEL} aria-describedby={`persona-weekly-help-${name}`} checked={on}
          disabled={setWeekly.isPending}
          onChange={(next) => {
            setWeekly.mutateAsync({ agent_slug: name, on: next }).catch(toastError('The setting was not saved'))
          }} />
        <span>{WEEKLY_LABEL}</span>
      </div>
      <p id={`persona-weekly-help-${name}`} className="mt-1 text-tertiary" data-testid="persona-weekly-help">
        {WEEKLY_HELP}
      </p>
    </div>
  )
}

/** The managers' own part, opened in the agent's files where it is edited
 *  (the address `buildOpenTarget` builds for a file). */
function OwnLine({ name }: { name: string }) {
  const navigate = useNavigate()
  const open = () => {
    const target = buildOpenTarget({ kind: 'file', path: OWN_FILE }, name)
    if (!('error' in target)) navigate(target.path)
  }
  return (
    <p className="flex flex-wrap items-center gap-2 text-xs text-secondary" data-testid="persona-own">
      <span>{OWN_LABEL}</span>
      <Button size="xs" onClick={open} data-testid="persona-own-open">{OWN_OPEN}</Button>
    </p>
  )
}

function PersonaLines({ persona, onShow }: { persona: AgentPersona; onShow: () => void }) {
  return (
    <div className="text-xs text-secondary space-y-1">
      <p className="flex flex-wrap items-center gap-2">
        <span>{partLine(persona.version)}</span>
        <Button size="xs" onClick={onShow} data-testid="persona-show">Show</Button>
      </p>
    </div>
  )
}

/** The newest earlier text, and the older ones behind "Show older". */
function KeptList({ kept, onShow }: {
  kept: KeptPersonaText[]
  onShow: (id: number) => void
}) {
  const [older, setOlder] = useState(false)
  const shown = older ? kept : kept.slice(0, 1)
  return (
    <div className="text-xs" data-testid="persona-kept">
      <p className="font-medium text-secondary mb-1">{EARLIER_LABEL}</p>
      <ul className="space-y-1 text-secondary">
        {shown.map(k => (
          <li key={k.id} className="flex flex-wrap items-center gap-2" data-testid="persona-kept-row">
            <span>{keptLabel(k)}</span>
            <Button size="xs" onClick={() => onShow(k.id)}>Show</Button>
          </li>
        ))}
      </ul>
      {kept.length > 1 && (
        <Button size="xs" variant="ghost" className="mt-1" onClick={() => setOlder(open => !open)}
          aria-expanded={older} data-testid="persona-kept-older">
          {older ? HIDE_OLDER : SHOW_OLDER}
        </Button>
      )}
    </div>
  )
}

function KeptDialog({ name, id, onClose }: { name: string; id: number; onClose: () => void }) {
  const kept = useKeptPersonaText(name, id)
  const [showDiff, setShowDiff] = useState(false)
  const k = kept.data
  return (
    <Dialog onClose={onClose} title={k ? keptLabel(k) : EARLIER_LABEL} panelClassName={PERSONA_PANEL}
      data-testid="persona-kept-dialog">
      <div className="px-5 py-4 text-xs space-y-3">
        {k && <Pre>{k.text}</Pre>}
        {k && k.diff.length > 0 && (
          <>
            {/* The button stays, so the keyboard's focus stays on it. */}
            <Button size="xs" onClick={() => setShowDiff((open) => !open)} aria-expanded={showDiff}>
              {showDiff ? 'Hide what changed' : 'Show what changed'}
            </Button>
            {showDiff && <Difference chunks={k.diff} whole />}
          </>
        )}
      </div>
    </Dialog>
  )
}
