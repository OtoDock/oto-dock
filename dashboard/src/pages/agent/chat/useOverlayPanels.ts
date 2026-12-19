/**
 * useOverlayPanels — AgentChat's overlay surfaces, as two hooks so each is
 * called exactly where the page declared its first hook (the React hook
 * order is unchanged):
 *
 * - useOverlayPanels: the workspace overlay state (useWorkspaceState, the
 *   viewer's manage/edit rights, the ?recover=1 deep link), the rule that
 *   one panel shows at a time, the pinned apps overlay (appsActive,
 *   toggleApps, useAppsAutoOpen),
 *   the agent-home live-sessions strip, the render-time ?wake=1 arm of
 *   keepAppsOnChatEntryRef (the phone-mode keep-open, created by
 *   useAgentChatStream), the Dock (projects) overlay state + the chat-pins
 *   invalidation on file_updated, and the Ctrl/Cmd+E workspace shortcut —
 *   the shortcut must stay mounted while the workspace is CLOSED (it opens
 *   it), so it lives here and not in ChatWorkspaceSlot.
 * - useAppSendPrompt: handleAppSendPrompt, the app send_prompt router.
 *   Runs after handleSelectChat, which its front-page path calls.
 * - usePendingAppAction: delivers the action a full-screen app page handed
 *   over in router state, once the page's socket is open.
 */
import { useState, useEffect, useLayoutEffect, useCallback, useMemo, useRef } from 'react'
import type { RefObject } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import type { useChatStream } from '../../../hooks/useChatStream'
import type { useInteractiveChat } from '../../../hooks/useInteractiveChat'
import { ptyPasteB64, withInteractiveTime } from '../../../hooks/useInteractiveChat'
import { useLocation, useNavigate, type useSearchParams } from 'react-router-dom'
import type { useAuth } from '../../../contexts/AuthContext'
import { useWorkspaceState } from '../../../hooks/useWorkspaceState'
import { canManageAgent, canWriteWorkspace } from '../../../lib/permissions'
import { useActiveChats } from '../../../hooks/useActiveChats'
import { useAppsAutoOpen } from '../../../hooks/useAppsAutoOpen'
import { useApps, useChatPins, type AppPromptAction, type PinnedApp } from '../../../api/apps'
import type { useChats, usePinnedChatList, useTaskChats } from '../../../api/chats'
import { apiFetch } from '../../../api/auth'
import { answerPress, askPressRoute, awaitPressReply, dropMadeChat, sayPressRefused, type PressRoute } from '../../../components/apps/appPress'
import { onFileUpdate } from '../../../lib/fileUpdates'
import { onOpenApp } from '../../../lib/appLive'
import { setPageFocus } from '../../../lib/focus'
import { planOpenApp } from '../../../lib/openApp'
import { buildAppActionText, substituteArgs } from '../../../lib/artifactInteraction'
import { pushEscHandler } from '../../../lib/escStack'
import { blockedByModal } from '../../../lib/ui/modalLayers'
import { onIdle as speechIdle } from '../../../audio/speechActivity'

type Stream = ReturnType<typeof useChatStream>
type Overlays = ReturnType<typeof useOverlayPanels>

