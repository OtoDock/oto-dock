import { useState, useEffect, useImperativeHandle, useLayoutEffect, useRef, useCallback, useMemo, type Ref } from 'react'
import { Link } from 'react-router-dom'
import { SoundIcon } from './SoundIcon'
import { ReportReplyButton } from './ReportReplyButton'
import { reportableReply } from '../../api/replyReports'

import type { ChatMessagesHandle, DisplayMessage, MessageBlock } from './types'
import { CARD_KIND, continuesAbove, delegateCardOf, finishedBubble, isAgentReply, nudgeNote, openTurnBubbles, pairBgCommandBlocks, REPORT_MISSING_BADGE, sendAgainKind, supersededUiBlocks, uiTitlesByPath } from '../../lib/messageBlocks'
import { storedRowId } from '../../lib/chat/storedBubbles'
import { asksPerson, carryGroupKeys, deriveActivityRuns, isNote, noteAsides, sameDrawnGroups, turnBusy, WORKING_GRACE_MS, type ActivityRun, type DrawnGroup } from '../../lib/activityGroups'
import { useActivityDisplay } from '../../hooks/useActivityDisplay'
import type { OlderPage } from '../../hooks/useChatMessages'
import BlockRenderer from './ChatBlockRenderer'
import ActivityGroup from './ActivityGroup'
import DelegateCard from './cards/DelegateCard'
import { useDelegateCards } from '../../hooks/useDelegateCards'
import { noteChatAtBottom } from '../../lib/device/storeReview'
import ErrorBoundary from '../ErrorBoundary'
import type { QueuedMessage } from '../../store/types'
import { WAKE_SOURCE } from '../../api/wireEvents'
import { CARD_WORDS } from '../../lib/kinds/card'
import QueuedMessages, { QueuedAttachments } from './QueuedMessages'
import { useSearch } from '../../contexts/useSearch'
import { useAuth } from '../../contexts/AuthContext'
import { canOpenAgent } from '../../lib/permissions'
import { copyOrSay } from '../../lib/copyText'
import { isEditable } from '../../lib/ui/editable'

/** "Working…" under the open turn's newest bubble once it stayed unchanged
 * for the grace with nothing running: every frame replaces the blocks array,
 * so the array the timer went quiet on is the clock. setState only in the
 * timer (a reset on change is the identity compare, not a write). */
function TurnWorking({ blocks }: { blocks: MessageBlock[] }) {
  const [quietOn, setQuietOn] = useState<MessageBlock[] | null>(null)
  useEffect(() => {
    const timer = setTimeout(() => setQuietOn(blocks), WORKING_GRACE_MS)
    return () => clearTimeout(timer)
  }, [blocks])
  if (quietOn !== blocks) return null
  return (
    <div role="status" data-testid="turn-working" className="flex items-center gap-1.5 py-1 text-xs text-tertiary">
      <span className="w-1.5 h-1.5 rounded-full bg-status-info-solid animate-pulse" />
      <span className="animate-pulse">Working…</span>
    </div>
  )
}

interface Props {
  messages: DisplayMessage[]
  agentName?: string
  // The page agent's CURRENT display name (from AgentChat's already-loaded
  // agent record) — useAgents() is undefined during the cold-load round-trip,
  // so resolving it here from the hook would paint the slug-cased name first.
  agentDisplayName?: string
  agentColor?: string
  chatId?: string
  onPermissionRespond: (requestId: string, approved: boolean) => void
  onPlanReviewResponse?: (requestId: string, action: string) => void
  onImplementPlan?: (planPath: string, mode: string) => void
  onImplementPlanCodex?: (mode: string) => void
  onQuestionAnswer?: (response: string) => void
  onQuestionAnswerStructured?: (requestId: string, answers: Record<string, { answers: string[] }>) => void
  onSendMessage?: (text: string) => void
  onPlanFetched?: (filename: string, content: string) => void
  onArtifactInteraction?: (token: string, title: string, payload: unknown) => Promise<{ status: string; reason?: string }>
  streaming?: boolean
  queuedMessages?: QueuedMessage[]
  /** Steers the engine accepted but has not reached yet (held until the
   * next block boundary): shown, never editable — they already sit in the
   * running turn. */
  pendingSteers?: QueuedMessage[]
  onCancelQueued?: (index: number) => void
  /** Whether this person may cancel a chip: their own, or any for an admin
   *  (a shared chat shows a teammate's chips too). Every chip without it. */
  mayCancelQueued?: (item: QueuedMessage) => boolean
  /** The turn-ended card's button: the page sends what the card asks for
   *  (Resume, or the turn's messages again), named by the message the card
   *  is in; the list reads which from the transcript. */
  onSendAgain?: (messageId: string) => void
  // Lazy chat-history scroll-back (loads older turns when the top comes into
  // view). Resolves how the page settled: `nothing` rests the fill pass,
  // `stale` starts it again with the next rows.
  onLoadOlder?: () => void | Promise<OlderPage>
  hasMoreOlder?: boolean
  loadingOlder?: boolean
  /** The rows' window (a new history, a seed): an oldest bubble that
   *  changes with it is a new window, not the page asked for. */
  windowEpoch?: number
  /** A live interactive terminal owns this chat's dialogs — question and
   * plan cards render read-only (see BlockRenderer). */
  dialogsInTerminal?: boolean
  /** The person may not send in this chat now: a question's answer box
   * gets no microphone. */
  questionMicLocked?: boolean
  /** The connection dropped: the answer box's microphone takes no tap. */
  questionMicDisabled?: boolean
  /** The open delegate cards, held by the page (`useDelegateCards`); without
   * them the list keeps its own. */
  openCards?: ReadonlySet<string>
  onToggleCard?: (key: string) => void
  ref?: Ref<ChatMessagesHandle>
}

