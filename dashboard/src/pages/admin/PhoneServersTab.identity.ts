// Who a phone route's caller acts as, and where its PIN belongs: the words
// and the rules the route form and the routes table read.

import { type PhoneRoute, PHONE_INBOUND } from '../../api/phone'

// The modal's PIN intent: a value being set rides the route save as `pin`
// (the server stores it before any write); a removal goes to the write-only
// DELETE endpoint after the route saves. The value never enters `form`.
export type PinIntent = { dirty: boolean; enabled: boolean; value: string }

// The identities whose caller acts as someone (a platform user, the agent
// itself): an inbound route of theirs needs a PIN or an acknowledgement, and
// an outbound one may carry a PIN.
function actsAsSomeone(mode: string) {
  return mode === 'user' || mode === 'agent'
}

// Whether a saved form ends as a user-mode or agent-mode inbound route with
// no PIN: the state the server refuses without an explicit acknowledgement.
function endsWithoutPin(form: { identity_mode: string; direction: string }, pin: PinIntent, hasPin: boolean) {
  return actsAsSomeone(form.identity_mode) && form.direction === PHONE_INBOUND
    && !(pin.enabled && (pin.value !== '' || hasPin))
}

// Where a PIN belongs (the server's rule): every inbound route, and an
// outbound route tied to a platform user or run as the agent itself (the
// person who answers enters it before the agent speaks).
function pinAllowed(form: { identity_mode: string; direction: string }) {
  return form.direction === PHONE_INBOUND || actsAsSomeone(form.identity_mode)
}

// Who the caller IS on a route.
// `caller` never reaches a user's session (on a Shared-only agent the
// caller keeps their id and gets no folder of their own) and always
// runs as an external identity, with what a manager picked on the agent's
// External identities card; `user` runs the tied user's own session and
// `agent` the agent itself, the two modes that need a PIN.
// `hintWhenChosen`: the hint shows only while the option is picked.
// A Shared-only agent gives a caller no folder of their own: `caller` then
// reads CALLER_INFO_SHARED_ONLY.
const IDENTITY_OPTIONS: { value: PhoneRoute['identity_mode']; label: string; hint?: string; hintWhenChosen?: boolean; info: string }[] = [
  { value: 'caller', label: 'Per caller, recommended', info: 'Each phone number gets its own private notes and files. Each caller is an external identity and gets only the tools a manager picks in the agent\'s settings.' },
  { value: 'user', label: 'A platform user', hint: 'A call and the work it sets up never get more than manager rights.', info: 'Calls run as that user\'s own session, with their memory, schedules, meetings and delegation.' },
  { value: 'agent', label: 'The agent itself', hint: 'Callers act as the agent. They can read, change and remove what it remembers, and change its shared files. They can use its tools and accounts.', hintWhenChosen: true, info: 'Every call works in the agent\'s shared space, with its memory and its Notebook. An agent with no shared space cannot take these calls.' },
]

// What anyone who calls a line that answers as the agent can do while it
// has no PIN: the confirm before such a save, one sentence then one line
// each. The server refuses that save without it in the same words.
const AGENT_LINE_NO_PIN = 'Anyone who calls this line acts as the agent itself. They can:'
const AGENT_LINE_CAN = [
  'read, change and remove what the agent remembers',
  'hear its Notebook',
  'change its shared files',
  'use its tools, its accounts and the tools you ticked',
]

// What a tick adds to that list, one line a tool, in the server's words.
const AGENT_LINE_TICK_REACH: Record<string, string> = {
  'delegation-mcp': "read the agent's shared chats and write in them",
  'schedules-mcp': "read what the agent's tasks answered",
}

// What the ticked tools add, in the order the server lists them.
function agentLineReach(lineTools: string[]) {
  return Object.entries(AGENT_LINE_TICK_REACH).filter(([name]) => lineTools.includes(name)).map(([, said]) => said)
}

// The confirm's whole list for a line with these ticks.
function agentLineCan(lineTools: string[]) {
  return [...AGENT_LINE_CAN, ...agentLineReach(lineTools)]
}

const CALLER_INFO_SHARED_ONLY = 'Each caller is an external identity and gets only the tools a manager picks in the agent\'s settings.'

const IDENTITY_LABEL: Record<PhoneRoute['identity_mode'], string> = {
  caller: 'per caller', shared: 'shared', user: 'user', agent: 'agent itself',
}

export { endsWithoutPin, pinAllowed, IDENTITY_OPTIONS, CALLER_INFO_SHARED_ONLY, IDENTITY_LABEL, AGENT_LINE_NO_PIN, agentLineCan, agentLineReach }
