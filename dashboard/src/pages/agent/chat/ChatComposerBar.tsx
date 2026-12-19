/**
 * ChatComposerBar — AgentChat's floating bottom bar: ChatStatusBar, the usage
 * limit banner + warning toast, and ChatInput (its duplex `voice` prop is
 * built by pages/agent/chat/useChatDuplexVoice.ts).
 * Presentational: every value is computed by the page. `ChatBottomPanel`
 * holds it with the banners above it and draws the fade over the chat.
 */
import { useContext, useLayoutEffect, useRef, useState, type JSX, type ReactNode } from 'react'
import { createPortal, flushSync } from 'react-dom'
import type { useChatStream } from '../../../hooks/useChatStream'
import type { useInteractiveChat } from '../../../hooks/useInteractiveChat'
import { utf8ToB64 } from '../../../hooks/useInteractiveChat'
import type { useWorkspaceState } from '../../../hooks/useWorkspaceState'
import type { LayerCapabilities } from '../../../api/agents'
import type { computeModelGroups } from '../../../lib/models/modelGroups'
import { useChatStore } from '../../../store/chatStore'
import ChatStatusBar from '../../../components/chat/ChatStatusBar'
import { BADGE_FLOAT_SLOT, BadgeFloatSlot, badgePlacement } from '../../../lib/chat/badgeFloat'
import ChatInput, { PendingImage, PendingFile } from '../../../components/chat/ChatInput'
import type { QueuedMessage } from '../../../store/types'
import type { TurnHold } from '../../../hooks/chatStream/useTurnHolder'
import type { ChatInputVoice } from '../../../components/chat/ChatInput'
import TerminalControlBar from '../../../components/chat/terminal/TerminalControlBar'
import { describeLimitReached, describeLimitWarning } from '../../../components/usage/poolCap'
import { usePrimaryPointerCoarse } from '../../../hooks/usePrimaryPointerCoarse'
import { withSendHint } from '../../../lib/chat/composerKeys'
import type { CollectedItems } from '../../../lib/droppedItems'
import { DONT_ASK_MODE, modeBusyReason, runsWithoutAsking } from '../../../lib/engines/modes'
import { COMPOSER_COLUMN, COMPOSER_INSET, TOAST } from '../../../components/ui/classes'
import Fold from '../../../components/ui/Fold'

type Stream = ReturnType<typeof useChatStream>

interface Props {
  // ChatStatusBar
  viewedStreaming: boolean
  /** The chat's running tool jobs, beside "Commands" (ToolJobsBadge), and
   *  how many run. */
  jobsBadge?: (form: { float: boolean; compact: boolean }) => ReactNode
  jobsCount?: number
  warming: boolean
  turnStartTime: Stream['turnStartTime']
  thinkingActive: boolean
  compressingActive: boolean
  activeAgents: Stream['activeAgents']
  mode: string
  pendingEngineSwitch: { layer: string; model: string } | null
  model: string
  modelCompound: string
  billedCost: number
  toolCost: number
  costBilled: Stream['costBilled']
  contextUsed: number
  contextMax: number
  cacheStats: Stream['cacheStats']
  meetingActive: boolean
  permissionModes: string[] | undefined
  agentLayerModels: LayerCapabilities['models']
  modelGroups: ReturnType<typeof computeModelGroups>
  interactiveAvailable: boolean
  interactive: ReturnType<typeof useInteractiveChat>
  interactiveLocked: boolean
  /** Non-empty on a chat that runs as the agent this person may not drive:
   *  locks the mode, model and terminal pickers, with this as the reason. */
  pickersLockReason: string
  /** Another person's turn on a shared chat (useTurnHolder): Send off, and
   *  Stop only for its person or a manager. */
  turnHold?: TurnHold
  handleInteractiveToggle: (next: boolean) => void
  handleToggleRichView: () => void
  isTaskChat: boolean
  chatId: string | null
  agentName?: string
  ws: Stream['ws']
  handleModeChange: (m: string) => void
  handleModelChange: (compound: string) => void
  chatActiveLayer: string | null
  effectiveLayer: string
  // The effective engine compacts on request (its descriptor's
  // behaviour.supports_compact — lib/engines supportsCompact).
  supportsCompact: boolean
  // Usage limit banner + toast
  limitReached: boolean
  limitReachedInfo: Stream['limitReachedInfo']
  limitWarning: Stream['limitWarning']
  setLimitWarning: Stream['setLimitWarning']
  /** Engine id → label (lib/engines engineLabels over the page's catalog), so
   *  the banner names the engine whose pool cap blocked the turn. */
  engineLabels: Record<string, string>
  // ChatInput
  draftInput: string
  setDraftInput: (text: string) => void
  handleSend: (text: string) => void
  handleAbort: () => void
  handleEditQueued: () => void
  handleEngage: () => void
  permissionPending: boolean
  warmingUp: boolean
  aborting: boolean
  queuedMessages: QueuedMessage[]
  editText: Stream['editText']
  setEditText: Stream['setEditText']
  pendingImages: PendingImage[]
  draftKey: string
  pendingFiles: PendingFile[]
  handleAddFiles: (files: PendingFile[]) => void
  handleAddFolder: (name: string, items: CollectedItems | Promise<CollectedItems>) => void
  handleAddFetched: (name: string, load: (signal: AbortSignal) => Promise<File>) => void
  handleRemoveFile: (id: string) => void
  handleRetryFile: (id: string) => void
  workspace: ReturnType<typeof useWorkspaceState>
  appsActive: boolean
  toggleApps: () => void
  projectsActive: boolean
  isProjectChat: boolean
  dockAvailable: boolean
  toggleDock: () => void
  // ChatInput's duplex voice controls — built by pages/agent/chat/useChatDuplexVoice.ts
  voice: ChatInputVoice
  /** Animate the composer's shrink and regrow (ChatInput `animateHeight`). */
  composerAnimates: boolean
  /** The chat's "Runs on" chip, rendered by ChatStatusBar beside the mode
   *  and model controls. */
  targetSlot?: JSX.Element
  /** Non-empty while the chat is read-only for this person: the
   *  composer is disabled and says why. */
  composerLockReason?: string
}

