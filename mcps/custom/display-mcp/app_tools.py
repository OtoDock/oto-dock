"""The app and Dock tools of display-mcp: pinned apps, the
live-app hooks, releases and Dock file pins. Thin by design — the proxy
hook owns scope resolution, path confinement, manifest validation, the
satellite push and the live-reload broadcast; this module builds the
request and words the answer. Kept apart from ``display_server.py`` (the
media and artifact server) so each side stays within the platform's
file-size rule.
"""

import os
import re

import httpx
from mcp.types import ImageContent, TextContent

from _refusal import refused
from app_tool_schemas import (
    APP_TOOLS as APP_TOOLS,
    AVAILABLE_SCOPES as AVAILABLE_SCOPES,
    SCOPE_DEFAULT as SCOPE_DEFAULT,
)

PROXY_URL = os.environ.get("PROXY_URL", "")
PROXY_API_KEY = os.environ.get("PROXY_API_KEY", "")
SESSION_ID = os.environ.get("OTO_SESSION_ID", "")


# UI artifact content cap (mirrors the /v1/hooks/ui limit — checked here too
# so an oversized artifact fails with a clear message before the POST).
MAX_UI_HTML_BYTES = 2 * 1024 * 1024

#: The platform's form of an app's slug (``services/apps/slugs.py``).
APP_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
# The guide's frame, opening or closing, in any case and with any spaces.
_GUIDE_TAG = re.compile(r"<\s*/?\s*app-guide\b[^>]*>", re.IGNORECASE)



def _artifact_read_candidates(raw: str) -> list[str]:
    """Local filesystem candidates for an existing artifact at ``raw``.

    Only used for the html-less re-display flow, and only in THIS process's
    namespace, where the CLI's own Edit writes land. ``save_path`` is a
    declared path argument: on a paired computer ``raw`` is the platform's
    answer, the computer's own absolute path, and it is opened as it came.
    In the sandbox the virtual paths are mounted for real, and a relative
    one is joined to ``OTO_WORKSPACE_DIR`` (the hook's documented
    workspace-relative form). A folder has no second name: the one beside it
    lies above what was answered. What stays is the ``.ssh`` folder's
    ``config``, the one name there a chat may read, tried with ``.html`` on.
    """
    workspace = os.environ.get("OTO_WORKSPACE_DIR", "")
    if not workspace and not os.path.isabs(raw):
        return []
    path = os.path.join(workspace, raw)
    # The hook forces .html on save — accept an extensionless echo of the path.
    if path.lower().endswith(".html") or os.path.isdir(path):
        return [path]
    return [path, path + ".html"]


def _read_artifact_file(raw: str) -> tuple[str | None, str]:
    """Read an existing artifact's current content; returns (html, error)."""
    for candidate in _artifact_read_candidates(raw):
        try:
            with open(candidate, "rb") as f:
                data = f.read(MAX_UI_HTML_BYTES + 1)
        except OSError:
            continue
        if len(data) > MAX_UI_HTML_BYTES:
            return None, (
                f"Error: the artifact file at {raw} exceeds the 2MB cap."
            )
        if not data.strip():
            return None, (
                f"Error: the artifact file at {raw} is empty — pass 'html'."
            )
        return data.decode("utf-8", errors="replace"), ""
    return None, (
        f"Error: no artifact file found at '{raw}' — pass 'html' to create "
        f"it, or use the exact path a previous display_ui ack returned."
    )




def _findings_text(slug: str, data: dict, again: str) -> str:
    """The static checks' answer in words: the
    problems that refused the step with file, line and fix, or the warnings
    worth fixing after a step that went through."""
    rows = data.get("findings") or []
    fails = [f for f in rows if f.get("severity") == "fail"]
    warns = [f for f in rows if f.get("severity") != "fail"]
    line = lambda f: f"  {f.get('file')}:{f.get('line')} {f.get('rule')}: {f.get('message')}"
    out = ""
    if fails:
        out = (f"'{slug}' is NOT ready: {len(fails)} problem(s) the sandbox would hit:\n"
               + "\n".join(line(f) for f in fails) + f"\nFix them and {again}.")
    if warns:
        out += ("\n" if out else "") + "Worth fixing:\n" + "\n".join(line(f) for f in warns)
    return out


def _program_text(files: list) -> str:
    """The first five files of a program a release changes, with a mark when
    the list goes on: the card names the rest under its Details."""
    return ", ".join(files[:5]) + (", …" if len(files) > 5 else "")


def _folders_text(data: dict) -> str:
    """The folders the manifest's ``files.create`` declares, in words: what a
    deploy, an approval or a rollback made (``{created, kept, skipped}``) or,
    from ``deploy_status``, how each stands now (``[{path, state}]``). Empty
    when the answer carries no ``folders``."""
    folders = data.get("folders")
    if isinstance(folders, list):
        said = {"present": "is there", "missing": "is missing, and the next approved release makes it again",
                "blocked": "is blocked by a file or a link in the way"}
        parts = [f"{f.get('path')} {said.get(f.get('state'), f.get('state'))}" for f in folders]
        return ("Folders: " + ". ".join(parts) + ".") if parts else ""
    if not isinstance(folders, dict):
        return ""
    parts = []
    if folders.get("created"):
        parts.append("Made " + ", ".join(folders["created"]))
    if folders.get("kept"):
        kept = folders["kept"]
        parts.append(", ".join(kept) + (" was" if len(kept) == 1 else " were") + " already there")
    parts += [f"Not made {s.get('path')}, because {s.get('reason')}" for s in folders.get("skipped") or []]
    return ("Folders: " + ". ".join(parts) + ".") if parts else ""


