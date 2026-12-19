"""MCPs-MCP — agents browse + request MCPs and skill packages from chat.

Stdio MCP server that lets an agent inspect the platform's MCP state
(``list_enabled_mcps``, ``list_available_mcps``), the community MCP
catalog (``list_community_mcps``), and the community SKILLS catalog
(``list_community_skills``), and act on that state via:

- ``request_mcp_install`` / ``request_mcp_access`` (smart-routed: direct
  enable if the MCP is already visible to this agent; admin queue
  otherwise)
- ``request_skill_install`` (the skills twin: Skills-PATCH direct enable
  when the package is installed; ``kind: "skill"`` admin request when not)
- ``disable_mcp_for_agent`` (manager + admin in their own scope only: the
  agent's scope is gated out so no run or call turns off an MCP the agent
  needs on its next run)
- ``get_request_status`` / ``cancel_my_request`` (request lifecycle helpers)

Admin-only power operations (platform-wide install without an agent
target; cross-agent enable) intentionally aren't exposed as tools — they
live in the dashboard's Browse Community drawer + agent MCPs tab. Keeping
mcps-mcp focused on the chat-level "make this work on my agent" flow
avoids the two-step admin chain that breaks down on ``explicit``-mode
MCPs needing instance config the tool layer can't provide.

Permission gating is resolved ONCE at module load using the auto-injected
``OTO_*`` env var set (``OTO_CAN_MANAGE_AGENT``, ``OTO_CAN_EDIT_AGENT``,
``OTO_SCOPE``, ``OTO_USER_SUB``). Disallowed sessions (a viewer in their own
scope) end up with an empty tool list — the MCP starts cleanly but exposes
nothing, which is friendlier to the MCP launcher than ``sys.exit(0)`` would be
(no spurious failure logs).

This MCP also carries the platform's BUILT-IN skills (``skills/`` +
manifest ``skills[]``): ``otodock-platform`` (the platform guide) and
``skill-creator`` (Anthropic's authoring/evals meta-skill, Apache-2.0 —
see its LICENSE.txt). Riding the core MCP means every agent — existing
and new, viewers included — gets them materialized on-demand with zero
assignment logic: skill materialization is role- and context-free, and
the tool gating above never touches it. They are deliberately NOT
published to the community catalog (flat skill-id namespace — one
provider per id) and version-lock to the platform build.

All API calls use ``PROXY_URL`` + ``PROXY_API_KEY`` (auto-injected,
session-scoped JWT) so the platform applies the calling user's role to
every endpoint. The MCP's local matrix is defense-in-depth on top of
that — the platform is still the authoritative gate.

Env vars (auto-injected by ``core/oto_env.py`` + ``env_builder.py``):
  OTO_AGENT_NAME       — agent slug (used for ``/v1/agents/{slug}/...``)
  OTO_CAN_MANAGE_AGENT — ``true`` when the session's person holds the owner
                         tier on the agent (a manager or an admin; the
                         manifest excludes task, meeting and external
                         sessions, so no fire or caller loads this MCP)
  OTO_CAN_EDIT_AGENT   — ``true`` when that person holds the editor tier
  OTO_SCOPE            — ``user`` or ``agent`` (the mount: a Shared-only
                         agent's chat mounts the agent's scope)
  OTO_USER_SUB         — the person the session's token names; empty when
                         it names nobody
  OTO_SESSION_ID       — session id (currently unused; future correlation)
  PROXY_URL            — proxy base URL
  PROXY_API_KEY        — session-scoped JWT (not the master key)
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Literal

import httpx
from mcp.server import Server
from mcp.types import TextContent, Tool, ToolAnnotations

from _refusal import refused
from _tool_args import ToolArgs

# ---------------------------------------------------------------------------
# Env-derived permission matrix
# ---------------------------------------------------------------------------

AGENT_NAME = os.environ.get("OTO_AGENT_NAME", "")
# The owner-tier question, answered by the proxy in the env
# (core/sandbox/oto_env.py): a separate process cannot import the proxy and
# carries no role vocabulary of its own.
CAN_MANAGE = os.environ.get("OTO_CAN_MANAGE_AGENT", "") == "true"
# The editor-tier question: the authoring check tool's audience (the
# ``mcp-authoring`` skill it comes with is for the same tier).
CAN_EDIT = os.environ.get("OTO_CAN_EDIT_AGENT", "") == "true"
SCOPE = os.environ.get("OTO_SCOPE", "")
# The person the session's token names (OTO_USER_SUB, the token's own
# subject): the check route's caller, and empty when the token names nobody
# (a run, the agent's own phone line, an outside caller). A Shared-only
# agent's chat mounts the agent's scope and still names its person.
PERSON = bool(os.environ.get("OTO_USER_SUB", ""))

PROXY_URL = os.environ.get("PROXY_URL", "http://localhost:8400").rstrip("/")
API_KEY = os.environ.get("PROXY_API_KEY", "")


def _resolve_tool_set() -> set[str]:
    """Return the set of tool names this session is allowed to call.

    - The check tool: the editor tier with a person the token names
      (``PERSON``), at either scope. Its route takes exactly that caller.
    - ``scope=user`` (a person's own chat) × a manager or an admin → the
      list and request tools too. A contributor or a viewer → nothing.
    - ``scope=agent`` (a Shared-only agent's chat, or a session whose token
      names nobody) → the list tools for every role. No request tool: a
      request is one person's own act, made from that person's own chat
      or from the dashboard.

    Tasks, triggers, meetings and outside people never load this MCP (the
    manifest's ``exclude_from``).
    """
    read = {"list_enabled_mcps", "list_available_mcps", "list_community_mcps",
            "list_community_skills"}
    # Admin sessions get the same tool set as managers — power operations
    # (platform-wide install without an agent target; cross-agent enable)
    # live in the dashboard's Browse Community drawer + agent MCPs tab.
    # mcps-mcp stays focused on the agent's chat-level needs.
    manager = read | {
        "request_mcp_install",
        "request_mcp_access",
        "request_skill_install",
        "disable_mcp_for_agent",
        "get_request_status",
        "cancel_my_request",
    }
    tools: set[str] = set()
    if SCOPE == "agent":
        tools |= read
    elif SCOPE == "user":
        if CAN_MANAGE:
            tools |= manager
    else:
        return tools
    if CAN_EDIT and PERSON:
        tools.add("validate_mcp_package")
    return tools


ENABLED_TOOLS = _resolve_tool_set()

server = Server("mcps-mcp")
TOOL_ARGS = ToolArgs()
_client = httpx.AsyncClient(timeout=10.0)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


class _ApiError(RuntimeError):
    """Wrapped HTTP error from the proxy. Message is shown to the LLM verbatim.
    A refusal keeps the platform's answer (``response``) for ``_failed``."""

    def __init__(self, message: str, response: httpx.Response | None = None) -> None:
        super().__init__(message)
        self.response = response


def _failed(what: str, exc: _ApiError) -> str:
    """The agent's line for a failed call: a refusal reads as ``what`` was not
    done, then the platform's sentence for why; a network error keeps its words."""
    return f"❌ Error: {exc if exc.response is None else refused(what, exc.response)}"


def _headers() -> dict[str, str]:
    h = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }
    if AGENT_NAME:
        h["X-Agent-Name"] = AGENT_NAME
    return h


async def _request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float | None = None,
    retry: Literal["all", "connect"] = "all",
) -> Any:
    """Call the platform with one retry (1s backoff): ``retry="all"`` after
    a 5xx or any transport error, ``"connect"`` only after a connection
    that never opened (a slow call a second attempt would only repeat).
    ``timeout`` replaces the client's 10 s for one slow call."""
    url = f"{PROXY_URL}{path}"
    for attempt in (0, 1):
        try:
            r = await _client.request(
                method, url,
                params=params,
                json=body,
                headers=_headers(),
                timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
            )
        except httpx.HTTPError as exc:
            if attempt == 0 and (
                    retry == "all" or isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))):
                await asyncio.sleep(1.0)
                continue
            raise _ApiError(f"network: {exc}") from exc

        if 500 <= r.status_code < 600 and retry == "all" and attempt == 0:
            await asyncio.sleep(1.0)
            continue

        if r.status_code >= 400:
            raise _ApiError(refused("The platform did not do it.", r), response=r)

        if not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return r.text

    raise _ApiError("retry exhausted")  # pragma: no cover


