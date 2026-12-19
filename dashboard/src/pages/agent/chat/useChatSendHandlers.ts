/**
 * useChatSendHandlers: the chat page's sends. The composer's send with its
 * routes (a live terminal, a held first send, a cold chat's warmup), the
 * turn-ended card's Resume and Send again, the queue's chips and Stop.
 */
import { useCallback, useEffect, useMemo, type RefObject, type Dispatch, type SetStateAction } from 'react'
import type { useAgents } from '../../../api/agents'
import type { PendingImage, PendingFile } from '../../../components/chat/ChatInput'
import type { MessageBlock, DisplayMessage, ChatMessagesHandle } from '../../../components/chat/types'
import type { useAuth } from '../../../contexts/AuthContext'
import type { WireImage } from '../../../hooks/dashboardWs/sends'
import { currentDashboardTheme, type useInteractiveChat } from '../../../hooks/useInteractiveChat'
import { liveBubbleId } from '../../../lib/chat/liveBubbleId'
import { noteTurnSent } from '../../../lib/device/storeReview'
import { sendAgainAction, isPersonMessage } from '../../../lib/messageBlocks'
import { isAdmin } from '../../../lib/permissions'
import { useChatStore } from '../../../store/chatStore'
import type { AttachedFileMeta, QueuedMessage } from '../../../store/types'
import type { useAgentChatStream } from './useAgentChatStream'
import type { useChatDuplexVoice } from './useChatDuplexVoice'
import type { useModelEngineSelection } from './useModelEngineSelection'
import type { useOverlayPanels } from './useOverlayPanels'

// The agent reads this note, never a person: its words are the model's cue.
const DUPLEX_EXIT_NOTE = '[The user left the live spoken conversation mode — this is normal typed chat again; respond normally in text.]\n\n'

export type ChatSendHandlersParams =
  Pick<ReturnType<typeof useChatDuplexVoice>, 'duplexExitNoteRef'>
  & Pick<ReturnType<typeof useAgentChatStream>,
    | 'abortedRef' | 'aborting' | 'chatId' | 'chatIdRef' | 'currentMsgRef' | 'discardingRef' | 'erroredRef'
    | 'finalizeAbortedTurn' | 'messages' | 'mode' | 'model' | 'sentWithBubbleIdRef' | 'sentWithBubbleRef'
    | 'serverKickPendingRef' | 'sessionId' | 'setAborting' | 'setMessages' | 'setTurnStartTime'
    | 'warmupSends' | 'ws'>
  & Pick<ReturnType<typeof useOverlayPanels>, 'setAppsOpen' | 'workspace'>
  & Pick<ReturnType<typeof useInteractiveChat>, 'chatExecMode' | 'routeSend' | 'setShowRichView'>
  & Pick<ReturnType<typeof useModelEngineSelection>, 'chatActiveLayer' | 'preWarmPath' | 'selectedLayer'>
  & Pick<ReturnType<typeof useAuth>, 'user'>
  & {
    agentName: string | undefined
    agents: ReturnType<typeof useAgents>['data']
    agentsLoadFailed: ReturnType<typeof useAgents>['isError']
    draftKey: string
    duplexActiveRef: RefObject<boolean>
    duplexSendTyped: (text: string) => boolean
    heldForAgentsRef: RefObject<{ text: string; images?: WireImage[]; files?: Array<{ path: string; name: string; }>; } | null>
    interactive: ReturnType<typeof useInteractiveChat>
    messagesHandleRef: RefObject<ChatMessagesHandle | null>
    pendingFiles: PendingFile[]
    pendingImages: PendingImage[]
    queuedMessages: QueuedMessage[]
    setWarmingUp: Dispatch<SetStateAction<boolean>>
    urlChatId: string | undefined
    warmingUp: boolean
  }