def _render_parts(data: dict) -> tuple[str, list[ImageContent]]:
    """The rendered check's verdict in words and its pictures:
    what the proxy's headless browser saw of the page,
    handed to the agent as images so it can judge the layout itself."""
    render = data.get("render") or {}
    if not render:
        return "", []
    images = [
        ImageContent(type="image", data=im["jpeg_b64"], mimeType="image/jpeg")
        for im in render.get("images") or [] if im.get("jpeg_b64")
    ]
    text = str(render.get("summary") or "")
    if images:
        names = ", ".join(f"{im.get('name')} ({im.get('width')}px)" for im in render.get("images") or [])
        text += f"\nPictures, in order: {names}."
    for key, label in (("errors", "Page errors"), ("csp", "Blocked by the policy"),
                       ("failed_requests", "Failed requests")):
        rows = render.get(key) or []
        if rows:
            text += f"\n{label}:\n" + "\n".join(f"  {_render_row(r)}" for r in rows[:10])
    return text, images


def _render_row(r) -> str:
    if not isinstance(r, dict):
        return str(r)[:200]
    return " ".join(str(v)[:120] for v in r.values() if v not in (None, ""))


#: What a tool answers when its session was started without the platform's
#: address (a session the platform gave no callback, a server run by hand).
NO_ADDRESS = "The tool cannot reach the OtoDock platform: this session was started without its address."
#: What was not done when a hook refuses the call, before the route's own
#: sentence: one for every hook, which ``_post_hook`` does not tell apart.
HOOK_REFUSED = "The platform did not take the step."


def _older_program(response: httpx.Response) -> bool:
    """The refusal of a paired computer's program that predates the hook (its
    tunnel's own code, which never reaches the agent as a word)."""
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("error") == "path-not-allowlisted"


async def _post_hook(path: str, payload: dict, *, read: float = 60.0) -> tuple[dict | None, str]:
    """POST a hook with the session JWT; returns (json, "") or (None, error).
    ``read`` stretches for the hooks that render the page (a browser start,
    three widths, a server that may take its 20 s to answer)."""
    if not PROXY_URL:
        return None, NO_ADDRESS
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=read, write=30.0, pool=5.0),
        ) as client:
            resp = await client.post(
                f"{PROXY_URL}{path}",
                json=payload,
                headers={
                    "Authorization": f"Bearer {PROXY_API_KEY}",
                    "Content-Type": "application/json",
                },
            )
            resp.raise_for_status()
            return resp.json() or {}, ""
    except httpx.HTTPStatusError as e:
        # A refusal that is one sentence (nothing found, the renderer busy)
        # reads as that sentence.
        if e.response.status_code in (404, 429):
            try:
                detail = e.response.json().get("detail")
            except (ValueError, AttributeError):
                detail = None
            if isinstance(detail, str) and detail:
                return None, detail[:300]
        if _older_program(e.response):
            return None, "path-not-allowlisted"     # its callers say what an older program means
        return None, refused(HOOK_REFUSED, e.response)
    except httpx.TimeoutException:
        return None, (f"no answer within {int(read)} s — the step may still finish on the "
                      "platform; read deploy_status before trying again")
    except (httpx.HTTPError, ValueError) as e:
        return None, str(e) or type(e).__name__


async def _handle_pin_app(arguments: dict) -> list[TextContent]:
    """Pin/update a standing app. Thin like display_ui: the proxy hook
    owns scope resolution, path anchoring, manifest validation, the
    satellite push, and the live-reload broadcast."""
    slug = (arguments.get("slug") or "").strip()
    if not slug:
        return [TextContent(type="text", text="Error: 'slug' is required.")]
    html_content = arguments.get("html") or ""
    if not html_content.strip() and APP_SLUG_RE.fullmatch(slug.lower()):
        # Opportunistic freshness on html-less re-pin: if the app file is
        # readable HERE (where the CLI's Edit writes land), forward its
        # current content so a satellite-side edit goes live NOW instead of
        # at turn-end sync. Unreadable/missing → keep the classic semantics
        # (empty html = the hook keeps the existing platform-side file), so
        # restore-after-unpin still works from any machine. Only a slug by
        # its form names a file here; the hook refuses any other.
        refreshed, err = _read_artifact_file(f"apps/{slug}.html")
        if not err and refreshed:
            html_content = refreshed
    if html_content and len(html_content.encode("utf-8")) > MAX_UI_HTML_BYTES:
        return [TextContent(
            type="text",
            text="Error: html exceeds the 2MB app cap — trim embedded assets.",
        )]
    payload = {
        "session_id": SESSION_ID,
        "slug": slug,
        "title": (arguments.get("title") or "").strip(),
        "html": html_content,
        "actions": arguments.get("actions"),
        "make_default": bool(arguments.get("make_default", False)),
        "scope": (arguments.get("scope") or "standing").strip().lower(),
        # Ownership (S1). Empty = the proxy resolves the session's effective
        # default — same value SCOPE_DEFAULT advertises, kept server-side so
        # the two can't drift.
        "visibility": (arguments.get("visibility") or "").strip().lower(),
    }
    # A folder pin is a deploy (the page is rendered before it goes live).
    data, err = await _post_hook("/v1/hooks/apps/pin", payload, read=240.0)
    if data is None:
        return [TextContent(type="text", text=f"Error pinning app: {err}")]
    if "approval" not in data:
        # A single-file pin's answer names its approval. A refusal, a
        # folder's deploy and the page a session below its person's role
        # pinned, which waits for a person, answer as a deploy does.
        return _deploy_reply(slug, data, "pin_app again")
    warned = _findings_text(slug, data, "") if data.get("findings") else ""
    approval = data.get("approval", "none")
    note = {
        "approved": "Actions are approved and live.",
        "pending user approval": (
            "Actions are PENDING USER APPROVAL — tell the user to open the "
            "apps panel and approve them before the buttons work."
        ),
        "none": "No actions declared.",
    }.get(approval, "")
    restored = (data.get("replaced") or data.get("restored")
                or data.get("reused_file") or "")
    pin_scope = data.get("pin_scope", "standing")
    where = {
        "chat": "this chat's Dock",
        "project": "the project's Dock",
    }.get(pin_scope, "the apps strip")
    release = data.get("release")
    return [TextContent(
        type="text",
        text=(
            f"Pinned app '{slug}' ({data.get('scope', '')}, on {where}, "
            f"saved at {data.get('path', '')})."
            + (f" Release {release} is what viewers see now." if release else "")
            + (f" NOTE: {restored}." if restored else "")
            + f" {note} Re-pin with the same slug to update; open tabs "
            f"live-reload."
            + (f"\n{warned}" if warned else "")
        ),
    )]


