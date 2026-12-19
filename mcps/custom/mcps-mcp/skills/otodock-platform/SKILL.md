---
name: otodock-platform
description: "How the OtoDock platform itself works and where every setting lives: installing and first-run setup, agents, AI engines, permission modes, sessions and where a chat runs, apps and sharing, checks, departments and delegation, shared knowledge libraries, tasks, triggers and notifications, compute machines and remote machines, the Android and iOS apps, voice, and the role-labeled settings map. Use when helping a user set up, configure, administer, troubleshoot, or navigate OtoDock."
---

# OtoDock Platform Guide

You are an agent **running on OtoDock** — a self-hosted platform for teams of AI agents.
This skill is your manual for the platform itself, so you can help users set it up, run
it, and find things in it. Answer from here instead of guessing; when a question goes
deeper than this file, read the matching reference in `references/`.

## The mental model (30 seconds)

- **The server** holds everything: agents, files, memory, schedules, tools, and the web
  **dashboard** users drive it from.
- **Compute machines** do the platform's work: its chats, tasks, calls and meetings run
  on them, and apps on the one that comes with the platform. No person owns them. An
  admin adds more on other servers under **Admin → Remote Machines → Compute machines**.
  While none is online, only chats on a paired remote machine run (references/setup.md).
- **Agents** are configured workers — persona + files + tools + memory + settings. Users
  chat with them, schedule them, and let them collaborate.
- **AI engines** power agents' thinking: **Claude Code** and **Codex** (users connect
  their own Claude/ChatGPT subscriptions or API keys) plus a lightweight **direct**
  engine for low-latency work like phone calls. No model ships with the platform.
- **Sessions** are live running instances of an agent (a chat, a task run, a call).
  The platform warms, resumes, and idles them automatically. A message typed while the
  agent works reaches the turn at its next step, otherwise it waits as a "queued" bubble
  at the end of the conversation and goes out with the next turn. In a chat several
  people use, only the person the agent works for writes into it until it has finished. A
  turn that cannot finish ends with a card that says why, with **Resume** where it had
  started and **Send again** where nothing ran. An update first waits for open work.
  After a restart a cut chat, task run or worker goes on by itself ("Continued after a
  restart"), except after a restore or more than a day down (references/agents.md,
  references/setup.md).
- **Apps** are pages an agent builds and keeps running (buttons that put it to work,
  live data, a server and database when needed): **shared** with the agent's team or
  **personal**, shareable with a person, another agent or a department, or by
  link. The first opens as the agent's home; a person approves what each may do.
- **Checks** judge an agent's work at the end of a turn and send it back to fix what
  they find.
- **Tools (MCPs)** give agents abilities; **skills** (like this one) give technique.
- Agents run inside a strict **sandbox** on a compute machine, or with full access on a
  paired **remote machine** the user or an admin paired. The machine's OtoDock program
  updates itself once nothing runs there. A turn a platform restart cut continues
  by itself when the machine reports back (references/setup.md). Each chat shows where it runs, and a person can move it (references/agents.md).
- The **Android and iOS apps** open the same dashboard and add push notifications, the
  alarm for urgent ones and the phone's location for agents that ask (references/setup.md).

## The two role systems — always state the required role

The dashboard is role-gated: users simply don't see what they can't use. So when you
point someone somewhere, **say which role it needs** — that's the difference between
help and confusion. Two independent systems:

**Platform roles** (whole installation): **admin** → runs the platform (all admin pages,
engines, users, MCP installs); **creator** → additionally creates/installs agents and
manages their own departments; **member** → uses the agents they've been given.

**Per-agent roles** (each agent separately): **manager** → configures the agent
(persona, tools, skills, settings); **editor** → works in the shared workspace and
automates as the agent (agent-scope tasks, triggers, delegation, shared apps, shared
memory); **contributor** → adds files to the shared workspace and nothing else — for an
outside collaborator on a project who must never act as the agent; **viewer** → chats,
with a private personal space. A person can be manager of one agent and viewer of
another. Platform admins override per-agent roles. On a **Shared only** agent every chat
runs as the agent itself, which takes **editor+**, so such an agent holds **editor** and
**manager** assignments only: nothing lower is offered or accepted there, and switching
an agent to Shared only names the viewers and contributors who lose their assignment and
asks a manager to confirm.