async def _get(path: str, params: dict[str, Any] | None = None) -> Any:
    return await _request("GET", path, params=params)


async def _post(path: str, body: dict[str, Any] | None = None, *,
                timeout: float | None = None,
                retry: Literal["all", "connect"] = "all") -> Any:
    return await _request("POST", path, body=body or {}, timeout=timeout, retry=retry)


async def _put(path: str, body: dict[str, Any] | None = None) -> Any:
    return await _request("PUT", path, body=body or {})


async def _patch(path: str, body: dict[str, Any] | None = None) -> Any:
    return await _request("PATCH", path, body=body or {})


# ---------------------------------------------------------------------------
# 60s in-process cache for catalog reads
# ---------------------------------------------------------------------------

_CACHE_TTL = 60.0
_cache: dict[str, tuple[float, Any]] = {}


def _cache_get(key: str) -> Any | None:
    entry = _cache.get(key)
    if entry is None:
        return None
    ts, value = entry
    if time.monotonic() - ts > _CACHE_TTL:
        _cache.pop(key, None)
        return None
    return value


def _cache_put(key: str, value: Any) -> None:
    _cache[key] = (time.monotonic(), value)


def _cache_invalidate() -> None:
    _cache.clear()


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _md_table(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "_(empty)_"
    head = "| " + " | ".join(headers) + " |"
    sep = "| " + " | ".join(["---"] * len(headers)) + " |"
    body = "\n".join("| " + " | ".join(r) + " |" for r in rows)
    return f"{head}\n{sep}\n{body}"


def _truncate(text: str, n: int = 80) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _install_status_for(entry: dict) -> str:
    """One of: not_installed | installed_not_enabled | enabled_for_agent."""
    if not entry.get("installed"):
        return "not_installed"
    enabled_for = entry.get("enabled_for_agents") or []
    if AGENT_NAME and AGENT_NAME in enabled_for:
        return "enabled_for_agent"
    return "installed_not_enabled"


# ---------------------------------------------------------------------------
# Tool catalog (gated by ENABLED_TOOLS)
# ---------------------------------------------------------------------------


_ALL_TOOLS: dict[str, Tool] = {
    "list_enabled_mcps": Tool(
        name="list_enabled_mcps",
        description=(
            "List MCPs currently enabled for this agent. Returns a markdown "
            "table (name | description | category)."
        ),
        inputSchema={"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    ),
    "list_available_mcps": Tool(
        name="list_available_mcps",
        description=(
            "List MCPs installed on the platform that are NOT yet enabled "
            "for this agent, in two sections: those request_mcp_access "
            "enables DIRECTLY (auto-mode, or already authorized by the "
            "admin — no approval involved), and those where it files a "
            "request the admin must approve (explicit-mode without an "
            "instance covering this agent). Covers every install route — "
            "community catalog, zip upload, repo-shipped. For MCPs not "
            "installed at all, browse list_community_mcps instead."
        ),
        inputSchema={"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    ),
    "list_community_mcps": Tool(
        name="list_community_mcps",
        description=(
            "Browse the community MCP catalog (the OtoDock-curated repo). "
            "Filter by category or substring search. Returns a markdown "
            "table (name | description | category | tags | install_status). "
            "install_status ∈ {not_installed, installed_not_enabled, "
            "enabled_for_agent}. Use request_mcp_install for not_installed "
            "and request_mcp_access for installed_not_enabled."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Optional category filter (substring match).",
                },
                "search": {
                    "type": "string",
                    "description": (
                        "Optional case-insensitive substring search over "
                        "name + description + tags."
                    ),
                },
            },
        },
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
    ),
    "list_community_skills": Tool(
        name="list_community_skills",
        description=(
            "Browse the community SKILLS catalog (standalone Agent Skills "
            "packages — instruction/reference/script folders, not MCP "
            "servers) PLUS any skill packages installed on this platform "
            "outside the catalog (zip installs — marked '(platform)'). "
            "Filter by substring search. Returns a markdown table "
            "(name | description | scripts | install_status). scripts=yes "
            "means the package bundles executable helper scripts the agent "
            "can run. install_status ∈ {not_installed, "
            "installed_not_enabled, enabled_for_agent}. Use "
            "request_skill_install to get one enabled for this agent."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "search": {
                    "type": "string",
                    "description": (
                        "Optional case-insensitive substring search over "
                        "name + description."
                    ),
                },
            },
        },
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
    ),
    "request_skill_install": Tool(
        name="request_skill_install",
        description=(
            "Get a community SKILL PACKAGE enabled for this agent. Smart-"
            "routes: if the package is already installed on the platform, "
            "its skills are enabled for this agent directly (manager-level, "
            "no admin). Only when the package isn't installed does this "
            "file a request the admin must approve (they see your reason). "
            "Use skill names from list_community_skills."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "Skill package slug (see list_community_skills).",
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "Short justification shown to the admin (~100 chars) "
                        "when a request is filed."
                    ),
                },
            },
            "required": ["skill_name", "reason"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
    ),
    "request_mcp_install": Tool(
        name="request_mcp_install",
        description=(
            "Get a community MCP enabled for this agent. Smart-routes: if "
            "the MCP is already installed and available to this agent, it "
            "enables directly (no admin involvement). Only if the MCP "
            "isn't installed yet (or needs admin instance configuration) "
            "does this fall through to a request the admin must approve. "
            "Use this when the MCP shows install_status=not_installed in "
            "the community catalog. The admin sees your reason when a "
            "request is actually filed."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "mcp_name": {
                    "type": "string",
                    "description": "MCP slug (see list_community_mcps).",
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "Short justification shown to the admin (~100 chars). "
                        "Compose from the user's request — e.g. 'user asked to "
                        "search nearby restaurants' for google-maps."
                    ),
                },
            },
            "required": ["mcp_name", "reason"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
    ),
    "request_mcp_access": Tool(
        name="request_mcp_access",
        description=(
            "Get an already-installed MCP enabled for this agent. Smart-"
            "routes: if the MCP is available to this agent (auto-mode, or "
            "explicit-mode with an instance authorizing this agent), it "
            "enables directly — no admin approval needed, no request "
            "filed. Only when the MCP isn't visible to this agent (e.g. "
            "explicit-mode without instance config) does it fall through "
            "to a request the admin must approve. Use this when the MCP "
            "shows install_status=installed_not_enabled. Reason is shown "
            "to the admin only when a request is actually filed."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "mcp_name": {
                    "type": "string",
                    "description": "MCP slug (see list_available_mcps).",
                },
                "reason": {
                    "type": "string",
                    "description": "Short justification shown to the admin (~100 chars).",
                },
            },
            "required": ["mcp_name", "reason"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
    ),
    "disable_mcp_for_agent": Tool(
        name="disable_mcp_for_agent",
        description=(
            "Remove an MCP from this agent's enabled set. Manager-level "
            "toggle — same as unticking the MCP on the agent's MCPs tab "
            "in the dashboard. No admin involvement. No-ops with a "
            "friendly message if the MCP wasn't enabled in the first "
            "place. Disables are platform-wide for this agent (affects "
            "future sessions too), so think before calling — for "
            "short-term 'don't use this MCP right now' the manager "
            "should just instruct in chat instead."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "mcp_name": {
                    "type": "string",
                    "description": "MCP slug (see list_enabled_mcps).",
                },
            },
            "required": ["mcp_name"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False),
    ),
    "get_request_status": Tool(
        name="get_request_status",
        description=(
            "Check the status of an MCP install/access request you created "
            "for this agent. Returns the current state (pending/approved/"
            "installing/installed/rejected/cancelled/install_failed) and any "
            "admin note."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "request_id": {"type": "integer"},
            },
            "required": ["request_id"],
        },
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    ),
    "cancel_my_request": Tool(
        name="cancel_my_request",
        description=(
            "Cancel an open request you created. Only the requester (or an "
            "admin via the dashboard) can cancel. Approved/rejected/installed "
            "requests are terminal and cannot be cancelled."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "request_id": {"type": "integer"},
            },
            "required": ["request_id"],
        },
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
    ),
    "validate_mcp_package": Tool(
        name="validate_mcp_package",
        description=(
            "Check an MCP package folder you authored (a manifest.json with "
            "the files beside it) the way the admin installer will, without "
            "installing it: the refused content, the manifest's fields, the "
            "skill and compose files, the catalog's conventions. Read the "
            "skill `mcp-authoring` first. Pass the folder's path inside your "
            "workspace (e.g. /workspace/my-mcp). Fix every error and validate "
            "again; then zip the folder and hand the zip to an admin, who "
            "installs it from Admin → MCP Servers → Install."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The package folder, a workspace path.",
                },
            },
            "required": ["path"],
        },
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    ),
}


