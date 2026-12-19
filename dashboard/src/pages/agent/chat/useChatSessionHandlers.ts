/**
 * useChatSessionHandlers: the chat page's moves between chats. New Chat with
 * its reset and pre-warm, a pick of another chat, the wake word's arm, the
 * composer's engage, the mode pick and the plan's implement buttons.
 */
import { useCallback, type Dispatch, type SetStateAction, type RefObject } from 'react'
import type { NavigateFunction, SetURLSearchParams } from 'react-router-dom'
import type { AgentSummary, useExecutionLayers } from '../../../api/agents'
import type { WireImage } from '../../../hooks/dashboardWs/sends'
import { currentDashboardTheme, type useInteractiveChat } from '../../../hooks/useInteractiveChat'
import { seedMode } from '../../../lib/engines/modes'
import { newChatPick } from '../../../lib/models/modelGroups'
import { useAgentPrefsStore } from '../../../store/agentPrefsStore'
import type { QueuedMessage } from '../../../store/types'
import type { useAgentChatStream } from './useAgentChatStream'
import { useDuplexWakeArm, useDuplexVoiceProp, type useChatDuplexVoice } from './useChatDuplexVoice'
import { useCodexImplement, type PickAnswerSlot } from './useCodexImplement'
import type { useFindBar } from './useFindBar'
import { useInteractiveHandlers } from './useInteractiveHandlers'
import { useModelEngineHandlers, type useModelEngineSelection, type useModelEngineReconcile } from './useModelEngineSelection'
import { useAppSendPrompt, usePendingAppAction, type useOverlayPanels } from './useOverlayPanels'

export type ChatSessionHandlersParams =
  Pick<ReturnType<typeof useAgentChatStream>,
    | 'chatId' | 'currentMsgRef' | 'discardingRef' | 'keepAppsOnChatEntryRef' | 'lastResumedChatIdRef'
    | 'meetingSpeakerRef' | 'mode' | 'model' | 'pickNewChatPlace' | 'preWarmedRef' | 'seedDbHistory'
    | 'sendAppAction' | 'serverKickPendingRef' | 'sessionId' | 'setAborting' | 'setBilledCost' | 'setChatId'
    | 'setCompressingActive' | 'setContextMax' | 'setContextUsed' | 'setCurrentGoal' | 'setCurrentTodos'
    | 'setEditText' | 'setLimitReached' | 'setLimitWarning' | 'setMeetingActive' | 'setMeetingParticipants'
    | 'setMeetingRound' | 'setMeetingSpeaker' | 'setMessages' | 'setMode' | 'setModel'
    | 'setPermissionPending' | 'setSessionId' | 'setSessionPlans' | 'setThinkingActive' | 'setToolCost'
    | 'setTotalCost' | 'setTurnStartTime' | 'setWorkflows' | 'thinkingBufRef' | 'warmupSends' | 'ws'>
  & Pick<ReturnType<typeof useOverlayPanels>, 'setAppsOpen' | 'workspace'>
  & Pick<ReturnType<typeof useModelEngineSelection>,
    | 'chatActiveLayer' | 'parseModelValue' | 'pendingEngineSwitch' | 'preWarmPath' | 'selectedLayer'
    | 'setChatActiveLayer' | 'setEngineSwitchBusy' | 'setEngineSwitchError' | 'setPendingEngineSwitch'
    | 'setSelectedLayer'>
  & Pick<ReturnType<typeof useInteractiveChat>, 'resetSession' | 'seedExecMode'>
  & Pick<ReturnType<typeof useModelEngineReconcile>, 'modelGroups'>
  & Pick<ReturnType<typeof useChatDuplexVoice>,
    | 'audioCapability' | 'duplexPendingRef' | 'duplexVoice' | 'setWakeRequested' | 'wakeInitiatedRef'
    | 'wakeRequested'>
  & Pick<ReturnType<typeof useFindBar>,
    | 'pendingFindQueryRef' | 'setFindBarOpen' | 'setFindInput' | 'setFindQuery'>
  & {
    agentDefaultModel: string
    agentName: string | undefined
    currentAgent: AgentSummary | undefined
    draftKey: string
    heldForAgentsRef: RefObject<{ text: string; images?: WireImage[]; files?: Array<{ path: string; name: string; }>; } | null>
    interactive: ReturnType<typeof useInteractiveChat>
    isFavoriteAgent: boolean
    isTaskChat: boolean
    layers: ReturnType<typeof useExecutionLayers>['data']
    navigate: NavigateFunction
    newChatModeSeededRef: RefObject<string | null>
    queuedMessages: QueuedMessage[]
    sendFromChat: (text: string) => void
    setPinnedView: Dispatch<SetStateAction<boolean>>
    setSearchParams: SetURLSearchParams
    setWarmingUp: Dispatch<SetStateAction<boolean>>
    urlChatId: string | undefined
    viewedStreaming: boolean
    /** The viewed turn waits on a card and this person may stop it. */
    waitingOnCard: boolean
    /** The page's latest values, where the stream's mode answer finds the Codex Implement. */
    latestRef: PickAnswerSlot
    warming: boolean
    warmingUp: boolean
  }

