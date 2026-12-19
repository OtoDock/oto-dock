// The longest a dictation through the platform's speech provider runs: the
// audio setting `chat_stt_max_seconds`, stored in seconds, shown in minutes.
// The server checks the same bounds on save, holds a stored value outside
// them to the nearest bound when a dictation starts, and runs 15 minutes when
// nothing is stored. The field shows the limit that applies, and says a value
// is out of range only when the person typed it. Nothing ends a dictation on
// silence (the microphone sends audio while it is open), so this is the only
// end of one left running.

import { useState } from 'react'
import { useAudioSettings, useSaveAudioSettings, type AudioSettings } from '../../api/audio'
import { Input } from '../ui/Field'
import { SettingRow } from '../ui/SettingsControls'
import { useSaveState } from '../../hooks/useSaveState'

const MIN_MINUTES = 1
const MAX_MINUTES = 60
const DEFAULT_MINUTES = 15

const OUT_OF_RANGE = `Enter whole minutes from ${MIN_MINUTES} to ${MAX_MINUTES}.`

/** The limit that applies, in minutes: the stored seconds held to the
 *  bounds, whole, or to one decimal for seconds that are no whole minutes
 *  (a value set through the API). */
function minutesOf(seconds: string | undefined): string {
  const n = Number(seconds)
  if (!seconds?.trim() || !Number.isFinite(n) || n <= 0) return String(DEFAULT_MINUTES)
  const applied = Math.min(Math.max(n, MIN_MINUTES * 60), MAX_MINUTES * 60)
  return String(Math.round(applied / 6) / 10)
}

export function DictationLimitRow() {
  const { data: settings, isLoading } = useAudioSettings()
  const save = useSaveAudioSettings()
  const { stateOf, run } = useSaveState()
  // The typed text shows for as long as the server's copy is the one it was
  // typed over: a save's refetch, or a save that fails, returns to the
  // server's value.
  const [draft, setDraft] = useState<{ text: string; over: AudioSettings | undefined } | null>(null)
  const stored = minutesOf(settings?.chat_stt_max_seconds)
  const typed = !!draft && draft.over === settings
  const text = typed ? draft.text : stored
  const minutes = Number(text)
  const valid = !typed || (/^\s*\d+\s*$/.test(text) && minutes >= MIN_MINUTES && minutes <= MAX_MINUTES)

  const commit = () => {
    if (!typed || text.trim() === stored || !valid) return
    void run('dictation_limit', () => save.mutateAsync({ chat_stt_max_seconds: String(minutes * 60) }), {
      failTitle: 'The dictation limit was not saved',
      revert: () => setDraft(null),
    })
  }

  return (
    <div className="space-y-1">
      <SettingRow
        label="Dictation limit"
        htmlFor="dictation-limit"
        description={`Minutes, from ${MIN_MINUTES} to ${MAX_MINUTES}. ${DEFAULT_MINUTES} by default.`}
        save={stateOf('dictation_limit')}
        info={<>
          The longest a dictation through the speech provider runs. Nothing ends a dictation on silence, so this
          limit is the only end of one left running. With Automatic language, the extra
          listening that picks the language counts too, so a dictation can stop sooner. At the limit the
          dictation stops and keeps what it heard. The person is told 20 seconds before.
        </>}
      >
        <Input
          id="dictation-limit"
          type="number"
          inputMode="numeric"
          min={MIN_MINUTES}
          max={MAX_MINUTES}
          step={1}
          value={text}
          disabled={isLoading}
          invalid={!valid}
          onChange={(e) => setDraft({ text: e.target.value, over: settings })}
          onBlur={commit}
          onKeyDown={(e) => { if (e.key === 'Enter') commit() }}
          className="max-w-20 text-right"
        />
      </SettingRow>
      {!valid && <p role="alert" className="text-xs text-status-danger-fg">{OUT_OF_RANGE}</p>}
    </div>
  )
}