@server.list_tools()
async def list_tools() -> list[Tool]:
    return TOOL_ARGS.listed([tool for name, tool in _ALL_TOOLS.items() if name in ENABLED_TOOLS])


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


async def _handle_list_enabled_mcps(_args: dict) -> str:
    if not AGENT_NAME:
        return "❌ Error: agent context unavailable"
    data = await _get(f"/v1/agents/{AGENT_NAME}/mcps")
    rows = [m for m in (data or {}).get("mcps", []) if m.get("enabled")]
    if not rows:
        return f"No MCPs enabled for **{AGENT_NAME}**."
    body = _md_table(
        ["name", "category", "description"],
        [
            [m.get("name", ""), m.get("category", ""), _truncate(m.get("description", ""))]
            for m in sorted(rows, key=lambda r: (r.get("category") != "core", r.get("name", "")))
        ],
    )
    return f"MCPs enabled for **{AGENT_NAME}** ({len(rows)}):\n\n{body}"


async def _handle_list_available_mcps(_args: dict) -> str:
    """Installed-on-platform but NOT enabled for this agent, split by what
    ``request_mcp_access`` will do about it.

    Sourced from the agent MCPs endpoint (registry-backed) with
    ``include_unauthorized=true`` — NOT from the community catalog, which
    only knows published MCPs and is blind to zip/manual installs. Rows with
    ``authorized: true`` are one ``request_mcp_access`` call away (direct
    enable, no admin); ``authorized: false`` rows are explicit-mode MCPs the
    admin still has to put on an instance (the same call files the request).
    """
    if not AGENT_NAME:
        return "❌ Error: agent context unavailable"
    cache_key = f"available:{AGENT_NAME}"
    cached = _cache_get(cache_key)
    if cached is None:
        data = await _get(
            f"/v1/agents/{AGENT_NAME}/mcps",
            params={"include_unauthorized": "true"},
        )
        _cache_put(cache_key, data)
    else:
        data = cached

    direct: list[dict] = []
    needs_admin: list[dict] = []
    for m in (data or {}).get("mcps", []):
        if m.get("enabled"):
            continue
        (direct if m.get("authorized", True) else needs_admin).append(m)

    if not direct and not needs_admin:
        return (
            f"Every MCP installed on the platform is already enabled for "
            f"**{AGENT_NAME}**. For MCPs not installed at all, browse "
            f"`list_community_mcps`."
        )

    def _table(rows: list[dict]) -> str:
        return _md_table(
            ["name", "category", "description"],
            [
                [m.get("name", ""), m.get("category", ""), _truncate(m.get("description", ""))]
                for m in sorted(rows, key=lambda r: r.get("name", ""))
            ],
        )

    parts = [f"MCPs available to **{AGENT_NAME}** but not enabled:"]
    if direct:
        parts.append(
            f"\n## Enable directly ({len(direct)}) — `request_mcp_access` "
            f"enables these immediately, no admin approval\n\n{_table(direct)}"
        )
    if needs_admin:
        parts.append(
            f"\n## Requires admin authorization ({len(needs_admin)}) — "
            f"`request_mcp_access` files a request; the admin attaches this "
            f"agent to an instance on approval\n\n{_table(needs_admin)}"
        )
    return "\n".join(parts)