// --- Scroll tuning: the follow and the arrow ---
//
// The list is a reversed column: at its bottom it stays there by itself while
// text grows, and anywhere else it holds what is read. So the view's place is
// the rule, and a scroll is a person's move whatever made it (a finger, a
// wheel, a key, the scrollbar, a wheel over an app's frame).

// Travel down in a row that is a move: less is the jitter of a lifting finger.
const MOVE_DOWN_PX = 10
// A move down that comes this near the bottom follows again: the text grows a
// line or two while a glide ends.
const REJOIN_PX = 48
const SCROLL_BTN_SHOW_PX = 100
const UP_KEYS = new Set(['ArrowUp', 'PageUp', 'Home'])
// How far above the view the top of the loaded history asks for the next
// older page: far enough that it usually lands before the top is reached.
const OLDER_PREFETCH_PX = 600
// Pages asked for in a row without a gesture while the loaded history does
// not reach that far (a page of steps alone folds into one short bubble):
// bounds the fill on a chat whose pages are all small, or never arrive.
const FILL_MAX_PAGES = 6

// --- Helpers ---

// How far above its bottom (the newest message) the list stands: a reversed
// column counts down from 0 there, and a bounce past the bottom reads as 0.
function fromBottom(el: HTMLElement): number {
  return Math.max(0, -el.scrollTop)
}

// A message header's date and time ("23 Nov", "14:05").
function messageTimeParts(iso: string): { date: string; time: string } {
  const d = new Date(iso)
  const mon = d.toLocaleString('en', { month: 'short' })
  const h = d.getHours().toString().padStart(2, '0')
  const m = d.getMinutes().toString().padStart(2, '0')
  return { date: `${d.getDate()} ${mon}`, time: `${h}:${m}` }
}

// Format timestamp for message headers
function formatMessageTime(iso: string): string {
  const { date, time } = messageTimeParts(iso)
  return `${date}, ${time}`
}

// Extract plain text from message blocks for the copy button and read
// aloud: a note drawn as an aside is not the answer (`asides`), one drawn as
// text is.
function extractPlainText(blocks: MessageBlock[], asides?: ReadonlySet<number>): string {
  return blocks
    .filter((b, i): b is { type: 'text'; content: string } => b.type === 'text' && !(isNote(b) && asides?.has(i)))
    .map(b => (isNote(b) ? b.content.trim() : b.content))
    .join('\n\n')
}

// --- Copy button component ---

function CopyMessageButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)

  const handleCopy = useCallback(() => {
    if (!text.trim()) return
    void copyOrSay(text).then((ok) => {
      if (!ok) return
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
    })
  }, [text])

  return (
    <button
      onClick={handleCopy}
      title="Copy message"
      className="copy-msg-btn p-1 rounded-sm hover:bg-surface-hover text-tertiary hover:text-secondary"
    >
      {copied ? (
        <svg className="w-3.5 h-3.5 text-status-success-fg" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
        </svg>
      ) : (
        <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z" />
        </svg>
      )}
    </button>
  )
}

// --- Scroll-to-bottom button ---

function ScrollToBottomButton({ onClick }: { onClick: () => void }) {
  return (
    <button
      onClick={onClick}
      className="scroll-to-bottom-btn flex items-center justify-center w-9 h-9 rounded-full
                 bg-surface-overlay shadow-elevation-3 text-link hover:text-link-hover
                 transition-all duration-200"
    >
      <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 14l-7 7m0 0l-7-7m7 7V3" />
      </svg>
    </button>
  )
}


// --- Main component ---

