import { useState, useEffect, useCallback, useRef, useLayoutEffect } from 'react'
import { createPortal } from 'react-dom'
import { safeHref } from '../../../lib/safeUrl'
import { pushEscHandler } from '../../../lib/escStack'
import { blockedByModal } from '../../../lib/ui/modalLayers'
import { holdBack } from '../../../lib/ui/backLayer'
import { useReturnFocus, wrapTab } from '../../ui/focusReturn'
import { usePortalRoot } from '../../ui/portalRoot'
import { useSwipeGesture } from '../../../hooks/useSwipeGesture'
import Viewer from '../../viewer/Viewer'
import type { Size } from '../../viewer/zoomMath'
import { triggerDownload } from './imageDownload'
import { ON_STAGE, STAGE_FRAME, STAGE_TEXT, STAGE_TEXT_MUTED } from './stage'

export interface LightboxImage {
  /** Either url (external) or imageData+mimeType (base64) must be set. */
  url?: string
  imageData?: string
  mimeType?: string
  caption?: string
  attribution?: string
  /** Optional clickable destination — shows a "View source ↗" link in the lightbox footer. */
  linkUrl?: string
  /** Optional override for the download fetch; defaults to url. */
  downloadUrl?: string
}

interface Props {
  images: LightboxImage[]
  initialIndex?: number
  onClose: () => void
}

/** Whether an element shows the keyboard's ring: a key, not a click, put
 * the focus there. */
function ringShown(el: Element | null): boolean {
  try {
    return !!el?.matches(':focus-visible')
  } catch {
    return false
  }
}

function imageSrc(img: LightboxImage): string {
  if (img.url) return img.url
  if (img.imageData) return `data:${img.mimeType || 'image/jpeg'};base64,${img.imageData}`
  return ''
}

/**
 * The gallery around the platform's viewer: the stage, the counter,
 * previous and next, the caption, Download and the source link, Back and
 * Escape. The picture on show is the viewer's (zoom, pan, a quarter turn);
 * at the fit a swipe or an arrow changes the picture.
 */