async def _handle_list_community_mcps(args: dict) -> str:
    if not AGENT_NAME:
        return "❌ Error: agent context unavailable"

    category = (args.get("category") or "").strip().lower()
    search = (args.get("search") or "").strip().lower()

    cache_key = f"catalog:{AGENT_NAME}"
    cached = _cache_get(cache_key)
    if cached is None:
        data = await _get("/v1/community/mcps", params={"agent": AGENT_NAME})
        _cache_put(cache_key, data)
    else:
        data = cached

    entries = (data or {}).get("mcps", [])
    if category:
        entries = [e for e in entries if category in (e.get("category") or "").lower()]
    if search:
        def _hit(e: dict) -> bool:
            hay = " ".join([
                e.get("name") or "",
                e.get("description") or "",
                " ".join(e.get("tags") or []),
            ]).lower()
            return search in hay
        entries = [e for e in entries if _hit(e)]

    if not entries:
        return "No community MCPs match those filters."

    rows = []
    for e in sorted(entries, key=lambda x: x.get("name", "")):
        rows.append([
            e.get("name", ""),
            e.get("category", ""),
            _truncate(e.get("description", "")),
            ", ".join(e.get("tags") or []) or "—",
            _install_status_for(e),
        ])
    body = _md_table(
        ["name", "category", "description", "tags", "install_status"],
        rows,
    )
    return f"Community catalog matches ({len(rows)}):\n\n{body}"


