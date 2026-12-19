# Agents — anatomy, folders, modes, engines, tools, skills, creation

## What an agent is

A self-contained worker: **persona** (its role and working style) + **knowledge**
(reference library) + **tools** + **memory** + **workspace(s)** + **settings** (engines,
model, visibility mode, department, delegation targets). Each install ships one ready
agent (the Personal Assistant); the rest are created or installed.

## The folder model (what agents and users see)

- `config/agent.md` — the persona, loaded first into every session. A community agent
  reads the community's text first, read only, then `agent.md`, which wins where they
  differ (Configuration → Persona). `config/context/`
  — markdown auto-loaded into every conversation. `config/user-setup.md` — optional
  per-user onboarding. `config/checks/` — the agent's checks (automation.md). The whole
  `config/` tree is **manager-only**.
- `knowledge/` — reference files, read on demand, never auto-loaded. Managers curate;
  can be shared across agents as libraries (see company-management.md).
- `workspace/` — the shared team workspace (contributors+ write).
- `users/<name>/workspace/` + `users/<name>/context/` — each person's private space and
  personal auto-loaded context. Private, always.
- `apps/<slug>` inside the shared workspace or a person's workspace — the working files
  of a shared or a personal app; viewers see its release, never these (apps.md).
- In chat, the file overlay shows these as chips: **My Workspace · My Context · Shared
  Workspace · Knowledge · Agent Config** (config chip only for managers). People add
  files, whole folders included, by dropping them on the chat or the overlay.

Per-agent roles map onto the folders: **viewer** = own space RW, everything else RO;
**contributor** = + shared workspace RW (files only — never agent-scope tasks, triggers,
delegation, shared apps or shared memory writes); **editor** = the same files, plus acting
as the agent; **manager** = + knowledge and config RW. A person removed from an agent
sees none of its chats, their own included. Nothing is deleted, and the chats come back
when an admin adds the person again.

## Visibility & workspace modes (Agent Settings → Configuration, manager)

- **Personal + shared** — private space per person *and* a shared workspace; agent works
  in the personal space by default. Project work whose finals are handed to the team.
- **Shared + personal** — same two spaces, shared is home base. A department head's desk.
- **Personal only** — fully private per person (own files, chats, memory). A whole team
  working privately, or one person.
- **Shared only** — one space, one shared chat history for the whole team: a desk the
  team runs together. Everything
  there runs as the agent itself, which takes **editor+**, so the agent holds **editor**
  and **manager** assignments only: Admin → Users offers nothing lower for it (a newly
  ticked one starts at editor), and so do the agent's Default-for-new-users setting and
  the map's "Add me". Switching an agent to Shared only lists the people who hold viewer
  or contributor there; a manager confirms exactly that list, their assignments are
  removed, and the switch saves. An agent's own mode tools make the switch only when
  nobody would lose an assignment; otherwise a manager confirms it in Agent Settings →
  Configuration. A viewer or contributor assignment kept from an
  older install stays as it was but opens no chat (a chat there shows a "This chat
  takes the editor role" card, and a personal task they made earlier fails each run
  with a message too): the agent's Users card marks it "no chat access",
  and an admin raises it to editor or removes it. For people who should only read or
  chat privately, pick a mode with personal chats instead.

Switching modes never deletes files. Chats on shared agents are visible per mode; on a
colleague's live interactive terminal you get read-only + a **Take over** button. Which
mode fits which team, the three kinds of people on a project agent and where each
artifact lives: company-management.md "Setting a team up".

## Engines, models, effort (Agent Settings → Configuration, manager)

- The **AI Engines** switches are the engines the agent MAY run on (every engine on for
  a new agent; engines resolve per person, so each person's chats, the chat lanes
  delegated from their chats and their own tasks run on their own engine among them).
  The agent's **default engine** is the one its own tasks, calls and meetings run on.
  On a Shared only agent every task is the agent's own work, while chats and chat lanes
  still take the person's engine. The default engine needs a platform subscription (a move of the default onto
  an engine the platform lacks is refused). Below a ticked Codex or Direct LLM card,
  **Only allow local models** limits that engine to a local model server. Pick a
  **Default Model** (or Auto), a **Default Session Mode** (headless vs interactive
  terminal), and a **Default Effort** (thinking depth).
