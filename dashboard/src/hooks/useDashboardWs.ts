/**
 * useDashboardWs: the single dashboard WebSocket connection, its connect,
 * reconnect, ping and idle lifecycle and its senders. Each frame goes to the
 * handlers of `dashboardWs/` (the turn's stream, the chat around it, the
 * platform's own frames) over one context the hook builds per frame from its
 * refs, so they read the hook's latest state. The frame
 * types and the callbacks' shape are in useDashboardWs.types.
 */
import { useRef, useState, useCallback, useEffect, useMemo, useLayoutEffect } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { fetchActiveChats } from '../api/chats'

import { useChatStore } from '@/store/chatStore'
import { useInstallStore } from '@/store/installStore'
import { useTransferStore } from '@/store/transferStore'
import { CATALOG_RESYNC, emitAppLive, releaseCatalogSender, resendCatalogSubscriptions, setCatalogSender } from '../lib/appLive'
import { releaseFocusSender, resendFocus, setFocusSender } from '../lib/focus'
import { markChatRead, releaseReadSender, setReadSender } from '../lib/chat/readMarks'
import type { WsCallbacks } from './useDashboardWs.types'
import { CHAT_PHASE } from '../lib/status/chat'
import { OUT, isWireType, type WireFrame, type WireType } from '../api/wireEvents'
import { frameIsForShownChat } from '../lib/chat/shownChat'
import { callNative } from '../lib/nativeBridge'
import { sessionStillValid } from '../api/auth'
import { debugWarn, logError } from '../lib/debug/log'
import { isRecord } from '../lib/json/guards'
import { isNativePlatform } from '../audio/types'
import { noteFold } from '../lib/nativeBridge'
import { AUTO_REVIEW_MODE } from '../lib/engines/modes'
import { refreshMachinePlaces } from '../api/remoteMachines'
import { mintQueueId, wireImage, type WireImage } from './dashboardWs/sends'
import type { FrameContext } from './dashboardWs/frameContext'
import { streamFrames } from './dashboardWs/streamFrames'
import { chatFrames } from './dashboardWs/chatFrames'
import { platformFrames } from './dashboardWs/platformFrames'

// The frames, their per-chat flag (a per-chat frame of another chat, or one
// carrying words that name no chat, is dropped before dispatch by
// lib/chat/shownChat.ts) and the messages this hook sends are the wire
// catalogue's (api/wireEvents.ts).

// A frame type the catalogue does not know warns ONCE per type per page:
// an older bundle dropped it silently, this one says so and still hands it
// to the bus. A catalogued frame without a case is silent.
const warnedFrameTypes = new Set<string>()

/** The close code of a dashboard socket held by the forced password change
 *  or 2FA enrolment (proxy ``ws/dashboard_socket_life.py`` ``WS_CLOSE_GATE``); the close
 *  reason names the gate. */
export const WS_CLOSE_GATE = 4403
// The server closes an open socket 4001 when its session no longer holds
// (signed out, signed out everywhere, the person removed); the tab asks
// /auth/me before it reconnects into the same refusal.
export const WS_CLOSE_SESSION = 4001

function warnUnknownFrame(type: unknown): void {
  const key = String(type)
  if (warnedFrameTypes.has(key)) return
  warnedFrameTypes.add(key)
  debugWarn(`[ws] frame type not in the catalogue: ${key} (api/wireEvents.ts)`)
}
export function _resetUnknownFrameWarningsForTests(): void { warnedFrameTypes.clear() }

// The idle clock: five minutes without input on the tab.
const IDLE_MS = 5 * 60 * 1000

// A socket's drop: close it and run its teardown at once. A dead socket's
// close event can come minutes after its close() (or never), when a newer
// socket already took its place.
const socketDrops = new WeakMap<WebSocket, () => void>()

function dropSocket(ws: WebSocket) {
  const drop = socketDrops.get(ws)
  if (drop) drop()
  else ws.close()
}

// The sends remembered by their queue id, newest kept.
const SENT_MEMORY = 16

