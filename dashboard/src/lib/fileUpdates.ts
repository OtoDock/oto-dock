// Lightweight in-process pub/sub for `file_updated` WS events.
//
// hooks/dashboardWs/streamFrames emits here when a shared workspace file changes on the server
// (a Collabora save or an agent/disk write). Deeply-nested Collabora preview
// iframes subscribe via useCollaboraLiveReload so they can refresh without
// prop-drilling a callback through the whole component tree. Decoupled from
// React state on purpose — emit is a plain fan-out; subscribers manage their
// own lifecycle.

export interface FileUpdate {
  agent_slug: string
  rel_path: string
  file_id?: string
  source?: string // "collabora" | "disk"
  /** Dock pin membership changed for this path (file pinned/unpinned) —
   * refresh the pins LIST, not just open content. */
  pin?: boolean
}

type Listener = (u: FileUpdate) => void

/** The file a view shows: its id, or its agent and path. */
export interface ShownFile {
  fileId?: string
  agentSlug?: string
  relPath?: string
}

/** A change names the file a view shows: by its id when both carry one,
 * else by its agent and path. */
export function matchesFile(u: FileUpdate, f: ShownFile): boolean {
  if (f.fileId && u.file_id) return u.file_id === f.fileId
  if (f.agentSlug && f.relPath && u.agent_slug && u.rel_path) {
    return u.agent_slug === f.agentSlug && u.rel_path === f.relPath
  }
  return false
}

const listeners = new Set<Listener>()

export function emitFileUpdate(u: FileUpdate): void {
  listeners.forEach((l) => {
    try {
      l(u)
    } catch {
      /* one subscriber throwing must not break the fan-out */
    }
  })
}

export function onFileUpdate(listener: Listener): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

/** A save of a document its person edits was refused (`document_refused`):
 * `why` is `changed`, `computer`, `unknown` or `no_room`, and `kept` says the
 * Recover bin holds that version; `saved` when a save landed after it. A bus
 * of its own: nothing changed in the file, so no reader of file updates acts
 * on it. */
export interface RefusedSave {
  file_id: string
  wopi_id: string
  why: string
  kept?: boolean
  agent_slug: string
  rel_path: string
}

type RefusedListener = (r: RefusedSave) => void

const refusedListeners = new Set<RefusedListener>()

export function emitRefusedSave(r: RefusedSave): void {
  refusedListeners.forEach((l) => {
    try {
      l(r)
    } catch {
      /* one subscriber throwing must not break the fan-out */
    }
  })
}

export function onRefusedSave(listener: RefusedListener): () => void {
  refusedListeners.add(listener)
  return () => {
    refusedListeners.delete(listener)
  }
}