export default function ChatComposerBar({
  jobsBadge,
  jobsCount,
  viewedStreaming, warming, turnStartTime, thinkingActive, compressingActive, activeAgents,
  mode, pendingEngineSwitch, model, modelCompound, billedCost, toolCost, costBilled, contextUsed,
  contextMax, cacheStats, meetingActive, permissionModes, agentLayerModels, modelGroups,
  interactiveAvailable, interactive, interactiveLocked, pickersLockReason, turnHold, handleInteractiveToggle,
  handleToggleRichView, isTaskChat, chatId, agentName, ws, handleModeChange, handleModelChange,
  chatActiveLayer, supportsCompact,
  limitReached, limitReachedInfo, limitWarning, setLimitWarning, engineLabels,
  draftInput, setDraftInput, handleSend, handleAbort, handleEditQueued, handleEngage,
  permissionPending, warmingUp, aborting, queuedMessages, editText, setEditText,
  pendingImages, draftKey, pendingFiles, handleAddFiles, handleAddFolder, handleAddFetched, handleRemoveFile, handleRetryFile,
  workspace, appsActive, toggleApps,
  projectsActive, isProjectChat, dockAvailable, toggleDock,
  voice, composerAnimates, targetSlot, composerLockReason = '',
}: Props) {
  const touchPrimary = usePrimaryPointerCoarse()
  // A phone's badges float over the chat or the terminal; over the
  // workspace, an app or the projects they keep their row.
  const badges = badgePlacement(useContext(BadgeFloatSlot), {
    workspaceOpen: workspace.state.open, appsActive, projectsActive,
    sessionInteractive: interactive.sessionInteractive, showRichView: interactive.showRichView,
  })
  return (
    <div data-composer-bar className="shrink-0 relative bg-surface-page">
      <div className={COMPOSER_COLUMN}>
        <ChatStatusBar
          streaming={viewedStreaming}
          jobsBadge={jobsBadge}
          jobsCount={jobsCount}
          warming={warming}
          startTime={turnStartTime}
          thinkingActive={thinkingActive}
          compressingActive={compressingActive}
          activeAgents={activeAgents}
          mode={runsWithoutAsking(mode) ? DONT_ASK_MODE : mode}
          // While a cross-engine pick is pending these are DISPLAY-ONLY
          // overrides — the real `model` state stays on the chat's
          // engine (it feeds handleSend/pre-warm; mutating it would warm
          // the wrong engine if the switch is cancelled).
          model={pendingEngineSwitch ? pendingEngineSwitch.model : model}
          modelValue={pendingEngineSwitch
            ? `${pendingEngineSwitch.layer}::${pendingEngineSwitch.model}`
            : modelCompound}
          costUsd={billedCost}
          toolCostUsd={toolCost}
          costBilled={costBilled}
          contextUsed={contextUsed}
          contextMax={contextMax}
          cacheStats={cacheStats}
          meetingActive={meetingActive}
          permissionModes={permissionModes}
          modelOptions={agentLayerModels}
          modelGroups={modelGroups}
          // No terminal toggle on a task chat.
          interactiveAvailable={interactiveAvailable && !isTaskChat}
          interactiveOn={interactive.interactiveMode}
          interactiveDisabled={interactiveLocked || !!pickersLockReason}
          onInteractiveToggle={handleInteractiveToggle}
          richViewAvailable={interactive.sessionInteractive}
          richViewActive={interactive.showRichView}
          onToggleRichView={handleToggleRichView}
          modeBusyReason={modeBusyReason({
            terminalLive: interactive.sessionInteractive, terminalChat: interactive.interactiveMode,
            switching: interactive.switching, starting: warming || warmingUp, turnRuns: viewedStreaming,
          })}
          interactiveActive={interactive.interactiveMode || interactive.sessionInteractive}
          // A task run's PERMISSIONS are the run's fact ('auto'
          // posture) — display-only. Its MODEL (1.5) follows the same
          // rule as every chat: while the run/session is alive the
          // picker offers the active engine's models only
          // (computeModelGroups), once dead the cross-engine expansion
          // + confirm flow applies — follow-up turns resolve
          // model/engine from the chat row, so the pick governs
          // exactly those. Interactive PTY sessions stay locked (the
          // terminal owns its process).
          modelLocked={interactive.sessionInteractive || interactive.switching || !!pickersLockReason}
          modeLocked={isTaskChat || !!pickersLockReason}
          lockReason={pickersLockReason || undefined}
          leftSlot={interactive.sessionInteractive && chatId
            ? <TerminalControlBar className="flex-1 min-w-0" send={(seq) => ws.sendPtyInput(chatId, utf8ToB64(seq))} />
            : undefined}
          targetSlot={targetSlot}
          badgeFloat={badges.float}
          terminalShown={badges.compact}
          onModeChange={handleModeChange}
          onModelChange={handleModelChange}
          // Lazy liveness re-probe on dropdown open (committed chats
          // only): headless idle-reap emits no frame, so without this
          // the cross-engine options never appear on a chat that died
          // while being viewed.
          onModelMenuOpen={chatId && chatActiveLayer
            ? () => ws.probeLiveness()
            : undefined}
          onCompactContext={
            // Manual compaction is offered where the engine's descriptor
            // declares it (behaviour.supports_compact — Codex's
            // thread/compact/start today) and headless-only (interactive
            // users type /compact in the TUI); hidden while a compaction is
            // already in flight.
            supportsCompact
            && !interactive.sessionInteractive && !compressingActive
              ? () => ws.compactContext()
              : undefined
          }
        />
      </div>
      {/* Usage limit banner — names the budget that blocked (platform
          budget, own API-key budget, or the subscription pool cap). */}
      {limitReached && (
        <div className={COMPOSER_INSET}>
          <div data-testid="limit-banner" className={`${COMPOSER_COLUMN} mb-2 p-3 rounded-card bg-status-danger-bg border border-status-danger-border text-sm text-status-danger-fg`}>
            <strong>{describeLimitReached(limitReachedInfo, engineLabels).title}</strong>{' '}
            {describeLimitReached(limitReachedInfo, engineLabels).body}
          </div>
        </div>
      )}
      {/* Usage limit warning toast: on the page's body, so it stays usable
          while the panel is folded (inert). */}
      {limitWarning && createPortal(
        <div className={`fixed top-4 right-4 z-50 max-w-sm p-4 ${TOAST} border-l-4 border-l-status-warning-solid text-sm`}>
          <div className="flex items-start gap-2">
            <span className="text-status-warning-solid text-lg leading-none">&#9888;</span>
            <div>
              <p className="font-medium text-status-warning-fg">Usage limit warning</p>
              <p className="text-secondary mt-0.5">{describeLimitWarning(limitWarning, engineLabels)}</p>
            </div>
            <button onClick={() => setLimitWarning(null)} className="text-tertiary hover:text-primary ml-auto">&times;</button>
          </div>
        </div>,
        document.body,
      )}
      <ChatInput
        value={draftInput}
        agentName={agentName}
        draftKey={draftKey}
        onChange={setDraftInput}
        onSend={handleSend}
        onAbort={turnHold && !turnHold.mayStop ? undefined : handleAbort}
        onEditQueued={handleEditQueued}
        onEngage={handleEngage}
        disabled={!ws.connected || limitReached || !!composerLockReason}
        sendDisabled={!!pendingEngineSwitch || !!turnHold?.sendLocked}
        streaming={(viewedStreaming && !permissionPending) || warmingUp}
        queueable={viewedStreaming && !permissionPending && !warmingUp}
        aborting={aborting}
        // A notice above says why the box is locked: said once, there.
        placeholder={composerLockReason || limitReached || turnHold?.sendLocked ? '' : (pendingEngineSwitch
          ? 'Confirm or cancel the engine switch first…'
          : withSendHint(viewedStreaming ? 'Type to queue a message' : 'Type a message', touchPrimary))}
        queuedCount={queuedMessages.length}
        editText={editText}
        onClearEditText={() => setEditText(null)}
        pendingImages={pendingImages}
        onAddImages={(imgs) => draftKey && useChatStore.getState().addPendingImages(draftKey, imgs)}
        onRemoveImage={(id) => draftKey && useChatStore.getState().removePendingImage(draftKey, id)}
        pendingFiles={pendingFiles}
        onAddFiles={handleAddFiles}
        onAddFolder={handleAddFolder}
        onAddFetched={handleAddFetched}
        onRemoveFile={handleRemoveFile}
        onRetryFile={handleRetryFile}
        workspaceOpen={workspace.state.open}
        onToggleWorkspace={workspace.toggleWorkspace}
        workspaceHasNewMessage={workspace.state.hasNewMessage}
        appsOpen={appsActive}
        onToggleApps={toggleApps}
        projectsOpen={projectsActive}
        dockKind={isProjectChat ? 'project' : 'chat'}
        onToggleProjects={dockAvailable ? toggleDock : undefined}
        voice={voice}
        animateHeight={composerAnimates}
      />
    </div>
  )
}

