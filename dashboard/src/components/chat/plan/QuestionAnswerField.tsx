// A question card's free answer: a box one line high that grows with its text
// to MAX_ROWS lines, then scrolls (the composer's line arithmetic, `rowsPx`),
// with the composer's own dictation button (`VoiceControl` without a voice
// conversation, over `useDictationDraft`: a hold picks the language) for a
// signed-in person who may answer, where dictation is available. A tap in the
// box stops the dictation and keeps its words, as in the composer. The
// dictation belongs to the question it started on: another key (the next
// tab) or a stop signal (the card's Submit) closes the microphone and drops
// its tail.

import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useAuth } from '../../../contexts/AuthContext'
import { rowsPx } from '../../../hooks/useComposerHeight'
import { useDictationDraft } from '../../../hooks/useDictationDraft'
import { VoiceControl } from '../VoiceControl'

const MAX_ROWS = 6

export default function QuestionAnswerField({ value, onChange, placeholder, fieldKey, stopSignal, micLocked = false, micDisabled = false }: {
  value: string
  onChange: (text: string) => void
  placeholder: string
  /** The question this answer belongs to (the request and the tab). */
  fieldKey: string
  /** Bumped by the card's Submit. */
  stopSignal: number
  /** The person may not send in this chat now (the composer's lock). */
  micLocked?: boolean
  /** The connection dropped: the button takes no tap, a dictation goes on. */
  micDisabled?: boolean
}) {
  const { user } = useAuth()
  const boxRef = useRef<HTMLTextAreaElement>(null)
  const valueRef = useRef(value)
  const keyRef = useRef(fieldKey)
  const [sentenceSlot, setSentenceSlot] = useState<HTMLDivElement | null>(null)
  const [interrupts, setInterrupts] = useState(0)
  useLayoutEffect(() => {
    valueRef.current = value
    keyRef.current = fieldKey
  })

  const fit = () => {
    const ta = boxRef.current
    if (!ta) return
    ta.style.height = 'auto'
    const cap = rowsPx(ta, MAX_ROWS)
    ta.style.height = `${Math.min(ta.scrollHeight, cap)}px`
    ta.style.overflowY = ta.scrollHeight > cap ? 'auto' : 'hidden'
  }
  useLayoutEffect(fit, [value])

  // A dictation's last words that land after the field left (a Submit) are
  // dropped: the card would show them again if the answer came back.
  const mounted = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const placeWords = (text: string) => { if (mounted.current) onChange(text) }
  const dict = useDictationDraft({ valueRef, draftKeyRef: keyRef, setText: placeWords, onStart: () => {}, afterChange: fit })
  const dictRef = useRef(dict)
  useEffect(() => { dictRef.current = dict })

  // A new question or a Submit closes the microphone and drops its tail.
  const [ended, setEnded] = useState({ fieldKey, stopSignal, n: 0 })
  if (ended.fieldKey !== fieldKey || ended.stopSignal !== stopSignal) {
    setEnded({ fieldKey, stopSignal, n: ended.n + 1 })
  }
  useEffect(() => {
    if (ended.n) dictRef.current.reset(true)
  }, [ended.n])

  return (
    <div className="mt-2">
      <div className="flex items-end gap-1 rounded-control border border-strong bg-surface-card
                      focus-within:ring-2 focus-within:ring-focus-ring focus-within:border-transparent">
        <textarea
          ref={boxRef}
          rows={1}
          value={value}
          onChange={(e) => {
            dict.rebaseline(e.target.value)
            onChange(e.target.value)
          }}
          onFocus={() => setInterrupts((n) => n + 1)}
          placeholder={placeholder}
          aria-label="Your answer"
          className="flex-1 min-w-0 resize-none bg-transparent px-3 py-1.5 text-sm text-primary
                     placeholder:text-tertiary focus:outline-hidden"
        />
        {user && !micLocked && (
          <VoiceControl
            onDictateInterim={dict.showInterim}
            onDictateFinal={dict.appendTranscript}
            onDictateReplace={dict.replaceTranscript}
            onDictateActive={dict.onMicActive}
            interruptSignal={interrupts}
            discardSignal={ended.n}
            disabled={micDisabled}
            sentenceSlot={sentenceSlot}
          />
        )}
      </div>
      <div ref={setSentenceSlot} className="mt-1" />
    </div>
  )
}
