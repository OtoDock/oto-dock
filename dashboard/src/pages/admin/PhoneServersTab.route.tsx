/**
 * The route form of the admin Phone tab: who a call acts as, its PIN, the
 * tools a team line ticks, and the dialog that saves a route.
 */

import { useState, type ReactNode } from 'react'
import { IDENTITY_AGENT, useRouteMcpPreview, type PhoneRouteCreate, type RouteMode, PIN_DIGITS, isRoutePin, PHONE_INBOUND, PHONE_OUTBOUND } from '../../api/phone'
import { type AudioProvider } from '../../api/audio'
import { useAgentUsers } from '../../api/agents'
import { useTriggers, useCreateTrigger } from '../../api/triggers'
import { SettingRow, CheckboxRow } from '../../components/ui/SettingsControls'
import Switch from '../../components/ui/Switch'
import InfoTip from '../../components/ui/InfoTip'
import { useDialogs } from '../../components/ui/dialogs'
import Dialog from '../../components/ui/Dialog'
import Button from '../../components/ui/Button'
import { Input, Select } from '../../components/ui/Field'
import { BUTTON_BASE, BUTTON_SIZE, DIALOG_PANEL, FIELD, FIELD_REGULAR, FIELD_BORDER, SEGMENT } from '../../components/ui/classes'
import { endsWithoutPin, pinAllowed, IDENTITY_OPTIONS, CALLER_INFO_SHARED_ONLY, AGENT_LINE_NO_PIN, agentLineCan, agentLineReach, type PinIntent } from './PhoneServersTab.identity'

// Per-route filler toggle: the wire value is 'on'/'off' (RouteMode), the
// control is a plain switch.
function ModeToggle({ label, value, onChange }: { label: string; value: RouteMode; onChange: (v: RouteMode) => void }) {
  return <Switch aria-label={label} checked={value !== 'off'} onChange={v => onChange(v ? 'on' : 'off')} />
}

// The management tools a route run as the agent itself may tick open (the
// preview names them); every one stays off on the line until ticked. `reach`:
// what the ticked tools open to anyone who calls while the line has no PIN.
function LineTools({ offered, picked, reach, onChange }: {
  offered: { name: string; label: string }[]
  picked: string[]
  reach: string[]
  onChange: (next: string[]) => void
}) {
  if (offered.length === 0) return null
  return (
    <div className="space-y-1.5" data-testid="route-line-tools">
      <p className="text-xs font-medium text-primary">
        <span>Tools this line may use</span>
        <InfoTip label="Tools this line may use">These tools manage the platform. They stay off on this line unless you tick them.</InfoTip>
      </p>
      <p className="text-xs text-tertiary">Anyone who calls this line can use what you tick.</p>
      {offered.map(t => (
        <CheckboxRow
          key={t.name}
          id={`line-tool-${t.name}`}
          label={t.label || t.name}
          checked={picked.includes(t.name)}
          onChange={on => onChange(on ? [...picked, t.name] : picked.filter(n => n !== t.name))}
        />
      ))}
      {reach.map(said => <p key={said} className="text-xs text-status-warning-fg">Anyone who calls this line can {said}.</p>)}
    </div>
  )
}

// "Available on this line / Not on calls" — the same resolver the live
// session uses, minus processes. Re-fetched as the agent, the mode or the
// agent line's ticks change.
function McpPreview({ agent, preview }: { agent: string; preview: ReturnType<typeof useRouteMcpPreview> }) {
  const { data, isLoading, isError } = preview
  if (!agent) return null
  if (isError) return null
  if (isLoading || !data) return <p className="text-xs text-tertiary">Checking the tools on this line…</p>
  const name = (m: { name: string; label: string }) => m.label || m.name
  return (
    <div className="text-xs space-y-0.5" data-testid="route-mcp-preview">
      <p className="text-secondary">
        <span className="font-medium">Available on this line:</span>{' '}
        {data.attached.length ? data.attached.map(name).join(', ') : 'no MCP tools'}
      </p>
      {data.excluded.length > 0 && (
        <p className="text-tertiary">
          <span className="font-medium">Not on calls:</span>{' '}
          {data.excluded.map((m, i) => (
            <span key={m.name} title={m.reason}>{i > 0 ? ', ' : ''}{name(m)}</span>
          ))}
        </p>
      )}
    </div>
  )
}