/** What the turn does, as the message box shows it: working, waiting on
 *  the person (an approval or a question), stopping; none while nothing runs. */
export type PillTurn = 'working' | 'waiting' | 'stopping'

/** The bottom panel folded while a docked app has the focus on a screen
 *  short of room (useDockedAppFocus): what the pill shows, and its taps. */
export interface PanelFold {
  folded: boolean
  onOpen: () => void
  draft: string
  turn?: PillTurn
  newReply: boolean
  /** The banners above the message box show a notice. */
  notice: boolean
  /** The message box's own Stop, offered as the message box offers it. */
  onStop?: () => void
  /** What the banners show now: a notice, and one that asks for the person
   *  (a button: Move, Retry, a switch to confirm). */
  onNotices?: (notices: { shown: boolean; asks: boolean }) => void
}

const TURN_WORDS: Record<PillTurn, string> = { working: 'Working', waiting: 'Needs you', stopping: 'Stopping…' }

/** The pill's state in words, for the status line a screen reader hears. */
function pillState({ turn, newReply, notice }: Pick<PanelFold, 'turn' | 'newReply' | 'notice'>): string {
  return [
    turn === 'working' ? 'A turn is running.' : turn === 'waiting' ? 'The agent needs you.' : turn === 'stopping' ? 'The turn is stopping.' : '',
    newReply ? 'A new reply arrived.' : '',
    notice ? 'A notice shows above the message box.' : '',
  ].filter(Boolean).join(' ')
}

