// The room rule of a docked app (lib/ui/appRoom.ts): one rule for every
// device, read from the visible room alone. Narrower than 600 px always folds,
// an open on-screen keyboard always folds, otherwise a visible height under
// 670 px folds; a pinch zoom folds nothing.

import { describe, it, expect, beforeEach } from 'vitest'
import { _resetRoomForTests, keyboardOpen, roomIsShort } from '@/lib/ui/appRoom'

const vp = (width: number, height: number, scale = 1) => ({ width, height, scale })

beforeEach(() => { _resetRoomForTests() })

describe('roomIsShort', () => {
  it('folds on a phone and a small laptop, not on a normal laptop or a desktop', () => {
    expect(roomIsShort(vp(390, 740), false)).toBe(true)      // a phone in its browser
    expect(roomIsShort(vp(412, 860), false)).toBe(true)      // a tall phone in the app
    expect(roomIsShort(vp(844, 340), false)).toBe(true)      // a phone held sideways
    expect(roomIsShort(vp(1280, 590), false)).toBe(true)     // 1280 by 720
    expect(roomIsShort(vp(1366, 640), false)).toBe(true)     // 1366 by 768
    expect(roomIsShort(vp(1536, 700), false)).toBe(false)    // 1536 by 864
    expect(roomIsShort(vp(1920, 950), false)).toBe(false)    // 1920 by 1080
  })

  it('a tablet folds with its keyboard open, in either orientation', () => {
    expect(roomIsShort(vp(820, 1100), false)).toBe(false)
    expect(roomIsShort(vp(820, 720), true)).toBe(true)
    expect(roomIsShort(vp(1180, 790), false)).toBe(false)
    expect(roomIsShort(vp(1180, 450), true)).toBe(true)
  })

  it('a pinch zoom is no room', () => {
    expect(roomIsShort(vp(390, 300, 2.5), true)).toBe(false)
  })

  it('the lines: 599 is narrow, 669 is short', () => {
    expect(roomIsShort(vp(599, 2000), false)).toBe(true)
    expect(roomIsShort(vp(600, 670), false)).toBe(false)
    expect(roomIsShort(vp(600, 669), false)).toBe(true)
  })
})

describe('keyboardOpen', () => {
  it('on a touch screen, 151 px under the tallest height seen at this width', () => {
    expect(keyboardOpen(vp(820, 1100), true)).toBe(false)
    expect(keyboardOpen(vp(820, 950), true)).toBe(false)     // 150: a bar, no keyboard
    expect(keyboardOpen(vp(820, 949), true)).toBe(true)
    expect(keyboardOpen(vp(820, 720), true)).toBe(true)      // still open when the app takes the focus again
  })

  it('a new width starts over, a zoom teaches nothing, and a mouse has no keyboard', () => {
    keyboardOpen(vp(820, 1100), true)
    expect(keyboardOpen(vp(1180, 790), true)).toBe(false)    // the tablet turned
    keyboardOpen(vp(1180, 2000, 2), true)                    // a zoom's height is not the room
    expect(keyboardOpen(vp(1180, 600), true)).toBe(true)
    _resetRoomForTests()
    keyboardOpen(vp(1536, 900), false)
    expect(keyboardOpen(vp(1536, 700), false)).toBe(false)   // a desktop window made smaller
  })
})
