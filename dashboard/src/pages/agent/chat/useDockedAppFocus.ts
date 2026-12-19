// "The app has the focus": on a screen short of room (lib/ui/appRoom.ts), a tap
// into a docked app's frame folds the chat's bottom panel and the apps' tab
// strip, so the app gets the room.
//
// - The page sees the tap only as its window losing the focus to the frame
//   (useComposerHeight reads the same signal, and the same delay before it
//   acts, so a click lands before anything moves). That is usual, not sure:
//   an app that keeps the press to itself, or a scroll, moves no focus.
// - A keyboard that opens while the app has the focus folds it too, but only
//   until the person opens the panel: then it stays open until the focus
//   enters a frame again, so a keyboard that opens and closes never flaps.
// - It ends when the person opens the pill or the handle, the focus enters the
//   page's own parts (the top bar, the side bar, anything under the app root
//   outside the dock), the overlay closes, or the chat changes. The dock's own
//   controls (the app's menu, its confirm cards) and what they open over the
//   page (menus, the file preview, dialogs, all outside the app root) keep it.
// - `hold`: the panel shows something the person must see (a switch to
//   confirm, a lock, a limit, a voice conversation, a dropped connection, a
//   notice with a button): it opens and does not fold. A dictation that
//   records does not fold it either. `opensOn` changes when something arrives
//   the person must see once (a send the server refused: its words are back
//   in the box): it opens then, and may fold again.

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { isDictationActive } from '../../../audio/speechActivity'
import { FRAME_PRESS_MS } from '../../../hooks/useComposerHeight'
import { usePrimaryPointerCoarse } from '../../../hooks/usePrimaryPointerCoarse'
import { SYSTEM_SUBTYPE, WIRE } from '../../../api/wireEvents'
import type { DisplayMessage } from '../../../components/chat/types'
import { finishedBubble, isAgentReply } from '../../../lib/messageBlocks'
import { currentViewport, keyboardOpen, roomIsShort } from '../../../lib/ui/appRoom'

/** The newest reply a person can read, as a key (null when none): a finished
 *  bubble of the agent's with words. A bubble minted at a send, or while its
 *  turn runs, is no reply yet; the platform's own card and a worker's report
 *  are none either. */
export function newestReplyKey(messages: DisplayMessage[]): string | null {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i]
    if (!isAgentReply(m) || m.delegateCard || !finishedBubble(m)) continue
    if (m.blocks.some((b) => b.type === WIRE.TEXT && b.content.trim())) return m.renderKey ?? m.id
  }
  return null
}

/** The newest card of a send the server refused, as a key ('' when none). */
export function lastRefusalKey(messages: DisplayMessage[]): string {
  for (let m = messages.length - 1; m >= 0; m--) {
    const blocks = messages[m].blocks
    for (let b = blocks.length - 1; b >= 0; b--) {
      const block = blocks[b]
      if (block.type === WIRE.SYSTEM && block.subtype === SYSTEM_SUBTYPE.QUEUE_REFUSED) return `${messages[m].id}:${b}`
    }
  }
  return ''
}

/** On the wrappers of the chat page's app overlays (the apps and the Dock,
 *  in AgentChat.tsx). */
const APP_DOCK = '[data-app-dock]'
/** The folded panel's pill (ChatComposerBar): focusing it is no leaving. */
const PILL = '[data-composer-pill]'

function focusInDock(): boolean {
  const el = document.activeElement
  return el instanceof HTMLIFrameElement && !!el.closest(APP_DOCK)
}

/** The focus entered the page's own parts: under the app root, outside the
 *  dock and the pill. */
function leftForPage(target: EventTarget | null): boolean {
  if (!(target instanceof Element)) return false
  const root = document.getElementById('root')
  return !!root && root.contains(target) && !target.closest(APP_DOCK) && !target.closest(PILL)
}

export function useDockedAppFocus({ appShown, chatId, replyKey, hold, opensOn = '' }: {
  appShown: boolean
  chatId: string | null
  replyKey: string | null
  hold: boolean
  opensOn?: string
}) {
  const coarse = usePrimaryPointerCoarse()
  const [folded, setFolded] = useState(false)
  // The reply the person had when the panel folded: a newer one marks the pill.
  const [replyAtFold, setReplyAtFold] = useState<string | null>(null)
  const live = useRef({ replyKey, hold, coarse })
  useEffect(() => { live.current = { replyKey, hold, coarse } })
  // Armed while the frame holds the focus it took, until the person opens
  // the panel.
  const armed = useRef(false)
  const foldedRef = useRef(folded)
  useLayoutEffect(() => { foldedRef.current = folded })

  // The overlay closing, another chat, or something to see ends it (adjusted
  // while rendering).
  const [scope, setScope] = useState({ appShown, chatId, hold, opensOn })
  if (scope.appShown !== appShown || scope.chatId !== chatId || scope.hold !== hold || scope.opensOn !== opensOn) {
    setScope({ appShown, chatId, hold, opensOn })
    if (folded && (!appShown || chatId !== scope.chatId || hold || (opensOn && opensOn !== scope.opensOn))) setFolded(false)
  }

  useEffect(() => {
    if (!appShown) return
    armed.current = false
    let pending: ReturnType<typeof setTimeout> | null = null
    const fold = () => {
      const vp = currentViewport()
      const keyboard = keyboardOpen(vp, live.current.coarse)
      if (foldedRef.current || !armed.current || !focusInDock() || live.current.hold || isDictationActive()) return
      if (!roomIsShort(vp, keyboard)) return
      // The reply the person had at the fold: a resize while folded (a
      // keyboard in the app) never moves it.
      foldedRef.current = true
      setReplyAtFold(live.current.replyKey)
      setFolded(true)
    }
    // The page's window lost the focus: into a frame, or to another window.
    const onBlur = () => {
      if (pending) clearTimeout(pending)
      pending = setTimeout(() => {
        if (!focusInDock()) return
        armed.current = true
        fold()
      }, live.current.coarse ? 0 : FRAME_PRESS_MS)
    }
    const onFocusIn = (e: FocusEvent) => {
      if (!leftForPage(e.target)) return
      armed.current = false
      setFolded(false)
    }
    const vv = window.visualViewport
    keyboardOpen(currentViewport(), live.current.coarse)
    window.addEventListener('blur', onBlur)
    window.addEventListener('resize', fold)
    vv?.addEventListener('resize', fold)
    document.addEventListener('focusin', onFocusIn)
    return () => {
      if (pending) clearTimeout(pending)
      window.removeEventListener('blur', onBlur)
      window.removeEventListener('resize', fold)
      vv?.removeEventListener('resize', fold)
      document.removeEventListener('focusin', onFocusIn)
    }
  }, [appShown, chatId])

  const open = useCallback(() => {
    armed.current = false
    setFolded(false)
  }, [])
  return { folded, open, newReply: folded && replyKey !== null && replyKey !== replyAtFold }
}