async def _handle_list_community_skills(args: dict) -> str:
    if not AGENT_NAME:
        return "❌ Error: agent context unavailable"
    search = (args.get("search") or "").strip().lower()

    cache_key = f"skills-catalog:{AGENT_NAME}"
    cached = _cache_get(cache_key)
    if cached is None:
        data = await _get("/v1/community/skills", params={"agent": AGENT_NAME})
        _cache_put(cache_key, data)
    else:
        data = cached

    if (data or {}).get("catalog_unreachable"):
        return "⚠️ The skills catalog is currently unreachable — try again later."
    entries = (data or {}).get("skills", [])
    if search:
        def _hit(e: dict) -> bool:
            hay = f"{e.get('name') or ''} {e.get('description') or ''}".lower()
            return search in hay
        entries = [e for e in entries if _hit(e)]

    # Platform-installed standalone packages OUTSIDE the catalog (zip
    # installs) — the agent should see everything it could enable, not just
    # the published catalog.
    catalog_names = {e.get("name") for e in (data or {}).get("skills", [])}
    extra: dict[str, dict] = {}
    try:
        ag = await _get(f"/v1/agents/{AGENT_NAME}/skills")
        for s in (ag or {}).get("skills", []):
            if not s.get("standalone") or s.get("mcp_name") in catalog_names:
                continue
            rec = extra.setdefault(s["mcp_name"], {
                "descs": [], "enabled": False, "scripts": False})
            rec["descs"].append(s.get("description") or "")
            rec["enabled"] = rec["enabled"] or bool(s.get("enabled"))
            rec["scripts"] = rec["scripts"] or bool(s.get("has_scripts"))
    except _ApiError:
        pass  # listing degrades to catalog-only
    if search:
        extra = {n: r for n, r in extra.items()
                 if search in f"{n} {' '.join(r['descs'])}".lower()}

    if not entries and not extra:
        return "No community skills match those filters."

    rows = []
    for e in sorted(entries, key=lambda x: x.get("name", "")):
        rows.append([
            e.get("name", ""),
            _truncate(e.get("description", "")),
            "yes" if e.get("has_scripts") else "no",
            _install_status_for(e),
        ])
    for name in sorted(extra):
        rec = extra[name]
        rows.append([
            name,
            _truncate("; ".join(d for d in rec["descs"] if d)),
            "yes" if rec["scripts"] else "no",
            ("enabled_for_agent" if rec["enabled"]
             else "installed_not_enabled") + " (platform)",
        ])
    body = _md_table(["name", "description", "scripts", "install_status"], rows)
    return f"Community skills matches ({len(rows)}):\n\n{body}"


