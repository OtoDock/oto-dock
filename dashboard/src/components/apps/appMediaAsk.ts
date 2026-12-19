/**
 * The host's own question before a page's copy into its app's media
 * (`media.put`), and a page's removal of one of its copies (`media.remove`),
 * which asks nothing. For a copy the page names a path; the host runs the
 * dry run itself, asks the person in the platform's own dialog with what
 * that dry run found, and only then calls, with the path as resolved and the
 * version its own dry run read. A frame never sends these on the road of
 * platform calls: AppFrame refuses them there.
 */
import { useQueryClient } from '@tanstack/react-query'

import { callPlatformMethod, fetchApp, useClearAppMedia, type PinnedApp } from '../../api/apps'
import { emitAppToast } from '../../lib/appToasts'
import { fmtSize } from '../common/transferFormat'
import { useDialogs, type Dialogs } from '../ui/dialogs'

export const MEDIA_PUT_METHODS: ReadonlySet<string> = new Set(['media.put', 'media.remove'])
/** Why the road of platform calls refuses each: the host has its own road. */
export const MEDIA_OWN_ROAD: Readonly<Record<string, string>> = {
  'media.put': 'the app asks for a copy through the platform’s own question',
  'media.remove': 'the app asks for a removal through its own call',
}

export interface MediaAnswer {
  ok: boolean
  result?: unknown
  reason?: string
  retry_after_ms?: number
}