async def _handle_file_pin_hook(op: str, arguments: dict) -> list[TextContent]:
    """Dock file pins — thin like the app hooks: the proxy owns scope
    resolution, path confinement, and the pins-refresh broadcast."""
    path = (arguments.get("path") or "").strip()
    if op == "pin" and not path:
        return [TextContent(type="text", text="Error: 'path' is required.")]
    payload = {
        "session_id": SESSION_ID,
        "path": path,
        "title": (arguments.get("title") or "").strip(),
        "scope": (arguments.get("scope") or "chat").strip().lower(),
    }
    data, err = await _post_hook(f"/v1/hooks/files/{op}", payload)
    if data is None:
        return [TextContent(type="text", text=f"Error ({op} file): {err}")]
    if op == "unpin":
        return [TextContent(
            type="text",
            text=(f"Removed {data.get('removed', 0)} file pin(s) from the "
                  f"{payload['scope']} Dock (files kept)."),
        )]
    return [TextContent(
        type="text",
        text=(
            f"Pinned '{data.get('title', '')}' ({data.get('path', '')}) to "
            f"{'this chat' if data.get('pin_scope') == 'chat' else 'the project'}'s "
            f"Dock. {data.get('note', '')}"
        ),
    )]


#: What the agent reads when the hook's road refuses the call: the program
#: on a paired computer that predates the hook, and an outside person's
#: conversation, which no road takes it from.
LINK_OLD_PROGRAM = ("The OtoDock program on this computer is too old to link an item. "
                    "Once it has updated, call link_item again.")
LINK_OUTSIDE = "A conversation with someone outside the team links no chat to an item."


def _link_refusal(err: str) -> str:
    """The sentence for a refused ``link_item``: the hook's own sentence
    when it gave one, a plain one for a road that refused the call."""
    if "path-not-allowlisted" in err:
        return LINK_OLD_PROGRAM
    if "not available to external sessions" in err:
        return LINK_OUTSIDE
    # A refusal of the hook reads "Not linked:" and its reason; any other
    # failure (no address, no answer) keeps its own words.
    reason = err.removeprefix(f"{HOOK_REFUSED} ")
    return f"Not linked: {reason}" if reason != err else f"Error (link_item): {err}"


async def _handle_link_item(arguments: dict) -> list[TextContent]:
    """link_item: this session's chat linked to one item of an app."""
    slug = (arguments.get("slug") or "").strip()
    raw = arguments.get("item")
    item = ("" if raw is None else str(raw)).strip()
    payload: dict = {"session_id": SESSION_ID, "slug": slug, "item": item}
    if arguments.get("visibility"):
        payload["visibility"] = arguments["visibility"].strip().lower()
    data, err = await _post_hook("/v1/hooks/apps/item-chat", payload)
    if data is None:
        return [TextContent(type="text", text=_link_refusal(err))]
    return [TextContent(
        type="text",
        text=(f"Linked item '{item}' of '{slug}' to this chat: a button that names its "
              "item's chat now sends its note here."),
    )]