async def _try_enable_skill_directly(skill_name: str) -> tuple[str, str | None]:
    """If the package is installed and visible to this agent, enable its
    skills via the Skills PATCH (manager-level; enabling auto-assigns the
    package — the same route as the dashboard's Skills tab).

    Returns ``(status, message)``: ``"enabled"`` / ``"already_enabled"``
    with a confirmation, or ``("not_installed", None)`` — the caller falls
    through to the admin request flow."""
    data = await _get(f"/v1/agents/{AGENT_NAME}/skills")
    rows = [s for s in (data or {}).get("skills", [])
            if s.get("standalone") and s.get("mcp_name") == skill_name]
    if not rows:
        return "not_installed", None
    if all(s.get("enabled") for s in rows):
        return "already_enabled", (
            f"ℹ️ Skill package `{skill_name}` is already enabled for "
            f"**{AGENT_NAME}** ({len(rows)} skill(s)). No action needed."
        )
    for s in rows:
        if not s.get("enabled"):
            await _patch(
                f"/v1/agents/{AGENT_NAME}/skills/{s['id']}",
                {"enabled": True, "exclude_from": s.get("exclude_from") or []},
            )
    _cache_invalidate()
    names = ", ".join(f"`{s['id']}`" for s in rows)
    return "enabled", (
        f"✅ Skill package `{skill_name}` enabled for **{AGENT_NAME}** "
        f"directly ({names}) — it was already installed on the platform "
        f"(no admin approval needed). New sessions pick the skills up. "
        f"To use it in this chat, reload it (`reload_session`)."
    )


async def _handle_request_skill_install(args: dict) -> str:
    """Smart-route for skill packages: direct enable when installed,
    admin request (``kind: "skill"``) when not."""
    if not AGENT_NAME:
        return "❌ Error: agent context unavailable"
    skill_name = (args.get("skill_name") or "").strip()
    reason = (args.get("reason") or "").strip()
    if not skill_name:
        return "❌ Error: skill_name is required"
    if not reason:
        return "❌ Error: reason is required (the admin will see it)"

    status, msg = await _try_enable_skill_directly(skill_name)
    if status in ("enabled", "already_enabled"):
        return msg or "ok"

    result = await _post(
        f"/v1/agents/{AGENT_NAME}/mcp-requests",
        {"mcp_name": skill_name, "reason": reason, "kind": "skill"},
    )
    _cache_invalidate()
    rid = (result or {}).get("id")
    req_status = (result or {}).get("status") or "pending"
    return (
        f"✅ Request #{rid} submitted (skill=`{skill_name}`, "
        f"status={req_status}). The admin will be notified — this skill "
        f"package isn't installed on the platform yet. Track it with "
        f"get_request_status."
    )


async def _try_enable_directly(mcp_name: str) -> tuple[str, str | None]:
    """If the MCP is visible to this agent and not yet enabled, enable it
    directly via PUT — no admin involvement needed.

    The platform endpoint ``PUT /v1/agents/{slug}/mcps`` is open to managers
    (any user with manage rights on the agent), and ``GET /v1/agents/{slug}/mcps``
    returns the visibility set. So when the MCP is already installed AND
    visible (auto-mode, or explicit-mode with an instance authorizing this
    agent), the manager has full perm to toggle it on themselves.

    Returns ``(status, message)`` where status is one of:

    - ``"enabled"`` — successfully enabled via PUT; message is the confirmation.
    - ``"already_enabled"`` — already in the enabled set; message is the no-op note.
    - ``"not_visible"`` — MCP isn't visible to this agent (not installed OR
      explicit-mode without instance auth); ``message=None``, caller should
      proceed with the request flow.
    - ``"fail"`` — API error during the visibility check or PUT; message
      is the error string ready for the LLM.
    """
    try:
        data = await _get(f"/v1/agents/{AGENT_NAME}/mcps")
    except _ApiError as exc:
        return ("fail", _failed("The MCP was not enabled or requested.", exc))

    visible = (data or {}).get("mcps", [])
    entry = next((m for m in visible if m.get("name") == mcp_name), None)
    if entry is None:
        return ("not_visible", None)
    if entry.get("enabled"):
        return (
            "already_enabled",
            f"ℹ️  `{mcp_name}` is already enabled for **{AGENT_NAME}**.",
        )

    # Visible + not enabled → manager (and therefore the agent on the
    # manager's behalf) can toggle directly. Full-replace via PUT keeps
    # the endpoint contract simple.
    enabled = [m.get("name") for m in visible if m.get("enabled")]
    enabled.append(mcp_name)
    try:
        await _put(f"/v1/agents/{AGENT_NAME}/mcps", {"mcps": enabled})
    except _ApiError as exc:
        return ("fail", _failed("The MCP was not enabled.", exc))
    _cache_invalidate()
    return (
        "enabled",
        f"✅ `{mcp_name}` enabled for **{AGENT_NAME}** directly "
        f"(no admin approval needed — the MCP was already installed and "
        f"available to this agent). To use it in this chat, reload it "
        f"(`reload_session`).",
    )