/** A path as a person reads it: their workspace is where they start. */
export function shownPath(rel: string): string {
  return rel.replace(/^(users\/[^/]+\/)?workspace\//, '')
}

/** How often the host asks after a copy that still runs. */
export const COPY_WAIT_MS = 2000
// A copy that runs past this shows the platform's toast.
const COPY_TOAST_MS = 2000
// Network errors in a row the host lets pass before it answers "still copying".
const COPY_ERRORS_MAX = 3
export const STILL_COPYING = 'still copying'

export interface CopyOptions {
  /** The question closed: the host's guard of one question at a time lets go. */
  asked?: () => void
  /** False once the frame that asked is gone: the host asks no more and
   *  shows no notice for it. */
  alive?: () => boolean
  /** The wait between two asks (a test moves its own clock). */
  sleep?: (ms: number) => Promise<void>
}

const pause = (ms: number) => new Promise<void>((r) => { setTimeout(r, ms) })

/** Asks the copy's state until it is whole or ended: at once, then every
 *  two seconds. The answer of a copy that landed is never a failure. */
async function waitForCopy(appId: string, name: string, sleep: (ms: number) => Promise<void>,
  alive: () => boolean): Promise<MediaAnswer> {
  let errors = 0
  for (let first = true; ; first = false) {
    if (!first) await sleep(COPY_WAIT_MS)
    if (!alive()) return { ok: false, reason: 'cancelled' }
    let r: MediaAnswer
    try {
      r = await callPlatformMethod(appId, 'media.put', { name, wait: true })
    } catch {
      if (++errors >= COPY_ERRORS_MAX) return { ok: false, reason: STILL_COPYING }
      continue
    }
    if (!r.ok) {
      if (r.retry_after_ms !== undefined) continue
      return r
    }
    errors = 0
    const state = r.result as { state?: string; reason?: string; name?: string; kind?: string; size?: number; title?: string }
    if (state.state === 'whole') {
      return { ok: true, result: { name: state.name, kind: state.kind, size: state.size, title: state.title } }
    }
    if (state.state === 'failed') return { ok: false, reason: state.reason || 'The copy failed. Try again.' }
    if (state.state === 'gone') return { ok: false, reason: 'The copy was removed while it ran.' }
  }
}

export async function askCopy(appId: string, appTitle: string, path: unknown, dialogs: Dialogs,
  opts: CopyOptions = {}): Promise<MediaAnswer> {
  // `asked` once, on every road: when the question closes, or when no
  // question opens at all.
  let released = false
  const release = () => { if (!released) { released = true; opts.asked?.() } }
  try {
    if (typeof path !== 'string' || !path.trim()) return { ok: false, reason: 'path is required' }
    const dry = await callPlatformMethod(appId, 'media.put', { path, dry: true })
    if (!dry.ok) return dry
    const seen = dry.result as { path: string; size: number; version: string; kind?: string }
    const yes = await dialogs.confirm({
      title: `Copy ${shownPath(seen.path)} (${fmtSize(seen.size)}) into ${appTitle}?`,
      body: seen.kind === 'document'
        ? 'The app keeps its own copy. People outside OtoDock may download it if the app is shared with a link.'
        : 'The app keeps its own copy. People outside OtoDock may see it if the app is shared with a link.',
      confirmLabel: 'Copy',
      // The app's page asked, on any key a person pressed there: a key meant
      // for the app answers no.
      focusCancel: true,
    })
    release()
    if (!yes) return { ok: false, reason: 'cancelled' }
    const file = shownPath(seen.path).split('/').pop() || seen.path
    const alive = opts.alive ?? (() => true)
    const toast = setTimeout(() => {
      if (alive()) emitAppToast({ title: `Copying ${file} into ${appTitle}.`, body: 'This can take a minute.', severity: 'info' })
    }, COPY_TOAST_MS)
    try {
      const first = await callPlatformMethod(appId, 'media.put', { path: seen.path, version: seen.version })
      const copy = first.result as { name?: string; copying?: boolean } | undefined
      if (!first.ok || !copy?.copying || !copy.name) return first
      return await waitForCopy(appId, copy.name, opts.sleep ?? pause, alive)
    } finally {
      clearTimeout(toast)
    }
  } finally {
    release()
  }
}

/** A removal of one of the app's own copies, from a person's click in the
 *  app: no question of the platform. "Remove all media" keeps its own. */
export async function removeCopy(appId: string, name: unknown): Promise<MediaAnswer> {
  if (typeof name !== 'string' || !name) return { ok: false, reason: 'name is required' }
  return callPlatformMethod(appId, 'media.remove', { name })
}

/** What "Remove all media" takes away, in the platform's question. */
export function removeAllWords(app: PinnedApp): string {
  const ext = app.external
  if (ext?.media_damaged) return 'Its media cannot be read. All its files are removed from the app, and people with a link can no longer see them.'
  const n = ext?.media_count ?? 0
  const size = fmtSize(ext?.media_size ?? 0)
  return n === 1
    ? `1 file (${size}) is removed from the app. People with a link can no longer see it.`
    : `${n} files (${size}) are removed from the app. People with a link can no longer see them.`
}

/** "Remove all media", for a manager of the agent, an admin or a personal
 *  app's owner (`may_clear_media`): the platform asks first, naming what
 *  goes. The card's button and the menu's row call this one action. */
export function useRemoveAllMedia(app: PinnedApp): { shown: boolean; busy: boolean; ask: () => Promise<void> } {
  const dialogs = useDialogs()
  const qc = useQueryClient()
  const clear = useClearAppMedia(app.agent ?? '')
  const ask = async () => {
    // The question names what the app holds as it opens: the route removes
    // the whole folder, and a copy made since the card's last read goes too.
    let now: PinnedApp | null
    try {
      now = await qc.fetchQuery({ queryKey: ['app', app.id], queryFn: () => fetchApp(app.id), staleTime: 0 })
    } catch (err) {
      void dialogs.alert({ title: 'The media were not removed', body: (err as Error).message })
      return
    }
    if (!now) return
    const yes = await dialogs.confirm({
      title: `Remove all of ${app.title || app.slug}’s media?`,
      body: removeAllWords(now),
      tone: 'danger',
      confirmLabel: 'Remove all',
    })
    if (!yes) return
    clear.mutate(app.id, {
      onError: (err) => void dialogs.alert({ title: 'The media were not removed', body: (err as Error).message }),
    })
  }
  return { shown: app.external?.may_clear_media === true, busy: clear.isPending, ask }
}