export function useOverlayPanels({
  messages, agentName, user, chatId, searchParams, setSearchParams, urlChatId, chats, taskChats, pinnedChats,
  keepAppsOnChatEntryRef,
}: {
  messages: Stream['messages']
  agentName: string | undefined
  user: ReturnType<typeof useAuth>['user']
  chatId: Stream['chatId']
  searchParams: URLSearchParams
  setSearchParams: ReturnType<typeof useSearchParams>[1]
  urlChatId: string | undefined
  chats: ReturnType<typeof useChats>['data']
  taskChats: ReturnType<typeof useTaskChats>['data']
  /** The pinned view's rows: an old pinned chat may sit past the loaded
      pages of the history. */
  pinnedChats?: ReturnType<typeof usePinnedChatList>['data']
  /** Created by useAgentChatStream (the stream callbacks clear it); armed
   *  here at RENDER time from ?wake=1 and consumed by useAppsAutoOpen. */
  keepAppsOnChatEntryRef: RefObject<boolean>
}) {
  // ---- Workspace overlay ----
  // Lifted to this page so the overlay can swap the message-area while
  // keeping TopBar, status bar, and ChatInput visible. State is persisted
  // per-agent so chat switches and auto-close-on-send don't lose the user's
  // folder. Reset on agent switch.
  const lastAssistantMessageId = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === 'assistant') return messages[i].id
    }
    return null
  }, [messages])
  const workspace = useWorkspaceState(agentName ?? '', lastAssistantMessageId)
  const canManageThisAgent =
    !!user && !!agentName && canManageAgent(user, agentName)
  const canWriteThisWorkspace =
    !!user && !!agentName && canWriteWorkspace(user, agentName)

  // ---- One panel at a time ----
  // The workspace, the apps and the Dock share the message slot. The apps
  // and the Dock are one value, so they exclude each other; the workspace's
  // opening (its button, Ctrl+E, a link, Back, a pasted address) closes the
  // one below it. So a panel turned off shows the chat, never a panel it
  // covered. The rule keys on the opening, not on "both open": the address
  // changes in a transition, so a switch from the workspace renders once
  // with the new panel set and the workspace not yet closed.
  const [under, setUnder] = useState<'apps' | 'dock' | null>(null)
  const [wsSeen, setWsSeen] = useState(workspace.state.open)
  if (wsSeen !== workspace.state.open) {
    setWsSeen(workspace.state.open)
    if (workspace.state.open) setUnder(null)
  }
  const wsOpenRef = useRef(workspace.state.open)
  useLayoutEffect(() => { wsOpenRef.current = workspace.state.open })

  // ---- Pinned apps overlay ----
  // Permanent agent-level surface (standing dashboards), toggled from the
  // composer button right of the workspace toggle.
  const appsOpen = under === 'apps'
  const setAppsOpen = useCallback((open: boolean) => {
    setUnder((u) => (open ? 'apps' : u === 'apps' ? null : u))
  }, [])
  // An arrival or a phone-mode entry never opens the apps under a workspace
  // that shows.
  const autoOpenApps = useCallback((open: boolean) => {
    if (open && wsOpenRef.current) return
    setAppsOpen(open)
  }, [setAppsOpen])
  const { data: pinnedApps } = useApps(agentName ?? '')
  const appsActive = appsOpen && !workspace.state.open && !!agentName
  // The active tab lives here, not in the overlay, so an agent's open
  // request can select an app before the overlay is mounted; the overlay
  // reports taps through selectApp, which keeps `?app=` in step.
  const [appsActiveId, setAppsActiveId] = useState<string | null>(() => searchParams.get('app'))
  const selectApp = useCallback((id: string) => {
    setAppsActiveId(id)
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev)
      next.set('app', id)
      return next
    }, { replace: true })
  }, [setSearchParams])
  // Viewer focus, the page-level part: the chat on screen, or home. Mounted
  // app frames layer on top of it (lib/focus.ts).
  useEffect(() => {
    setPageFocus(chatId ? { surface: 'chat', chat_id: chatId } : { surface: 'home' })
  }, [chatId])
  // The cross-agent "Active now" rows on the empty chat page (no chat open,
  // the apps and the workspace closed): the one page with room for them. The
  // hook is enabled only there; it returns [] otherwise, so nothing extra
  // runs inside chats or above the apps.
  const homeActiveRows = useActiveChats(!chatId && !!agentName)
  const showHomeActive =
    !chatId && !!agentName && homeActiveRows.length > 0 && !workspace.state.open && !appsActive
  // Apps-UI open/close rules — arrival on HOME opens (incl. agent switch),
  // entering any chat closes / never auto-opens (except a kept phone-mode
  // entry; a deep-link wake arms the keep inside the hook's own effect,
  // before its close reads it). Extracted for direct unit coverage; the
  // rules live in the hook's header comment.
  useAppsAutoOpen(agentName, urlChatId, pinnedApps, autoOpenApps, keepAppsOnChatEntryRef,
    searchParams.get('wake') === '1')
  useEffect(() => {
    if (!appsActive) return
    return pushEscHandler(() => setAppsOpen(false))
  }, [appsActive, setAppsOpen])
  // Each button toggles what shows: its panel off when it shows, else the
  // panel on in place of the one that shows.
  const toggleApps = useCallback(() => {
    if (appsActive) {
      setAppsOpen(false)
      return
    }
    if (workspace.state.open) workspace.closeWorkspace()
    setAppsOpen(true)
  }, [appsActive, workspace, setAppsOpen])

  // The active chat's row — task chats resolve through the task list (they
  // never appear in the chat-mode list).
  const activeChatRow = chats?.find((c) => c.id === chatId)
    ?? taskChats?.find((c) => c.id === chatId)
    ?? pinnedChats?.find((c) => c.id === chatId)

  // Dock overlay (staged feature — this block + the entry button strip from
  // the public cut). Offered when the active chat participates in a
  // delegation project OR carries a chat-scoped pinned dashboard; closes on
  // chat switch like the find bar.
  const projectsOpen = under === 'dock'
  const setProjectsOpen = useCallback((open: boolean) => {
    setUnder((u) => (open ? 'dock' : u === 'dock' ? null : u))
  }, [])
  // Every delegation participant gets the dock: orchestrators (stamped even
  // without a project slug) and workers (chat- or task-surface — the lane
  // graph falls back to lineage server-side when project_id is empty).
  const isProjectChat =
    !!activeChatRow?.project_id ||
    activeChatRow?.delegate_role === 'orchestrator' ||
    activeChatRow?.delegate_role === 'worker' ||
    activeChatRow?.origin === 'delegated'
  const { data: chatPins } = useChatPins(chatId ?? undefined)
  const hasChatPin = !!chatPins?.chat || (chatPins?.files?.length ?? 0) > 0
  const dockAvailable = isProjectChat || hasChatPin
  // A chat change closes the Dock (in render, on the change).
  const [projectsFor, setProjectsFor] = useState(chatId)
  if (projectsFor !== chatId) {
    setProjectsFor(chatId)
    setProjectsOpen(false)
  }
  const projectsActive = projectsOpen && dockAvailable && !workspace.state.open
  const toggleDock = useCallback(() => {
    if (projectsActive) {
      setProjectsOpen(false)
      return
    }
    if (workspace.state.open) workspace.closeWorkspace()
    setProjectsOpen(true)
  }, [projectsActive, workspace, setProjectsOpen])
  // An agent pin/re-pin broadcasts file_updated for its apps/*.html — that's
  // the signal a Dock pin appeared/changed (the toggle may need to show up
  // while the overlay is closed, so this lives here, not in the overlay).
  // File pin/unpin broadcasts carry the `pin` marker instead (any path).
  const queryClient = useQueryClient()
  useEffect(() => onFileUpdate((u) => {
    if (u.pin || /(^|\/)apps\/[^/]+\.html$/.test(u.rel_path)) {
      // Agents pin/write apps exactly at turn end — wait out live speech
      // (immediate when nothing is playing).
      speechIdle(() => queryClient.invalidateQueries({ queryKey: ['chat-pins'] }))
    }
  }), [queryClient])

  // An agent asked to show one of its apps (open_app):
  // handled here when it belongs to this page, else left to the
  // shell's toast. A standing app opens in the overlay on its tab; a chat
  // pin opens the Dock when the viewer is in that chat. The list refetches
  // at once when the id is unknown (the agent may have pinned it this turn).
  useEffect(() => onOpenApp((f) => {
    const visible = typeof document === 'undefined' || document.visibilityState === 'visible'
    const plan = planOpenApp(f, { agentName, chatId: chatId ?? undefined, visible })
    if (plan === 'ignore') return
    f.handled = true
    if (plan === 'dock') {
      if (workspace.state.open) workspace.closeWorkspace()
      queryClient.invalidateQueries({ queryKey: ['chat-pins'] })
      setProjectsOpen(true)
      return
    }
    if (workspace.state.open) workspace.closeWorkspace()
    setAppsOpen(true)
    selectApp(f.app_id)
    if (!pinnedApps?.some((a) => a.id === f.app_id)) {
      queryClient.invalidateQueries({ queryKey: ['apps', agentName] })
    }
  }), [agentName, chatId, workspace, pinnedApps, queryClient, selectApp, setAppsOpen, setProjectsOpen])

  // Ctrl/Cmd+E toggles the workspace overlay.
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (blockedByModal(e)) return
      if ((e.metaKey || e.ctrlKey) && (e.key === 'e' || e.key === 'E')) {
        const tag = (e.target as HTMLElement | null)?.tagName
        // Don't hijack the shortcut while the user is typing into the
        // textarea — but we still let the textarea bubble it through; if
        // they really mean to fire it they can drop focus first.
        if (tag === 'INPUT') return
        e.preventDefault()
        workspace.toggleWorkspace()
      }
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [workspace])

  // Deep-link from a file-conflict notification: ?recover=1 opens the workspace
  // overlay + the Recover bin modal, and the param goes in the same write.
  const [recoverRequested, setRecoverRequested] = useState(false)
  const recoverParam = searchParams.get('recover') === '1'
  const [recoverSeen, setRecoverSeen] = useState(false)
  if (recoverSeen !== recoverParam) {
    setRecoverSeen(recoverParam)
    if (recoverParam) setRecoverRequested(true)
  }
  useEffect(() => {
    if (searchParams.get('recover') === '1') workspace.openFromLink('recover')
  }, [searchParams, workspace])

  return {
    workspace, lastAssistantMessageId, canManageThisAgent, canWriteThisWorkspace, recoverRequested, setRecoverRequested,
    appsActive, setAppsOpen, showHomeActive, toggleApps, appsActiveId, selectApp,
    setProjectsOpen, toggleDock, isProjectChat, chatPins, dockAvailable, projectsActive,
  }
}