async def _create_request(mcp_name: str, reason: str) -> str:
    """Smart-route between direct enable and admin request.

    Flow:

    1. If the MCP is already visible-but-not-enabled → enable directly via
       PUT (manager-level perm; no admin involvement). Reason is ignored
       because there's no request to attach it to.
    2. If the MCP is visible-and-enabled → 409-equivalent no-op.
    3. Otherwise → POST a request to the admin queue.

    ``reason`` is required at the tool schema layer (LLMs compose
    context-aware reasons cheaply); the REST API treats it as optional so
    dashboard-originated requests can be empty without server gymnastics.
    """
    if not AGENT_NAME:
        return "❌ Error: agent context unavailable"
    if not mcp_name:
        return "❌ Error: mcp_name is required"
    if not reason:
        return "❌ Error: reason is required (the admin will see it)"

    # Try the self-serve path first.
    status, msg = await _try_enable_directly(mcp_name)
    if status in ("enabled", "already_enabled"):
        return msg or "ok"
    if status == "fail":
        return msg or "❌ Error: unknown failure during direct-enable check"
    # status == "not_visible" → fall through to the admin request flow.

    try:
        result = await _post(
            f"/v1/agents/{AGENT_NAME}/mcp-requests",
            {"mcp_name": mcp_name, "reason": reason},
        )
    except _ApiError as exc:
        return _failed("The MCP was not requested.", exc)
    _cache_invalidate()
    rid = (result or {}).get("id")
    req_status = (result or {}).get("status") or "pending"
    return (
        f"✅ Request #{rid} submitted (mcp=`{mcp_name}`, status={req_status}). "
        f"The admin will be notified — this MCP isn't currently available "
        f"to **{AGENT_NAME}** (either not installed on the platform, or "
        f"requires admin instance configuration)."
    )


async def _handle_request_install(args: dict) -> str:
    return await _create_request(
        args.get("mcp_name", "").strip(),
        args.get("reason", "").strip(),
    )


async def _handle_request_access(args: dict) -> str:
    return await _create_request(
        args.get("mcp_name", "").strip(),
        args.get("reason", "").strip(),
    )


async def _handle_disable_mcp(args: dict) -> str:
    """PUT the agent's enabled list with the named MCP filtered out."""
    if not AGENT_NAME:
        return "❌ Error: agent context unavailable"
    mcp_name = args.get("mcp_name", "").strip()
    if not mcp_name:
        return "❌ Error: mcp_name is required"
    try:
        data = await _get(f"/v1/agents/{AGENT_NAME}/mcps")
    except _ApiError as exc:
        return _failed("The MCP was not disabled.", exc)
    visible = (data or {}).get("mcps", [])
    entry = next((m for m in visible if m.get("name") == mcp_name), None)
    if entry is None:
        return (
            f"ℹ️  `{mcp_name}` isn't visible to **{AGENT_NAME}** — nothing to "
            f"disable. (Either it was never installed on the platform, or "
            f"the admin revoked authorization.)"
        )
    if not entry.get("enabled"):
        return (
            f"ℹ️  `{mcp_name}` is already disabled for **{AGENT_NAME}**."
        )
    remaining = [m.get("name") for m in visible if m.get("enabled") and m.get("name") != mcp_name]
    try:
        await _put(f"/v1/agents/{AGENT_NAME}/mcps", {"mcps": remaining})
    except _ApiError as exc:
        return _failed("The MCP was not disabled.", exc)
    _cache_invalidate()
    return f"✅ `{mcp_name}` disabled for **{AGENT_NAME}**."


async def _handle_get_request_status(args: dict) -> str:
    if not AGENT_NAME:
        return "❌ Error: agent context unavailable"
    rid = args.get("request_id")
    if not isinstance(rid, int):
        return "❌ Error: request_id (integer) is required"
    try:
        data = await _get(f"/v1/agents/{AGENT_NAME}/mcp-requests")
    except _ApiError as exc:
        return _failed("The request's status was not read.", exc)
    rows = (data or {}).get("requests", [])
    row = next((r for r in rows if int(r.get("id", 0)) == rid), None)
    if row is None:
        return f"❌ Error: request #{rid} not found for agent {AGENT_NAME}"
    parts = [
        f"Request #{rid}: **{row.get('status')}**",
        f"mcp=`{row.get('mcp_name')}` type={row.get('request_type')}",
    ]
    if note := row.get("admin_note"):
        parts.append(f"admin_note: {note}")
    if resolved_at := row.get("resolved_at"):
        resolver = row.get("resolved_by_name") or row.get("resolved_by_email") or "admin"
        parts.append(f"resolved at {resolved_at} by {resolver}")
    return "\n".join(parts)