/** The folded panel: one line that opens it again, with the draft's first
 *  words, what the turn does (with the message box's own Stop when it offers
 *  one), a mark when a reply arrived since, and one while a notice shows. The
 *  whole row is the pill: a press on its Stop is no leaving of the app. */
function ComposerPill({ draft, turn, newReply, notice, onOpen, onStop }: Omit<PanelFold, 'folded' | 'onNotices'>) {
  const first = draft.trim().split('\n')[0]
  return (
    <div className={`${COMPOSER_INSET} pt-1 pb-[max(0.5rem,env(safe-area-inset-bottom))]`}>
      <div data-composer-pill className={`${COMPOSER_COLUMN} flex h-10 items-center rounded-full border border-default bg-surface-card shadow-elevation-1`}>
        <button
          type="button"
          onClick={onOpen}
          title="Open the message box"
          className="flex h-full min-w-0 flex-1 items-center gap-2 rounded-full px-4 text-left text-sm transition-colors hover:bg-surface-hover"
        >
          <span className="sr-only">Open the message box: </span>
          {turn && (
            <span aria-hidden="true" className={`h-2 w-2 shrink-0 rounded-full ${turn === 'waiting' ? 'bg-status-warning-solid'
              : 'bg-action animate-pulse motion-reduce:animate-none'}`} />
          )}
          <span className={`min-w-0 flex-1 truncate ${first ? 'text-primary' : 'text-tertiary'}`}>
            {first || 'Type a message'}
          </span>
          {turn && (
            <span className={`shrink-0 text-xs ${turn === 'waiting' ? 'font-medium text-status-warning-fg' : 'text-secondary'}`}>
              {TURN_WORDS[turn]}
            </span>
          )}
          {notice && (
            <span className="shrink-0 rounded-full border border-status-info-border bg-status-info-bg px-2 py-0.5 text-3xs font-medium text-status-info-fg">Notice</span>
          )}
          {newReply && (
            <span className="shrink-0 rounded-full bg-action px-2 py-0.5 text-3xs font-medium text-action-fg">New reply</span>
          )}
        </button>
        {turn === 'working' && onStop && (
          <button
            type="button"
            onClick={onStop}
            aria-label="Stop"
            title="Stop"
            className="mr-1 flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-secondary transition-colors hover:bg-surface-hover hover:text-primary"
          >
            <span aria-hidden="true" className="h-3 w-3 rounded-[2px] bg-current" />
          </button>
        )}
      </div>
    </div>
  )
}

