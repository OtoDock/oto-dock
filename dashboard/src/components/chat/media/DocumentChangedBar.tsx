import { BAR_KEPT, BAR_NOT_KEPT, BAR_OPEN_NEW, BAR_OVERWRITE, BAR_SAVE_OVERWRITE, BAR_SAYS, type ChangedBarState } from './documentChanged'

/** The bar of a document whose file is not the person's version: the editor
 * shows its own dialog, which no page can answer, so the bar says why, how
 * to keep theirs (the editor's Overwrite), whether the bin holds it, and
 * opens the file as it is now. */
export default function DocumentChangedBar({ state, onOpenNew }: { state: ChangedBarState; onOpenNew: () => void }) {
  return (
    <div role="status" className="flex flex-col gap-1 px-3 py-1.5 bg-status-warning-solid/95 text-on-solid text-xs">
      <div className="flex items-start justify-between gap-2">
        <span className="font-medium">{BAR_SAYS[state.why]}</span>
        <button onClick={onOpenNew} className="shrink-0 px-2 py-0.5 rounded-sm bg-surface-card/20 hover:bg-surface-card/30 font-medium">
          {BAR_OPEN_NEW}
        </button>
      </div>
      {state.why !== 'no_room' && <span>{state.refused ? BAR_OVERWRITE : BAR_SAVE_OVERWRITE}</span>}
      {state.refused && <span>{state.kept ? BAR_KEPT : BAR_NOT_KEPT}</span>}
    </div>
  )
}

/** A line under the bar that the person dismisses. */
export function DocumentNote({ text, onDismiss }: { text: string; onDismiss: () => void }) {
  return (
    <div role="status" className="flex items-center justify-between gap-2 border-t border-status-warning-border px-3 py-1.5 bg-status-warning-bg text-status-warning-fg text-xs">
      <span>{text}</span>
      <button onClick={onDismiss} className="shrink-0 px-2 py-0.5 rounded-control border border-current hover:underline font-medium">
        OK
      </button>
    </div>
  )
}