const FieldLabel = ({ label, large, aside, children }: { label: string; large?: boolean; aside?: ReactNode; children: ReactNode }) => (
  <div className="mb-1">
    <label className={`${large ? 'text-sm' : 'text-xs'} font-medium text-primary`}>{label}</label>
    <InfoTip label={label}>{children}</InfoTip>
    {aside}
  </div>
)

function RouteModal({
  route, agents, sharedOnlyAgents, languages, servers, providers, onSave, onClose, saving, error,
}: {
  route: PhoneRouteCreate & { id?: string; pin_configured?: boolean }
  agents: string[]
  /** The agents whose mode is Shared only, from the list the tab loads. */
  sharedOnlyAgents: string[]
  languages: string[]
  servers: { id: number; name: string; adapter_type?: string }[]
  providers: AudioProvider[]
  onSave: (data: PhoneRouteCreate & { id?: string }, pin: PinIntent, acknowledged: boolean) => void
  onClose: () => void
  saving: boolean
  /** Why the last save failed: the editor stays open with it. */
  error: string
}) {
  const dialogs = useDialogs()
  const [form, setForm] = useState(route)
  const selectedServerAdapter = servers.find(sv => sv.id === form.phone_server_id)?.adapter_type
  const set = (field: string, value: unknown) => setForm(prev => ({ ...prev, [field]: value }))
  // Candidates for a user-tied route: the users attached to the agent (a
  // platform admin qualifies too — the server accepts any admin sub; the
  // currently tied sub stays selectable while editing).
  const { data: agentUsers } = useAgentUsers(form.identity_mode === 'user' ? form.agent : '')
  const lineTools = form.line_tools ?? []
  const preview = useRouteMcpPreview(form.agent, form.identity_mode, lineTools)
  const userChoices = (agentUsers || []).slice()
  if (form.identity_user_sub && !userChoices.some(u => u.sub === form.identity_user_sub)) {
    userChoices.push({ sub: form.identity_user_sub, name: form.identity_user_sub, email: '', role: '' })
  }
  // PIN state lives OUTSIDE `form`: the value is added to the save request
  // at the last moment, and extra keys would false-positive the dirty-close
  // guard (it compares `form` with the row).
  const hasPin = !!route.pin_configured
  const [pinEnabled, setPinEnabled] = useState(hasPin)
  const [pinValue, setPinValue] = useState('')
  const pinDirty = pinEnabled !== hasPin || pinValue !== ''
  const pinFits = pinAllowed(form)
  const pinValid =
    !pinFits || !pinEnabled
    || isRoutePin(pinValue) || (hasPin && pinValue === '')
  const { data: agentTriggers } = useTriggers({ agent: form.agent, scope: 'agent' })
  const createTrigger = useCreateTrigger()
  const [showCreateTrigger, setShowCreateTrigger] = useState(false)
  const [newTriggerName, setNewTriggerName] = useState('')

  const sttProviders = providers.filter(p => p.provider_type === 'stt' && p.enabled_for_calls)
  const ttsProviders = providers.filter(p => p.provider_type === 'tts' && p.enabled_for_calls)

  const handleCreateTrigger = () => {
    const name = newTriggerName.trim()
    if (!name || !form.agent) return
    createTrigger.mutate(
      {
        name, scope: 'agent', agent: form.agent,
        notify: { enabled: true, severity: 'info', title: 'Phone route trigger: {{phone}}', body: 'Inbound call landed via phone route binding. DID: {{did}}.', target_scope: 'agent' },
        enabled: true,
      },
      { onSuccess: (created) => { set('trigger_slug', created.slug); setNewTriggerName(''); setShowCreateTrigger(false) } },
    )
  }

  const identityValid = form.identity_mode !== 'user' || !!form.identity_user_sub
  const canSave = !saving && !!form.agent && !!form.phone_server_id && pinValid && identityValid

  // Backdrop click closes the modal; unsaved edits get a confirm first.
  const dirty = JSON.stringify(form) !== JSON.stringify(route) || pinDirty
  const requestClose = async () => {
    if (!dirty || await dialogs.confirm({ title: 'Discard the unsaved changes?', confirmLabel: 'Discard', tone: 'danger' })) onClose()
  }

  // A user-mode or agent-mode inbound route saved without a PIN is an
  // explicit choice: the admin confirms it in words and the request carries
  // the acknowledgement (the server refuses the save without it).
  const pin: PinIntent = { dirty: pinDirty, enabled: pinEnabled, value: pinValue }
  const noPin = endsWithoutPin(form, pin, hasPin)
  const save = async () => {
    if (noPin) {
      let body: ReactNode
      if (form.identity_mode === IDENTITY_AGENT) {
        body = (
          <>
            <p>{AGENT_LINE_NO_PIN}</p>
            <ul className="list-disc pl-5 mt-1 space-y-0.5">
              {agentLineCan(lineTools).map(can => <li key={can}>{can}</li>)}
            </ul>
          </>
        )
      } else {
        const picked = userChoices.find(u => u.sub === form.identity_user_sub)
        const who = picked && picked.sub !== picked.name
          ? (picked.name || picked.email || picked.sub)
          : `the tied user (${form.identity_user_sub})`
        body = `Anyone who calls this line acts as ${who}, with all their tools and credentials.`
      }
      if (!(await dialogs.confirm({
        title: 'Save without a PIN?',
        body,
        confirmLabel: 'Save without a PIN',
        tone: 'danger',
      }))) return
    }
    // The ticks belong to the agent's own line alone.
    onSave(form.identity_mode === IDENTITY_AGENT ? form : { ...form, line_tools: [] }, pin, noPin)
  }

  return (
    <Dialog
      onClose={() => { void requestClose() }}
      busy={saving}
      aria-labelledby="route-modal-title"
      panelClassName={`${DIALOG_PANEL} max-w-lg`}
    >
        <div className="p-5 space-y-4">
          <h3 id="route-modal-title" className="text-base font-semibold text-primary">{form.id ? 'Edit Route' : 'New Route'}</h3>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label className="block text-xs font-medium text-primary mb-1">Name</label>
              <Input value={form.name} onChange={e => set('name', e.target.value)} placeholder="e.g., Main Line" />
            </div>
            <div>
              <label className="block text-xs font-medium text-primary mb-1">Direction</label>
              <div role="group" aria-label="Direction" className="flex gap-2">
                {([PHONE_INBOUND, PHONE_OUTBOUND] as const).map(d => (
                  <button key={d} type="button" onClick={() => set('direction', d)} aria-pressed={form.direction === d}
                    className={`${BUTTON_BASE} ${BUTTON_SIZE.sm} flex-1 ${form.direction === d ? SEGMENT.on : SEGMENT.off}`}>{d}</button>
                ))}
              </div>
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label className="block text-xs font-medium text-primary mb-1">Agent</label>
              <Select value={form.agent} onChange={e => set('agent', e.target.value)}>
                <option value="">Select an agent</option>
                {agents.map(a => <option key={a} value={a}>{a}</option>)}
              </Select>
            </div>
            <div>
              <label className="block text-xs font-medium text-primary mb-1">Language</label>
              <Select value={form.language} onChange={e => set('language', e.target.value)}>
                {languages.map(l => <option key={l} value={l}>{l.toUpperCase()}</option>)}
                {languages.length === 0 && <option value="en">EN</option>}
              </Select>
            </div>
          </div>

          <SettingRow label="Detect the caller's language"
            info="The greeting plays in the language above. The caller's first words then pick the language for the rest of the call. This needs a voice for that language on the line. Off: every call runs in the language above.">
            <Switch aria-label="Detect the caller's language" checked={form.language_detect ?? false} onChange={v => set('language_detect', v)} />
          </SettingRow>

          <div>
            <label className="block text-xs font-medium text-primary mb-1">Phone Server</label>
            <Select value={form.phone_server_id ?? ''} onChange={e => set('phone_server_id', e.target.value ? Number(e.target.value) : null)}>
              <option value="">Select a server</option>
              {servers.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
            </Select>
            {servers.length === 0 && <p className="text-xs text-status-warning-fg mt-1">Add a phone server first, under Phone Servers above.</p>}
          </div>

          <div className="border border-subtle rounded-card p-3 space-y-3">
            <div>
              <span className="text-sm font-medium text-primary">Caller identity</span>
              <p className="text-xs text-tertiary mt-0.5">Who the agent is talking to on this line, and what the call may touch.</p>
            </div>
            <div className="space-y-1.5" role="radiogroup" aria-label="Caller identity">
              {IDENTITY_OPTIONS.map(o => {
                const showHint = !!o.hint && (!o.hintWhenChosen || form.identity_mode === o.value)
                return (
                  <div key={o.value} className="relative flex items-start gap-2 text-sm text-primary">
                    <input type="radio" id={`identity-${o.value}`} name="identity_mode" value={o.value} checked={form.identity_mode === o.value}
                      aria-describedby={showHint ? `identity-${o.value}-hint` : undefined} onChange={() => set('identity_mode', o.value)} className="mt-0.5 cursor-pointer" />
                    <div className="min-w-0">
                      <label htmlFor={`identity-${o.value}`} className="font-medium cursor-pointer after:absolute after:inset-0">{o.label}</label>
                      <span className="relative z-10"><InfoTip label={o.label}>
                        {o.value === 'caller' && sharedOnlyAgents.includes(form.agent) ? CALLER_INFO_SHARED_ONLY : o.info}
                      </InfoTip></span>
                      {showHint && <span id={`identity-${o.value}-hint`} className="block text-xs text-tertiary">{o.hint}</span>}
                    </div>
                  </div>
                )
              })}
            </div>
            {form.identity_mode === 'user' ? (
              <div>
                <label className="block text-xs font-medium text-primary mb-1">Platform user</label>
                <Select value={form.identity_user_sub ?? ''} onChange={e => set('identity_user_sub', e.target.value || null)}
                  aria-label="Platform user">
                  <option value="">Select a user</option>
                  {userChoices.map(u => <option key={u.sub} value={u.sub}>{u.name || u.email || u.sub}{u.role ? ` (${u.role})` : ''}</option>)}
                </Select>
                <p className="text-xs text-status-warning-fg mt-1">
                  {form.direction === PHONE_INBOUND
                    ? 'Require a PIN below. Without one, anyone who calls this number acts as that user.'
                    : 'Whoever answers a call on this line acts as that user. Require a PIN below so they enter it first. Use this line for calls to your own phone.'}
                </p>
              </div>
            ) : form.identity_mode === IDENTITY_AGENT ? (
              <LineTools
                offered={preview.data?.line_tools_offered ?? []}
                picked={lineTools}
                reach={noPin ? agentLineReach(lineTools) : []}
                onChange={v => set('line_tools', v)}
              />
            ) : (
              <SettingRow label="Remember callers" info="Keep each caller's notes between calls">
                <Switch aria-label="Remember callers" checked={form.remember_callers} onChange={v => set('remember_callers', v)} />
              </SettingRow>
            )}
            <McpPreview agent={form.agent} preview={preview} />
          </div>

          {/* The PIN: every inbound route, and an outbound route tied to a
              user (the person who answers enters it before the agent
              speaks). A stored PIN on a form that no longer allows one stays
              visible in its removal state, and the save removes it first. */}
          {(pinFits || hasPin) && (
            <div className="border border-subtle rounded-card p-3 space-y-2">
              <div className="flex items-start justify-between gap-3">
                <div>
                  <span className="text-sm font-medium text-primary">Require a PIN</span>
                  <InfoTip label="Require a PIN">
                    {form.direction === PHONE_INBOUND
                      ? 'Every caller must enter this code on the keypad before the agent answers. This includes people you know.'
                      : 'The person who answers must enter this code on the keypad before the agent speaks. A Twilio line hears every keypress. An Asterisk line needs its AMI event listener connected, or it hears only in-band tones.'}
                  </InfoTip>
                  {hasPin && <span className="text-xs text-status-success-fg ml-1.5">Set</span>}
                </div>
                {pinFits && <Switch aria-label="Require a PIN" checked={pinEnabled} onChange={setPinEnabled} />}
              </div>
              {pinFits && pinEnabled && (
                <div>
                  <Input
                    type="password" inputMode="numeric" autoComplete="off" maxLength={PIN_DIGITS}
                    value={pinValue}
                    onChange={e => setPinValue(e.target.value.replace(/\D/g, ''))}
                    className="max-w-40 font-mono tracking-widest"
                    placeholder={hasPin ? '••••••' : `${PIN_DIGITS} digits`}
                  />
                  <p className="text-xs text-tertiary mt-1">
                    {hasPin
                      ? 'Leave empty to keep the current PIN, or type a new one to replace it.'
                      : `Enter ${PIN_DIGITS} digits. The person presses pound (#) after the code.`}
                  </p>
                </div>
              )}
              {hasPin && (!pinFits || !pinEnabled) && (
                <p className="text-xs text-status-warning-fg">The PIN will be removed when you save.</p>
              )}
            </div>
          )}

          {form.direction === PHONE_INBOUND && (
            <>
              <div>
                <FieldLabel label="DID, the inbound number">The number the PBX sends to this route. The phone server links it to the route's AudioSocket UUID.</FieldLabel>
                <Input value={form.did} onChange={e => set('did', e.target.value)}
                  className="font-mono"
                  placeholder="+302101234567" />
              </div>
              <div>
                <label className="block text-xs font-medium text-primary mb-1">Greeting</label>
                <textarea value={form.greeting} onChange={e => set('greeting', e.target.value)} rows={2}
                  className={`${FIELD} ${FIELD_REGULAR} ${FIELD_BORDER} resize-y`}
                  placeholder="TTS greeting text. Leave empty for the default." />
              </div>
            </>
          )}

          {form.direction === PHONE_OUTBOUND && (
            <div>
              <label className="block text-xs font-medium text-primary mb-1">Caller ID</label>
              <Input value={form.ami_caller_id} onChange={e => set('ami_caller_id', e.target.value)} placeholder='"Company" <+1234567890>' />
            </div>
          )}

          <div>
            <FieldLabel label="Transfer targets">The colleagues the agent may transfer the caller to, by name. These are the only numbers it ever dials. Inbound and outbound calls transfer.</FieldLabel>
            <p className="text-xs text-tertiary mb-1">Use a FreePBX extension or a number your outbound routes understand.</p>
            <div className="space-y-2" data-testid="transfer-targets">
              {/* Wraps on a phone: the number takes its own row below 640 px. */}
              {(form.transfer_targets ?? []).map((t, i) => (
                <div key={i} className="flex flex-wrap gap-2">
                  <Input value={t.label} aria-label={`Transfer target ${i + 1} name`}
                    onChange={e => set('transfer_targets', (form.transfer_targets ?? []).map((x, j) => j === i ? { ...x, label: e.target.value } : x))}
                    className="flex-1 min-w-[10rem]" placeholder="Name, e.g. Reception" />
                  <Input value={t.number} aria-label={`Transfer target ${i + 1} number`}
                    onChange={e => set('transfer_targets', (form.transfer_targets ?? []).map((x, j) => j === i ? { ...x, number: e.target.value } : x))}
                    className="sm:w-40 font-mono" placeholder="200 or +30210…" />
                  <button type="button" aria-label={`Remove transfer target ${i + 1}`}
                    onClick={() => set('transfer_targets', (form.transfer_targets ?? []).filter((_, j) => j !== i))}
                    className="px-2 text-xs text-secondary hover:text-status-danger-fg">Remove</button>
                </div>
              ))}
              <Button
                size="xs"
                type="button"
                onClick={() => set('transfer_targets', [...(form.transfer_targets ?? []), { label: '', number: '' }])}
                disabled={(form.transfer_targets ?? []).length >= 20}
              >
                + Add target
              </Button>
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <SettingRow label="Backchannel" info="Active-listening sounds while the caller talks">
              <ModeToggle label="Backchannel" value={form.backchannel_mode} onChange={v => set('backchannel_mode', v)} />
            </SettingRow>
            <SettingRow label="Thinking filler" info="Plays only when the answer is slow to start">
              <ModeToggle label="Thinking filler" value={form.thinking_filler_mode} onChange={v => set('thinking_filler_mode', v)} />
            </SettingRow>
          </div>

          <div>
            <FieldLabel label="Background Ambience">A soft ambient bed played through the whole call so the line never goes dead-quiet.</FieldLabel>
            <Select value={form.background_sound || 'off'} onChange={e => set('background_sound', e.target.value as PhoneRouteCreate['background_sound'])}>
              <option value="off">Off</option>
              <option value="call_center">Call center</option>
              <option value="office">Office</option>
              <option value="city">City street</option>
              <option value="nature">Nature in a park</option>
            </Select>
          </div>

          <div>
            <FieldLabel label="Route-Specific Context">Additional instructions appended to the base call context for this route only.</FieldLabel>
            <textarea value={form.phone_context_override} onChange={e => set('phone_context_override', e.target.value)} rows={2}
              className={`${FIELD} ${FIELD_REGULAR} ${FIELD_BORDER} resize-y`}
              placeholder="e.g., Always speak formally on this line" />
          </div>

          <div>
            <FieldLabel label="Bound Trigger">When set, inbound calls bring <code>{'${trigger.*}'}</code> values, such as the caller's phone and the DID. The agent's <code>agent_context</code> blocks read them. The trigger only gives the link a name. It does not run its task on the call.</FieldLabel>
            <div className="flex gap-2">
              <Select value={form.trigger_slug || ''} onChange={e => set('trigger_slug', e.target.value || null)}
                className="flex-1">
                <option value="">None</option>
                {(agentTriggers || []).map(t => <option key={t.slug} value={t.slug}>{t.name} ({t.slug})</option>)}
              </Select>
              <Button
                size="xs"
                className="shrink-0"
                type="button"
                onClick={() => setShowCreateTrigger(v => !v)}
                disabled={!form.agent}
                title="Create a new context-profile trigger for this agent"
              >+ New</Button>
            </div>
            {showCreateTrigger && (
              <div className="mt-2 p-3 border border-subtle rounded-card space-y-2">
                <p className="text-xs text-tertiary">Creates a trigger for this agent, with no webhook action. It only names the link between this route and the <code>{'${trigger.*}'}</code> values.</p>
                <div className="flex gap-2">
                  <Input autoFocus value={newTriggerName} onChange={e => setNewTriggerName(e.target.value)}
                    onKeyDown={e => { if (e.key === 'Enter') handleCreateTrigger() }} placeholder="e.g., Support call"
                    className="flex-1" />
                  <Button
                    variant="primary"
                    size="xs"
                    type="button"
                    onClick={handleCreateTrigger}
                    disabled={!newTriggerName.trim() || createTrigger.isPending}
                  >
                    {createTrigger.isPending ? 'Creating...' : 'Create'}
                  </Button>
                </div>
                {createTrigger.error && <p className="text-xs text-status-danger-fg">{(createTrigger.error as Error).message}</p>}
              </div>
            )}
          </div>

          {/* Blank by default: the provider overrides, a voice for this
              route alone, and the Asterisk plumbing (a Twilio server
              matches by DID and dials by REST, so its lines never show
              the three Asterisk fields). */}
          <details className="group" data-testid="route-advanced">
            <summary className="text-xs text-tertiary cursor-pointer select-none hover:text-primary">
              Advanced
            </summary>
            <div className="mt-2 space-y-3">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label className="block text-xs font-medium text-primary mb-1">STT Provider</label>
                  <Select value={form.stt_provider_id ?? ''} onChange={e => set('stt_provider_id', e.target.value ? Number(e.target.value) : null)}>
                    <option value="">Use the default</option>
                    {sttProviders.map(p => <option key={p.id} value={p.id}>{p.label}</option>)}
                  </Select>
                </div>
                <div>
                  <label className="block text-xs font-medium text-primary mb-1">TTS Provider</label>
                  <Select value={form.tts_provider_id ?? ''} onChange={e => set('tts_provider_id', e.target.value ? Number(e.target.value) : null)}>
                    <option value="">Use the default</option>
                    {ttsProviders.map(p => <option key={p.id} value={p.id}>{p.label}</option>)}
                  </Select>
                </div>
              </div>
              <div>
                <FieldLabel label="Voice">A voice id from the TTS provider's library, for this route only.</FieldLabel>
                <Input value={form.voice_id ?? ''} aria-label="Voice id"
                  onChange={e => set('voice_id', e.target.value.replace(/\s+/g, ''))}
                  className="font-mono"
                  placeholder="The provider's voice for the language" />
                <p className="mt-1 text-xs text-tertiary">Needs the phone server of 1.8.0 or later.</p>
              </div>
              {form.direction === PHONE_OUTBOUND && selectedServerAdapter !== 'twilio' && (
                <>
                  <div>
                    <FieldLabel label="Outbound Dial Prefix">Digits dialled before the number to pick a trunk, with a matching FreePBX outbound route.</FieldLabel>
                    <Input value={form.dial_prefix} onChange={e => set('dial_prefix', e.target.value)} placeholder="(e.g. 81)" />
                    <p className="mt-1 text-xs text-tertiary">Blank: your default routing.</p>
                  </div>
                  <div>
                    <label className="block text-xs font-medium text-primary mb-1">Dialplan Context</label>
                    <Input value={form.ami_outbound_context} onChange={e => set('ami_outbound_context', e.target.value)} placeholder="oto-audiosocket-outbound" />
                    <p className="mt-1 text-xs text-tertiary">Blank unless you changed the installed dialplan.</p>
                  </div>
                </>
              )}
              {form.direction === PHONE_INBOUND && selectedServerAdapter !== 'twilio' && (
                <div>
                  <label className="block text-xs font-medium text-primary mb-1">AudioSocket UUID</label>
                  <Input value={form.audiosocket_uuid || ''} onChange={e => set('audiosocket_uuid', e.target.value || null)}
                    className="font-mono"
                    placeholder="Filled in when you save" />
                  <p className="mt-1 text-xs text-tertiary">Filled in when you save. Set it only to reuse the UUID your dialplan already uses.</p>
                </div>
              )}
            </div>
          </details>

          <div className="flex items-center gap-2">
            <Switch aria-labelledby="route-enabled-label" checked={form.enabled} onChange={v => set('enabled', v)} />
            <span id="route-enabled-label" className="text-sm text-primary">Enabled</span>
          </div>

          {error && <p role="alert" className="text-xs text-status-danger-fg">{error}</p>}
          <div className="flex justify-end gap-2 pt-2 border-t border-subtle">
            <Button onClick={onClose} disabled={saving} className="px-4">Cancel</Button>
            <Button variant="primary" onClick={() => { void save() }} disabled={!canSave} className="px-4">
              {saving ? 'Saving…' : 'Save'}
            </Button>
          </div>
        </div>
    </Dialog>
  )
}

export { FieldLabel, RouteModal }