- **Auto** (no pinned model) runs the engine's own default, chosen by tier (setup.md
  "Connecting AI engines" names them). A pin on a retired model runs on its successor.
- A message typed while the agent works reaches the turn at its next tool step, on
  every engine, on a paired machine and in a delegated worker too. When the turn cannot take it (a turn that is ending) it
  waits as a bubble with a dashed edge labelled "queued" at the end of the conversation: the waiting
  messages belong to the chat, so every tab and a teammate on a shared chat see them,
  they survive a chat switch, a closed tab and a restart, and they go out together as
  the next turn, in order. The x on a waiting message takes it back (its author, or an
  admin); Edit returns it to the composer with its photos and files. A failed or
  stopped turn hands the waiting messages back to their authors. In a chat several
  people use (any chat of a Shared only agent, or an agent's shared chat), the agent
  works for one person at a time, from the start of its reply to its end. Until it has
  finished only that person sends, answers its cards and changes how the chat runs.
  Everyone else reads "<name> is working in this chat. Please wait until the agent has
  finished." and their message is refused, never queued. A manager of the agent may
  stop it but not write into it. When the agent works on its own, only the person who
  set that work up may write, and their message waits until it has finished. While the
  agent works there, nobody takes back another person's waiting message, an admin
  included.
- A turn that ends short shows a card that says why: the model declined it, the usage
  limit was reached, the engine reported an error or its process exited, it stayed
  silent past the ceiling (10 minutes with no tool running, `TURN_SILENCE_S`), or its
  machine was lost. When the turn had started its work (an error, an exit, a silence, a
  lost machine, a restart the chat did not continue after), the card offers **Resume**: it asks the agent to carry
  on from where it stopped, without sending its photos and files again. The message it
  was working on keeps them, and after an exit, a silence or a lost machine the agent is
  told what came with it. When nothing of the turn ran (an error, an exit, a silence or a
  lost machine), or the message met a stopped engine, the card offers **Send
  again**, which sends that turn's messages again as a new turn. A decline, a usage limit
  and a restart that cut nothing offer no button. Both buttons show only to a person who
  may send in that chat. After an exit, a silence or a lost machine, **Resume** also tells
  the agent what started the turn, its answer so far and the newest twenty steps. Each
  step is marked finished, failed or with no answer. A step with no answer may have run
  already, so it can run a second time. Where the chat's history cannot say what was
  stopped, the agent is told less.
- When the platform restarts, a chat whose turn it cut goes on by itself. It shows a row
  "Continued after a restart" with the platform's words to the agent: the turn was cut,
  nothing runs again for it, and a tool call with no answer may have finished, so it
  checks before repeating it. A turn that waited for a person's answer asks again. A
  person who wrote first takes the continue's place: their message goes out, and the agent
  is told the turn before it was cut.
  A chat does not go on by itself after a restore, after more than a day down, after three
  continues in a row with no message from a person (or six in a day), or when its person
  no longer holds the agent.
  The chat then shows a card: "The reply was cut short when the platform restarted. Send a
  message to continue." **Resume** is on it when the turn had started. A call, a spoken
  conversation and a meeting do not continue. They end.
- A long tool call, such as a video, runs on as a job. The chat's status bar shows "1 Job"
  with its progress, and **Cancel** there is for the person it runs for, whoever set up the
  agent's own work, or a manager.
- While OtoDock updates, a line above the message box reads "OtoDock is updating. Messages
  you send now go out when it is back." A message in an existing chat waits as a queued
  bubble ("OtoDock is updating. Your message goes out when it is back.") and goes out by
  itself. A message into a turn that still runs reaches it as usual. A new chat's first
  message, a new meeting, a call and a move of a chat are refused in one sentence, such as
  "OtoDock is updating. Send it again in a few minutes." A terminal shows that it closes
  when the update starts. A schedule's run waits and starts when OtoDock is back.
- A chat's permission mode sits in its status bar:
  - **Ask**: the agent reads freely and asks before anything else (editing files,
    running most commands, using most tools).
  - **Auto** (a new chat's mode; unrelated to the model picker's Auto): the ordinary work
    runs (reading, editing files, the everyday tools) and the engine's own review judges
    the rest. On Claude Code that is every other action. On Codex the review sees only
    what reaches beyond the agent's workspace (a delete outside it, the network, a tool
    that needs approval): a command inside the workspace runs without a check, even one
    that deletes files there, just as in Codex's own Auto. When the review says no,
    nothing pops up: the agent tells you what it wanted to do, and your reply lets it
    try again. The commands the platform always blocks stay blocked.
  - **Don't Ask**: everything runs without asking.
  - **Plan**: the agent only reads and writes a plan; you then start it in Auto or Ask,
    ask for changes, or cancel. This works the same on Claude Code and Codex.
  On Codex the shell has no network inside Codex's own sandbox in Ask and Auto. A
  command that needs a host (`git push`, `gh`, `curl`) fails there once, and Codex asks
  to run it again outside: in Ask a second card, in Auto Codex's reviewer. Don't Ask has
  no such sandbox, and neither has Ask on a machine paired with full access.
  A question the agent asks ends its turn, on Claude Code and Codex: the notice reads
  "<agent> needs your input", and the person's next message is the answer.
  Tools follow their own labels. A tool marked as only reading runs without asking, in
  Ask too. Every other tool asks in Ask. In Auto, one that says it changes nothing it
  cannot undo and stays inside its own service runs, and the engine's review judges the
  rest. Don't Ask runs them all. A tool with no label counts as one that changes
  something. Community tools follow the chat's mode like the rest. A device tool on a
  computer whose owner granted it (computer, browser or app control, Blender's code tool
  among them) runs without asking in Ask and Auto too.
  Direct LLM offers Ask and Don't Ask only (a chat moved onto it from Auto opens in
  Ask). A few tools always show OtoDock's card in a chat, in Ask, Auto and Don't Ask:
  sharing knowledge, attaching or detaching a shared library, changing a department,
  changing what external identities get, limiting the agent's tools, and creating or
  deleting a check. In Plan and in a task they are refused. In a Codex
  terminal in Auto they are refused too, so use them from the chat. A Codex terminal
  in Don't Ask runs them without the card.
  The platform's command floor holds on every engine and mode.