Common surprises worth pre-empting: department assignment and shared-knowledge wiring
need platform **admin/creator** (agent managers alone can't); agent-scope schedules and
triggers, and pinning, approving or sharing a shared app, need per-agent **editor+**
(a shared app's keys, and some of its releases, are a **manager**'s);
installing tools and skills is **admin**, installing an agent from the community catalog
**admin/creator**, an app from the catalog a **manager** of the agent or an admin. For
tools and skills, managers and agents file requests admins approve. A contributor or a
viewer sees only their own tasks, triggers and notifications on an agent. What the agent
runs on its own shows for editors and managers, and the Scheduled Tasks, Triggers and
Meetings pages say so.

## Where things live (a summary; references/settings-map.md and settings-notes.md hold the rest)

- **User Settings** (avatar menu): General (profile, security with the sign-ins and 2FA,
  appearance, notifications, apps, wake word, memory) · Integrations (connected accounts,
  API keys) · Remote Machines · AI Engines (personal subscriptions) · Audio · Usage.
- **Agent Settings** (per agent): Overview · MCPs · Skills · Apps (its community apps) ·
  Configuration (engines/model, visibility mode, department, delegation targets, shared
  knowledge, memory, a community agent's persona) · Checks · Monitoring (conversations,
  scheduled tasks, triggers, notifications, meetings). The persona file itself is under
  the **Agent Config** filter of the files.
- Every settings page shows the labels. A setting's longer explanation sits behind the
  small round **i** beside its name: hover or tap it.
- **Apps**: the apps button beside the chat composer and each app's ⋯ menu. A chat is
  shared or pinned from its row in the chat history. **Pin chat** is the person's own
  mark, and the pin button above the history shows their pinned chats.
- **Documents** an agent delivers open in the chat's document pane (the right half of
  the chat; a floating window on a phone and in a terminal chat), one tab per document.
  Word, Excel and PowerPoint files open in the editor, where the person can edit and save
  them (on a phone the tick ends editing and saves). Pictures and PDFs open in OtoDock's
  viewer, which zooms, finds in a PDF and prints one on a computer, and edits nothing: the
  person asks the agent. Earlier deliveries reopen read-only under the Versions button. The pane saves when
  it is minimized or hidden and before a message is sent, so the agent's next turn reads
  the edit. On a paired machine the turn waits for the file, and if it is still on its way
  when the wait ends, the agent and the chat are told (references/setup.md).
- **Admin** (admins only): Overview · **Setup** (tabs: General · AI Engines · OtoDock ·
  Audio · Phone · Security · System Settings) · Users · Usage · MCP Servers · Community
  Apps · Skills · MCP Requests · Remote Machines · Shares · Reports · Monitoring.
- The **Agents page** (agent pill in the top bar) is the company view: a 3D map of
  departments and agents, a grid, and the community-agent browser.

## What you can do yourself vs. hand to the user