/** The chat page's bottom panel: the banners, the lock line and the
 *  composer, on the page colour. The fade over the chat's last lines sits
 *  above the whole panel, so it never covers a banner, and so does the slot
 *  a phone's status badges float in. Folded (`fold`), its content stays
 *  mounted under the pill; a tap on the pill opens it and puts the focus in
 *  the box within the same tap (a phone opens its keyboard only then). It
 *  tells the page what the banners show (`onNotices`), read from what they
 *  draw, so a notice with a button can hold the panel open. */
export function ChatBottomPanel({ children, fold }: { children: ReactNode; fold?: PanelFold }) {
  // Set in the commit's layout phase, so the first paint already has it.
  const [badgeSlot, setBadgeSlot] = useState<HTMLDivElement | null>(null)
  const panelRef = useRef<HTMLDivElement>(null)
  const folded = !!fold?.folded
  const onNotices = fold?.onNotices
  const noticesRef = useRef({ shown: false, asks: false })
  useLayoutEffect(() => {
    const banners = panelRef.current?.querySelector('[data-chat-banners]')
    if (!banners || !onNotices) return
    const read = () => {
      const next = { shown: banners.childElementCount > 0, asks: !!banners.querySelector('button') }
      if (next.shown === noticesRef.current.shown && next.asks === noticesRef.current.asks) return
      noticesRef.current = next
      onNotices(next)
    }
    read()
    const watch = new MutationObserver(read)
    watch.observe(banners, { childList: true, subtree: true })
    return () => watch.disconnect()
  }, [onNotices])
  const open = () => {
    if (!fold) return
    flushSync(() => fold.onOpen())
    panelRef.current?.querySelector('[data-composer-bar]')?.querySelector('textarea')?.focus()
  }
  return (
    <div ref={panelRef} data-chat-bottom className="shrink-0 relative bg-surface-page">
      <div
        data-composer-fade
        aria-hidden="true"
        className="absolute left-0 right-0 bottom-full h-4 bg-linear-to-t from-surface-page to-transparent pointer-events-none"
      />
      <div ref={setBadgeSlot} data-badge-float className={BADGE_FLOAT_SLOT} />
      {/* Mounted before it has words, so its first state is announced. */}
      {fold && <p role="status" className="sr-only">{folded ? pillState(fold) : ''}</p>}
      <Fold folded={folded} standIn={fold && (
        <ComposerPill
          draft={fold.draft} turn={fold.turn} newReply={fold.newReply} notice={fold.notice} onStop={fold.onStop} onOpen={open}
        />
      )}>
        <BadgeFloatSlot.Provider value={badgeSlot}>{children}</BadgeFloatSlot.Provider>
      </Fold>
    </div>
  )
}
