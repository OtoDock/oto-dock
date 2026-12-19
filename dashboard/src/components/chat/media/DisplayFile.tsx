import { useCallback, useEffect, useId, useRef, useState, type MouseEvent } from 'react'
import { safeHref } from '../../../lib/safeUrl'
import { fileDragRef, writeFileDrag } from '../../../lib/chat/fileDrag'
import { clickDownload } from '../../../lib/http/download'
import { holdBack } from '../../../lib/ui/backLayer'
import FilePreviewPortal from '../../workspace/FilePreviewPortal'
import Viewer from '../../viewer/Viewer'
import { VIEWER_KIND, viewerKind } from '../../viewer/viewerSource'
import { checkedDownload, withName } from './documentDownloads'
import { STAGE_FRAME } from './stage'

interface Props {
  filename: string
  downloadUrl: string
  description?: string
}

const CARD = 'block my-2 p-3 rounded-card border border-subtle bg-surface-muted/50 hover:bg-surface-muted transition-colors'

export default function DisplayFile({ filename, downloadUrl, description }: Props) {
  // The filename rides as a query param (`fn`): the Android app's download
  // listener names the saved file from it.
  const url = withName(downloadUrl, filename)
  // A media download drags to another chat's message box (lib/chat/fileDrag).
  const ref = fileDragRef(downloadUrl, filename)
  const href = safeHref(url)
  // A media download asks its link first and says on the card, under its
  // name, why it did not start, until a later tap starts it. Any other link
  // (a share's copy) and a click with a key held stay the browser's own.
  const [failure, setFailure] = useState('')
  const asking = useRef(false)
  const plain = (e: MouseEvent) => e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey
  const onClick = (e: MouseEvent<HTMLAnchorElement>) => {
    if (!href || !ref || !plain(e)) return
    e.preventDefault()
    if (asking.current) return
    asking.current = true
    void checkedDownload(href, filename).then(setFailure).finally(() => { asking.current = false })
  }
  // A file the viewer shows opens in it, on the card's own link: the same
  // link, behind the same check, as its Download.
  const kind = ref && href ? viewerKind(filename) : null
  const [open, setOpen] = useState(false)
  const about = useId()
  const close = useCallback(() => setOpen(false), [])
  // Back closes it, the browser's and the apps', and leaves the chat.
  useEffect(() => (open ? holdBack(close) : undefined), [open, close])

  const drag = ref ? { draggable: true, onDragStart: (e: React.DragEvent) => writeFileDrag(e.dataTransfer, ref, url) } : {}
  const title = ref ? 'Drag it to another chat to attach it there.' : undefined
  const line = failure && <p role="alert" className="mt-1 text-xs text-status-warning-fg">{failure}</p>
  if (!kind) {
    return (
      <a href={href} download={filename} onClick={onClick} data-file-card="" {...drag} title={title} className={CARD}>
        <div className="flex items-center gap-2">
          <span className="text-secondary">&#128196;</span>
          <span className="text-sm font-medium text-primary">{filename}</span>
          <span className="text-xs text-tertiary">&#8595; Download</span>
        </div>
        {description && <p className="text-xs text-secondary mt-1">{description}</p>}
        {line}
      </a>
    )
  }
  return (
    <div data-file-card="" {...drag} title={title} className={CARD}>
      <div className="flex items-start gap-2">
        <a href={href} download={filename} aria-label={`Open ${filename}`} aria-describedby={description ? about : undefined}
          onClick={(e) => { if (plain(e)) { e.preventDefault(); setOpen(true) } }}
          className="min-w-0 flex-1 rounded-control outline-none focus-visible:ring-2 focus-visible:ring-focus-ring">
          <span className="flex items-center gap-2">
            <span className="text-secondary">&#128196;</span>
            <span className="min-w-0 break-words text-sm font-medium text-primary">{filename}</span>
            <span className="shrink-0 text-xs text-tertiary">Open</span>
          </span>
          {description && <span id={about} className="mt-1 block text-xs text-secondary">{description}</span>}
        </a>
        <a href={href} download={filename} onClick={onClick} aria-label={`Download ${filename}`}
          className="-m-2 shrink-0 rounded-control p-3 text-xs text-tertiary hover:text-primary">
          &#8595; Download
        </a>
      </div>
      {line}
      {open && (
        <FilePreviewPortal filename={filename} onClose={close} downloadUrl={url}
          bodyBg={kind === VIEWER_KIND.picture ? STAGE_FRAME : 'bg-surface-sunken'}>
          <Viewer item={{ name: filename, kind, link: downloadUrl }} label={filename}
            onDownload={() => clickDownload(url, filename)} />
        </FilePreviewPortal>
      )}
    </div>
  )
}