// The page's refs and state setters arrive as parameters here, so the hook
// rules cannot see they are stable, and the dependency lists leave them out.
/* eslint-disable react-hooks/exhaustive-deps */
export function useChatSendHandlers({
  abortedRef, aborting, agentName, agents, agentsLoadFailed, chatActiveLayer, chatExecMode, chatId, chatIdRef,
  currentMsgRef, discardingRef, draftKey, duplexActiveRef, duplexExitNoteRef, duplexSendTyped, erroredRef,
  finalizeAbortedTurn, heldForAgentsRef, interactive, messages, messagesHandleRef, mode, model, pendingFiles,
  pendingImages, preWarmPath, queuedMessages, routeSend, selectedLayer, sentWithBubbleIdRef,
  sentWithBubbleRef, serverKickPendingRef, sessionId, setAborting, setAppsOpen, setMessages, setShowRichView,
  setTurnStartTime, setWarmingUp, urlChatId, user, warmingUp, warmupSends, workspace, ws,
}: ChatSendHandlersParams) {
  const handleSend = useCallback(
    (text: string, again?: { images?: PendingImage[]; files?: PendingFile[] }) => {
      if (!agentName) return
      // This person's own send: back to the newest message, even from far up.
      messagesHandleRef.current?.pinToBottom()
      // Live conversation: a typed send rides the duplex socket as a
      // SPOKEN-mode turn — the reply comes back as TTS, and none of the
      // overlay-closing below runs (an open app view survives the
      // send). Attachments can't ride the frame — fall through to a
      // normal typed send when any are pending, or if the socket is gone.
      // Send again (the turn-ended card) is a typed turn of its own.
      if (!again && duplexActiveRef.current && pendingImages.length === 0
          && pendingFiles.length === 0 && duplexSendTyped(text)) {
        if (draftKey) useChatStore.getState().clearDraft(draftKey)
        return
      }
      if (duplexExitNoteRef.current && duplexExitNoteRef.current === chatId) {
        duplexExitNoteRef.current = null
        text = DUPLEX_EXIT_NOTE + text
      }
      abortedRef.current = false  // Reset abort guard on new send
      discardingRef.current = false  // User is sending — accept events
      noteTurnSent(chatIdRef.current)  // the store rating counts only this page's turns
      erroredRef.current = false  // a new turn: its own done refetches as usual
      // Draft persisted only as long as it's unsent. Clear immediately so a
      // tab crash mid-streaming doesn't leave the just-sent text dangling.
      // Send again leaves the composer as it is.
      if (draftKey && !again) useChatStore.getState().clearDraft(draftKey)
      // Drop the workspace/apps overlay when the user sends — they're done
      // browsing and should see the turn. The path/view memory persists so
      // re-opening returns to the same folder/tab.
      if (workspace.state.open) workspace.closeWorkspace()
      setAppsOpen(false)

      // Capture pending images and files before clearing. Files were uploaded eagerly
      // on pick, so each has uploadedPath set by now (the Send button is disabled
      // while any upload is still in-flight).
      // Send again (the turn-ended card) carries the last prompt's own
      // attachments by their saved paths and leaves the composer's alone.
      const images = again
        ? (again.images?.length ? again.images : undefined)
        : pendingImages.length > 0 ? [...pendingImages] : undefined
      const files = again
        ? (again.files?.length ? again.files : undefined)
        : pendingFiles.length > 0 ? [...pendingFiles] : undefined
      if (draftKey && !again) {
        if (images) useChatStore.getState().setPendingImages(draftKey, [])
        if (files) useChatStore.getState().setPendingFiles(draftKey, [])
      }

      const uploadedFiles: AttachedFileMeta[] | undefined = files
        ?.filter(f => f.uploadedPath)
        .map(f => ({ path: f.uploadedPath!, name: f.name, ...(f.folder ? { folder: true } : {}) }))

      // Helper: add user bubble + empty assistant placeholder (shows typing dots)
      const addUserAndPlaceholder = (text: string) => {
        const msgId = liveBubbleId('user')
        // Build blocks: file badges + image thumbnails + text
        const blocks: MessageBlock[] = []
        if (uploadedFiles?.length) {
          blocks.push({ type: 'file_attachments', files: uploadedFiles })
        }
        if (images) {
          // A fresh photo renders from its data URL; one handed back from a
          // cancelled queued message from its saved path (the files URL).
          blocks.push({
            type: 'image_attachments',
            images: images.map(i => i.base64 ?? i.name),
            paths: images.some(i => i.path) ? images.map(i => i.path ?? null) : undefined,
          })
        }
        blocks.push({ type: 'text', content: text })

        const userMsg: DisplayMessage = {
          id: msgId,
          role: 'user',
          blocks,
          createdAt: new Date().toISOString(),
        }
        const assistantPlaceholder: DisplayMessage = {
          id: liveBubbleId('stream'),
          role: 'assistant',
          blocks: [],
          createdAt: new Date().toISOString(),
        }
        currentMsgRef.current = assistantPlaceholder
        setMessages((prev) => [...prev, userMsg, assistantPlaceholder])
        setTurnStartTime(Date.now())
      }

      const wsImages = images?.map(i => ({ base64: i.base64, path: i.path, name: i.name }))
      const wsFiles = uploadedFiles?.length ? uploadedFiles : undefined

      // First send racing the agents query: with no explicit per-chat mode and
      // the agents list still loading, the effective mode is UNKNOWABLE —
      // `interactiveMode` computes false only because the agent default hasn't
      // arrived, so routing now would commit a default-interactive agent's
      // first send to headless. Hold the send exactly like a during-warmup
      // queue (bubble + warming badge now, server-kick adoption armed); the
      // flush effect below routes it when the query settles. A failed query
      // never holds (routing falls back to what we have).
      if (!sessionId && !warmingUp && agents === undefined && !agentsLoadFailed && !chatExecMode) {
        addUserAndPlaceholder(text)
        sentWithBubbleRef.current = text
        sentWithBubbleIdRef.current = null
        setWarmingUp(true)
        serverKickPendingRef.current = { chatId: chatId || null }
        heldForAgentsRef.current = { text, images: wsImages, files: wsFiles }
        return
      }

      // Interactive CLI: the human drives the PTY directly. A live
      // session → write the line straight to the terminal; toggle-on with
      // nothing live yet → cold-start an interactive warmup (the cold start adds
      // the bubble too — reused to stream into if the backend declines). Returns
      // null when not interactive, so we fall through to the normal `-p` path.
      const routed = routeSend(text, {
        chatId, sessionId, warmingUp,
        warmupParams: {
          agentName, chatId: chatId || undefined, mode, model,
          layer: chatActiveLayer ?? selectedLayer ?? undefined,
        },
        onColdStart: () => {
          addUserAndPlaceholder(text)
          sentWithBubbleRef.current = text
          sentWithBubbleIdRef.current = null
          setWarmingUp(true)
          // A cold interactive send carries its text with the warmup (Codex
          // argv / Claude server submit) — if the backend DECLINES interactive
          // it server-kicks that text as a -p turn, so arm the adoption like
          // the -p cold path below.
          serverKickPendingRef.current = { chatId: chatId || null }
        },
        images: wsImages, files: wsFiles,
      })
      if (routed) {
        // Sending while reviewing the rich history → snap back to the live
        // terminal so the input lands + the response streams in view.
        setShowRichView(false)
        return
      }

      if (sessionId && chatId) {
        if (ws.streaming) {
          ws.sendMessage(text, chatId, wsImages, wsFiles)
        } else {
          addUserAndPlaceholder(text)
          sentWithBubbleRef.current = text
          sentWithBubbleIdRef.current = ws.sendMessage(text, chatId, wsImages, wsFiles)
        }
      } else if (!warmingUp) {
        addUserAndPlaceholder(text)
        setWarmingUp(true)
        serverKickPendingRef.current = { chatId: chatId || null }  // adopt the server-kicked turn on warmup_ready
        // The bubble's markers: a chat another page is warming queues this
        // text instead, and its chip (naming the id the warmup carries)
        // takes the bubble's place.
        sentWithBubbleRef.current = text
        // Server-owned first turn: the prompt rides WITH warmup —
        // the backend persists it at send-time and kicks the turn on
        // warmup_ready, so it runs even if we navigate away / refresh during
        // spawn. No client-side pending message for the first turn.
        // Pass the explicit per-chat execution_mode so this -p spawn is
        // self-contained: routeSend already returned null (NOT interactive), but a
        // brand-new chat has no row for the toggle's changeExecutionMode to persist
        // into, and a toggle-then-send-fast races that write — so without the mode
        // ON the warmup the backend falls back to the agent default (interactive)
        // and the terminal opens despite the toggle being OFF. `'' → undefined`
        // keeps an unset chat following the agent default (no pinning).
        // ALWAYS carry the dashboard theme: the backend may still resolve this
        // warmup to interactive (agent default + unset override, or a dead
        // interactive chat re-warmed by a plain send) and would otherwise seed
        // the TUI dark — a light dashboard then gets a dark terminal (the
        // e88020d attach ack makes the xterm follow the baked theme). Ignored
        // for -p spawns.
        // A new chat always names its engine (the committed one, the
        // person's pick, else the one resolved for them): the server would
        // fall back to the agent's default otherwise.
        sentWithBubbleIdRef.current = ws.warmup(agentName, chatId || undefined, mode, model, chatActiveLayer ?? selectedLayer ?? (urlChatId ? undefined : preWarmPath), { text, images: wsImages, files: wsFiles }, chatExecMode || undefined, currentDashboardTheme()) ?? null
      } else {
        // A send while the chat gets ready: kept, in order, behind its
        // first message (chat/useWarmupSends.ts).
        warmupSends.send(text, wsImages, wsFiles)
      }
    },
    [agentName, sessionId, chatId, mode, model, chatActiveLayer, selectedLayer, ws, warmingUp, agents, agentsLoadFailed,
      routeSend, setShowRichView, chatExecMode, pendingImages, pendingFiles, workspace, draftKey, duplexSendTyped,
      urlChatId, preWarmPath,
      warmupSends, setMessages, setAppsOpen, setTurnStartTime, abortedRef, currentMsgRef, discardingRef, erroredRef,
      chatIdRef, duplexExitNoteRef, sentWithBubbleRef, sentWithBubbleIdRef, serverKickPendingRef],
  )

  /* eslint-enable react-hooks/exhaustive-deps */

  // Flush a send held above once the agents query settles: route it with the
  // now-known effective mode. The bubble/badge/kick-adoption were set at hold
  // time, so the cold-start callback is a no-op and ctx.warmingUp is passed
  // false (the "warmup" in flight is our own hold, not a real spawn).
  useEffect(() => {
    if (agents === undefined && !agentsLoadFailed) return
    const held = heldForAgentsRef.current
    if (!held || !agentName) return
    heldForAgentsRef.current = null
    const routed = routeSend(held.text, {
      chatId, sessionId, warmingUp: false,
      warmupParams: { agentName, chatId: chatId || undefined, mode, model, layer: chatActiveLayer ?? selectedLayer ?? undefined },
      onColdStart: () => {},
      images: held.images, files: held.files,
    })
    if (routed) return
    // Not interactive → the normal server-owned headless first turn (same
    // call as the un-held send path).
    sentWithBubbleIdRef.current = ws.warmup(agentName, chatId || undefined, mode, model, chatActiveLayer ?? selectedLayer ?? undefined, { text: held.text, images: held.images, files: held.files }, chatExecMode || undefined, currentDashboardTheme()) ?? null
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agents, agentsLoadFailed, interactive.routeSend])

  /* eslint-disable react-hooks/exhaustive-deps */

  // A chip is its author's to cancel (an admin's: any); a chip a 1.7.0
  // proxy minted names no author.
  const mayCancelQueued = useCallback(
    (item: QueuedMessage) => !warmupSends.chips.some((c) => c.queueId === item.queueId)
      && (!item.authorSub || item.authorSub === user?.sub || isAdmin(user)),
    [user, warmupSends.chips],
  )
  // The chips a warmup still holds (no chat id yet) show after the queue's.
  const shownQueued = useMemo(
    () => (warmupSends.chips.length ? [...queuedMessages, ...warmupSends.chips] : queuedMessages),
    [queuedMessages, warmupSends.chips],
  )

  // The turn-ended card's button (sendAgainAction): Resume sends one short
  // message once the turn had started; Send again sends the person's
  // messages of the turn that ended (the one the card is in, an earlier
  // turn's card included) as one new turn, verbatim.
  const handleSendAgain = useCallback((messageId: string) => {
    const again = sendAgainAction(messages, messageId)
    if (again) handleSend(again.text, { images: again.images, files: again.files })
  }, [handleSend, messages])

  const handleAbort = useCallback(() => {
    if (warmingUp) {
      // Cancel before warmup completes: what was typed meanwhile goes back
      // to the composer (the proxy returns what it already queued).
      warmupSends.handBack()
      heldForAgentsRef.current = null  // a send held on the agents query is cancelled too
      setWarmingUp(false)
      // Remove the user message bubble that was added on send
      setMessages((prev) => {
        if (isPersonMessage(prev[prev.length - 1])) {
          return prev.slice(0, -1)
        }
        return prev
      })
      setTurnStartTime(null)
      // Tell the backend to cancel the in-flight spawn too — without this the
      // server finishes warming and runs the server-kicked first turn anyway
      // (the "stop while getting ready didn't stop codex" bug). The backend
      // flags the warming chat, lets the spawn finish, then kills the session
      // and suppresses the first turn (abort-during-spawn).
      ws.abort()
      return
    }
    if (aborting) return  // Already aborting — don't send again
    abortedRef.current = true  // Guard against stale chunks
    setAborting(true)  // Disable stop button, show "Stopping..."
    ws.abort()
    // Run the cleanup immediately rather than waiting for the server's
    // `aborted` event. The server confirmation may be dropped on a flaky
    // network and was the root cause of stuck spinners reported by users.
    // `finalizeAbortedTurn` is idempotent so the duplicate run from
    // `onAborted` is harmless.
    finalizeAbortedTurn()
  }, [ws, warmingUp, aborting, finalizeAbortedTurn, warmupSends, setMessages, setAborting, setTurnStartTime, setWarmingUp, abortedRef])

  return {
    handleAbort, handleSend, handleSendAgain, mayCancelQueued, shownQueued,
  }
}
