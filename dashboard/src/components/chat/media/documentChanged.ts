import { useCallback, useEffect, useLayoutEffect, useState, type MutableRefObject } from 'react'
import { holdReload } from '../../../lib/buildId'
import { fmtLimit } from '../../common/transferFormat'
import { onRefusedSave } from '../../../lib/fileUpdates'

/** Why the file under the person's edits is not their version: a save the
 * server refused (`changed`, `computer`, `unknown`: the version the document
 * was opened from is not known, `no_room`), or a change that came while the
 * document had unsaved edits (`changed`, nothing refused yet). */
export type ChangedWhy = 'changed' | 'computer' | 'unknown' | 'no_room'

export interface ChangedBarState {
  why: ChangedWhy
  /** A save was refused. */
  refused: boolean
  /** The Recover bin holds the refused version. */
  kept: boolean
}

export const BAR_SAYS: Record<ChangedWhy, string> = {
  computer: 'This file was changed on the computer after you opened it, so it was not saved.',
  changed: 'This file was changed after you opened it, so your changes are not saved.',
  unknown: 'This file was not saved, because OtoDock could not tell which version you opened.',
  no_room: 'The Recover bin has no room for the other version, so yours was not saved.',
}
export const BAR_OVERWRITE = 'To keep your version, choose Overwrite in the editor. The other version goes to the Recover bin.'
/** Before any save was refused the editor shows no dialog yet. */
export const BAR_SAVE_OVERWRITE = 'To keep your version, save it and choose Overwrite in the editor. The other version goes to the Recover bin.'
export const BAR_KEPT = 'Your version is kept in the Recover bin.'
export const BAR_NOT_KEPT = 'Your version is not kept in the Recover bin. Copy what you need before you open the new version.'
export const BAR_OPEN_NEW = 'Open the new version'
export const RENEW_REFUSED = 'You can no longer save changes to this document here.'
/** A document larger than one save may carry opens to read only: the mint's
 *  `read_only_over` is the server's bound in bytes. */
export const overOneSave = (bytes: number): string =>
  `This document is larger than ${fmtLimit(bytes)}. You can read it, but not edit it.`
/** The bound a mint or a renewal names when the document opens to read only
 *  for its size, null otherwise. */
export const readOnlyOver = (j: unknown): number | null => {
  const v = (j as { read_only_over?: unknown } | null)?.read_only_over
  return typeof v === 'number' && v > 0 ? v : null
}

/** A save that landed after a refusal (the editor's Overwrite): the bar goes. */
export const SAVED = 'saved'

/** A refusal's `why` as the bar reads it: anything else is a change. */
export const changedWhy = (why: string): ChangedWhy =>
  why === 'computer' || why === 'unknown' || why === 'no_room' ? why : 'changed'

/** The document an editor's page address opens: the last part of its
 * WOPISrc, the id every save of that document names. */
export const wopiIdOf = (url: string | null | undefined): string => {
  if (!url) return ''
  try {
    const src = new URL(url, window.location.href).searchParams.get('WOPISrc') ?? ''
    return src.split('/').pop() ?? ''
  } catch {
    return ''
  }
}

interface Args {
  /** The load on show: a refusal belongs to the load it came for. */
  loadKey: number
  /** The page address of the document on show ('' while none is): the bar
   * is that document's, never another document of the same file. */
  url: string | null | undefined
  /** A change came under unsaved edits (`useCollaboraLiveReload`). */
  reloadAvailable: boolean
  clearReload: () => void
  /** True while the bar shows: the live reload reads it, so the editor
   * reloads only by the person's "Open the new version". */
  holdRef: MutableRefObject<boolean>
}

/**
 * The bar of a document whose file is not the person's version, for every
 * pane that shows an editor: a refused save of the document on show
 * (`document_refused`, why and whether the bin holds that version), a change
 * under unsaved edits, a landed save that takes it away, the page's leave
 * prompt while it shows (Collabora reports a document unmodified after a
 * refused save) and the update's reload held while it shows, and a refused
 * renewal of the editor's pass.
 */
export function useDocumentChanged({ loadKey, url, reloadAvailable, clearReload, holdRef }: Args) {
  const wopiId = wopiIdOf(url)
  const [refusal, setRefusal] = useState<{ load: number; why: ChangedWhy; kept: boolean } | null>(null)
  useEffect(() => onRefusedSave((r) => {
    if (!wopiId || r.wopi_id !== wopiId) return
    if (r.why === SAVED) {
      setRefusal(null)
      clearReload()
    } else setRefusal({ load: loadKey, why: changedWhy(r.why), kept: r.kept === true })
  }), [wopiId, loadKey, clearReload])
  const refused = refusal?.load === loadKey ? refusal : null
  const bar: ChangedBarState | null = refused ? { why: refused.why, refused: true, kept: refused.kept }
    : reloadAvailable ? { why: 'changed', refused: false, kept: false } : null

  const shown = !!bar
  useLayoutEffect(() => { holdRef.current = shown })
  useEffect(() => {
    if (!shown) return
    const onBeforeUnload = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = '' }
    window.addEventListener('beforeunload', onBeforeUnload)
    const release = holdReload()
    return () => {
      window.removeEventListener('beforeunload', onBeforeUnload)
      release()
    }
  }, [shown])

  const [renewRefused, setRenewRefused] = useState<number | null>(null)
  const onRenewRefused = useCallback(() => setRenewRefused(loadKey), [loadKey])
  const dismissRenewRefused = useCallback(() => setRenewRefused(null), [])
  return { bar, renewRefused: renewRefused === loadKey, onRenewRefused, dismissRenewRefused }
}
