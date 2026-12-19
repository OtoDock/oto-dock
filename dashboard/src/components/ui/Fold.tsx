// A part of the page that folds away and comes back, with what stands in for
// it while folded (`standIn`: the message box's pill, the apps' handle). The
// layout changes once each way: folding, the content fades and slides a
// little in its place, then leaves the layout as the stand-in takes its place
// in the same render; opening, the stand-in leaves and the content takes its
// place in the same render, then fades in. So what sits beside it, an app's
// frame, re-lays out once and never on every frame of the motion. The motion
// is short and calm (`duration-base`), none under "reduce motion".
//
// At rest the content carries no opacity and no translate: either would make
// a stacking context, and the composer's menus must rank above the document
// pane, the terminal's bar and the artifact windows beside it.
//
// Folded, the content stays mounted (a draft, an upload on its way and the
// queue go on) and inert; it is open again, focusable, in the same
// render that unfolds it.

import { useEffect, useState, type ReactNode } from 'react'
import { DURATION, useReducedMotion } from '../chat/artifacts/motion'

type Phase = 'open' | 'fading' | 'folded' | 'showing'

const MOTION = 'transition-[opacity,translate] duration-base ease-standard motion-reduce:transition-none'

/** The classes of the content's own box in each phase: at rest nothing that
 *  makes a stacking context. The showing phase is transparent with no
 *  transition, so the fade in starts from nothing in the frame after it (a
 *  transition here would ease down from opaque, and the content would dip). */
function motionClasses(phase: Phase): string {
  if (phase === 'showing') return 'opacity-0 translate-y-1'
  return phase === 'fading' ? `${MOTION} opacity-0 translate-y-1` : MOTION
}

export default function Fold({ folded, children, standIn }: {
  folded: boolean
  children: ReactNode
  standIn?: ReactNode
}) {
  const reduced = useReducedMotion()
  const [phase, setPhase] = useState<Phase>(folded ? 'folded' : 'open')
  if (folded && (phase === 'open' || phase === 'showing')) setPhase(reduced ? 'folded' : 'fading')
  // Reopened in the middle of its fade, the content goes on from where it is.
  if (!folded && phase === 'fading') setPhase('open')
  if (!folded && phase === 'folded') setPhase(reduced ? 'open' : 'showing')
  useEffect(() => {
    if (phase === 'fading') {
      const done = setTimeout(() => setPhase('folded'), DURATION.base)
      return () => clearTimeout(done)
    }
    if (phase === 'showing') {
      // Two frames: the browser paints the content in place, transparent,
      // before the fade starts from there.
      let frame = requestAnimationFrame(() => { frame = requestAnimationFrame(() => setPhase('open')) })
      return () => cancelAnimationFrame(frame)
    }
  }, [phase])
  return (
    <>
      {phase === 'folded' && standIn}
      <div data-fold="" data-folded={folded || undefined} className={phase === 'folded' ? 'h-0 overflow-hidden' : undefined} inert={folded}>
        <div className={motionClasses(phase)}>
          {children}
        </div>
      </div>
    </>
  )
}