- In an interactive terminal the chat's mode is the terminal's: it starts in the mode
  the chat shows. The chat's mode button shows the mode in the terminal and in the
  history. Shift+Tab inside a Claude Code terminal can lower the chat's mode but never
  raise it, except from Plan back to Ask. To pick a higher mode, the person uses the
  chat's mode menu: the terminal starts again in that mode. While the agent works, the
  menu is off until the turn ends.
- Claude Code and Codex read the instruction file at the top of each repository in the
  person's own workspace (`CLAUDE.md` for Claude Code, `AGENTS.md` for Codex), in that
  person's chats only: never in tasks, triggers or a Shared only agent's chats.
- A new chat opens on the person's engine (the allowed one they use most on that agent,
  else the one they use most on every agent, else the agent's default, else one they
  hold); the picker lists only the allowed engines the person can run on this agent,
  the most used first. An engine whose accounts all rest on a usage limit stays listed,
  and a new chat with no pick opens on another engine the person holds until it is
  back; when every account rests, it opens there anyway and the first message shows
  the usage limit.
  Users switch models per chat from the picker; when a chat's session has
  ended, the other engines they can run appear too — picking one restarts the chat on
  that engine from saved history (works on finished task chats as well: editor access,
  or a manager's for a run that can change the agent's knowledge).
- Both pickers order models by capability tier and mark each with four dots (●●●●
  frontier … ●○○○ fast; none = untiered); hover for the tier word and what the model
  is good at.
- Scheduled tasks can pin their own model/engine — see automation.md.

## Tools (MCPs)

