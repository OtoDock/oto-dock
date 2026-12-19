import { Fragment, type Dispatch, type RefObject, type SetStateAction } from 'react'
import type { KnowledgeLibrary, KnowledgeLibrarySummary, useAttachKnowledgeLibrary, useDetachKnowledgeLibrary, useKnowledgeAttachments } from '../../api/agents'
import type { knowledgeFolders } from '../../lib/layout/knowledgeFolders'
import InvokedForm from '../../components/common/InvokedForm'
import FolderTree from '../../components/common/FolderTree'
import Button from '../../components/ui/Button'
import { Input, Select } from '../../components/ui/Field'
import InfoTip from '../../components/ui/InfoTip'
import { SaveState } from '../../components/ui/SettingsControls'
import type { SaveStatus, useSaveState } from '../../hooks/useSaveState'
import { CARD } from '../../components/ui/classes'
import { libKey, libMountPath } from './AgentConfig.libraries'

interface SharedKnowledgeCardProps {
  attachKnowledgeLibrary: ReturnType<typeof useAttachKnowledgeLibrary>
  attachPick: string
  attachWritable: boolean
  attachableLibraries: KnowledgeLibrarySummary[]
  attachmentWritable: Record<string, boolean>
  canMutateKnowledge: boolean
  closeShareForm: () => void
  detachKnowledgeLibrary: ReturnType<typeof useDetachKnowledgeLibrary>
  knowledgeData: ReturnType<typeof useKnowledgeAttachments>['data']
  libraryNameDraft: string
  librarySubdirDraft: string
  name: string | undefined
  renamingSubdir: string | null
  run: ReturnType<typeof useSaveState>['run']
  setAttachPick: Dispatch<SetStateAction<string>>
  setAttachWritable: Dispatch<SetStateAction<boolean>>
  setAttachmentWritable: Dispatch<SetStateAction<Record<string, boolean>>>
  setLibraryNameDraft: Dispatch<SetStateAction<string>>
  setLibrarySubdirDraft: Dispatch<SetStateAction<string>>
  setRenamingSubdir: Dispatch<SetStateAction<string | null>>
  setShareError: Dispatch<SetStateAction<string>>
  setShareFormOpen: Dispatch<SetStateAction<boolean>>
  setUnshareTarget: Dispatch<SetStateAction<KnowledgeLibrary | null>>
  shareButtonRef: RefObject<HTMLButtonElement | null>
  shareError: string
  shareFolders: ReturnType<typeof knowledgeFolders>
  shareFormOpen: boolean
  shareLibrary: (subdir: string, libraryName: string, close: (setClosed: () => void) => void) => void
  shareOverlap: (path: string) => string | null
  stateOf: (key: string) => SaveStatus
  unshareLibrary: (subdir: string) => void
}