async def _handle_live_hook(op: str, arguments: dict) -> list[TextContent]:
    """app_push / app_state / open_app: one hook
    each; the reply tells the agent what reached a screen and, for open,
    why nothing did."""
    payload: dict = {"session_id": SESSION_ID, "slug": (arguments.get("slug") or "").strip()}
    if arguments.get("visibility"):
        payload["visibility"] = arguments["visibility"].strip().lower()
    if op == "open" and arguments.get("agent"):
        payload["agent"] = str(arguments["agent"]).strip().lower()
    if op == "push":
        payload["payload"] = arguments.get("payload")
    elif op == "state":
        if arguments.get("doc") is not None:
            payload["doc"] = arguments["doc"]
        else:
            payload["patch"] = arguments.get("patch")
    data, err = await _post_hook(f"/v1/hooks/apps/{op}", payload)
    if data is None:
        return [TextContent(type="text", text=f"Error ({op}): {err}")]
    slug = payload["slug"]
    screens = int(data.get("screens") or 0)
    if op == "push":
        note = "" if screens else " (nobody has it open right now; a push is not stored)"
        return [TextContent(
            type="text",
            text=f"Pushed to '{slug}': {screens} open screen(s) received it{note}.",
        )]
    if op == "state":
        return [TextContent(
            type="text",
            text=(f"State of '{slug}' is now rev {data.get('rev')}; {screens} open "
                  "screen(s) updated. Pages read it from otodock.state on load."),
        )]
    status = data.get("status") or ""
    if status == "opened":
        return [TextContent(type="text", text=f"Opened '{slug}' on {screens} screen(s).")]
    return [TextContent(
        type="text",
        text=f"'{slug}' was not opened ({status}): {data.get('reason', '')}".rstrip(": "),
    )]


async def _handle_app_hook(op: str, arguments: dict) -> list[TextContent]:
    payload = {"session_id": SESSION_ID, "slug": (arguments.get("slug") or "").strip()}
    if arguments.get("visibility"):
        payload["visibility"] = arguments["visibility"].strip().lower()
    data, err = await _post_hook(f"/v1/hooks/apps/{op}", payload)
    if data is None:
        return [TextContent(type="text", text=f"Error ({op}): {err}")]
    if op == "unpin":
        kept = f"file {data.get('kept_file', '')} kept"
        if data.get("kept_data"):
            kept += f"; its database stays at {data['kept_data']} — a later pin_app of the slug finds it"
        return [TextContent(type="text", text=f"Unpinned '{payload['slug']}' ({kept}).")]
    if op == "rollback":
        # Three outcomes: a folder app whose database went back, a folder
        # app with no copy from before the release it left (the data stays),
        # and a single-file app (no database at all).
        if "db_restored" not in data:
            tail = "The working file is unchanged; the next pin_app cuts a new release."
        elif data.get("db_restored"):
            tail = ("The database was restored to its state before the release you left"
                    f" (a snapshot of the newer writes: {data.get('snapshot')}).")
        else:
            tail = ("No copy of the database from before the release you left exists, so "
                    "the app keeps its current data.")
        folders = _folders_text(data)
        return [TextContent(
            type="text",
            text=(f"'{payload['slug']}' now serves release {data.get('release')} again "
                  f"({data.get('screens', 0)} open screen(s) reloaded). {tail}"
                  + (f"\n{folders}" if folders else "")),
        )]
    apps = data.get("apps", [])
    placed = data.get("placed", [])
    if not apps and not placed:
        return [TextContent(type="text", text="No pinned apps in your scope.")]
    lines = []
    for a in apps:
        acts = ", ".join(
            f"{x.get('id')}({x.get('type')})" for x in a.get("actions", [])
        ) or "none"
        approved = "approved" if a.get("actions_approved") else "PENDING APPROVAL"
        pin_scope = a.get("pin_scope", "standing")
        scope_tag = (f", {pin_scope}-scoped" if pin_scope != "standing" else "")
        lines.append(
            f"- {a.get('slug')} [{a.get('scope')}{scope_tag}{_kind_tag(a)}] \"{a.get('title')}\" — "
            f"id {a.get('id')}, path {a.get('path')}, actions: {acts}"
            + ("" if acts == "none" else f" ({approved})")
            + (f". Waiting: {a['waiting']}" if a.get("waiting") else "")
            + (" — UNPINNED by the user; pin_app(slug) restores it"
               if a.get("unpinned") else "")
        )
    text = ("Pinned apps:\n" + "\n".join(lines)) if lines else "No pinned apps of this agent's own."
    if placed:
        text += ("\nPlaced here by a share (another agent's apps: call their exported methods "
                 "by id with your session token, never re-pin them):\n"
                 + "\n".join(_placed_line(p) for p in placed))
    return [TextContent(type="text", text=text)]


def _kind_tag(a: dict) -> str:
    return ", server app" if a.get("kind") == "folder" else ""


_SHARE_WORDS = {"agent": "an agent share", "department": "a department share",
                "person": "your own accepted share"}


def _floor_words(floor: str) -> str:
    """A method's floor as a line says it: ``external`` opens it to
    everyone, a member's role reads "and up"."""
    return "everyone, external identities too" if floor == "external" else f"{floor} and up"


def _placed_line(p: dict) -> str:
    """One line of ``list_apps`` for an app a share placed in this agent:
    the home pair and the id, how it
    got here, the role this session acts at, and the calls it answers."""
    pl = p.get("placement") or {}
    methods = (p.get("exports") or {}).get("methods") or {}
    calls = ", ".join(
        f"{name}" + (f" ({_floor_words(spec.get('min_role'))})" if spec.get("min_role") else "")
        for name, spec in methods.items()
    )
    role = p.get("role") or ""
    acting = (f"as {role}" if role and role != "agent"
              else "with no person behind this session (methods without a role floor only)")
    return (
        f"- {p.get('slug')} of agent {p.get('agent')} [placed by "
        f"{_SHARE_WORDS.get(pl.get('kind'), 'a share')} at {pl.get('role_cap')}, {acting}"
        f"{_kind_tag(p)}] \"{p.get('title')}\" — id {p.get('id')}; "
        + (f"calls: {calls} → POST $PROXY_URL/v1/apps/{p.get('id')}/api/<method>" if calls
           else "exports no method (nothing for a session to call)")
        + ("" if p.get("actions_approved") else
           " — its manifest waits for approval on its home agent; calls answer 404 until then")
        + (" — hidden by the user in this agent" if p.get("hidden_for_me") else "")
    )