export function useAppSendPrompt({
  interactive, chatId, ws, sessionId, warmingUp, mode, model, chatActiveLayer, selectedLayer,
  setAppsOpen, setWarmingUp, serverKickPendingRef, sendAppAction, agentName, keepAppsOnChatEntryRef, handleSelectChat,
  handleNewChat,
}: {
  interactive: ReturnType<typeof useInteractiveChat>
  chatId: Stream['chatId']
  ws: Stream['ws']
  sessionId: Stream['sessionId']
  warmingUp: boolean
  mode: Stream['mode']
  model: Stream['model']
  chatActiveLayer: string | null
  selectedLayer: string | null
  setAppsOpen: Overlays['setAppsOpen']
  setWarmingUp: (v: boolean) => void
  serverKickPendingRef: RefObject<false | { chatId: string | null }>
  sendAppAction: Stream['sendAppAction']
  agentName: string | undefined
  keepAppsOnChatEntryRef: RefObject<boolean>
  handleSelectChat: (selectedChatId: string, searchQuery?: string) => void
  handleNewChat: () => void
}) {
  // App send_prompt router — the host page decides the delivery rail:
  // interactive chat → typed into the terminal (composer rail, same as the
  // artifact PiP backchannel; the manifest approval gates it client-side
  // since PTY input is the user's own channel); open headless chat → the
  // app_action WS frame (server-gated); front page → create a chat, view it,
  // then deliver (retrying past the resume race). fire_task never comes here
  // (AppFrame routes it over REST). A button declared with `new_chat`
  // never uses the open chat: it takes the front page's path whatever is
  // on screen (the frame asked for a real click before it came here). A
  // button that names an item's chat (`chat_of`) goes where the platform
  // answers: into the item's chat, or a new chat of the person's own.
  // The members the router calls (the bundle is rebuilt every render).
  const { sessionInteractive, interactiveMode, routeSend, setShowRichView } = interactive
  const navigate = useNavigate()
  const handleAppSendPrompt = useCallback(
    async (
      app: PinnedApp,
      action: AppPromptAction,
      args: unknown,
      asked?: PressRoute,
    ): Promise<{ status: string; reason?: string }> => {
      const substituted = substituteArgs(action.prompt, args)
      // A press that makes a chat, or names an item's chat, is asked first:
      // a refusal makes none, and the answer says where it goes. A press
      // handed over from another page carries the answer it was given.
      let route = asked
      if (!route && (action.new_chat || !chatId || action.chat_of)) {
        route = await askPressRoute(app.id, action.id, args, !!chatId, agentName ?? '')
      }
      if (route && !route.ok) return route.ack
      const where = route?.ok ? route.where : 'new'
      const fresh = where === 'own' || (where !== 'item' && !!action.new_chat)

      // Open `target` and deliver there through the door a press in the
      // open chat uses, retrying past the resume race. A chat made for this
      // press goes again on a refusal and the page goes back; the item's
      // chat stays. Either way the panel is closed by then, so the person
      // reads the door's sentence in a toast.
      const pressInto = async (target: string, made: boolean) => {
        setAppsOpen(false)
        keepAppsOnChatEntryRef.current = false // app-action chats close the panel
        handleSelectChat(target)
        const back = async (ack: { status: string; reason?: string }) => {
          sayPressRefused(ack)
          if (!made) return
          await dropMadeChat(target)
          if (chatId) handleSelectChat(chatId)
          else handleNewChat()
        }
        for (let i = 0; i < 6; i++) {
          await new Promise((r) => setTimeout(r, 700))
          const ack = await sendAppAction(app, action.id, action.label, substituted, args)
          if (!(ack.status === 'denied' && ack.reason === 'not the viewed chat')) {
            if (ack.status !== 'sent' && ack.status !== 'queued') await back(ack)
            return ack
          }
        }
        const late = { status: 'denied', reason: 'chat not ready' }
        await back(late)
        return late
      }

      if (route?.ok && route.where === 'item' && route.chatId && route.chatId !== chatId) {
        return pressInto(route.chatId, false)
      }
      if (fresh && interactiveMode && agentName && (chatId || sessionId || warmingUp)) {
        // A terminal belongs to the chat it runs in: the press goes to the
        // agent's home, where a new terminal opens with it (the path a
        // press on the full-screen app page takes). The page is the same
        // component there, so the open chat is left first: the home
        // delivers only with no chat open. The page hears the delivery's
        // own answer.
        const key = `${Date.now()}`
        const reply = awaitPressReply(key)
        handleNewChat()
        navigate(`/chat/${agentName}`, {
          state: { pendingAppAction: { app, action, args, key, route } },
        })
        return reply
      }
      if (!fresh && sessionInteractive && chatId) {
        const built = buildAppActionText(app.title || app.slug, action.label, substituted)
        if ('error' in built) return { status: 'denied', reason: built.error }
        ws.sendPtyInput(chatId, ptyPasteB64(withInteractiveTime(built.framed, agentName)), true)
        return { status: 'sent' }
      }
      // No live terminal but interactive is the effective mode (agent default
      // or per-chat toggle) — front page or a dead interactive chat. Ride the
      // composer's own cold-start rail: the framed text goes up WITH the
      // warmup and the backend delivers it into the fresh terminal (or
      // server-kicks it as a -p turn on a decline — arm the adoption ref so
      // that turn engages the streaming UI, like the composer path).
      // Without this, the fresh terminal opened and the prompt never landed.
      if (interactiveMode && agentName) {
        const built = buildAppActionText(app.title || app.slug, action.label, substituted)
        if ('error' in built) return { status: 'denied', reason: built.error }
        const routed = routeSend(built.framed, {
          chatId, sessionId, warmingUp,
          warmupParams: { agentName, chatId: chatId || undefined, mode, model, layer: chatActiveLayer ?? selectedLayer ?? undefined },
          onColdStart: () => {
            setAppsOpen(false)
            setWarmingUp(true)
            serverKickPendingRef.current = { chatId: chatId || null }
          },
        })
        if (routed) {
          setShowRichView(false)
          return { status: 'sent' }
        }
      }
      if (chatId && !fresh) {
        return sendAppAction(app, action.id, action.label, substituted, args)
      }
      try {
        const res = await apiFetch('/v1/chats', {
          method: 'POST',
          body: JSON.stringify({ agent: agentName }),
        })
        if (!res.ok) return { status: 'denied', reason: 'could not start a chat' }
        return await pressInto((await res.json()).chat.id, true)
      } catch {
        return { status: 'denied', reason: 'could not start a chat' }
      }
    },
    [sessionInteractive, interactiveMode, routeSend, setShowRichView, chatId, sessionId, warmingUp, mode, model,
     chatActiveLayer, selectedLayer, ws, sendAppAction, agentName, handleSelectChat, handleNewChat,
     keepAppsOnChatEntryRef, serverKickPendingRef, setAppsOpen, setWarmingUp, navigate],
  )

  return { handleAppSendPrompt }
}