Two switches gate every tool: **authorized** (admin — installed/configured platform level,
sometimes via per-agent instances) and **enabled** (manager — Agent Settings → MCPs). Core
tools (memory, tasks, delegation, triggers, notifications, meetings, display and apps,
checks, files/documents, self-config, catalog browser) are
on by default; optional and community tools are enabled per agent. Agents can list what's
available and either enable directly (when the manager asks and it's allowed) or file an
admin request. Integrations (GitHub, Notion, and more as the catalog grows) connect per
user under **User Settings → Integrations**. An agent also has **its own accounts** of a
tool, in every mode but Personal only: on Agent Settings → MCPs a manager adds any number of their own
connected accounts *(manager)* (for a GitHub account connected through a GitHub App, the
account itself or one of its installations the manager owns: the agent's `git` and `gh`
then reach only the repositories that installation covers), makes one the default and
removes one. Runs with no person (tasks, triggers, calls, delegated work) use the default.
Beneath each account the manager subscribes the agent to that vendor's events (needed
before an agent trigger or a shared app can react to them); each account keeps its own
subscriptions, and removing the account removes them. A person can let an agent use several of
their accounts of one service, such as two mailboxes. Under **User Settings →
Integrations** they tick the agent beneath each account's **Use this account for specific agents**, and
**Make default** picks the one its chats start on *(any)*. The first ticked is the
default. In that person's own chat your prompt names the others. You move the chat to
one with `switch_account` after asking them: the chat reloads and a note names the
account. In a Shared only agent's chat your prompt names the agent's own accounts instead,
and an editor or a manager may ask you to switch to one of them, for everyone in that
chat. The same holds on a Personal + shared or Shared + personal agent whose manager
turned on **Use the agent's own accounts in every chat** (Agent Settings → Configuration)
*(manager)*. **From this role** (editor by default) sets who gets them. People below it
get no account for those tools. These stay on one account: the agent's own work (its default) and a Direct LLM chat
(the agent's own default). A hosted MCP server that signs people in
itself (Notion, Linear) needs no OAuth app from an admin: the install registers itself
with the vendor on first use, each person signs in on the vendor's page from Connected
Accounts, and the token is added to the server's calls in transit, never handed to a
session or a machine. An admin sees the registration on **Admin → MCP Servers** and can
**Forget** it. A connected GitHub account works in `git` and `gh` without the agent
seeing its token, and a push of any size works. On a paired macOS or Windows computer,
`git` and `gh` still get the token itself, for each command. When a tool's server refuses
its key or account, the chat shows "A tool could not sign in" with who can fix it.
**GitHub reach**: beneath each of the agent's GitHub accounts on Agent Settings → MCPs,
the person who added it picks the repositories the agent reaches through it and **Read
only** *(manager)*. That reach holds for the agent's own work: its agent-scope tasks, triggers,
delegated runs and calls, and a Shared only agent's chats. A person's own chats use their
own GitHub account: on their account card under User Settings → Integrations each person
picks the repositories and **Read only** for an agent, and an account they never narrowed
reaches everything it can. A change cuts a reply that runs, and the chat reads "What this
agent may do on GitHub changed. This chat uses the new setting from your next message."
Events from repositories outside the list do not reach the agent.
OtoDock refuses a GitHub tool call, a `git` command or a `gh`
command that goes past the reach, and a `gh` command is judged by every repository it
reaches. A GraphQL request is held to Read only, never to the repository list. On an
account of OtoDock's GitHub App, GitHub itself holds a list of one owner's repositories
for `git` and `gh` where it can, GraphQL included. A token
or GitHub sign-in account has no list, only Read only.

**SSH hosts**: an admin adds each host (name, address, port, user, key) as an instance
of the **SSH** MCP under Admin → MCP Servers and gives it to agents. The agent's
managers and editors then reach it from the shell, as the user the admin set, wherever
their chat runs, and so does work that runs as the agent. That is the platform, an admin machine or their own paired computer,
Windows included. The agent never holds the key: OtoDock signs each login itself.
Viewers and contributors never get it.

## Skills

Instruction packages in the standard SKILL.md format. Sources: the community skills
catalog (**Browse Community Skills** — install is admin, enable is manager), bundled
with MCPs (ride the tool's enablement), or an admin-uploaded ZIP (community package
format or a bare SKILL.md folder). Two loading modes: **always in context** (inlined in
the system prompt) vs **on demand** (loaded when the task matches the description —
the default). Per-agent enablement lives on **Agent Settings → Skills** *(manager)*.
Packages bundling executable scripts carry a "bundles scripts" badge. A skill may be
meant for one tier (manager, editor or contributor and up); a person below it does not
get it in their sessions. `mcp-authoring`, for packaging an MCP, is for editors and up.
Once a week a community skill takes a new version by itself when only its text changed
(the **Skills** box under Setup → System Settings → Automatic updates). Any other version
waits for an admin, and so does one that makes the skill load in every chat or whose text
runs a command by itself.

## External identities: a support agent (Agent Settings → Configuration, manager)

An external identity is anyone who reaches the agent and is not a member: a caller on its
phone line, a visitor of an app shared by link. A caller gets nothing until a manager picks
it on the **External identities** card. An agent sets itself up for them in a chat, with
`get_outside_people` first and then `set_outside_people`, which puts a card in the chat for a manager to press
before anything changes. In this order:

1. **What callers may read.** Propose a knowledge folder for them (`add_folders`), such as
   `faq` or `prices/2026`, and put only what a stranger may read there. Nothing sensitive:
   whoever calls reads it. The shared workspace is never theirs, on any setting.
2. **Tools.** Leave them off unless the job needs one. Add a tool Read only first
   (`tools: [{mcp, access: "read_only"}]`); Read and write only when a caller must change
   something, and say why.
3. **This person's files** stay Read only unless the agent must save what a caller says
   during the call. Otherwise the agent files it after the call.
4. **After a conversation** (the wrap-up): on by default, the agent runs once more to write
   down what happened, keep the person's memory and follow up with its own tools. It costs
   one more model run per call; a lighter model can be set.
5. **An app for what callers should do** (book a time, check an order). Build it with the
   `app-authoring` skill: each thing a caller may do is an exported method floored
   `"external"`, and the app's manifest lists what external identities may use: an app
   without the list serves them nothing. Then add it (`add_apps`). The agent uses it in a call through its
   `use_app` tool, and nothing else of the app.
6. **The phone route** is an admin's (Setup → Phone): per caller, a route tied to a person,
   or the agent itself for a team line. Say which one the job needs.

A link shared from an app's menu is made from that menu. Its visitors are external identities
too: they press only buttons floored `"external"`, and a folder app serves them only what its
list names.

## Creating agents (platform creators and admins)

Three paths from the **Agents** page:

1. **Create Agent** — empty agent; write the persona (`config/agent.md`) yourself or let
   the agent draft it in a manager chat. Personas hold role/working style/judgment —
   NOT capability lists (tools document themselves) and NOT day-to-day facts (that's
   memory). While a persona is empty, managers get an in-chat reminder.
2. **Browse Community** — ready-made agent templates with tools, skills, starter tasks,
   onboarding, apps from the community catalog (shared, or one personal copy per member,
   one of which can be the agent's setup page) and checks, approved once on the install dialog — an admin's
   consent covers every member's copy, a creator's the shared apps and their own copy
   (members approve theirs); a personal copy that acts as the member is always that
   member's own approval. Missing admin pieces (tool instances, skill packages) become
   pending to-dos, not failures. When the catalog carries a newer version of an
   installed agent's template, the card and the agent's Configuration section offer **Update**
   *(any manager of that agent, whatever their platform role — an admin manages every
   agent; an update also switches on the core tools the platform gained since the
   install)*: what nobody changed is updated, what a manager edited is not updated, and
   its new version is stored beside it ("Update this file" per piece), new pieces
   are added, and what a manager removed or
   disabled since the install (a task, a check, a context file, an MCP, a hidden app
   copy) stays that way — the report lists it as left out. An update never writes
   `agent.md`, but for an older agent's first one. An agent made by "Ask an agent" never updates. A community agent also takes
   a new version by itself every week: the same update, with nobody's yes. An older agent
   whose community text still sits inside `agent.md` waits for a manager's first update.
   That update moves the text out and keeps what the managers wrote. What someone changed stays; a check
   takes its new text and keeps its state. An app release that changes more than its
   page, and a check's version that changes what it runs or reaches, wait for a
   manager. A new tool a manager could turn on is turned on; any other is asked of
   an admin once. The agent's managers get one notice of what arrived. A manager turns it
   off for one agent with **Update this agent automatically** (Configuration, Persona)
   *(manager)*, an admin for every agent with **Agents** under Automatic updates
   *(admin)*.
   Browse Community lists departments, agents and apps in one list, with **All**,
   **Departments**, **Agents** and **Apps** above it. A department installs several agents as one
   team in one step, each at its level, the head's library shared and the schedules
   paused (company-management.md). Each card shows a short text and highlights. An
   agent's card names its apps and says "Part of the <department> department." when a
   department brings it.
3. **Ask an agent**. An agent with the Agent Creator tool searches the community catalog
   first. When a template or a department set fits, it proposes it as a card in the chat.
   Nothing is installed until the person presses the card's button, and the platform
   installs with that person's own role. Only when nothing fits does the agent interview
   the user, write a template and install it with the user as manager. Tools not
   installed yet go through the admin request queue. The same tool proposes moving an
   agent into a department as a card *(an admin, or a creator who manages the agent
   and made the department or manages all its agents, presses it)*. A team of agents (a department, several project agents) is proposed
   only when the person asks to automate a company function, a department or several
   projects with different people. An idea, a research task or one job gets one agent.

Round out a new agent with: knowledge files, `config/context/` rules, a department +
delegation targets, schedules, checks where the work has a standard to meet, and a
shared app as its home.

## Where agents run

By default an agent runs on the OtoDock platform, in a sandbox on one of its compute
machines (locked-down filesystem + network, per-service allowlists). The platform comes
with one, and an admin adds more on other servers (setup.md "Compute machines").
An admin can set an agent's **Execution Target** to an admin-paired remote machine;
users can run agents on their own paired machines. Device-control tools (browser,
computer) exist only on remote machines with the matching grant.

**Runs on.** Every chat shows where it runs in the **Runs on** pill, a computer icon
beside the model; its tooltip names the place. Its menu lists the places the person may
pick: the OtoDock platform, their own paired computers and, for an admin, the admin
machines. Below manager (editor, contributor, viewer) a chat runs on an admin machine
only when it is the agent's default place and its admin turned on **Every role of its
agents runs here** (Admin → Remote Machines, the machine's card). Otherwise an editor's
message in a shared chat there first moves it to the OtoDock platform or the editor's own
computer. To an admin who asks why a contributor's chat does not run on the machine, say
that the machine has no sandbox, so their chats run on the OtoDock platform, and
name the switch with its caveat (their chats get the machine's own access).
A viewer or contributor on a Shared only agent sees the place with no menu, and a Direct
LLM chat always runs on the platform. A pick asks for confirmation, then
moves the chat, and the icon shows the copy's progress. The chat keeps its memory when
both places are online. When the current place is offline it continues there from a
summary of the conversation. Working files stay where they are. A move is refused while
a turn runs or the agent still runs background work in the chat, so finish or stop it
first. When the computer a chat was moved to is
offline, the chat runs where the agent usually runs, and a notice above the message box
says so (its × closes it). On a new chat the same menu picks where
it starts, before the first message. A person can also ask the agent to move the chat.
Its `move_chat` tool lists the places, the move happens when the agent's turn and its
background work have ended, and
the agent then continues on the new place by itself. If the platform restarts before the
turn ends, the chat stays where it was and says "The chat did not move: the platform
restarted. Ask again."

A task or a delegated job can name its own machine too (see Automation). When that
machine is offline at run time, the run uses the agent's usual place and says so. A
chat lane a person hands out to their own computer waits for it instead. There it works
as that person, with their role and their own AI account. While it runs there, everyone
else sees its chat read only, as for a moved chat.

**Shared only agents.** A member with the editor role or above can move a shared chat
to their own computer. A chat lane they hand out can run there too. While it runs
there, everyone else sees it read only with "This chat is
running on <name>'s computer." Once that session closes, the next person's message
first moves the chat to that person's usual place. The agent's own accounts stay on the
server, so tools that sign in with them are not available on a personal computer. An
account that person connected for this agent goes along, and so does the computer's
browser. An account they connected only for themselves does not. A tool that signs in
with a short-lived token, such as Google Workspace, or with a key, stays on the server
even then.

In the platform's sandbox, packages installed into HOME vanish when the session ends. An
agent keeps Python packages across sessions in a virtualenv inside its workspace
(`uv venv .venv`, then `uv pip install --python .venv/bin/python <pkg>`): it persists,
never syncs to remote machines, and counts toward the agent's storage quota —
`node_modules` in the workspace behaves the same way.
