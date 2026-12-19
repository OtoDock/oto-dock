# Settings notes: the rules the settings map cannot carry

The settings map (`settings-map.md`) is generated from the settings catalog: every setting,
where it lives, what it does, who changes it. This page keeps what a table cannot say: the
roles, the shape of the three areas, the surfaces outside them, and the quick answers.

## Roles

Roles: *(any)* = any signed-in user · *(manager)* = per-agent manager (platform admin
implied) · *(editor+)* = per-agent editor or above · *(contributor+)* = per-agent
contributor or above (writes the shared workspace but never acts as the agent: no shared
app pins, agent-scope tasks or triggers, agent-scope delegation or shared memory writes)
· *(creator)* = platform creator · *(admin)* = platform admin. The UI hides what a role
can't use — when a user "doesn't have" a tab, check the role first, then whether the
feature is enabled on the install.

## Top-level navigation

- **Agent pill** (top bar) → the **Agents page** *(any)*: Map / Grid / Departments
  views; **Create Agent** and **Browse Community** *(admin/creator)* — a template's
  card shows the apps and checks it ships and, per installed agent, an **Update** when
  the catalog is newer *(admin, or a creator who manages that agent; also a banner on
  that agent's Configuration section)*; Departments tab *(admin/creator)*. What others shared
  with you is under **Shared with you** at the top of the notifications panel (the bell on
  the chat page) *(any)*.
- **Browse Community** *(admin/creator)* shows departments, agents and apps in one list,
  with **All**, **Departments**, **Agents** and **Apps** above it. A manager of an agent who
  is no creator browses the apps alone (**Browse Community Apps**) from that agent's Agent
  Settings → Apps → **Browse community**, or with **Add from the community** in an empty
  Apps panel. A department installs a
  whole team in one step: its agents at their levels, the head's shared library and the
  paused schedules. For each agent the person picks one they already have or a new one.
  The Departments tab links to the list with **Browse the departments**.
- **Avatar menu** → User Settings *(any)* · Agent Settings *(any with access — sections
  vary)* · App Settings *(the Android and iOS apps only: their **Installations**, the servers
  they hold, and on Android **Alarms on this phone** while the phone may hold alarms back)*
  · Admin *(admin)* · Logout.
- **The three settings areas share one shape.** On a desktop a sidebar on the left lists
  the area's sections. On a phone the area opens as a list of its sections with icons;
  a section opens as its own page with a back arrow, and the arrow, the browser's back,
  the Android back gesture and a swipe to the right go back one step (to the list, or to
  the section the person came from). **Back to Chat** at the top of the sidebar or the
  list returns to the chat the person came from. A page shows each setting's label. Its
  longer explanation sits behind the small round **i** beside the label, opened by a
  hover, a tap or the keyboard.

## User Settings (avatar menu → User Settings)

Sections (`/user-settings/<section>`): **General · Integrations · Remote Machines · AI
Engines · Audio · Usage** — all *(any)*, own account only. An older link of the form
`/user-settings?tab=<section>` still opens the section.

The sections' settings are in the map, one table per section.

## Agent Settings (avatar menu → Agent Settings, or /agents/<name>; a section at /agents/<name>/<section>)

- **Overview** *(any with access)*: description, tool chips, recent activity; managers
  also see visibility mode + assigned users with roles (on a Shared only agent a viewer or
  contributor kept from an older install is marked "no chat access").
- **MCPs** *(manager)*: per-tool enable checkboxes; the agent's own **Accounts** per
  capable tool: any number of the managers' own connected accounts (for a GitHub account
  connected through a GitHub App, the account itself or one of its installations the
  manager owns, so the agent's git and gh reach only that installation's repositories),
  one the **Default**, with **Make default** and **Remove**; beneath each account,
  **Subscribe to events** and that account's event subscriptions (what agent-scope
  triggers and shared apps need); **Browse Community**.
  Beneath each GitHub account, **GitHub reach** holds the repositories the agent reaches
  through it, and **Read only**, changed by the person who added it: the agent's own work
  keeps to it, a person's chats keep to their own.
- **Skills** *(manager)*: per-skill toggles for installed packages; bundled-with-MCP
  list; Browse community skills.
