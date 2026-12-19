/**
 * AgentChat — the main chat page. Its render is woven through the
 * useChatStream turn lifecycle (optimistic bubbles, warmup, queueing, history
 * paging, voice / terminal / artifact panels) whose pieces share refs +
 * closures that must read the latest state — cross-module ref plumbing is
 * what makes splitting such a page fragile. So the page keeps the route and
 * agent resolution, the destructured stream state, messageListView and the
 * render skeleton, and the split follows seams that cannot break that
 * guarantee: chat/useChatUrlEntry.ts is the URL-change resume effect,
 * chat/useChatSendHandlers.ts and chat/useChatSessionHandlers.ts are the
 * handlers over the page's refs and setters, chat/useAgentChatStream.ts holds
 * the useChatStream call with its options object (+ the WS-lifecycle effects),
 * whose callbacks read the page values declared after the call (`interactive`,
 * `draftKey`, `refetchChats`) through ONE `latest` ref this page assigns every
 * render, and creates the refs they share with the handlers; chat/useFindBar,
 * useChatAttachments, useModelEngineSelection, useChatDuplexVoice,
 * useOverlayPanels and useInteractiveHandlers are value-returning hooks, each called at the exact
 * position the page declared its first hook (hook order and closure semantics
 * unchanged); pages/agent/chat/ChatSidePanels, ChatBanners, ChatWorkspaceSlot
 * and ChatComposerBar are presentational — every prop is computed here. The
 * three EMPTY_* constants below stay module-level here and are passed where
 * needed (a second copy breaks zustand's Object.is selector guard).
 */
import React, { useState, useEffect, useCallback, useMemo, useRef, useLayoutEffect } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { useAuth } from '../../contexts/AuthContext'
import { useFlag } from '../../hooks/useFlag'
import { SearchProvider } from '../../contexts/SearchContext'
import { useAgents, useExecutionLayers, useAgentTargetStatus } from '../../api/agents'
import { engineLabels, runsInteractive, supportsCompact } from '../../lib/engines'
import { newChatEngineNotice, type PreWarmRefusal } from '../../lib/engines/notice'
import { PINNED_VIEW, useChatListPaging, useChats, usePinnedChatList, useTaskChats } from '../../api/chats'
import { useRunByChat } from '../../api/runs'
import ChatMessages from '../../components/chat/ChatMessages'
import { ChatFileProvider } from '../../components/chat/media/ChatFileContext'
import type { ChatMessagesHandle } from '../../components/chat/types'
import type { PendingImage, PendingFile } from '../../components/chat/ChatInput'
import type { QueuedMessage } from '../../store/types'
import type { WireImage } from '../../hooks/dashboardWs/sends'
import TopBar from '../../components/chat/TopBar'
import AppSettingsModal from '../../components/chat/AppSettingsModal'
import SetupBanner from '../../components/SetupBanner'
import { ForwardingBanner } from '../../components/admin/ForwardingBanner'
import { ReleaseBanner } from '../../components/admin/ReleaseBanner'
import { ReleaseDialog } from '../../components/ReleaseDialog'
import FindBar from '../../components/chat/FindBar'
import { useChatNotifications } from '../../hooks/useChatNotifications'
import { useToolJobs } from '../../hooks/chatStream/useToolJobs'
import { useSwipeGesture } from '../../hooks/useSwipeGesture'
import ChatHistory from '../../components/chat/ChatHistory'
import RunsOnChip from '../../components/chat/RunsOnChip'
import { useChatTargets } from '../../api/remoteMachines'
import ActiveChatsPanel from '../../components/chat/ActiveChatsPanel'
import { CHAT_PHASE } from '../../lib/status/chat'
import { terminalLimitCard } from '../../lib/messageBlocks'
import ChatComposerBar, { ChatBottomPanel } from './chat/ChatComposerBar'
import ToolJobsBadge from '../../components/chat/ToolJobsBadge'
import ChatBanners from './chat/ChatBanners'
import ChatSidePanels from './chat/ChatSidePanels'
import ResponsiveDrawer from '../../components/ui/ResponsiveDrawer'
import ChatWorkspaceSlot from './chat/ChatWorkspaceSlot'
import ChatDocumentPane from './chat/ChatDocumentPane'
import { useDocumentPaneForm } from './chat/useDocumentPaneForm'
import AppsOverlay from '../../components/apps/AppsOverlay'
import ProjectsOverlay from '../../components/projects/ProjectsOverlay'
import { useChatStore, newChatKey } from '../../store/chatStore'
import { useAgentPrefsStore } from '../../store/agentPrefsStore'
import { useHydrateUiPrefs } from '../../api/userUiPrefs'
import { useInteractiveChat } from '../../hooks/useInteractiveChat'
import { useDelegateCards } from '../../hooks/useDelegateCards'
import { useArtifactWindows } from '../../hooks/useArtifactWindows'
import { notePushedDocument, pushedDocumentFromFrame, useDocumentPaneStore } from '../../store/documentPaneStore'
import { useAgentChatStream } from './chat/useAgentChatStream'
import { useFindBar } from './chat/useFindBar'
import { lastRefusalKey, newestReplyKey, useDockedAppFocus } from './chat/useDockedAppFocus'
import { useMessageAnchor } from './chat/useMessageAnchor'
import { useChatAttachments } from './chat/useChatAttachments'
import {
  switchStopsCard, useModelEngineSelection, useModelEngineReconcile, usePermissionModeInvariant,
} from './chat/useModelEngineSelection'
import { useChatDuplexVoice } from './chat/useChatDuplexVoice'
import { useNativeSwitchBusy } from './chat/useNativeSwitchBusy'
import { useOverlayPanels } from './chat/useOverlayPanels'
import { useChatUrlEntry } from './chat/useChatUrlEntry'
import { isTaskChatId } from '../../lib/session/kind'
import { useServerUpdating } from '../../lib/session/serverInfo'
import { isSharedOnly, modeOfAgent } from '../../lib/visibility'
import { canEditAgent } from '../../lib/permissions'
import { useDocumentChips } from './chat/useDocumentChips'
import { useTurnHolder } from '../../hooks/chatStream/useTurnHolder'
import { isNativePlatform } from '../../audio/types'
import { mayDriveChat } from '../../lib/chat/driveLock'
import { useChatSendHandlers } from './chat/useChatSendHandlers'
import { useChatSessionHandlers } from './chat/useChatSessionHandlers'