def _deploy_reply(slug: str, data: dict, again: str) -> list[TextContent | ImageContent]:
    """A deploy's answer in words and pictures — ``deploy_app``, ``pin_app``
    on a folder, whose hook runs the same pipeline, and a single-file pin from
    a session below its person's role, whose page waits for a person: refused
    (the static checks, or the rendered check alone), waiting for approval, an
    unknown word reported as it came, or live."""
    rendered, pictures = _render_parts(data)
    if data.get("status") == "refused":
        text = _findings_text(slug, data, again)
        if not any(f.get("severity") == "fail" for f in data.get("findings") or []):
            # Refused by the rendered check alone: the page failed in the
            # browser with no static problem (warnings may still ride).
            text = (f"'{slug}' is NOT ready: {rendered}\nNothing was deployed. Fix it and {again}."
                    + (f"\n{text}" if text else ""))
        elif rendered:
            text += f"\n{rendered}"
        return [TextContent(type="text", text=text), *pictures]
    warned = _findings_text(slug, data, "") if data.get("findings") else ""
    folders = _folders_text(data)
    tail = ((f"\n{folders}" if folders else "") + (f"\n{warned}" if warned else "")
            + (f"\n{rendered}" if rendered else ""))
    if data.get("status") == "pending approval":
        # Every reason the answer names (a server the live release has not
        # waits too), read as booleans like the card.
        reasons = [said for flag, said in (
            ("manifest_changed", "its app.json changed (or is new)"),
            ("adds_server", "it brings a server the live app does not run"),
            ("below_role", "this session runs below its person's role"),
            ("manager_approves", "it can show files from your workspace or knowledge to people outside "
                                 "OtoDock, so a manager of the agent approves each release"),
        ) if data.get(flag) is True]
        given = data.get("secrets_reason") == "given"
        if data.get("server_changed"):
            reasons.append(("it gives secrets to an app whose live release holds none (its program: " if given
                            else "the app holds secrets and its program changed (")
                           + _program_text(data["server_changed"]) + ")")
        if data.get("secrets_reason") == "declared":
            reasons.append("it changes how the app's secrets reach its program")
        why = " and ".join(reasons) or "this app's deploys need approval"
        # A required secret without a value parks the release too:
        # say which, and who sets it — never ask for the value.
        waiting = (f" Waiting: {data['waiting']}. A manager sets it in the app's Settings, from "
                   "the app's menu, or with the card's Set button. On a personal app the owner "
                   "does. Then they approve the release. Never ask for the value in the chat."
                   if data.get("waiting") else "")
        # A deploy never lowers the per-app switch; the person's approval of
        # the release that says so does. Read as a boolean, like the card.
        lowers = (" This release turns approval off for every later deploy, so a manager of the agent "
                  "approves it on the card (the owner, on a personal app)."
                  if data.get("lowers_approval") is True else "")
        keys = (" The app holds secrets, so only a manager of the agent can approve it (the owner, on a "
                "personal app): tell the user to ask one, unless they are one."
                if data.get("brings_secrets") is True and data.get("lowers_approval") is not True else "")
        live = (f" Viewers keep release {data['live_release']} meanwhile." if data.get("live_release")
                else " The app is not live until then.")
        return [TextContent(type="text", text=(
            f"Release {data.get('release')} of '{slug}' is WAITING FOR APPROVAL because {why}: "
            f"tell the user to open the app (app_id {data.get('app_id')}, page "
            f"/apps/{data.get('app_id')}) and approve it on the card." + live + lowers + keys + waiting + tail)),
            *pictures]
    if data.get("status") != "ok":
        # The deploy answer's words (proxy services/apps/app_deploy.py
        # RESULT_*) are read as strings over the API; a word this MCP
        # does not know is reported as it came, never as a deploy.
        return [TextContent(type="text", text=(
            f"The platform answered {data.get('status')!r} for '{slug}' — nothing was "
            f"deployed. Check the app's card (app_id {data.get('app_id')})." + tail)), *pictures]
    return [TextContent(type="text", text=(
        f"Deployed '{slug}' ({data.get('scope', '')}): release {data.get('release')} is what "
        f"viewers see now ({data.get('screens', 0)} open screen(s) reloaded). "
        f"app_id {data.get('app_id')} (page /apps/{data.get('app_id')}; its API is "
        f"$PROXY_URL/v1/apps/{data.get('app_id')}/api/... with your session bearer). "
        "The previous release and a copy of the database taken before this one went "
        "live stay for rollback_app." + tail)), *pictures]


