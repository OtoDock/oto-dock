import type { PinnedApp } from '../../api/apps'
import { DEPLOY_STATE } from '../../lib/status/appDeploy'

/** The words and the small rules of `AppFollowCard`, apart from the
 * component (the hosts and the tests read them). */

/** `release`: the release of this app the notice says waits for approval
 * here, so the notice goes once that release is decided. */
export interface FollowNoticeState { text: string; error: boolean; copy?: string; release?: number }

/** Whether the app shows the release the notice says waits here. */
export function noticeWaits(notice: FollowNoticeState, app: PinnedApp): boolean {
  return !!notice.release && app.deploy_state === DEPLOY_STATE.PENDING && app.pending_release === notice.release
}

export const FOLLOW_MODE = { UPDATE: 'update', MERGE: 'merge', ASKED: 'asked' } as const

/** The two menu rows the hosts ask about first. */
export const FOLLOW_CONFIRM = { SEND: 'send', STOP: 'stop' } as const
export type FollowConfirmKind = (typeof FOLLOW_CONFIRM)[keyof typeof FOLLOW_CONFIRM]

const DISMISSED_PREFIX = 'follow-dismissed:'

/** The release Not now was last pressed for, per app (0 = never). */
export function dismissedRelease(appId: string): number {
  try {
    return Number(window.localStorage.getItem(DISMISSED_PREFIX + appId) || 0)
  } catch {
    return 0
  }
}

export function dismiss(appId: string, release: number): void {
  try {
    window.localStorage.setItem(DISMISSED_PREFIX + appId, String(release))
  } catch {
    // A browser that refuses storage shows the card again next time.
  }
}

const DISMISSED_VERSION_PREFIX = 'follow-dismissed-version:'

/** The catalog's version Not now was last pressed for, per copy of a
 * catalog app (null = never): its offer has no release number. */
export function dismissedVersion(appId: string): string | null {
  try {
    return window.localStorage.getItem(DISMISSED_VERSION_PREFIX + appId)
  } catch {
    return null
  }
}

export function dismissVersion(appId: string, version: string): void {
  try {
    window.localStorage.setItem(DISMISSED_VERSION_PREFIX + appId, version)
  } catch {
    // A browser that refuses storage shows the card again next time.
  }
}

/** Whether the card has something to show for this row. A catalog copy's
 * offer is hidden by its version, under its own key. */
export function showsFollowCard(app: PinnedApp, dismissedAt = 0): boolean {
  const f = app.follows
  if (!f || !f.update || !f.exists || !f.can_take || !app.can_manage) return false
  if (f.catalog) return f.update.version !== dismissedVersion(app.id)
  return f.update.release > dismissedAt
}

/** The card's key in its host: a new offer mounts a fresh card, so a newer
 * one shows after Not now without a reload. */
export function followCardKey(app: PinnedApp): string {
  const u = app.follows?.update
  return app.follows?.catalog ? `follow-${app.id}-v${u?.version ?? ''}` : `follow-${app.id}-${u?.release ?? 0}`
}

/** The menu's Send row: a manager's, to a source that still exists and
 * whose releases they may take. The catalog takes no release. */
export function offersSend(app: PinnedApp): boolean {
  return !!(app.can_manage && app.follows?.exists && app.follows.can_take && !app.follows.catalog)
}

/** The notice once Stop following went through. */
export function stoppedFollowingText(app: PinnedApp): string {
  const title = app.title || app.slug
  return app.follows?.catalog
    ? `“${title}” no longer follows the community catalog.`
    : `“${title}” no longer follows ${app.follows?.agent_name ?? 'its source'}’s app.`
}
