import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { apiFetch } from '../../api/auth'
import { MAX_SVG_BYTES, isSvgType, svgAddress } from '../../lib/media/svg'
import { getFileExtension } from '../../lib/fileTypes'
import ErrorBoundary from '../ErrorBoundary'
import { useDialogs } from '../ui/dialogs'
import Button from '../ui/Button'
import { probeLink } from '../chat/media/documentDownloads'
import { STAGE_FRAME, STAGE_TEXT, STAGE_TEXT_MUTED } from '../chat/media/stage'
import PictureContent from './PictureContent'
import { canPrint, printIn, printTab } from './printPdf'
import ViewerToolbar from './ViewerToolbar'
import type { PageLayout } from './pdfLayout'
import type { FileMark } from './pdfRanges'
import type { PdfProblem } from './pdfTypes'
import { useZoomPan, VIEW_PAD } from './useZoomPan'
import { MAX_PDF_BYTES, MAX_PICTURE_BYTES, RARE_PICTURES, SAY, VIEWER_KIND, ownLink, pictureType, type ViewerItem } from './viewerSource'
import { turned, type Size } from './zoomMath'

// The PDF half (the engine, its pages, find) loads only when a PDF opens.
const PdfContent = lazy(() => import('./PdfContent'))

type Say = keyof typeof SAY

export interface ViewerProps {
  item: ViewerItem
  /** A host's reload (the file changed): read again, keep the view. */
  reloadKey?: number
  /** The file is no longer there. */
  onGone?: () => void
  /** A gallery: whether the view sits at its fit, and the arrows there. */
  onAtFit?: (atFit: boolean) => void
  onPrev?: () => void
  onNext?: () => void
  /** Download from a sentence (a broken or too large file). */
  onDownload?: () => void
  /** The stage behind a picture, or the sunken surface behind pages. */
  surface?: 'stage' | 'sunken'
  /** The container's label for a screen reader. */
  label?: string
  /** Called once with the scroll container, for a host that focuses it. */
  viewRef?: (el: HTMLDivElement | null) => void
  /** A picture's own size, once it loaded (the gallery's size line). */
  onPictureSize?: (size: Size) => void
}

/** The space the find bar takes at the view's top, and the toolbar at a
 * PDF's bottom: what is under them can always be scrolled clear. */
const FIND_SPACE = 64
const BAR_SPACE = 80

/** A file that changed this often under its ranges is read whole. */
const RANGE_TRIES = 2

/**
 * The platform's viewer for a picture and a PDF: one zoom and pan engine
 * (`useZoomPan`), its toolbar, and the sentences a person reads when a file
 * cannot be shown. Every place that shows a picture or a PDF renders it with
 * the link its own Download uses.
 */
