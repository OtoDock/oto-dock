// An approved app button's note the running turn took (row 33): its stored
// row is marked steered and its chip stays inside that turn's bubble, where
// a note that waited for the turn's end opens a turn of its own.
import { describe, it, expect } from 'vitest'

import { dbMessagesToDisplay } from '@/lib/messageBlocks'
import type { DbMessageRow } from '@/api/wireEvents'

const NOTE = { type: 'app_action', app_id: 'a1', slug: 'brief', title: 'Brief', action_id: 'ask', label: 'Ask', prompt: 'Analyze May for me' }

function row(id: number, role: string, content: string, eventType = '', eventData?: object): DbMessageRow {
  return { id, role, content, event_type: eventType, event_data: eventData ? JSON.stringify(eventData) : '', created_at: '2026-11-30T10:00:00Z' } as DbMessageRow
}

function turn(note: object) {
  return dbMessagesToDisplay([
    row(1, 'user', 'Check the brief'),
    row(2, 'assistant', 'Reading the brief.'),
    row(3, 'event', '', 'app_action', note),
    row(4, 'assistant', 'And May too.'),
  ], [])
}

describe("an app's note in the history", () => {
  it('a steered note stays inside the running turn', () => {
    const messages = turn({ ...NOTE, steered: true })
    expect(messages.map((m) => m.role)).toEqual(['user', 'assistant'])
    expect(messages[1].blocks.map((b) => b.type)).toEqual(['text', 'app_action', 'text'])
  })

  it('a note that waited for the turn to end opens a turn of its own', () => {
    const messages = turn(NOTE)
    expect(messages.map((m) => m.role)).toEqual(['user', 'assistant', 'assistant'])
    expect(messages[2].blocks.map((b) => b.type)).toEqual(['app_action', 'text'])
  })
})
