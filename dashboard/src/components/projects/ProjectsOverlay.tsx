import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { apiFetch } from '../../api/auth'
import MarkdownContent from '../chat/markdown/MarkdownContent'
import AppFrame from '../apps/AppFrame'
import AppApprovalCard from '../apps/AppApprovalCard'
import { useChatStore } from '../../store/chatStore'
import type { ChatPins, PinnedApp } from '../../api/apps'
import PinnedFileRow from './PinnedFileRow'
import { parseBoard, type BoardLane } from './projectBoard'
import { LANE_STATUS, laneStatusOf, type LaneStatus } from '../../lib/status/chat'
import { appNeedsApproval } from '../apps/AppApprovalCard.helpers'
import { apiJson, withMessage } from '../../lib/http/apiJson'
import { CARD } from '../ui/classes'
import Fold from '../ui/Fold'

// The Dock — the chat's unified panel surface, opened from the composer's
// dock toggle. Panels compose by what the anchor chat carries:
//   - delegation chat (project slug or plain lineage): the platform lane
//     section on TOP (orchestrator + live lane cards + board.md context), a
//     hairline separator, then the agent-pinned PROJECT dashboard (AppFrame)
//     below at content height — ONE page scroll;
//   - any chat with a chat-scoped pin: that dashboard, full-panel;
//   - both: lanes on top with the chat app under them, project app below.
// The lane section itself is TWO stacked blocks (the board rows never
// interleave between the orchestrator card and the live cards): the LIVE
// block first (orchestrator card + live lane cards, the official lane
// representation), then the BOARD block as its own section (goal, the
// board's ## Lanes rows with checkboxes, Decisions/Hand-offs, collapsible
// full document). Lane liveness joins `chatStore` (the same `chat_status`
// WS feed the sidebar rides) so the generating pulse is instant between the
// 10s polls; the poll stays for lane-graph shape + `awaiting_user`, which
// the WS doesn't carry. A renderer, not an editor — the orchestrator
// session owns the board and the pinned dashboards.

interface LaneRow {
  id: string
  title: string
  agent: string
  delegate_role: string
  parent_chat_id: string
  status: string
  updated_at: string
}

interface Props {
  agent: string
  /** The open chat (anchor) — a project member, its orchestrator, or any
      chat carrying a chat-scoped pin. */
  chatId: string
  /** Host-page signal (chat row project_id/role) — gates the lane-graph
      fetch so non-project chats with a chat dock never hit /project. */
  isProjectChat: boolean
  /** The anchor chat's Dock pins (useChatPins) — undefined while loading. */
  pins?: ChatPins
  onSelectChat: (chatId: string) => void
  onClose: () => void
  onSendPrompt?: (app: PinnedApp, action: { id: string; label: string; prompt: string }, args: unknown) => Promise<{ status: string; reason?: string }>
  /** The chat dock's header stands back for a handle while the docked app
      has the focus on a short screen (`useDockedAppFocus`). */
  folded?: boolean
  onUnfold?: () => void
}

interface TreeNode {
  name: string
  path: string
  type: 'file' | 'dir'
  children?: TreeNode[]
}

/** Depth-first search for `projects/<id>/board.md` anywhere the caller can
 * see (agent workspace, or their own users/<name>/workspace — the tree is
 * already identity-filtered server-side, so no username guessing here). */
function findBoardPath(nodes: TreeNode[], suffix: string): string | null {
  for (const n of nodes) {
    if (n.type === 'file' && n.path.endsWith(suffix)) return n.path
    if (n.children) {
      const hit = findBoardPath(n.children, suffix)
      if (hit) return hit
    }
  }
  return null
}

// awaiting_user is the one warning: the dock's identity accents (header
// badge, orchestrator card) read the information colour, so the
// needs-attention chip stays readable as its own signal beside them.
const STATUS_STYLE: Record<LaneStatus, string> = {
  generating: 'bg-action-subtle text-link',
  awaiting_user: 'bg-status-warning-bg text-status-warning-fg',
  idle: 'bg-surface-muted text-secondary',
}

function StatusChip({ status }: { status: string }) {
  const style = STATUS_STYLE[status as LaneStatus] ?? STATUS_STYLE.idle
  const label = status === LANE_STATUS.AWAITING_USER ? 'awaiting user' : status
  // No dot inside the generating chip: in the unified live language the CARD
  // pulses while generating and a dot means only "finished, not opened yet".
  return (
    <span className={`px-1.5 py-0.5 rounded-full text-3xs font-medium ${style}`}>
      {label}
    </span>
  )
}