async def _handle_deploy_hook(op: str, arguments: dict) -> list[TextContent | ImageContent]:
    """deploy_app / check_app / screenshot_app / deploy_status / preview_app /
    app_logs / restart_app: one hook each; the reply words what
    happened and what the agent should tell the user, and the hooks that
    render the page attach its pictures."""
    payload: dict = {"session_id": SESSION_ID, "slug": (arguments.get("slug") or "").strip()}
    if arguments.get("visibility"):
        payload["visibility"] = arguments["visibility"].strip().lower()
    if op == "logs" and arguments.get("tail"):
        payload["tail"] = int(arguments["tail"])
    if op == "purge":
        payload["confirm"] = (arguments.get("confirm") or "").strip()
    if op == "screenshot":
        payload["source"] = "live" if arguments.get("source") == "live" else "working"
        if arguments.get("as_person") is True:
            payload["as_person"] = True
    renders = op in ("deploy", "check", "screenshot")
    data, err = await _post_hook(f"/v1/hooks/apps/{op}", payload, read=240.0 if renders else 60.0)
    if data is None:
        if "path-not-allowlisted" in (err or ""):
            # A remote session reaches the platform through its machine's
            # satellite, which carries its own copy of the hook allowlist:
            # an older satellite has no route for a newer hook. Three agents
            # read the bare 403 as "no renderer on this install" and skipped
            # the pictures.
            return [TextContent(type="text", text=(
                f"Error ({op}): the satellite on this machine is older than the platform and "
                f"has no route for this tool yet. It updates itself the next time the "
                f"platform's satellite version changes (an admin can also restart it); "
                f"until then, deploy_app and check_app still render the page and attach "
                f"its pictures, so read those instead of skipping the look."))]
        return [TextContent(type="text", text=f"Error ({op}): {err}")]
    slug = payload["slug"]
    if op == "purge":
        return [TextContent(type="text", text=(
            f"Deleted '{slug}' with its data: the registration, the releases, the database "
            f"and {data.get('files_removed', 0)} workspace file(s) are gone."))]
    if op == "deploy":
        return _deploy_reply(slug, data, "deploy_app again")
    rendered, pictures = _render_parts(data) if renders else ("", [])
    if op == "check" and data.get("status") == "refused":
        return _deploy_reply(slug, data, "check_app again")
    warned = _findings_text(slug, data, "") if data.get("findings") else ""
    tail = (f"\n{warned}" if warned else "") + (f"\n{rendered}" if rendered else "")
    if op == "screenshot":
        which = "the live release" if data.get("source") == "live" else "the working folder"
        return [TextContent(type="text", text=f"'{slug}', {which}: {rendered}"), *pictures]
    if op == "check":
        if data.get("status") == "ok":
            # Name the blocks that parsed: one dropped for a typo is missing
            # from this list, and the author reads it before the card does.
            m = data.get("manifest") or {}
            parsed = [k for k in ("files", "egress", "handlers", "exports", "bindings", "requires",
                                  "steps", "secrets", "inbound", "external")
                      if m.get(k)]
            said = f"{m.get('actions', 0)} action(s)" + (", " + ", ".join(parsed) if parsed else "")
            return [TextContent(type="text", text=(
                f"'{slug}' checks out: {data.get('files')} files, manifest valid ({said}), server "
                f"{data.get('server')}. deploy_app when ready."
                + (f"\nFirst log lines:\n{data.get('log')}" if data.get("log") else "")
                + tail)), *pictures]
        return [TextContent(type="text", text=(
            f"'{slug}' is NOT ready ({data.get('status')}): {data.get('reason', '')}"
            + (f"\nServer log:\n{data.get('log')}" if data.get("log") else "")
            + tail)), *pictures]
    if op == "status":
        lines = [f"'{slug}': live release {data.get('release')}, deploy state "
                 f"{data.get('deploy_state')}, server {data.get('server')}"
                 + (f" ({data.get('error')})" if data.get("error") else "")
                 + (", manifest approved" if data.get("manifest_approved") else ", manifest NOT approved")]
        if data.get("pending_release"):
            ch = data.get("changes") or {}
            lines.append(f"Release {data['pending_release']} waits for approval: "
                         f"{len(ch.get('added', []))} added, {len(ch.get('changed', []))} changed, "
                         f"{len(ch.get('removed', []))} removed file(s).")
        if data.get("adds_server") is True:
            lines.append("The pending release brings a server the live app does not run, so a "
                         "person approves it on the card.")
        if data.get("deploy_requires_approval"):
            lines.append("Deploys of this app always wait for approval.")
        if data.get("live_damaged") is True:
            lines.append("The live release's app.json cannot be read, so it runs with no secret and "
                         "reaches no host. Deploy the app again.")
        dropped = [str(d) for d in (data.get("live_dropped") or []) if isinstance(d, str)]
        if dropped:
            lines.append("Today's rules leave " + ", ".join(dropped) + " out of the live release's app.json, so "
                         "it runs without them. Remove them from app.json and deploy the app again.")
        if data.get("lowers_approval") is True:
            lines.append("The pending release turns approval off for every later deploy, so a manager "
                         "of the agent approves it on the card (the owner, on a personal app).")
        secrets = data.get("secrets") or []
        if secrets:
            said = []
            for s in secrets:
                use = ("sent to " + (s.get("sends_to") or {}).get("host", "")
                       if s.get("sends_to") else "read by the server" if s.get("env")
                       else "used by the platform")
                said.append(f"{s.get('name')} ({'required' if s.get('required') else 'optional'}, "
                            f"{use}): {'set' if s.get('set') else 'NOT SET'}")
            lines.append("Secrets: " + "; ".join(said) + ".")
        if _folders_text(data):
            lines.append(_folders_text(data))
        if data.get("waiting"):
            lines.append(f"Waiting: {data['waiting']}. Ask a manager, or the owner of a personal app, "
                         "to set it in the app's Settings. You never see or set a value.")
        if data.get("server_changed") and data.get("secrets_reason") == "given":
            lines.append("The waiting release gives secrets to an app whose live release holds none, so a person "
                         "approves its whole program on the card (" + _program_text(data["server_changed"])
                         + ").")
        elif data.get("server_changed"):
            lines.append("The waiting release changes the program of an app that holds secrets ("
                         + _program_text(data["server_changed"]) + ").")
        if data.get("secrets_reason") == "declared":
            lines.append("The waiting release changes how the app's secrets reach its program.")
        if data.get("brings_secrets") is True:
            lines.append("The app holds secrets, so a manager of the agent approves the waiting release on "
                         "the card (the owner, on a personal app).")
        for hook in data.get("short_hook_secrets") or []:
            lines.append(f"Inbound hook {hook}: its secret is short. Ask a manager, or the owner of a personal "
                         "app, to set one of 32 characters or more in the app's Settings.")
        wakes = data.get("wakes") or []
        if wakes:
            lines.append("Last wakes (newest first):")
            for w in wakes[:10]:
                lines.append(f"  {w.get('at', '')[:19]} {w.get('handler')} ← {w.get('event')}: "
                             f"{w.get('status')}" + (f" after {w.get('attempts')} attempt(s)"
                                                     if w.get("attempts") else "")
                             + (f" — {w.get('error')}" if w.get("error") else ""))
        return [TextContent(type="text", text="\n".join(lines))]
    if op == "preview":
        return [TextContent(type="text", text=(
            f"Preview of '{slug}' is up (server: {data.get('server')}): the owner or an editor "
            f"opens {data.get('url')} — its data is a copy, thrown away when the preview stops. "
            "It starts with no secret values, and its egress route, bindings and events answer "
            "403 (a server that needs a secret at start may fail as a preview and run live). "
            "Everyone else keeps the live release. deploy_app when it looks right."))]
    if op == "logs":
        # A page that reconnects the live socket itself burns through the
        # per-viewer cap and then looks permanently offline. Its author has
        # no browser console, so the count is reported here.
        refused = int(data.get("sockets_refused") or 0)
        return [TextContent(type="text", text=(
            f"'{slug}' server: {data.get('server')}"
            + (f" ({data.get('error')})" if data.get("error") else "")
            + (f"\n{refused} live socket(s) refused since the proxy started: the page is asking for "
               "more than a viewer may hold. otodock.ws reconnects by itself, so the page must "
               "not reconnect it as well. The app-authoring skill's \"Apps with a server\" says "
               "how." if refused else "")
            + "\n" + (data.get("log") or "(no log yet)")))]
    return [TextContent(type="text", text=(
        f"'{slug}' restarted: server {data.get('server')}"
        + (f" ({data.get('error')})" if data.get("error") else "") + "."))]


