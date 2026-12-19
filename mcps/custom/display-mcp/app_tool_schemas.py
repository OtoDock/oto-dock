"""The tool schemas of display-mcp's app and Dock tools (``app_tools``
answers them): what each tool takes and what its description tells the
agent, with the agent's mode scopes read once from the environment."""

import os

from mcp.types import Tool, ToolAnnotations

# visibility-modes: the agent's mode scopes filter pin_app's `visibility`
# enum so the LLM can't pick an ownership this agent's mode lacks; the
# default mirrors OTO_DEFAULT_SCOPE (the platform's effective default —
# viewer-clamped server-side too). Same pattern as schedules-mcp.
AVAILABLE_SCOPES = [
    s for s in (os.environ.get("OTO_AVAILABLE_SCOPES", "") or "").split(":")
    if s in ("user", "agent")
] or ["user", "agent"]
_DEFAULT_SCOPE = (
    os.environ.get("OTO_DEFAULT_SCOPE")
    or os.environ.get("PROXY_TASK_SCOPE")
    or os.environ.get("OTO_SCOPE")
    or "user"
)
SCOPE_DEFAULT = _DEFAULT_SCOPE if _DEFAULT_SCOPE in AVAILABLE_SCOPES else AVAILABLE_SCOPES[0]

_VISIBILITY_ARG = {
    "type": "string",
    "enum": AVAILABLE_SCOPES,
    "description": (
        "Disambiguate a slug pinned both shared ('agent') "
        "and personal ('user'). Omit to auto-detect."
    ),
}


