import { Fragment, type Dispatch, type SetStateAction } from 'react'
import { LOCAL_LABEL, placePhrase, type RemoteMachine, type useRemoteMachines } from '../../api/remoteMachines'
import type { AgentInfo, LayerCapabilities, useExecutionLayers } from '../../api/agents'
import { PAIRING_SCOPE, TARGET_LOCAL, isLocalTarget } from '../../lib/placement'
import { MACHINE_STATE, machineStateWord } from '../../lib/status/machine'
import { engineLabel, hasLocalProviders, isCoding, orderedEngines, runsRemote, vendorBadge } from '../../lib/engines'
import Switch from '../../components/ui/Switch'
import { Select } from '../../components/ui/Field'
import InfoTip from '../../components/ui/InfoTip'
import { SaveState } from '../../components/ui/SettingsControls'
import type { SaveStatus } from '../../hooks/useSaveState'
import { BADGE_BASE, BADGE_TONE } from '../../components/ui/classes'

interface EngineRowsProps {
  back: (apply: (i: AgentInfo) => void) => () => void
  defaultModel: string
  executionPaths: string[]
  executionTarget: string
  isAdmin: boolean
  isReadOnly: boolean
  layers: ReturnType<typeof useExecutionLayers>['data']
  localOnlyEngines: string[]
  machines: ReturnType<typeof useRemoteMachines>['data']
  primaryEngine: LayerCapabilities | undefined
  remoteMachinesAvailable: boolean
  save: (field: string, value: unknown, revert?: () => void) => void
  setDefaultModel: Dispatch<SetStateAction<string>>
  setExecutionPath: Dispatch<SetStateAction<string>>
  setExecutionPaths: Dispatch<SetStateAction<string[]>>
  setExecutionTarget: Dispatch<SetStateAction<string>>
  setLocalOnlyEngines: Dispatch<SetStateAction<string[]>>
  stateOf: (key: string) => SaveStatus
  targetMachine: RemoteMachine | undefined
}