// Unified live-card language (same as the sidebar rows / Active-now widget):
// generating = pulsing action-subtle tint, no dot; finished-unread = the tint
// held steady + a dot beside the title; otherwise the plain card surface.
function laneCardStateClass(status: string, unread: boolean): string {
  if (status === LANE_STATUS.GENERATING) {
    return 'oto-row-live motion-reduce:animate-none bg-action-subtle ring-1 ring-inset ring-action/35'
  }
  if (unread) return 'bg-action-subtle ring-1 ring-inset ring-action/30'
  return 'bg-surface-card'
}

function UnreadDot() {
  return (
    <span
      title="New response, not opened yet"
      className="inline-block w-1.5 h-1.5 rounded-full bg-action shrink-0"
    />
  )
}

/** One pinned-dashboard panel: approval card (when pending) over the
 * sandboxed frame. The pin row carries its own agent (a project pin may be
 * pinned by another agent's orchestrator). `projectLanes` feeds the frame's
 * viewer-scoped `project_lanes` subscription (otodock.feed). `autoHeight`
 * sizes the frame to its content (the Dock's single-scroll layout) instead
 * of filling the parent. */
function AppPanel({ app, fallbackAgent, onSendPrompt, projectLanes, testId, autoHeight = false }: {
  app: PinnedApp
  fallbackAgent: string
  onSendPrompt?: Props['onSendPrompt']
  projectLanes?: unknown[]
  testId: string
  autoHeight?: boolean
}) {
  const appAgent = app.agent || fallbackAgent
  return (
    <div className={autoHeight ? 'flex flex-col' : 'flex flex-col min-h-0 h-full'} data-testid={testId}>
      {appNeedsApproval(app) && (
        <AppApprovalCard key={app.id} app={app} agent={appAgent} />
      )}
      {/* Docked (autoHeight) panels drop the horizontal inset: the column
          wrapper already carries the page padding, and the extra 8px made the
          dashboard sit visibly narrower than the lane cards above it
          (the edges align, especially on mobile). */}
      <div className={autoHeight ? 'py-2' : 'flex-1 min-h-0 p-2'}>
        <AppFrame app={app} agent={appAgent} onSendPrompt={onSendPrompt} projectLanes={projectLanes} autoHeight={autoHeight} />
      </div>
    </div>
  )
}