- **Apps** *(manager)*: the agent's apps from the community catalog, each marked Shared or
  Personal and with its version, **Update** when the catalog is newer, **Remove** for an app
  added alone ("Updates with its agent" for a template's app), and **Browse community**.
- **Configuration** *(manager; some rows gated higher)*: name/description/color · AI
  Engines (the engines the agent may run on, all on for a new agent, with **Only allow
  local models** under a ticked card of an engine that can run local models, such as
  Codex or Direct LLM) · **Execution Target** *(admin, remote machines)* · **Department
  + Level** *(admin, the department's creator, or a creator who manages all its agents)* ·
  Default Model (Auto = the engine's default by tier) /
  Session Mode (headless vs interactive) / Effort · Visibility & workspace mode (switching
  to Shared only lists the viewers and contributors who lose their assignment, to confirm)
  · **Use the agent's own accounts in every chat** with **From this role** *(Personal +
  shared and Shared + personal)* · Admin Only + Default-for-new-users *(admin; editor or manager on a Shared only agent)* ·
  **Memory** card (scope toggles, clear agent memory) · **History** (**Delete old
  history** and **Days to keep history**: *admin*, managers read it) · **Delegation Targets**
  (hand-ticked targets, and ticking a new one needs the editor role or above on it; the
  department's show locked) · **External identities** (what a
  caller who is not a member gets: tools, their own files, web search, knowledge folders,
  apps; the wrap-up after a conversation) ·
  **Shared Knowledge** (share/attach libraries — *mutations admin/creator*) · a
  **Template** row naming the community template and the installed version, and a
  **template update banner** when the community catalog carries a newer version of the
  agent's template *(runs for any manager of the agent)* · on a community agent whose text
  is kept apart (every agent installed from the catalog, and an older one after its first
  update), **Persona**: the community's text, read only, with its **Earlier versions**,
  **Your own instructions** (`config/agent.md`, read after it and winning) and **Update this
  agent automatically** · **What the agent may use** (folded: which tools of each MCP the
  agent may use, by who runs the session) · Danger Zone: Delete Agent *(admin)*.
- **Checks** *(any with access)*: the offered and mandatory checks and the verdicts you
  may see; create, edit, remove, mark mandatory and the daily cap *(manager)*.
- **Monitoring** group: **Conversations** *(editor and manager: outside people's
  conversations, the people who called, the agent's own line)*
  · **Scheduled Tasks** *(any with access, the agent's own tasks shown to editor+ only,
  actions role-gated per row, the row's **Settings**: name, machine, mode, who is told)*
  · **Triggers** *(any; the agent's own shown to editor+ only, agent-scope triggers
  editor+, though the + New trigger form offers the agent scope to managers only, except
  on a Shared only agent; Agent API Keys section manager)* ·
  **Notifications** *(any; mutations role-gated)* · **Meetings** *(any; the agent's own
  meetings show to editors and managers only)*.

## Apps and chats (the apps button beside the chat composer; an app's ⋯ menu)

- **The apps button** *(any with access)* opens the agent's apps; the first is the
  agent's home. The approval card appears on an app waiting for approval: approve
  *(its owner; editor+ for a shared app; a manager when the release hands its scripts the
  agent's accounts, brings its keys to a changed program, turns its approval off, or the
  app shows workspace files to outside people; admin)*. On an app copied from another agent's app whose source released
  again, a card offers **Update to release N**, **Ask the agent to merge** and **Not
  now** *(owner; editor+ for a shared app, with the same right on the source)*.
- **An app's menu**: Open full screen *(any who sees it)* · **Share** *(owner; editor+
  for a shared app)* · Roll back (one to another program on an app with keys, or on an
  app that shows files to outside people, a manager's) · View the working copy · Logs ·
  **Settings** (the app's **Secrets**, whose values a manager sets on a shared app, an
  editor seeing which are set, **Triggers** and **Webhooks**) · Unpin / Unpin for everyone (Stop app on an app with a server) ·
  Delete app and its data *(all: owner; editor+ for a shared app)* · Hide for me *(a
  shared app, one shared with you, or one placed here by a share, any)* · Remove for me
  *(in place of Hide for me on an app you accepted into this agent and no agent or
  department share also places here: removes your share)* · Where it comes from and Remove from this agent *(an app
  another agent's share placed here; the remove for an editor or manager of this agent,
  an admin for a department's)* · **Send this release to the source** *(a copied app:
  owner; editor+ for a shared app, here and on the source; asks first)* · **Stop
  following** *(a copied app: owner; editor+ for a shared app; asks first)*.
  Logs, View the working copy, Settings and Delete appear only on a folder app, Roll back
  once there is an earlier release. Admins hold the same authority on every
  app, except Update, Merge and Send where the copy or its source is a person's own app:
  only that person presses them.
- **A chat's row in the chat history** → **Share** *(its owner; editor+ on a Shared only
  agent)* · **Pin chat** *(any, on a chat of their history, never a task run: the pin is
  theirs alone, and the pin button above the history shows their pinned chats)*.

## Admin area (avatar menu → Admin, or /admin; a section at /admin/<section>) — all *(admin)*

- **Overview**: platform-wide runs/schedules overview (the runs table; a run that
  finished with background work still running shows an "N left running" badge).
- **Users**: add user (invite link / temp password), each person's **Last login** ("Never
  signed in" until the first), platform role (Admin / Creator /
  Member; lowering it signs the person out on every device), per-agent role assignments (a Shared only agent offers editor and manager
  only; a person removed from an agent sees none of its chats, their own included, and
  nothing is deleted: the chats come back when the person is added again), **Platform API** switch (borrow platform API credentials), reset password,
  delete (the person's folders move to an archive, listed under Setup → System
  Settings; their connected accounts are removed, and OtoDock asks each service
  to end its access unless someone else here signs in with the same login).
  Reset password asks whether to also sign the user out of every browser and app. Its
  box starts unticked: without it the user stays signed in, and every browser and app
  asks them for the temporary password and a new one. **Sign out everywhere** signs the
  user out of every browser and app and stops their API keys, an older key with no end
  date too. Their running chats restart at their next message, and their computers and
  tasks stay. The owner has no such button. **Where the user is signed in** lists each
  browser and app with its own **Sign out**. A browser or app shows in the list once it
  is used. An empty list reads "No browser or app is listed." Only the owner sees the
  owner's list.
- **Usage** ("Usage and Limits"): totals, daily chart, per-provider/model costs,
  per-user usage + limit overrides, agent-scoped usage, **Agent Budgets**, role default
  budgets (weekly/monthly).
- **MCP Servers**: core/custom/community inventory; enable/config/instances/delete per
  tool; **Check Updates**; **Install** (ZIP); **Browse Community**. **Check Updates**
  results stay on the page, and **Update** starts at once and the row shows its progress; a ZIP
  install whose MCP sends people's sign-in to new addresses asks an admin to allow them
  (Setup → Security); the call-control MCP reads "Attached by the platform"; an MCP whose catalog source changed shows the old and new source, the credential
  plan and **Switch** *(admin)*; an install ahead of the catalog shows **Revert to** the
  catalog's version. A tool in its own container shows **Memory limit**, the most memory
  it may use. An MCP whose vendor server signs people in itself shows this install's
  client registration at the vendor (client id, callback, times) with **Forget**. The
  GitHub MCP's app credentials card offers the application kind (an OAuth App or a
  GitHub App: a GitHub App takes its private key and shows the callback, setup and
  webhook addresses to paste on GitHub). Meeting Rooms carries **Max parallel meeting
  participants per user** (four by default, and 0 turns meetings off). The
  browser tool's row carries **Let the browser open pages on your local network**, off by
  default.
- **Community Apps**: every agent with its apps from the community catalog: **Add an app**,
  **Update**, **Remove** (the app stays with its data and gets no more updates).
- **Skills**: installed skill packages; Check Updates / Update / Delete; **Browse
  Community Skills**; ZIP install (a package ahead of the catalog is left alone and shows
  a revert).
- **MCP Requests**: approval queue for tool + skill requests (kind badge); approve with
  instance picker; amber **Needs instance** state resolves itself once an instance
  covers the agent.
- **Remote Machines**: platform machine pairing + cards (capabilities, CLI versions,
  capacity, max sessions, auto-update, filesystem/device grants, who runs here: Every
  role of its agents runs here). **Compute machines**: the machines the platform runs
  itself. **Add a compute machine** adds one on another server, which then shows **Pair
  again** while it is offline and **Remove**. The list
  of user-paired machines, each removable by an admin (the owner is told).
- **Shares**: every share on the install, to people, agents and departments with its
  standing, and every link (target, creator, password or none, Buttons, opens,
  expiry); kind, agent and standing filters; each revocable, notifying nobody.
- **Reports**: the agent replies people flagged with **Report this reply** (the flag under
  each agent reply), newest first, with **Open chat** at that reply. **Handled** or
  **Dismiss** moves one to the **Closed** list, where **Restore** brings it back.
  **Delete** removes one after a confirmation. A report stays a year, also after its chat is deleted, and never leaves this install.
- **Monitoring**: Scheduled Tasks · Triggers · Notifications · Task History · Meetings
  — cross-agent, cross-user audit views.
- **Setup** (second in the list, beside Overview; the one page with tabs) — tabs in order:
  - **General**: company name; platform-wide agent instructions.
  - **AI Engines**: platform subscriptions, API keys, local endpoints, model lists +
    pricing per layer (Claude Code, Codex, Direct LLM) and, per custom/local model,
    its capability tier + one-line "good at" (builtins are fixed).
  - **OtoDock**: this install's version and whether a newer release is out;
    **License and Billing**.
  - **Audio**: chat audio policy; the **Dictation limit** (1 to 60 minutes, 15 by
    default); STT/TTS provider cards (keys, per-language voices, defaults).
  - **Phone**: phone servers (Twilio / FreePBX / Asterisk) · routes (agent, language, the
    caller's language, transfer targets, PIN, call log) · caller data · call prompts ·
    languages (which of the six languages automatic detection may pick on calls, in live
    voice and in dictation set to Automatic) · turn classifier · infrastructure · advanced
    tuning.
  - **Security**, in order:
    - require 2FA, passkey mode, password policy, SMTP
    - **Sharing**: Sharing to agents · Sharing to departments · External links · Links
      without a password · User directory when sharing · Longest share expiry
    - **Apps**: **Approval at every release**, off by default. On, every release of a new
      folder app waits for a person. The apps already there keep their setting.
    - Turnstile bot protection
    - **OAuth Bearer Allowlist**: no address is predefined. An MCP from the catalog adds its
      own, other addresses wait for an admin's Allow, also shown in the MCP's row. "Remove
      custom addresses" keeps every MCP's.
    - **API Keys**: every key on the install, each revocable. The switch beside the title
      stops every key at once, webhook senders included.
  - **System Settings**: timezone · session/login timeouts · "Allow users to pair their
    own remote machines" · offline-fallback toggles · interactive-terminal kill switch ·
    concurrency/idle timeout · memory knobs (the inline budget, the turns before a
    capture nudge, the growth cap a topic stops growing at, the entry cap one edit may
    add) · **Notebook** (how much of it loads into a prompt) · **Storage and Retention**
    (old chats' session files age out on this server
    and on the machines the chats ran on: the disk use counts the
    machines' files, with **Run cleanup now** and **Dry run**) · **Archive of removed
    people** (a deleted person's folders: kept 180 days by default, 0 keeps them for
    ever, its own on/off; the list with each archive's size and date, and **Delete
    now**) · **Storage Quotas** (an agent's shared folder, 50 GB by default, and each
    person's folder on an agent, 10 GB) · chat title
    generation (Auto: the first configured Direct LLM provider, Groq, then OpenAI, then
    Anthropic, then a local Ollama model, each with its small model; a pinned model
    keeps titling while its provider is configured) · **Automatic updates**, once a week,
    four boxes, all ticked and each its own. **MCPs** takes a release once it is seven days
    old, never a catalog source change (an admin's Switch) and never back. In **Apps** a
    version that changes what an app can do waits for a manager, in **Skills** one that
    changes more than its text waits for an admin, and **Agents** updates the community agents. The
    update history shows below once there is one. The Android and iOS apps ask
    each person for a store rating, twice at most. No card turns that off: the server's
    admin adds `OTODOCK_FORCED_SETTINGS={"store_review_enabled": false}` to `config.env` (the
    `.env` file on Docker) and restarts OtoDock.

## Quick answers to frequent "where/who" questions

| Ask | Answer |
| --- | --- |
| Connect my Claude/ChatGPT | User Settings → AI Engines *(any)* |
| Add an API key / local model for the platform | Setup → AI Engines *(admin)* |
| Add a user / change a role | Admin → Users *(admin)* |
| Let a user borrow platform credentials | Admin → Users → Platform API *(admin)* |
| Give an agent a tool | Agent Settings → MCPs *(manager)*; install first via Admin → MCP Servers *(admin)* |
| Enable a skill | Agent Settings → Skills *(manager)*; package install *(admin)* |
| Create a department / move an agent | Agents page → Departments *(admin/creator)*; Agent Settings → Configuration → Department *(a manager of the agent who is an admin, the department's creator, or a creator who manages all its agents)* |
| Share knowledge between agents | Agent Settings → Configuration → Shared Knowledge *(an admin, or a creator who manages the agent)* |
| Pair my laptop | User Settings → Remote Machines *(any, unless disabled)* |
| Pair a team server | Admin → Remote Machines *(admin)* |
| Add a server that runs chats for everyone | Admin → Remote Machines → Compute machines → **Add a compute machine** *(admin, only an install in Docker)* |
| Run a chat on my laptop | the chat's **Runs on** pill *(who can continue the chat)* |
| A task's name, machine, mode or who is told | Agent Settings → Monitoring → Scheduled Tasks → the row's **Settings** *(who may edit the task, Who is told on a shared task that notifies)* |
| Who a shared trigger tells | Agent Settings → Monitoring → Triggers → the trigger's form → **Who is told** *(who may edit the trigger)* |
| Set spending limits | Admin → Usage *(admin)* |
| Set disk quotas | Setup → System Settings → Storage Quotas *(admin)* |
| Delete a removed person's archived files, or change how long they are kept | Setup → System Settings → Archive of removed people *(admin)* |
| Configure voice | Setup → Audio *(admin)*; per-user prefs in User Settings → Audio |
| Set up phone numbers | Setup → Phone *(admin)* |
| Turn on the wake word | User Settings → General → Wake word *(any)* |
| Mint a webhook key | User Settings → Integrations *(any)* or Agent Settings → Monitoring → Triggers *(manager)* |
| Let an agent use another of my accounts (a second mailbox) | User Settings → Integrations → the account → Use this account for specific agents: tick the agent, **Make default** for the one its chats start on *(any)*. In a chat, ask the agent to switch: the chat reloads on that account |
| A tool just enabled is missing in this chat | Ask the agent to reload its chat: it continues by itself with a note *(who can continue the chat)* |
| Let an agent react to GitHub/Slack/… events | Agent Settings → MCPs → the MCP → one of its accounts → Subscribe to events *(manager)*, or Connected Accounts → Subscribe to events → Subscribe as: the agent |
| Approve an agent's tool/skill request | Admin → MCP Requests *(admin)* |
| Approve an app | its approval card, on the app *(its owner; editor+ for a shared app; a manager for the releases the card names, such as one that brings the app's keys to a changed program; admin)* |
| Share an app or a chat, make a link | the app's ⋯ menu → Share, or the chat's row → Share *(owner; editor+ for a shared app or a Shared only agent's chat; with an agent: editor+ on it too; with a department: admin)* |
| See or revoke every share or link, switch links off | Admin → Shares; Setup → Security → Sharing *(admin)* |
| Switch sharing to agents or departments off | Setup → Security → Sharing *(admin; new shares refused, existing ones stand)* |
| Set an app's secret | the app's ⋯ menu → Settings *(owner; a manager for a shared app, where an editor sees which are set)* |
| Roll back an app | the app's ⋯ menu → Roll back *(owner; editor+ for a shared app, a manager for some, as the menu says)*, or ask the agent |
| Create a check or make one mandatory | Agent Settings → Checks *(manager)*; to attach one to a chat, ask the agent *(any)* |
| Change how a department delegates | Agents page → Departments → the department's mode and reach *(admin, or the creator who made it)* |
| Remove someone's machine | Admin → Remote Machines *(admin)* |
| Let a contributor's chat run on our team server | Admin → Remote Machines → the machine card → Every role of its agents runs here *(admin; the machine has no sandbox)* |
| Pick the dictation language | hold the chat's microphone button, or User Settings → Audio *(any)* |
| A dictation stops by itself, or change how long one may run | Setup → Audio → Chat audio policy → **Dictation limit**, 1 to 60 minutes *(admin)*. It covers the speech service only: a dictation on the device has no such limit |
| Delete an agent's old chats | Agent Settings → Configuration → History → **Delete old history** *(admin, per agent; its managers read the period)* |
| Find words in a chat | Ctrl+F or Cmd+F in the chat, or a result of the search above the history. Each word is found where a word starts, with accents and capitals ignored. **Search them** loads older messages *(any)* |
| The message box went away while using an app | the screen is short of room: tap the pill at the bottom, or the handle at the top when there are several apps *(any)* |
| A shared chat reads "<name> is working in this chat. Please wait until the agent has finished." | the agent works for another person there: write when it has finished *(a manager of the agent can stop it)* |
| Find a message sent while the agent was busy | the "queued" bubbles with a dashed edge at the end of the conversation *(any; the x takes it back, Edit returns it to the composer)* |
| Retry a turn that stopped with a card | **Resume** on the card when the turn had started, **Send again** when nothing ran *(who can continue the chat, once no turn runs)* |
| Sign in to a hosted MCP server that signs people in itself | User Settings → Integrations → Connected Accounts *(any)*; the install's registration at the vendor is under Admin → MCP Servers → Forget *(admin)* |
| Switch a machine's automatic updates off | Admin → Remote Machines → the machine card *(admin)*, or for one's own computer User Settings → Remote Machines *(the person who paired it)* |
| A machine reads "Its sessions cannot reach OtoDock" | it is repairing its local link, and a new chat there is refused until it heals. Past a minute, restart the satellite on that machine *(whoever runs the machine)* |
| An account card says **Reconnect needed** | **Edit** on the card under User Settings → Integrations, then **Reconnect** *(the account's owner, who for an agent's service account is the manager who bound it)*. The open card says why: its access expired, the vendor ended the grant, or the vendor no longer accepts its access. Until then a new session goes without the tools that use it |
| Allow the sign-in addresses an MCP needs | **Allow these addresses** in the MCP's row under Admin → MCP Servers, or Setup → Security → OAuth Bearer Allowlist *(admin)*. An MCP from the catalog adds its own server's address |
| See the running version, or whether a newer release is out | Setup → OtoDock *(admin)* |
| Whether now is a good moment to update | `otodock-admin.sh status` on the server: "Idle. A good moment to update." or what is busy *(whoever runs the server)* |
| A chat shows "Continued after a restart" | the platform restarted and the chat went on by itself, so nobody has to do anything *(any)* |
| A chat says "The reply was cut short when the platform restarted" | it did not continue by itself (a restore, more than a day down, three continues in a row): **Resume**, or send a message *(who can continue the chat)* |
| Back up or restore the install | `backup.sh` and `restore.sh` on the server *(admin)* |
| Let an agent transfer a caller, follow the caller's language, or ask for a PIN | Setup → Phone → the route *(admin)* |
| Upload a whole folder | drop it on the chat or the workspace *(any)* |
| "Connect from the address in DASHBOARD_PUBLIC_URL" when connecting an account | open the dashboard at that address *(any)* |
| Nobody can sign in (a lost admin password, a lost authenticator) | `otodock-admin.sh` for the running release, from the install folder: `user reset-password <email>` or `user disable-2fa <email>`, and `user sign-out-everywhere <email>` ends every sign-in of a person *(whoever runs the server)* |
| Limit or turn off meetings | Admin → MCP Servers → Meeting Rooms → Max parallel meeting participants per user *(admin; 0 turns meetings off)* |
| Report a reply, or read what people reported | the flag under the reply, **Report this reply** *(any)*, read under Admin → Reports *(admin)* |
| Narrow which repositories an agent reaches, or make it read only | for the agent's own work, Agent Settings → MCPs → beneath one of the agent's GitHub accounts, **GitHub reach** *(manager)*. For your own chats, User Settings → Integrations → the GitHub account → beneath the agent *(any)* |
| Let an agent's people use an SSH host | Admin → MCP Servers → **SSH** → an instance per host, given to the agent *(admin)*. Its managers and editors then reach it |
| Add an app from the community catalog to an agent | Agent Settings → Apps → **Browse community**, or **Add from the community** in an empty Apps panel *(a manager of the agent)*; Admin → Community Apps *(admin)* |
| Stop apps, skills or agents from updating by themselves | Setup → System Settings → Automatic updates, a box per kind *(admin)*; one agent: Configuration → Persona → Update this agent automatically *(manager)* |
| "The server's disk is almost full, so new work cannot start now." | free space on the disk that holds the agents' files: below 5 GB free no new chat, task or meeting starts, and work that runs goes on *(whoever runs the server)* |
| A document says "This file was changed after you opened it, so your changes are not saved." | **Overwrite** in the editor keeps your version, and the other goes to the Recover bin *(any who may edit it)* |
| The chat shows "A tool could not sign in" | its line names who fixes it: an admin under Admin → MCP Servers, or the person who saved the key or connected the account under User Settings → Integrations |
| Why a setting is there | the small round **i** beside its label *(any)* |
| Let an agent act on chosen GitHub repositories only | connect GitHub through the GitHub App and **Install on GitHub** under User Settings → Integrations *(any)*, then pick that installation as the agent's identity on Agent Settings → MCPs *(manager)*; an admin registers the GitHub App first under Admin → MCP Servers |
