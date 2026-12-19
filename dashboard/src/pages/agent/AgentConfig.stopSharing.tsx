import type { Dispatch, SetStateAction } from 'react'
import type { KnowledgeLibrary } from '../../api/agents'
import StrongConfirmModal from '../../components/StrongConfirmModal'

interface StopSharingDialogProps {
  name: string | undefined
  setUnshareTarget: Dispatch<SetStateAction<KnowledgeLibrary | null>>
  unshareLibrary: (subdir: string) => void
  unshareTarget: KnowledgeLibrary | null
}

/** The confirmation before a shared library with agents attached stops being shared. */
export function StopSharingDialog({ name, setUnshareTarget, unshareLibrary, unshareTarget }: StopSharingDialogProps) {
  return (
    <>
      {/* Un-promote confirmation — only when consumers are attached: the
          server detaches them all and tears their mirror subtrees down
          (sibling libraries are untouched; v1 warns, never blocks). */}
      {unshareTarget && (
        <StrongConfirmModal
          title={`Stop sharing "${unshareTarget.name || name}"?`}
          description={
            <>
              Un-sharing this library
              {unshareTarget.subdir ? <> (<span className="font-mono">{unshareTarget.subdir}/</span>)</> : null}
              {' '}detaches every attached agent and removes their mirrors:{' '}
              <strong>
                {unshareTarget.consumers.map((c) => c.consumer_agent).join(', ')}
              </strong>
              . Their sessions lose the shared folder at next start.
            </>
          }
          confirmWord="CONFIRM"
          confirmLabel="Stop sharing"
          onCancel={() => setUnshareTarget(null)}
          onConfirm={() => {
            unshareLibrary(unshareTarget.subdir)
            setUnshareTarget(null)
          }}
        />
      )}
    </>
  )
}
