import type { ActiveChat, ChatList } from '../../api/chats'
import { CHAT_PHASE } from '../../lib/status/chat'
import { chatTargetsKey, type ChatTargets } from '../../api/remoteMachines'
import { OUT, WIRE } from '../../api/wireEvents'
import { cardKey } from '@/api/cards'
import { isForShownChat } from '../../lib/chat/shownChat'
import { isTaskChatId } from '../../lib/session/kind'
import { noteStreaming, useTurnHolderStore } from '@/store/turnHolderStore'
import { readMarkConfirmed } from '../../lib/chat/readMarks'
import { targetMismatchOf, useChatStore } from '@/store/chatStore'
import { toQueuedMessage } from '@/store/types'
import { returnToComposer } from './sends'
import type { FrameContext } from './frameContext'

/** The chat around the turn: its warm-up, its history, its queue, its status, its moves and settings. False when the frame is none of these. */
export function chatFrames(frame: FrameContext): boolean {
  const { autoAttachRef, cb, currentChatId, lastTitleInvalidateAt, msg, queryClient, sentRef, setStreaming, streamingRef, taskChatsInvalidateTimer, titleInvalidatedIds, transferredNewChats, unseenTurnRef, viewOnlyArmedRef, viewOnlyChatRef, ws } = frame
  switch (msg.type) {
    case WIRE.PRE_WARMUP_READY:
      cb.onPreWarmupReady?.(msg)
      break
    case WIRE.PRE_WARMUP_REFUSED:
      cb.onPreWarmupRefused?.(msg)
      break
    case WIRE.WARMUP_READY:
      if (msg.chat_id) {
        useChatStore.getState().finishWarmup(msg.chat_id, {
          execution_path: msg.execution_path,
          execution_target: msg.execution_target,
          fallback_reason: msg.fallback_reason,
          turn_open: msg.turn_open,
          // Pin-vs-current-target mismatch (owner/admin frames only).
          // null when the fields are absent so a stale mismatch clears
          // — the fresh warmup after a successful move carries none.
          target_mismatch: targetMismatchOf(msg),
        })
      }
      cb.onWarmupReady?.(msg)
      break
    case WIRE.WARMUP_STARTED:
      // Order matters: transfer the new-chat draft FIRST so the slice
      // for the freshly-minted chat_id carries it; beginWarmup then
      // merges (does not replace) so the draft survives.
      // Three guards, each load-bearing. `new_chat`: the frame also
      // fires for an existing chat re-warmed by a send, and that frame
      // must never take the new-chat page's draft. Strict null: only
      // the new-chat page (viewedChatId === null) holds a draft that
      // may move — an open chat (a string) or an opt-out consumer
      // (undefined) keeps its hands off. Once per id: a reconnect from
      // the new-chat page replays the still-warming minted chat's
      // frame, new_chat and all, and would move a draft typed since.
      if (msg.chat_id && msg.agent && msg.new_chat === true
          && cb.viewedChatId === null
          && !transferredNewChats.current.has(msg.chat_id)) {
        transferredNewChats.current.add(msg.chat_id)
        useChatStore.getState().transferNewChatToChat(msg.agent, msg.chat_id)
      }
      useChatStore.getState().beginWarmup(msg.chat_id, {
        agent: msg.agent,
        execution_path: msg.execution_path,
        execution_target: msg.execution_target,
      })
      // Adopt the new chat_id as the current focus. The previous
      // `if (!currentChatId.current)` guard was wrong: a 2nd new
      // chat in the same WS session would leave currentChatId
      // pointing at the FIRST chat, so subsequent done/aborted
      // events would mark the wrong chat as ready and the sidebar
      // streaming dot would stick on the new chat. warmup_started
      // is the signal that "this is the chat we're now working on" —
      // EXCEPT when the user already navigated to a different chat
      // while the spawn ran in the background (viewedChatId set and
      // mismatched): repointing then would mis-key done/aborted/
      // live-state handling at a chat the user left.
      {
        const vc = cb.viewedChatId
        if (vc === undefined || vc === msg.chat_id || (vc === null && msg.new_chat === true)) {
          currentChatId.current = msg.chat_id
        }
      }
      cb.onWarmupStarted?.(msg)
      break
    case WIRE.WARMUP_HEARTBEAT:
      useChatStore.getState().touchHeartbeat(msg.chat_id)
      break
    case WIRE.WARMUP_FAILED:
      if (msg.chat_id) useChatStore.getState().failWarmup(msg.chat_id, msg.error || 'warmup failed')
      cb.onWarmupFailed?.(msg)
      break
    case WIRE.CHAT_MOVE_PROGRESS:
      // A running move's copy: into the chat's targets entry when one
      // is cached (every chip that shows the chat draws the ring);
      // chat_moved's refetch ends it.
      queryClient.setQueryData<ChatTargets>(chatTargetsKey(msg.chat_id), (old) => (old
        ? { ...old, moving: { to_label: old.moving?.to_label || msg.to_label,
                              progress: { done: msg.done, total: msg.total, phase: msg.phase } } }
        : old))
      break
    case WIRE.CHAT_MOVED:
      // A move's outcome, broadcast to every tab that sees the chat (the
      // mover's included): ok, memory, move_id, label, from_label and the
      // message. The consumer re-resumes the chat so the fresh warmup runs
      // where it went (or where it stayed). A refusal comes as a standard
      // error frame instead.
      cb.onChatMoved?.(msg)
      break
    case WIRE.CHAT_VIEW_ONLY:
      // The resume was answered read-only: a call drives the chat. The
      // frame precedes that history; the ready status ends the state.
      viewOnlyChatRef.current = msg.chat_id
      viewOnlyArmedRef.current = true
      cb.onChatViewOnly?.(msg)
      break
    case WIRE.ENGINE_SWITCHED:
      // Cross-engine switch: direct ack to the acting socket AND a
      // per-user broadcast to sibling tabs — consumers must be
      // idempotent (the actor receives it twice).
      cb.onEngineSwitched?.(msg)
      break
    case WIRE.SWITCH_ENGINE_DENIED:
      // Dedicated frame (NOT the generic error rail — that only
      // renders into an open stream bubble, invisible on the idle dead
      // chats this op runs on). Rendered inside the switch dialog.
      cb.onSwitchEngineDenied?.(msg)
      break
    case WIRE.LIVENESS:
      // probe_liveness answer — lazy process_alive refresh for the
      // bound chat (fired when the model dropdown opens).
      cb.onLiveness?.(msg)
      break
    case WIRE.TARGET_MISMATCH:
      useChatStore.getState().setTargetMismatch(msg.chat_id, targetMismatchOf(msg))
      break
    case WIRE.MODE_CHANGED:
      cb.onModeChanged?.(msg.mode, msg.refusal)
      break
    case WIRE.MODEL_CHANGED:
      cb.onModelChanged?.(msg.model)
      break
    case WIRE.EXECUTION_MODE_CHANGED:
      cb.onExecutionModeChanged?.(msg)
      break
    case WIRE.CHAT_HISTORY:
      // A history no view-only frame announced (the chat is its own
      // again), or another chat's (a navigation): the state ends.
      if (viewOnlyChatRef.current !== null
          && (!viewOnlyArmedRef.current || viewOnlyChatRef.current !== msg.chat_id)) {
        viewOnlyChatRef.current = null
        cb.onChatViewOnly?.(null)
      }
      viewOnlyArmedRef.current = false
      if (unseenTurnRef.current === msg.chat_id) unseenTurnRef.current = null
      useTurnHolderStore.getState().note(msg.chat_id || '', msg.turn_for)
      cb.onChatHistory?.(msg)
      break
    case WIRE.CHAT_HISTORY_DELTA:
      // The pump poll's deltas repeat the frame; one without it says
      // the chat is its own again.
      if (!viewOnlyArmedRef.current && viewOnlyChatRef.current === msg.chat_id) {
        viewOnlyChatRef.current = null
        cb.onChatViewOnly?.(null)
      }
      viewOnlyArmedRef.current = false
      cb.onChatHistoryDelta?.(msg)
      break
    case WIRE.QUEUED: {
      // The chat's queue (any chat: the frame is chat-routed). A chip
      // from a 1.7.0 proxy (no queue id) takes the page's own path. A
      // chip of a task chat viewed through a sibling run is filed
      // under the viewed chat and remembers the queue's own chat (the
      // cancel names it).
      const qChat = msg.view_chat_id || msg.chat_id
      if (msg.queue_id && qChat) {
        const chip = toQueuedMessage(msg)
        if (msg.view_chat_id && msg.chat_id && msg.chat_id !== msg.view_chat_id) {
          chip.queueChatId = msg.chat_id
        }
        useChatStore.getState().addQueuedMessage(qChat, msg.index, chip)
      }
      if (msg.queue_id) sentRef.current.delete(msg.queue_id)
      if (!qChat || qChat === cb.viewedChatId) cb.onQueued?.(msg)
      break
    }
    case WIRE.STEERED:
      // Mid-turn steer accepted by the engine — the message is part of
      // the RUNNING turn (no queue entry, no new turn starts).
      if (msg.queue_id) sentRef.current.delete(msg.queue_id)
      cb.onSteered?.(msg)
      break
    case WIRE.QUEUE_REMOVED: {
      // The chip leaves whichever slice holds it (a task chat viewed
      // through a sibling run files it under the viewed chat; the
      // frame names the queue's chat).
      const rChat = msg.chat_id || currentChatId.current
      const held = msg.queue_id ? useChatStore.getState().findQueuedChat(msg.queue_id) : null
      if (msg.queue_id && rChat) {
        useChatStore.getState().removeQueuedMessage(rChat, { queueId: msg.queue_id })
      }
      // The author's copy hands the text and the attachments back to
      // the composer of the chat they were typed into. A 1.7.0 proxy
      // sends them on every copy, with no `returned`.
      if ((msg.returned || !msg.queue_id)
          && (msg.text || msg.images?.length || msg.files?.length)) {
        returnToComposer(held ?? rChat, msg, cb)
      }
      cb.onQueueRemoved?.(msg)
      break
    }
    case WIRE.QUEUE_SENT: {
      // Key the slice by the FRAME's chat, not the viewed chat: its
      // chips go (from whichever slice holds them) and its turn runs;
      // the socket's own turn state moves only for the chat this view
      // shows.
      const qsChatId = msg.chat_id || currentChatId.current
      if (qsChatId) {
        const st = useChatStore.getState()
        // A turn that took no queued message (a nudge, an utterance)
        // names none: the chips stay.
        if (msg.queue_ids?.length) st.clearQueuedMessages(qsChatId, msg.queue_ids)
        st.setStreaming(qsChatId)
      }
      for (const id of msg.queue_ids ?? []) sentRef.current.delete(id)
      if ((!msg.chat_id || msg.chat_id === cb.viewedChatId)
          && viewOnlyChatRef.current !== qsChatId) {
        // A call's turns emit this for the chat they drive; this
        // socket streams nothing of it and no done would clear the flag.
        setStreaming(true)
        cb.onQueueSent?.(msg)
      }
      break
    }
    case WIRE.QUEUE_CLEARED:
      // The chips of the chat the frame names leave (a cancel, a Stop,
      // a failed turn, a refused delivery), whichever chat this view
      // shows; the author's copy hands them back to its composer. An
      // untagged frame acknowledges a clear the page already applied.
      if (msg.chat_id) {
        const st = useChatStore.getState()
        const held = msg.queue_ids?.length ? st.findQueuedChat(msg.queue_ids[0]) : null
        // A card's answer that left unsent opened its card again: the
        // card reads its state anew and offers its buttons.
        const cleared = new Set(msg.queue_ids ?? [])
        for (const slice of Object.values(st.byChat)) {
          for (const m of slice.queuedMessages) {
            if (m.card && m.queueId && cleared.has(m.queueId)) {
              void queryClient.invalidateQueries({ queryKey: cardKey(m.card.card_id) })
            }
          }
        }
        st.clearQueuedMessages(msg.chat_id, msg.queue_ids)
        if (msg.returned && (msg.text || msg.images?.length || msg.files?.length)) {
          returnToComposer(held ?? msg.chat_id, msg, cb)
        }
      }
      break
    case WIRE.QUEUE_SNAPSHOT: {
      // Backend-authoritative reconciliation on resume_chat — replaces
      // any reload-persisted queuedMessages with the chat's queue as
      // the proxy holds it. Strict replace, backend wins. The resume's
      // snapshot of a task chat viewed through a sibling run names the
      // queue's chat (`queue_chat_id`); the audience's names it as
      // `chat_id` and each entry the chat its author viewed: either
      // way a chip is filed under the viewed chat and remembers the
      // queue's.
      if (msg.chat_id) {
        const entries = Array.isArray(msg.messages) ? msg.messages : []
        const groups = new Map<string, ReturnType<typeof toQueuedMessage>[]>([[msg.chat_id, []]])
        for (const e of entries) {
          const chip = toQueuedMessage(e)
          const view = msg.queue_chat_id ? msg.chat_id : (e.view_chat_id || msg.chat_id)
          const queueChat = msg.queue_chat_id || msg.chat_id
          if (queueChat !== view) chip.queueChatId = queueChat
          const list = groups.get(view) ?? []
          list.push(chip)
          groups.set(view, list)
        }
        const st = useChatStore.getState()
        for (const [cid, list] of groups) st.setQueuedMessages(cid, list)
      }
      break
    }
    case WIRE.SERVER_TURN_START:
      // A server-initiated turn (bg-nudge review / delegate-result
      // synthesis) is now streaming on this chat. No user-send flipped the
      // generating state, so do it here — the timer shows + Send becomes
      // Stop. The existing 'done'/'aborted' handlers clear it. Only the
      // view of that chat: another chat's turn lights its dot alone.
      if (isForShownChat(msg.chat_id, cb.viewedChatId)) {
        setStreaming(true)
        cb.onServerTurnStart?.(msg)  // start the live turn timer (no user-send did)
      }
      {
        const sChatId: string = msg.chat_id || currentChatId.current || ''
        if (sChatId) useChatStore.getState().setStreaming(sChatId)
      }
      break
    case WIRE.CHAT_STATUS:
      // Authoritative per-chat live-dot signal, broadcast to ALL this user's
      // connections — lights/clears the sidebar dot for a chat generating
      // in the BACKGROUND, regardless of which chat this socket is viewing.
      if (msg.chat_id) {
        if (msg.status === CHAT_PHASE.STREAMING) {
          useChatStore.getState().setStreaming(msg.chat_id)
          noteStreaming(msg.chat_id, msg)
          if (msg.chat_id === cb.viewedChatId && !streamingRef.current) unseenTurnRef.current = msg.chat_id
          // Auto-attach: a pump started server-side on the chat this
          // socket is ALREADY viewing (delegate echo, queued task run
          // leaving the park) — the open page never re-attaches on its
          // own (resume fires only on navigation), so the stream stayed
          // invisible until a reload.
          {
            const viewed = cb.viewedChatId
            if (viewed && msg.chat_id === viewed
                && currentChatId.current === viewed
                && !streamingRef.current
                && !cb.isViewedChatPtyLive?.()
                && autoAttachRef.current !== viewed
                && viewOnlyChatRef.current !== viewed) {
              autoAttachRef.current = viewed
              ws.send(JSON.stringify({ type: OUT.RESUME_CHAT, chat_id: viewed }))
            }
          }
          // An attach reads the turn's rows: nothing is unseen then.
          if (autoAttachRef.current === msg.chat_id && unseenTurnRef.current === msg.chat_id) {
            unseenTurnRef.current = null
          }
        } else {
          if (autoAttachRef.current === msg.chat_id) autoAttachRef.current = null
          useChatStore.getState().setReady(msg.chat_id)
          useTurnHolderStore.getState().clear(msg.chat_id)
          const unseen = unseenTurnRef.current === msg.chat_id
          if (unseen) unseenTurnRef.current = null
          if (viewOnlyChatRef.current === msg.chat_id) {
            // The call that drove the chat ended: the chat is its own
            // again, so the page reloads it whole (the call's rows and
            // the reply that closed it). This socket streamed nothing
            // of the chat, so its own flag is cleared, not consulted:
            // a queue_sent that came before the first frame set it, and
            // no done ever reached a socket that never attached.
            viewOnlyChatRef.current = null
            viewOnlyArmedRef.current = false
            cb.onChatViewOnly?.(null)
            setStreaming(false)
            const viewed = cb.viewedChatId
            if (viewed && msg.chat_id === viewed
                && currentChatId.current === viewed
                && !cb.isViewedChatPtyLive?.()) {
              ws.send(JSON.stringify({ type: OUT.RESUME_CHAT, chat_id: viewed }))
            }
          } else if (unseen && !streamingRef.current && msg.chat_id === cb.viewedChatId
              && currentChatId.current === msg.chat_id && !cb.isViewedChatPtyLive?.()) {
            // A turn this page did not see ended (the rows it wrote
            // came after the history this page shows): read them.
            ws.send(JSON.stringify({ type: OUT.RESUME_CHAT, chat_id: msg.chat_id }))
          }
          // A turn just finished somewhere the user isn't looking →
          // flip the sidebar unread dot immediately (the server row
          // confirms on the next list refetch). A finish on the VIEWED
          // chat while the tab is visible is read on arrival — the
          // page's chat_read triggers clear it. Task chats never flip:
          // tasks carry no unread state anywhere (notifications cover
          // completion) — this is the flag's only true-setter.
          const viewed = cb.viewedChatId
          if (!isTaskChatId(msg.chat_id)
              && (msg.chat_id !== viewed || document.visibilityState === 'hidden')) {
            useChatStore.getState().setUnread(msg.chat_id, true)
          }
        }
      }
      break
    case WIRE.CHAT_STATUS_SNAPSHOT: {
      // The authoritative "streaming right now" set, sent on connect and
      // again after the proxy's notify queue dropped a status frame —
      // clears stale streaming dots from missed frames and lights ones
      // this client never saw start (mirror of satellite_update_sync).
      const live = new Set<string>((msg.chat_ids as string[]) || [])
      const store = useChatStore.getState()
      for (const [cid, slice] of Object.entries(store.byChat)) {
        if (slice.status === CHAT_PHASE.STREAMING && !live.has(cid)) store.setReady(cid)
      }
      for (const cid of live) store.setStreaming(cid)
      break
    }
    case WIRE.CHAT_READ:
      // Someone (this tab, this user's other tab, or any user of a
      // shared-only chat) opened the chat — drop the unread dot everywhere.
      if (msg.chat_id) {
        useChatStore.getState().setUnread(msg.chat_id, false)
        readMarkConfirmed(msg.chat_id)
      }
      break
    case WIRE.TITLE_UPDATED: {
      // Patch the Active-now seed in place: its rows render straight from
      // this cache, and a retitle landing AFTER the seed fetch (auto-title
      // of a still-streaming chat) otherwise shows the stale pre-title
      // until the next natural refetch.
      let matched = false
      queryClient.setQueryData<ActiveChat[]>(['active-chats'], (old) =>
        old?.map((r) => {
          if (r.id !== msg.chat_id) return r
          matched = true
          return { ...r, title: msg.title }
        }))
      if (!matched) {
        // No row to patch — the frame beat the chat's appearance in the
        // widget cache. Refetch the seed, BOUNDED: once per chat id +
        // a per-id 5s cooldown, so a rename burst (task-definition
        // rename fans one frame per live run) can't turn into a
        // refetch storm — and can't swallow another chat's only frame,
        // which a shared timestamp did. Renamed idle chats hit this
        // too — the per-id set is what keeps that cheap. If the burned
        // invalidate's refetch races empty (chat still warming), the
        // hook's bounded reseed retry is the backstop.
        const now = Date.now()
        if (!titleInvalidatedIds.current.has(msg.chat_id) &&
            now - (lastTitleInvalidateAt.current.get(msg.chat_id) ?? 0) > 5000) {
          titleInvalidatedIds.current.add(msg.chat_id)
          lastTitleInvalidateAt.current.set(msg.chat_id, now)
          queryClient.invalidateQueries({ queryKey: ['active-chats'] })
        }
      }
      // Task rows label from task_name/chat title — keep the task list
      // fresh on OTHER clients. Scoped to task- ids (uuid worker chats
      // ride onTitleUpdated → refetchChats) and debounced.
      if (typeof msg.chat_id === 'string' && isTaskChatId(msg.chat_id)) {
        if (taskChatsInvalidateTimer.current) {
          clearTimeout(taskChatsInvalidateTimer.current)
        }
        taskChatsInvalidateTimer.current = setTimeout(() => {
          taskChatsInvalidateTimer.current = null
          queryClient.invalidateQueries({ queryKey: ['task-chats'] })
        }, 400)
      }
      cb.onTitleUpdated?.(msg)
      break
    }
    case WIRE.CHAT_ROWS:
      cb.onChatRows?.(msg)
      break
    case WIRE.CHAT_META:
      // Orchestrator stamp (project adoption / first delegation): patch
      // the cached chat rows so the sidebar accent + Dock gate flip
      // immediately instead of on the chats poll.
      queryClient.setQueriesData<ChatList>({ queryKey: ['chats'] }, (old) => old && {
        ...old,
        chats: old.chats.map((c) => (c.id === msg.chat_id
          ? {
              ...c,
              ...(msg.delegate_role ? { delegate_role: msg.delegate_role } : {}),
              ...(msg.project_id ? { project_id: msg.project_id } : {}),
            }
          : c)),
      })
      if (msg.chat_id) {
        queryClient.invalidateQueries({ queryKey: ['chat-project', msg.chat_id] })
      }
      break
    case WIRE.LIVE_STATE: {
      // streaming === false is a residual snapshot (turn ended, bg
      // subagents still running) — restore badges without flipping the
      // input/stop state to "live".
      setStreaming(msg.streaming !== false)
      const lsChatId = msg.chat_id || currentChatId.current
      if (lsChatId && msg.streaming !== false) {
        useChatStore.getState().setStreaming(lsChatId)
      }
      cb.onLiveState?.(msg)
      break
    }
    default:
      return false
  }
  return true
}
