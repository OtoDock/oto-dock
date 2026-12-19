import { useEffect, useMemo, useState, useCallback, useRef } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import {
  useAgentFiles,
  useCreateAgentDir,
  useCreateAgentFile,
  useDeleteAgentPath,
  useRenameAgentPath,
  useMoveAgentPaths,
  useCopyAgentPaths,
  useZipAgentPaths,
  useRecoverBin,
  batchFailureMessage,
  invalidateAfterDelete,
  type FileNode,
} from '../../api/agents'
import { useAuth } from '../../contexts/AuthContext'
import { useFlag } from '../../hooks/useFlag'
import {
  collectDropped, collectPicked, emptyCollected,
  FOLDER_PICKER_ATTRS, type CollectedItems, type DropRoot,
} from '../../lib/droppedItems'
import { useTransfersForSection, isTransferActive } from '../../store/transferStore'
import { uploadCollected as uploadBatch } from './uploadCollected'
import TransferPopup from './TransferPopup'
import { emptyTypeAhead, pushChar, findMatch } from '../../lib/typeAhead'
import { searchSection, pruneTree, expandedDirsOf } from '../../lib/workspaceSearch'
import { Icon } from './workspaceIcons'
import type { useWorkspaceState } from '../../hooks/useWorkspaceState'
import { pushEscHandler } from '../../lib/escStack'
import { parentDir, resolveActionTargets } from '../../lib/paths'
import FileTree from '../FileTree'
import FilePreviewBody from './FilePreviewBody'
import ScopeChips from './ScopeChips'
import WorkspaceBreadcrumb from './WorkspaceBreadcrumb'
import WorkspaceToolbar from './WorkspaceToolbar'
import FileGrid from './FileGrid'
import FileContextMenu, { type MenuAction } from './FileContextMenu'
import DeleteConfirmDialog from './DeleteConfirmDialog'
import RecoverBinModal from './RecoverBinModal'
import InlineRename from './InlineRename'
import SelectionModeBar from './SelectionModeBar'
import ClipboardIndicator from './ClipboardIndicator'
import { buildSections, listChildren, type ScopeKey, type WorkspaceSection } from './sections'
import { useFileUpdateBurst } from '../../hooks/useFileUpdateBurst'
import { buildActions as buildActionsImpl, buildEmptyActions as buildEmptyActionsImpl } from './fileMenuActions'
import { useWorkspaceKeyboardShortcuts } from './useWorkspaceKeyboardShortcuts'
import { debugWarn } from '../../lib/debug/log'
import { useDialogs, type Dialogs } from '../ui/dialogs'
import { Input } from '../ui/Field'
import { toastError } from '../../lib/http/apiJson'
import { emitAppToast } from '../../lib/appToasts'
import { filesWithNoCopy, noCopyWarning } from './deleteWords'

/** Per-scope plain-text description rendered above the file area as a
 * dismissable-feeling info banner. Kept short so it fits in one line on
 * mobile but explanatory enough that a new user understands why each
 * scope exists. */
const SCOPE_INFO: Record<ScopeKey, string> = {
  'my-workspace':
    'Your personal workspace for day-to-day work with this agent. Files here are visible only to you.',
  'my-context':
    'Your personal context. Text and Markdown files here load into your own chats and tasks with this agent.',
  'agent-workspace':
    'The shared workspace. Share files here with everyone who uses this agent. The agent also works here on its own tasks, such as triggers and schedules.',
  'agent-knowledge':
    'The agent’s reference library: docs, templates and other material a manager keeps. The agent reads these files only when it needs them. Every chat and task sees the same files.',
  'agent-config':
    'The agent’s settings folder. Your own instructions in agent.md and every .md file in context/ load into every chat and task. A community agent reads the community’s text first.',
}

type WSState = ReturnType<typeof useWorkspaceState>['state']
type WSActions = Omit<ReturnType<typeof useWorkspaceState>, 'state'>

interface Props {
  agent: string
  /** True if the user can manage this agent (admin or per-agent manager). */
  canManage: boolean
  /** True if the user can EDIT this agent (admin, manager, or per-agent
   * editor). Defaults to `canManage` when omitted, preserving the owner-only
   * behavior for callers that haven't been updated yet. */
  canEdit?: boolean
  state: WSState
  actions: WSActions
  /** Add padding above the chip row to clear the chat page's floating
   * TopBar. */
  topPadding?: boolean
  /** Initial scope when none is remembered for this agent. */
  defaultScope?: ScopeKey
  /** Restrict the visible chip set (used by task chats to hide "My"
   * scopes for agent-scope tasks and vice-versa). When omitted all
   * scopes returned by the backend tree filter are shown. */
  allowedScopes?: ScopeKey[]
  /** Deep-link: open the Recover bin modal on mount (a `?recover=1` arrival
   * from a file-conflict notification). Cleared via `onRecoverConsumed`. */
  initialRecover?: boolean
  onRecoverConsumed?: () => void
}

interface ContextMenuPayload {
  /** Null when opened on empty grid background (paste / new-file menu). */
  node: FileNode | null
  point: { clientX: number; clientY: number }
  /** Built as the menu opens: the clipboard it shows is that moment's. */
  actions: MenuAction[]
}

interface PendingDelete {
  nodes: FileNode[]
  totalDescendants: number
  /** Files in the selection too large for the Recover bin — their deletion
   * cannot be undone (server skips capture above recover_bin_max_bytes). */
  binSkippedCount: number
}

