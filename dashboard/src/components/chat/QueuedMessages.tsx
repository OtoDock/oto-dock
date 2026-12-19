import type { QueuedMessage } from '../../store/types'
import { QUEUE_WAITING } from '../../api/wireEvents'
import { CARD_WORDS } from '../../lib/kinds/card'
import { FILE_ICON_PATH, FOLDER_ICON_PATH } from './media/attachmentIcons'

/** The chips of a queued or held message, from the meta the frame carried:
 * the saved photos through the agent files URL (the same URL the history
 * bubbles use) and one badge per file. */
export function QueuedAttachments({ item, agentName }: { item: QueuedMessage; agentName?: string }) {
  const images = (item.images ?? []).filter(i => i.path)
  const files = item.files ?? []
  if (!images.length && !files.length) return null
  return (
    <div className="flex flex-col gap-1 mb-1" data-testid="queued-attachments">
      {images.length > 0 && (
        <div className="flex gap-2 flex-wrap">
          {images.map((img, i) => (
            agentName ? (
              <img
                key={`qi-${i}`}
                src={`/v1/agents/${agentName}/files/${encodeURI(img.path!)}`}
                alt={img.name}
                className="w-14 h-14 rounded-card object-cover border border-subtle"
              />
            ) : (
              <span key={`qi-${i}`} className="text-xs text-secondary">{img.name}</span>
            )
          ))}
        </div>
      )}
      {files.map((f, i) => (
        <div key={`qf-${i}`} className="flex items-center gap-1.5 text-xs text-secondary bg-surface-card rounded-control px-2.5 py-1.5 w-fit">
          <svg className="w-3.5 h-3.5 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2}
                  d={f.folder ? FOLDER_ICON_PATH : FILE_ICON_PATH} />
          </svg>
          <span className="truncate max-w-[200px]">{f.name}</span>
        </div>
      ))}
    </div>
  )
}

interface Props {
  items: QueuedMessage[]
  agentName?: string
  onCancel?: (index: number) => void
  mayCancel?: (item: QueuedMessage) => boolean
}

/** A chat's waiting messages, each a chip: its photos and files, its text,
 * "queued", what it waits for besides a free turn (`QUEUE_WAITING`), and its
 * cancel. The conversation view and the terminal view draw the same chips
 * from the same queue. */
export default function QueuedMessages({ items, agentName, onCancel, mayCancel }: Props) {
  return (
    <div className="space-y-2">
      {items.map((item, i) => (
        <div key={item.queueId ?? `q-${i}`} className="flex justify-end">
          <div className="max-w-[85%] rounded-card px-4 py-3 bg-action-subtle text-primary border border-dashed border-action relative group">
            <QueuedAttachments item={item} agentName={agentName} />
            {item.text && <p className="text-sm whitespace-pre-wrap">{item.text}</p>}
            <span className="text-xs text-secondary">queued</span>
            {item.waiting && (
              <p className="text-xs text-secondary mt-1" data-testid="queued-waiting">
                {item.waiting === QUEUE_WAITING.TERMINAL
                  ? "A teammate's terminal is open on this chat. Your message goes out when it closes."
                  : item.waiting === QUEUE_WAITING.MACHINE
                    ? 'The machine running this chat is not answering. Your message goes out when it does.'
                    : item.waiting === QUEUE_WAITING.UPDATING
                      ? 'OtoDock is updating. Your message goes out when it is back.'
                      : 'The machine running this chat is reconnecting. Your message goes out if it is back within a day.'}
              </p>
            )}
            {item.card && <span className="ml-2 text-xs text-secondary" data-testid="queued-from-card">{CARD_WORDS.fromCard}</span>}
            {onCancel && !item.card && (mayCancel?.(item) ?? true) && (
              // Shown on a touch screen (no hover there), on hover
              // with a mouse; a 32 px target. A card's answer is not
              // taken back: its chip has no cancel.
              <button
                onClick={() => onCancel(i)}
                aria-label="Cancel queued message"
                title="Cancel"
                data-testid="cancel-queued"
                className="absolute -top-3 -right-3 w-8 h-8 rounded-full bg-status-danger-fill text-on-solid text-xs
                           flex items-center justify-center transition-opacity
                           [@media(hover:hover)]:opacity-0 [@media(hover:hover)]:group-hover:opacity-100
                           focus-visible:opacity-100"
              >
                &#10005;
              </button>
            )}
          </div>
        </div>
      ))}
    </div>
  )
}