export default function ChatMessages({
  messages,
  agentName,
  agentDisplayName,
  agentColor,
  chatId,
  onPermissionRespond,
  onPlanReviewResponse,
  onImplementPlan,
  onImplementPlanCodex,
  onQuestionAnswer,
  onQuestionAnswerStructured,
  dialogsInTerminal,
  questionMicLocked,
  questionMicDisabled,
  onSendMessage,
  onPlanFetched,
  onArtifactInteraction,
  streaming,
  queuedMessages,
  pendingSteers,
  onCancelQueued,
  mayCancelQueued,
  onSendAgain,
  onLoadOlder,
  hasMoreOlder,
  loadingOlder,
  windowEpoch = 0,
  openCards: openCardsProp,
  onToggleCard: onToggleCardProp,
  ref,
}: Props) {
  const containerRef = useRef<HTMLDivElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const olderSentinelRef = useRef<HTMLDivElement>(null)
  const userScrolledUp = useRef(false)
  // The prepend anchor of a scroll-back page: armed when the page is
  // requested, refreshed by the gestures while it loads, consumed when it
  // lands (the layout effect below the observer).
  const prependAnchorRef = useRef<number | null>(null)
  // Where the loaded history's top was when a page was asked for, measured
  // from the content's bottom: what lands above it fades in.
  const oldEdgeRef = useRef<number | null>(null)
  // Where the view stands: at the `end`, let go of it but `near`, or `away`.
  const [place, setPlace] = useState<'end' | 'near' | 'away'>('end')
  const showScrollBtn = place === 'away' || (place === 'near' && !!streaming)
  // The store review ask waits for the end of a reply (lib/device/storeReview).
  const atEnd = place !== 'away'
  useEffect(() => {
    noteChatAtBottom(chatId, atEnd)
    return () => noteChatAtBottom(chatId, false)
  }, [chatId, atEnd])
  const { query: searchQuery, currentMatch } = useSearch()
  const { user } = useAuth()

  // A re-displayed ui artifact renders only at its newest position — older
  // instances of the same workspace file collapse to a chip (see UiArtifact) —
  // and an html-less re-display (no title on the wire) inherits the latest
  // title known for its path.
  const supersededUi = useMemo(() => supersededUiBlocks(messages), [messages])
  const uiTitles = useMemo(() => uiTitlesByPath(messages), [messages])

  // Delegate cards: the page's open set when it holds one, else the list's.
  const ownCards = useDelegateCards(chatId)
  const openCards = openCardsProp ?? ownCards.openCards
  const onToggleCard = onToggleCardProp ?? ownCards.toggleCard
  // Two cards with one key (two rounds of a task with the same text) get an
  // occurrence index, so one toggle never opens both. Counted from the
  // newest message: loading older ones prepends and never shifts an index.
  const cardKeys = useMemo(() => {
    const seen = new Map<string, number>()
    const keys = new Map<string, string>()
    for (let i = messages.length - 1; i >= 0; i--) {
      const m = messages[i]
      const key = m.delegateCard?.key
      if (!key) continue
      const n = seen.get(key) ?? 0
      seen.set(key, n + 1)
      keys.set(m.id, n ? `${key}#${n}` : key)
    }
    return keys
  }, [messages])

  // Compact activity view: runs of tool/thinking/subagent/bgcommand blocks
  // collapse into one chip each (ActivityGroup). Derived per message here,
  // alongside the other per-list memos; in Detailed mode the map stays empty
  // and the block loop below renders exactly the historical flat layout.
  const activityDisplay = useActivityDisplay()
  // The bubbles of the turn still open: their chips count a waited sub-agent
  // or background command as running, and the newest says "Working…".
  const openBubbles = useMemo(() => openTurnBubbles(messages, !!streaming), [messages, streaming])
  // The notes each bubble draws as asides (the rest are real messages,
  // drawn as text): a meeting bubble's, a finished bubble's last words.
  const asidesByMsg = useMemo(() => {
    const map = new Map<string, Set<number>>()
    for (const msg of messages) {
      // A terminal chat's bubbles carry no closing metadata: one outside the open turn is over.
      const finished = finishedBubble(msg) || !openBubbles.has(msg.id)
      map.set(msg.id, noteAsides(msg.blocks, { meeting: msg.badge === 'meeting', finished }))
    }
    return map
  }, [messages, openBubbles])
  const activityRunsByMsg = useMemo(() => {
    const map = new Map<string, { byStart: Map<number, ActivityRun>; grouped: Set<number> }>()
    if (activityDisplay !== 'compact') return map
    for (const msg of messages) {
      if (msg.role === 'user' && !msg.agentSlug) continue
      const { hiddenToolIdx } = pairBgCommandBlocks(msg.blocks)
      const runs = deriveActivityRuns(msg.blocks, hiddenToolIdx, {
        turnOpen: openBubbles.has(msg.id), asides: asidesByMsg.get(msg.id) ?? new Set(),
      })
      if (runs.length === 0) continue
      const byStart = new Map<number, ActivityRun>()
      const grouped = new Set<number>()
      for (const r of runs) {
        byStart.set(r.start, r)
        for (let i = r.start; i <= r.end; i++) grouped.add(i)
      }
      map.set(msg.id, { byStart, grouped })
    }
    return map
  }, [messages, activityDisplay, openBubbles, asidesByMsg])
  // Each group's key, carried by the steps it holds from the groups the list
  // drew (carryGroupKeys): what was drawn is kept per bubble, adjusted while
  // rendering.
  const [drawnGroups, setDrawnGroups] = useState<ReadonlyMap<string, DrawnGroup[]>>(() => new Map())
  const { groupKeyAt, drawn } = useMemo(() => {
    const groupKeyAt = new Map<string, Map<number, string>>()
    const drawn = new Map<string, DrawnGroup[]>()
    for (const msg of messages) {
      const info = activityRunsByMsg.get(msg.id)
      if (!info) continue
      const bubble = msg.renderKey ?? msg.id
      const runs = [...info.byStart.values()]
      const groups = carryGroupKeys(drawnGroups.get(bubble), msg.blocks, runs)
      drawn.set(bubble, groups)
      groupKeyAt.set(msg.id, new Map(runs.map((r, i) => [r.start, groups[i].key])))
    }
    return { groupKeyAt, drawn }
  }, [messages, activityRunsByMsg, drawnGroups])
  if (!sameDrawnGroups(drawn, drawnGroups)) setDrawnGroups(drawn)

  // The list follows by itself at its bottom: this brings back a view that
  // follows and stands off it (a send's smooth scroll, a move down that ended
  // near). It writes nowhere else, so it never cancels a person's scroll.
  useEffect(() => {
    const el = containerRef.current
    if (streaming && !userScrolledUp.current && !searchQuery && el && fromBottom(el) >= 1) {
      el.scrollTop = 0
    }
  }, [messages, streaming, searchQuery])

  // Scroll to current search match
  useEffect(() => {
    if (!searchQuery) return
    const timer = setTimeout(() => {
      const el = containerRef.current?.querySelector(`[data-search-index="${currentMatch}"]`)
      if (el) {
        el.scrollIntoView({ behavior: 'smooth', block: 'center' })
      }
    }, 50)
    return () => clearTimeout(timer)
  }, [searchQuery, currentMatch])

  // Pages the fill pass asked for since the last gesture or new history, and
  // its step (defined with the scroll-back below; a gesture runs one).
  const fillPagesRef = useRef(0)
  const fillStepRef = useRef<() => void>(() => {})
  useEffect(() => {
    const el = containerRef.current
    if (!el) return
    const onGesture = () => {
      fillPagesRef.current = 0
      // The user kept scrolling while an older page loads — restore to where
      // they ARE, not where they were when the sentinel fired.
      if (prependAnchorRef.current !== null) prependAnchorRef.current = el.scrollTop
      fillStepRef.current()
    }
    el.addEventListener('wheel', onGesture, { passive: true })
    el.addEventListener('touchmove', onGesture, { passive: true })
    return () => {
      el.removeEventListener('wheel', onGesture)
      el.removeEventListener('touchmove', onGesture)
    }
  }, [])

  // The view's place, read at each scroll and each change of size. A move up
  // lets go of the bottom; only a move down that comes back to it (or the
  // arrow, or a send) follows again. With another room to scroll than at the
  // last reading the content may have moved the view, so it counts for nothing
  // (no picture that loads and no reseed pulls a reading view down), but for a
  // view that left the bottom by other than what the content grew.
  const lastReadRef = useRef({ from: 0, room: 0 })
  const downTravelRef = useRef(0)
  const readPlace = useCallback(() => {
    const el = containerRef.current
    if (!el) return
    const last = lastReadRef.current
    const from = fromBottom(el)
    const room = el.scrollHeight - el.clientHeight
    lastReadRef.current = { from, room }
    const grown = room - last.room
    const left = last.from < 1 && Math.abs(from - grown) >= 1
    const moved = grown === 0 || left ? from - last.from : 0
    if (moved > 0) {
      downTravelRef.current = 0
      if (from >= 1) userScrolledUp.current = true
    } else if (moved < 0) {
      downTravelRef.current -= moved
      if (from < 1 || (downTravelRef.current >= MOVE_DOWN_PX && from < REJOIN_PX)) userScrolledUp.current = false
    }
    setPlace(from >= SCROLL_BTN_SHOW_PX ? 'away' : userScrolledUp.current && from >= 1 ? 'near' : 'end')
  }, [])
  useEffect(() => {
    const ro = new ResizeObserver(readPlace)
    if (contentRef.current) ro.observe(contentRef.current)
    if (containerRef.current) ro.observe(containerRef.current)
    return () => ro.disconnect()
  }, [readPlace])

  // A key's scroll is the browser's, and Chromium drops it when a line of text
  // lands as it starts. So a key that goes up leaves the bottom by itself.
  useEffect(() => {
    if (!streaming) return
    const onKey = (e: KeyboardEvent) => {
      const el = containerRef.current
      if (!el || e.defaultPrevented || isEditable(e.target) || !UP_KEYS.has(e.key)) return
      // A key pressed in a menu or a panel is theirs.
      if (e.target !== document.body && !el.contains(e.target as Node)) return
      if (fromBottom(el) < 1) el.scrollTop = -1
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [streaming])

  const scrollToBottom = useCallback(() => {
    userScrolledUp.current = false
    // An older page still loading must not restore the reading position
    // over the bottom.
    prependAnchorRef.current = null
    oldEdgeRef.current = null
    setPlace('end')
    if (containerRef.current) {
      // flex-col-reverse: scrollTop=0 = bottom (newest messages)
      containerRef.current.scrollTo({ top: 0, behavior: 'smooth' })
    }
  }, [])

  // The page's own send: back to the bottom even while scrolled up to read.
  useImperativeHandle(ref, () => ({
    pinToBottom: scrollToBottom,
  }), [scrollToBottom])

  // Lazy scroll-back: when the top sentinel comes into view, request the next older
  // page. flex-col-reverse is bottom-anchored, so prepending older rows SHOULD
  // preserve the viewport natively — but not every engine scroll-anchors
  // column-reverse (Firefox, some Android WebViews: the page visibly jumps when a
  // page lands), so the position is pinned explicitly: capture the
  // bottom-referenced scrollTop when the page is requested (refreshed on user
  // gestures while it loads), then restore it pre-paint the moment the oldest row
  // changes. On engines that anchored correctly the restore writes the value
  // scrollTop already has — a no-op. Refs keep the observer stable (no re-attach
  // churn); the guard reads the latest hasMore/loading.
  const canLoadOlderRef = useRef(false)
  const onLoadOlderRef = useRef(onLoadOlder)
  useLayoutEffect(() => {
    // An empty list has nothing to page from: a chat just switched to, its
    // history not painted yet (the left chat's cursor is still set).
    canLoadOlderRef.current = !!hasMoreOlder && !loadingOlder && messages.length > 0
    onLoadOlderRef.current = onLoadOlder
  })
  // A page asked for and not settled yet (one at a time); the list as it
  // was committed (a stale request compares it); a fill owed to the next
  // rows that come.
  const requestingRef = useRef(false)
  const committedRef = useRef(messages)
  useLayoutEffect(() => { committedRef.current = messages })
  const refillRef = useRef(false)
  // The window the list shows, and the one an older page was asked in.
  const windowEpochRef = useRef(windowEpoch)
  useLayoutEffect(() => { windowEpochRef.current = windowEpoch })
  const askedEpochRef = useRef(windowEpoch)
  const oldestId = messages[0]?.id
  const prevOldestIdRef = useRef(oldestId)
  const requestOlder = useCallback(() => {
    const root = containerRef.current
    const content = contentRef.current
    if (!root || !content || requestingRef.current || !onLoadOlderRef.current) return
    requestingRef.current = true
    askedEpochRef.current = windowEpochRef.current
    prependAnchorRef.current = root.scrollTop
    const first = content.querySelector<HTMLElement>('[data-msg-id]')
    oldEdgeRef.current = first ? content.getBoundingClientRect().bottom - first.getBoundingClientRect().top : null
    const asked = committedRef.current
    void Promise.resolve(onLoadOlderRef.current()).then((page) => {
      requestingRef.current = false
      if (page === 'landed' || page === undefined) return
      // Nothing landed: the anchor is void.
      prependAnchorRef.current = null
      oldEdgeRef.current = null
      if (page === 'nothing') {
        // An empty page or a failure: the fill rests until the next gesture.
        fillPagesRef.current = FILL_MAX_PAGES
        return
      }
      // Stale (the rows were reset meanwhile, or wait for their live
      // state): the fill starts again with the next rows, now when they
      // are on screen already, else when they come.
      fillPagesRef.current = 0
      if (committedRef.current !== asked) fillStepRef.current()
      else refillRef.current = true
    })
  }, [])
  useEffect(() => {
    const root = containerRef.current
    const target = olderSentinelRef.current
    if (!root || !target) return
    const io = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting) && canLoadOlderRef.current) {
          fillPagesRef.current = 0
          requestOlder()
        }
      },
      { root, rootMargin: `${OLDER_PREFETCH_PX}px 0px 0px 0px` },
    )
    io.observe(target)
    return () => io.disconnect()
  }, [requestOlder])

  // The prepend anchor: armed at request time, consumed exactly once when the
  // oldest loaded row changes (the page landed). useLayoutEffect runs after
  // the DOM mutation but before paint, so a mis-anchored engine never shows
  // the jumped frame. The bubbles that landed wholly above the old top fade
  // in (one the page merged with straddles it: it was on screen).
  useLayoutEffect(() => {
    const prev = prevOldestIdRef.current
    prevOldestIdRef.current = oldestId
    if (oldestId === prev) return
    // A new window of history, not a page: no anchor, or a window that came
    // while the page was loading (its rows are not the page's).
    if (prependAnchorRef.current === null || windowEpochRef.current !== askedEpochRef.current) {
      prependAnchorRef.current = null
      oldEdgeRef.current = null
      fillPagesRef.current = 0
      return
    }
    const el = containerRef.current
    if (el) el.scrollTop = prependAnchorRef.current
    prependAnchorRef.current = null
    const edge = oldEdgeRef.current
    oldEdgeRef.current = null
    const content = contentRef.current
    if (edge === null || !content) return
    const limit = content.getBoundingClientRect().bottom - edge
    for (const r of content.querySelectorAll<HTMLElement>('[data-msg-id]')) {
      const box = r.getBoundingClientRect()
      if (box.top >= limit - 1) break
      if (box.bottom > limit + 1) continue
      r.classList.add('chat-older-in')
      r.addEventListener('animationend', () => r.classList.remove('chat-older-in'), { once: true })
    }
  }, [oldestId])

  // A page that landed rows but changed no bubble (rows the list hides, the
  // tail of the oldest bubble's turn already drawn) never moves the oldest
  // id: its anchor is released when the loading ends, after the effect
  // above had its chance, so a later history window is not read as a page.
  const prevLoadingRef = useRef(loadingOlder)
  useLayoutEffect(() => {
    const was = prevLoadingRef.current
    prevLoadingRef.current = loadingOlder
    if (!was || loadingOlder) return
    prependAnchorRef.current = null
    oldEdgeRef.current = null
  }, [loadingOlder])

  // The fill pass: the observer fires on a change of intersection only, so a
  // page that leaves the top of the history within reach (one that does not
  // fill the view, the first one included: it lands before `hasMoreOlder`
  // is known) would end the scroll-back. Each time more history is known and
  // nothing loads, and at each gesture, the sentinel's place is measured and
  // the next page asked for while it is in reach, FILL_MAX_PAGES in a row at
  // most.
  const fillStep = useCallback(() => {
    const root = containerRef.current
    const target = olderSentinelRef.current
    if (!root || !target || !canLoadOlderRef.current || fillPagesRef.current >= FILL_MAX_PAGES) return
    if (target.getBoundingClientRect().bottom < root.getBoundingClientRect().top - OLDER_PREFETCH_PX) return
    fillPagesRef.current += 1
    requestOlder()
  }, [requestOlder])
  useLayoutEffect(() => { fillStepRef.current = fillStep })
  useEffect(() => {
    fillStep()
  }, [hasMoreOlder, loadingOlder, oldestId, fillStep])
  useEffect(() => {
    if (!refillRef.current) return
    refillRef.current = false
    fillStep()
  }, [messages, fillStep])

  return (
    <div className="flex-1 relative min-h-0">
    <div
      ref={containerRef}
      onScroll={readPlace}
      className="h-full overflow-y-auto flex flex-col-reverse px-1"
    >
      {/* Single child wrapper — column-reverse anchors this to the visual bottom.
          scrollTop=0 = newest messages visible. No scrollIntoView needed.
          Clipped across, never the scroller itself: a message wider than
          the pane (a long unbroken path) must not make the page scroll
          sideways, and a clipped scroller could still be scrolled there by
          a focus or a find. The side padding lives inside the clip, so what
          overhangs a message (a queued message's cancel button, a focus
          ring) stays in view on every engine, Safari's included (it has no
          clip margin); the width takes it in, so the column keeps 56rem.
          Below md the bottom padding clears one row of the status badges
          that float over the bottom right corner (ChatBottomPanel), always,
          so a badge that comes or goes never moves the list. */}
      <div data-copy="messages" ref={contentRef} className="max-w-[57.5rem] mx-auto w-full px-3 space-y-6 pt-14 pb-9 md:pb-4 overflow-x-clip">
        {/* Lazy scroll-back trigger (visual top = oldest loaded). The observer
            fires onLoadOlder as it nears the viewport; older rows prepend with no
            jump (column-reverse is bottom-anchored). */}
        {onLoadOlder && <div ref={olderSentinelRef} className="h-px" aria-hidden />}
        {/* Its height held while more history exists: nothing moves when the
            words come and go. */}
        {(hasMoreOlder || loadingOlder) && (
          <div className="h-8 flex items-center justify-center text-xs text-tertiary" data-testid="older-loading">
            {loadingOlder && <span role="status">Loading older messages…</span>}
          </div>
        )}
        {messages.map((msg, msgIdx) => {
          const hasText = msg.blocks.some(b => b.type === 'text')

          if (msg.role === 'user' && !msg.agentSlug) {
            // A message of photos alone has nothing to copy.
            const copyText = extractPlainText(msg.blocks)
            return (
              // Per-message crash isolation: one corrupt block must not
              // unmount the whole app (blank page) — see ErrorBoundary.
              <ErrorBoundary key={msg.renderKey ?? msg.id} variant="inline" label="This message">
              {/* The scroll margin keeps its first line clear of the floating
                  top bar when a fold scrolls it into view (Show less). */}
              <div className="flex flex-col items-end group/msg scroll-mt-16" data-msg-id={msg.id}>
                {/* Timestamp above bubble, and the caption of a message a card sent */}
                <span data-copy="skip" className="text-2xs text-tertiary mb-1 mr-1">
                  {formatMessageTime(msg.createdAt)}
                  {msg.fromCard && <span className="ml-2 text-2xs text-tertiary" data-testid="message-from-card">{CARD_WORDS.fromCard}</span>}
                  {msg.sentWithKey && <span className="ml-2 text-2xs text-tertiary" data-testid="message-from-key">Sent with the key {msg.sentWithKey}</span>}
                </span>
                {/* Bubble */}
                <div
                  className="max-w-[85%] rounded-card px-4 py-3 bg-action text-action-fg overflow-hidden"
                  style={{ overflowWrap: 'break-word', wordBreak: 'break-word' }}
                >
                  <div className="space-y-3">
                    {msg.blocks.map((block, i) => {
                      if (block.type === 'metadata') return null
                      return (
                        <BlockRenderer
                          key={i}
                          block={block}
                          blockId={`${msg.id}-b${i}`}
                          blockOrder={msgIdx * 1000 + i}
                          isUserMessage
                          chatId={chatId}
                          agentName={agentName}
                          onPermissionRespond={onPermissionRespond}
                          onPlanReviewResponse={onPlanReviewResponse}
                          onImplementPlan={onImplementPlan}
                          onImplementPlanCodex={onImplementPlanCodex}
                          onQuestionAnswer={onQuestionAnswer}
                          onQuestionAnswerStructured={onQuestionAnswerStructured}
                          dialogsInTerminal={dialogsInTerminal}
                          questionMicLocked={questionMicLocked}
                          questionMicDisabled={questionMicDisabled}
                          onSendMessage={onSendMessage}
                          onSendAgain={onSendAgain && !streaming ? () => onSendAgain(msg.id) : undefined}
                          sendAgainKind={sendAgainKind(messages, msg)}
                          onPlanFetched={onPlanFetched}
                          onArtifactInteraction={onArtifactInteraction}
                        />
                      )
                    })}
                  </div>
                </div>
                {/* Copy below bubble, right-aligned */}
                {copyText.trim().length > 0 && (
                  <div className="mt-1 mr-1 transition-opacity duration-150 [@media(hover:hover)]:opacity-0 [@media(hover:hover)]:group-hover/msg:opacity-100 focus-within:opacity-100">
                    <CopyMessageButton text={copyText} />
                  </div>
                )}
              </div>
              </ErrorBoundary>
            )
          }

          // Assistant message — full width, no bubble
          const meta = msg.blocks.find((b): b is Extract<MessageBlock, {type:'metadata'}> => b.type === 'metadata')
          const hasContent = msg.blocks.some(b => b.type !== 'metadata')
          // Report: the same complete-reply guard as the sound icon, an
          // agent's reply (never a person's message shown as one), a chat
          // that exists; a reply with no text once it is stored (its stored
          // row cannot be found by its words).
          const reportable = (!!meta || !streaming) && isAgentReply(msg) && !!chatId
            && (hasText || (storedRowId(msg.id) !== null && reportableReply(msg.blocks)))
          const asides = asidesByMsg.get(msg.id) ?? new Set<number>()
          // Fold each background command's Bash tool block into its bgcommand
          // pill (one expandable card per command instead of two stacked ones).
          const { hiddenToolIdx, bgPairs } = pairBgCommandBlocks(msg.blocks)
          const msgSlug = msg.agentSlug || agentName
          const displayName = msg.agentDisplayName
            || (msgSlug === agentName ? agentDisplayName : undefined)
            || (msgSlug ? msgSlug.replace(/-/g, ' ').replace(/\b\w/g, c => c.toUpperCase()) : 'Assistant')
          const initial = (msgSlug || 'A').charAt(0).toUpperCase()
          const avatarBg = msg.agentColor || agentColor || ''

          // Subtle separator between consecutive assistant messages; a reply
          // that goes on from the bubble above joins it instead (no header,
          // no separator), still its own bubble with its own footer. A card
          // above draws none: it sits on the person's side.
          const prevMsg = msgIdx > 0 ? messages[msgIdx - 1] : undefined
          const continues = !!msg.continuation && continuesAbove(prevMsg, msg)
          // An unfinished saved part the running turn's live part goes on
          // from: one reply, so its footer waits for the live part's.
          const nextMsg = messages[msgIdx + 1]
          const joinedBelow = !!nextMsg?.continuation && continuesAbove(msg, nextMsg) && !finishedBubble(msg)
            && openBubbles.has(nextMsg.id)
          const showSeparator = !continues && prevMsg && !delegateCardOf(prevMsg)
            && (prevMsg.role === 'assistant' || !!prevMsg.agentSlug)

          const card = delegateCardOf(msg)
          const cardKey = card ? (cardKeys.get(msg.id) ?? card.key) : ''
          // Header: avatar + agent name + badge + timestamp; a wake card's
          // names the platform's own prompt, a result card's its task.
          const header = card?.kind === CARD_KIND.WAKE ? (
            <>
              <span className="flex items-center justify-center w-6 h-6 rounded-full bg-surface-muted text-secondary shrink-0" aria-hidden="true">
                <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" />
                </svg>
              </span>
              <span className="text-sm font-semibold text-primary truncate min-w-0" data-testid="wake-card-label">
                {card.source === WAKE_SOURCE.MOVE
                  ? 'Continued after the move'
                  : card.source === WAKE_SOURCE.RELOAD
                    ? 'Continued after the reload'
                    : card.source === WAKE_SOURCE.CONTINUE ? 'Continued after a restart' : 'Scheduled wake'}
              </span>
              <span className="text-2xs text-tertiary whitespace-nowrap shrink-0">
                {formatMessageTime(msg.createdAt)}
              </span>
            </>
          ) : (
            <>
              <span
                data-copy="skip"
                className={`flex items-center justify-center w-6 h-6 rounded-full text-on-solid text-xs font-semibold shrink-0 ${avatarBg ? '' : 'bg-accent-agent-fill'}`}
                style={avatarBg ? { backgroundColor: avatarBg } : undefined}
              >
                {initial}
              </span>
              {/* A card's header shares a phone's 85 % with the time: there
                  the badge goes under the name, so the name keeps the row,
                  and the task's name waits for a wider screen. */}
              <span className={card ? 'flex min-w-0 flex-col items-start gap-0.5 sm:flex-row sm:items-center sm:gap-2' : 'contents'}
                data-testid="message-header-name">
                <span className="text-sm font-semibold text-primary truncate min-w-0 max-w-full">{displayName}</span>
                {msg.badge && (
                  <span data-copy="skip" className={`px-1.5 py-0.5 rounded-sm text-3xs font-medium whitespace-nowrap shrink-0 ${
                    msg.badge === REPORT_MISSING_BADGE
                      ? 'bg-status-warning-bg text-status-warning-fg'
                      : 'bg-accent-agent-bg text-accent-agent-fg'
                  }`}>
                    {msg.badge}
                  </span>
                )}
              </span>
              {card?.kind === CARD_KIND.RESULT && card.taskName && (
                <span className="hidden sm:inline text-xs text-secondary truncate min-w-0" data-testid="delegate-card-task">
                  {card.taskName}
                </span>
              )}
              {/* A phone keeps the time and leaves the date for a wider
                  screen, so the name has room. */}
              <span data-copy="skip" className="text-2xs text-tertiary whitespace-nowrap shrink-0" data-testid="delegate-card-time">
                <span className="hidden sm:inline">{messageTimeParts(msg.createdAt).date}, </span>
                {messageTimeParts(msg.createdAt).time}
              </span>
            </>
          )
          // The worker's chat, outside the toggle (a click opens the lane,
          // never the card), for a person who may open the worker's agent.
          const cardActions = card?.kind === CARD_KIND.RESULT && card.workerChatId && msg.agentSlug
            && canOpenAgent(user, msg.agentSlug) ? (
            <Link
              to={`/chat/${msg.agentSlug}/${card.workerChatId}`}
              className="shrink-0 px-1.5 py-0.5 rounded-sm text-3xs font-medium text-accent-agent-fg hover:bg-surface-hover transition-colors"
            >
              Open the worker's chat
            </Link>
          ) : undefined

          const body = (
            <>
              {/* Content blocks */}
              <div className="space-y-3">
                {msg.blocks.map((block, i) => {
                  if (block.type === 'metadata') return null
                  // Compact activity view: a run's start index renders the
                  // whole span as one chip; the rest of the span is skipped
                  // (composes with the hiddenToolIdx skip below — hidden
                  // indices inside dropped runs still fall through to it).
                  const runInfo = activityRunsByMsg.get(msg.id)
                  const run = runInfo?.byStart.get(i)
                  if (run) {
                    return (
                      <ActivityGroup
                        key={`${msg.renderKey ?? msg.id}:${groupKeyAt.get(msg.id)?.get(run.start) ?? run.start}`}
                        run={run}
                        blocks={msg.blocks}
                        msgId={msg.id}
                        msgIdx={msgIdx}
                        hiddenToolIdx={hiddenToolIdx}
                        bgPairs={bgPairs}
                        chatId={chatId}
                        agentName={msgSlug || agentName}
                        onPermissionRespond={onPermissionRespond}
                      />
                    )
                  }
                  if (runInfo?.grouped.has(i)) return null
                  if (hiddenToolIdx.has(i)) return null
                  // What woke a background review: one faint line, the
                  // reply's time on hover.
                  const reviewNote = nudgeNote(block)
                  if (reviewNote) {
                    return (
                      <p key={i} data-testid="review-note" title={formatMessageTime(msg.createdAt)}
                         className="my-0.5 text-xs leading-relaxed text-tertiary">
                        {reviewNote}
                      </p>
                    )
                  }
                  return (
                    <BlockRenderer
                      key={i}
                      block={block}
                      blockId={`${msg.id}-b${i}`}
                      blockOrder={msgIdx * 1000 + i}
                      isUserMessage={false}
                      chatId={chatId}
                      agentName={msgSlug || agentName}
                      onPermissionRespond={onPermissionRespond}
                      onPlanReviewResponse={onPlanReviewResponse}
                      onImplementPlan={onImplementPlan}
                      onImplementPlanCodex={onImplementPlanCodex}
                      onQuestionAnswer={onQuestionAnswer}
                      onQuestionAnswerStructured={onQuestionAnswerStructured}
                      dialogsInTerminal={dialogsInTerminal}
                      questionMicLocked={questionMicLocked}
                      questionMicDisabled={questionMicDisabled}
                      onSendMessage={onSendMessage}
                      onSendAgain={onSendAgain && !streaming ? () => onSendAgain(msg.id) : undefined}
                      sendAgainKind={sendAgainKind(messages, msg)}
                      onPlanFetched={onPlanFetched}
                      onArtifactInteraction={onArtifactInteraction}
                      bgPair={bgPairs.get(i)}
                      noteAside={asides.has(i)}
                      uiSuperseded={supersededUi.has(`${msgIdx}:${i}`)}
                      uiTitle={block.type === 'ui' && !block.title && block.path ? uiTitles.get(block.path) : undefined}
                    />
                  )
                })}
              </div>

              {/* Typing indicator — shows when assistant has no content yet */}
              {!hasContent && (
                <div className="flex items-center gap-1 py-1">
                  <span className="w-1.5 h-1.5 rounded-full bg-status-info-solid animate-bounce" style={{ animationDelay: '0ms' }} />
                  <span className="w-1.5 h-1.5 rounded-full bg-status-info-solid animate-bounce" style={{ animationDelay: '150ms' }} />
                  <span className="w-1.5 h-1.5 rounded-full bg-status-info-solid animate-bounce" style={{ animationDelay: '300ms' }} />
                </div>
              )}
              {/* The open turn's newest bubble, quiet with nothing running and
                  nothing asked of the person: the turn still works. */}
              {hasContent && msgIdx === messages.length - 1 && openBubbles.has(msg.id)
                && msg.badge !== 'meeting' && !dialogsInTerminal
                && !turnBusy(msg.blocks) && !asksPerson(msg.blocks) && (
                <TurnWorking blocks={msg.blocks} />
              )}

              {/* Footer: copy + badges, all left-aligned */}
              {(hasText || meta || reportable) && !joinedBelow && (
                <div data-copy="skip" className="flex items-center gap-2 mt-2 text-2xs">
                  {meta && (
                    <>
                      {meta.durationMs != null && (
                        <span className="flex items-center gap-1 px-1.5 py-0.5 rounded-full bg-surface-muted text-secondary">
                          <svg className="w-2.5 h-2.5 text-tertiary" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" />
                          </svg>
                          {(meta.durationMs / 1000).toFixed(1)}s
                        </span>
                      )}
                      {/* A subscription / local-model turn (costBilled false) keeps
                          its duration but hides the cost — an activity estimate,
                          not money. Missing flag (older rows) = shown. */}
                      {meta.costUsd != null && meta.costBilled !== false && (
                        <span className="flex items-center gap-1 px-1.5 py-0.5 rounded-full bg-surface-muted text-secondary">
                          <svg className="w-2.5 h-2.5 text-tertiary" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8c-1.657 0-3 .895-3 2s1.343 2 3 2 3 .895 3 2-1.343 2-3 2m0-8c1.11 0 2.08.402 2.599 1M12 8V7m0 1v8m0 0v1m0-1c-1.11 0-2.08-.402-2.599-1M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
                          </svg>
                          ${meta.costUsd.toFixed(2)}
                        </span>
                      )}
                    </>
                  )}
                  {(hasText || reportable) && (
                    <div className="flex items-center gap-1 transition-opacity duration-150 [@media(hover:hover)]:opacity-0 [@media(hover:hover)]:group-hover/msg:opacity-100 focus-within:opacity-100">
                      {hasText && <CopyMessageButton text={extractPlainText(msg.blocks, asides)} />}
                      {/* Sound icon only once the message is complete — `meta` is
                          the completion signal; `!streaming` covers older rows
                          (never read half-streamed text). */}
                      {hasText && (!!meta || !streaming) && <SoundIcon text={extractPlainText(msg.blocks, asides)} />}
                      {reportable && chatId && (
                        <ReportReplyButton chatId={chatId} messages={messages} index={msgIdx} />
                      )}
                    </div>
                  )}
                </div>
              )}
            </>
          )

          return (
            <ErrorBoundary key={msg.renderKey ?? msg.id} variant="inline" label="This message">
            {card ? (
              // A message to the agent from another agent or the platform:
              // on the person's side, at the person's width, its own surface.
              <div className="flex flex-col items-end group/msg" data-msg-id={msg.id}
                   style={{ overflowWrap: 'break-word', wordBreak: 'break-word' }}>
                <div className="max-w-[85%] min-w-0">
                  <DelegateCard
                    card={card}
                    blocks={msg.blocks}
                    open={openCards.has(cardKey)}
                    onToggle={() => onToggleCard(cardKey)}
                    header={header}
                    actions={cardActions}
                  >
                    {body}
                  </DelegateCard>
                </div>
              </div>
            ) : (
              <div className={continues ? 'group/msg -mt-3' : 'group/msg'} data-msg-id={msg.id}
                   data-continuation={continues || undefined}
                   style={{ overflowWrap: 'break-word', wordBreak: 'break-word' }}>
                {showSeparator && (
                  <div className="border-t border-subtle mb-6" />
                )}
                {!continues && <div className="flex items-center gap-2 mb-3">{header}</div>}
                {body}
              </div>
            )}
            </ErrorBoundary>
          )
        })}

        {/* Held steers: in the engine already, waiting for its next step —
            shown as the message they are, with no caption (the bubble alone
            says it was sent). */}
        {pendingSteers && pendingSteers.length > 0 && (
          <div className="space-y-2" data-testid="pending-steers">
            {pendingSteers.map((item, i) => (
              <div key={`s-${i}`} className="flex justify-end">
                <div className="max-w-[85%] rounded-card px-4 py-3 bg-action-subtle text-primary border border-dashed border-action">
                  <QueuedAttachments item={item} agentName={agentName} />
                  {item.text && <p className="text-sm whitespace-pre-wrap">{item.text}</p>}
                </div>
              </div>
            ))}
          </div>
        )}

        {/* Queued messages: the same chips the terminal view draws. */}
        {queuedMessages && queuedMessages.length > 0 && (
          <QueuedMessages items={queuedMessages} agentName={agentName} onCancel={onCancelQueued}
                          mayCancel={mayCancelQueued} />
        )}

      </div>
    </div>

    {/* Scroll-to-bottom button — positioned over the scroll area, outside the scroll container */}
    {showScrollBtn && (
      <div className="absolute bottom-3 left-0 right-0 flex justify-center pointer-events-none z-10">
        <div className="pointer-events-auto">
          <ScrollToBottomButton onClick={scrollToBottom} />
        </div>
      </div>
    )}
    </div>
  )
}