// The page's refs and state setters arrive as parameters here, so the hook
// rules cannot see they are stable, and the dependency lists leave them out.
/* eslint-disable react-hooks/exhaustive-deps */
export function useChatSessionHandlers({
  agentDefaultModel, agentName, audioCapability, chatActiveLayer, chatId, currentAgent, currentMsgRef,
  discardingRef, draftKey, duplexPendingRef, duplexVoice, heldForAgentsRef, interactive, isFavoriteAgent,
  isTaskChat, keepAppsOnChatEntryRef, lastResumedChatIdRef, layers, meetingSpeakerRef, mode, model,
  modelGroups, navigate, newChatModeSeededRef, parseModelValue, pendingEngineSwitch, pendingFindQueryRef,
  pickNewChatPlace, preWarmPath, preWarmedRef, queuedMessages, resetSession, seedDbHistory, seedExecMode,
  selectedLayer, sendAppAction, sendFromChat, serverKickPendingRef, sessionId, setAborting, setAppsOpen,
  setBilledCost, setChatActiveLayer, setChatId, setCompressingActive, setContextMax, setContextUsed,
  setCurrentGoal, setCurrentTodos, setEditText, setEngineSwitchBusy, setEngineSwitchError, setFindBarOpen,
  setFindInput, setFindQuery, setLimitReached, setLimitWarning, setMeetingActive, setMeetingParticipants,
  setMeetingRound, setMeetingSpeaker, setMessages, setMode, setModel, setPendingEngineSwitch,
  setPermissionPending, setPinnedView, setSearchParams, setSelectedLayer, setSessionId, setSessionPlans,
  setThinkingActive, setToolCost, setTotalCost, setTurnStartTime, setWakeRequested, setWarmingUp,
  setWorkflows, thinkingBufRef, urlChatId, viewedStreaming, waitingOnCard, wakeInitiatedRef, wakeRequested,
  warming, warmingUp, warmupSends, workspace, ws, latestRef,
}: ChatSessionHandlersParams) {
  const handleNewChat = useCallback(() => {
    if (!agentName) return
    // A new chat is not pinned: the pinned view would not show it.
    setPinnedView(false)
    // Discard stale in-flight WS events from old chat (cleared in handleSend)
    discardingRef.current = true
    ws.resetStreaming()  // Stop button → send button immediately
    if (workspace.state.open) workspace.closeWorkspace()
    setMessages([])
    setChatId(null)
    setSessionId(null)
    setChatActiveLayer(null)
    setSelectedLayer(null)
    setWarmingUp(false)
    resetSession()  // no live terminal on a fresh chat
    // Re-apply the agent's sticky interactive choice (resetSession cleared the
    // override) so a new chat keeps the user's last on/off pick — the interactive
    // twin of the sticky model/mode below. The seed effect also covers a
    // page refresh; doing it here makes the in-page New-Chat action deterministic.
    const prefs = useAgentPrefsStore.getState()
    const stickyInteractive = prefs.lastInteractive[agentName] || ''
    seedExecMode(stickyInteractive)
    // Pre-stamp the URL effect's new-chat guard — this handler just did the
    // reset+seed; the navigate below must not trigger a duplicate reset.
    newChatModeSeededRef.current = agentName
    pickNewChatPlace(agentName, null)
    currentMsgRef.current = null
    warmupSends.discard()
    heldForAgentsRef.current = null  // a held first send belongs to the abandoned chat view
    setTotalCost(0)
    setBilledCost(0)
    setToolCost(0)
    setLimitReached(false)
    setLimitWarning(null)
    setContextUsed(0)
    setContextMax(0)
    setSessionPlans([])
    setCurrentTodos([])
    setCurrentGoal(null)
    setMeetingActive(false)
    setMeetingParticipants([])
    setMeetingSpeaker(null)
    setMeetingRound(0)
    meetingSpeakerRef.current = null
    setTurnStartTime(null)
    setThinkingActive(false)
    setCompressingActive(false)
    setWorkflows([])
    setPermissionPending(false)
    setAborting(false)
    // Seed the agent's STICKY model (useModelEngineReconcile then derives
    // its layer) so New Chat keeps the user's last layer+model pick, not the agent
    // default. `setModel(agentDefaultModel)` here was the regression: it left
    // `model` non-empty so the seed effect's `if (!model)` guard skipped the
    // sticky model, and the layer followed the default model.
    setModel(prefs.lastModel[agentName] || agentDefaultModel)
    // Sticky MODE from prefs — not the current state: coming from a task-run
    // chat the state holds the run's 'auto', and the pre-warm below would
    // spawn the new session with Don't Ask. prefs.lastMode holds the user's
    // own last explicit pick, so New Chat stays sticky without the leak.
    const nextMode = seedMode(prefs.lastMode[agentName])
    setMode(nextMode)
    preWarmedRef.current = null
    navigate(`/chat/${agentName}`, { replace: true })
    // Trigger eager pre-warmup for the new chat with the just-seeded sticky
    // mode so the pre-warmed session spawns with the user's selected
    // permission mode — otherwise the session's _session_modes entry is
    // locked to Ask at start_session time and the user has to toggle
    // the dropdown to re-apply.
    // Skip the headless pre-warm when the new chat will be interactive — the
    // interactive send spawns its own PTY session (which would supersede a
    // headless pre-warm). Use the just-seeded sticky choice (state setters above
    // haven't applied yet, so `interactive.interactiveMode` is still stale).
    const willBeInteractive =
      (stickyInteractive || (currentAgent?.default_execution_mode || '')) === 'interactive'
    // Eager only for the favorite — others warm lazily on first interaction.
    // On the engine and model the new chat opens on (the seed's own pick:
    // the person's sticky pick, else the pair the server resolved for them),
    // so the first message finds the session warm.
    if (ws.connected && !willBeInteractive && isFavoriteAgent) {
      const sticky = prefs.lastModel[agentName] || ''
      const pick = modelGroups?.length ? newChatPick({
        groups: modelGroups, layers, model: sticky || agentDefaultModel, sticky: !!sticky,
        stickyLayer: prefs.lastLayer[agentName],
        engineForMe: currentAgent?.engine_for_me, modelForMe: currentAgent?.model_for_me, agentDefaultModel,
      }) : null
      ws.preWarmup(agentName, pick?.model ?? (currentAgent?.model_for_me || agentDefaultModel), nextMode,
        pick?.layer ?? preWarmPath)
    }
  }, [agentName, agentDefaultModel, preWarmPath, navigate, ws, workspace, currentAgent?.default_execution_mode,
    currentAgent?.model_for_me, currentAgent?.engine_for_me, modelGroups, layers,
    seedExecMode, resetSession, isFavoriteAgent, warmupSends, setWarmingUp,
    setMessages, setChatId, setSessionId, setChatActiveLayer, setSelectedLayer, setTotalCost, setBilledCost, setToolCost, setLimitReached,
    setLimitWarning, setContextUsed, setContextMax, setSessionPlans, setCurrentTodos, setCurrentGoal,
    setMeetingActive, setMeetingParticipants, setMeetingSpeaker, setMeetingRound, setTurnStartTime,
    setThinkingActive, setCompressingActive, setWorkflows, setPermissionPending, setAborting, setModel, setMode,
    currentMsgRef, discardingRef, meetingSpeakerRef, preWarmedRef, pickNewChatPlace])

  // Wake word ARM (?wake=1 was consumed above into wakeRequested) — reuses
  // handleNewChat for the stale-state reset (chat/useChatDuplexVoice.ts).
  useDuplexWakeArm({
    wakeRequested, ws, warming, audioCapability, urlChatId, chatId, setWakeRequested, duplexVoice,
    wakeInitiatedRef, handleNewChat, agentName, keepAppsOnChatEntryRef, duplexPendingRef,
    mode, model, chatActiveLayer, selectedLayer, interactive,
  })
  // ChatInput's ready-made duplex voice prop (chat/useChatDuplexVoice.ts).
  const voice = useDuplexVoiceProp({
    audioCapability, duplexVoice, chatId, agentName, keepAppsOnChatEntryRef, duplexPendingRef,
    ws, mode, model, chatActiveLayer, selectedLayer, interactive,
  })

  // Lazy pre-warm: a non-favorite agent's new-chat page warms the moment the
  // user genuinely engages the composer (first keydown/pointerdown). Deduped by
  // the same guards as the eager effect so the favorite's eager warm (which
  // wins the race) makes this a no-op. Fires at most once per pre-warm cycle
  // (ChatInput's onEngage is itself one-shot; preWarmedRef seals it server-side).
  const handleEngage = useCallback(() => {
    if (!ws.connected || !agentName) return
    if (urlChatId) return               // existing chat — resume path owns it
    if (warmingUp || sessionId) return   // already active
    if (preWarmedRef.current) return     // already pre-warmed / warming
    ws.preWarmup(agentName, model, mode, preWarmPath)
  }, [ws, agentName, urlChatId, warmingUp, sessionId, model, mode, preWarmPath, preWarmedRef])

  // A new chat's place: kept for its first frames, and a pre-warm sent again
  // with it (one on another place is closed by the server).
  const handlePickNewChatPlace = useCallback((target: string, isDefault: boolean) => {
    if (!agentName) return
    pickNewChatPlace(agentName, isDefault ? null : target)
    if (ws.connected && !urlChatId) ws.preWarmup(agentName, model, mode, preWarmPath)
  }, [agentName, pickNewChatPlace, ws, urlChatId, model, mode, preWarmPath])

  const handleSelectChat = useCallback(
    (selectedChatId: string, searchQuery?: string, messageId?: number) => {
      if (selectedChatId === chatId && !searchQuery) return
      // The open chat picked from search keeps its history and its session
      // (a live turn, a terminal): the find bar opens on the query, and the
      // message anchor scrolls to the match.
      if (selectedChatId === chatId && searchQuery) {
        if (messageId) {
          setSearchParams((prev) => {
            const next = new URLSearchParams(prev)
            next.set('message', String(messageId))
            return next
          }, { replace: true })
        }
        setFindInput(searchQuery)
        setFindQuery(searchQuery)
        setFindBarOpen(true)
        return
      }
      // Discard stale in-flight WS events from old chat (cleared in onChatHistory)
      discardingRef.current = true
      if (workspace.state.open) workspace.closeWorkspace()
      setAppsOpen(false)
      // A user-driven chat pick always closes the panel — disarm any stale
      // phone-mode keep (an abandoned wake must not invert this close).
      keepAppsOnChatEntryRef.current = false
      // Reset ALL state to prevent cross-chat leakage
      setMessages([])
      currentMsgRef.current = null
      warmupSends.discard()
      heldForAgentsRef.current = null  // a held first send must not flush into the selected chat
      thinkingBufRef.current = ''
      setChatId(selectedChatId)
      setSessionId(null)
      setWarmingUp(false)
      resetSession()  // cleared until the resumed chat's warmup_ready{interactive}
      serverKickPendingRef.current = false  // the left chat's kick must not adopt a later ready
      // Re-seed model/mode from the sticky prefs: a task-run chat restored
      // its RUN's model + 'auto' permission into this state (chat_history
      // mode), and neither may leak into the next chat — 'auto' would
      // silently run a normal chat with Don't Ask. chat_history overrides
      // for the opened chat (model always; mode for task chats).
      if (agentName) {
        const prefs = useAgentPrefsStore.getState()
        setModel(prefs.lastModel[agentName] || agentDefaultModel)
        setMode(seedMode(prefs.lastMode[agentName]))
      }
      preWarmedRef.current = null
      setTotalCost(0)
      setBilledCost(0)
      setToolCost(0)
      setLimitReached(false)
      setLimitWarning(null)
      setContextUsed(0)
      setContextMax(0)
      setSessionPlans([])
      setTurnStartTime(null)
      setThinkingActive(false)
      setCompressingActive(false)
      setWorkflows([])
      setPermissionPending(false)
      setAborting(false)
      // Close find bar when switching chats (reopened below if from search)
      setFindBarOpen(false)
      setFindInput('')
      setFindQuery('')
      // A search pick's find query waits here for the history
      // (onChatHistoryLoaded), set before the resume below: the history can
      // land before a `?q=` on the URL would be read. The URL carries only
      // the anchor.
      if (searchQuery) pendingFindQueryRef.current = searchQuery
      const anchorParam = searchQuery && messageId ? `?message=${messageId}` : ''
      navigate(`/chat/${agentName}/${selectedChatId}${anchorParam}`)
      if (selectedChatId !== chatId) {
        // Mark loaded so the URL-change effect doesn't double-resume on next render.
        lastResumedChatIdRef.current = selectedChatId
        ws.resumeChat(selectedChatId)
      }
    },
    [agentName, agentDefaultModel, chatId, ws, navigate, workspace, resetSession, warmupSends, setWarmingUp,
      setMessages, setChatId, setSessionId, setAppsOpen, setTotalCost, setBilledCost, setToolCost, setLimitReached, setLimitWarning,
      setContextUsed, setContextMax, setSessionPlans, setTurnStartTime, setThinkingActive, setCompressingActive,
      setWorkflows, setPermissionPending, setAborting, setModel, setMode, setFindBarOpen, setFindInput, setFindQuery,
      currentMsgRef, discardingRef, thinkingBufRef, keepAppsOnChatEntryRef, lastResumedChatIdRef, preWarmedRef,
      serverKickPendingRef, setSearchParams, pendingFindQueryRef],
  )

  // App send_prompt router (see chat/useOverlayPanels.ts).
  const { handleAppSendPrompt } = useAppSendPrompt({
    interactive, chatId, ws, sessionId, warmingUp, mode, model, chatActiveLayer, selectedLayer,
    setAppsOpen, setWarmingUp, serverKickPendingRef, sendAppAction, agentName, keepAppsOnChatEntryRef, handleSelectChat,
    handleNewChat,
  })
  usePendingAppAction({ chatId, agentName, connected: ws.connected, handleAppSendPrompt })

  // Interactive-CLI + queue handlers (chat/useInteractiveHandlers.ts).
  const {
    handleInteractiveToggle, handleTerminalExit, handleToggleRichView, handleCancelQueued, handleEditQueued,
    handleLiveModePick,
  } = useInteractiveHandlers({
    agentName, sessionId, chatId, interactive, viewedStreaming, ws, seedDbHistory, draftKey, queuedMessages, setEditText,
  })

  // A pick on a live terminal starts it again in the mode (the server
  // decides, from the chat's own terminal): the theme rides the pick.
  const handleModeChange = useCallback((m: string) => {
    if (handleLiveModePick(m, mode) === 'same') return
    ws.changeMode(m, chatId, currentDashboardTheme())
    setMode(m)
    // Sticky for the same agent's next new chat.
    if (agentName) useAgentPrefsStore.getState().setLastMode(agentName, m)
  }, [ws, agentName, chatId, setMode, handleLiveModePick, mode])

  // Codex plan card "Implement": the pick, then the build turn once the server
  // took it. Codex has no plan file, so this replaces the Claude implement_plan
  // (session-recreate) path.
  const { implement: handleImplementPlanCodex, pickAnswered: handleCodexPickAnswered } = useCodexImplement({
    chatId, mode, handleModeChange, sendFromChat, latestRef,
  })

  // handleModelChange + the cross-engine switch confirm/cancel (chat/useModelEngineSelection.ts).
  const { handleModelChange, handleEngineSwitchConfirm, handleEngineSwitchCancel } = useModelEngineHandlers({
    ws, parseModelValue, agentName, chatId, chatActiveLayer, viewedStreaming, warming, isTaskChat,
    setEngineSwitchBusy, setEngineSwitchError, setPendingEngineSwitch, setModel, setSelectedLayer, pendingEngineSwitch,
    waitingOnCard,
  })

  return {
    handleAppSendPrompt, handleCancelQueued, handleCodexPickAnswered, handleEditQueued, handleEngage,
    handleEngineSwitchCancel, handleEngineSwitchConfirm, handleImplementPlanCodex, handleInteractiveToggle,
    handleModeChange, handleModelChange, handleNewChat, handlePickNewChatPlace, handleSelectChat,
    handleTerminalExit, handleToggleRichView, voice,
  }
}
