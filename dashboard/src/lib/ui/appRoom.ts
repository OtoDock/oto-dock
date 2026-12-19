// The one rule that says whether a docked app on the chat page is short of
// room: the same on every device, read from the visual viewport, which an
// open keyboard shrinks. Only the keyboard's own line needs a touch screen (a
// desktop window made smaller is no keyboard). The height counts more than the
// width: a screen narrower than a small tablet always is (an app's content
// stacks into one column there), an open on-screen keyboard always is, and
// otherwise a visible height under MIN_HEIGHT_PX is. A pinch zoom is no room:
// it folds nothing.

export const NARROW_PX = 600
export const MIN_HEIGHT_PX = 670
/** On a touch screen, the visible height this far under the tallest seen at
 *  the same width is a keyboard. */
export const KEYBOARD_PX = 150

export interface Viewport { width: number; height: number; scale: number }

export function roomIsShort(vp: Viewport, keyboardOpen: boolean): boolean {
  if (vp.scale > 1.01) return false
  if (vp.width < NARROW_PX || keyboardOpen) return true
  return vp.height < MIN_HEIGHT_PX
}

// The tallest visible height seen at the current width (a new width, a turn
// of the device, starts over): the room before a keyboard took some of it.
let tallest = { width: 0, height: 0 }

/** Note the visible room; an on-screen keyboard is open when, on a touch
 *  screen, the height is KEYBOARD_PX under the tallest seen at this width. */
export function keyboardOpen(vp: Viewport, touch: boolean): boolean {
  if (Math.abs(vp.width - tallest.width) > 1) tallest = { width: vp.width, height: vp.height }
  else if (vp.scale <= 1.01) tallest.height = Math.max(tallest.height, vp.height)
  return touch && tallest.height - vp.height > KEYBOARD_PX
}

/** Test hook: forget the heights seen. */
export function _resetRoomForTests(): void {
  tallest = { width: 0, height: 0 }
}

/** The visual viewport (the layout viewport where a browser has none). */
export function currentViewport(): Viewport {
  const vv = window.visualViewport
  return vv
    ? { width: vv.width, height: vv.height, scale: vv.scale }
    : { width: window.innerWidth, height: window.innerHeight, scale: 1 }
}