/** The agent's knowledge shared as libraries, and the libraries of other agents attached to it: a card of the page. */
export function SharedKnowledgeCard({ attachKnowledgeLibrary, attachPick, attachWritable, attachableLibraries, attachmentWritable, canMutateKnowledge, closeShareForm, detachKnowledgeLibrary, knowledgeData, libraryNameDraft, librarySubdirDraft, name, renamingSubdir, run, setAttachPick, setAttachWritable, setAttachmentWritable, setLibraryNameDraft, setLibrarySubdirDraft, setRenamingSubdir, setShareError, setShareFormOpen, setUnshareTarget, shareButtonRef, shareError, shareFolders, shareFormOpen, shareLibrary, shareOverlap, stateOf, unshareLibrary }: SharedKnowledgeCardProps) {
  const shareForm = shareFormOpen && (
    <InvokedForm onCancel={closeShareForm} fallback={shareButtonRef} className="flex flex-col gap-2">
      {(close) => (
        <>
          {renamingSubdir !== null ? (
            // Rename keeps the (source, subdir) identity — show the
            // locked folder instead of the picker.
            <div className="px-3 py-1.5 text-sm font-mono rounded-control bg-surface-muted text-secondary">
              {renamingSubdir ? `knowledge/${renamingSubdir}/` : 'The whole knowledge/ folder'}
            </div>
          ) : (
            // Folder picker: the agent's knowledge tree, browsed and picked
            // like the workspace list.
            <FolderTree
              label="Library subfolder"
              rows={[{ path: '', depth: 0 }, ...shareFolders]}
              rootLabel="Whole knowledge folder"
              selected={(path) => librarySubdirDraft === path}
              onPick={setLibrarySubdirDraft}
              refusal={(path) => {
                const overlap = shareOverlap(path)
                return overlap ? `Overlaps the shared library “${overlap}”` : null
              }}
              tag={(path) => (shareOverlap(path) ? 'shared' : null)}
            />
          )}
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
            <Input
              value={libraryNameDraft}
              maxLength={64}
              onChange={(e) => setLibraryNameDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && libraryNameDraft.trim()
                    && (renamingSubdir !== null || !shareOverlap(librarySubdirDraft))) {
                  shareLibrary(librarySubdirDraft.trim().replace(/^\/+|\/+$/g, ''), libraryNameDraft.trim(), close)
                }
              }}
              placeholder="Name this library, e.g. Brand Guidelines"
              aria-label="Library name"
              className="flex-1"
            />
            <div className="flex gap-2">
              <Button
                variant="primary" size="xs"
                onClick={() => shareLibrary(librarySubdirDraft.trim().replace(/^\/+|\/+$/g, ''), libraryNameDraft.trim(), close)}
                disabled={!libraryNameDraft.trim()
                  || (renamingSubdir === null && shareOverlap(librarySubdirDraft) !== null)}
              >
                {renamingSubdir !== null ? 'Rename' : 'Share'}
              </Button>
              <Button size="xs" onClick={() => close(closeShareForm)}>
                Cancel
              </Button>
            </div>
          </div>
          {shareError && (
            <p className="text-xs text-status-danger-fg">{shareError}</p>
          )}
        </>
      )}
    </InvokedForm>
  )

  return (
    <>
      {/* Shared knowledge — promote this agent's knowledge folder as an
          installation-wide library and/or attach other agents' libraries.
          Wiring is platform-role territory (admins + creators; backend 403s
          everyone else); per-agent managers see the state read-only. The GET
          is manager-tier, so the card is hidden-not-rejected below manager. */}
      {knowledgeData && (
        <div className={`${CARD} p-4`}>
          <div className="flex items-center justify-between mb-4">
            <div>
              <p className="text-xs font-semibold text-secondary uppercase">
                Shared Knowledge
                <span className="normal-case tracking-normal"><SaveState state={stateOf('knowledge')} /></span>
              </p>
              <p className="text-xs text-tertiary mt-0.5">
                Libraries mirror into <span className="font-mono">knowledge/shared/&lt;source&gt;/&lt;folder&gt;/</span> on
                attached agents. Read-only mirrors are edited on the source agent.
              </p>
            </div>
          </div>
          <div className="divide-y divide-subtle [&>*]:py-4 [&>*:first-child]:pt-0 [&>*:last-child]:pb-0">
            {/* Source half — libraries this agent shares (whole folder or
                disjoint knowledge subfolders, each independent). */}
            <div className="flex flex-col gap-2">
              <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
                <div>
                  <p className="text-sm font-medium text-primary">
                    Shared libraries
                    <InfoTip label="Shared libraries">
                      Share this agent's knowledge folder, or some of its subfolders, for other agents to attach
                    </InfoTip>
                  </p>
                </div>
                {canMutateKnowledge && !shareFormOpen && (
                  <Button
                    ref={shareButtonRef} size="xs" className="self-start sm:self-auto"
                    onClick={() => {
                      setLibraryNameDraft('')
                      setLibrarySubdirDraft('')
                      setRenamingSubdir(null)
                      setShareError('')
                      setShareFormOpen(true)
                    }}
                  >
                    Share a folder…
                  </Button>
                )}
              </div>
              {knowledgeData.libraries.length === 0 && !shareFormOpen && (
                <p className="text-xs text-tertiary">Nothing shared yet.</p>
              )}
              {renamingSubdir === null && shareForm}
              {knowledgeData.libraries.map((lib) => (
                <Fragment key={lib.subdir}>
                  <div className="flex items-center gap-2 rounded-card border border-subtle px-3 py-2">
                    <span className="flex-1 min-w-0 truncate">
                      <span className="text-sm text-primary">{lib.name || name}</span>
                      <span className="text-xs font-mono text-tertiary"> · {lib.subdir ? `${lib.subdir}/` : 'whole folder'}</span>
                    </span>
                    {lib.consumers.length > 0 ? (
                      <span className="hidden sm:flex flex-wrap gap-1.5">
                        {lib.consumers.map((c) => (
                          <span
                            key={c.consumer_agent}
                            className="text-3xs font-semibold px-1.5 py-0.5 rounded-sm bg-surface-muted text-secondary"
                          >
                            {c.consumer_agent} ({c.writable ? 'RW' : 'RO'})
                          </span>
                        ))}
                      </span>
                    ) : (
                      <span className="hidden sm:inline text-xs text-tertiary">No consumers</span>
                    )}
                    {canMutateKnowledge && (
                      <>
                        <button
                          type="button"
                          aria-label={`Rename library ${lib.subdir || 'root'}`}
                          title="Rename this library. Its bulletin file follows the name."
                          onClick={() => {
                            setLibraryNameDraft(lib.name)
                            setLibrarySubdirDraft(lib.subdir)
                            setRenamingSubdir(lib.subdir)
                            setShareError('')
                            setShareFormOpen(true)
                          }}
                          className="shrink-0 p-1 rounded-sm text-tertiary hover:text-primary hover:bg-surface-hover transition-colors cursor-pointer"
                        >
                          <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M11 5H6a2 2 0 00-2 2v11a2 2 0 002 2h11a2 2 0 002-2v-5m-1.414-9.414a2 2 0 112.828 2.828L11.828 15H9v-2.828l8.586-8.586z" />
                          </svg>
                        </button>
                        <button
                          type="button"
                          aria-label={`Unshare library ${lib.subdir || 'root'}`}
                          title="Stop sharing this library"
                          onClick={() => {
                            if (lib.consumers.length > 0) setUnshareTarget(lib)
                            else unshareLibrary(lib.subdir)
                          }}
                          className="shrink-0 p-1 rounded-sm text-tertiary hover:text-status-danger-fg hover:bg-status-danger-bg transition-colors cursor-pointer"
                        >
                          <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
                          </svg>
                        </button>
                      </>
                    )}
                  </div>
                  {renamingSubdir === lib.subdir && shareForm}
                </Fragment>
              ))}
            </div>

            {/* Consumer half — libraries attached to this agent */}
            <div className="flex flex-col gap-2">
              <div>
                <p className="text-sm font-medium text-primary">
                  Attached libraries
                  <InfoTip label="Attached libraries">Shared knowledge this agent can read or write</InfoTip>
                </p>
              </div>
              {knowledgeData.attachments.length === 0 && (
                <p className="text-xs text-tertiary">No libraries attached.</p>
              )}
              {knowledgeData.attachments.map((a) => {
                const key = libKey(a.source_agent, a.subdir)
                const writable = attachmentWritable[key] ?? a.writable
                return (
                  <div key={key} className="flex items-center gap-2 rounded-card border border-subtle px-3 py-2">
                    {/* Label first, mount path second — libraries shared
                        before names existed fall back to the agent slug. */}
                    <span className="flex-1 min-w-0 truncate">
                      <span className="text-sm text-primary">{a.name || a.source_agent}</span>
                      <span className="text-xs font-mono text-tertiary"> · {libMountPath(a.source_agent, a.subdir)}</span>
                    </span>
                    {canMutateKnowledge ? (
                      <>
                        <button
                          type="button"
                          aria-label={`Writable ${a.source_agent}${a.subdir ? ` ${a.subdir}` : ''}`}
                          title={writable
                            ? 'Writable. This agent edits the shared library directly. Click for read-only.'
                            : 'Read-only. The library is edited on its source agent. Click to make writable.'}
                          onClick={() => {
                            const next = !writable
                            setAttachmentWritable({ ...attachmentWritable, [key]: next })
                            void run(`knowledge:${key}`, () => attachKnowledgeLibrary.mutateAsync(
                              { agent: name!, source_agent: a.source_agent, subdir: a.subdir, writable: next },
                            ), {
                              failTitle: 'The library access was not changed',
                              // Back to the server's truth.
                              revert: () => setAttachmentWritable(Object.fromEntries(
                                knowledgeData.attachments.map((x) => [libKey(x.source_agent, x.subdir), x.writable]),
                              )),
                            })
                          }}
                          className={`shrink-0 px-1.5 py-0.5 rounded-sm text-3xs font-semibold border transition-colors cursor-pointer ${
                            writable
                              ? 'border-action bg-action text-action-fg'
                              : 'border-default text-secondary hover:bg-surface-hover'
                          }`}
                        >
                          {writable ? 'RW' : 'RO'}
                        </button>
                        <button
                          type="button"
                          aria-label={`Detach ${a.source_agent}${a.subdir ? ` ${a.subdir}` : ''}`}
                          title="Detach this library and remove its mirror"
                          onClick={() => {
                            void run(`knowledge:${key}`, () => detachKnowledgeLibrary.mutateAsync(
                              { agent: name!, source: a.source_agent, subdir: a.subdir },
                            ), { failTitle: 'The library was not detached' })
                          }}
                          className="shrink-0 p-1 rounded-sm text-tertiary hover:text-status-danger-fg hover:bg-status-danger-bg transition-colors cursor-pointer"
                        >
                          <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
                          </svg>
                        </button>
                      </>
                    ) : (
                      <span className="shrink-0 px-1.5 py-0.5 rounded-sm text-3xs font-semibold bg-surface-muted text-secondary">
                        {writable ? 'RW' : 'RO'}
                      </span>
                    )}
                  </div>
                )
              })}
              {canMutateKnowledge && attachableLibraries.length > 0 && (
                <div className="flex flex-wrap items-center gap-2">
                  {/* Mobile: full-width + min-w-0 so long library labels
                      ellipsize inside the card instead of widening it. */}
                  <Select
                    aria-label="Attach library"
                    value={attachPick}
                    onChange={(e) => setAttachPick(e.target.value)}
                    className="sm:w-auto sm:max-w-xs"
                  >
                    <option value="">Attach library…</option>
                    {attachableLibraries.map((l) => (
                      <option key={libKey(l.source_agent, l.subdir)} value={JSON.stringify([l.source_agent, l.subdir])}>
                        {(l.name ? `${l.name} · ` : '') + l.source_agent + (l.subdir ? `/${l.subdir}` : '')}
                      </option>
                    ))}
                  </Select>
                  <label className="flex items-center gap-1.5 text-xs text-secondary cursor-pointer">
                    <input
                      type="checkbox"
                      checked={attachWritable}
                      onChange={(e) => setAttachWritable(e.target.checked)}
                      className="accent-action"
                    />
                    Writable
                  </label>
                  <Button
                    disabled={!attachPick}
                    onClick={() => {
                      const [pickSource, pickSubdir] = JSON.parse(attachPick) as [string, string]
                      void run(`knowledge:${libKey(pickSource, pickSubdir)}`, () => attachKnowledgeLibrary.mutateAsync(
                        { agent: name!, source_agent: pickSource, subdir: pickSubdir, writable: attachWritable },
                      ).then(() => {
                        setAttachPick('')
                        setAttachWritable(false)
                      }), { failTitle: 'The library was not attached' })
                    }}
                  >
                    Attach
                  </Button>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </>
  )
}
