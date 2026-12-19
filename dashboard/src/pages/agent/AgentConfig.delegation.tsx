import type { Dispatch, SetStateAction } from 'react'
import type { CompiledDelegationEdge, useDelegationTargets, useSetDelegationTargets } from '../../api/agents'
import InfoTip from '../../components/ui/InfoTip'
import { SaveState } from '../../components/ui/SettingsControls'
import type { SaveStatus, useSaveState } from '../../hooks/useSaveState'
import { CARD } from '../../components/ui/classes'

interface DelegationTargetsCardProps {
  compiledByTarget: Map<string, CompiledDelegationEdge>
  delegationData: ReturnType<typeof useDelegationTargets>['data']
  isReadOnly: boolean
  name: string | undefined
  run: ReturnType<typeof useSaveState>['run']
  selectedTargets: Set<string>
  setDelegationTargets: ReturnType<typeof useSetDelegationTargets>
  setSelectedTargets: Dispatch<SetStateAction<Set<string>>>
  stateOf: (key: string) => SaveStatus
}

/** The agents this one may delegate to: a card of the page, shown when there are any. */
export function DelegationTargetsCard({ compiledByTarget, delegationData, isReadOnly, name, run, selectedTargets, setDelegationTargets, setSelectedTargets, stateOf }: DelegationTargetsCardProps) {
  return (
    <>
      {/* Delegation Targets */}
      {delegationData && delegationData.available.length > 0 && (
        <div className={`${CARD} p-4`}>
          <div className="flex items-center justify-between mb-4">
            <div>
              <p className="text-xs font-semibold text-secondary uppercase">
                Delegation Targets
                <InfoTip label="Delegation Targets">
                  Agents this agent can delegate tasks and send files to. This agent's autonomous runs can also read a target's activity. You can add an agent when you have the editor role or above on it. Meetings follow each user's access instead.
                </InfoTip>
                <span className="normal-case tracking-normal"><SaveState state={stateOf('delegation_targets')} /></span>
              </p>
            </div>
          </div>
          {/* Checkbox-style cards — same pattern as the AI Engines selection. */}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            {delegationData.available.map((agent) => {
              // Department-compiled edge → locked row: checked + disabled,
              // annotated with its source department. Never part of the PUT.
              const compiled = compiledByTarget.get(agent.name)
              const selected = selectedTargets.has(agent.name)
              if (compiled) {
                return (
                  <div key={agent.name} className="min-w-0 flex items-center gap-1">
                    <button
                      type="button"
                      disabled
                      className="flex-1 min-w-0 flex items-center gap-2.5 rounded-control border px-3 py-2 text-left border-subtle bg-action-subtle cursor-not-allowed opacity-60"
                    >
                      <span className="w-4 h-4 shrink-0 rounded-sm border flex items-center justify-center bg-action border-action text-action-fg">
                        <svg className="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={3} d="M5 13l4 4L19 7" />
                        </svg>
                      </span>
                      <span
                        className="w-5 h-5 rounded-full shrink-0 flex items-center justify-center text-on-solid text-3xs font-bold"
                        style={{ backgroundColor: agent.color || 'var(--color-accent-agent-fill)' }}
                      >
                        {agent.name.charAt(0).toUpperCase()}
                      </span>
                      <span className="text-sm text-primary truncate">{agent.display_name}</span>
                      <span className="text-xs text-tertiary italic">via {compiled.department_name}</span>
                    </button>
                    <InfoTip label={`${agent.display_name} via ${compiled.department_name}`}>
                      The department puts this agent here. Change the department to change it.
                    </InfoTip>
                  </div>
                )
              }
              return (
                <button
                  key={agent.name}
                  type="button"
                  disabled={isReadOnly}
                  onClick={() => {
                    // Autosave per toggle (platform convention — same as the
                    // MCP toggles / policy radios): a selection that only
                    // LOOKS applied until a Save click gets silently lost.
                    const next = new Set(selectedTargets)
                    if (next.has(agent.name)) next.delete(agent.name)
                    else next.add(agent.name)
                    setSelectedTargets(next)
                    void run('delegation_targets', () => setDelegationTargets.mutateAsync(
                      // Manual set only — compiled targets are filtered even
                      // if one ever leaks into selectedTargets (defensive;
                      // AgentConfig's sync effect already strips them).
                      { agent: name!, targets: Array.from(next).filter((t) => !compiledByTarget.has(t)) },
                    ), {
                      failTitle: 'The delegation targets were not saved',
                      // Back to the server's truth (manual only).
                      revert: () => setSelectedTargets(new Set(
                        delegationData.targets.filter((t) => !compiledByTarget.has(t)),
                      )),
                    })
                  }}
                  className={`min-w-0 flex items-center gap-2.5 rounded-control border px-3 py-2 text-left transition-colors ${
                    selected ? 'border-subtle bg-action-subtle' : 'border-subtle hover:bg-surface-hover'
                  } ${isReadOnly ? 'cursor-not-allowed opacity-60' : 'cursor-pointer'}`}
                >
                  <span className={`w-4 h-4 shrink-0 rounded-sm border flex items-center justify-center ${
                    selected ? 'bg-action border-action text-action-fg' : 'border-strong'
                  }`}>
                    {selected && (
                      <svg className="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={3} d="M5 13l4 4L19 7" />
                      </svg>
                    )}
                  </span>
                  <span
                    className="w-5 h-5 rounded-full shrink-0 flex items-center justify-center text-on-solid text-3xs font-bold"
                    style={{ backgroundColor: agent.color || 'var(--color-accent-agent-fill)' }}
                  >
                    {agent.name.charAt(0).toUpperCase()}
                  </span>
                  <span className="text-sm text-primary truncate">{agent.display_name}</span>
                </button>
              )
            })}
          </div>
        </div>
      )}
    </>
  )
}