/** A send_prompt button pressed on the full-screen app page lands on the
 *  agent's home with the action in router state: deliver it exactly as the
 *  same button pressed in the overlay would (a new chat), once. Only on an
 *  open socket: the delivery sends on the socket its render saw, and the
 *  page's first render is still connecting (the action was refused and the
 *  new chat stayed empty). */
export function usePendingAppAction({ chatId, agentName, connected, handleAppSendPrompt }: {
  chatId: string | null
  agentName: string | undefined
  connected: boolean
  handleAppSendPrompt: ReturnType<typeof useAppSendPrompt>['handleAppSendPrompt']
}) {
  const location = useLocation()
  const navigate = useNavigate()
  // One delivery per press: the page is not remounted between a chat and
  // home, so the guard is the press's own key, never "once per page".
  const doneRef = useRef<string | null>(null)
  useEffect(() => {
    const pending = (location.state as { pendingAppAction?: { app: PinnedApp; action: AppPromptAction; args: unknown; key?: string; route?: PressRoute } } | null)?.pendingAppAction
    const key = pending?.key || 'first'
    if (!pending || chatId || !agentName || !connected || doneRef.current === key) return
    doneRef.current = key
    navigate(location.pathname + location.search, { replace: true, state: null })
    void handleAppSendPrompt(pending.app, pending.action, pending.args, pending.route)
      .then((ack) => answerPress(pending.key, ack))
  }, [location.state, location.pathname, location.search, chatId, agentName, connected, handleAppSendPrompt, navigate])
}