export default function ProjectsOverlay({
  agent, chatId, isProjectChat, pins, onSelectChat, onClose, onSendPrompt, folded = false, onUnfold,
}: Props) {
  const { data: graph } = useQuery({
    queryKey: ['chat-project', chatId],
    queryFn: async () => {
      return apiJson<{ project_id: string; chats: LaneRow[] }>(`/v1/chats/${chatId}/project`)
        .catch(withMessage('Failed to fetch project'))
    },
    enabled: isProjectChat,
    refetchInterval: 10_000,
  })

  const projectId = graph?.project_id
  const { data: boardMd } = useQuery({
    queryKey: ['project-board', agent, projectId],
    queryFn: async () => {
      if (!projectId) return null
      // Board location follows the orchestrator's workspace: shared agents
      // write workspace/, personal-scope work lands under the writer's own
      // users/<name>/workspace. Locate it through the (identity-filtered)
      // file tree instead of guessing path prefixes.
      const treeRes = await apiFetch(`/v1/agents/${encodeURIComponent(agent)}/files`)
      if (!treeRes.ok) return null
      const { tree } = await treeRes.json() as { tree: TreeNode[] }
      const boardPath = findBoardPath(tree ?? [], `projects/${projectId}/board.md`)
      if (!boardPath) return null
      const res = await apiFetch(
        `/v1/agents/${encodeURIComponent(agent)}/files/${boardPath.split('/').map(encodeURIComponent).join('/')}`,
      )
      if (!res.ok) return null
      const data = await res.json()
      return typeof data?.content === 'string' ? data.content : null
    },
    enabled: !!projectId,
    refetchInterval: 10_000,
  })

  // Live turn state per lane: chatStore's WS truth beats the 10s poll in
  // BOTH directions (lib/status/chat.ts laneStatusOf — a streaming slice
  // pulses instantly, a ready/failed slice retires a stale "generating").
  const byChat = useChatStore((s) => s.byChat)
  const liveStatus = (id: string, polled: string): string =>
    laneStatusOf(byChat[id]?.status, polled)
  // Finished-unread per lane chat — the same store flag the sidebar dot
  // rides (chat_status flips it on a background finish, chat_read clears).
  const laneUnread = (id: string): boolean => !!byChat[id]?.unread

  const board = useMemo(() => (boardMd ? parseBoard(boardMd) : null), [boardMd])
  const chats = graph?.chats ?? []

  // The live cards show the ANCHOR's delegation round: the root the open chat
  // belongs to (its parent, or itself when it delegated) plus that root's own
  // workers. A long-lived project slug accretes rounds — lanes from OTHER
  // rounds collapse into the "Other project lanes" disclosure below, so the
  // dock never buries the current round under finished history.
  const anchor = chats.find((c) => c.id === chatId)
  const rootId = anchor?.parent_chat_id || chatId
  const roundChats = anchor
    ? chats.filter((c) => c.id === rootId || c.parent_chat_id === rootId)
    : chats
  const orchestrator = roundChats.find((c) => c.id === rootId)
    ?? roundChats.find((c) => c.delegate_role === 'orchestrator')

  // The `project_lanes` feed rows a docked dashboard may subscribe to — the
  // viewer's own /project slice with the WS-live status merged in, and the
  // project's title from the board this viewer reads ("" with none).
  const laneFeedRows = useMemo(
    () => (graph
      ? chats.map((c) => ({ ...c, status: laneStatusOf(byChat[c.id]?.status, c.status), project_title: board?.title ?? '' }))
      : undefined),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [graph, byChat, board],
  )

  // The LIVE block's lanes = the current round's worker chats; the board's
  // "## Lanes" rows render separately in the board block below (never
  // interleaved). Live beats round: a still-running lane from an earlier
  // round is project live state and stays among the cards (an adopting
  // orchestrator keeps full live visibility) — only finished history
  // collapses into the disclosure.
  const isLive = (c: LaneRow) => {
    const s = liveStatus(c.id, c.status)
    return s === LANE_STATUS.GENERATING || s === LANE_STATUS.AWAITING_USER
  }
  const outsideRound = chats.filter((c) => !roundChats.includes(c))
  const laneChats = [
    ...roundChats.filter((c) => c.id !== (orchestrator?.id ?? '')),
    ...outsideRound.filter(isLive),
  ]
  const otherLanes = outsideRound.filter((c) => !isLive(c))

  const projectApp = pins?.project ?? null
  const chatApp = pins?.chat ?? null
  const filePins = pins?.files ?? []

  // Pinned files — read-only living documents (plan files, specs, notes),
  // each a collapsed row that expands to a live render. Rendered as its own
  // section in BOTH dock flavors.
  const filePinsSection = filePins.length > 0 ? (
    <div className="mb-4">
      <div className="border-t border-subtle mb-3" />
      <p className="text-3xs font-semibold text-tertiary uppercase tracking-wider mb-1.5">Pinned files</p>
      <div className="space-y-1.5">
        {filePins.map((f) => <PinnedFileRow key={f.id} pin={f} />)}
      </div>
    </div>
  ) : null

  // ── Chat dock (non-project chat): the pinned app IS the overlay ──────────
  if (!isProjectChat) {
    return (
      <div className="flex-1 min-h-0 flex flex-col bg-surface-page pt-14" data-testid="projects-overlay">
        <Fold folded={folded} standIn={(
          <button
            type="button"
            onClick={() => onUnfold?.()}
            data-testid="dock-header-handle"
            aria-label={chatApp?.title || chatApp?.slug || 'Chat dock'}
            title="Show the dock's header"
            className="flex h-7 w-full shrink-0 items-center justify-center border-b border-subtle transition-colors hover:bg-surface-hover"
          >
            <span aria-hidden="true" className="h-1 w-10 rounded-full border-2 border-strong" />
          </button>
        )}>
        <div className="flex items-center justify-between px-4 py-1">
          <h2 className="text-sm font-semibold text-primary truncate">
            {chatApp?.title || chatApp?.slug || 'Chat dock'}
          </h2>
          <button
            onClick={onClose}
            className="w-7 h-7 rounded-control flex items-center justify-center text-tertiary hover:text-primary hover:bg-surface-hover transition-colors"
            title="Close chat dock"
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>
        </Fold>
        {filePinsSection ? (
          // With file pins the chat dock becomes a page scroll: the app (if
          // any) at content height on top, the pinned files below.
          <div className="flex-1 min-h-0 overflow-y-auto">
            <div className="px-2 pb-8">
              {chatApp && (
                <div className={`${CARD} overflow-hidden mb-4`}>
                  <AppPanel key={chatApp.id} app={chatApp} fallbackAgent={agent} onSendPrompt={onSendPrompt} testId="dock-chat-app" autoHeight />
                </div>
              )}
              {filePinsSection}
            </div>
          </div>
        ) : chatApp ? (
          <AppPanel key={chatApp.id} app={chatApp} fallbackAgent={agent} onSendPrompt={onSendPrompt} testId="dock-chat-app" />
        ) : (
          <div className="flex-1 flex items-center justify-center text-sm text-tertiary">
            Nothing docked to this chat.
          </div>
        )}
      </div>
    )
  }

  // One card shape for round lanes AND the collapsed other-round rows (which
  // may include other rounds' orchestrators — the role label says so).
  const laneCard = (c: LaneRow) => {
    const status = liveStatus(c.id, c.status)
    const unread = laneUnread(c.id)
    return (
      <button
        key={c.id}
        onClick={() => onSelectChat(c.id)}
        className={`w-full text-left px-3 py-2 rounded-card shadow-elevation-1 hover:bg-surface-hover transition-colors flex items-center justify-between gap-2 ${
          laneCardStateClass(status, unread)
        }`}
      >
        <span className="min-w-0 flex items-center gap-1.5">
          {unread && status !== LANE_STATUS.GENERATING && <UnreadDot />}
          <span className="min-w-0">
            <span className="block text-xs font-medium text-primary truncate">{c.title || c.id.slice(0, 8)}</span>
            <span className="block text-3xs text-secondary">{c.delegate_role === 'orchestrator' ? 'orchestrator' : 'lane'} · {c.agent}</span>
          </span>
        </span>
        <StatusChip status={status} />
      </button>
    )
  }

  // ── Project dock: pinned project app (primary) beside the lane cards ─────
  const lanesPanel = (
    // Full-bleed at a flat px-2: dashboards use the whole tab width on
    // desktop, matching the standing-apps tab's p-2 frame — the lanes widen
    // with them so the page keeps one aligned edge.
    <div className="px-2 pt-14 pb-3">
      {/* Header */}
      <div className="flex items-center justify-between mb-1">
        <h2 className="text-lg font-display font-semibold text-primary truncate">
          {board?.title || projectId || 'Project'}
        </h2>
        <div className="flex items-center gap-2">
          {board?.status && (
            <span className="px-2 py-0.5 rounded-full text-3xs font-semibold uppercase tracking-wide bg-status-info-bg text-status-info-fg">
              {board.status}
            </span>
          )}
          <button
            onClick={onClose}
            className="w-7 h-7 rounded-control flex items-center justify-center text-tertiary hover:text-primary hover:bg-surface-hover transition-colors"
            title="Close project dock"
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>
      </div>
      {/* Orchestrator card — the information edge, the delegating session's accent */}
      {orchestrator && (
        <button
          onClick={() => onSelectChat(orchestrator.id)}
          className={`w-full text-left mb-3 px-3 py-2 rounded-card shadow-elevation-1 border-l-2 border-l-status-info-solid hover:bg-surface-hover transition-colors flex items-center justify-between gap-2 ${
            laneCardStateClass(liveStatus(orchestrator.id, orchestrator.status), laneUnread(orchestrator.id))
          }`}
        >
          <span className="min-w-0 flex items-center gap-1.5">
            {laneUnread(orchestrator.id) && liveStatus(orchestrator.id, orchestrator.status) !== LANE_STATUS.GENERATING && <UnreadDot />}
            <span className="min-w-0">
              <span className="block text-xs font-semibold text-primary truncate">
                {orchestrator.title || 'Orchestrator'}
              </span>
              <span className="block text-3xs text-secondary">orchestrator · {orchestrator.agent}</span>
            </span>
          </span>
          <StatusChip status={liveStatus(orchestrator.id, orchestrator.status)} />
        </button>
      )}

      {/* Lanes — the LIVE worker chats (the pulse cards). The board's own
          lane rows live in the board block below, never between these. */}
      <p className="text-3xs font-semibold text-tertiary uppercase tracking-wider mb-1.5">Lanes</p>
      {laneChats.length === 0 && (
        <p className="text-xs text-tertiary mb-3">No lanes yet.</p>
      )}
      <div className="space-y-1.5 mb-4">
        {laneChats.map(laneCard)}
      </div>

      {/* Lanes from OTHER delegation rounds of this project (a reused slug
          accretes them over time) — present but out of the way. */}
      {otherLanes.length > 0 && (
        <details className="mb-4">
          <summary className="text-3xs font-semibold text-tertiary uppercase tracking-wider cursor-pointer select-none">
            Other project lanes ({otherLanes.length})
          </summary>
          <div className="space-y-1.5 mt-1.5">
            {otherLanes.map(laneCard)}
          </div>
        </details>
      )}

      {/* ── Board block — the board.md content as its own section, BELOW the
          live block: goal, the board's lane rows (plan view, non-interactive),
          Decisions/Hand-offs, and the collapsible full document. ── */}
      {(board || boardMd) && (
        <div className="mb-4">
          <div className="border-t border-subtle mb-3" />
          <p className="text-3xs font-semibold text-tertiary uppercase tracking-wider mb-1.5">Board</p>
          {board?.goal && (
            <p className="text-xs text-secondary mb-2">{board.goal}</p>
          )}
          {board && board.lanes.length > 0 && (
            <div className="space-y-1 mb-3">
              {board.lanes.map((lane: BoardLane, i: number) => (
                <div
                  key={`${lane.name}-${i}`}
                  className={`px-3 py-1.5 ${CARD} flex items-center justify-between gap-2`}
                >
                  <span className="min-w-0 flex items-center gap-2">
                    <span className={`inline-block w-3.5 h-3.5 rounded-sm border text-3xs leading-[13px] text-center shrink-0 ${
                      lane.done
                        ? 'bg-status-success-bg border-status-success-border text-status-success-fg'
                        : 'border-default bg-transparent text-transparent'
                    }`}>✓</span>
                    <span className="block text-xs text-secondary truncate">{lane.name}</span>
                  </span>
                  <StatusChip status={lane.done ? 'idle' : lane.status || 'idle'} />
                </div>
              ))}
            </div>
          )}

          {/* Decisions & hand-offs from the board document */}
          {board && (board.decisions.length > 0 || board.handoffs.length > 0) && (
            <div className="grid sm:grid-cols-2 xl:grid-cols-3 gap-3 mb-3">
              {board.decisions.length > 0 && (
                <div className={`px-3 py-2 ${CARD}`}>
                  <p className="text-3xs font-semibold text-tertiary uppercase tracking-wider mb-1">Decisions</p>
                  <ul className="text-xs text-secondary space-y-1 list-disc list-inside">
                    {board.decisions.map((d, i) => <li key={i}>{d}</li>)}
                  </ul>
                </div>
              )}
              {board.handoffs.length > 0 && (
                <div className={`px-3 py-2 ${CARD}`}>
                  <p className="text-3xs font-semibold text-tertiary uppercase tracking-wider mb-1">Hand-offs</p>
                  <ul className="text-xs text-secondary space-y-1 list-disc list-inside">
                    {board.handoffs.map((d, i) => <li key={i}>{d}</li>)}
                  </ul>
                </div>
              )}
            </div>
          )}

          {/* Full board document for everything the structured view skips. */}
          {boardMd && (
            <details className={`${CARD} px-3 py-2`}>
              <summary className="text-3xs font-semibold text-tertiary uppercase tracking-wider cursor-pointer select-none">
                Board file
              </summary>
              <div className="mt-2 text-sm">
                <MarkdownContent>{boardMd}</MarkdownContent>
              </div>
            </details>
          )}
        </div>
      )}

      {/* Pinned files — living documents beside the board (plan file,
          specs), collapsed rows below the board block. */}
      {filePinsSection}

      {/* The anchor chat's own docked dashboard rides below the lanes —
          content-height, the page scroll owns it. */}
      {chatApp && (
        <div className={`mt-4 ${CARD} overflow-hidden`}>
          <AppPanel key={chatApp.id} app={chatApp} fallbackAgent={agent} onSendPrompt={onSendPrompt} projectLanes={laneFeedRows} testId="dock-chat-app" autoHeight />
        </div>
      )}
    </div>
  )

  if (!projectApp) {
    // Lanes-only — one scroll container.
    return (
      <div className="flex-1 min-h-0 overflow-y-auto bg-surface-page" data-testid="projects-overlay">
        {lanesPanel}
      </div>
    )
  }

  // App + lanes: ONE page scroll on every breakpoint — the platform lane
  // section on top (orchestrator + lanes ARE the delegate session's live
  // state), a hairline separator, then the pinned project dashboard at its
  // natural content height. No inner scroll containers: the frame adopts the
  // app's reported height, so the user scrolls the page, never a panel.
  return (
    <div className="flex-1 min-h-0 bg-surface-page overflow-y-auto" data-testid="projects-overlay">
      {lanesPanel}
      {/* Same full-bleed px-2 inset as the lanes — the platform section and
          the dashboard read as one page, edges aligned on every
          breakpoint. */}
      <div className="px-2 pb-8">
        <div className="border-t border-subtle mb-3" />
        <AppPanel key={projectApp.id} app={projectApp} fallbackAgent={agent} onSendPrompt={onSendPrompt} projectLanes={laneFeedRows} testId="dock-project-app" autoHeight />
      </div>
    </div>
  )
}