async def _handle_cancel_request(args: dict) -> str:
    if not AGENT_NAME:
        return "❌ Error: agent context unavailable"
    rid = args.get("request_id")
    if not isinstance(rid, int):
        return "❌ Error: request_id (integer) is required"
    try:
        await _post(f"/v1/agents/{AGENT_NAME}/mcp-requests/{rid}/cancel")
    except _ApiError as exc:
        return _failed("The request was not cancelled.", exc)
    _cache_invalidate()
    return f"✅ Request #{rid} cancelled."


async def _handle_validate_package(args: dict) -> str:
    path = str(args.get("path") or "").strip()
    if not path:
        return "❌ Error: path is required"
    try:
        # A remote session's folder is read from its machine first, under
        # the platform's 60 s deadline; a 503 or a timeout is that read
        # failing or running long, which a second attempt would only repeat.
        result = await _post(
            "/v1/mcps/local-package/validate", {"path": path}, timeout=120.0, retry="connect",
        )
    except _ApiError as exc:
        return _failed("The package was not validated.", exc)
    if not isinstance(result, dict):
        return "❌ Error: unexpected response from validate"
    errors = [str(e) for e in (result.get("errors") or [])]
    warnings = [str(w) for w in (result.get("warnings") or [])]
    summary = result.get("summary") or {}
    lines: list[str] = []
    if not result.get("ok"):
        lines.append("❌ Package is not valid yet:")
        lines.extend(f"- {e}" for e in errors or ["unknown validation error"])
        if warnings:
            lines.append("\nWarnings (the catalog's conventions):")
            lines.extend(f"- {w}" for w in warnings)
        lines.append("\nFix these and validate again.")
        return "\n".join(lines)
    name = summary.get("name") or "(unnamed)"
    runtime = summary.get("runtime") or ""
    source = summary.get("source") or ""
    lines.append(f"✅ Package `{name}` is valid ({runtime}{', ' if runtime and source else ''}{source}).")
    if summary.get("skills"):
        lines.append(f"Skills: {', '.join(summary['skills'])}")
    if warnings:
        lines.append("\nWarnings (the catalog's conventions, worth fixing before a catalog entry):")
        lines.extend(f"- {w}" for w in warnings)
    lines.append(
        "\nNext: zip the folder (manifest.json at the zip root or one folder "
        "down; no node_modules, venv, .git or .env) and hand the zip to an "
        "admin, who installs it from Admin → MCP Servers → Install."
    )
    return "\n".join(lines)


# What was not done, per tool, when a refusal reaches ``call_tool`` (the
# handlers that catch their own name it themselves).
_NOT_DONE = {
    "list_enabled_mcps": "The enabled MCPs were not listed.",
    "list_available_mcps": "The available MCPs were not listed.",
    "list_community_mcps": "The community MCPs were not listed.",
    "list_community_skills": "The community skills were not listed.",
    "request_skill_install": "The skill package was not enabled or requested.",
}

_DISPATCH = {
    "list_enabled_mcps": _handle_list_enabled_mcps,
    "list_available_mcps": _handle_list_available_mcps,
    "list_community_mcps": _handle_list_community_mcps,
    "list_community_skills": _handle_list_community_skills,
    "request_skill_install": _handle_request_skill_install,
    "request_mcp_install": _handle_request_install,
    "request_mcp_access": _handle_request_access,
    "disable_mcp_for_agent": _handle_disable_mcp,
    "get_request_status": _handle_get_request_status,
    "cancel_my_request": _handle_cancel_request,
    "validate_mcp_package": _handle_validate_package,
}


@server.call_tool(validate_input=False)
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    arguments, refusal = TOOL_ARGS.check(name, arguments)
    if refusal is not None:
        return refusal
    if name not in ENABLED_TOOLS:
        return [TextContent(
            type="text",
            text=f"❌ Error: tool '{name}' is not available for this session.",
        )]
    handler = _DISPATCH.get(name)
    if handler is None:
        return [TextContent(type="text", text=f"❌ Unknown tool: {name}")]
    try:
        text = await handler(arguments or {})
    except _ApiError as exc:
        text = _failed(_NOT_DONE.get(name, "The platform did not do it."), exc)
    except Exception as exc:  # noqa: BLE001  # last-resort guard
        text = f"❌ Unexpected error: {type(exc).__name__}: {exc}"
    return [TextContent(type="text", text=text)]


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


async def _main() -> None:
    from mcp.server.stdio import stdio_server
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(_main())