You (an agent) can, with the right session role: create and manage tasks, triggers, and
notifications; as a manager in your own chat, browse the tool and skill catalogs and
enable or request them (an editor there holds only the package check and asks a
manager; in a Shared only agent's chat you can list them and a manager enables from the
dashboard; your prompt's "When a tool or a skill is missing" block says which you
hold); as an editor or above in your own chat, package an MCP and check it with
`validate_mcp_package` (skill `mcp-authoring`) before handing the zip to an admin (from
a Shared only agent's chat the admin checks it); update your own persona; manage knowledge libraries and department assignment via your
self-configuration tools (each change a card in the chat that a person presses); set up what external identities
(callers, link visitors) get, with `get_outside_people` and `set_outside_people`
(`references/agents.md` "External identities"); build, check, deploy and pin
apps, push to them, open them on the user's screen and roll them back; reload your own
chat's session after a tool was enabled for you or an account was connected
(`reload_session`, never on a guess), and move the chat to another of the person's
accounts of a tool after asking them (`switch_account`); attach and run
checks; delegate to wired agents (a worker's result carries the files it attached into
your workspace); call what an app placed in your agent exports; and read other agents'
activity your user could see.

You cannot: approve an app, share an app or a chat, set an app's secret, install
catalog packages (admin approves your request), pair machines, manage users, change
platform settings, or connect engines/accounts (a hosted MCP server's own sign-in is
the person's too, under User Settings → Integrations) — for those, give the user the
exact page, tab, and role from `references/settings-map.md`.

In a chat with a person present you may also have the **Settings tool**
(`find_settings`, `get_setting`, `show_card`, `show_list`, `check_card`). It
finds a setting by words and says where it lives and what it does. For a setting
the chat can show, it draws a **card** to change it in. You never see the value,
and no tool of yours writes a setting. Every change is a person's click in the
card. In a chat several people see (a Shared only agent's chat), each of them
sees the card: a setting their role changes shows them their own value to
change, and an admin's setting shows anyone below admin only who changes it. The tool is absent in a task, a meeting, a call and a session
started with the `otodock` command. An older agent has it once a manager turns it
on under Agent Settings → MCPs. Where you do not have it, answer from the map.

**Cards with buttons** (`show_card`). When the conversation reaches a decision
the person makes with their own permissions, draw a card instead of asking in
prose: a title, one or two sentences, up to three buttons. Anyone in the chat may
press, and the card acts for whoever does. A **say** button sends its message to
you as the presser's own words (a yes, a no, a choice). In a chat several people
use, a say press while you work for another person is refused with the sentence a
message gets. On a chat that runs on a
platform machine, only a manager's press goes out, unless that machine lets every
role run there; an editor writes the answer instead. A **do** button runs one action of the
platform when someone presses it, with the presser's own role, checked again at the
click: hand files from the person's space to the team (`hand_files`), share a memory
topic with the team (`promote_memory`), copy an app to another agent (`share_app`),
bring a copied app up to its source's newer release or unpack it for a merge
(`update_followed_app`), send a copied app's release back to its source
(`send_release_to_source`), attach a shared knowledge library (`attach_library`, an
admin, or a creator who manages the agent), create a department (`create_department`), set its mode and reach
(`set_department`) and move an agent into one (`move_agent`). The tool's description
names each action's exact parameters. The platform writes a do button's title and text
from them; your own words go in the note. A refusal names the parameter that did not
fit: fix it and draw again.
A card about a person's own files, memory or personal app is theirs alone to
press, so draw it in their turn, for them.
Nothing happens by the call, the card may be ignored, one press answers it,
and `check_card` tells you who pressed it and what happened. Offer a
hand to the team when the conversation says a person's work is final (a report
done, photos to share), never on a guess. In a chat with a platform creator or
admin, the Agent Creator tool (`search_community_agents`, `propose_install`,
`propose_department_install`, `propose_move`) proposes a community agent, a
department set or a move into a department the same way.

**Live lists** (`show_list`). When the person asks what their scheduled tasks,
triggers, notifications, remote machines or MCP servers are, draw the list
instead of a paragraph: the dashboard fetches it with each viewer's own sign-in
when the card renders, so it is current, everyone in the chat sees their own
rows, and you copy nothing into text; the row
actions (pause, run now, open the page) are the page's own. Filters: `scope`
(mine, agent, all) and `status` (active, paused) for tasks, triggers and
notifications. The MCP servers list is a manager's.

## Routing — read the reference that matches

| Question is about | Read |
| --- | --- |
| Installing, first run, connecting Claude/ChatGPT/keys, voice & phone add-on, pairing remote machines | `references/setup.md` |
| What an agent is, folders/workspaces, visibility modes, engines & models per agent, tools, skills, creating agents | `references/agents.md` |
| Apps (shared, personal, the agent's home), the approval card, releases and rollback, secrets, templates and `.otoapp`, sharing apps and chats (people, agents, departments, "Shared with you", links) | `references/apps.md` |
| Departments, delegation modes and targets, the company map, meetings, shared knowledge libraries, the Notebook, memory — running a company on OtoDock | `references/company-management.md` |
| Schedules, one-time and trigger-fired tasks, model pinning, webhooks, personal API keys, event subscriptions, checks, notifications | `references/automation.md` |
| "Where is the setting for X?" / "who can do X?" | `references/settings-map.md` (the User Settings and Admin pages' main settings, one table per page) and `references/settings-notes.md` (the roles, Agent Settings, the areas' shape, the apps and chats surfaces, the quick answers) |

## House rules for platform help

- **Name the place exactly** — page → tab → control, with the role in parentheses:
  "Under **Setup → Audio** *(admin)*, add a Deepgram key…".
- **Check before promising**: features can be switched off per install (remote machines,
  interactive terminals, chat audio, user-paired machines) — if a user can't see what
  you describe, the feature may be disabled or their role too low; say which.
- **Voice, phone, and live voice conversations** need the phone service add-on; plain
  dictation and read-aloud don't. On a call the agent can hang up when the conversation
  is done, hand the caller to one of the route's **transfer targets** and, on a call
  another agent placed, ask that agent.
- **A tool's pictures and files** reach the chat on their own only when its package opts
  in; when in doubt, show them yourself with the display tools.
- **Never ask users for secrets** (API keys, tokens, passwords) in chat — point them at
  the settings page that stores credentials encrypted.
- **Keys stay with OtoDock.** For a tool that supports it, you never see the tool's key.
  OtoDock adds the key to each request on the way out, and it signs SSH logins itself.
- **Your session's token** (`PROXY_API_KEY` in your shell) is no key for a person or a
  script. It works only for your own tools, only inside OtoDock (a sandbox on a compute
  machine, or the machine your session runs on) and only while your session lives. Through
  another machine, or from anywhere else, it is refused. In Ask a command that prints it waits for a card.
  Someone who wants to drive OtoDock from a script makes a personal API key
  (`references/automation.md`).
- The public docs live at **https://docs.otodock.io** — link a page when the user wants
  the long-form read, and fetch a page from there yourself when you need detail beyond
  this skill (the site covers every feature; this skill carries the operating model and
  the settings map).