async def _handle_describe(arguments: dict) -> list[TextContent]:
    """describe_app: an app's exports in words."""
    payload = {"session_id": SESSION_ID, "slug": (arguments.get("slug") or "").strip(),
               "agent": (arguments.get("agent") or "").strip()}
    data, err = await _post_hook("/v1/hooks/apps/describe", payload)
    if data is None:
        return [TextContent(type="text", text=f"Error (describe): {err}")]
    ex = data.get("exports") or {}
    b = data.get("binding") or {}
    placement = data.get("placement") or {}
    lines = [f"'{data.get('slug')}' of agent {data.get('agent')} ({data.get('title')}, app_id "
             f"{data.get('app_id')}) offers:"]
    calls = "live calls ("
    if b:
        calls += "GET/POST …/bindings/<name>/<method>[/…] from your server"
    if placement:
        calls += ("; " if b else "") + f"from this session: {data.get('call')}"
    words = {"methods": calls + ")",
             "snapshots": "snapshots (GET …/bindings/<name>/snapshot/<snapshot>, served without waking it)",
             "events": "events (declare handlers.on_event: [\"app:<name>:<event>\"] to be woken)"}
    for kind in ("methods", "snapshots", "events"):
        entries = ex.get(kind) or {}
        if not entries:
            continue
        lines.append(f"  {words[kind]}:")
        for name, spec in entries.items():
            floor = ""
            if spec.get("min_role") == "external":
                floor = " [external identities too: a caller's session on an app a manager opened to them]"
            elif spec.get("min_role"):
                judged = ("judged at your role here as the share gives it" if placement and kind == "methods"
                          else f"on {data.get('agent')}")
                floor = f" [{spec.get('min_role')} and up, {judged}]"
            lines.append(f"    - {name}: {spec.get('description', '')}{floor}")
    if len(lines) == 1:
        lines.append("  nothing yet — its app.json has no exports block.")
    if data.get("description"):
        lines.insert(0, f"What it is for: {data['description']}")
    if data.get("guide"):
        guide = str(data["guide"])
        # Every form of the frame's tags goes, until a removal leaves none
        # (a tag built around a tag closes the frame once the inner one goes).
        while (bare := _GUIDE_TAG.sub("", guide)) != guide:
            guide = bare
        lines += ["", f"{data.get('guide_note')}", "<app-guide>", guide, "</app-guide>", ""]
    if placement:
        role = placement.get("role") or ""
        acting = (f"as {role}" if role and role != "agent"
                  else "with no person behind this session, so only methods without a role floor")
        lines.append(f"Placed in this agent by {_SHARE_WORDS.get(placement.get('kind'), 'a share')} "
                     f"at {placement.get('role_cap')}: this session calls its exported methods "
                     f"{acting} ({data.get('call')}); its snapshots, events, other routes, push, "
                     "state and platform methods stay out of a session's reach.")
    if data.get("personal"):
        lines.append("It is your own app on this agent. A personal app is never a binding target.")
    elif b:
        lines.append(f"Bind with: \"bindings\": [{{\"name\": \"<your name for it>\", \"agent\": "
                     f"\"{b.get('agent')}\", \"app\": \"{b.get('app')}\"}}] in your app.json, then "
                     "deploy_app — the user approves the binding on your card.")
        if data.get("binding_follows_department"):
            lines.append(f"It names {data.get('agent')} by its template's slug, {b.get('agent')}. The binding "
                         "reaches the member of that template in your app's own department, so it works in "
                         "every department from the set.")
    else:
        lines.append("No binding reaches it from here: it was found through the placement alone "
                     "(its home agent is outside this agent's reach, or it is a personal app, "
                     "never a binding target), so your server cannot call it over a binding; "
                     "your sessions call its exported methods as above.")
    return [TextContent(type="text", text="\n".join(lines))]