export function useDashboardWs(callbacks: WsCallbacks) {
  const wsRef = useRef<WebSocket | null>(null)
  // Stable app singleton — captured by the once-created onmessage closure to
  // patch query caches (Active-now titles) without a consumer in the loop.
  const queryClient = useQueryClient()
  // Generic frame subscribers (frameType → set of handlers), used by features
  // that own their own state outside the WsCallbacks object — currently the
  // interactive terminal (pty_output/pty_exit/pty_permission). Dispatched after
  // the frame handlers, so per-chat gating still applies. Keeps interactive logic
  // out of the useChatStream monolith.
  const frameSubsRef = useRef<Map<string, Set<(msg: WireFrame) => void>>>(new Map())
  const [connected, setConnected] = useState(false)
  const [_streaming, _setStreaming] = useState(false)
  // Latest-value ref so async handlers (ws.onclose lives inside a
  // useCallback([]) created once on mount) read the CURRENT streaming state
  // rather than the mount-time value — otherwise the mid-stream reload
  // recovery below never fires.
  const streamingRef = useRef(_streaming)
  useLayoutEffect(() => { streamingRef.current = _streaming })
  // One auto-attach per streaming episode of the viewed chat (chat_status
  // handler): set synchronously on send, cleared when the chat leaves
  // streaming — the backend echoes chat_status streaming straight to the
  // socket that resumes, so deriving this from store state would loop.
  const autoAttachRef = useRef<string | null>(null)
  // The viewed chat a chat_view_only frame named (a phone call drives it):
  // no auto-attach while it holds, this socket's own streaming flag stays
  // off (the call's turns emit queue_sent for the chat and no done follows
  // for a socket that never attached), and a full resume when its status
  // reads ready. The frame precedes every read-only history and delta; the
  // armed flag marks the one that follows it, so a history or delta WITHOUT
  // one (the re-resume's, a reconnect's after the call) and another chat's
  // history (a navigation) clear the state.
  const viewOnlyChatRef = useRef<string | null>(null)
  const viewOnlyArmedRef = useRef(false)
  // Wrap setStreaming to also notify Android native (controls background wake lock)
  const streaming = _streaming
  const setStreaming = useCallback((value: boolean) => {
    _setStreaming(value)
    callNative('setStreaming', value)
  }, [])
  const callbacksRef = useRef(callbacks)
  useLayoutEffect(() => { callbacksRef.current = callbacks })
  const reconnectTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const reconnectDelay = useRef(1000)
  const intentionalClose = useRef(false)
  const pingTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const healthCheckTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const pongReceived = useRef(true)
  const missedPongs = useRef(0)
  // Track current chatId so we can re-resume on reconnect
  const currentChatId = useRef<string | null>(null)
  // What each `chat` frame sent and to which chat, by its queue id, until
  // its chip, its steer or its turn confirms it or that chat's turn ends: a
  // refusal naming the id hands it back to the composer of the chat it was
  // typed into. Small and bounded (the newest sends).
  const sentRef = useRef<Map<string, { chatId: string; text: string; images?: WireImage[];
                                        files?: Array<{ path: string; name: string; folder?: boolean }> }>>(new Map())
  const forgetSent = (chatId: string) => {
    for (const [id, sent] of sentRef.current) {
      if (!chatId || sent.chatId === chatId) sentRef.current.delete(id)
    }
  }
  /** A send kept by its queue id until its turn or its refusal (a few at most). */
  const rememberSent = useCallback((id: string, sent: { chatId: string; text: string; images?: WireImage[];
                                                         files?: Array<{ path: string; name: string; folder?: boolean }> }) => {
    const all = sentRef.current
    all.set(id, sent)
    while (all.size > SENT_MEMORY) {
      const oldest = all.keys().next().value
      if (oldest === undefined) break
      all.delete(oldest)
    }
  }, [])
  const reconnectedRef = useRef(false)
  // The viewed chat when a turn began there that this page neither drives
  // nor saw (another device drove it, a phone call): no done reaches a
  // socket that never attached, so its ready reloads the chat. A history
  // read since then, or a done, clears it.
  const unseenTurnRef = useRef<string | null>(null)
  // Each open socket's number, and the one a cold send's warmup began on: a
  // warmup the server lost with a restart is ended only when it began on an
  // earlier socket than the one that reads the active chats.
  const socketGenRef = useRef(0)
  const warmupGenRef = useRef(0)
  // Minted chat ids whose warmup_started already moved the new-chat draft:
  // a reconnect replays a still-warming chat's frame (resume_chat) and the
  // draft typed on the new-chat page since then must stay where it is.
  const transferredNewChats = useRef<Set<string>>(new Set())
  // title_updated fallback-invalidation bounds (see the handler): once per
  // chat id + a PER-ID cooldown so rename bursts can't refetch-storm the
  // Active-now seed; plus the debounce for the task-list invalidation. The
  // cooldown must be per id, never shared — a global timestamp let a rename
  // burst on chat X swallow the only frame chat Y ever gets.
  const titleInvalidatedIds = useRef<Set<string>>(new Set())
  const lastTitleInvalidateAt = useRef<Map<string, number>>(new Map())
  const taskChatsInvalidateTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const placesRefreshTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  // Track last reported IANA timezone so we can re-send on visibility change
  // when the user crosses time zones (laptop closed in Athens, opened in NYC).
  const lastSentTz = useRef<string | null>(null)
  // Idle detection — user is treated as inactive after 5 min of no input even
  // when the tab is still visible (e.g. laptop maximized at the office while
  // they're away at coffee). Backend then routes notifications to native push
  // instead of a toast nobody is around to hear.
  const idleTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const isIdleRef = useRef(false)
  // Last presence tri-state sent to the backend — 'active' (visible + recent
  // input), 'away' (visible but input-idle: user stepped away from an open
  // dashboard), 'idle' (hidden tab). Dedupes redundant sends; a boolean here
  // would swallow the away→hidden transition (both are "not active").
  const lastSentState = useRef<string | null>(null)
  // Throttle for activity-event handler — mousemove fires many times per
  // second; we only need to bump the idle timer at most once per second.
  const lastActivityResetAt = useRef(0)

  // 5-minute idle threshold. Matches typical "away" timeouts (Slack/Discord) and is short
  // enough that an unattended laptop hands off to the user's phone within a coffee break.

  // Compute (visible AND !idle) and send the corresponding user_active / user_idle to the
  // backend, deduped. `force=true` bypasses the dedup and is used on ws.onopen so the backend
  // doesn't sit on its default `active=true` assumption when the tab opens already hidden or
  // the user has been idle through a reconnect.
  const sendActiveState = useCallback((ws: WebSocket | null, force = false) => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return
    const visible = typeof document !== 'undefined' && document.visibilityState === 'visible'
    const active = visible && !isIdleRef.current
    // 'away' = dashboard visibly open but input-idle: the end-of-turn toast
    // would play to an empty chair, so the backend also routes the alert to
    // native push. A hidden tab stays plain-idle (`away: false`) — the user
    // is often multitasking on the same machine and a buzz would be spam.
    const state = active ? 'active' : visible ? 'away' : 'idle'
    if (!force && state === lastSentState.current) return
    lastSentState.current = state
    try {
      ws.send(JSON.stringify(
        active ? { type: OUT.USER_ACTIVE } : { type: OUT.USER_IDLE, away: visible },
      ))
    } catch { /* ignore */ }
  }, [])

  const armIdleTimer = useCallback(() => {
    if (idleTimer.current) clearTimeout(idleTimer.current)
    idleTimer.current = setTimeout(() => {
      if (!isIdleRef.current) {
        isIdleRef.current = true
        sendActiveState(wsRef.current)
      }
    }, IDLE_MS)
  }, [sendActiveState])

  const sendClientInfo = useCallback((ws: WebSocket) => {
    if (ws.readyState !== WebSocket.OPEN) return
    const isNative = isNativePlatform()
    let tz: string | undefined
    try {
      tz = Intl.DateTimeFormat().resolvedOptions().timeZone
    } catch {
      tz = undefined
    }
    try {
      ws.send(JSON.stringify({
        type: OUT.CLIENT_INFO,
        // The proxy reads only "web or not" here (turn-complete routing): every
        // app shell says android, the iPhone too. Its PUSH token registers as
        // ios (useFcmPush), the one place the two platforms differ.
        platform: isNative ? 'android' : 'web',
        time_zone: tz,
        // A watched task chat's turn end arrives as the rows this tab lacks
        // (chat_history_delta) instead of the whole history re-sent.
        history_deltas: true,
      }))
      if (tz) lastSentTz.current = tz
    } catch { /* ignore */ }
  }, [])

  // Schedule next ping (setTimeout chain — more resilient than setInterval to browser throttling)
  const schedulePing = useCallback(function schedulePing(ws: WebSocket) {
    if (pingTimer.current) clearTimeout(pingTimer.current)
    pingTimer.current = setTimeout(() => {
      if (ws.readyState !== WebSocket.OPEN) return

      if (!pongReceived.current) {
        missedPongs.current++
        if (missedPongs.current >= 3) {
          noteFold('socket dropped: three pings with no pong')
          dropSocket(ws)
          return
        }
      } else {
        missedPongs.current = 0
      }
      pongReceived.current = false
      try {
        ws.send(JSON.stringify({ type: OUT.PING }))
      } catch {
        noteFold('socket dropped: a ping could not be sent')
        dropSocket(ws)
        return
      }
      // Schedule next ping
      schedulePing(ws)
    }, 30000)
  }, [])

  const connect = useCallback(function connect() {
    // Guard against double-connect (OPEN or CONNECTING)
    const existing = wsRef.current
    if (existing && (existing.readyState === WebSocket.OPEN || existing.readyState === WebSocket.CONNECTING)) return

    // A previous disconnect() (page navigation, StrictMode's dev-mode
    // mount→cleanup→mount cycle) left intentionalClose set — an explicit
    // connect() supersedes it. Without this reset, auto-reconnect and the
    // visibility health-check stay permanently disabled after any
    // disconnect→connect cycle.
    intentionalClose.current = false

    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const ws = new WebSocket(`${protocol}//${window.location.host}/ws/dashboard`)
    // This socket's senders for the per-connection module state (viewer
    // focus, catalog subscriptions): its close releases these and no other.
    const sendFrame = (frame: Record<string, unknown>): boolean => {
      if (ws.readyState !== WebSocket.OPEN) return false
      ws.send(JSON.stringify(frame))
      return true
    }

    ws.onopen = () => {
      noteFold('socket open')
      setConnected(true)
      socketGenRef.current += 1
      reconnectDelay.current = 1000
      pongReceived.current = true
      missedPongs.current = 0

      // Reconcile install-bar state with the server: drop non-terminal
      // slices — the connect replay (snapshot_inflight) immediately re-feeds
      // any install genuinely still running, so this only kills ghosts whose
      // done/failed frame was lost on a dropped socket (proxy restart
      // mid-install → "Preparing remote environment…" stuck forever).
      useInstallStore.getState().clearInFlight()

      // Same reconciliation for workspace transfer progress: in-flight items
      // are re-fed by the server's transfer_state connect replay; phase-1
      // (local XHR) items are locally owned and kept.
      useTransferStore.getState().clearInFlight()

      // Tell backend what platform + IANA timezone we're on. Platform controls
      // ephemeral notification routing; time_zone snapshots onto the session
      // so scheduled tasks/notifications resolve in the user's local TZ.
      sendClientInfo(ws)

      // Immediately tell the backend the real visibility/idle state so it
      // doesn't sit on its default active=true assumption when the tab opens
      // already hidden or after we've been idle through a reconnect. Force-send
      // bypasses the dedup since this WS is a fresh connection.
      sendActiveState(ws, true)
      // Viewer focus lives per connection on the server, so a fresh socket
      // starts blank: install the sender and send the current value now.
      setFocusSender(sendFrame)
      resendFocus()
      // Catalog subscriptions live per connection too: re-send them, then
      // every live server feed re-requests its snapshot, since deltas may
      // have been missed while the socket was down.
      setCatalogSender(sendFrame)
      resendCatalogSubscriptions()
      emitAppLive({ type: CATALOG_RESYNC })
      // The read marks made while no socket was open, or never echoed.
      setReadSender(sendFrame)
      // Arm a fresh idle timer for this connection. Any user input will reset
      // it; after 5 min without input we'll switch to user_idle.
      armIdleTimer()

      // Start ping chain
      schedulePing(ws)

      // On reconnect, resume the chat on screen and no other: the socket
      // shows the chat its last resume named, so resuming every live chat
      // left it on another one (lib/chat/shownChat.ts). The other chats'
      // dots come back with the connect's chat_status_snapshot. The new-chat
      // view resumes nothing: a fresh socket shows no chat.
      if (reconnectedRef.current) {
        setStreaming(false)
        autoAttachRef.current = null
        const vc = callbacksRef.current.viewedChatId
        const shown = vc !== undefined ? vc : currentChatId.current
        if (shown) ws.send(JSON.stringify({ type: OUT.RESUME_CHAT, chat_id: shown }))
        // A title_updated missed across the gap leaves the Active-now widget
        // stale forever (it has no poll, unlike the history list) — refetch
        // the seed once per reconnect. One GET per tab; observers dedupe.
        queryClient.invalidateQueries({ queryKey: ['active-chats'] })
        // The active chats list every warmup still running: a chat the list
        // does not show warming lost its warmup (a restart), so its warming
        // dot ends, and so does the page's cold send when it began on an
        // earlier socket (a send since this socket opened keeps its chip).
        const gen = socketGenRef.current
        void queryClient.fetchQuery({ queryKey: ['active-chats'], queryFn: fetchActiveChats })
          .then((rows) => {
            if (socketGenRef.current !== gen) return
            const warming = new Set(rows.filter((r) => r.status === CHAT_PHASE.WARMING).map((r) => r.id))
            const st = useChatStore.getState()
            for (const [id, chat] of Object.entries(st.byChat)) {
              if (chat?.status === CHAT_PHASE.WARMING && !warming.has(id)) st.setReady(id)
            }
            const viewed = currentChatId.current
            if (warmupGenRef.current > 0 && warmupGenRef.current < gen && !(viewed && warming.has(viewed))) {
              callbacksRef.current.onWarmupLost?.()
            }
          })
          .catch(() => { /* the next reconnect reads again */ })
        // A machine that came or went meanwhile told a socket that was gone.
        refreshMachinePlaces(queryClient)
      }
      reconnectedRef.current = true
    }

    // This socket's teardown, once: at its close event, or at its drop. It
    // lets go of its own senders, and touches the page's state only while no
    // newer socket holds it.
    let ended = false
    const endSocket = (event?: CloseEvent) => {
      if (ended) return
      ended = true
      noteFold(`socket closed code=${event?.code ?? '?'}`)
      if (wsRef.current !== ws && wsRef.current !== null) {
        releaseFocusSender(sendFrame)
        releaseCatalogSender(sendFrame)
        releaseReadSender(sendFrame)
        return
      }
      if (event?.code === WS_CLOSE_SESSION) {
        void sessionStillValid().then((ok) => {
          if (!ok) window.location.href = '/'
        })
      }
      // A session held by the forced password change or 2FA enrolment: the
      // socket closes 4403 with the gate's name, and the tab goes to that
      // screen (the same targets as apiFetch's X-Auth-Gate rule) instead of
      // reconnecting into the same refusal.
      if (event?.code === WS_CLOSE_GATE) {
        intentionalClose.current = true
        setConnected(false)
        setStreaming(false)
        wsRef.current = null
        releaseFocusSender(sendFrame)
        releaseCatalogSender(sendFrame)
        releaseReadSender(sendFrame)
        if (pingTimer.current) {
          clearTimeout(pingTimer.current)
          pingTimer.current = null
        }
        const target = event.reason === 'must_change_password' ? '/change-password' : '/setup-2fa'
        if (window.location.pathname !== target) window.location.href = target
        return
      }
      const wasStreaming = streamingRef.current
      setConnected(false)
      setStreaming(false)
      wsRef.current = null
      releaseFocusSender(sendFrame)
      releaseCatalogSender(sendFrame)
      releaseReadSender(sendFrame)
      if (pingTimer.current) {
        clearTimeout(pingTimer.current)
        pingTimer.current = null
      }
      // Notify pages that hold a "preWarmed" guard so they can reset and
      // let their eager useEffect re-fire pre_warmup once the WS is back.
      // Without this, AgentChat's preWarmedRef stays set across a reconnect
      // and the next WS never attaches as install listener — user on a
      // new-chat page loses install progress visibility during mobile
      // network flaps.
      try {
        window.dispatchEvent(new CustomEvent('otodock:ws-disconnect'))
      } catch { /* ignore */ }

      // If the WS died while any chat was streaming, force a page reload
      // for clean state recovery. The plain reconnect path
      // (resume_chat + chat_history) races against in-flight stream
      // events and can leave stale streaming bubbles in the UI; the
      // reload bypasses that by rebuilding all React state from DB.
      // For background-only state (no chat actively streaming on the
      // currently-displayed chat), auto-reconnect is enough and reload
      // would be needlessly disruptive — that path keeps the shown chat's
      // resume_chat from onopen.
      if (wasStreaming && !intentionalClose.current) {
        setTimeout(() => window.location.reload(), 500)
        return
      }

      // Auto-reconnect for the non-streaming case. State recovery
      // happens via the shown chat's resume_chat in onopen + the
      // backend warmup_registry attach + history replay.
      if (!intentionalClose.current) {
        reconnectTimer.current = setTimeout(() => {
          reconnectDelay.current = Math.min(reconnectDelay.current * 2, 30000)
          connect()
        }, reconnectDelay.current)
      }
    }
    ws.onclose = endSocket
    socketDrops.set(ws, () => {
      ws.close()
      endSocket()
    })

    ws.onerror = () => {
      // onclose will fire after this
    }

    ws.onmessage = (event) => {
      let raw: unknown
      try {
        raw = JSON.parse(event.data)
      } catch {
        return  // non-JSON frame — ignore
      }
      const frameType = isRecord(raw) ? raw.type : undefined
      const frameChat = isRecord(raw) ? raw.chat_id : undefined
      try {
        const cb = callbacksRef.current
        // A per-chat frame reaches the view only when it belongs to the chat
        // on screen (lib/chat/shownChat.ts): one naming another chat, or
        // carrying words that name no chat, is dropped here.
        if (!frameIsForShownChat(frameType, frameChat, cb.viewedChatId)) return
        // The parse boundary: a frame has the mirror's shape by its type
        // (api/wireEvents.ts, lock-step with the proxy's catalogue).
        const msg = raw as WireFrame
        const frame: FrameContext = { autoAttachRef, cb, currentChatId, forgetSent, lastTitleInvalidateAt, msg, placesRefreshTimer, pongReceived, queryClient, sentRef, setStreaming, streamingRef, taskChatsInvalidateTimer, titleInvalidatedIds, transferredNewChats, unseenTurnRef, viewOnlyArmedRef, viewOnlyChatRef, ws, wsRef }
        if (!streamFrames(frame) && !chatFrames(frame) && !platformFrames(frame)) {
          if (!isWireType(frameType)) warnUnknownFrame(frameType)
        }
        // Generic subscribers (after the handlers + per-chat gating). A handler
        // throw is isolated per-subscriber so one bad listener can't drop the
        // frame for others.
        const subs = typeof frameType === 'string' ? frameSubsRef.current.get(frameType) : undefined
        if (subs) {
          for (const fn of Array.from(subs)) {
            try { fn(msg) } catch (e2) { logError('[ws] subscriber failed:', frameType, e2) }
          }
        }
      } catch (e) {
        // A handler throw must not be silently swallowed: the frame is lost
        // either way, but losing it INVISIBLY turns real bugs into "the chat
        // froze" mysteries. Per-frame isolation — later frames still process.
        logError('[ws] frame handler failed:', frameType, e)
      }
    }

    wsRef.current = ws
  }, [armIdleTimer, queryClient, schedulePing, sendActiveState, sendClientInfo, setStreaming])

  // Whether the frame went out: a socket that is not open drops it.
  const send = useCallback((data: object): boolean => {
    if (wsRef.current?.readyState !== WebSocket.OPEN) return false
    wsRef.current.send(JSON.stringify(data))
    return true
  }, [])

  const preWarmup = useCallback(
    (agent: string, model?: string, permissionMode = AUTO_REVIEW_MODE, executionPath?: string) => {
      const target = callbacksRef.current.newChatTarget?.(agent)
      send({ type: OUT.PRE_WARMUP, agent, model, permission_mode: permissionMode, execution_path: executionPath,
             ...(target ? { target } : {}) })
    },
    [send],
  )

  const warmup = useCallback(
    (agent: string, chatId?: string, permissionMode = AUTO_REVIEW_MODE, model?: string, executionPath?: string,
     prompt?: { text: string; images?: WireImage[]; files?: Array<{ path: string; name: string }> },
     executionMode?: string, theme?: string, opts?: { place?: boolean }): string | undefined => {
      if (chatId) currentChatId.current = chatId
      warmupGenRef.current = socketGenRef.current
      // Carry the first prompt WITH warmup so the backend persists it
      // at send-time and server-kicks the turn on warmup_ready (survives
      // navigate-away / refresh during spawn — no client-side deferred send).
      // execution_mode is the per-chat interactive override — the backend
      // resolver's chat_override. The prompt carries a queue id too: a
      // chat another page is warming queues it instead, and its chip
      // names the id (the page's bubble becomes the chip).
      const msg: Record<string, unknown> = { type: OUT.WARMUP, agent, chat_id: chatId, permission_mode: permissionMode, model, execution_path: executionPath }
      if (executionMode) msg.execution_mode = executionMode
      if (theme) msg.theme = theme
      // A new chat starts where its page picked (a voice start does not:
      // a voice chat stays where it begins).
      if (!chatId && opts?.place !== false) {
        const target = callbacksRef.current.newChatTarget?.(agent)
        if (target) msg.target = target
      }
      let id: string | undefined
      // A message of photos or files alone is a message.
      if (prompt && (prompt.text || prompt.images?.length || prompt.files?.length)) {
        msg.text = prompt.text
        if (prompt.images?.length) msg.images = prompt.images.map(wireImage)
        if (prompt.files?.length) msg.files = prompt.files
        id = mintQueueId()
        msg.queue_id = id
        // Kept like any send: a refusal of it hands it back to the composer.
        rememberSent(id, { chatId: chatId ?? '', text: prompt.text, images: prompt.images, files: prompt.files })
      }
      send(msg)
      return id
    },
    [send, rememberSent],
  )

  // The `chat` frame: the message's id in the chat's queue (a re-send after a
  // reconnect is answered once, a cancel names it) rides with it. Returns it.
  const sendChatFrame = useCallback(
    (text: string, chatId: string, images?: WireImage[],
     files?: Array<{ path: string; name: string; folder?: boolean }>, queueId?: string,
     queueOnly = false): string => {
      const id = queueId || mintQueueId()
      const msg: Record<string, unknown> = { type: OUT.CHAT, text, chat_id: chatId, queue_id: id }
      if (queueOnly) msg.queue_only = true
      if (images?.length) {
        msg.images = images.map(wireImage)
      }
      if (files?.length) {
        msg.files = files
      }
      rememberSent(id, { chatId, text, images, files })
      send(msg)
      return id
    },
    [send, rememberSent],
  )

  const sendMessage = useCallback(
    (text: string, chatId: string, images?: WireImage[], files?: Array<{ path: string; name: string }>): string => {
      setStreaming(true)
      useChatStore.getState().setStreaming(chatId)
      return sendChatFrame(text, chatId, images, files)
    },
    [sendChatFrame, setStreaming],
  )

  // A message sent while its chat gets ready: the proxy queues it behind the
  // chat's first turn (its chip comes back as `queued`), so nothing here
  // starts a turn of its own: the streaming state stays the warmup's.
  // `queue_only`: it follows that first turn, never steers into it or stops
  // it, even when it reaches the proxy after the turn started.
  const queueMessage = useCallback(
    (text: string, chatId: string, images?: WireImage[],
     files?: Array<{ path: string; name: string }>, queueId?: string): string =>
      sendChatFrame(text, chatId, images, files, queueId, true),
    [sendChatFrame],
  )

  const sendPermission = useCallback(
    (requestId: string, approved: boolean) => {
      send({ type: OUT.PERMISSION_RESPONSE, request_id: requestId, approved })
    },
    [send],
  )

  const sendLocationResponse = useCallback(
    (requestId: string, result: { lat?: number; lng?: number; accuracy?: number; error?: string }) => {
      send({ type: OUT.LOCATION_RESPONSE, request_id: requestId, ...result })
    },
    [send],
  )

  const sendPlanReviewResponse = useCallback(
    (requestId: string, action: string, filename?: string) => {
      send({ type: OUT.PLAN_REVIEW_RESPONSE, request_id: requestId, action, filename: filename || '' })
    },
    [send],
  )

  const sendQuestionResponse = useCallback(
    (requestId: string, answers: Record<string, { answers: string[] }>) => {
      send({ type: OUT.QUESTION_RESPONSE, request_id: requestId, answers })
    },
    [send],
  )

  // display_ui backchannel: an artifact's otodock.send payload, forwarded for
  // server-side validation + AskUserQuestion-style delivery. The server acks
  // with `artifact_ack` (generic subscribe registry, no handler's case).
  const sendArtifactInteraction = useCallback(
    (chatId: string, token: string, title: string, payload: unknown) => {
      send({ type: OUT.ARTIFACT_INTERACTION, chat_id: chatId, token, title, payload })
    },
    [send],
  )

  // Pinned app send_prompt action — same delivery rails, gated on the
  // user-approved manifest server-side. Acked with `app_action_ack`.
  const sendAppAction = useCallback(
    (chatId: string, appId: string, actionId: string, args: unknown) => {
      send({ type: OUT.APP_ACTION, chat_id: chatId, app_id: appId, action_id: actionId, args })
    },
    [send],
  )

  // Interactive CLI (PTY) — subscribe to raw frames + send keystrokes/resize.
  const subscribe = useCallback((frameType: WireType, fn: (msg: WireFrame) => void) => {
    const m = frameSubsRef.current
    let set = m.get(frameType)
    if (!set) { set = new Set(); m.set(frameType, set) }
    set.add(fn)
    return () => {
      const s = frameSubsRef.current.get(frameType)
      if (s) { s.delete(fn); if (s.size === 0) frameSubsRef.current.delete(frameType) }
    }
  }, [])

  // Signals the backend that this socket's terminal has mounted + subscribed,
  // so it attaches the PTY viewer + replays scrollback now (no subscribe race).
  const sendPtyAttach = useCallback(
    (chatId: string) => {
      send({ type: OUT.PTY_ATTACH, chat_id: chatId })
    },
    [send],
  )

  const sendPtyInput = useCallback(
    (chatId: string, dataB64: string, composer = false) => {
      // `composer` marks a discrete chat-box send (vs raw terminal
      // keystrokes) — the backend holds flagged sends while the TUI is
      // parked on a question picker so the paste can't answer the dialog.
      send({ type: OUT.PTY_INPUT, chat_id: chatId, data: dataB64, ...(composer ? { composer: true } : {}) })
    },
    [send],
  )

  const sendPtyResize = useCallback(
    (chatId: string, rows: number, cols: number): boolean =>
      send({ type: OUT.PTY_RESIZE, chat_id: chatId, rows, cols }),
    [send],
  )

  // Claim control of a terminal another user warmed (Shared-only agents put
  // several people on one chat). The backend ends that session; the terminal
  // then re-warms under THIS user on the next send, resuming the conversation.
  const sendPtyTakeover = useCallback(
    (chatId: string) => {
      send({ type: OUT.PTY_TAKEOVER, chat_id: chatId })
    },
    [send],
  )

  // Interactive CLI attachments: photos (base64) +
  // already-uploaded files. The backend saves the photos to the agent workspace
  // (same path as a normal chat turn), then types the prompt + the Read-tool
  // path references into the live PTY so the TUI's Read tool can open them.
  const sendPtyAttachments = useCallback(
    (chatId: string, text: string,
     images?: WireImage[],
     files?: Array<{ path: string; name: string }>) => {
      send({
        type: OUT.PTY_ATTACHMENTS, chat_id: chatId, text,
        images: images?.map(wireImage),
        files,
      })
    },
    [send],
  )

  // Mode and model picks NAME their chat. Without a chat_id the server
  // treats the pick as the new-chat state (deferred for the chat the first
  // warmup mints) and never applies it to the chat this socket is still
  // bound to — the previous chat, whose live session and row a pick made
  // right after "+ New Chat" used to change.
  const changeMode = useCallback(
    (mode: string, chatId?: string | null, theme?: string) => {
      send({ type: OUT.MODE_CHANGE, mode, ...(chatId ? { chat_id: chatId } : {}), ...(theme ? { theme } : {}) })
    },
    [send],
  )

  const changeModel = useCallback(
    (model: string, chatId?: string | null) => {
      send({ type: OUT.MODEL_CHANGE, model, ...(chatId ? { chat_id: chatId } : {}) })
    },
    [send],
  )

  // Interactive CLI toggle. Persists the per-chat
  // execution_mode ('interactive' or '-p' for headless) to the chat row so
  // it survives reload/resume before the next send (mirrors changeModel). The
  // frame names its chat: the server writes nothing without a chat_id and
  // never substitutes the connection's bound chat (the last one opened on
  // this socket — a new-chat toggle used to rewrite the previous chat's mode).
  // A brand-new chat has no row and sends no frame; its mode rides the first
  // warmup. This path is persist-only; the live kill+rewarm on an
  // already-running session is handled by the live toggle below.
  const changeExecutionMode = useCallback(
    (executionMode: string, chatId: string) => {
      send({ type: OUT.EXECUTION_MODE_CHANGE, execution_mode: executionMode, chat_id: chatId })
    },
    [send],
  )

  // Live toggle: switch a LIVE chat between
  // interactive and headless -p — the backend kills the current session, reloads
  // the conversation (chat_history), and re-warms in the target mode resuming the
  // same JSONL, then emits warmup_ready{interactive} to drive the UI swap. Theme
  // is sent so an interactive re-warm seeds the TUI to match light/dark.
  const switchExecutionMode = useCallback(
    (executionMode: string, chatId: string, theme?: string) => {
      send({ type: OUT.EXECUTION_MODE_SWITCH, execution_mode: executionMode, chat_id: chatId, theme })
    },
    [send],
  )

  const compactContext = useCallback(
    () => {
      send({ type: OUT.COMPACT_CONTEXT })
    },
    [send],
  )

  // Move the OPEN chat to its run person's default (move_chat with no
  // target; the frame also takes a `target` and the `from` place the page
  // showed). The engine's session files travel when both places can take
  // them, else the chat continues there from a summary. The outcome is the
  // chat_moved broadcast; a refusal arrives as a standard error frame.
  const moveChat = useCallback(
    () => {
      send({ type: OUT.MOVE_CHAT })
    },
    [send],
  )

  // Cross-engine resume: flip the OPEN chat's engine + model (dead sessions
  // only — the backend gate is authoritative). Acked with engine_switched
  // (direct + per-user broadcast); refusals arrive as switch_engine_denied.
  const switchEngine = useCallback(
    (executionPath: string, model: string) => {
      send({ type: OUT.SWITCH_ENGINE, execution_path: executionPath, model })
    },
    [send],
  )

  // Lazy liveness refresh for the bound chat (answered with a liveness
  // frame) — fired when the model dropdown opens, since headless idle-reap
  // emits no frame a viewer would see.
  const probeLiveness = useCallback(
    () => {
      send({ type: OUT.PROBE_LIVENESS })
    },
    [send],
  )

  const implementPlan = useCallback(
    (planPath: string, mode = AUTO_REVIEW_MODE) => {
      send({ type: OUT.IMPLEMENT_PLAN, plan_path: planPath, mode })
    },
    [send],
  )

  const resetStreaming = useCallback(() => {
    setStreaming(false)
    currentChatId.current = null
  }, [setStreaming])

  // The view shows no chat any more (the new-chat view): the socket stops
  // showing the chat it was on, so nothing of that chat is this view's.
  const leaveChat = useCallback(() => {
    currentChatId.current = null
    send({ type: OUT.LEAVE_CHAT })
  }, [send])

  const resumeChat = useCallback(
    (chatId: string, opts?: { delta?: boolean }) => {
      currentChatId.current = chatId
      setStreaming(false)  // Reset streaming state before switching chats
      // `delta`: the rows this view lacks are enough (the post-done refetch);
      // the server answers in full when it holds no base for the chat.
      send(opts?.delta
        ? { type: OUT.RESUME_CHAT, chat_id: chatId, delta: true }
        : { type: OUT.RESUME_CHAT, chat_id: chatId })
    },
    [send, setStreaming],
  )

  // By its id, with its index for a 1.7.0 proxy that reads only the index.
  const cancelQueued = useCallback(
    (key: { queueId?: string; index: number }, chatId?: string) => {
      const msg: Record<string, unknown> = { type: OUT.CANCEL_QUEUED, index: key.index }
      if (key.queueId) msg.queue_id = key.queueId
      if (chatId) msg.chat_id = chatId
      send(msg)
    },
    [send],
  )

  const cancelAllQueued = useCallback((chatId?: string) => {
    send(chatId ? { type: OUT.CANCEL_ALL_QUEUED, chat_id: chatId } : { type: OUT.CANCEL_ALL_QUEUED })
  }, [send])

  const abort = useCallback(() => {
    send({ type: OUT.ABORT })
    // Don't set streaming=false — wait for the CLI to finish cancellation
    // and send done/aborted event. The pump stays attached to receive it.
  }, [send])

  const disconnect = useCallback(() => {
    intentionalClose.current = true
    if (reconnectTimer.current) {
      clearTimeout(reconnectTimer.current)
      reconnectTimer.current = null
    }
    if (pingTimer.current) {
      clearTimeout(pingTimer.current)
      pingTimer.current = null
    }
    send({ type: OUT.CLOSE })
    wsRef.current?.close()
    wsRef.current = null
    setConnected(false)
    setStreaming(false)
  }, [send, setStreaming])

  // Visibility change + Android onResume bridge — verify the WS is actually
  // alive when the app returns to foreground. Browsers report readyState=OPEN
  // even when the underlying TCP connection died (Android networks scrub idle
  // sockets aggressively, sometimes in <2s during a screen off cycle), so we
  // always send a ping/pong roundtrip on return. ~50-100ms cost; catches dead
  // WS within 4s and triggers reconnect → resume_chat → backend self-heal.
  useEffect(() => {
    const runHealthCheck = (why: Event | string = 'visible') => {
      noteFold(`health check (${typeof why === 'string' ? why : 'resume'})`)
      const ws = wsRef.current
      if (healthCheckTimer.current) return  // already in-flight

      if (!ws || ws.readyState !== WebSocket.OPEN) {
        if (!intentionalClose.current) connect()
        return
      }

      pongReceived.current = false
      try {
        ws.send(JSON.stringify({ type: OUT.PING }))
      } catch {
        noteFold('socket dropped: the health check could not send')
        dropSocket(ws)
        return
      }
      healthCheckTimer.current = setTimeout(() => {
        healthCheckTimer.current = null
        if (!pongReceived.current) {
          noteFold('socket dropped: no pong within 4 s')
          dropSocket(ws)
        }
      }, 4000)
    }

    const onVisibilityChange = () => {
      const visible = document.visibilityState === 'visible'
      const ws = wsRef.current

      if (visible) {
        // Returning to foreground counts as user activity — clear the idle
        // flag and arm a fresh 5-min countdown.
        isIdleRef.current = false
        armIdleTimer()
      }

      // sendActiveState computes (visible && !idle) and routes the correct
      // user_active / user_idle message, deduped.
      sendActiveState(ws)

      if (visible) {
        // If the IANA timezone changed since last send, re-send client_info.
        // Covers laptop-closed-in-Athens / opened-in-NYC and similar travel cases.
        try {
          const currentTz = Intl.DateTimeFormat().resolvedOptions().timeZone
          if (currentTz && currentTz !== lastSentTz.current && ws?.readyState === WebSocket.OPEN) {
            sendClientInfo(ws)
          }
        } catch { /* ignore */ }
        runHealthCheck('visible')
      }
    }

    // `otodock:force-health-check` is dispatched by MainActivity's onResume
    // observer (Android). visibilitychange is unreliable for short screen
    // off/on cycles where the WebView never enters the hidden state.
    document.addEventListener('visibilitychange', onVisibilityChange)
    window.addEventListener('otodock:force-health-check', runHealthCheck)

    return () => {
      document.removeEventListener('visibilitychange', onVisibilityChange)
      window.removeEventListener('otodock:force-health-check', runHealthCheck)
      if (healthCheckTimer.current) clearTimeout(healthCheckTimer.current)
    }
  }, [connect, armIdleTimer, sendActiveState, sendClientInfo])

  // Idle detection — listen for any user input on the tab. Mouse / keyboard /
  // touch / scroll / focus all reset the 5-min idle clock. When the clock
  // fires we transition the connection to "idle"; the backend then routes
  // notifications to native push instead of an in-tab toast nobody is around
  // to hear. Same code runs in Capacitor WebView so Android benefits too.
  useEffect(() => {
    const onUserActivity = () => {
      const now = Date.now()
      // Throttle to once per second — mousemove can fire dozens of times per
      // second; we only need to bump the timer occasionally. Always handles
      // the wake-from-idle transition though (no throttle when isIdleRef is true).
      if (now - lastActivityResetAt.current < 1000 && !isIdleRef.current) return
      lastActivityResetAt.current = now

      if (isIdleRef.current) {
        isIdleRef.current = false
        sendActiveState(wsRef.current)
      }
      armIdleTimer()
    }

    const events: (keyof DocumentEventMap)[] = [
      'mousemove', 'mousedown', 'keydown', 'touchstart', 'wheel', 'scroll',
    ]
    events.forEach(e => document.addEventListener(e, onUserActivity, { passive: true }))
    window.addEventListener('focus', onUserActivity)

    // Arm the initial timer; it'll be re-armed on every input + on ws.onopen.
    armIdleTimer()

    return () => {
      events.forEach(e => document.removeEventListener(e, onUserActivity))
      window.removeEventListener('focus', onUserActivity)
      if (idleTimer.current) clearTimeout(idleTimer.current)
    }
  }, [armIdleTimer, sendActiveState])

  // Cleanup on unmount
  useEffect(() => {
    return () => {
      intentionalClose.current = true
      if (reconnectTimer.current) clearTimeout(reconnectTimer.current)
      if (pingTimer.current) clearTimeout(pingTimer.current)
      if (healthCheckTimer.current) clearTimeout(healthCheckTimer.current)
      // A timer id the frame handlers set (hooks/dashboardWs), read when
      // the hook goes: no node React renders.
      // eslint-disable-next-line react-hooks/exhaustive-deps
      if (taskChatsInvalidateTimer.current) clearTimeout(taskChatsInvalidateTimer.current)
      // eslint-disable-next-line react-hooks/exhaustive-deps
      if (placesRefreshTimer.current) clearTimeout(placesRefreshTimer.current)
      wsRef.current?.close()
    }
  }, [])

  // Memoize the returned bundle so consumers that include `ws` in useEffect /
  // useCallback dep arrays don't see a fresh reference every render. Methods
  // are stable (useCallback-memoized above with stable deps via refs); only
  // `connected` and `streaming` are reactive — when either flips, callers
  // legitimately need to re-fire their `[ws, ...]` effects.
  return useMemo(() => ({
    connected,
    streaming,
    setStreaming,
    connect,
    preWarmup,
    warmup,
    sendMessage,
    queueMessage,
    sendPermission,
    sendLocationResponse,
    sendPlanReviewResponse,
    sendQuestionResponse,
    sendArtifactInteraction,
    sendAppAction,
    changeMode,
    changeModel,
    changeExecutionMode,
    switchExecutionMode,
    implementPlan,
    compactContext,
    moveChat,
    switchEngine,
    probeLiveness,
    resetStreaming,
    resumeChat,
    leaveChat,
    // The viewer saw the chat (open and focused): its read mark.
    sendChatRead: markChatRead,
    cancelQueued,
    cancelAllQueued,
    abort,
    disconnect,
    subscribe,
    sendPtyAttach,
    sendPtyInput,
    sendPtyResize,
    sendPtyTakeover,
    sendPtyAttachments,
  }), [
    connected,
    streaming,
    setStreaming,
    connect,
    preWarmup,
    warmup,
    sendMessage,
    queueMessage,
    sendPermission,
    sendLocationResponse,
    sendPlanReviewResponse,
    sendQuestionResponse,
    sendArtifactInteraction,
    sendAppAction,
    changeMode,
    changeModel,
    changeExecutionMode,
    switchExecutionMode,
    implementPlan,
    compactContext,
    moveChat,
    switchEngine,
    probeLiveness,
    resetStreaming,
    resumeChat,
    leaveChat,
    cancelQueued,
    cancelAllQueued,
    abort,
    disconnect,
    subscribe,
    sendPtyAttach,
    sendPtyInput,
    sendPtyResize,
    sendPtyTakeover,
    sendPtyAttachments,
  ])
}