APP_TOOLS: list[Tool] = [
    Tool(
        name="pin_app",
        description=(
            "Pin or update a standing APP. The same slug upserts. An app "
            "is an HTML dashboard the user opens any time from the chat "
            "page's apps button, and it outlives every chat. Use it for "
            "recurring surfaces, like a morning brief, a project status or "
            "a home dashboard, and for a deliverable someone opens from a "
            "link, like an offer, a comparison or a form. For a one-off "
            "visual in THIS conversation use display_ui instead. "
            "Same sandboxed rendering as display_ui (kit + Tailwind "
            "available; Tailwind + mobile-responsive layout are REQUIRED "
            "for apps — see the skill). Buttons may invoke DECLARED "
            "actions only, via otodock.action('<id>', args): declare them "
            "in `actions`; the user approves the manifest before any "
            "button works (the ack tells you the approval state — relay "
            "it). Re-pinning with new html live-reloads open tabs: that "
            "is how a scheduled task refreshes an app. If the user "
            "unpinned an app from their dashboard, pin_app(slug) alone "
            "RESTORES it — file, actions and approval intact (list_apps "
            "marks such slugs 'unpinned'); never rebuild what still "
            "exists. `scope` pins a Dock dashboard instead: "
            "scope='chat' binds it to THIS chat (opened from the chat's "
            "Dock button), scope='project' to this chat's delegation "
            "project (shown beside the live lane cards) — one dashboard "
            "per chat/project, and a scoped re-pin REPLACES it (see the "
            "skill's Scoped dashboards section)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {
                    "type": "string",
                    "description": (
                        "Stable identity, 1-40 chars [a-z0-9-]. Reuse to "
                        "update; check list_apps before inventing one."
                    ),
                },
                "title": {
                    "type": "string",
                    "description": "Tab title shown to the user.",
                },
                "html": {
                    "type": "string",
                    "description": (
                        "HTML body fragment (markup + <style>/<script>), "
                        "max 2MB. Required on first pin UNLESS "
                        "apps/<slug>.html already exists in your scope "
                        "(re-pin reuses it) or apps/<slug>/app.json does "
                        "(a folder app: the pin is a deploy_app, and "
                        "`actions` is ignored — app.json carries them); "
                        "omit to update only metadata/actions. Saved to "
                        "apps/<slug>.html in your scope workspace."
                    ),
                },
                "actions": {
                    "type": "array",
                    "description": (
                        "Declared-actions manifest (≤32). Each: {id, label, "
                        "type: 'fire_task'|'send_prompt'|'mcp_tool'|'data_feed'|'platform', "
                        "task_id? (fire_task — must be a scheduled or trigger task of this agent), "
                        "prompt? (send_prompt — may use {{arg}} placeholders filled from the "
                        "otodock.action args), new_chat? (send_prompt — true makes the button "
                        "start a new chat each time), mcp?/tool?/fixed_args? (mcp_tool — calls ONE tool "
                        "on one of this agent's MCPs directly, no agent turn), feed? (data_feed — "
                        "subscribe the page to a read-only live platform feed via otodock.feed: "
                        "'active_chats', 'project_lanes', 'sessions', 'tasks', 'notifications', "
                        "'trigger_fires', 'file_changes', 'checks', 'check_verdicts'), method? "
                        "(platform — a request the page "
                        "makes via otodock.platform: 'viewer.me', 'integrations.status', "
                        "'tasks.run_result', 'notifications.create', 'app.audience' (who uses the "
                        "app: its members, the agents it is placed in and the people it is shared "
                        "with; on a page, editors and up of this agent, the owner of a personal "
                        "app or an admin), "
                        "'viewer.data.read' / 'viewer.data.write' (a small document per viewer, "
                        "each page its own; single-file apps only)), min_role? "
                        "('contributor'|'editor'|'manager' "
                        "— the lowest agent role that may use the action; every member otherwise; "
                        "'external' opens a tool or task button to a shared link's visitors too), "
                        "args_schema? (fire_task/mcp_tool/platform — flat JSON-Schema object of "
                        "scalar props gating page-supplied args; strings need maxLength or enum; "
                        "see the skill; 'viewer.data.write' takes its doc or patch object with "
                        "none). Every viewer reads their own slice of a feed or method. "
                        "Omit to keep the current manifest; [] clears it. Changing it requires "
                        "user re-approval."
                    ),
                    "items": {"type": "object"},
                },
                "make_default": {
                    "type": "boolean",
                    "description": "Make this the default (first) tab.",
                },
                "scope": {
                    "type": "string",
                    "enum": ["standing", "chat", "project"],
                    "description": (
                        "Where the app lives. 'standing' (default): the "
                        "apps strip, outliving every chat. 'chat': THIS "
                        "chat's Dock dashboard (progress boards for "
                        "plan-scale work). 'project': this chat's "
                        "delegation project Dock (plan overview + live "
                        "lanes; errors if the chat has no project). Ids "
                        "resolve from your session — never passed."
                    ),
                },
                "visibility": {
                    "type": "string",
                    "enum": AVAILABLE_SCOPES,
                    "default": SCOPE_DEFAULT,
                    "description": (
                        f"WHO sees it (default for this agent: "
                        f"`{SCOPE_DEFAULT}`; orthogonal to `scope`). "
                        "'agent' = one shared dashboard for every user "
                        "of this agent (needs editor+ when a human "
                        "drives the session); 'user' = the current "
                        "user's personal dashboard. Omit for the "
                        "agent's default; override only when the "
                        "intent is explicit (e.g. \"pin this for the "
                        "whole team\" / \"just for me\")."
                    ),
                },
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
    ),
    Tool(
        name="unpin_app",
        description=(
            "Retire a pinned app by slug (your scope) — removes the "
            "registration, its actions manifest AND its approval; the "
            "apps/<slug>.html workspace file stays. (The dashboard's X "
            "only hides an app — pin_app(slug) restores those.) A slug "
            "pinned both shared and personal needs `visibility` to pick "
            "one; otherwise it auto-detects."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
    ),
    Tool(
        name="list_apps",
        description=(
            "List the pinned apps in your scope (shared + the "
            "session user's personal ones) with slug, title, path, "
            "declared actions, and approval state, plus the apps a share "
            "placed in this agent (another agent's, named by their home "
            "agent and slug with their id, the role you act at and their "
            "exported methods: call those with your session token by id; "
            "never re-pin them). Entries marked "
            "'unpinned' were removed from the user's dashboard — "
            "pin_app(slug) restores one with approval intact. Check "
            "before pin_app so slugs are reused deliberately."
        ),
        inputSchema={"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    ),
    Tool(
        name="app_push",
        description=(
            "Change what an OPEN app shows right now, without re-pinning: "
            "relays a small JSON payload to every open frame of the app; "
            "the page receives it as an `otodock:push` window event "
            "(`otodock.onPush(cb)`). For \"look here\", \"point at lane "
            "three\", \"the value just changed\". Nothing is stored: a "
            "viewer who opens the app later sees nothing of it, so "
            "durable data belongs in app_state. Same authority as "
            "pin_app, no approval. Up to 32 KB, ten per second per app."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "payload": {
                    "description": "Any JSON the page understands (at most 32 KB).",
                },
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug", "payload"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
    ),
    Tool(
        name="app_state",
        description=(
            "Write the app's STATE DOCUMENT: one JSON object per app that "
            "the platform stores and every viewer's page reads "
            "(`otodock.state`, delivered live as the `otodock:state` "
            "window event). The data of a dashboard whose layout is the "
            "HTML: a description on a card, a status, a list. Pass `patch` "
            "(a merge patch: objects merge key by key, null deletes a key, "
            "anything else replaces) or `doc` (the whole new document). "
            "Survives reloads, needs no re-pin and no server. Up to 64 KB, "
            "two writes per second per app. Same authority as pin_app, no "
            "approval. Only you write it: when a viewer should change "
            "something, give them a button and update the state from the "
            "action."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "patch": {
                    "type": "object",
                    "description": "A merge patch onto the current document.",
                },
                "doc": {
                    "type": "object",
                    "description": "The whole new document (replaces everything).",
                },
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    ),
    Tool(
        name="open_app",
        description=(
            "Put one of your apps on the user's screen: the \"have a look "
            "at this\" moment after you built or changed it. In the chat "
            "the user is in, the app opens right away (the overlay, or "
            "the Dock for a chat-scoped one); on another page they get a "
            "notice with an Open button. An app a share placed in this "
            "agent opens too (pass agent, its home agent, when one of "
            "this agent's own apps or another placed app shares the slug): it arrives as the "
            "notice with Open, never in this agent's overlay. Only for a "
            "session with a human, only on a screen they are using, a few "
            "times a minute. The result says opened, no_screen, hidden "
            "(they parked the app off their strip; for a placed app, off "
            "this agent's strip) or off (they turned this off in "
            "settings): say so instead of retrying."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "agent": {
                    "type": "string",
                    "description": "The home agent of an app a share placed in this agent "
                                   "(as list_apps names it); omit for this agent's own apps.",
                },
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
    ),
    Tool(
        name="rollback_app",
        description=(
            "Point an app back at its previous release. Every pin_app "
            "keeps a copy of what viewers were served (the last three); "
            "this switches the app to the one before the current, at "
            "once, on every open screen. The working file apps/<slug>.html "
            "is untouched, so the next pin_app cuts a fresh release from "
            "it. For an app with a server the database is rolled back "
            "too: app.db is restored from the copy taken before the "
            "current release went live (writes since then are lost; a "
            "snapshot of them is kept beside the releases), and it is "
            "refused while a release waits for approval. Use it when a "
            "deploy broke something and the fix will take a moment. 'no "
            "previous release' means there is nothing to go back to. A "
            "roll back that brings an app's keys to another program is a "
            "person's, from the app's menu: the answer says so."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
    ),
    Tool(
        name="deploy_app",
        description=(
            "Deploy a FOLDER app: apps/<slug>/ with app.json (title, actions, "
            "files, egress, and the blocks handlers / exports / bindings / "
            "requires / steps / secrets / inbound / external — see the skill's "
            "'Apps with a server'; a secret is a NAME a person sets a value for "
            "after the deploy, never a value in the folder; an inbound hook is a "
            "public route a vendor's signed events wake a handler through; "
            "external says what a shared link may do — the sites it may open, "
            "the routes that need a bot check, how long a visitor stays "
            "logged in), "
            "client/index.html (+ assets) and an optional "
            "server/index.ts run on Bun in its own sandbox with its own SQLite "
            "at /app/data (see the skill's 'Apps with a server'). Copies the "
            "folder into the next release, starts the new server next to the "
            "old one and switches only when it answers /_health — a broken "
            "server leaves the previous release running and the result says "
            "why. A changed app.json (or the app's 'deploys need approval' "
            "switch, a required secret with no value yet, a server where the "
            "live release has none, a changed program of an app that holds "
            "secrets, or a deploy from a session that runs below "
            "its person's role) lands as a PENDING "
            "release until a person approves it on the card: relay 'pending "
            "approval' and the `waiting` reason to the user. Run check_app "
            "first. pin_app(slug) on such a folder does the same thing."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug (the folder name under apps/)."},
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
    ),
    Tool(
        name="check_app",
        description=(
            "Validate a folder app before deploying: app.json (schema, action "
            "targets, file prefixes, egress hosts, handler names and crons, "
            "exports, bindings, requires, steps, secrets, inbound, external — the "
            "reply's `manifest` says which blocks parsed), the caps, client/index.html, "
            "and a SMOKE start of the server on a scratch port with scratch "
            "data (the live database is never touched). Returns what would "
            "refuse a deploy, the warnings under 'Worth fixing', and four "
            "pictures of the page: phone, tablet and desktop, then the other "
            "theme. Read them before you deploy. A server that does not "
            "start returns the reason and its first log lines."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
    ),
    Tool(
        name="deploy_status",
        description=(
            "The deploy state of an app: the live release, a release waiting "
            "for approval and what it changes, the server's state (up, "
            "starting, backoff with the error, quota_full, static, secrets), "
            "whether the manifest is approved, each declared secret and "
            "whether a person has set it, never the value. Ask a manager or "
            "the owner to set a missing one in the app's Settings. It also "
            "lists the app's last ten wakes with their verdicts: read them "
            "when a handler is not firing."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    ),
    Tool(
        name="describe_app",
        description=(
            "What another app OFFERS to apps that bind to it: "
            "its exported methods, snapshots and events with their descriptions "
            "and role floors, so you can build against it without reading its "
            "code, and the guide its author wrote for you when it brings one. "
            "The app-authoring skill's 'Bindings' says more. Reachable: this agent's own apps, "
            "your own apps on this agent, the apps of agents this "
            "agent delegates to, the apps of agents the current user is a "
            "member of, and the apps a share placed in this agent (list_apps "
            "names them); anything else is 'no app to bind to'. To use one "
            "from your server, declare it in your app.json: \"bindings\": "
            "[{\"name\": \"crm\", \"agent\": \"<agent>\", \"app\": \"<slug>\"}] "
            "— the user approves the binding on your card, the target's editor "
            "approved its exports. When this agent is in a department installed "
            "from a set and the app's agent is the member it holds for a template, "
            "the binding names that agent by the template's slug, so the same "
            "app.json works in every department from the set. An app placed here you may also call from "
            "this session: POST $PROXY_URL/v1/apps/<app_id>/api/<method> with "
            "your session token, at your role here as the share gives it; its "
            "other routes stay out of reach, and a placement opens no binding: "
            "your server reaches it only over the usual edge (this agent's "
            "delegation for a shared app, your membership for your personal app)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "agent": {"type": "string", "description": "The agent that owns the app (default: this agent)."},
                "slug": {"type": "string", "description": "The app's slug."},
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    ),
    Tool(
        name="export_app",
        description=(
            "Pack a folder app's WORKING folder as apps/<slug>.otoapp in the same "
            "scope: the files a release would take, the "
            "app.json with its buttons by slug, and the tasks those buttons point "
            "at — never the database, never node_modules. Send it with send_file, "
            "or drop it in another agent's workspace and import_app it there: that "
            "copy then follows this app, and its card offers each newer release of "
            "it. The app-authoring skill's 'Blueprints' says more."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
    ),
    Tool(
        name="import_app",
        description=(
            "Install a .otoapp bundle from the workspace as an app of this agent: "
            "the folder lands at apps/<slug>/, the bundle's tasks are created for "
            "this scope and the buttons re-pointed at them, and release 1 WAITS FOR "
            "THE USER'S APPROVAL on the card — an import is never pre-approved, "
            "say so. The copy follows the app it was exported from: when that app "
            "releases again, the card here offers the update. Refused when a button "
            "names an MCP this agent lacks (the message names it: ask an admin to "
            "assign it, then import again)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "The bundle in the workspace, e.g. apps/board.otoapp."},
                "visibility": _VISIBILITY_ARG,
                "slug": {"type": "string", "description": "Install under another slug (default: the bundle's)."},
            },
            "required": ["path"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
    ),
    Tool(
        name="preview_app",
        description=(
            "Start the WORKING TREE of a folder app as a preview for the owner "
            "or an editor, with its own copy of the data (seeded from the live "
            "database, or empty when its manifest, its program or the app's "
            "approval switch waits for a person; changes there are thrown away), and return the URL "
            "they open. Everyone else keeps seeing the live release. Use it to "
            "let the user try a change before deploy_app."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
    ),
    Tool(
        name="screenshot_app",
        description=(
            "SEE a deployed folder app the way a viewer does, without deploying: "
            "the platform loads the page in its own headless browser at phone, "
            "tablet and desktop widths plus the other theme and returns the "
            "pictures with the verdict (page errors, blocked requests, a page "
            "that never became ready). Default: your WORKING folder on scratch "
            "data (the live database is never touched); source 'live' looks at "
            "the release viewers see. as_person draws the live app as the person "
            "you are talking with sees it, with their data. Only in their own "
            "chat. Nothing is pressed. deploy_app and check_app run the same "
            "render by themselves and attach the pictures, so call this to look "
            "again after an edit, not after every deploy. Takes up to a minute."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "visibility": _VISIBILITY_ARG,
                "source": {"type": "string", "enum": ["working", "live"],
                           "description": "The working folder (default) or the live release."},
                "as_person": {"type": "boolean",
                              "description": "Draw the live app as the person of this chat sees it "
                                             "(source 'live'). Only in their own chat."},
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
    ),
    Tool(
        name="app_logs",
        description=(
            "The last lines of a folder app's server log (stdout and stderr, "
            "timestamped) and its state — read them when a deploy failed or "
            "the user says the app is down."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "tail": {"type": "integer", "description": "How many lines (default 200, max 2000)."},
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    ),
    Tool(
        name="purge_app",
        description=(
            "DELETE a folder app with everything it owns: the registration, "
            "the releases, the DATABASE and the apps/<slug>/ folder. Not the "
            "unpin (which keeps the folder and the data): this is for an app "
            "that is done for good. Only on the user's explicit word, and pass "
            "confirm=<slug> to prove it."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "confirm": {"type": "string", "description": "The slug again."},
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug", "confirm"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
    ),
    Tool(
        name="restart_app",
        description=(
            "Stop and start a folder app's server (the live release). Open "
            "pages reconnect by themselves."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
    ),
    Tool(
        name="link_item",
        description=(
            "Link this chat to one item of an app (a candidate, a ticket, an "
            "order), so a prompt button that names its item's chat "
            "(chat_of in the button) sends its note here. Call it from the "
            "chat that works on the item, once the item has its key. The "
            "platform takes the chat from this session, never from your "
            "words; a meeting, a call and an app's button link none. On a "
            "shared app it takes the editor role. A newer link of the same "
            "item wins. Use an id that says nothing about the item as its "
            "key: anyone who may press the button can learn whether a key "
            "has a chat."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "The app's slug."},
                "item": {
                    "type": "string",
                    "description": "The item's key as the app names it: 1 to 128 letters, digits, "
                                   "dots, colons, dashes or underscores.",
                },
                "visibility": _VISIBILITY_ARG,
            },
            "required": ["slug", "item"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    ),
    Tool(
        name="pin_file",
        description=(
            "Pin an EXISTING workspace text/markdown file to the chat or "
            "project Dock as a read-only row: collapsed by default, the "
            "user expands it to a rich markdown render that live-updates "
            "as the file changes — zero upkeep from you. The right tool "
            "for living documents (a plan file on the project Dock, a "
            "spec, meeting notes): NEVER build an app just to show a "
            "file. Re-pinning the same path updates the title. On a "
            "remote machine the platform mirror is what renders — edits "
            "appear after the end-of-turn sync."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Workspace-relative path of an existing text "
                        "file (e.g. projects/hero-video/plan.md). "
                        "Renderable types: .md (rich), plus plain-text "
                        "code/config types."
                    ),
                },
                "title": {
                    "type": "string",
                    "description": "Row title (default: the filename).",
                },
                "scope": {
                    "type": "string",
                    "enum": ["chat", "project"],
                    "description": (
                        "'chat' (default): THIS chat's Dock. 'project': "
                        "this chat's delegation project Dock (errors if "
                        "the chat has no project). Ids resolve from your "
                        "session — never passed."
                    ),
                },
            },
            "required": ["path"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    ),
    Tool(
        name="unpin_file",
        description=(
            "Remove a Dock file pin by path (the file itself stays). "
            "Omit 'path' to clear every file pin of the scope."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "The pinned file's path."},
                "scope": {"type": "string", "enum": ["chat", "project"],
                          "description": "Which Dock (default 'chat')."},
            },
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    ),
]