async def _handle_bundle(op: str, arguments: dict) -> list[TextContent]:
    """export_app / import_app."""
    payload: dict = {"session_id": SESSION_ID}
    if arguments.get("visibility"):
        payload["visibility"] = arguments["visibility"].strip().lower()
    if op == "export":
        payload["slug"] = (arguments.get("slug") or "").strip()
    else:
        payload["path"] = (arguments.get("path") or "").strip()
        if arguments.get("slug"):
            payload["slug"] = arguments["slug"].strip()
    # An import deploys what it unpacked, the rendered check included.
    data, err = await _post_hook(f"/v1/hooks/apps/{op}", payload,
                                 read=240.0 if op == "import" else 60.0)
    if data is None:
        return [TextContent(type="text", text=f"Error ({op}): {err}")]
    if op == "export":
        tasks = data.get("tasks") or []
        return [TextContent(type="text", text=(
            f"Exported '{data.get('slug')}' to {data.get('path')} ({data.get('bytes', 0)} bytes"
            + (f", {len(tasks)} task(s) by slug: {', '.join(tasks)}" if tasks else "")
            + "). Send it with send_file, or import_app it in another agent's workspace; "
            "the database never travels."))]
    if data.get("status") == "refused":
        return _deploy_reply(data.get("slug") or payload.get("slug") or "the bundle", data,
                             "import_app again")
    tasks = data.get("tasks") or {}
    head = (f"Imported into {data.get('path')} ({data.get('scope')}), app_id {data.get('app_id')}"
            + (f", {len(tasks)} task(s) created" if tasks else "") + ". ")
    if data.get("status") == "pending approval":
        return [TextContent(type="text", text=head + (
            f"Release {data.get('release')} WAITS FOR APPROVAL — an import is never pre-approved: "
            f"tell the user to open the app (page /apps/{data.get('app_id')}) and approve it on the "
            "card. Nothing runs before that."))]
    return [TextContent(type="text", text=head + f"Release {data.get('release')} is live "
                        "(an empty manifest needs no approval).")]


async def _op(handler, op: str, arguments: dict) -> list[TextContent | ImageContent]:
    return await handler(op, arguments)


# Tool name → handler. ``display_server.call_tool`` consults this after its
# own media tools, so adding a tool here is one schema plus one entry.
HANDLERS = {
    "pin_app": _handle_pin_app,
    "unpin_app": lambda a: _op(_handle_app_hook, "unpin", a),
    "list_apps": lambda a: _op(_handle_app_hook, "list", a),
    "rollback_app": lambda a: _op(_handle_app_hook, "rollback", a),
    "describe_app": _handle_describe,
    "export_app": lambda a: _op(_handle_bundle, "export", a),
    "import_app": lambda a: _op(_handle_bundle, "import", a),
    "app_push": lambda a: _op(_handle_live_hook, "push", a),
    "app_state": lambda a: _op(_handle_live_hook, "state", a),
    "open_app": lambda a: _op(_handle_live_hook, "open", a),
    "link_item": _handle_link_item,
    "pin_file": lambda a: _op(_handle_file_pin_hook, "pin", a),
    "unpin_file": lambda a: _op(_handle_file_pin_hook, "unpin", a),
    "deploy_app": lambda a: _op(_handle_deploy_hook, "deploy", a),
    "check_app": lambda a: _op(_handle_deploy_hook, "check", a),
    "screenshot_app": lambda a: _op(_handle_deploy_hook, "screenshot", a),
    "deploy_status": lambda a: _op(_handle_deploy_hook, "status", a),
    "preview_app": lambda a: _op(_handle_deploy_hook, "preview", a),
    "app_logs": lambda a: _op(_handle_deploy_hook, "logs", a),
    "restart_app": lambda a: _op(_handle_deploy_hook, "restart", a),
    "purge_app": lambda a: _op(_handle_deploy_hook, "purge", a),
}