export default function Viewer({
  item, reloadKey = 0, onGone, onAtFit, onPrev, onNext, onDownload, surface, label, viewRef, onPictureSize,
}: ViewerProps) {
  const dialogs = useDialogs()
  // The one gate of every read below: a link of another origin is not read.
  const foreign = !!item.link && !ownLink(item.link)
  const link = foreign ? undefined : item.link
  const whole = !!item.whole
  const [turns, setTurns] = useState(0)
  const [said, setSay] = useState<Say | null>(null)
  const say: Say | null = foreign ? 'unread' : said
  const [revision, setRevision] = useState(0)
  const [retry, setRetry] = useState(0)
  // How often the file changed under its ranges since the host's last reload.
  const fileKey = `${link ?? ''}|${reloadKey}`
  const [changed, setChanged] = useState({ key: '', times: 0 })
  const changes = changed.key === fileKey ? changed.times : 0
  // The probe answered for this link, reload, retry and change.
  const probeKey = `${fileKey}|${retry}|${changes}`
  const [probed, setProbed] = useState('')
  const probing = !!link && probed !== probeKey
  const [ownSrc, setOwnSrc] = useState<string | null>(null)
  const pictureSrc = link ? ownSrc : item.src ?? null
  const [natural, setNatural] = useState<Size>({ w: 0, h: 0 })
  const [layout, setLayout] = useState<PageLayout | null>(null)
  const [pdfReady, setPdfReady] = useState(false)
  const [findOpen, setFindOpen] = useState(false)
  const [findSlot, setFindSlot] = useState<HTMLDivElement | null>(null)
  // What this revision of a PDF reads: a link, with the file that link's own
  // first byte named, in ranges; a null file reads the link whole. A link that
  // changes in place (every push of a document has a new one) keeps the last
  // pages on show until its own first byte answered, as a reload does.
  const [reading, setReading] = useState<{ link: string; file: FileMark | null } | null>(null)
  const onGoneRef = useRef(onGone)
  const fileKeyRef = useRef(fileKey)
  const linkRef = useRef(link)
  useLayoutEffect(() => {
    onGoneRef.current = onGone
    fileKeyRef.current = fileKey
    linkRef.current = link
  })
  // What the shown copy was read as: a reload whose answer is the same stops.
  const loaded = useRef<{ link: string; validator: string }>({ link: '', validator: '' })

  // The link's first byte: its status, its size, its validator.
  useEffect(() => {
    if (!link) return
    let alive = true
    probeLink(link).then((p) => {
      if (!alive) return
      setProbed(probeKey)
      if (!p.ok) {
        const why: Say = p.status === 404 ? 'gone' : p.status === 403 ? 'denied' : p.status === 413 ? 'tooLarge' : 'unread'
        setSay(why)
        if (why === 'gone') onGoneRef.current?.()
        return
      }
      const max = item.kind === VIEWER_KIND.pdf ? MAX_PDF_BYTES
        : isSvgType(pictureType(item.name)) ? MAX_SVG_BYTES : MAX_PICTURE_BYTES
      if (p.size != null && p.size > max) { setSay('tooLarge'); return }
      const same = loaded.current.link === link && !!p.validator && p.validator === loaded.current.validator
      setSay(null)
      if (same) return
      loaded.current = { link, validator: p.validator }
      // Ranges are of one file: only where every answer can say which. A file
      // that keeps changing is read whole.
      const file = !whole && p.status === 206 && p.size != null && p.validator && changes < RANGE_TRIES
        ? { size: p.size, validator: p.validator } : null
      setReading({ link, file })
      setRevision((r) => r + 1)
    }).catch(() => {
      if (!alive) return
      setProbed(probeKey)
      setSay('unread')
    })
    return () => { alive = false }
  }, [link, whole, item.kind, item.name, probeKey, changes])

  // A picture behind the install's own link: its bytes, drawn as the type its
  // name gives (an SVG from an address of no origin). A picture by address or
  // in memory is drawn as it is.
  useEffect(() => {
    if (item.kind !== VIEWER_KIND.picture || !link || revision === 0) return
    const leave = new AbortController()
    const type = pictureType(item.name)
    let url: string | null = null
    // A copy the browser keeps from before is asked about first.
    apiFetch(link, { cache: 'no-cache', signal: leave.signal }).then(async (res) => {
      if (!res.ok) throw new Error(String(res.status))
      const bytes = await res.blob()
      // A server that named no size: the bytes say it.
      if (isSvgType(type) && bytes.size > MAX_SVG_BYTES) {
        if (!leave.signal.aborted) setSay('tooLarge')
        return
      }
      const svg = isSvgType(type) ? await svgAddress(bytes) : null
      if (leave.signal.aborted) return
      url = svg ? null : URL.createObjectURL(new Blob([bytes], { type }))
      setOwnSrc(svg ?? url)
    }).catch(() => { if (!leave.signal.aborted) setSay('unread') })
    return () => {
      leave.abort()
      if (url) URL.revokeObjectURL(url)
    }
  }, [item.kind, link, item.name, revision])

  const pictureFailed = useCallback(() => {
    setSay(RARE_PICTURES.includes(getFileExtension(item.name)) ? 'pictureUnsupported' : 'brokenPicture')
  }, [item.name])

  const size: Size = item.kind === VIEWER_KIND.picture ? turned(natural, turns) : layout?.size ?? { w: 0, h: 0 }
  const topSpace = findOpen ? FIND_SPACE : VIEW_PAD
  const bottomSpace = item.kind === VIEWER_KIND.pdf ? BAR_SPACE : VIEW_PAD
  const pages = useMemo(() => (item.kind === VIEWER_KIND.pdf && layout
    ? {
      at: (y: number) => layout.pageAt(y),
      size: (i: number) => layout.pageSize(Math.min(i, layout.count - 1)),
      top: (i: number) => layout.box(Math.min(i, layout.count - 1)).top,
    }
    : undefined), [item.kind, layout])
  const {
    setContainer: setZoomContainer, setContent, zoom, mode, bounds, gesturing, visible, pads,
    zoomIn, zoomOut, fitTo, scrollToPage, follow,
    onPointerDown, onPointerMove, onPointerEnd, onMouseDown, onDoubleClick, onKeyDown,
  } = useZoomPan({ kind: item.kind, size, pageAt: pages?.at, pageSize: pages?.size, pageTop: pages?.top, topSpace, bottomSpace, onAtFit, onPrev, onNext })

  const currentPage = layout ? layout.pageAt(visible.y + visible.h / 2) + 1 : 1

  // A page whose own size is learned, or a turn, moves the pages under it:
  // the view stays on what it showed.
  const laid = useRef<PageLayout | null>(null)
  useLayoutEffect(() => {
    const before = laid.current
    laid.current = layout
    if (before && layout && before !== layout) follow((x, y) => layout.place(x, y, before))
  }, [layout, follow])

  const readLink = reading?.link
  const onProblem = useCallback((problem: PdfProblem) => {
    // The last link's document says nothing of the link the viewer has now.
    if (readLink !== linkRef.current) return
    if (problem === 'changed') {
      const key = fileKeyRef.current
      loaded.current = { link: '', validator: '' }
      setChanged((c) => ({ key, times: c.key === key ? c.times + 1 : 1 }))
      return
    }
    setSay(problem)
    if (problem === 'gone') onGoneRef.current?.()
  }, [readLink])
  const pdfCrashed = useCallback(() => setSay('noStart'), [])

  // Print: the bytes of the document on show, in the browser's own viewer.
  const [bytes, setBytes] = useState<{ read: () => Promise<Uint8Array> } | null>(null)
  const onBytes = useCallback((read: (() => Promise<Uint8Array>) | null) => setBytes(read && { read }), [])
  const printable = useMemo(() => item.kind === VIEWER_KIND.pdf && canPrint(), [item.kind])
  const print = useCallback(async () => {
    if (!bytes) return
    const tab = printTab()
    const said = !tab ? SAY.noTab : (await printIn(tab, bytes.read())) ? null : SAY.noPrint
    // A dialog: a toast would be under a preview's own.
    if (said) void dialogs.alert({ title: SAY.notPrinted, body: said })
  }, [bytes, dialogs])

  // Try again, and the password's button: the link is asked and opened anew. A
  // link whose first byte has not answered yet opens nothing in the meantime.
  const again = () => {
    if (readLink !== link) {
      loaded.current = { link: '', validator: '' }
      setReading(null)
    }
    setSay(null)
    setPdfReady(false)
    setRetry((r) => r + 1)
    setRevision((r) => r + 1)
  }

  const setContainer = useCallback((el: HTMLDivElement | null) => {
    setZoomContainer(el)
    viewRef?.(el)
  }, [setZoomContainer, viewRef])

  const bg = (surface ?? (item.kind === VIEWER_KIND.pdf ? 'sunken' : 'stage')) === 'stage' ? STAGE_FRAME : 'bg-surface-sunken'
  const onStage = bg === STAGE_FRAME
  const sentenceText = onStage ? STAGE_TEXT : 'text-secondary'
  // A link is shown once its first probe answered; a reload's probe keeps
  // what is on show (the page, the zoom).
  const showContent = !say && (!link || revision > 0)
  const opening = !say && ((probing && revision === 0) || (item.kind === VIEWER_KIND.pdf ? !pdfReady : !pictureSrc || natural.w === 0))

  return (
    <div className={`@container relative h-full w-full overflow-hidden ${bg}`} data-viewer={item.kind}>
      <div
        ref={setContainer}
        tabIndex={0}
        role="region"
        aria-label={label ?? item.name}
        className="viewer-scroll absolute inset-0 overflow-auto overscroll-contain outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-focus-ring data-[dragging]:cursor-grabbing"
        style={{ touchAction: 'pan-x pan-y' }}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={onPointerEnd}
        onPointerCancel={onPointerEnd}
        onMouseDown={onMouseDown}
        onDoubleClick={onDoubleClick}
        onKeyDown={onKeyDown}
      >
        <div
          className="flex box-border"
          style={{
            width: 'max-content', minWidth: '100%', minHeight: '100%',
            paddingLeft: pads?.l ?? VIEW_PAD, paddingRight: pads?.r ?? VIEW_PAD,
            paddingTop: Math.max(pads?.t ?? 0, topSpace), paddingBottom: Math.max(pads?.b ?? 0, bottomSpace),
          }}
        >
          <div
            ref={setContent}
            className={`relative shrink-0 ${pads ? '' : item.kind === VIEWER_KIND.pdf ? 'mx-auto' : 'm-auto'}`}
            style={{ width: size.w * zoom, height: size.h * zoom }}
          >
            {showContent && item.kind === VIEWER_KIND.picture && pictureSrc && (
              <PictureContent src={pictureSrc} name={item.name} natural={natural} turns={turns} zoom={zoom}
                onNatural={(n) => { setNatural(n); onPictureSize?.(n) }} onFail={pictureFailed} />
            )}
            {showContent && item.kind === VIEWER_KIND.pdf && reading && (
              // A chunk that does not load (a page older than the install) or a
              // page that throws is contained here and said in the viewer's
              // sentence, in view at any zoom, never a blank page.
              <ErrorBoundary variant="inline" label="The PDF viewer" onError={pdfCrashed}><Suspense fallback={null}>
                <PdfContent
                  link={reading.link}
                  file={reading.file}
                  name={item.name}
                  revision={revision}
                  zoom={zoom}
                  visible={visible}
                  gesturing={gesturing}
                  turns={turns}
                  findOpen={findOpen}
                  onCloseFind={() => setFindOpen(false)}
                  findSlot={findSlot}
                  prompt={dialogs.prompt}
                  onLayout={setLayout}
                  onReady={() => setPdfReady(true)}
                  onBytes={printable ? onBytes : undefined}
                  onProblem={onProblem}
                  scrollToPage={scrollToPage}
                />
              </Suspense></ErrorBoundary>
            )}
          </div>
        </div>
      </div>

      <div ref={setFindSlot} className="pointer-events-none absolute inset-x-0 top-2 flex justify-center px-2" />

      {opening && (
        <div className={`pointer-events-none absolute inset-0 flex items-center justify-center text-sm ${onStage ? STAGE_TEXT_MUTED : 'text-tertiary'}`}>
          {SAY.opening}
        </div>
      )}

      {say && (
        <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 px-6 text-center">
          <p className={`text-sm ${sentenceText}`} role="alert">{SAY[say]}</p>
          <div className="flex gap-2">
            {(say === 'unread' || say === 'needsPassword') && (
              <Button size="sm" onClick={again}>
                {say === 'needsPassword' ? 'Enter the password' : 'Try again'}
              </Button>
            )}
            {onDownload && say !== 'gone' && say !== 'denied' && (
              <Button size="sm" onClick={onDownload}>Download</Button>
            )}
          </div>
        </div>
      )}

      {showContent && !opening && (
        <div className="pointer-events-none absolute inset-x-0 bottom-0 flex justify-center px-2"
          style={{ paddingBottom: 'max(0.75rem, env(safe-area-inset-bottom))' }}>
          <ViewerToolbar
            zoom={zoom}
            canZoomOut={zoom > bounds.min + 1e-6}
            canZoomIn={zoom < bounds.max - 1e-6}
            onZoomOut={zoomOut}
            onZoomIn={zoomIn}
            nextFit={mode === 'width' ? 'page' : mode === 'page' ? 'width' : item.kind === VIEWER_KIND.pdf ? 'width' : 'page'}
            onFit={fitTo}
            onTurn={() => setTurns((t) => (t + 1) % 4)}
            pages={item.kind === VIEWER_KIND.pdf && layout ? {
              current: currentPage,
              count: layout.count,
              onGo: (n) => { if (n >= 1 && n <= layout.count) scrollToPage(layout.box(n - 1)) },
            } : undefined}
            findOpen={findOpen}
            onFind={item.kind === VIEWER_KIND.pdf ? () => setFindOpen((o) => !o) : undefined}
            onPrint={printable && bytes ? () => void print() : undefined}
          />
        </div>
      )}
    </div>
  )
}
