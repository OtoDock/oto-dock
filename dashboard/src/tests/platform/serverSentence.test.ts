// The door a server's text passes on its way to a screen: a capital and a
// full stop where they are missing, and nothing else, ever.
import { describe, expect, it } from 'vitest'

import { detailSentence, serverSentence } from '@/lib/http/serverSentence'

describe('serverSentence gives a text its capital and its full stop', () => {
  it.each([
    ['Chat not found', 'Chat not found.'],
    ['no such chat', 'No such chat.'],
    ['Access denied', 'Access denied.'],
    ["the app's folder is missing", "The app's folder is missing."],
    ['an admin capped share expiry at 30 days', 'An admin capped share expiry at 30 days.'],
    ['Could not start the sign-in', 'Could not start the sign-in.'],
    ['This folder is read-only', 'This folder is read-only.'],
    ['first, pick a chat', 'First, pick a chat.'],
    ['The file is over 5 MB', 'The file is over 5 MB.'],
    ["Manager role required for this agent", 'Manager role required for this agent.'],
    ['Δεν βρέθηκε η συνομιλία', 'Δεν βρέθηκε η συνομιλία.'],
    ['The chat is busy. Try again', 'The chat is busy. Try again.'],
  ])('%s', (said, shown) => expect(serverSentence(said)).toBe(shown))
})

describe('serverSentence never harms a text', () => {
  it.each([
    // Right as it is, one sentence or several.
    'Chat not found.', 'The chat is busy. Try again.', 'Is it on?', 'It stopped!', 'Wait…',
    // A code a program matches.
    'slug_taken', 'unavailable', 'Forbidden', '', ' slug_taken ',
    // A first word that keeps its spelling.
    'app.json: declare feeds as actions.', 'session_id is required.', 'workspace/a.md is too large.',
    'npm install failed.', 'macOS is needed.', 'display-mcp is off.', '2 files are left.', 'user@example.com is taken.',
    '"notes" is taken.', '`notes` is taken.', "'slug' is taken.",
    // A last word or mark that takes nothing after it.
    'Open https://otodock.io/docs', 'Saved as reports/week.md', 'Set OTODOCK_PUBLIC_URL', 'It needs client_id',
    'The address is 192.168.1.10', 'The version is 2.0.0', 'At most 40', 'These are left:', 'One of: "a", "b"',
    'Give a name (at most 40 letters)', 'It listens on localhost:8400', 'Not installed: display-mcp', 'Ask user@example.com',
    'Write it as fileName', 'The list is [a, b]', 'Nothing here —', 'It ends with a comma,', 'It ran `npm ci`',
    // No sentence.
    '{"error": "x y"}', '<html>Bad gateway</html>', '[1, 2] is no list', 'line one\nline two',
    '⚠ The engine reported an error.',
  ])('%s', (said) => expect(serverSentence(said)).toBe(said))

  it('gives a text its first word or its end alone when the other takes nothing', () => {
    expect(serverSentence('the address is 192.168.1.10')).toBe('The address is 192.168.1.10')
    expect(serverSentence('client_id is missing')).toBe('client_id is missing.')
    expect(serverSentence('give a name (at most 40 letters)')).toBe('Give a name (at most 40 letters)')
  })

  it('changes nothing the second time', () => {
    for (const said of ['no such chat', 'Chat not found', 'the address is 10.0.0.1', 'npm install failed']) {
      const once = serverSentence(said)
      expect(serverSentence(once)).toBe(once)
    }
  })
})

describe('detailSentence', () => {
  it('reads a sentence, or the message of an object', () => {
    expect(detailSentence('no such chat')).toBe('No such chat.')
    expect(detailSentence({ code: 'slug_taken', message: 'that name is taken' })).toBe('That name is taken.')
  })

  it('reads nothing where there are no words for a person', () => {
    for (const detail of ['', 'Internal Server Error', null, undefined, 3, [{ msg: 'field required' }], { code: 'x' }, { message: 3 }]) {
      expect(detailSentence(detail)).toBe('')
    }
  })
})
