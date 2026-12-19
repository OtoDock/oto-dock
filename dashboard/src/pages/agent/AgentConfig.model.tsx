import type { Dispatch, SetStateAction } from 'react'
import type { AgentInfo } from '../../api/agents'
import type { LayerModelOption } from '../../api/engineDescriptor'
import { tierMarkText, tierTitle } from '../../lib/models/tiers'
import { effortLabel } from '../../lib/engines/effort'
import { Select } from '../../components/ui/Field'
import InfoTip from '../../components/ui/InfoTip'
import { SaveState } from '../../components/ui/SettingsControls'
import type { SaveStatus } from '../../hooks/useSaveState'

interface ModelRowsProps {
  autoModel: LayerModelOption | { value: string; label: string } | undefined
  back: (apply: (i: AgentInfo) => void) => () => void
  defaultExecutionMode: '' | 'interactive' | '-p'
  defaultModel: string
  defaultModelIsCliLayer: boolean
  interactiveTerminalEnabled: boolean
  modelGroups: { path: string; label: string; models: LayerModelOption[] }[]
  offeredEfforts: string[]
  save: (field: string, value: unknown, revert?: () => void) => void
  setDefaultEffort: Dispatch<SetStateAction<string>>
  setDefaultExecutionMode: Dispatch<SetStateAction<'' | 'interactive' | '-p'>>
  setDefaultModel: Dispatch<SetStateAction<string>>
  shownEffort: string
  stateOf: (key: string) => SaveStatus
}

/** The agent's default model, its default session mode and its default effort: rows of the settings card. */
export function ModelRows({ autoModel, back, defaultExecutionMode, defaultModel, defaultModelIsCliLayer, interactiveTerminalEnabled, modelGroups, offeredEfforts, save, setDefaultEffort, setDefaultExecutionMode, setDefaultModel, shownEffort, stateOf }: ModelRowsProps) {
  return (
    <>
      {/* Default Model */}
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
        <div>
          <p className="text-sm font-medium text-primary">
            Default Model
            <InfoTip label="Default Model">Model used when no override is set</InfoTip>
            <SaveState state={stateOf('default_model')} />
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Select
            value={defaultModel}
            onChange={(e) => {
              setDefaultModel(e.target.value)
              save('default_model', e.target.value, back((i) => setDefaultModel(i.default_model || '')))
            }}
            className="sm:w-auto sm:max-w-xs"
          >
            <option value="">{autoModel ? `Auto: ${autoModel.label}` : 'Auto'}</option>
            {modelGroups.map(g => (
              <optgroup key={g.path} label={g.label}>
                {g.models.map(m => (
                  <option key={m.value} value={m.value} title={m.tier || m.good_at ? tierTitle(m.tier, m.tier_label, m.good_at) : undefined}>
                    {m.label}{m.tier ? `  ${tierMarkText(m.tier)}` : ''}
                  </option>
                ))}
              </optgroup>
            ))}
          </Select>
        </div>
      </div>

      {/* Default Session Mode (Interactive CLI) — only when the
          default model runs on an engine with a native TUI (its
          descriptor's supports_interactive_pty), and only when the
          platform-wide interactive kill-switch is on. Manager-gated
          server-side (PATCH /v1/agents requires manage). */}
      {defaultModelIsCliLayer && interactiveTerminalEnabled && (
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
          <div>
            <p className="text-sm font-medium text-primary">
              Default Session Mode
              <InfoTip label="Default Session Mode">
                How new chats and tasks start: the normal way, or in the
                Interactive terminal
              </InfoTip>
              <SaveState state={stateOf('default_execution_mode')} />
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Select
              value={defaultExecutionMode || '-p'}
              onChange={(e) => {
                const v = e.target.value as 'interactive' | '-p'
                setDefaultExecutionMode(v)
                save('default_execution_mode', v, back((i) => setDefaultExecutionMode(i.default_execution_mode || '')))
              }}
              className="max-w-max sm:w-auto"
            >
              <option value="-p">Normal, without a terminal</option>
              <option value="interactive">Interactive terminal</option>
            </Select>
          </div>
        </div>
      )}

      {/* Default Effort — the options are the enabled engines' declared
          ladder as the chosen model's provider takes it (lib/effort);
          nothing renders until the catalog has answered. No cost warning
          on Ultra by design — Codex's own TUI communicates quota impact,
          and Claude's equivalent carries none either. */}
      {offeredEfforts.length > 0 && (
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
          <div>
            <p className="text-sm font-medium text-primary">
              Default Effort
              <InfoTip label="Default Effort">Thinking effort level</InfoTip>
              <SaveState state={stateOf('default_effort')} />
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Select
              value={shownEffort || 'high'}
              onChange={(e) => {
                setDefaultEffort(e.target.value)
                save('default_effort', e.target.value, back((i) => setDefaultEffort(i.default_effort || '')))
              }}
              className="max-w-max sm:w-auto"
            >
              {offeredEfforts.map(level => (
                <option key={level} value={level}>{effortLabel(level)}</option>
              ))}
            </Select>
          </div>
        </div>
      )}
    </>
  )
}