// Stable empty-array references for the chatStore selectors below. Zustand
// uses Object.is to detect selector-result changes — returning a fresh `[]`
// literal on every call ([] !== []) would trigger an infinite re-render
// loop (React error #185 "max update depth exceeded").
const EMPTY_QUEUED_MESSAGES: QueuedMessage[] = []
const EMPTY_PENDING_IMAGES: PendingImage[] = []
const EMPTY_PENDING_FILES: PendingFile[] = []

// Interactive CLI terminal — lazy so xterm + addons stay out of the main bundle,
// loaded only when a chat runs interactively.
const TerminalView = React.lazy(() => import('../../components/chat/terminal/TerminalView'))


export default function AgentChat() {
  const { name: agentName, chatId: urlChatId } = useParams<{
    name: string
    chatId?: string
  }>()
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const { user, logout } = useAuth()
  const interactiveTerminalEnabled = useFlag('interactive_terminal_enabled')
  const { data: agents, isError: agentsLoadFailed } = useAgents()
  // Roam the server-side ui-prefs bag (per-agent interactive pick) into
  // agentPrefsStore — once per session load (the guard lives in the store), so
  // a fresh device inherits the user's sticky mode instead of the default.
  useHydrateUiPrefs()
  // The favorite/landing agent (drives DefaultAgentRedirect). Only this agent
  // gets an EAGER pre-warm on the new-chat page; every other agent warms lazily
  // on the user's first composer interaction (see onEngage below).
  const isFavoriteAgent = !!agentName && agentName === (user?.default_agent || user?.agents?.[0])
  // Live status of the agent's admin-paired remote target — drives the
  // offline dot next to the agent name in the TopBar. Returns
  // `{state: null}` for agents that run locally or whose target is
  // user-paired, so the badge silently hides in those cases.
  const { data: agentTargetStatus } = useAgentTargetStatus(agentName ?? '')
  const { data: layers } = useExecutionLayers()
  const currentAgent = agents?.find(a => a.name === agentName)
  // The agent row always carries its primary engine; until the agents query
  // settles the page has no engine (no default is assumed).
  const agentExecutionPath = currentAgent?.execution_path ?? ''
  const agentExecutionPaths = currentAgent?.execution_paths || (agentExecutionPath ? [agentExecutionPath] : [])
  const agentLayerModels = agentExecutionPaths.flatMap(p => layers?.[p]?.models?.filter((m: { value: string }) => m.value !== '') || [])
  const agentDefaultModel = currentAgent?.default_model || ''
  const agentDisplayName = currentAgent?.display_name
  const agentColor = currentAgent?.color || ''

  // Per-user engine access + the model/engine selection state (the committed
  // vs selected layer, liveness, the provisional cross-engine switch) —
  // see chat/useModelEngineSelection.ts.
  const {
    canRunLayer, preWarmPath,
    chatActiveLayer, setChatActiveLayer, selectedLayer, setSelectedLayer,
    processAlive, setProcessAlive,
    pendingEngineSwitch, setPendingEngineSwitch,
    engineSwitchBusy, setEngineSwitchBusy, engineSwitchError, setEngineSwitchError,
    parseModelValue,
  } = useModelEngineSelection({
    agentExecutionPaths, agentExecutionPath,
    enginesForMe: currentAgent?.engines_for_me, engineForMe: currentAgent?.engine_for_me || '',
  })

  // Find bar — state, the ?q= deep link, the debounce, the Ctrl+F intercept
  // and closeFindBar (see chat/useFindBar.ts).
  const {
    findBarOpen, setFindBarOpen, findInput, setFindInput, findQuery, setFindQuery,
    pendingFindQueryRef, closeFindBar,
  } = useFindBar({ searchParams, setSearchParams })

  const [historyOpen, setHistoryOpen] = useState(() => window.innerWidth >= 768)
  const [warmingUp, setWarmingUp] = useState(false)
  // Live duplex session flag, readable from ws callbacks declared above the
  // hook itself (the hook lands further down; refs dodge the TDZ).
  const duplexActiveRef = useRef(false)
  // Interactive CLI state lives in
  // `useInteractiveChat`, created after useChatStream below since it needs `ws`.

  // Notification surface — inbox/toast/badge + per-severity sound + danger
  // alarm + Web Push / FCM + the deep-link routing rule.
  // Declared before useChatStream so its WS callbacks can be passed as the
  // notification options below.
  const chatNotif = useChatNotifications()

  // The drive gate's sentence for the loaded chat (chat_history), set when
  // the chat runs as the agent and this person is below the editor tier.
  const [driveRefusal, setDriveRefusal] = useState<{ chatId: string; text: string } | null>(null)
  // The new chat's pre-warm the builders refused: the notice over the
  // composer, for this agent and engine (a picked model sends no new
  // pre-warm, so the first send's card speaks for another engine).
  const [preWarmRefusal, setPreWarmRefusal] = useState<PreWarmRefusal | null>(null)

  // Live-PTY flag mirrored into a ref for useDashboardWs's auto-attach gate —
  // the interactive hook is created after useChatStream (it needs `ws`), so
  // callbacks reach the current value through this ref, never the closure.
  const sessionInteractiveRef = useRef(false)

  // Shared chat-stream state machine — messages + status + meeting state, the
  // entire `useDashboardWs` callback object, and the shared handlers. The
  // options object (this page's WS callback tails) lives in
  // chat/useAgentChatStream.ts: it reads `interactive`, `draftKey` and
  // `refetchChats` through `latest` (assigned below), creates the refs the
  // callbacks share with the handlers, and runs the WS-lifecycle effects
  // (connect, eager pre-warm, disconnect reset, post-warmup flush).
  const {
    ws,
    messages, setMessages,
    pendingSteers,
    loadOlder, hasMoreOlder, loadingOlder, windowEpoch, seedDbHistory,
    chatId, setChatId, chatIdRef,
    sessionId, setSessionId,
    mode, setMode,
    model, setModel,
    sessionExecutionTarget,
    sessionFallbackReason,
    offlineMachineName,
    turnStartTime, setTurnStartTime,
    thinkingActive, setThinkingActive,
    compressingActive, setCompressingActive,
    activeAgents,
    setTotalCost,
    billedCost, setBilledCost,
    toolCost, setToolCost,
    costBilled,
    contextUsed, setContextUsed,
    contextMax, setContextMax,
    cacheStats,
    permissionPending, setPermissionPending,
    aborting, setAborting,
    limitReached, setLimitReached, limitReachedInfo,
    limitWarning, setLimitWarning,
    sessionPlans, setSessionPlans,
    currentTodos, setCurrentTodos,
    currentGoal, setCurrentGoal,
    workflows, setWorkflows,
    meetingActive, setMeetingActive,
    meetingParticipants, setMeetingParticipants,
    meetingSpeaker, setMeetingSpeaker,
    setMeetingRound,
    meetingLeftParticipants,
    editText, setEditText,
    currentMsgRef, thinkingBufRef, abortedRef, discardingRef, sentWithBubbleRef, sentWithBubbleIdRef,
    erroredRef,
    meetingSpeakerRef,
    handlePermissionRespond, handleQuestionAnswer, handleQuestionAnswerStructured, handleSendMessage,
    sendArtifactInteraction, sendAppAction,
    handleImplementPlan, handlePlanFetched, resolvePlanReview, finalizeAbortedTurn,
    latestRef,
    preWarmedRef, lastResumedChatIdRef,
    warmupSends, serverKickPendingRef, keepAppsOnChatEntryRef, phoneCallActive, callLock,
    newChatPlace, pickNewChatPlace,
  } = useAgentChatStream({
    agents, urlChatId, agentDefaultModel, agentExecutionPath, agentName, navigate, isFavoriteAgent, preWarmPath,
    warmingUp, setWarmingUp, chatNotif, sessionInteractiveRef, duplexActiveRef,
    setChatActiveLayer, setProcessAlive, setPendingEngineSwitch, setEngineSwitchBusy, setEngineSwitchError,
    pendingFindQueryRef, setFindInput, setFindQuery, setFindBarOpen, setDriveRefusal, setPreWarmRefusal,
  })

  // Interactive CLI — per-chat toggle + live-PTY flag
  // + send/warmup routing. Created here (after
  // useChatStream) since it needs `ws`; the stream's option callbacks reach it
  // through `latestRef.current.interactive` (written below, in a layout effect).
  // Live rich view (onChatRows): the debounce timeout must read the CURRENT
  // toggle state, not its closure's render — mirror it in a ref.
  const showRichViewRef = useRef(false)
  const interactive = useInteractiveChat(ws, currentAgent?.default_execution_mode || '', {
    taskChat: isTaskChatId(chatId),
  })
  useLayoutEffect(() => {
    showRichViewRef.current = interactive.showRichView
    sessionInteractiveRef.current = interactive.sessionInteractive
  })
  // The handlers below list the members they call (the bundle is rebuilt
  // every render).
  const { routeSend, setShowRichView, chatExecMode, resetSession, seedExecMode } = interactive

  // Interactive-CLI display/file-tools artifact windows.
  // Lifted here so the minimized dock can render in the top-left panel stack
  // (below Todo/Workflow) while the open windows float inside TerminalView. The
  // empty chatId when not interactive clears the windows + drops the subscription.
  // A terminal chat's document pushes go to the document pane, not a window.
  const onTerminalDocument = useCallback((evt: unknown) => {
    const doc = pushedDocumentFromFrame(evt)
    if (doc && chatIdRef.current) notePushedDocument(chatIdRef.current, doc)
  }, [chatIdRef])
  const artifacts = useArtifactWindows(ws, interactive.sessionInteractive && chatId ? chatId : '', onTerminalDocument)
  // Docked as the right half, or a window over the slot (a phone, a narrow
  // window, a terminal chat).
  const documentPaneForm = useDocumentPaneForm(interactive.interactiveMode, chatId)

  // Compound model value for dropdown matching (layer::model_id)
  const modelCompound = `${chatActiveLayer || selectedLayer || agentExecutionPath}::${model}`
  // The permission modes the effective engine declares (committed → selected
  // → agent default): the menu offers exactly those; undefined until the
  // catalog loads.
  const effectiveLayer = chatActiveLayer || selectedLayer || agentExecutionPath
  const permissionModes = layers?.[effectiveLayer]?.permission_modes
  // Interactive CLI: show the toggle when one of the agent's engines has a
  // native TUI (`runtime.supports_interactive_pty` on its descriptor). Gated
  // on AGENT capability — not the selected model — so it stays put when a
  // model on an engine without a TUI is picked (the toggle is simply ignored
  // for that layer). Hidden for agents with no such engine, until the catalog
  // loads, and platform-wide when the interactive kill-switch is off
  // (sessions always spawn headless then).
  const interactiveAvailable =
    agentExecutionPaths.some(p => runsInteractive(layers?.[p]))
    && interactiveTerminalEnabled
  // The toggle is free to flip any time EXCEPT while a cold-start is warming or a
  // live switch (kill+rewarm) is in flight — both would race a second
  // toggle. A live session is switchable (via confirm).
  const interactiveLocked = warmingUp || interactive.switching
  // A chat that runs as the agent takes the editor tier to change its mode,
  // model or terminal (the server refuses the pick and echoes the stored
  // value): the loaded chat's refusal from the server, or, for a new chat
  // on a Shared-only agent, the same rule read from this person's role.
  // The lock (the chat runs on someone else's computer, the "Runs on"
  // chip's answer): read-only here, its sentence locks the pickers first.
  const targetsLock = useChatTargets(chatId).data?.lock?.sentence ?? ''
  const chatLock = callLock || targetsLock
  // Resume and Send again send into the chat: shown only where a send is not refused.
  const mayDrive = mayDriveChat(chatId, chatLock, driveRefusal)
  const pickersLockReason = chatLock || (chatId
    ? (!isTaskChatId(chatId) && driveRefusal && driveRefusal.chatId === chatId ? driveRefusal.text : '')
    : (currentAgent && agentName && isSharedOnly(modeOfAgent(currentAgent))
        && !canEditAgent(user, agentName)
      ? 'You need the editor role to chat with this agent. Ask an admin for it, or ask the agent’s manager to turn on personal chats.'
      : ''))
  // The platform holds new work before an update: the banner stack's line.
  const platformUpdating = useServerUpdating()
  usePermissionModeInvariant(mode, permissionModes, setMode)

  // Which agent's NEW-chat view already had its exec-mode reset+seed (the
  // lastResumedChatIdRef twin for the !urlChatId branch). Guards the URL
  // effect's reset to once per new-chat visit; handleNewChat — which
  // resets+seeds inline — pre-stamps it to skip the duplicate.
  const newChatModeSeededRef = useRef<string | null>(null)

  // Draft text — persisted to localStorage so it survives chat nav + reload.
  // On the new-chat page (no chat_id yet), the slice is keyed by a synthetic
  // `__new__:<agent>` id; warmup_started transfers it onto the real chat_id.
  const draftKey = chatId ?? (agentName ? newChatKey(agentName) : '')
  const draftInput = useChatStore((s) => (draftKey ? s.byChat[draftKey]?.draftInput ?? '' : ''))
  // "Getting ready…" badge signal — true from send until warmup_ready. warmingUp
  // is the local send-time flag; the chatStore 'warming' status also covers a
  // resumed in-flight warmup after a refresh/navigate.
  const warmingStatus = useChatStore((s) => (draftKey ? s.byChat[draftKey]?.status === CHAT_PHASE.WARMING : false))
  const warming = warmingUp || warmingStatus
  // Stop button / live-input state derive from the VIEWED chat's slice (per-chat),
  // NOT connection-global ws.streaming — else the stop button + "type to queue" leak
  // onto whatever chat you switch to while another streams. The slice is set
  // 'streaming' by every turn-start path (queue_sent / server_turn_start
  // / live_state / server-kick) and back to 'ready' on done/aborted, keyed by chat_id.
  const viewedStreaming = useChatStore((s) => (chatId ? s.byChat[chatId]?.status === CHAT_PHASE.STREAMING : false))
  // Pin-vs-current target mismatch for the VIEWED chat. Read from the
  // per-chat slice (warmup_ready stores it there) rather than useChatStream
  // state so the sidebar kebab reads the exact same fact — and the slice is
  // cleared by the first mismatch-free warmup_ready, e.g. after a move.
  const targetMismatch = useChatStore((s) => (chatId ? s.byChat[chatId]?.targetMismatch ?? null : null))


  // Read tracking for the sidebar unread dot: the viewer has SEEN this chat
  // whenever it is open in a visible tab — on open, when the viewed turn
  // finishes on-screen, and when the tab returns to the foreground. The
  // backend persists the marker (per owner identity — shared-only chats
  // clear for everyone) and echoes chat_read to other tabs/users.
  useEffect(() => {
    if (!chatId) return
    const markRead = () => {
      if (document.visibilityState === 'visible') {
        try { ws.sendChatRead(chatId) } catch { /* best-effort */ }
      }
    }
    markRead()
    document.addEventListener('visibilitychange', markRead)
    return () => document.removeEventListener('visibilitychange', markRead)
    // viewedStreaming in deps: re-fires when the viewed turn ends, so a
    // response the user watched arrive never counts as unread.
  }, [chatId, viewedStreaming])  // eslint-disable-line react-hooks/exhaustive-deps

  // Full-duplex conversation mode — the duplex controller, fresh-chat start,
  // exit note, ?wake=1 consumption and wake-silence auto-close (chat/useChatDuplexVoice.ts).
  const {
    audioCapability, duplexVoice, duplexPendingRef, duplexExitNoteRef,
    wakeRequested, setWakeRequested, wakeInitiatedRef,
  } = useChatDuplexVoice({ chatId, warming, duplexActiveRef, searchParams, setSearchParams, chatNotif })
  const { sendTyped: duplexSendTyped } = duplexVoice
  // A live meeting or voice conversation would be lost on an install switch:
  // flag the native switcher so it confirms first. A generating chat is not
  // flagged: its turn runs on the server.
  useNativeSwitchBusy(meetingActive, duplexVoice.active)
  const setDraftInput = useCallback(
    (text: string) => {
      if (!draftKey) return
      useChatStore.getState().setDraftInput(draftKey, text)
    },
    [draftKey],
  )

  // Queue + pending attachments. Source of truth is
  // chatStore (per-chat slice keyed by draftKey). queuedMessages persists
  // to localStorage; the backend re-syncs with a queue_snapshot event on
  // resume_chat so any drift is reconciled. Pending images / files are
  // in-memory only.
  const queuedMessages = useChatStore((s) => (draftKey ? s.byChat[draftKey]?.queuedMessages ?? EMPTY_QUEUED_MESSAGES : EMPTY_QUEUED_MESSAGES))
  const pendingImages = useChatStore((s) => (draftKey ? s.byChat[draftKey]?.pendingImages ?? EMPTY_PENDING_IMAGES : EMPTY_PENDING_IMAGES))
  const pendingFiles = useChatStore((s) => (draftKey ? s.byChat[draftKey]?.pendingFiles ?? EMPTY_PENDING_FILES : EMPTY_PENDING_FILES))

  // Seed the interactive toggle from the agent's sticky preference, so a new
  // chat (or a page refresh on /chat/<agent>) keeps the user's last
  // interactive on/off choice. SUBSCRIBED (not a getState snapshot): on a
  // fresh device the sticky map is hydrated from the server ui-prefs AFTER
  // mount, and the seed must re-fire when the roamed value lands. No-op
  // unless an explicit value was set; a manual toggle rewrites the sticky to
  // the value it just set, so the re-fire is idempotent.
  const stickyInteractive = useAgentPrefsStore((s) => (agentName ? s.lastInteractive[agentName] ?? '' : ''))
  useEffect(() => {
    if (!agentName || urlChatId) return
    seedExecMode(stickyInteractive)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentName, urlChatId, stickyInteractive])

  const [appSettingsOpen, setAppSettingsOpen] = useState(false)
  const isNative = isNativePlatform()

  // Swipe gestures for chat history drawer (mobile only)
  const swipeRef = useRef<HTMLDivElement>(null)
  useSwipeGesture(swipeRef, {
    onSwipeRight: () => { if (!historyOpen) setHistoryOpen(true) },
    onSwipeLeft: () => { if (historyOpen) setHistoryOpen(false) },
  })

  // A first send held because the AGENTS QUERY hadn't resolved yet (no
  // explicit per-chat mode → the effective interactive mode is unknowable
  // until the agent default arrives). The bubble + warming badge are shown at
  // hold time; the flush effect (chat/useChatSendHandlers.ts) routes it once
  // the query settles.
  const heldForAgentsRef = useRef<{
    text: string
    images?: WireImage[]
    files?: Array<{ path: string; name: string }>
  } | null>(null)

  // Poll paused while the sidebar's inline rename is open (a reorder from a
  // refetch blurs the input into a half-typed commit — see useChats) AND
  // while a duplex session is live (the 30s poll can land mid-reply and
  // feed the render burst that starves TTS scheduling; turn end refetches
  // via speechIdle anyway).
  const [renameEditing, setRenameEditing] = useState(false)
  const listPollPaused = renameEditing || duplexVoice.active
  const { data: chats, refetch: refetchHistory } = useChats(agentName, listPollPaused)
  const chatPaging = useChatListPaging('chats', agentName)
  // The chat history's pinned view (its pin toggle): page state like the
  // task view, one poll, paused like the history's. The page's own
  // refetches (a turn's end, a title, a warmup) reach it too.
  const [pinnedView, setPinnedView] = useState(false)
  const { data: pinnedChats, refetch: refetchPinned } = usePinnedChatList(agentName, pinnedView, listPollPaused)
  const pinnedPaging = useChatListPaging(PINNED_VIEW, agentName)
  const refetchChats = useCallback<typeof refetchHistory>((options) => {
    if (pinnedView) void refetchPinned()
    return refetchHistory(options)
  }, [pinnedView, refetchPinned, refetchHistory])
  // The stream callbacks read these late-bound values through `latestRef`
  // (chat/useAgentChatStream.ts), written at every commit, right after the
  // last of them exists.
  useLayoutEffect(() => { latestRef.current = { ...latestRef.current, interactive, draftKey, refetchChats } })

  // ---- Task mode ----
  // Task runs render on this page: a `task-…` chat id marks the open chat as
  // a task-run chat, and its latest run feeds the pinned TaskMetadata popup.
  // The sidebar's Task history toggle is page state so ?tasks=1 deep links
  // (notifications, the /runs resolver, Active-now task rows) open with the
  // task view on.
  const isTaskChat = isTaskChatId(chatId)
  // The delegate cards this chat has open: page state, gone on a reload.
  const { openCards, toggleCard } = useDelegateCards(chatId)
  const { data: taskRun } = useRunByChat(isTaskChat ? chatId : null)
  const tasksParam = searchParams.get('tasks') === '1'
  const [tasksMode, setTasksMode] = useState(tasksParam)
  // A later `?tasks=1` arrival turns the view on (in render, on the change).
  const [tasksAsked, setTasksAsked] = useState(tasksParam)
  if (tasksAsked !== tasksParam) {
    setTasksAsked(tasksParam)
    if (tasksParam) setTasksMode(true)
  }
  // The task-chat list also backs the row lookups below (origin / delegation
  // markers) — task chats never appear in the chat-mode list. The sidebar
  // shows this one instance: one poll, paused for a rename as for a duplex
  // session.
  const { data: taskChats } = useTaskChats(agentName, tasksMode || isTaskChat, listPollPaused)
  const taskPaging = useChatListPaging('tasks', agentName)

  // ---- Overlays: workspace, pinned apps, Dock (see chat/useOverlayPanels.ts) ----
  const {
    workspace, canManageThisAgent, canWriteThisWorkspace, recoverRequested, setRecoverRequested,
    appsActive, setAppsOpen, showHomeActive, toggleApps, appsActiveId, selectApp,
    setProjectsOpen, toggleDock, isProjectChat, chatPins, dockAvailable, projectsActive,
  } = useOverlayPanels({
    messages, agentName, user, chatId, searchParams, setSearchParams, urlChatId, chats, taskChats, pinnedChats,
    keepAppsOnChatEntryRef,
  })
  // What the banners show, read by ChatBottomPanel from what they draw.
  const [notices, setNotices] = useState({ shown: false, asks: false })
  const refusalKey = useMemo(() => lastRefusalKey(messages), [messages])
  const replyKey = useMemo(() => newestReplyKey(messages), [messages])
  // A docked app with the focus on a screen short of room folds the bottom
  // panel and the apps' strip (chat/useDockedAppFocus.ts).
  const appFocus = useDockedAppFocus({
    appShown: !workspace.state.open && !!agentName && (appsActive || projectsActive),
    chatId, replyKey,
    hold: !!pendingEngineSwitch || limitReached || !!chatLock || duplexVoice.active || !ws.connected || notices.asks,
    opensOn: refusalKey,
  })
  // An overlay filling the chat's slot hides the document pane and its chips.
  let slotOverlay = workspace.state.open || appsActive
  slotOverlay = slotOverlay || projectsActive
  const documentChips = useDocumentChips(chatId, slotOverlay)
  // Another person's turn on a shared chat: its line, Send off, Stop for its person or a manager.
  const turnHold = useTurnHolder(chatId, user?.sub ?? '', canManageThisAgent, viewedStreaming)
  const toolJobs = useToolJobs(chatId)
  // A turn that waits on a card, for a person who may stop it: the picker
  // offers the other engines, and a switch stops that turn first.
  const waitingOnCard = switchStopsCard(permissionPending, turnHold.mayStop)

  // modelGroups + the engine-switch resets, the model/mode seed and the
  // model ↔ layer reconciliation for new chats (chat/useModelEngineSelection.ts).
  // A turn that waits on a card offers the other engines to whoever may stop it.
  const { modelGroups } = useModelEngineReconcile({
    layers, agentExecutionPaths, chatActiveLayer, processAlive, canRunLayer, viewedStreaming, warming, model,
    setPendingEngineSwitch, setEngineSwitchBusy, setEngineSwitchError, chatId, agentName, sessionId, setProcessAlive,
    urlChatId, agentDefaultModel, setModel, setMode, selectedLayer, setSelectedLayer, currentAgent,
    engineForMe: currentAgent?.engine_for_me || '', modelForMe: currentAgent?.model_for_me || '',
    localOnly: currentAgent?.local_only_engines, waitingOnCard, engineSwitchBusy,
  })
  // ?message=<id>: the chat opened at a reply (a report's notice, the
  // Reports page), scrolled to it and marked (see chat/useMessageAnchor.ts).
  const listShown = !interactive.sessionInteractive || interactive.showRichView
  const anchor = useMessageAnchor({
    searchParams, setSearchParams, urlChatId, chatId, messages, loadOlder, hasMoreOlder, loadingOlder,
    listShown,
  })
  // The composer's shrink and regrow animate only over the message list:
  // every row the slot gains or loses during an animation re-lays out what
  // else fills it (a live terminal resizes its PTY and redraws, an overlay or
  // a floating Collabora frame re-lays out), so those get an instant change.
  const floatingPaneShown = useDocumentPaneStore((s) => {
    const pane = chatId ? s.byChat[chatId] : undefined
    return !!pane && pane.open && !pane.minimized
  }) && documentPaneForm === 'floating'
  const composerAnimates = !interactive.sessionInteractive && !slotOverlay && !floatingPaneShown

  // Resume / reset chat state when the URL chat changes (chat/useChatUrlEntry.ts).
  useChatUrlEntry({
    ws, agentName, urlChatId, chatId, agentDefaultModel, resetSession, seedExecMode,
    setMessages, currentMsgRef, warmupSends, heldForAgentsRef, thinkingBufRef, setChatId,
    setSessionId, setChatActiveLayer, setSelectedLayer, setWarmingUp, preWarmedRef,
    setTotalCost, setBilledCost, setToolCost, setLimitReached, setLimitWarning,
    setContextUsed, setContextMax, setSessionPlans, setCurrentTodos, setCurrentGoal,
    setMeetingActive, setMeetingParticipants, setMeetingSpeaker, setMeetingRound,
    meetingSpeakerRef, setTurnStartTime, setThinkingActive, setCompressingActive,
    setWorkflows, setPermissionPending, setAborting, setFindBarOpen, setFindInput,
    setFindQuery, setModel, setMode, discardingRef, lastResumedChatIdRef, newChatModeSeededRef,
  })

  // --- Handlers ---

  // The message list's handle: a send pins it to the bottom.
  const messagesHandleRef = useRef<ChatMessagesHandle>(null)
  // A send made from the list (a plan card's buttons, an artifact's or an
  // app's message): the same pin as the composer's.
  const sendFromChat = useCallback((text: string) => {
    messagesHandleRef.current?.pinToBottom()
    handleSendMessage(text)
  }, [handleSendMessage])

  // Eager file uploads — the composer's attachment chips (chat/useChatAttachments.ts).
  const { handleAddFiles, handleAddFolder, handleAddFetched, handleRemoveFile, handleRetryFile } = useChatAttachments({ agentName, draftKey })

  const {
    handleAbort, handleSend, handleSendAgain, mayCancelQueued, shownQueued,
  } = useChatSendHandlers({
    abortedRef, aborting, agentName, agents, agentsLoadFailed, chatActiveLayer, chatExecMode, chatId,
    chatIdRef, currentMsgRef, discardingRef, draftKey, duplexActiveRef, duplexExitNoteRef, duplexSendTyped,
    erroredRef, finalizeAbortedTurn, heldForAgentsRef, interactive, messages, messagesHandleRef, mode, model,
    pendingFiles, pendingImages, preWarmPath, queuedMessages, routeSend, selectedLayer, sentWithBubbleIdRef,
    sentWithBubbleRef, serverKickPendingRef, sessionId, setAborting, setAppsOpen, setMessages,
    setShowRichView, setTurnStartTime, setWarmingUp, urlChatId, user, warmingUp, warmupSends, workspace, ws,
  })
  // A text sent as the person's own message, past their draft and its
  // attachments (the follow card's merge request): the chat's own road, a
  // new chat from the agent's home.
  const sendAsPerson = useCallback((text: string) => handleSend(text, {}), [handleSend])

  const {
    handleAppSendPrompt, handleCancelQueued, handleEditQueued, handleEngage,
    handleEngineSwitchCancel, handleEngineSwitchConfirm, handleImplementPlanCodex, handleInteractiveToggle,
    handleModeChange, handleModelChange, handleNewChat, handlePickNewChatPlace, handleSelectChat,
    handleTerminalExit, handleToggleRichView, voice,
  } = useChatSessionHandlers({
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
    setWorkflows, thinkingBufRef, urlChatId, viewedStreaming, wakeInitiatedRef, wakeRequested, warming,
    warmingUp, warmupSends, workspace, ws, waitingOnCard, latestRef,
  })

  // The DB rich conversation view. Reused as the normal (non-interactive) view
  // AND — via the view-toggle — as an overlay above a live, mounted-but-
  // hidden terminal, so both paths render history identically.
  const messageListView = messages.length === 0 && !warmingUp ? (
    <div className="flex-1 flex items-center justify-center">
      <div className="text-center px-4">
        <h1 className="text-2xl font-bold font-display text-brand-mark mb-1">OtoDock</h1>
        <p className="text-sm text-secondary">
          What can I help you with today?
        </p>
      </div>
    </div>
  ) : (
    // ChatFileProvider makes the markdown file-path chips clickable (resolve →
    // preview); one mount here covers the normal view AND the rich-view overlay.
    <ChatFileProvider chatId={chatId || undefined} agent={agentName}>
      <ChatMessages
        ref={messagesHandleRef}
        messages={messages}
        agentName={agentName}
        agentDisplayName={agentDisplayName}
        agentColor={agentColor}
        chatId={chatId || undefined}
        onPermissionRespond={handlePermissionRespond}
        onPlanReviewResponse={resolvePlanReview}
        onImplementPlan={handleImplementPlan}
        onImplementPlanCodex={handleImplementPlanCodex}
        onQuestionAnswer={handleQuestionAnswer}
        onQuestionAnswerStructured={handleQuestionAnswerStructured}
        dialogsInTerminal={interactive.sessionInteractive}
        questionMicLocked={!mayDrive || !!turnHold.sendLocked || limitReached}
        questionMicDisabled={!ws.connected}
        onSendMessage={sendFromChat}
        onArtifactInteraction={sendArtifactInteraction}
        onPlanFetched={handlePlanFetched}
        streaming={viewedStreaming}
        queuedMessages={shownQueued}
        pendingSteers={pendingSteers}
        onCancelQueued={handleCancelQueued}
        mayCancelQueued={mayCancelQueued}
        onSendAgain={mayDrive ? handleSendAgain : undefined}
        onLoadOlder={loadOlder}
        hasMoreOlder={hasMoreOlder}
        loadingOlder={loadingOlder}
        windowEpoch={windowEpoch}
        openCards={openCards}
        onToggleCard={toggleCard}
      />
    </ChatFileProvider>
  )

  // --- Render ---

  // overflow-clip (both axes): the PresenceHalo canvas deliberately pokes
  // past the viewport sides and bottom — clip (NOT hidden: clip doesn't
  // create a scroll container) so no geometry bug can ever make the page
  // itself pannable/scrollable; children own their scrolling.
  return (
    <div ref={swipeRef} className="flex h-screen-safe bg-surface-page overflow-clip">
      <ResponsiveDrawer open={historyOpen} onClose={() => setHistoryOpen(false)} width="w-64" widthPx={256}>
        <ChatHistory
          chats={chats || []}
          chatPaging={chatPaging}
          pinnedChats={pinnedChats}
          pinnedPaging={pinnedPaging}
          pinnedView={pinnedView}
          onPinnedViewChange={setPinnedView}
          taskChats={taskChats}
          taskPaging={taskPaging}
          activeChatId={chatId}
          agentName={agentName}
          onSelect={handleSelectChat}
          onNew={handleNewChat}
          onNavigate={() => setHistoryOpen(false)}
          tasksMode={tasksMode}
          onTasksModeChange={setTasksMode}
          onMoveChat={() => ws.moveChat()}
          onRenameEditingChange={setRenameEditing}
        />
      </ResponsiveDrawer>

      <SearchProvider query={findBarOpen ? findQuery : ''}>
      <div className="flex-1 flex flex-col min-w-0">
      {/* The banner sits ABOVE the positioning context: the floating TopBar
          and side panels anchor to the inner relative div, so a visible
          banner pushes them down instead of covering them (the z-50 banner
          used to bury the z-20 TopBar and swallow its clicks). */}
      <SetupBanner />
      <ForwardingBanner />
      <ReleaseBanner />
      <ReleaseDialog />
      {/* min-h-0 is load-bearing: as a COLUMN flex item this div's
          min-height:auto tracks its content, so a long chat blows the
          100dvh root open and the DOCUMENT becomes the scroller (input +
          sidebar drift off-screen; the rich view opens at the top). The
          chat must always scroll inside ChatMessages, never the page. */}
      <div className="flex-1 flex flex-col min-w-0 min-h-0 relative">
        {/* Floating top bar */}
        <TopBar
          agentName={agentName || ''}
          displayName={agentDisplayName}
          executionTarget={sessionExecutionTarget}
          fallbackReason={sessionFallbackReason}
          machineName={agentTargetStatus?.machine_name ?? null}
          machineStatus={agentTargetStatus?.state ?? null}
          machineScope={agentTargetStatus?.scope}
          machineLastHeartbeatAgeS={agentTargetStatus?.last_heartbeat_age_s ?? null}
          machineLastSeenIso={agentTargetStatus?.last_seen_iso ?? null}
          onToggleHistory={() => setHistoryOpen(!historyOpen)}
          user={user}
          onLogout={logout}
          onAppSettings={isNative ? () => setAppSettingsOpen(true) : undefined}
          notificationBell={chatNotif.notificationBell}
        />

        {/* The chat column and, docked beside it, the document pane: the
            column narrows as the pane opens. The TopBar spans both. */}
        <div className="flex-1 flex min-h-0 min-w-0">
        <div className="flex-1 flex flex-col min-w-0 min-h-0 relative overflow-clip">

        {/* Find bar */}
        {findBarOpen && (
          <FindBar
            value={findInput} onChange={setFindInput} onClose={closeFindBar}
            canLoadOlder={hasMoreOlder && listShown} loadingOlder={loadingOlder} onLoadOlder={loadOlder}
            anchorPending={anchor.pending} anchorLanded={anchor.landed}
          />
        )}

        <ChatSidePanels
          workspace={workspace} isTaskChat={isTaskChat} taskRun={taskRun} costBilled={costBilled}
          sessionPlans={sessionPlans} currentGoal={currentGoal} meetingActive={meetingActive}
          meetingParticipants={meetingParticipants} meetingSpeaker={meetingSpeaker}
          meetingLeftParticipants={meetingLeftParticipants} currentTodos={currentTodos} workflows={workflows}
          artifacts={artifacts} documentChips={documentChips}
        />

        {/* The empty chat page: the live-sessions strip rides on top of the
            hero, never above the apps. It carries the floating top bar's
            clearance; the hero below centres in what is left. */}
        {showHomeActive && agentName && (
          <ActiveChatsPanel
            variant="home"
            currentAgent={agentName}
            activeChatId={null}
            onSelect={handleSelectChat}
          />
        )}

        {/* Main content area — scrollable, with padding for floating bars.
            The workspace overlay swaps this slot in place when toggled. The
            floating document pane sits over this slot only, above the
            banners and the composer. */}
        <div className="relative flex-1 min-h-0 flex flex-col">
        {workspace.state.open && agentName ? (
          <ChatWorkspaceSlot
            isTaskChat={isTaskChat} currentAgent={currentAgent} taskRun={taskRun} agentName={agentName}
            canManageThisAgent={canManageThisAgent} canWriteThisWorkspace={canWriteThisWorkspace} workspace={workspace}
            recoverRequested={recoverRequested} setRecoverRequested={setRecoverRequested}
          />
        ) : appsActive && agentName ? (
          <div className="flex-1 min-h-0 flex flex-col" data-app-dock>
            <AppsOverlay
              agent={agentName} onSendPrompt={handleAppSendPrompt}
              onSendText={mayDrive && !meetingActive && !limitReached ? sendAsPerson : undefined}
              activeId={appsActiveId} onSelect={selectApp}
              folded={appFocus.folded} onUnfold={appFocus.open}
            />
          </div>
        ) : projectsActive && chatId && agentName ? (
          <div className="flex-1 min-h-0 flex flex-col" data-app-dock>
            <ProjectsOverlay
              agent={agentName}
              chatId={chatId}
              isProjectChat={isProjectChat}
              pins={chatPins}
              onSelectChat={(id) => { setProjectsOpen(false); handleSelectChat(id) }}
              onClose={() => setProjectsOpen(false)}
              onSendPrompt={handleAppSendPrompt}
              folded={appFocus.folded} onUnfold={appFocus.open}
            />
          </div>
        ) : !ws.connected ? (
          <div className="flex-1 flex items-center justify-center text-tertiary text-sm">
            Connecting...
          </div>
        ) : interactive.sessionInteractive ? (
          // Interactive CLI: the live themed terminal replaces the message list.
          // The view-toggle can overlay the DB rich
          // history WITHOUT detaching the PTY — keep TerminalView MOUNTED (hidden
          // when showRichView) so the session keeps streaming + xterm re-fits on
          // return. pt-12 sits just under the floating TopBar (h-12 absolute).
          // (Rich DB view also auto-shows on session death — handleTerminalExit.)
          <>
            <div className={`flex-1 min-h-0 flex-col pt-12 ${interactive.showRichView ? 'hidden' : 'flex'}`}>
              <React.Suspense fallback={
                <div className="flex-1 flex items-center justify-center text-tertiary text-sm">Loading terminal…</div>
              }>
                <TerminalView ws={ws} chatId={chatId || ''} agent={agentName} artifacts={artifacts} onExit={handleTerminalExit}
                              notice={terminalLimitCard(messages)} queued={shownQueued} onCancelQueued={handleCancelQueued}
                              mayCancelQueued={mayCancelQueued} />
              </React.Suspense>
            </div>
            {interactive.showRichView && messageListView}
          </>
        ) : (
          messageListView
        )}
        {chatId && documentPaneForm === 'floating' && (
          <ChatDocumentPane key={chatId} chatId={chatId} placement="floating" hidden={slotOverlay} userSub={user?.sub ?? ''} />
        )}
        </div>

        <ChatBottomPanel fold={{
          folded: appFocus.folded, onOpen: appFocus.open, draft: draftInput, newReply: appFocus.newReply,
          // The message box's own states: no Stop while the agent waits on
          // the person, Stop during the warm-up, "Stopping…" while it stops.
          turn: aborting ? 'stopping' : permissionPending ? 'waiting'
            : viewedStreaming || warmingUp || warming ? 'working' : undefined,
          onStop: ((viewedStreaming && !permissionPending) || warmingUp) && !(turnHold && !turnHold.mayStop) ? handleAbort : undefined,
          notice: notices.shown, onNotices: setNotices,
        }}>
        <ChatBanners
          sessionExecutionTarget={sessionExecutionTarget} sessionFallbackReason={sessionFallbackReason}
          offlineMachineName={offlineMachineName} engineNotice={newChatEngineNotice(preWarmRefusal, agentName, preWarmPath, chatId, user)} chatId={chatId}
          pendingEngineSwitch={pendingEngineSwitch} targetMismatch={targetMismatch}
          phoneCallActive={phoneCallActive && !callLock} platformUpdating={platformUpdating} lockSentence={chatLock} turnLine={turnHold.line ?? ''}
          viewedStreaming={viewedStreaming} warming={warming} ws={ws} agentName={agentName} mode={mode}
          model={model} chatActiveLayer={chatActiveLayer} selectedLayer={selectedLayer}
          interactive={interactive} preWarmedRef={preWarmedRef} preWarmPath={preWarmPath} layers={layers}
          engineSwitchBusy={engineSwitchBusy}
          engineSwitchError={engineSwitchError} handleEngineSwitchConfirm={handleEngineSwitchConfirm}
          handleEngineSwitchCancel={handleEngineSwitchCancel}
        />

        {/* Floating bottom bar — status + input */}
        <ChatComposerBar
          jobsCount={toolJobs.jobs.length}
          jobsBadge={(form) => (
            <ToolJobsBadge jobs={toolJobs.jobs} cancel={toolJobs.cancel} mySub={user?.sub ?? ''}
              canManage={canManageThisAgent} {...form} />
          )}
          viewedStreaming={viewedStreaming} warming={warming} turnStartTime={turnStartTime}
          thinkingActive={thinkingActive} compressingActive={compressingActive} activeAgents={activeAgents}
          mode={mode} pendingEngineSwitch={pendingEngineSwitch} model={model} modelCompound={modelCompound}
          billedCost={billedCost} toolCost={toolCost} costBilled={costBilled} contextUsed={contextUsed} contextMax={contextMax}
          cacheStats={cacheStats} meetingActive={meetingActive} permissionModes={permissionModes}
          agentLayerModels={agentLayerModels} modelGroups={modelGroups}
          interactiveAvailable={interactiveAvailable} interactive={interactive}
          interactiveLocked={interactiveLocked} pickersLockReason={pickersLockReason || (turnHold.line ?? '')}
          handleInteractiveToggle={handleInteractiveToggle}
          handleToggleRichView={handleToggleRichView} isTaskChat={isTaskChat} chatId={chatId} agentName={agentName}
          ws={ws} composerLockReason={chatLock} turnHold={turnHold}
          handleModeChange={handleModeChange} handleModelChange={handleModelChange}
          chatActiveLayer={chatActiveLayer} effectiveLayer={effectiveLayer}
          supportsCompact={supportsCompact(layers, effectiveLayer)} limitReached={limitReached}
          limitReachedInfo={limitReachedInfo} engineLabels={engineLabels(layers)}
          limitWarning={limitWarning} setLimitWarning={setLimitWarning} draftInput={draftInput}
          setDraftInput={setDraftInput} handleSend={handleSend} handleAbort={handleAbort}
          handleEditQueued={handleEditQueued} handleEngage={handleEngage} permissionPending={permissionPending}
          warmingUp={warmingUp} aborting={aborting} queuedMessages={queuedMessages} editText={editText}
          setEditText={setEditText} pendingImages={pendingImages} draftKey={draftKey}
          pendingFiles={pendingFiles} handleAddFiles={handleAddFiles} handleAddFolder={handleAddFolder} handleAddFetched={handleAddFetched}
          handleRemoveFile={handleRemoveFile}
          handleRetryFile={handleRetryFile} workspace={workspace} appsActive={appsActive}
          toggleApps={toggleApps}
          projectsActive={projectsActive} isProjectChat={isProjectChat} dockAvailable={dockAvailable}
          toggleDock={toggleDock}
          voice={voice} composerAnimates={composerAnimates}
          targetSlot={<RunsOnChip chatId={chatId} agentName={agentName ?? ''} disabledReason={viewedStreaming || warming
            ? 'Finish or stop the current turn before moving the chat.' : ''}
            engine={effectiveLayer}
            pickedPlace={!chatId && newChatPlace && newChatPlace.agent === agentName ? newChatPlace.target : ''}
            onPickPlace={handlePickNewChatPlace} />}
        />
        </ChatBottomPanel>
        </div>
        {chatId && documentPaneForm === 'docked' && (
          <ChatDocumentPane key={chatId} chatId={chatId} placement="docked" hidden={slotOverlay} userSub={user?.sub ?? ''} />
        )}
        </div>
      </div>
      </div>
      </SearchProvider>

      {/* Notification toasts (fixed position, always rendered) */}
      {chatNotif.notificationToast}

      {/* App settings modal (native only) */}
      <AppSettingsModal open={appSettingsOpen} onClose={() => setAppSettingsOpen(false)} />
    </div>
  )
}