/** The agent's engines and, for an admin, the machine its sessions run on: two rows of the settings card. */
export function EngineRows({ back, defaultModel, executionPaths, executionTarget, isAdmin, isReadOnly, layers, localOnlyEngines, machines, primaryEngine, remoteMachinesAvailable, save, setDefaultModel, setExecutionPath, setExecutionPaths, setExecutionTarget, setLocalOnlyEngines, stateOf, targetMachine }: EngineRowsProps) {
  return (
    <>
      {/* Execution Path */}
      <div className="flex flex-col gap-3">
        <div className="flex items-center justify-between gap-3">
          <div>
            <p className="text-sm font-medium text-primary">
              AI Engines
              <InfoTip label="AI Engines">The engines this agent may run on. Each person's chats, the chats delegated from them and their own tasks use their own engine among these.</InfoTip>
              <SaveState state={stateOf('execution_paths')} />
            </p>
          </div>
        </div>
        {/* Click-to-toggle cards (like the visibility options) — full-width,
            mobile-friendly, with a provider badge per engine. The cards
            are an allowlist: a person's own account may serve any of
            them, so none is locked. The platform gate is on the DEFAULT
            engine alone (the server refuses a move of it onto an engine
            the platform pool lacks). */}
        <div className="space-y-2">
          {orderedEngines(layers).map((engine) => {
            const path = engine.name
            const badge = vendorBadge(engine)
            const label = engineLabel(engine)
            const checked = executionPaths.includes(path)
            // `!== false` so a loading list or an older proxy (field
            // absent) never shows the hint by guess.
            const configured = engine.configured !== false
            const localOnly = localOnlyEngines.includes(path)
            return (
              <Fragment key={path}>
              <button
                type="button"
                disabled={isReadOnly}
                onClick={() => {
                  let next: string[]
                  if (checked) {
                    next = executionPaths.filter(p => p !== path)
                    if (next.length === 0) return // at least one required
                  } else {
                    next = [...executionPaths, path]
                  }
                  setExecutionPaths(next)
                  setExecutionPath(next[0])
                  // Reset model if it's not available in any selected engine.
                  const allModels = next.flatMap(p => layers?.[p]?.models || [])
                  if (!allModels.some((m: { value: string }) => m.value === defaultModel)) {
                    setDefaultModel('')
                    save('default_model', '')
                  }
                  save('execution_paths', next, back((i) => {
                    setExecutionPaths(i.execution_paths || (i.execution_path ? [i.execution_path] : []))
                    setExecutionPath(i.execution_path || '')
                  }))
                }}
                className={`w-full flex items-start gap-2.5 rounded-control border px-3 py-2 text-left transition-colors ${
                  checked ? 'border-subtle bg-action-subtle' : 'border-subtle hover:bg-surface-hover'
                } ${isReadOnly ? 'cursor-not-allowed opacity-60' : 'cursor-pointer'}`}
              >
                <span className={`mt-0.5 w-4 h-4 shrink-0 rounded-sm border flex items-center justify-center ${
                  checked ? 'bg-action border-action text-action-fg' : 'border-strong'
                }`}>
                  {checked && (
                    <svg className="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={3} d="M5 13l4 4L19 7" />
                    </svg>
                  )}
                </span>
                <span className="min-w-0">
                  <span className="flex items-center gap-1.5 flex-wrap">
                    {badge && (
                      <span className="text-3xs font-semibold uppercase tracking-wide px-1.5 py-0.5 rounded-sm bg-surface-muted text-secondary">
                        {badge}
                      </span>
                    )}
                    <span className="text-sm font-medium text-primary">{label}</span>
                  </span>
                  {!isCoding(engine) && (
                    <span className="block text-xs text-tertiary mt-0.5">
                      Supporting engine: fewer tools, faster replies.
                    </span>
                  )}
                  {!configured && (
                    <span className="block text-xs text-status-warning-fg mt-0.5">
                      No platform subscription. The agent&apos;s own tasks cannot use it. People with their own account can.
                      {isAdmin ? ' Connect one in Setup, AI Engines.' : ''}
                    </span>
                  )}
                </span>
              </button>
              {/* The local-only rule, a row of its own below a checked
                  card (the card is a button): only on an engine that
                  declares a local provider, never on Claude Code's. */}
              {checked && hasLocalProviders(engine) && (
                <div className="flex items-center gap-2 pl-9 pr-2 -mt-0.5">
                  <Switch
                    checked={localOnly}
                    disabled={isReadOnly}
                    aria-labelledby={`local-only-${path}`}
                    onChange={(on) => {
                      const next = on
                        ? [...localOnlyEngines, path]
                        : localOnlyEngines.filter(p => p !== path)
                      setLocalOnlyEngines(next)
                      save('local_only_engines', next, back((i) => setLocalOnlyEngines(i.local_only_engines || [])))
                    }}
                  />
                  <span id={`local-only-${path}`} className="text-xs text-secondary">Only allow local models</span>
                  <InfoTip label="Only allow local models">On this engine the agent runs only models from a local model server. A subscription or an API key is not used here.</InfoTip>
                  <SaveState state={stateOf('local_only_engines')} />
                </div>
              )}
              </Fragment>
            )
          })}
        </div>
      </div>

      {/* Execution Target — admins only. Non-admins can't set a remote
          target (backend enforces admin + admin-paired on save), so the
          control is hidden rather than shown-then-rejected. Also hidden
          when this build ships without the remote-machines feature. */}
      {isAdmin && remoteMachinesAvailable && (
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
        <div>
          <p className="text-sm font-medium text-primary">
            Execution Target
            {runsRemote(primaryEngine) && (
              <InfoTip label="Execution Target">
                {`Where this agent runs: ${placePhrase(TARGET_LOCAL, '')} or a remote machine`}
              </InfoTip>
            )}
            <SaveState state={stateOf('execution_target')} />
          </p>
          {!runsRemote(primaryEngine) && (
            <p className="text-xs text-tertiary">
              {`This engine always runs on ${placePhrase(TARGET_LOCAL, '')}`}
            </p>
          )}
        </div>
        {/* Mobile: the select takes the full row (min-w-0 lets it shrink
            below its widest option) and the status badge wraps BELOW it;
            from sm: up the badge sits beside an auto-width select. */}
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          {!runsRemote(primaryEngine) ? (
            <span className="text-sm text-tertiary">{LOCAL_LABEL}</span>
          ) : (
            <Select
              value={executionTarget}
              onChange={e => {
                setExecutionTarget(e.target.value)
                save('execution_target', e.target.value, back((i) => setExecutionTarget(i.execution_target || TARGET_LOCAL)))
              }}
              className="sm:w-auto sm:max-w-xs"
            >
              <option value={TARGET_LOCAL}>{LOCAL_LABEL}</option>
              {(machines ?? []).filter(m => m.pairing_scope === PAIRING_SCOPE.ADMIN).map(m => (
                <option key={m.id} value={m.id}>
                  {m.status === MACHINE_STATE.ONLINE ? m.name : `${m.name}, ${machineStateWord(m.status)}`}
                </option>
              ))}
            </Select>
          )}
          {!isLocalTarget(executionTarget) && (
            <span className={`${BADGE_BASE} ${
              targetMachine?.status === MACHINE_STATE.ONLINE
                ? BADGE_TONE.success
                : BADGE_TONE.warning
            }`}>
              {targetMachine ? machineStateWord(targetMachine.status) : 'unknown'}
            </span>
          )}
        </div>
      </div>
      )}
    </>
  )
}
