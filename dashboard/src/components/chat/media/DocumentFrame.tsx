import { forwardRef, useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from 'react'
import { useAuth } from '../../../contexts/AuthContext'
import { postSaveAndWait, RENEW_RETRY_MS, renewPass, useCollaboraIdle, type Renewal } from '../../../hooks/useCollaboraIdle'
import { useCollaboraLiveReload } from '../../../hooks/useCollaboraLiveReload'
import { emitFileUpdate } from '../../../lib/fileUpdates'
import { apiJson } from '../../../lib/http/apiJson'
import { clickDownload } from '../../../lib/http/download'
import { isEditable } from '../../../lib/ui/editable'
import type { PushedDocument } from '../../../store/documentPaneStore'
import Viewer from '../../viewer/Viewer'
import { SAY, viewerKind, type ViewerItem } from '../../viewer/viewerSource'
import CollaboraFrame, { type CollaboraFrameData } from './CollaboraFrame'
import DocumentChangedBar, { DocumentNote } from './DocumentChangedBar'
import { overOneSave, readOnlyOver, RENEW_REFUSED, useDocumentChanged } from './documentChanged'
import { withName } from './documentDownloads'

/** How long a leave waits for Collabora to answer the save it asked for. */
export const LEAVE_SAVE_TIMEOUT_MS = 5000

/** How long a send waits for that answer: a message goes out even when the
 * editor is slow to confirm. */
export const SEND_SAVE_TIMEOUT_MS = 1500

/** A push reaches the frame twice (its own frame and the file_updated the
 * write sends). In a terminal chat the push comes first: a file update this
 * soon after the push's own load is the same news and does not reload. */
export const RELOAD_DEDUPE_MS = 1000

/** How long after a load starts a focus taken by the editor is handed back
 * (the cap; Collabora's "document loaded" ends it earlier). */
const FOCUS_GUARD_MS = 8000
/** Collabora focuses its editing surface once more about half a second
 * after it reports the document loaded. */
export const FOCUS_AFTER_LOAD_MS = 1500

export interface DocumentFrameHandle {
  /** Leave a live document: a clean one at once; one with unsaved edits
   * after Collabora confirms its save. False keeps it on show. */
  leave: () => Promise<boolean>
  /** Save a live document's unsaved edits and stay on it: true once
   * Collabora confirms the save (or when there is nothing to save), false
   * when it does not confirm in time (`timeoutMs`, the leave's wait by
   * default) or the file changed under the edits. */
  save: (timeoutMs?: number) => Promise<boolean>
  refresh: () => void
}

interface Props {
  chatId: string
  fileId: string
  filename: string
  /** null: the live file; a snapshot id: that version, read-only. */
  snapshotId: string | null
  /** The pane is on show: a reload that arrives while hidden waits. */
  shown: boolean
  /** The file's newest live push, in memory (with its token). */
  pushed?: PushedDocument
  /** The live file's own link (the push's or the listing's), which the
   * viewer reads a PDF or a picture through, as the pane's Download does. */
  downloadUrl?: string
  onDirtyChange?: (dirty: boolean) => void
  /** The live file is gone (its mint answered 404). */
  onLiveGone?: () => void
  /** The version's copy is gone (its mint answered 404). */
  onVersionGone?: () => void
  /** What the live load's token allows: the mint's `permissions`, or the
   * pushed token's own claim; null while unknown. */
  onPermissions?: (permissions: 'edit' | 'view' | null) => void
  className?: string
}

type Status = 'loading' | 'ready' | 'failed' | 'gone'
/** What stops the viewer's load: the pane says it, with Retry where one helps. */
type ViewProblem = 'failed' | 'gone' | 'tooLarge'

/** The claims of a WOPI token (a JWT), read for the pane's own choices:
 * the WOPI host and the editor relay enforce them. */
const tokenClaims = (token: string | null | undefined): { permissions?: unknown; user_sub?: unknown } | null => {
  try {
    const part = (token ?? '').split('.')[1] ?? ''
    const claims: unknown = JSON.parse(atob(part.replace(/-/g, '+').replace(/_/g, '/')))
    return claims && typeof claims === 'object' ? claims : null
  } catch {
    return null
  }
}

const permissionsOf = (j: { permissions?: unknown } | null): 'edit' | 'view' | null =>
  j?.permissions === 'edit' || j?.permissions === 'view' ? j.permissions : null

const frameFrom = (j: { wopi_url?: string; access_token?: string; access_token_ttl?: number } | null): CollaboraFrameData | null =>
  j?.wopi_url ? { url: j.wopi_url, token: j.access_token, ttl: j.access_token_ttl } : null

/** The document a host page URL opens (its WOPISrc). */
const wopiSrcOf = (url: string | null | undefined): string => {
  if (!url) return ''
  try { return new URL(url, window.location.href).searchParams.get('WOPISrc') ?? '' } catch { return '' }
}

const originOf = (url: string | null | undefined): string => {
  if (!url) return ''
  try { return new URL(url, window.location.href).origin } catch { return '' }
}

const parseMessage = (data: unknown): { MessageId?: string; Values?: Record<string, unknown> } | null => {
  try {
    const d = typeof data === 'string' ? JSON.parse(data) : data
    return d && typeof d === 'object' ? d as { MessageId?: string; Values?: Record<string, unknown> } : null
  } catch {
    return null
  }
}

/** The editor of the document pane: the live file (`preview-wopi-url`) or a
 * version (`snapshot-wopi-url`, view only). Tokens are minted per load and
 * kept in this component's state only; `CollaboraFrame` posts them. */
const DocumentFrame = forwardRef<DocumentFrameHandle, Props>(function DocumentFrame({
  chatId, fileId, filename, snapshotId, shown, pushed, downloadUrl, onDirtyChange, onLiveGone, onVersionGone,
  onPermissions, className,
}, ref) {
  const { authConfig, user } = useAuth()
  const viewer = user?.sub ?? ''
  const live = !snapshotId
  // A PDF or a picture opens in the platform's viewer, an Office file in the editor.
  const viewKind = viewerKind(filename)
  const [loadKey, setLoadKey] = useState(0)
  const [frame, setFrame] = useState<CollaboraFrameData | null>(null)
  // The editor frame's key moves with the frame a load decided, never
  // ahead of it: a key alone would post the previous load's URL once more.
  const [frameKey, setFrameKey] = useState(0)
  const [status, setStatus] = useState<Status>('loading')
  const [loaded, setLoaded] = useState(false)
  const [note, setNote] = useState('')
  const hostRef = useRef<HTMLDivElement | null>(null)
  const shownRef = useRef(shown)
  shownRef.current = shown
  const pendingReload = useRef(false)
  const pushedRef = useRef(pushed)
  pushedRef.current = pushed
  const onPermissionsRef = useRef(onPermissions)
  onPermissionsRef.current = onPermissions

  const reload = useCallback(() => {
    if (!shownRef.current) {
      pendingReload.current = true
      return
    }
    setLoadKey((k) => k + 1)
  }, [])

  // What the next load opens. The first load and a push's reload take the
  // pushed frame while it is fresh (its token, its push's document) when
  // its token names the signed-in person. A reload for any other change
  // mints: the file's newest document, which in a headless turn is a push
  // whose frame arrives only at the turn's flush. The person's Refresh and
  // Reload always load.
  const lastGeneration = useRef(pushed?.generation ?? 0)
  const nextFromPush = useRef(true)
  const pushNews = useRef(false)
  const forceReload = useRef(false)
  const lastLoad = useRef({ at: 0, generation: -1, fromPush: false })
  const loadedSrc = useRef('')
  const reloadOnChange = useCallback(() => {
    const fromPush = pushNews.current
    pushNews.current = false
    const last = lastLoad.current
    const sameNews = !fromPush && last.fromPush && last.generation === lastGeneration.current
      && Date.now() - last.at < RELOAD_DEDUPE_MS
    if (sameNews && !forceReload.current) return
    forceReload.current = false
    nextFromPush.current = fromPush
    reload()
  }, [reload])

  useEffect(() => {
    if (shown && pendingReload.current) {
      pendingReload.current = false
      setLoadKey((k) => k + 1)
    }
  }, [shown])

  // A file_updated disk change reloads a clean live document and offers
  // Reload on unsaved edits; a version never reloads (its copy is fixed).
  // While the bar shows, nothing reloads it but the person.
  const barShownRef = useRef(false)
  const { iframeRef, reloadAvailable, doReload, clearReload, modifiedRef } = useCollaboraLiveReload({
    fileId: live ? fileId : undefined,
    reload: reloadOnChange,
    holdRef: barShownRef,
  })
  const reloadNow = useCallback(() => {
    forceReload.current = true
    doReload()
  }, [doReload])
  // A save the server refused for this load's document, or a change under
  // unsaved edits: the bar (``useDocumentChanged``), with the page's leave
  // prompt while it shows.
  const { bar, renewRefused, onRenewRefused, dismissRenewRefused } = useDocumentChanged({
    loadKey, url: live ? frame?.url : '', reloadAvailable, clearReload, holdRef: barShownRef,
  })
  // "Open the new version": the next load mints a new document of the file
  // as it is now (``fresh``), not the one that holds the person's edits.
  const freshNext = useRef(false)

  // A new push of the file on show is the same news as a disk change, but
  // a document a file update already opened (the write's file_updated came
  // first) is not loaded again.
  useEffect(() => {
    const generation = pushed?.generation ?? 0
    if (generation <= lastGeneration.current) return
    lastGeneration.current = generation
    if (!live) return
    const src = wopiSrcOf(pushed?.wopiUrl)
    if (src && src === loadedSrc.current) return
    pushNews.current = true
    emitFileUpdate({ agent_slug: '', rel_path: '', file_id: fileId, source: 'disk' })
  }, [pushed?.generation, pushed?.wopiUrl, live, fileId])

  // Each load decides its own source: the push's frame when the load is the
  // push's and its pass names the signed-in person (the editor relay admits
  // only a pass minted for its own person: a push that reached this pane with
  // another's, or with none, mints), else a fresh mint. A pushed pass is
  // never posted as it came: it names no sign-in and lasts minutes, so it is
  // first traded at the renewal route for a pass of this sign-in, whatever
  // its age, which needs no preview row (a push the turn has not stored yet
  // opens too). The same trade serves the fallback after a failed mint, and a
  // refused trade falls back to the mint, which gives what the person may do
  // now. A trade that got no answer is asked again while the pane loads.
  // Never persisted.
  useEffect(() => {
    // A PDF or a picture is the viewer's: no editor, no token.
    if (viewKind) return
    let alive = true
    const fromPush = nextFromPush.current
    nextFromPush.current = false
    const fresh = freshNext.current
    freshNext.current = false
    lastLoad.current = { at: Date.now(), generation: lastGeneration.current, fromPush }
    loadedSrc.current = ''  // until this load decides its frame
    setStatus('loading')
    setLoaded(false)
    setFrame(null)
    const p = pushedRef.current
    const pushedFrame: CollaboraFrameData | null = live && p?.accessToken && p.wopiUrl
      && !!viewer && tokenClaims(p.accessToken)?.user_sub === viewer
      ? { url: p.wopiUrl, token: p.accessToken, ttl: p.accessTokenTtl } : null
    const allows = (perm: 'edit' | 'view' | null) => { if (live) onPermissionsRef.current?.(perm) }
    const retry: number[] = []
    // ``minted``: the chat's own open came first and failed.
    const takePushed = async (minted: boolean) => {
      let answer: Renewal = await renewPass(pushedFrame!.token!)
      while (alive && answer === null) {
        await new Promise<void>((r) => { retry.push(window.setTimeout(r, RENEW_RETRY_MS)) })
        if (alive) answer = await renewPass(pushedFrame!.token!)
      }
      if (!alive) return
      if (answer === 'refused' || answer === null) {
        // The pushed pass held more than the person may do now: the chat's
        // own open gives what they may (a reader's view).
        if (!minted) mint(true)
        else {
          setNote(RENEW_REFUSED)
          setStatus('failed')
        }
        return
      }
      loadedSrc.current = wopiSrcOf(pushedFrame!.url)
      setFrame({ url: pushedFrame!.url, token: answer.token, ttl: answer.ttl })
      setFrameKey(loadKey)
      setStatus('ready')
      allows(answer.permissions)
      if (answer.readOnlyOver) setNote(overOneSave(answer.readOnlyOver))
    }
    // ``traded``: the pushed pass was refused already, so a failed open
    // does not ask for it again.
    const mint = (traded: boolean) => {
      const url = live
        ? `/v1/documents/preview-wopi-url?chat_id=${encodeURIComponent(chatId)}&file_id=${encodeURIComponent(fileId)}${fresh ? '&fresh=1' : ''}`
        : `/v1/documents/snapshot-wopi-url?chat_id=${encodeURIComponent(chatId)}&snapshot_id=${encodeURIComponent(snapshotId!)}`
      fetch(url, { credentials: 'include' })
        .then(async (r) => {
          if (!alive) return
          if (r.ok) {
            const j = await r.json()
            const f = frameFrom(j)
            if (f) {
              loadedSrc.current = wopiSrcOf(f.url)
              setFrame(f)
              setFrameKey(loadKey)
              setStatus('ready')
              allows(permissionsOf(j))
              const over = readOnlyOver(j)
              if (over) setNote(overOneSave(over))
              return
            }
          }
          if (pushedFrame && !traded) { void takePushed(true); return }
          if (r.status === 404) {
            setStatus('gone')
            if (live) onLiveGone?.()
            else onVersionGone?.()
            return
          }
          if (traded && r.status === 403) setNote(RENEW_REFUSED)
          setStatus('failed')
        })
        .catch(() => {
          if (!alive) return
          if (pushedFrame && !traded) void takePushed(true)
          else setStatus('failed')
        })
    }
    allows(null)
    if (fromPush && pushedFrame && !fresh) void takePushed(false)
    else mint(false)
    return () => { alive = false; retry.forEach(clearTimeout) }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loadKey, chatId, fileId, snapshotId])

  // The viewer's file: the live file through its own link, a version through
  // the link the pane's "Download this version" prepares, read whole (a
  // later download may remove that copy).
  const onVersionGoneRef = useRef(onVersionGone)
  useLayoutEffect(() => { onVersionGoneRef.current = onVersionGone })
  const viewKey = `${fileId}|${snapshotId ?? ''}|${live ? downloadUrl ?? '' : ''}|${loadKey}`
  const [versionItem, setVersionItem] = useState<{ key: string; item: ViewerItem } | null>(null)
  // What stopped the load on show: the next one (a push, Retry, Refresh)
  // starts with none.
  const [viewProblem, setViewProblem] = useState<{ key: string; problem: ViewProblem } | null>(null)
  const stopped = viewProblem?.key === viewKey ? viewProblem.problem : null
  useEffect(() => {
    if (!viewKind || live || !snapshotId) return
    // A version the pane leaves is withdrawn: the one on show waits for no
    // copy of it.
    const leave = new AbortController()
    apiJson<{ download_url: string }>('/v1/documents/download', {
      method: 'POST',
      signal: leave.signal,
      json: { chat_id: chatId, file_id: fileId, snapshot_id: snapshotId, format: '' },
    }).then((a) => {
      if (!leave.signal.aborted) setVersionItem({ key: viewKey, item: { name: filename, kind: viewKind, link: a.download_url, whole: true } })
    }).catch((e: unknown) => {
      if (leave.signal.aborted) return
      const status = (e as { status?: number } | null)?.status
      setViewProblem({ key: viewKey, problem: status === 404 ? 'gone' : status === 413 ? 'tooLarge' : 'failed' })
      if (status === 404) onVersionGoneRef.current?.()
    })
    return () => leave.abort()
  }, [viewKind, live, snapshotId, chatId, fileId, filename, viewKey])
  const viewerItem: ViewerItem | null = !viewKind ? null
    : live ? (downloadUrl ? { name: filename, kind: viewKind, link: downloadUrl } : null)
    : versionItem?.key === viewKey ? versionItem.item : null
  useEffect(() => {
    if (viewKind && live) onPermissionsRef.current?.('view')
  }, [viewKind, live, fileId])

  // Collabora's status stream: the dirty flag (for the pane and the page's
  // leave prompt), the end of loading (the focus guard).
  const loadingDone = useRef<() => void>(() => {})
  useEffect(() => {
    const onMsg = (e: MessageEvent) => {
      if (e.source !== iframeRef.current?.contentWindow) return
      const d = parseMessage(e.data)
      if (d?.MessageId === 'Doc_ModifiedStatus') onDirtyChange?.(!!d.Values?.Modified)
      else if (d?.MessageId === 'App_LoadingStatus' && d.Values?.Status === 'Document_Loaded') loadingDone.current()
    }
    window.addEventListener('message', onMsg)
    return () => window.removeEventListener('message', onMsg)
  }, [iframeRef, onDirtyChange])

  // A document that boots while the person types elsewhere must not take
  // the keyboard: Collabora focuses its editing surface when it loads. From
  // each load until the document reports loaded (or the cap), a focus on the
  // frame is handed back to the field that held it, unless the person
  // pointed at the pane meanwhile.
  useEffect(() => {
    const host = hostRef.current
    if (!host || !frame) return
    const held = document.activeElement
    if (!isEditable(held) || host.closest('[data-document-pane]')?.contains(held)) return
    let armed = true
    // A touch inside the editor never reaches this page, so on a touch
    // screen the guard cannot learn the person tapped the document: it
    // hands the focus back once, then lets the editor keep it.
    const coarse = window.matchMedia?.('(pointer: coarse)').matches ?? false
    const pane = host.closest('[data-document-pane]') ?? host
    const disarm = () => { armed = false }
    // A pane sliding in under a resting pointer sends boundary events with
    // no movement: only a real move or a press counts as the person's.
    const onMove = (e: PointerEvent) => { if (e.movementX || e.movementY) armed = false }
    const reclaim = () => {
      const a = document.activeElement
      if (armed && held.isConnected && a instanceof HTMLIFrameElement && host.contains(a)) {
        held.focus()
        if (coarse) armed = false
      }
    }
    // A frame that focuses itself from inside fires no focusin on the frame
    // element in Chrome: the page's window blurs instead.
    const onBlur = () => { setTimeout(reclaim, 0) }
    const cap = setTimeout(disarm, FOCUS_GUARD_MS)
    loadingDone.current = () => { setTimeout(disarm, FOCUS_AFTER_LOAD_MS) }
    host.addEventListener('focusin', reclaim)
    window.addEventListener('blur', onBlur)
    pane.addEventListener('pointerdown', disarm, { capture: true })
    pane.addEventListener('pointermove', onMove as EventListener)
    // A pointer moving straight into the editor reaches the page only as
    // the frame's pointerover.
    pane.addEventListener('pointerover', onMove as EventListener)
    return () => {
      armed = false
      clearTimeout(cap)
      loadingDone.current = () => {}
      host.removeEventListener('focusin', reclaim)
      window.removeEventListener('blur', onBlur)
      pane.removeEventListener('pointerdown', disarm, { capture: true })
      pane.removeEventListener('pointermove', onMove as EventListener)
      pane.removeEventListener('pointerover', onMove as EventListener)
    }
  }, [frame, loadKey])

  // Ask Collabora to save the unsaved edits and wait for its answer. True
  // when there is nothing to save.
  const requestSave = useCallback(async (timeoutMs = LEAVE_SAVE_TIMEOUT_MS): Promise<boolean> => {
    if (!modifiedRef.current) return true
    const win = iframeRef.current?.contentWindow
    if (!win) return true
    // Collabora answers once its own save is done (whatever the upload
    // answered); no answer in time keeps the document.
    const ok = await postSaveAndWait(win, timeoutMs)
    if (ok) {
      modifiedRef.current = false
      onDirtyChange?.(false)
    }
    return ok
  }, [iframeRef, modifiedRef, onDirtyChange])

  const leave = useCallback(async (): Promise<boolean> => {
    if (!live) return true
    // The file changed under these edits: a save is refused (WOPI 1010), and
    // Collabora confirms its in-editor save whatever the upload answers and
    // then reports the document unmodified, so the bar, not the dirty flag,
    // tells: only the person can resolve it (Overwrite in the editor, or the
    // bar's new version), and the bar says how.
    if (barShownRef.current) return false
    const ok = await requestSave()
    setNote(ok ? '' : 'Not saved yet: the editor has not confirmed the save. Try again in a moment.')
    return ok
  }, [live, requestSave])

  // A save that keeps the document on show (Minimize, an overlay, a send):
  // a file changed under the edits is the banner's to resolve.
  const save = useCallback(async (timeoutMs?: number): Promise<boolean> => {
    if (!live) return true
    if (barShownRef.current) return false
    return requestSave(timeoutMs)
  }, [live, requestSave])

  // The latest file: the same reset as the bar's new version.
  const refresh = useCallback(() => {
    pendingReload.current = false
    reloadNow()
  }, [reloadNow])
  const openNew = useCallback(() => {
    setNote('')
    freshNext.current = true
    refresh()
  }, [refresh])

  useImperativeHandle(ref, () => ({ leave, save, refresh }), [leave, save, refresh])

  // Collabora's idle end: a resume in place when it can, else a reload with
  // a fresh token. Not while the Reload banner is up (the file changed
  // under the edits: the person decides); unsaved edits are saved first
  // (bounded: a load of the same document joins it, edits included).
  const recoverIdle = useCallback(() => {
    if (live && barShownRef.current) return
    void (async () => {
      if (live && modifiedRef.current) await requestSave()
      reloadNow()
    })()
  }, [live, modifiedRef, requestSave, reloadNow])
  useCollaboraIdle({
    iframeRef, hostRef, loadKey, token: frame?.token, editorUrl: frame?.url, shown, recover: recoverIdle, onRenewRefused,
  })

  // A frame on another origin than the editor's can never load (the browser
  // and Collabora's frame-ancestors check refuse it): explain the fix.
  const editorOwnOrigin = originOf(authConfig?.collabora_origin)
  const expectedOrigin = editorOwnOrigin || window.location.origin
  const previewOrigin = frame ? originOf(frame.url) : ''
  const originMismatch = !!authConfig && !!previewOrigin && previewOrigin !== expectedOrigin

  const trouble = viewKind ? stopped : status === 'failed' || status === 'gone' ? status : null
  const problem = trouble && (
    <div className="absolute inset-0 z-10 flex flex-col items-center justify-center gap-2 bg-surface-muted/80 text-sm text-secondary">
      <span>
        {trouble === 'gone'
          ? (live ? SAY.gone : 'This version is no longer available.')
          : trouble === 'tooLarge' ? SAY.tooLarge : 'The document could not be opened.'}
      </span>
      {trouble === 'failed' && (
        <button onClick={refresh} className="px-2 py-1 rounded-control border border-subtle hover:bg-surface-hover text-xs">
          Retry
        </button>
      )}
    </div>
  )

  if (viewKind) {
    return (
      <div ref={hostRef} data-document-viewer="" className={`relative min-h-0 ${className ?? ''}`}>
        {problem || (viewerItem && (
          <Viewer
            item={viewerItem}
            reloadKey={loadKey}
            label={filename}
            onGone={() => {
              // A version's link is a short-lived copy: Retry makes another.
              setViewProblem({ key: viewKey, problem: live ? 'gone' : 'failed' })
              if (live) onLiveGone?.()
            }}
            onDownload={live && downloadUrl ? () => clickDownload(withName(downloadUrl, filename), filename) : undefined}
          />
        ))}
      </div>
    )
  }

  return (
    <div ref={hostRef} data-collabora-host="" className={`relative min-h-0 ${className ?? ''}`}>
      {(bar || note || renewRefused) && (
        <div className="absolute top-0 inset-x-0 z-20 flex flex-col">
          {bar && <DocumentChangedBar state={bar} onOpenNew={openNew} />}
          {note && <DocumentNote text={note} onDismiss={() => setNote('')} />}
          {renewRefused && <DocumentNote text={RENEW_REFUSED} onDismiss={dismissRenewRefused} />}
        </div>
      )}
      {originMismatch ? (
        <div className="h-full flex items-center justify-center p-6">
          <div className="max-w-md text-sm text-secondary space-y-2">
            <p className="font-medium text-primary">Document preview can't load from this address.</p>
            {editorOwnOrigin ? (
              <>
                <p>
                  The editor is configured for <code className="text-xs">{expectedOrigin}</code>, but
                  this preview names <code className="text-xs">{previewOrigin}</code>.
                </p>
                <p>Reload the page to open it at the current address.</p>
              </>
            ) : (
              <>
                <p>
                  The preview is configured for <code className="text-xs">{previewOrigin}</code>, but
                  you're browsing from <code className="text-xs">{window.location.origin}</code>.
                </p>
                <p>
                  An administrator should set <code className="text-xs">DASHBOARD_PUBLIC_URL={window.location.origin}</code> in
                  the install's <code className="text-xs">.env</code> or in <code className="text-xs">config.env</code>, and
                  run <code className="text-xs">docker compose up -d</code> to apply it.
                </p>
              </>
            )}
          </div>
        </div>
      ) : (
        <>
          {problem}
          {status !== 'failed' && status !== 'gone' && !loaded && (
            <div className="absolute inset-0 z-10 flex items-center justify-center bg-surface-muted/80">
              <div className="flex items-center gap-2 text-sm text-secondary">
                <div className="w-4 h-4 border-2 border-action/30 border-t-action rounded-full animate-spin" />
                Loading {filename || 'document'}…
              </div>
            </div>
          )}
          {frame && (
            <CollaboraFrame
              iframeRef={iframeRef}
              url={frame.url}
              accessToken={frame.token}
              accessTokenTtl={frame.ttl}
              frameKey={frameKey}
              className="w-full h-full border-0"
              onLoad={() => setLoaded(true)}
            />
          )}
        </>
      )}
    </div>
  )
})

export default DocumentFrame
