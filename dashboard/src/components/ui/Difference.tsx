import { useId } from 'react'
import Pre from './Pre'

/** One piece of a difference as the server sends it: unchanged, removed
 *  or added lines in their order, a gap between changes far apart, and the
 *  count of lines left out of a long one. */
export interface DifferenceChunk {
  kind: 'same' | 'removed' | 'added' | 'gap' | 'more'
  lines: string[]
  count?: number
}

const LABEL: Record<string, string> = { same: 'Unchanged', removed: 'Removed', added: 'Added' }
// A changed block's word over it, in its own tone: a person who does not
// tell red from green reads which side it is.
const WORD_TONE: Record<string, string> = { removed: 'text-status-danger-fg', added: 'text-status-success-fg' }

/** "And 12 more lines." under a long difference. */
function moreLines(count: number): string {
  return `And ${count} more lines.`
}

/** A difference of two texts as a person reads it: removed and added lines
 *  in the tones an edit's lines take in a tool's step (`Pre`), each changed
 *  block under its word ("Removed", "Added", which also names its group),
 *  with a few unchanged lines around them, and no programmer's diff marks.
 *  `whole` draws every block at its full height. */
export default function Difference({ chunks, whole = false }: { chunks: DifferenceChunk[]; whole?: boolean }) {
  const idBase = useId()
  return (
    <div className="space-y-1" data-testid="difference">
      {chunks.map((c, i) => {
        if (c.kind === 'gap') return <div key={i} className="px-2 text-tertiary" aria-hidden="true">…</div>
        if (c.kind === 'more') return <div key={i} className="px-2 text-tertiary">{moreLines(c.count ?? 0)}</div>
        const changed = c.kind === 'removed' || c.kind === 'added'
        const wordId = `${idBase}-${i}`
        return (
          <div key={i}>
            {changed && <p id={wordId} className={`text-2xs font-medium ${WORD_TONE[c.kind]}`}>{LABEL[c.kind]}</p>}
            <div role="group" aria-label={changed ? undefined : LABEL[c.kind]} aria-labelledby={changed ? wordId : undefined} data-kind={c.kind}>
              <Pre tone={changed ? c.kind as 'removed' | 'added' : undefined} whole={whole}>{c.lines.join('\n')}</Pre>
            </div>
          </div>
        )
      })}
    </div>
  )
}
