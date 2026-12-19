/** A block of text as it is, its lines kept: a tool's input or output, a
 *  difference. `tone` colours a removed or an added side. A block scrolls
 *  inside itself past a height, unless it is drawn `whole` (in a dialog that
 *  scrolls as a whole). */
export default function Pre({ children, tone, whole = false }: {
  children: React.ReactNode
  tone?: 'removed' | 'added'
  whole?: boolean
}) {
  const colours = tone === 'removed'
    ? 'bg-status-danger-bg text-status-danger-fg'
    : tone === 'added'
      ? 'bg-status-success-bg text-status-success-fg'
      : 'bg-surface-sunken'
  const height = whole ? '' : tone ? ' max-h-60 overflow-y-auto' : ' max-h-80 overflow-y-auto'
  return <pre className={`whitespace-pre-wrap rounded-sm px-2 py-1.5 ${colours}${height}`}>{children}</pre>
}
