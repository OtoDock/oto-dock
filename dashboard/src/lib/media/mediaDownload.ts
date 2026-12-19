/**
 * A document of an app's own media, saved by the host. An app's page runs in
 * a scripts-only sandbox and cannot save a file itself, so it hands the host
 * the address its own server got (`media.link`). The host saves only that: an
 * address of this app's own media route on the install's own address, with
 * its version and its secret and nothing else, which it rebuilds itself, under
 * the name the server's answer gives. Both hosts ask this one function: the
 * dashboard's (`AppFrame.tsx`) and a link's (`sharehost/main.ts`), whose
 * bundle takes no import of the dashboard.
 */

/** Where the frame runs: the dashboard, for one app, or a link's own page. */
export type DownloadPlace =
  | { kind: 'app'; origin: string; appId: string }
  | { kind: 'link'; origin: string; base: string }

const VERSION_RE = /^[0-9a-f]{1,32}$/
const SECRET_RE = /^[A-Za-z0-9_-]{20,128}$/
const ADDRESS_MAX = 2048

function routeOf(place: DownloadPlace): string {
  if (place.kind === 'app') return `/v1/apps/${encodeURIComponent(place.appId)}/client/media`
  return `${place.base.replace(/\/+$/, '')}/app-media`
}

/** The address to save, rebuilt by the host, or null when `raw` is not a
 *  document address of this app's own media. `held`: the secrets of the
 *  workspace addresses the host handed the frame, which are never saved. */
export function mediaDownloadAddress(raw: unknown, place: DownloadPlace, held: ReadonlySet<string> = new Set()): string | null {
  if (typeof raw !== 'string' || !raw || raw.length > ADDRESS_MAX) return null
  let url: URL
  try {
    url = new URL(raw, place.origin)
  } catch {
    return null
  }
  if (url.origin !== place.origin || url.username || url.password || url.hash) return null
  const route = routeOf(place)
  if (url.pathname !== route) return null
  const keys = [...url.searchParams.keys()]
  if (keys.length !== 2 || !keys.includes('v') || !keys.includes('t')) return null
  const v = url.searchParams.get('v') ?? ''
  const t = url.searchParams.get('t') ?? ''
  if (!VERSION_RE.test(v) || !SECRET_RE.test(t) || held.has(t)) return null
  return `${place.origin}${route}?v=${v}&t=${t}`
}