export default function ImageLightbox({ images, initialIndex = 0, onClose }: Props) {
  const [idx, setIdx] = useState(initialIndex)
  const total = images.length
  const current = images[idx]
  // Latest onClose in a ref: the mount-ONCE integrations below (history
  // entry, Android globals, esc-stack) must never re-arm because a caller
  // passed a new inline `onClose` identity on a re-render. With `[onClose]`
  // deps, ANY single re-render of the host while the lightbox was open
  // closed it "by itself": the history effect's cleanup ran the async
  // `history.back()` for its old entry while the re-armed effect had already
  // pushed a new one and attached a fresh popstate listener — the back()
  // landed on that listener → onClose().
  const onCloseRef = useRef(onClose)
  useEffect(() => { onCloseRef.current = onClose }, [onClose])
  const [size, setSize] = useState<{ idx: number; size: Size } | null>(null)
  const [atFit, setAtFit] = useState(true)
  const outerRef = useRef<HTMLDivElement | null>(null)
  const viewRef = useRef<HTMLDivElement | null>(null)
  const portalRoot = usePortalRoot()
  useReturnFocus(true)
  // The keyboard starts on the picture (its zoom keys) and moves to each
  // picture shown after it, unless the person put it on a button here; Tab
  // stays inside. A passive effect: the opener, where the focus goes back
  // on close, is recorded first. The ring shows only while keys are in use,
  // never around the whole screen after a click or a swipe.
  const byKeys = useRef<boolean | null>(null)
  const setView = useCallback((el: HTMLDivElement | null) => { viewRef.current = el }, [])
  useEffect(() => {
    const el = viewRef.current
    if (!el) return
    const active = document.activeElement
    if (byKeys.current == null) byKeys.current = ringShown(active)
    else if (active && active !== document.body && outerRef.current?.contains(active)) return
    el.focus({ preventScroll: true, focusVisible: byKeys.current })
  }, [idx])
  useEffect(() => {
    const key = () => { byKeys.current = true }
    const pointer = () => { byKeys.current = false }
    window.addEventListener('keydown', key, true)
    window.addEventListener('pointerdown', pointer, true)
    return () => {
      window.removeEventListener('keydown', key, true)
      window.removeEventListener('pointerdown', pointer, true)
    }
  }, [])

  const showIndex = useCallback((i: number) => {
    setAtFit(true)
    setIdx(i)
  }, [])
  const goPrev = useCallback(() => showIndex((idx - 1 + total) % total), [idx, total, showIndex])
  const goNext = useCallback(() => showIndex((idx + 1) % total), [idx, total, showIndex])

  // Back closes the lightbox: the browser's (a history entry) and the
  // Android and iOS apps' (the window members their back script reads),
  // through the one owner of a layer Back closes (lib/ui/backLayer).
  // Mount-once by design (see onCloseRef above): one history entry per
  // lightbox lifetime. Re-arming on onClose identity is the self-close bug.
  useEffect(() => holdBack(() => onCloseRef.current()), [])

  useEffect(() => {
    const pop = pushEscHandler(() => onCloseRef.current(), () => outerRef.current)
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      pop()
      document.body.style.overflow = prev
    }
  }, [])

  // The arrows change the picture at the fit from anywhere in the lightbox
  // (it is modal); the viewer takes them first when it has the keyboard.
  const atFitRef = useRef(atFit)
  useLayoutEffect(() => { atFitRef.current = atFit })
  useEffect(() => {
    if (total <= 1) return
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || blockedByModal(e) || !atFitRef.current) return
      if (e.key === 'ArrowLeft') goPrev()
      else if (e.key === 'ArrowRight') goNext()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [goPrev, goNext, total])

  // Touch-swipe gesture inside the lightbox, mobile only (desktop has the
  // arrow keys and the ‹ › buttons). Swipe-LEFT goes to next, swipe-RIGHT
  // to previous. Only at the fit: zoomed, one finger moves the picture.
  useSwipeGesture(outerRef, {
    onSwipeLeft: total > 1 && atFit ? goNext : undefined,
    onSwipeRight: total > 1 && atFit ? goPrev : undefined,
    mobileOnly: true,
  })

  if (!current) return null
  const shownSize = size?.idx === idx ? size.size : null

  return createPortal(
    // Three rows: the header (the close button and the counter), the
    // picture (the viewer fills it), the footer (the caption and the
    // buttons). `h-dvh` keeps clear of the phone's own bars; the safe area
    // pads the footer.
    <div
      ref={outerRef}
      className={`fixed inset-0 z-50 flex flex-col ${STAGE_FRAME} overflow-hidden h-dvh`}
      onClick={onClose}
      onKeyDown={(e) => { if (outerRef.current) wrapTab(e, outerRef.current) }}
      style={{
        paddingBottom: 'max(0.75rem, env(safe-area-inset-bottom))',
      }}
    >
      <button
        onClick={onClose}
        className={`absolute top-3 right-3 z-10 w-9 h-9 flex items-center justify-center rounded-full ${ON_STAGE} text-lg transition-colors`}
        title="Close"
        aria-label="Close"
      >
        &times;
      </button>

      {total > 1 && (
        <>
          <button
            onClick={(e) => { e.stopPropagation(); goPrev() }}
            className={`absolute left-2 sm:left-4 top-1/2 -translate-y-1/2 z-10 w-10 h-10 flex items-center justify-center rounded-full ${ON_STAGE} text-2xl transition-colors`}
            title="Previous (←)"
            aria-label="Previous picture"
          >
            ‹
          </button>
          <button
            onClick={(e) => { e.stopPropagation(); goNext() }}
            className={`absolute right-2 sm:right-4 top-1/2 -translate-y-1/2 z-10 w-10 h-10 flex items-center justify-center rounded-full ${ON_STAGE} text-2xl transition-colors`}
            title="Next (→)"
            aria-label="Next picture"
          >
            ›
          </button>
          <div className={`absolute top-3 left-3 z-10 px-3 py-1 rounded-full ${ON_STAGE} text-xs`}>
            {idx + 1} / {total}
          </div>
        </>
      )}

      <div className="shrink-0 h-14" />

      <div className="flex-1 min-h-0" onClick={(e) => e.stopPropagation()}>
        <Viewer
          key={idx}
          item={{ name: current.caption || 'Image', kind: 'picture', src: imageSrc(current) }}
          surface="stage"
          label={current.caption || 'Image'}
          onAtFit={setAtFit}
          onPrev={total > 1 ? goPrev : undefined}
          onNext={total > 1 ? goNext : undefined}
          onPictureSize={(s) => setSize({ idx, size: s })}
          viewRef={setView}
        />
      </div>

      <div
        className={`shrink-0 flex flex-col items-center gap-0.5 text-center ${STAGE_TEXT} px-4 pt-3`}
        onClick={(e) => e.stopPropagation()}
      >
        {current.caption && (
          <p className="text-sm max-w-2xl max-h-24 overflow-y-auto">{current.caption}</p>
        )}
        {current.attribution && (
          <p className={`text-xs ${STAGE_TEXT_MUTED} line-clamp-1 max-w-2xl`}>{current.attribution}</p>
        )}
        {shownSize && (
          <p className={`text-3xs ${STAGE_TEXT_MUTED}`}>{shownSize.w} × {shownSize.h}</p>
        )}
        <div className="mt-2 flex flex-wrap justify-center gap-2">
          <button
            onClick={(e) => { e.stopPropagation(); triggerDownload(current, idx) }}
            className={`px-4 py-1.5 rounded-control ${ON_STAGE} text-sm transition-colors`}
          >
            ⬇ Download
          </button>
          {current.linkUrl && (
            <a
              href={safeHref(current.linkUrl)}
              target="_blank"
              rel="noopener noreferrer"
              onClick={(e) => e.stopPropagation()}
              className={`px-4 py-1.5 rounded-control ${ON_STAGE} text-sm transition-colors`}
            >
              View source ↗
            </a>
          )}
        </div>
      </div>
    </div>,
    portalRoot,
  )
}