const IS_DESKTOP = typeof window === 'undefined' ? true : !window.matchMedia('(hover: none)').matches

/**
 * In-chat workspace overlay. Mounted in the message-area slot of AgentChat
 * Owns the file tree fetch, scope chip rendering, grid/tree
 * view, file preview portal, and all the file ops mutations.
 *
 * State (open/scope/path/view/selected/preview/dot) is owned by the parent
 * via `useWorkspaceState`; this component just routes user input through
 * the supplied action callbacks.
 */

/** A new file's or folder's name: one path segment. */
function validEntryName(value: string): string | null {
  const name = value.trim()
  if (!name) return 'Type a name.'
  if (name.includes('/')) return 'A name cannot contain a slash.'
  return null
}

/** What a copy or move left undone: its count as the title, the items under it. */
function showLeftUndone(dialogs: Dialogs, left: string): Promise<void> {
  const cut = left.indexOf('\n')
  return dialogs.alert({ title: left.slice(0, cut).replace(/:$/, '.'), body: left.slice(cut + 1) })
}

export default function WorkspaceOverlay({
  agent,
  canManage,
  canEdit,
  state,
  actions,
  topPadding,
  defaultScope,
  allowedScopes,
  initialRecover,
  onRecoverConsumed,
}: Props) {
  const dialogs = useDialogs()
  // The workspace tier (contributor + editor + manager + admin) writes
  // /workspace/. Default canEdit to canManage when the caller hasn't been
  // updated (preserves the owner-only behavior — workspace gated to manager).
  const effectiveCanEdit = canEdit ?? canManage
  const { user } = useAuth()
  const { data: tree = [] } = useAgentFiles(agent)
  const { data: recoverEntries = [] } = useRecoverBin(agent)
  const createDir = useCreateAgentDir()
  const createFile = useCreateAgentFile()
  const deletePath = useDeleteAgentPath()
  const renamePath = useRenameAgentPath()
  const movePaths = useMoveAgentPaths()
  const copyPaths = useCopyAgentPaths()
  const zipPaths = useZipAgentPaths()
  const qc = useQueryClient()

  // When another user changes a shared file for THIS agent
  // (a Collabora save or an agent/disk write), refresh the file tree so
  // new/edited files appear. Any open Collabora preview reloads independently
  // via useCollaboraLiveReload. Safe + non-destructive — just a refetch.
  // Once per burst: a sync of many files arrives as one frame per file and
  // the tree is walked once for them. The recover bin follows too: a delete
  // or an overwritten conflict elsewhere adds an entry to it.
  const refetchTree = useCallback(() => {
    qc.invalidateQueries({ queryKey: ['agent-files', agent] })
    qc.invalidateQueries({ queryKey: ['agent-recover-bin', agent] })
  }, [agent, qc])
  useFileUpdateBurst(agent, refetchTree)

  const allSections = useMemo(
    () => buildSections(tree, canManage, effectiveCanEdit, user?.username),
    [tree, canManage, effectiveCanEdit, user?.username],
  )
  const sections = useMemo(
    () => (allowedScopes ? allSections.filter((s) => allowedScopes.includes(s.key)) : allSections),
    [allSections, allowedScopes],
  )

  // Pick the section to display: remembered scope > caller default > first.
  const activeSection: WorkspaceSection | null =
    sections.find((s) => s.key === state.scope) ??
    (defaultScope ? sections.find((s) => s.key === defaultScope) : null) ??
    sections[0] ??
    null

  // Sync state.scope to the active section. (Deferred via effect — cannot
  // dispatch during render.)
  useEffect(() => {
    if (!activeSection) return
    if (state.scope !== activeSection.key) {
      actions.setScope(activeSection.key)
    }
  }, [state.scope, activeSection, actions])

  // Folder children at the current path.
  const children = useMemo(() => {
    if (!activeSection) return []
    const path = state.path || activeSection.pathPrefix
    return listChildren(activeSection, path)
  }, [activeSection, state.path])

  // ---- Esc: selection-mode first, then preview, then workspace ----
  // Selection-mode handler is pushed on top of the workspace-close handler
  // so it fires first while the user is in selection mode (LIFO stack).
  // Keyed on the two callbacks, not on ``actions``: the parent hands a new
  // object on every render, and re-pushing would put this handler back on
  // top of a menu's while the menu is open.
  const { closeWorkspace, exitSelectionMode } = actions
  useEffect(() => {
    if (!state.open || state.preview) return
    return pushEscHandler(() => closeWorkspace())
  }, [state.open, state.preview, closeWorkspace])
  useEffect(() => {
    if (!state.selectionMode) return
    return pushEscHandler(() => exitSelectionMode())
  }, [state.selectionMode, exitSelectionMode])

  // ---- Android system back integration for selection mode ----
  // MainActivity reads these globals inside the JS evaluation it runs on
  // every back press; when selection mode is active it calls the exit
  // function and returns early instead of falling through to `history.back()`.
  useEffect(() => {
    const w = window as unknown as {
      __otodockWorkspaceSelectionActive?: boolean
      __otodockWorkspaceExitSelection?: () => void
    }
    if (state.selectionMode) {
      w.__otodockWorkspaceSelectionActive = true
      w.__otodockWorkspaceExitSelection = () => actions.exitSelectionMode()
    } else {
      w.__otodockWorkspaceSelectionActive = false
      delete w.__otodockWorkspaceExitSelection
    }
    return () => {
      w.__otodockWorkspaceSelectionActive = false
      delete w.__otodockWorkspaceExitSelection
    }
  }, [state.selectionMode, actions])

  // ---- Context menu state ----
  const [menu, setMenu] = useState<ContextMenuPayload | null>(null)
  const [renamingPath, setRenamingPath] = useState<string | null>(null)
  const [pendingDelete, setPendingDelete] = useState<PendingDelete | null>(null)
  const [showRecover, setShowRecover] = useState(false)
  // ---- Per-section recursive search (Phase G) ----
  // Toggled by the toolbar's magnifier icon; closing ALWAYS clears the query
  // so the full listing returns. Query resets on section switch.
  const [searchOpen, setSearchOpen] = useState(false)
  const [searchQuery, setSearchQuery] = useState('')
  const searchInputRef = useRef<HTMLInputElement>(null)
  const closeSearch = useCallback(() => {
    setSearchOpen(false)
    setSearchQuery('')
  }, [])
  // A section or agent change closes the search, in render.
  const searchScope = `${agent}|${activeSection?.key ?? ''}`
  const [searchScopeSeen, setSearchScopeSeen] = useState(searchScope)
  if (searchScopeSeen !== searchScope) {
    setSearchScopeSeen(searchScope)
    setSearchOpen(false)
    setSearchQuery('')
  }
  const searchActive = searchOpen && searchQuery.trim().length > 0
  const searchResult = useMemo(
    () => (searchActive && activeSection
      ? searchSection(activeSection.nodes, activeSection.pathPrefix, searchQuery)
      : null),
    [searchActive, activeSection, searchQuery],
  )
  const prunedTreeNodes = useMemo(
    () => (searchActive && activeSection
      ? pruneTree(activeSection.nodes, searchQuery)
      : null),
    [searchActive, activeSection, searchQuery],
  )
  const searchExpandedDirs = useMemo(
    () => (prunedTreeNodes ? expandedDirsOf(prunedTreeNodes) : undefined),
    [prunedTreeNodes],
  )

  // ---- Explorer-style type-ahead selection (Phase G) ----
  // DOM-driven so one handler covers BOTH views: visible items carry
  // data-ta-name/path attributes (grid tiles + tree rows) in display order.
  const typeAheadRef = useRef(emptyTypeAhead())
  const fileAreaRef = useRef<HTMLDivElement>(null)

  // Transfer-progress popup (Feature E): anchored under the toolbar icon;
  // items are the CURRENT section's active uploads/machine-syncs.
  // The popup is open for one agent and while it has items: the last item
  // pruning away or an agent change closes it for good (in render), so the
  // next transfer waits for a click.
  const [transferPopup, setTransferPopup] = useState<{ agent: string; left: number; top: number } | null>(null)
  const transfers = useTransfersForSection(
    agent, activeSection?.key ?? '', user?.username,
  )
  if (transferPopup && (transferPopup.agent !== agent || transfers.length === 0)) setTransferPopup(null)
  const transferAnchor = transferPopup
  // Deep-link: a `?recover=1` arrival (file-conflict notification) opens the
  // Recover bin straight away. Consume the flag so it doesn't re-fire.
  const wantRecover = !!initialRecover
  const [recoverSeen, setRecoverSeen] = useState(false)
  if (recoverSeen !== wantRecover) {
    setRecoverSeen(wantRecover)
    if (wantRecover) setShowRecover(true)
  }
  useEffect(() => {
    if (initialRecover) onRecoverConsumed?.()
  }, [initialRecover, onRecoverConsumed])
  // Hidden file input used by the empty-space context menu's "Upload" item.
  const emptyUploadInputRef = useRef<HTMLInputElement>(null)
  // …and the one behind its "Upload Folder" item.
  const emptyUploadFolderInputRef = useRef<HTMLInputElement>(null)

  // ---- Helpers ----

  const handleScopeSelect = useCallback(
    (s: WorkspaceSection) => {
      actions.setScope(s.key)
      actions.setPath(s.pathPrefix)
    },
    [actions],
  )

  const handleNewFile = useCallback(
    async (ext: string) => {
      if (!activeSection || !activeSection.canWrite) return
      const dir = state.path || activeSection.pathPrefix
      const base = (await dialogs.prompt({
        title: 'New file',
        label: `Name of the new ${ext.replace('.', '')} file`,
        confirmLabel: 'Create',
        validate: validEntryName,
      }))?.trim()
      if (!base) return
      const filename = base.endsWith(ext) ? base : base + ext
      const path = `${dir}/${filename}`
      await createFile.mutateAsync({ agent, path, fileType: ext }).catch(toastError('The file was not created'))
    },
    [activeSection, state.path, agent, createFile, dialogs],
  )

  const handleNewFolder = useCallback(async () => {
    if (!activeSection || !activeSection.canWrite) return
    const dir = state.path || activeSection.pathPrefix
    const name = (await dialogs.prompt({
      title: 'New folder',
      label: 'Folder name',
      confirmLabel: 'Create',
      validate: validEntryName,
    }))?.trim()
    if (!name) return
    const path = `${dir}/${name}`
    await createDir.mutateAsync({ agent, path }).catch(toastError('The folder was not created'))
  }, [activeSection, state.path, agent, createDir, dialogs])

  // One upload batch into the folder on show (./uploadCollected: each
  // top-level folder reserved on the server, one Cancel, one summary).
  const uploadCollected = useCallback(
    async (collected: CollectedItems) => {
      if (!activeSection || !activeSection.canWrite) return
      await uploadBatch(collected, {
        agent,
        dir: state.path || activeSection.pathPrefix,
        createDir: (path) => createDir.mutateAsync({ agent, path }),
        refresh: () => qc.invalidateQueries({ queryKey: ['agent-files', agent] }),
      })
    },
    [activeSection, state.path, agent, qc, createDir],
  )

  const handleUpload = useCallback(
    (files: FileList) =>
      uploadCollected(emptyCollected(Array.from(files).map((file) => ({ file, relDir: '' })))),
    [uploadCollected],
  )

  const handleUploadFolder = useCallback(
    (files: FileList) => uploadCollected(collectPicked(files)),
    [uploadCollected],
  )

  const handleDropItems = useCallback(
    async (roots: DropRoot[]) => uploadCollected(await collectDropped(roots)),
    [uploadCollected],
  )

  const handleOpen = useCallback(
    (node: FileNode) => {
      if (node.type === 'dir') {
        actions.setPath(node.path)
      } else {
        actions.openPreview(node.path)
      }
    },
    [actions],
  )

  const handleRefresh = useCallback(() => {
    qc.invalidateQueries({ queryKey: ['agent-files', agent] })
    qc.invalidateQueries({ queryKey: ['agent-recover-bin', agent] })
  }, [qc, agent])

  // Explorer-style type-ahead: printable chars accumulate (1s reset) and
  // select the first visible item whose name starts with the buffer;
  // repeating one char cycles its matches; Enter opens; Escape clears.
  // Works in BOTH views via the data-ta-* attributes rendered by grid
  // tiles and tree rows (queried in display order).
  const handleTypeAhead = useCallback(
    (e: React.KeyboardEvent<HTMLDivElement>) => {
      if (searchOpen || state.preview || showRecover || pendingDelete || menu || renamingPath) return
      const target = e.target as HTMLElement
      if (target.closest('input, textarea, [contenteditable="true"]')) return
      if (e.metaKey || e.ctrlKey || e.altKey) return
      const container = fileAreaRef.current
      if (!container) return
      if (e.key === 'Escape') {
        typeAheadRef.current = emptyTypeAhead()
        return
      }
      const els = Array.from(
        container.querySelectorAll<HTMLElement>('[data-ta-name]'),
      )
      if (!els.length) return
      const selPath = state.selected.length === 1 ? state.selected[0] : null
      if (e.key === 'Enter' && selPath) {
        const node = findNode(tree, selPath)
        if (node) {
          e.preventDefault()
          handleOpen(node)
        }
        return
      }
      if (e.key.length !== 1) return
      typeAheadRef.current = pushChar(typeAheadRef.current, e.key, Date.now())
      const names = els.map((el) => el.dataset.taName || '')
      const curIdx = selPath
        ? els.findIndex((el) => el.dataset.taPath === selPath)
        : -1
      const idx = findMatch(names, typeAheadRef.current, curIdx)
      if (idx >= 0) {
        e.preventDefault()
        const el = els[idx]
        actions.select(el.dataset.taPath!, true)
        el.scrollIntoView({ block: 'nearest' })
      }
    },
    [
      searchOpen, state.preview, state.selected, showRecover, pendingDelete,
      menu, renamingPath, tree, actions, handleOpen,
    ],
  )

  // ---- Batch action handlers (delete / download / paste) ----

  const downloadSingleFile = useCallback(
    (node: FileNode) => {
      // `?fn=` is read by the Android app's DownloadListener as the
      // authoritative filename (MainActivity.startDownload). Browsers
      // ignore it and rely on the `download` attribute / Content-Disposition.
      const url = `/v1/agents/${encodeURIComponent(agent)}/files/${node.path
        .split('/')
        .map(encodeURIComponent)
        .join('/')}?download=true&fn=${encodeURIComponent(node.name)}`
      const a = document.createElement('a')
      a.href = url
      a.download = node.name
      a.click()
    },
    [agent],
  )

  /** Download: single file → direct attachment; everything else (folder or
   * multi-select) → zip via `/zip` endpoint. */
  const handleDownload = useCallback(
    (nodes: FileNode[]) => {
      if (nodes.length === 1 && nodes[0].type === 'file') {
        downloadSingleFile(nodes[0])
      } else if (nodes.length > 0) {
        zipPaths.mutateAsync({ agent, paths: nodes.map((n) => n.path) }).catch(toastError('The download was not prepared'))
      }
    },
    [downloadSingleFile, zipPaths, agent],
  )

  /** Drag-to-move target — folder tiles/rows call this when an internal
   * drag is dropped. Validates loops client-side and invokes /move. */
  const handleMoveDrop = useCallback(
    async (destPath: string, srcPaths: string[]) => {
      // Defence in depth: the tile/row already rejects self/descendant
      // drops, but a stale payload could slip through.
      const valid = srcPaths.filter(
        (p) => p !== destPath && !destPath.startsWith(p + '/'),
      )
      if (valid.length === 0) return
      try {
        const res = await movePaths.mutateAsync({ agent, srcPaths: valid, destDir: destPath })
        actions.clearSelection()
        // Any of the moved paths that were also sitting in the clipboard
        // (e.g. the user cut them and then dragged them in the same gesture)
        // would 404 on a subsequent Ctrl+V. Drop them from the clipboard so
        // the user never sees a paste fail because of a now-missing source.
        actions.dropFromClipboard(valid)
        const left = batchFailureMessage('moved', res.failed)
        if (left) void showLeftUndone(dialogs, left)
      } catch (e) {
        toastError('The move failed')(e)
      }
    },
    [movePaths, agent, actions, dialogs],
  )

  /** Paste into `destDir`. Move if clipboard.mode === 'cut' (clipboard then
   * clears); copy otherwise (clipboard preserved for repeat pastes). */
  const handlePaste = useCallback(
    async (destDir: string) => {
      if (!actions.clipboard) return
      const { mode, paths } = actions.clipboard
      try {
        let left = ''
        if (mode === 'cut') {
          const res = await movePaths.mutateAsync({ agent, srcPaths: paths, destDir })
          actions.clearClipboard()
          left = batchFailureMessage('moved', res.failed)
        } else {
          const res = await copyPaths.mutateAsync({ agent, srcPaths: paths, destDir })
          left = batchFailureMessage('copied', res.failed)
        }
        actions.clearSelection()
        // A path the server refused (the copy caps among the reasons) is
        // named, else the paste looks done with nothing landed.
        if (left) void showLeftUndone(dialogs, left)
      } catch (e) {
        // On a cut-mode failure the sources are almost certainly already
        // moved by a prior drag (the common cause is exactly that: user
        // cuts files, then drags them into a folder, then tries Ctrl+V
        // somewhere else). Drop the clipboard so the same paste doesn't
        // keep failing. Copy-mode failures keep the clipboard so the user
        // can retry against a different destination.
        if (mode === 'cut') actions.clearClipboard()
        toastError('The paste failed')(e)
      }
    },
    [actions, movePaths, copyPaths, agent, dialogs],
  )

  const binCap = useFlag('recover_bin_max_bytes')
  const queueDelete = useCallback((nodes: FileNode[]) => {
    if (nodes.length === 0) return
    const totalDescendants = nodes.reduce(
      (sum, n) => sum + (n.type === 'dir' ? countDescendants(n) : 0),
      0,
    )
    const binSkippedCount = nodes.reduce(
      (sum, n) => sum + countBinSkipped(n, binCap), 0,
    )
    setPendingDelete({ nodes, totalDescendants, binSkippedCount })
  }, [binCap])

  // ---- Context-menu actions ----

  const resolveTargetNodes = useCallback(
    (clicked: FileNode): FileNode[] => {
      const targetPaths = resolveActionTargets(clicked.path, state.selected)
      if (targetPaths.length === 1) return [clicked]
      // Resolve each path back to its node; fall back to the clicked one
      // for any path that's not in the visible tree anymore.
      return targetPaths
        .map((p) => findNode(tree, p) ?? (p === clicked.path ? clicked : null))
        .filter((n): n is FileNode => n !== null)
    },
    [state.selected, tree],
  )

  const buildActions = useCallback(
    (node: FileNode): MenuAction[] =>
      buildActionsImpl(node, {
        resolveTargetNodes,
        actions,
        activeSection,
        handleOpen,
        setRenamingPath,
        handleDownload,
        handlePaste,
        queueDelete,
      }),
    [
      activeSection, actions, handleOpen, handleDownload, handlePaste,
      queueDelete, resolveTargetNodes,
    ],
  )

  const buildEmptyActions = useCallback(
    (): MenuAction[] =>
      buildEmptyActionsImpl({
        activeSection,
        state,
        actions,
        handleNewFile,
        handleNewFolder,
        handlePaste,
        emptyUploadInputRef,
        emptyUploadFolderInputRef,
        onRefresh: handleRefresh,
      }),
    [activeSection, state, actions, handleNewFile, handleNewFolder, handlePaste, handleRefresh],
  )
  const openMenu = (node: FileNode | null, point: ContextMenuPayload['point']) =>
    setMenu({ node, point, actions: node ? buildActions(node) : buildEmptyActions() })

  const confirmDelete = useCallback(async () => {
    if (!pendingDelete) return
    const settled = await Promise.allSettled(
      pendingDelete.nodes.map((n) => {
        // Always recurse on directory deletes. The tree depth cap can hide
        // real on-disk contents (`children: []` in the API response while
        // the dir is non-empty), so a `recursive=false` request would 400.
        // The user already confirmed via the dialog — recursion is intent.
        const recursive = n.type === 'dir'
        return deletePath.mutateAsync({ agent, path: n.path, recursive, skipInvalidate: true })
      }),
    )
    const rejected = settled.filter((r): r is PromiseRejectedResult => r.status === 'rejected')
    const failed = rejected.length
    if (failed > 0) {
      const total = pendingDelete.nodes.length
      debugWarn(`Delete: ${failed} of ${total} failed`)
      const title = failed === total ? (total === 1 ? 'The item was not deleted' : 'The items were not deleted')
        : `${failed} of ${total} items ${failed === 1 ? 'was' : 'were'} not deleted`
      toastError(title)(rejected[0].reason)
    }
    const noCopy = settled.reduce((n, r) => n + (r.status === 'fulfilled' ? filesWithNoCopy(r.value) : 0), 0)
    if (noCopy > 0) {
      const single = pendingDelete.nodes.length === 1 && pendingDelete.nodes[0].type !== 'dir'
      emitAppToast({ title: noCopyWarning(noCopy, single), body: '', severity: 'warning' })
    }
    // Once for the whole batch: the listing, open file contents, the bin.
    invalidateAfterDelete(qc, agent)
    actions.clearSelection()
    // Drop deleted paths from the clipboard so a follow-up paste doesn't
    // 404 on the now-missing sources.
    actions.dropFromClipboard(pendingDelete.nodes.map((n) => n.path))
    setPendingDelete(null)
  }, [pendingDelete, deletePath, qc, agent, actions])

  const commitRename = useCallback(
    async (oldPath: string, newName: string) => {
      const parent = parentDir(oldPath)
      const newPath = parent ? `${parent}/${newName}` : newName
      await renamePath.mutateAsync({ agent, oldPath, newPath })
      setRenamingPath(null)
    },
    [agent, renamePath],
  )

  // ---- Keyboard shortcuts ----
  //
  // Bindings (all gated on `state.open` AND focus not in a text input so
  // typing into the chat textarea / rename input never triggers a batch op):
  //   Delete / Backspace  → open delete-confirm for current selection
  //   Ctrl/Cmd+X          → cut selection into the per-agent clipboard
  //   Ctrl/Cmd+C          → copy selection
  //   Ctrl/Cmd+V          → paste clipboard into the currently-displayed folder
  //   Ctrl/Cmd+A          → select all visible items in the current folder
  useWorkspaceKeyboardShortcuts({
    state,
    actions,
    tree,
    findNode,
    queueDelete,
    children,
    activeSection,
    handlePaste,
  })

  // ---- Preview portal ----
  const previewNode = useMemo(() => {
    if (!state.preview) return null
    return findNode(tree, state.preview)
  }, [state.preview, tree])

  // Build the FileNode[] for whatever paths are currently selected — used
  // by SelectionModeBar action handlers so they can reuse the same code
  // paths as the context-menu buttons. Declared before the early return
  // below so hook order stays stable (Rules of Hooks).
  const selectionNodes = useMemo<FileNode[]>(() => {
    return state.selected
      .map((p) => findNode(tree, p))
      .filter((n): n is FileNode => n !== null)
  }, [state.selected, tree])

  if (!state.open) return null

  const selectedSet = new Set(state.selected)
  const cutSet = actions.clipboard?.mode === 'cut'
    ? new Set(actions.clipboard.paths)
    : undefined
  const targetDir = state.path || activeSection?.pathPrefix || ''
  const targetDisplay =
    targetDir && activeSection
      ? `Saving to: ${
          targetDir === activeSection.pathPrefix
            ? activeSection.label
            : `${activeSection.label} / ${targetDir.slice(activeSection.pathPrefix.length + 1)}`
        }`
      : undefined

  const showSelectionBar = !IS_DESKTOP && state.selectionMode

  return (
    <div className={`h-full flex flex-col bg-surface-page ${topPadding ? 'pt-14' : ''}`}>
      {showSelectionBar && (
        <SelectionModeBar
          selectedCount={state.selected.length}
          canWrite={!!activeSection?.canWrite}
          onCut={() => {
            if (!activeSection?.canWrite || state.selected.length === 0) return
            actions.setClipboard('cut', state.selected, activeSection.key)
          }}
          onCopy={() => {
            if (state.selected.length === 0) return
            actions.setClipboard('copy', state.selected, activeSection?.key ?? '')
          }}
          onDownload={() => handleDownload(selectionNodes)}
          onDelete={() => queueDelete(selectionNodes)}
          onDone={() => actions.exitSelectionMode()}
        />
      )}
      <ScopeChips
        sections={sections}
        activeKey={(activeSection?.key ?? '') as ScopeKey | ''}
        onSelect={handleScopeSelect}
      />
      {activeSection && (
        <>
          <WorkspaceBreadcrumb
            virtualPrefix={activeSection.virtualPrefix}
            currentPath={state.path}
            scopeRoot={activeSection.pathPrefix}
            scopeLabel={activeSection.label}
            onNavigate={(p) => actions.setPath(p)}
          />
          <div className="border-t border-subtle" />
          <WorkspaceToolbar
            canWrite={activeSection.canWrite}
            view={state.view}
            onChangeView={actions.setView}
            onNewFile={handleNewFile}
            onNewFolder={handleNewFolder}
            onUpload={handleUpload}
            onUploadFolder={handleUploadFolder}
            targetDisplay={targetDisplay}
            recoverCount={recoverEntries.length}
            onOpenRecover={() => setShowRecover(true)}
            transferCount={transfers.length}
            transferActive={transfers.some((t) => isTransferActive(t))}
            onOpenTransfers={(anchor) =>
              setTransferPopup(transferAnchor ? null : { agent, ...anchor })
            }
            searchOpen={searchOpen}
            onToggleSearch={() => {
              if (searchOpen) {
                closeSearch()
              } else {
                setSearchOpen(true)
                // Focus after the row renders.
                setTimeout(() => searchInputRef.current?.focus(), 0)
              }
            }}
          />
          {searchOpen && (
            <div className="flex items-center gap-2 px-3 pb-2">
              <span className="text-tertiary"><Icon name="search" /></span>
              <Input
                compact
                ref={searchInputRef}
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Escape') {
                    e.stopPropagation()
                    closeSearch()
                  }
                }}
                placeholder={`Search ${activeSection.label}…`}
                className="flex-1"
              />
              {searchQuery && (
                <button
                  onClick={() => setSearchQuery('')}
                  className="text-xs text-tertiary hover:text-primary"
                  title="Clear"
                >
                  ✕
                </button>
              )}
            </div>
          )}
          {actions.clipboard && (
            <div className="flex items-center px-3 pb-1">
              <ClipboardIndicator
                clipboard={actions.clipboard}
                onPasteHere={
                  activeSection.canWrite
                    ? () => {
                        const dest = state.path || activeSection.pathPrefix
                        void handlePaste(dest)
                      }
                    : undefined
                }
                onClear={() => actions.clearClipboard()}
              />
            </div>
          )}
          <div className="border-t border-subtle" />
          <div
            ref={fileAreaRef}
            tabIndex={-1}
            onKeyDown={handleTypeAhead}
            className="flex-1 min-h-0 overflow-hidden relative outline-none"
          >
            {/* One-line description of the active scope, with an info glyph.
                Sits just above the files so users learn what each folder
                is for without leaving the workspace. */}
            <div
              // pr-24 keeps the description text out from under the
              // floating "Done · N" pill (which shows whenever the user
              // is in selection mode).
              className={`flex items-start gap-1.5 px-3 py-1.5 text-2xs text-tertiary border-b border-subtle bg-surface-page ${
                state.selectionMode ? 'pr-24' : ''
              }`}
            >
              <svg className="w-3.5 h-3.5 mt-px shrink-0 opacity-70" fill="none" stroke="currentColor" viewBox="0 0 24 24" strokeWidth={2}>
                <circle cx="12" cy="12" r="9" />
                <path strokeLinecap="round" strokeLinejoin="round" d="M12 8h.01M11 12h1v4h1" />
              </svg>
              <span className="leading-snug">{SCOPE_INFO[activeSection.key]}</span>
            </div>
            {/* Floating "Done" pill — visible whenever the user is in
                selection mode (regardless of how many items are
                selected). Works in both grid and list views. */}
            {state.selectionMode && (
              <button
                onClick={() => actions.exitSelectionMode()}
                className="absolute top-1.5 right-2 z-20 px-2.5 py-1 text-2xs font-medium rounded-full bg-action text-action-fg shadow-elevation-2 hover:bg-action-hover transition-colors"
                title="Exit selection mode"
              >
                {state.selected.length > 0 ? `Done · ${state.selected.length}` : 'Done'}
              </button>
            )}
            {state.view === 'grid' && searchActive && searchResult ? (
              <div className="h-full overflow-auto pb-24 px-2 py-1">
                {searchResult.matches.length === 0 ? (
                  <div className="flex items-center justify-center h-24 text-xs text-tertiary">
                    No matches for “{searchQuery.trim()}”
                  </div>
                ) : (
                  <>
                    {searchResult.matches.map(({ node, parentRel }) => (
                      <button
                        key={node.path}
                        data-ta-name={node.name}
                        data-ta-path={node.path}
                        onClick={() => {
                          if (node.type === 'dir') {
                            closeSearch()
                            actions.setPath(node.path)
                          } else {
                            actions.openPreview(node.path)
                          }
                        }}
                        onContextMenu={(e) => {
                          e.preventDefault()
                          openMenu(node, { clientX: e.clientX, clientY: e.clientY })
                        }}
                        className="w-full flex items-center gap-2 px-2 py-1.5 rounded-control text-left hover:bg-surface-hover min-w-0"
                      >
                        {node.type === 'dir' ? (
                          <span className="text-secondary shrink-0"><Icon name="folder" /></span>
                        ) : (
                          <svg className="w-3.5 h-3.5 shrink-0 text-secondary" fill="none" stroke="currentColor" viewBox="0 0 24 24" strokeWidth={2}>
                            <path strokeLinecap="round" strokeLinejoin="round" d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
                            <path strokeLinecap="round" strokeLinejoin="round" d="M14 2v6h6" />
                          </svg>
                        )}
                        <span className="flex-1 min-w-0">
                          <span className="block text-xs text-primary truncate">{node.name}</span>
                          <span className="block text-3xs text-tertiary truncate">
                            {parentRel || 'Top of the section'}
                          </span>
                        </span>
                      </button>
                    ))}
                    {searchResult.truncated && (
                      <div className="px-2 py-2 text-2xs text-tertiary">
                        Showing the first {searchResult.matches.length} matches. Refine your search.
                      </div>
                    )}
                  </>
                )}
              </div>
            ) : state.view === 'grid' ? (
              <FileGrid
                agent={agent}
                nodes={children}
                selectedPaths={selectedSet}
                cutPaths={cutSet}
                renamingPath={renamingPath}
                isDesktop={IS_DESKTOP}
                selectionMode={state.selectionMode}
                onSelectReplace={(p) => actions.select(p, true)}
                onSelectToggle={(p) => actions.select(p, false)}
                onSelectRange={(target, visibleOrder) =>
                  actions.rangeSelect(visibleOrder, target)
                }
                onOpen={handleOpen}
                onClearSelection={() => actions.clearSelection()}
                onContextMenu={openMenu}
                onLongPress={(node) => actions.enterSelectionMode(node.path)}
                onDropItems={
                  activeSection.canWrite
                    ? (roots) => void handleDropItems(roots)
                    : undefined
                }
                onMoveDrop={
                  activeSection.canWrite
                    ? (dest, srcs) => void handleMoveDrop(dest, srcs)
                    : undefined
                }
                onEmptyContextMenu={(point) => openMenu(null, point)}
                renderRename={(node) =>
                  renamingPath === node.path ? (
                    <InlineRename
                      initial={node.name}
                      onCommit={(name) => commitRename(node.path, name)}
                      onCancel={() => setRenamingPath(null)}
                    />
                  ) : null
                }
              />
            ) : (
              <div
                className="h-full overflow-auto pb-24"
                onClick={() => {
                  // Empty-area click clears the current selection, mirroring
                  // grid behaviour. Row clicks call `e.stopPropagation()`
                  // implicitly via the inner `<button>` so this only fires
                  // for clicks in the empty area below / between rows.
                  if (state.selected.length > 0) actions.clearSelection()
                }}
                onContextMenu={(e) => {
                  // Tree rows call `e.stopPropagation()` on their own
                  // contextmenu, so anything that bubbles up here is the
                  // empty area below the tree or the gap between rows.
                  e.preventDefault()
                  openMenu(null, { clientX: e.clientX, clientY: e.clientY })
                }}
              >
                <FileTree
                  // Tree mode shows the FULL section subtree (vscode-style);
                  // folder clicks expand + mark the folder as the active
                  // upload target (state.path), they don't filter the tree.
                  // While SEARCHING: the pruned tree (matches + ancestors,
                  // auto-expanded — VS Code filter behavior).
                  nodes={prunedTreeNodes ?? activeSection.nodes}
                  extraExpanded={searchExpandedDirs}
                  selectedPaths={selectedSet}
                  cutPaths={cutSet}
                  activeDirPath={state.path}
                  agentName={agent}
                  isDesktop={IS_DESKTOP}
                  selectionMode={state.selectionMode}
                  onSelectReplace={(p) => {
                    // In tree mode the user can click files anywhere in
                    // the section. Re-anchor the breadcrumb / active upload
                    // target to the parent of the just-clicked file so the
                    // "paste here" context matches what the user is looking
                    // at — without this, the previously-clicked folder
                    // stays sticky.
                    const parent = parentDir(p)
                    if (parent !== state.path) actions.setPath(parent)
                    actions.select(p, true)
                  }}
                  onSelectToggle={(p) => actions.select(p, false)}
                  onSelectRange={(target, visibleOrder) =>
                    actions.rangeSelect(visibleOrder, target)
                  }
                  onSelectDir={(p) => actions.setPath(p)}
                  onOpenFile={(p) => actions.openPreview(p)}
                  onContextMenu={openMenu}
                  onLongPress={(node) => actions.enterSelectionMode(node.path)}
                  onMoveDrop={
                    activeSection.canWrite
                      ? (dest, srcs) => void handleMoveDrop(dest, srcs)
                      : undefined
                  }
                />
              </div>
            )}
          </div>
        </>
      )}

      {menu && (
        <FileContextMenu
          x={menu.point.clientX}
          y={menu.point.clientY}
          actions={menu.actions}
          onClose={() => setMenu(null)}
        />
      )}
      {/* Hidden file input — wired to the empty-space "Upload" menu item. */}
      <input
        ref={emptyUploadInputRef}
        type="file"
        multiple
        className="hidden"
        onChange={(e) => {
          if (e.target.files?.length) void handleUpload(e.target.files)
          e.target.value = ''
        }}
      />
      <input
        ref={emptyUploadFolderInputRef}
        type="file"
        className="hidden"
        {...FOLDER_PICKER_ATTRS}
        onChange={(e) => {
          if (e.target.files?.length) void handleUploadFolder(e.target.files)
          e.target.value = ''
        }}
      />
      {pendingDelete && (
        <DeleteConfirmDialog
          names={pendingDelete.nodes.map((n) => n.name)}
          isDir={pendingDelete.nodes.length === 1 && pendingDelete.nodes[0].type === 'dir'}
          childCount={pendingDelete.totalDescendants}
          binSkippedCount={pendingDelete.binSkippedCount}
          pending={deletePath.isPending}
          onConfirm={confirmDelete}
          onCancel={() => setPendingDelete(null)}
        />
      )}
      {showRecover && (
        <RecoverBinModal
          agent={agent}
          entries={recoverEntries}
          onClose={() => setShowRecover(false)}
        />
      )}
      {transferAnchor && (
        <TransferPopup
          items={transfers}
          anchor={transferAnchor}
          onClose={() => setTransferPopup(null)}
        />
      )}
      {previewNode && (
        <FilePreviewBody
          agent={agent}
          node={previewNode}
          canWrite={activeSection?.canWrite ?? false}
          onClose={actions.closePreview}
        />
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function findNode(nodes: FileNode[], path: string): FileNode | null {
  for (const n of nodes) {
    if (n.path === path) return n
    if (n.type === 'dir' && n.children && path.startsWith(n.path + '/')) {
      const found = findNode(n.children, path)
      if (found) return found
    }
  }
  return null
}

/** Files at/under `node` too large for the Recover bin (no undo copy). */
function countBinSkipped(node: FileNode, cap: number): number {
  if (node.type !== 'dir') return (node.size ?? 0) > cap ? 1 : 0
  let total = 0
  for (const c of node.children ?? []) total += countBinSkipped(c, cap)
  return total
}

function countDescendants(node: FileNode): number {
  if (!node.children) return 0
  let total = node.children.length
  for (const c of node.children) {
    if (c.type === 'dir') total += countDescendants(c)
  }
  return total
}
