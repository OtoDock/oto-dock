"""Phone API — telephony servers, routes, call prompts, and call-only settings.

Admin-only. Phone servers are the telephony adapters (Asterisk/FreePBX today;
Twilio/3CX later) that routes are provisioned against; the adapter bootstrap +
provisioning logic layers on top of the CRUD here. AMI secrets are stored
encrypted in ``infra_credentials`` keyed ``phone-server-{id}-ami-secret`` — never
in the server row. STT/TTS providers + chat audio live in ``api/audio/audio.py``.

All mutations push fresh config to connected phone servers via the management
WebSocket (``notify_phone_config_changed``).
"""

import asyncio
import contextlib
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import cast

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import config
from adapters.phone import (
    DIRECTIONS,
    INBOUND,
    PHONE_CONTEXT,
    PHONE_OUTBOUND,
    is_outbound,
)
from auth import roles
from auth.providers import (
    UserContext,
    get_current_user,
    mask_email,
    require_admin,
    require_user,
)
from core.session import session_kind
from services.phone import phone_adapters, phone_settings
from services.phone.phone_config import (
    OUTBOUND_PIN_CAPABILITY,
    daemon_capability,
    ensure_ami_user,
    ensure_register_secret,
    notify_phone_config_changed,
)
from services.phone.phone_identity import agent_line_problem, pin_allowed
from storage import database as task_store
from storage.agents import agent_store
from storage.automation import trigger_store
from storage.identity import credential_store
from storage.pg import run_db
from storage.phone import phone_call_log_store, phone_route_store, phone_server_store

logger = logging.getLogger("otodock")
# No route here takes an anonymous caller (auth.providers.require_user).
router = APIRouter(dependencies=[Depends(require_user)])

# Call-only platform settings (``phone_`` prefix stripped on the wire).
_PHONE_SETTING_PREFIX = "phone_"

# Secret storage helpers (shared with the config push via the store).
AMI_SECRET_KEY = phone_server_store.AMI_SECRET_KEY
TWILIO_AUTH_TOKEN_KEY = phone_server_store.TWILIO_AUTH_TOKEN_KEY
_ami_cred_name = phone_server_store.ami_cred_name
_register_cred_name = phone_server_store.register_cred_name
_twilio_cred_name = phone_server_store.twilio_cred_name


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class PhoneRouteCreate(BaseModel):
    direction: str  # one of adapters.phone.DIRECTIONS
    name: str = ""
    agent: str = "personal-assistant"
    language: str = "en"
    # Read the caller's language from the audio and switch the call to it
    # (the route's language stays the greeting's and the start). On for new
    # routes. Any string is accepted here; a language the identifier has no
    # label for runs the call without detection.
    language_detect: bool = True
    llm_mode: str = "proxy"
    # Where the agent may hand the caller: [{label, number}], the only
    # numbers transfer_call ever dials.
    transfer_targets: list[dict] = []
    phone_server_id: int | None = None
    stt_provider_id: int | None = None
    tts_provider_id: int | None = None
    # A voice for this route only (the TTS provider's own id); "" = the
    # provider's voice for the call's language.
    voice_id: str = ""
    greeting: str = ""
    phone_context_override: str = ""
    backchannel_mode: str = "on"       # per-route filler toggle: on | off
    thinking_filler_mode: str = "on"   # per-route filler toggle: on | off
    background_sound: str = "off"  # ambience bed: off | call_center | office | city | nature
    enabled: bool = True
    audiosocket_uuid: str | None = None
    did: str = ""  # inbound DID the PBX maps to this route (provisioned on the adapter)
    ami_caller_id: str = ""
    ami_outbound_context: str = ""
    dial_prefix: str = ""  # outbound: prepended to the number → selects the FreePBX outbound route/trunk
    # Optional bound trigger (scope='agent', matching agent). When
    # set, the warmup handler builds a ``trigger_payload`` from inbound call
    # context and threads it into ``get_dynamic_contexts`` so manifest
    # ``agent_context`` blocks resolve ``${trigger.*}`` tokens.
    trigger_slug: str | None = None
    # Who the caller IS on this route and what the session may touch (see
    # ``_validate_route_identity``): ``caller`` (default) / ``user``
    # (+ ``identity_user_sub``); ``remember_callers`` off = every caller
    # ephemeral. ``role`` is accepted for compatibility and ignored: an
    # external caller always runs as viewer (the selector was removed
    # 2026-09-08; the column is kept and always written as ``viewer``).
    identity_mode: str = "caller"
    identity_user_sub: str | None = None
    role: str = "viewer"
    remember_callers: bool = True
    # The agent's own line (``identity_mode`` 'agent'): the management tools
    # the route ticks open (``mcp_session_filter.AGENT_LINE_TICKABLE``).
    line_tools: list[str] = []
    # Request-only, never on the row or in a response: an inbound PIN set
    # with the route (the phone-server secret shape, stored encrypted like
    # the sub-resource does), and the acknowledgement a user-mode inbound
    # route needs to save without one (``_require_no_pin_acknowledged``).
    pin: str | None = None
    acknowledge_no_pin: bool = False


class PhoneRouteUpdate(BaseModel):
    direction: str | None = None
    name: str | None = None
    agent: str | None = None
    language: str | None = None
    language_detect: bool | None = None
    llm_mode: str | None = None
    transfer_targets: list[dict] | None = None
    phone_server_id: int | None = None
    stt_provider_id: int | None = None
    tts_provider_id: int | None = None
    voice_id: str | None = None
    greeting: str | None = None
    phone_context_override: str | None = None
    backchannel_mode: str | None = None
    thinking_filler_mode: str | None = None
    background_sound: str | None = None
    enabled: bool | None = None
    audiosocket_uuid: str | None = None
    did: str | None = None
    ami_caller_id: str | None = None
    ami_outbound_context: str | None = None
    dial_prefix: str | None = None
    # Empty string clears the binding; null = field not supplied (exclude_unset).
    trigger_slug: str | None = None
    identity_mode: str | None = None
    # Empty string clears the tied user (same contract as trigger_slug).
    identity_user_sub: str | None = None
    role: str | None = None  # accepted, ignored (always viewer) — see PhoneRouteCreate
    remember_callers: bool | None = None
    line_tools: list[str] | None = None
    # Request-only (see PhoneRouteCreate); ``pin: null`` means no change.
    pin: str | None = None
    acknowledge_no_pin: bool = False


# The two request-only route fields: excluded from every store write and
# from the row the adapters provision.
_REQUEST_ONLY = {"pin", "acknowledge_no_pin"}


class PhoneServerCreate(BaseModel):
    name: str
    adapter_type: str = "asterisk_manual"
    host: str = ""
    config: dict = {}
    credentials: dict = {}
    is_default: bool = False
    ami_secret: str | None = None  # stored encrypted, not on the row
    twilio_auth_token: str | None = None  # stored encrypted, not on the row


class PhoneServerUpdate(BaseModel):
    name: str | None = None
    adapter_type: str | None = None
    host: str | None = None
    config: dict | None = None
    credentials: dict | None = None


class SecretSet(BaseModel):
    value: str


# ---------------------------------------------------------------------------
# Adapter cascade helpers (provisioning routes on the phone server)
# ---------------------------------------------------------------------------

async def _load_adapter(server: dict):
    """Build the control-plane adapter for a server row (off the event loop);
    a type this install does not offer is a 400."""
    try:
        return await asyncio.to_thread(phone_adapters.load_adapter, server)
    except phone_adapters.PhoneAdapterError as e:
        raise _adapter_http_error(e) from e


def _adapter_http_error(e: phone_adapters.PhoneAdapterError) -> HTTPException:
    """Map a PhoneAdapterError onto the HTTP envelope (502 vendor / 400 / 504)."""
    detail = e.message
    if e.vendor_status is not None:
        detail = f"{e.message} The provider answered with code {e.vendor_status}."
    return HTTPException(status_code=e.status_code, detail=detail)


async def _resolve_verified_server(phone_server_id: int | None) -> dict:
    """Resolve the target server for a route and require it be bootstrap-verified.

    Falls back to the default server when none is supplied (direct-API
    convenience; the dashboard always sends one).
    """
    if phone_server_id is None:
        server = await asyncio.to_thread(phone_server_store.get_default_server)
        if not server:
            raise HTTPException(status_code=400, detail="No phone server configured.")
    else:
        server = await asyncio.to_thread(phone_server_store.get_server, phone_server_id)
        if not server:
            raise HTTPException(status_code=404, detail="Phone server not found")
    if server.get("bootstrap_status") != "verified":
        raise HTTPException(
            status_code=409,
            detail=(
                f"The phone server {server['name']!r} is not verified. Its state is "
                f"{server.get('bootstrap_status')}. Finish its setup and verify it first."
            ),
        )
    return server


def _bootstrap_log_append(existing: str, line: str) -> str:
    """Append a timestamped line to a server's bootstrap_log (newest last, capped)."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    combined = ((existing or "") + f"\n[{stamp}] {line}").strip()
    return combined[-4000:]  # bounded audit trail


async def _assert_did_available(
    server_id: int, did: str, direction: str, exclude_route_id: str | None = None,
) -> None:
    """409 if an inbound DID is already routed on this server (the DB has a
    unique index on it — pre-checking gives a clean message instead of a 500)."""
    if direction != INBOUND or not did:
        return
    routes = await asyncio.to_thread(phone_route_store.get_all_routes)
    for r in routes:
        if (
            r.get("phone_server_id") == server_id
            and r.get("direction") == INBOUND
            and r.get("did") == did
            and r.get("id") != exclude_route_id
        ):
            raise HTTPException(
                status_code=409,
                detail=f"DID {did} is already routed on this phone server.",
            )


# ---------------------------------------------------------------------------
# Routes CRUD
# ---------------------------------------------------------------------------

def _decorate_routes_with_pin(routes: list[dict]) -> list[dict]:
    """Boolean-flag masking (the ``_decorate_server`` pattern): the PIN value
    itself never appears in any API response. Also attaches the route's
    server-computed ``warnings`` (identity advisories)."""
    out = []
    for r in routes:
        pin_configured = bool(phone_route_store.get_route_pin(r["id"]))
        out.append({
            **r,
            "pin_configured": pin_configured,
            "warnings": _route_warnings(r, pin_configured=pin_configured),
        })
    return out


# ---------------------------------------------------------------------------
# Route identity (who the caller IS on this route)
# ---------------------------------------------------------------------------

# ``shared`` was an option until 2026-09-07: per-caller on a Shared-only
# agent IS the shared space (id kept, no per-caller memory) and
# ``remember_callers`` off covers "no memory" elsewhere, so it added nothing.
# A stored legacy value resolves as ``caller`` and is upgraded on the next save.
_IDENTITY_MODES = ("caller", "user", "agent")
_LEGACY_IDENTITY_MODE = "shared"
# The body keys whose presence on a PUT re-runs the identity rules on the
# post-edit row (the route form sends every field; the table's enable toggle
# sends ``enabled`` alone).
_IDENTITY_KEYS = ("identity_mode", "identity_user_sub", "agent", "direction", "line_tools")
# The legacy ``phone_routes.role`` column, written as viewer on every save:
# its CHECK knows three member words, and the identity resolver ignores it
# (an external caller acts as ``roles.EXTERNAL``, never a stored role).
_ROUTE_ROLE = roles.VIEWER
# A PIN being set is 6 digits; one stored earlier with 4 or 5 keeps working
# (the daemon compares whatever is stored) until it is changed.
_PIN_RE = re.compile(r"^\d{6}$")


def _validate_direction(value: str) -> None:
    """The adapters provision anything that is not outbound as inbound, so the
    spelling is an enum on every save (the no-PIN rule keys on it)."""
    if value not in DIRECTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown direction {value!r}: expected one of {list(DIRECTIONS)}",
        )


def _validate_pin_value(value: str) -> None:
    """6 digits; the error never echoes the value."""
    if not _PIN_RE.fullmatch(value or ""):
        raise HTTPException(status_code=400, detail="The PIN must be 6 digits")


_PIN_SCOPE = (
    "PIN protection is for inbound routes and for outbound routes tied to "
    "a platform user"
)
_PIN_DAEMON = "The phone server does not gate outbound calls yet: update it first"
_PIN_STRANDED = "This route has a PIN configured. Remove the PIN before this change."


def _require_pin_allowed(route: dict) -> None:
    """A PIN may be set on ``route`` (the post-save row): the scope rule
    (``phone_identity.pin_allowed``), and on an outbound route a connected
    daemon that gates outbound calls, since a released daemon gates inbound
    calls only and would dial without asking for the code."""
    if not pin_allowed(route):
        raise HTTPException(status_code=400, detail=_PIN_SCOPE)
    if is_outbound(route.get("direction")) and not daemon_capability(OUTBOUND_PIN_CAPABILITY):
        raise HTTPException(status_code=409, detail=_PIN_DAEMON)


def _tied_user_label(sub: str, user: dict | None = None) -> str:
    """How the route's tied user is named in advisories and refusals."""
    if user is None:
        user = task_store.get_user(sub) if sub else None
    if not user:
        return "the tied user"
    return user.get("display_name") or user.get("name") or sub


#: What anyone who calls a line that answers as the agent can do while it
#: has no PIN, in the route form's words: one sentence, then one line each.
#: The form's confirm and the refusal of a save without it say the same.
AGENT_LINE_NO_PIN = "Anyone who calls this line acts as the agent itself. They can:"
AGENT_LINE_CAN = (
    "read, change and remove what the agent remembers",
    "hear its Notebook",
    "change its shared files",
    "use its tools, its accounts and the tools you ticked",
)

#: What a tick adds to that list, one line a tool.
AGENT_LINE_TICK_REACH = {
    "delegation-mcp": "read the agent's shared chats and write in them",
    "schedules-mcp": "read what the agent's tasks answered",
}


def agent_line_can(line_tools) -> list[str]:
    """What anyone who calls a line with no PIN can do, with its ticks."""
    ticked = set(line_tools or ())
    return [*AGENT_LINE_CAN, *(said for name, said in AGENT_LINE_TICK_REACH.items() if name in ticked)]


def _require_no_pin_acknowledged(route: dict, *, has_pin: bool, acknowledged: bool) -> None:
    """A user-mode or agent-mode inbound route without a PIN saves only when
    the request carries ``acknowledge_no_pin``: whoever calls it acts as the
    tied user or as the agent itself.
    Judged on the post-save row; ``has_pin`` counts a stored PIN and one set
    by the same request."""
    mode = route.get("identity_mode") or "caller"
    if mode not in ("user", "agent"):
        return
    if route.get("direction", INBOUND) != INBOUND or has_pin or acknowledged:
        return
    if mode == "agent":
        detail = "\n".join([
            "This line has no PIN.", AGENT_LINE_NO_PIN,
            *(f"- {can}" for can in agent_line_can(route.get("line_tools"))),
            "Set a PIN, or confirm that the line runs without one."])
    else:
        who = _tied_user_label(route.get("identity_user_sub") or "")
        detail = (f"This line has no PIN. Anyone who calls it acts as {who}, with all "
                  "their tools and credentials. Set a PIN, or send "
                  "acknowledge_no_pin=true to save it without one.")
    raise HTTPException(status_code=400, detail=detail)


def _tied_user_problem(sub: str, agent: str) -> str:
    """Why ``sub`` cannot back a ``user`` route on ``agent`` ("" = fine).

    Shared by the save-time validator (400) and the warnings decoration
    (a user who was fine at save time can be deleted, lose the agent, or be
    locked later — the warmup falls back to per-caller identity then).
    """
    user = task_store.get_user(sub) if sub else None
    if not user:
        return "The tied user no longer exists"
    if not user.get("username"):
        return "The person this line acts as has never signed in, so they have no username yet"
    if user.get("locked_until"):
        return "The tied user account is locked"
    if not roles.is_admin(user.get("role")) and agent not in task_store.get_user_agent_roles(sub):
        return "The tied user has no access to this agent"
    return ""


def _validate_route_identity(merged: dict) -> None:
    """Save-time rules for the identity fields on the (post-edit) route.

    - ``identity_mode`` is an enum.
    - ``user`` needs an existing, unlocked platform user with a username who
      is admin or assigned to the agent. Whether an inbound line is
      PIN-protected is judged next by ``_require_no_pin_acknowledged``.
    """
    mode = merged.get("identity_mode") or "caller"
    if mode not in _IDENTITY_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"The line cannot act as {mode!r}. Pick one of {list(_IDENTITY_MODES)}.",
        )
    agent = merged.get("agent") or ""
    if mode == "user":
        sub = merged.get("identity_user_sub") or ""
        if not sub:
            raise HTTPException(
                status_code=400,
                detail="A line that acts as a person needs that person. Pick the person it runs as.",
            )
        problem = _tied_user_problem(sub, agent) or _shared_only_tie_problem(sub, agent)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
    if mode == "agent":
        if agent_line_problem(agent):
            raise HTTPException(status_code=400, detail=(
                "This agent has no shared space, so a route cannot run as the agent itself."))
        offered = set(line_tools_offered())
        unknown = [t for t in (merged.get("line_tools") or []) if t not in offered]
        if unknown:
            raise HTTPException(status_code=400, detail=(
                f"{', '.join(unknown)} cannot be opened on the agent's own line."))


def _shared_only_tie_problem(sub: str, agent: str) -> str:
    """On a Shared-only agent a person has no folder of their own and the
    agent's own state takes the editor role: a tie to a viewer or a
    contributor there would fail every call, so it is refused at save."""
    from core.session.visibility import is_shared_only
    if not is_shared_only(agent):
        return ""
    from auth.providers import acting_role_of
    if roles.can_edit(acting_role_of(sub, agent)):
        return ""
    return "On a Shared-only agent only an editor or a manager can talk with the agent by phone."


def line_tools_offered() -> list[str]:
    """The management tools a route on the agent's own line may tick: the
    tickable ones whose manifest takes calls."""
    from services.mcp import mcp_registry
    from services.mcp.mcp_session_filter import AGENT_LINE_TICKABLE
    out = []
    for name in sorted(AGENT_LINE_TICKABLE):
        manifest = mcp_registry.get_manifest(name)
        if manifest is not None and session_kind.PHONE.name not in (manifest.exclude_from or []):
            out.append(name)
    return out


def _route_warnings(route: dict, *, pin_configured: bool | None = None) -> list[str]:
    """Server-computed advisories shown next to the route (the standing
    marker; the save-time refusal is ``_require_no_pin_acknowledged``).

    - A user-tied inbound line without a PIN, or a user-tied outbound route
      without one: whoever is on the line acts as that user. An outbound
      route's PIN that no connected daemon asks for (a released daemon gates
      inbound calls only).
    - A tied platform admin on an admin-only agent: calls run with manager
      rights (the cap for phone lines).
    - A tied user that no longer qualifies (deleted / lost access / locked):
      calls fall back to per-caller identity.
    (External routes carry no engine or placement advisory: an external call
    always runs in the local sandbox, on every engine — the external principal
    is a viewer and the target resolver forces non-owner roles to local.)
    """
    warnings: list[str] = []
    mode = route.get("identity_mode") or "caller"
    agent = route.get("agent") or ""
    if mode == "agent":
        if agent_line_problem(agent):
            warnings.append("This agent has no shared space: calls fall back to the per-caller identity.")
        elif not (bool(phone_route_store.get_route_pin(route["id"])) if pin_configured is None
                  else pin_configured):
            warnings.append(
                "Outbound calls on this line act as the agent itself. Whoever answers can read, "
                "change and remove what it remembers. Set a PIN on this line."
                if is_outbound(route.get("direction")) else
                "This line has no PIN. Anyone who calls it acts as the agent itself. They can read, "
                "change and remove what it remembers.")
        return warnings
    if mode == "user":
        sub = route.get("identity_user_sub") or ""
        problem = _tied_user_problem(sub, agent)
        if problem:
            warnings.append(
                f"{problem}. Calls on this line act as each caller instead."
            )
            return warnings
        user = task_store.get_user(sub) or {}
        who = _tied_user_label(sub, user)
        if pin_configured is None:
            pin_configured = bool(phone_route_store.get_route_pin(route["id"]))
        if is_outbound(route.get("direction")):
            if not pin_configured:
                warnings.append(
                    f"Outbound calls on this line act as {who}. Whoever answers "
                    "acts as that user. Set a PIN on this line."
                )
            elif not daemon_capability(OUTBOUND_PIN_CAPABILITY):
                warnings.append(
                    "No connected phone server gates outbound calls: the PIN is "
                    "not asked for until the phone server is updated."
                )
        else:
            if not pin_configured:
                warnings.append(
                    f"This line has no PIN. Anyone who calls it acts as {who}. "
                    "Set a PIN on this line."
                )
        if roles.is_admin(user.get("role")) and agent_store.is_admin_only(agent):
            warnings.append(
                f"{who} is an admin, and the agent is for admins only. Calls on this "
                "line run with manager rights, the most a phone line gets."
            )
    return warnings


@router.get("/v1/admin/phone/routes")
async def list_phone_routes(user: UserContext | None = Depends(get_current_user)):
    """List all phone routes."""
    require_admin(user)
    routes = await asyncio.to_thread(phone_route_store.get_all_routes)
    routes = await asyncio.to_thread(_decorate_routes_with_pin, routes)
    return {"routes": routes}


# Ambience templates shipped with the phone daemon (phone/ambience.py).
# Validated here so a typo 400s instead of silently playing nothing.
_BACKGROUND_SOUNDS = {"off", "call_center", "office", "city", "nature"}


def _validate_background_sound(value: str) -> None:
    if value not in _BACKGROUND_SOUNDS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"There is no background sound {value!r}. Pick one of "
                f"{sorted(_BACKGROUND_SOUNDS)}."
            ),
        )


_TRANSFER_TARGETS_MAX = 20
_TRANSFER_LABEL_MAX = 40
# ASCII digits only: Python's ``\d`` takes every Unicode digit, which the
# AMI Exten and the TwiML would then dial.
_TRANSFER_NUMBER_RE = re.compile(r"\+?[0-9]{2,20}")


def _validate_transfer_targets(targets) -> list[dict]:
    """The route's transfer targets: at most 20 entries of ``{label,
    number}``, a label of 1 to 40 characters unique on the route, a number
    of 2 to 20 digits with an optional leading plus. Returns the normalised
    list (stripped strings, nothing else kept)."""
    if not isinstance(targets, list):
        raise HTTPException(status_code=400, detail="The transfer numbers must be a list.")
    if len(targets) > _TRANSFER_TARGETS_MAX:
        raise HTTPException(
            status_code=400,
            detail=f"A line takes at most {_TRANSFER_TARGETS_MAX} transfer numbers.")
    out: list[dict] = []
    seen: set[str] = set()
    for i, entry in enumerate(targets, start=1):
        if not isinstance(entry, dict):
            raise HTTPException(status_code=400, detail=f"Transfer number {i} must have a label and a number.")
        label = str(entry.get("label") or "").strip()
        number = str(entry.get("number") or "").strip()
        if not label or len(label) > _TRANSFER_LABEL_MAX:
            raise HTTPException(
                status_code=400,
                detail=f"Transfer number {i} needs a label of 1 to {_TRANSFER_LABEL_MAX} characters.")
        if not _TRANSFER_NUMBER_RE.fullmatch(number):
            raise HTTPException(
                status_code=400,
                detail=f"Transfer number {i}, {label}, needs 2 to 20 digits. "
                       "It may start with a plus.")
        if label.casefold() in seen:
            raise HTTPException(
                status_code=400, detail=f"The label {label!r} is used for two transfer numbers.")
        seen.add(label.casefold())
        out.append({"label": label, "number": number})
    return out


_VOICE_ID_MAX = 120


def _validate_voice_id(value) -> str:
    """A per-route voice id as the admin pasted it from the provider's
    library: at most 120 characters, no whitespace; "" keeps the provider's
    voice for the call's language."""
    value = str(value or "").strip()
    if len(value) > _VOICE_ID_MAX or any(ch.isspace() for ch in value):
        raise HTTPException(
            status_code=400,
            detail=f"A voice ID has at most {_VOICE_ID_MAX} characters and no spaces.")
    return value


def _validate_trigger_slug(slug: str, agent: str) -> None:
    """Defence-in-depth: the bound trigger must exist for this agent in agent
    scope. Frontend already enforces this on the dropdown — but admin-only
    surfaces still validate so a stale slug or a direct curl can't slip through
    and produce silent NULL lookups at warmup time.
    """
    row = trigger_store.get_trigger_by_slug(
        scope="agent", owner=agent, slug=slug,
    )
    if not row:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Trigger {slug!r} not found for agent {agent!r} in agent "
                "scope. Triggers must exist before they can be bound to a "
                "phone route."
            ),
        )


@router.post("/v1/admin/phone/routes")
async def create_phone_route(
    req: PhoneRouteCreate,
    user: UserContext | None = Depends(get_current_user),
):
    """Create a phone route and provision it on its phone server.

    Gates on a bootstrap-verified server, allocates an AudioSocket UUID for
    inbound, inserts the row (and stores a ``pin`` sent with it, before any
    adapter call), then asks the adapter to provision it. A provision failure
    rolls the row and the PIN back and surfaces the adapter's status
    (502/400/504).
    """
    u = require_admin(user)
    data = req.model_dump(exclude=_REQUEST_ONLY)
    data["role"] = _ROUTE_ROLE
    _validate_direction(data.get("direction", INBOUND))
    if req.pin is not None:
        _validate_pin_value(req.pin)
        _require_pin_allowed(data)
    _validate_background_sound(data.get("background_sound", "off"))
    data["transfer_targets"] = _validate_transfer_targets(data.get("transfer_targets") or [])
    data["voice_id"] = _validate_voice_id(data.get("voice_id"))
    if data.get("trigger_slug"):
        await asyncio.to_thread(
            _validate_trigger_slug, data["trigger_slug"], data["agent"],
        )
    await asyncio.to_thread(_validate_route_identity, data)
    await asyncio.to_thread(
        _require_no_pin_acknowledged, data,
        has_pin=req.pin is not None, acknowledged=req.acknowledge_no_pin,
    )

    server = await _resolve_verified_server(data.get("phone_server_id"))
    data["phone_server_id"] = server["id"]
    await _assert_did_available(server["id"], data.get("did") or "", data["direction"])
    # Inbound routes need a stable AudioSocket UUID — it's baked into the PBX
    # DID→UUID mapping. Allocate one when the caller didn't supply it.
    if data["direction"] == INBOUND and not data.get("audiosocket_uuid"):
        data["audiosocket_uuid"] = str(uuid.uuid4())

    route = await asyncio.to_thread(phone_route_store.create_route, data)
    from services.phone.outside_upgrade import give_conversations_tool
    await asyncio.to_thread(give_conversations_tool, route["agent"])
    if req.pin is not None:
        # The PBX is never pointed at a row the admin meant to be PIN-gated
        # and is not: the PIN lands first, or the route is not created.
        try:
            await asyncio.to_thread(phone_route_store.set_route_pin, route["id"], req.pin)
        except Exception as e:
            logger.error("Storing the PIN for new route %s failed: %s",
                         route["id"], type(e).__name__)
            await asyncio.to_thread(phone_route_store.delete_route, route["id"])
            raise HTTPException(
                status_code=500, detail="Route not created: the PIN could not be stored") from e

    adapter = await _load_adapter(server)
    try:
        handle = await adapter.provision_route(route)
    except phone_adapters.PhoneAdapterError as e:
        # Roll the row back so a failed provision leaves no orphan.
        await asyncio.to_thread(phone_route_store.delete_route, route["id"])
        if req.pin is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(phone_route_store.delete_route_pin, route["id"])
        logger.warning(
            "Provision failed for route %s on server %s: %s",
            route["id"], server["id"], e,
        )
        raise _adapter_http_error(e) from e

    updated = await asyncio.to_thread(
        phone_route_store.set_adapter_data,
        route["id"],
        adapter_data=handle.adapter_data,
        audiosocket_uuid=handle.audiosocket_uuid,
    )
    route = updated or route
    logger.info("Admin %s created phone route: %s (%s)", mask_email(u.email), route['id'], route['name'])
    if req.pin is not None:
        logger.info("Admin %s set the PIN on phone route %s", mask_email(u.email), route['id'])
    await notify_phone_config_changed()
    # ``provisioning_instructions`` is non-persisted human follow-up (e.g. the
    # manual adapter's AstDB command); the dashboard shows it after create.
    warnings = await asyncio.to_thread(
        _route_warnings, route, pin_configured=req.pin is not None)
    return {**route, "provisioning_instructions": handle.instructions, "warnings": warnings}


@router.put("/v1/admin/phone/routes/{route_id}")
async def update_phone_route(
    route_id: str,
    req: PhoneRouteUpdate,
    user: UserContext | None = Depends(get_current_user),
):
    """Update a phone route.

    Edits that don't change the *provisioning identity* (server / DID / direction)
    are a plain DB update. When that identity changes the route is re-provisioned:
    provision on the (possibly new) server FIRST — so a failure leaves the DB and
    the old provisioning untouched — then best-effort tear down the old one.
    A ``pin`` sent with the edit is stored after every check and before any
    write, and its previous state is restored if a later step fails.
    """
    u = require_admin(user)
    data = req.model_dump(exclude_unset=True, exclude=_REQUEST_ONLY)
    # An explicit null is "no change" for every field the store drops (it
    # keeps only the two clearable ones), so the rules below judge the row
    # that will be written, never a null standing in for the current value.
    data = {k: v for k, v in data.items()
            if v is not None or k in ("trigger_slug", "identity_user_sub")}
    if "role" in data:
        # Ignored (always viewer); a legacy editor/manager row converges on
        # its next save, like the legacy ``shared`` identity mode.
        data["role"] = _ROUTE_ROLE
    if data.get("direction") is not None:
        _validate_direction(data["direction"])
    if data.get("background_sound") is not None:
        _validate_background_sound(data["background_sound"])
    if data.get("transfer_targets") is not None:
        data["transfer_targets"] = _validate_transfer_targets(data["transfer_targets"])
    if data.get("voice_id") is not None:
        data["voice_id"] = _validate_voice_id(data["voice_id"])
    existing = await asyncio.to_thread(phone_route_store.get_route, route_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Route not found")
    post_edit = {**existing, **data}
    if req.pin is not None:
        _validate_pin_value(req.pin)
        _require_pin_allowed(post_edit)
    stored_pin = await asyncio.to_thread(phone_route_store.get_route_pin, route_id)
    if stored_pin and not pin_allowed(post_edit):
        # A silent flip (to outbound in caller identity, or an outbound route
        # from a user to callers) would strand the encrypted credential AND
        # disarm the PIN without anyone noticing — make the admin remove it
        # first (the route form does so on the admin's confirm).
        raise HTTPException(status_code=409, detail=_PIN_STRANDED)
    if (stored_pin and is_outbound(post_edit.get("direction"))
            and not is_outbound(existing.get("direction"))):
        # A stored PIN going outbound with its route is judged as if it were
        # being set there: without a daemon that gates outbound calls the
        # route would dial ungated with a secret nobody asks for.
        _require_pin_allowed(post_edit)
    if data.get("trigger_slug"):
        # Resolve effective agent (post-edit) before validating the trigger
        # belongs to it — the same PUT may rebind both fields.
        target_agent = data.get("agent") or existing["agent"]
        await asyncio.to_thread(
            _validate_trigger_slug, data["trigger_slug"], target_agent,
        )
    if (existing.get("identity_mode") == _LEGACY_IDENTITY_MODE
            and "identity_mode" not in data):
        # A row saved before the option was removed: upgrade it on this save.
        data["identity_mode"] = "caller"
    if any(k in data for k in _IDENTITY_KEYS):
        # Re-validate the identity rules on the post-edit row — the same PUT
        # may rebind the agent or flip the direction.
        post_edit = {**existing, **data}
        await asyncio.to_thread(_validate_route_identity, post_edit)
        await asyncio.to_thread(
            _require_no_pin_acknowledged, post_edit,
            has_pin=bool(stored_pin) or req.pin is not None,
            acknowledged=req.acknowledge_no_pin,
        )

    if req.pin is not None:
        # Before any write: a store failure changes nothing, and a user-mode
        # row never goes live without the PIN that satisfied the rule.
        try:
            await asyncio.to_thread(phone_route_store.set_route_pin, route_id, req.pin)
        except Exception as e:
            logger.error("Storing the PIN for route %s failed: %s", route_id, type(e).__name__)
            raise HTTPException(
                status_code=500, detail="The PIN could not be saved. The line is unchanged.") from e

    identity_changed = any(
        f in data and data[f] != existing.get(f)
        for f in ("phone_server_id", "did", "direction")
    )

    try:
        if identity_changed:
            merged = {**existing, **data}
            server = await _resolve_verified_server(merged.get("phone_server_id"))
            merged["phone_server_id"] = server["id"]
            data["phone_server_id"] = server["id"]
            await _assert_did_available(
                server["id"], merged.get("did") or "",
                merged.get("direction", INBOUND), exclude_route_id=route_id,
            )
            if merged.get("direction", INBOUND) == INBOUND and not merged.get("audiosocket_uuid"):
                merged["audiosocket_uuid"] = str(uuid.uuid4())
            # Provision on the target server FIRST: the DB stays untouched on failure.
            new_adapter = await _load_adapter(server)
            try:
                handle = await new_adapter.provision_route(merged)
            except phone_adapters.PhoneAdapterError as e:
                logger.warning("Re-provision failed for route %s: %s", route_id, e)
                raise _adapter_http_error(e) from e
            # Best-effort tear-down of the old provisioning (never blocks the edit).
            old_server = await asyncio.to_thread(
                phone_server_store.get_server, cast("int", existing.get("phone_server_id")),
            )
            if old_server:
                try:
                    old_adapter = await _load_adapter(old_server)
                    await old_adapter.deprovision_route(existing)
                except phone_adapters.PhoneAdapterError as e:
                    logger.warning("Old deprovision failed for route %s (continuing): %s", route_id, e)
            await asyncio.to_thread(phone_route_store.update_route, route_id, data)
            route = await asyncio.to_thread(
                phone_route_store.set_adapter_data,
                route_id,
                adapter_data=handle.adapter_data,
                audiosocket_uuid=handle.audiosocket_uuid or merged.get("audiosocket_uuid"),
            )
        else:
            route = await asyncio.to_thread(phone_route_store.update_route, route_id, data)
    except Exception:
        if req.pin is not None:
            with contextlib.suppress(Exception):
                if stored_pin:
                    await asyncio.to_thread(phone_route_store.set_route_pin, route_id, stored_pin)
                else:
                    await asyncio.to_thread(phone_route_store.delete_route_pin, route_id)
        raise

    if not route:
        raise HTTPException(status_code=404, detail="Route not found")
    if route["agent"] != existing["agent"]:
        from services.phone.outside_upgrade import give_conversations_tool
        await asyncio.to_thread(give_conversations_tool, route["agent"])
    logger.info("Admin %s updated phone route: %s", mask_email(u.email), route_id)
    if req.pin is not None:
        logger.info("Admin %s set the PIN on phone route %s", mask_email(u.email), route_id)
    await notify_phone_config_changed()
    warnings = await asyncio.to_thread(_route_warnings, route)
    return {**route, "warnings": warnings}


@router.delete("/v1/admin/phone/routes/{route_id}")
async def delete_phone_route(
    route_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Delete a phone route, de-provisioning it on the phone server first.

    De-provision is best-effort: if the PBX call fails the row is still removed
    (so the dashboard never gets stuck) and the response carries a ``warning``
    so the admin can clean the PBX side manually.
    """
    u = require_admin(user)
    route = await asyncio.to_thread(phone_route_store.get_route, route_id)
    if not route:
        raise HTTPException(status_code=404, detail="Route not found")

    warning = ""
    server = None
    if route.get("phone_server_id"):
        server = await asyncio.to_thread(
            phone_server_store.get_server, route["phone_server_id"],
        )
    if server:
        try:
            adapter = await _load_adapter(server)
            await adapter.deprovision_route(route)
        except phone_adapters.PhoneAdapterError as e:
            warning = (
                "Route removed, but de-provisioning on the phone server failed: "
                f"{e.message}"
            )
            logger.warning("Deprovision failed for route %s (deleting anyway): %s", route_id, e)

    await asyncio.to_thread(phone_route_store.delete_route, route_id)
    # Best-effort: drop the route's encrypted PIN credential with it.
    try:
        await asyncio.to_thread(phone_route_store.delete_route_pin, route_id)
    except psycopg.Error:
        logger.warning("PIN credential cleanup failed for route %s", route_id)
    logger.info("Admin %s deleted phone route: %s", mask_email(u.email), route_id)
    await notify_phone_config_changed()
    resp = {"status": "deleted"}
    if warning:
        resp["warning"] = warning
    return resp


# ---------------------------------------------------------------------------
# Route PIN (inbound access code) — write-only secret sub-resource, the
# phone-server ami-secret/twilio-auth-token shape. Encrypted at rest
# (infra_credentials sidecar), surfaced only as ``pin_configured``. A route
# save may carry the PIN too (``pin`` on POST/PUT).
# ---------------------------------------------------------------------------


@router.put("/v1/admin/phone/routes/{route_id}/pin")
async def set_phone_route_pin(
    route_id: str,
    req: SecretSet,
    user: UserContext | None = Depends(get_current_user),
):
    """Set the route's PIN (6 digits). The value is never echoed back, never
    logged, and never appears in route responses."""
    u = require_admin(user)
    route = await asyncio.to_thread(phone_route_store.get_route, route_id)
    if not route:
        raise HTTPException(status_code=404, detail="Route not found")
    _require_pin_allowed(route)
    _validate_pin_value(req.value)
    await asyncio.to_thread(phone_route_store.set_route_pin, route_id, req.value)
    logger.info("Admin %s set the PIN on phone route %s", mask_email(u.email), route_id)
    await notify_phone_config_changed()
    return {"status": "ok", "pin_configured": True}


@router.delete("/v1/admin/phone/routes/{route_id}/pin")
async def delete_phone_route_pin(
    route_id: str,
    acknowledge_no_pin: bool = False,
    user: UserContext | None = Depends(get_current_user),
):
    """Remove the PIN. On a user-mode inbound route that has one, the same
    acknowledgement a PIN-less save needs (``?acknowledge_no_pin=true``)."""
    u = require_admin(user)
    route = await asyncio.to_thread(phone_route_store.get_route, route_id)
    if not route:
        raise HTTPException(status_code=404, detail="Route not found")
    if await asyncio.to_thread(phone_route_store.get_route_pin, route_id):
        await asyncio.to_thread(
            _require_no_pin_acknowledged, route,
            has_pin=False, acknowledged=acknowledge_no_pin,
        )
    await asyncio.to_thread(phone_route_store.delete_route_pin, route_id)
    logger.info("Admin %s removed the PIN on phone route %s", mask_email(u.email), route_id)
    await notify_phone_config_changed()
    # A user-tied inbound line just lost its gate — say so.
    warnings = await asyncio.to_thread(_route_warnings, route, pin_configured=False)
    return {"status": "ok", "pin_configured": False, "warnings": warnings}


@router.get("/v1/admin/phone/routes/mcp-preview")
async def preview_route_mcps(
    agent: str,
    identity_mode: str = "caller",
    line_tools: str = "",
    user: UserContext | None = Depends(get_current_user),
):
    """What a session on a route with this agent + identity would attach
    (``line_tools``, comma-separated: the agent line's ticks), and the
    management tools the agent's own line may tick (``line_tools_offered``).

    Manifest-level view (no processes started): the agent's configured MCPs
    minus the phone exclusions and, for an external identity (``caller`` /
    ``shared``), minus the MCPs that never reach external sessions. The
    route form shows it before saving so a misconfiguration is visible.
    """
    require_admin(user)
    if identity_mode not in _IDENTITY_MODES:
        raise HTTPException(status_code=400, detail=f"The line cannot act as {identity_mode!r}.")
    if not await asyncio.to_thread(agent_store.agent_exists, agent):
        raise HTTPException(status_code=404, detail="Agent not found")
    from services.mcp import mcp_registry, outside_picks
    from services.mcp.mcp_session_filter import agent_line_rule
    external = identity_mode not in ("user", "agent")
    ticks = [t for t in line_tools.split(",") if t]
    attached, excluded = await asyncio.to_thread(
        lambda: mcp_registry.preview_session_mcps(
            agent, contexts={"phone"}, external=external,
            picks=outside_picks.load(agent) if external else None,
            kind_rule=agent_line_rule(ticks) if identity_mode == "agent" else None,
        ),
    )
    return {
        "line_tools_offered": [
            {"name": n, "label": getattr(mcp_registry.get_manifest(n), "label", n) or n}
            for n in await asyncio.to_thread(line_tools_offered)],
        "attached": [{"name": m.name, "label": m.label} for m in attached],
        "excluded": [
            {
                "name": name,
                "label": getattr(mcp_registry.get_manifest(name), "label", name) or name,
                "reason": reason,
            }
            for name, reason in excluded.items()
        ],
    }


# ---------------------------------------------------------------------------
# Call log (per-route detail view)
# ---------------------------------------------------------------------------

@router.get("/v1/admin/phone/call-log")
async def get_phone_call_log(
    route_id: str | None = None,
    offset: int = 0,
    limit: int = 50,
    user: UserContext | None = Depends(get_current_user),
):
    """Newest-first call rows (optionally one route's) with outcomes —
    including PIN failures/cooldowns and capacity rejects."""
    require_admin(user)
    limit = max(1, min(int(limit), config.MAX_PAGE_SIZE))
    offset = max(0, int(offset))
    calls, total = await asyncio.to_thread(
        phone_call_log_store.list_calls, route_id or None,
        offset=offset, limit=limit,
    )
    return {"calls": calls, "total": total}


# ---------------------------------------------------------------------------
# Phone servers CRUD
# ---------------------------------------------------------------------------

def _decorate_server(server: dict) -> dict:
    """Attach the secret-configured flags the pill UI renders."""
    creds = credential_store.get_infra_credentials(_ami_cred_name(server["id"]))
    twilio_creds = credential_store.get_infra_credentials(
        _twilio_cred_name(server["id"]))
    return {
        **server,
        "ami_secret_configured": bool(creds.get(AMI_SECRET_KEY, "")),
        "twilio_auth_token_configured": bool(
            twilio_creds.get(TWILIO_AUTH_TOKEN_KEY, "")),
    }


def _decorated_servers() -> list[dict]:
    return [_decorate_server(s) for s in phone_server_store.get_all_servers()]


@router.get("/v1/admin/phone-servers")
async def list_phone_servers(user: UserContext | None = Depends(get_current_user)):
    require_admin(user)
    # ``types``: what this install offers for a new server (the page offers
    # those, and hides the PBX's fields when no PBX type is offered).
    return {"servers": await run_db(_decorated_servers),
            "types": phone_adapters.available_adapter_types()}


@router.post("/v1/admin/phone-servers")
async def create_phone_server(
    req: PhoneServerCreate, user: UserContext | None = Depends(get_current_user),
):
    u = require_admin(user)
    if req.adapter_type not in phone_adapters.ADAPTER_CLASSES:
        raise HTTPException(status_code=400, detail="This kind of phone server is not known.")
    if req.adapter_type not in phone_adapters.available_adapter_types():
        # Local PBX (Asterisk/FreePBX) is disabled on this install (e.g. OtoDock
        # cloud) — see config.LOCAL_PBX_ENABLED.
        raise HTTPException(
            status_code=400,
            detail=f"Phone servers of the kind {req.adapter_type!r} are turned off on this install.",
        )
    data = req.model_dump(exclude={"ami_secret", "twilio_auth_token"})
    try:
        server = await asyncio.to_thread(phone_server_store.create_server, data)
    except Exception as e:  # unique name collision, etc.
        logger.warning("POST /v1/admin/phone-servers: %s", e)
        detail = ("A phone server with this name already exists."
                  if isinstance(e, psycopg.errors.UniqueViolation)
                  else "Could not add the phone server. The server log has the details.")
        raise HTTPException(status_code=400, detail=detail) from e
    if req.ami_secret:
        await asyncio.to_thread(
            credential_store.set_infra_credentials,
            _ami_cred_name(server["id"]), {AMI_SECRET_KEY: req.ami_secret},
        )
    if req.twilio_auth_token:
        await asyncio.to_thread(
            credential_store.set_infra_credentials,
            _twilio_cred_name(server["id"]),
            {TWILIO_AUTH_TOKEN_KEY: req.twilio_auth_token},
        )
    logger.info("Admin %s created phone server: %s (%s)", mask_email(u.email), server['name'], server['adapter_type'])
    await notify_phone_config_changed()
    return await run_db(_decorate_server, server)


@router.put("/v1/admin/phone-servers/{server_id}")
async def update_phone_server(
    server_id: int, req: PhoneServerUpdate,
    user: UserContext | None = Depends(get_current_user),
):
    u = require_admin(user)
    fields = req.model_dump(exclude_unset=True)
    if "adapter_type" in fields and fields["adapter_type"] not in phone_adapters.available_adapter_types():
        raise HTTPException(status_code=400,
                            detail="This phone server's type is not available on this install.")
    server = await asyncio.to_thread(phone_server_store.update_server, server_id, fields)
    if not server:
        raise HTTPException(status_code=404, detail="Phone server not found")
    logger.info("Admin %s updated phone server: %s", mask_email(u.email), server_id)
    await notify_phone_config_changed()
    return await run_db(_decorate_server, server)


@router.delete("/v1/admin/phone-servers/{server_id}")
async def delete_phone_server(
    server_id: int, user: UserContext | None = Depends(get_current_user),
):
    u = require_admin(user)
    in_use = await asyncio.to_thread(phone_server_store.routes_using_server, server_id)
    if in_use:
        raise HTTPException(
            status_code=409,
            detail=f"Server is used by {len(in_use)} route(s): {', '.join(in_use)}. "
                   "Re-assign or delete those routes first.",
        )
    deleted = await asyncio.to_thread(phone_server_store.delete_server, server_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Phone server not found")
    await asyncio.to_thread(credential_store.delete_infra_credentials, _ami_cred_name(server_id))
    await asyncio.to_thread(credential_store.delete_infra_credentials, _register_cred_name(server_id))
    await asyncio.to_thread(credential_store.delete_infra_credentials, _twilio_cred_name(server_id))
    logger.info("Admin %s deleted phone server: %s", mask_email(u.email), server_id)
    await notify_phone_config_changed()
    return {"status": "deleted"}


@router.put("/v1/admin/phone-servers/{server_id}/default")
async def set_phone_server_default(
    server_id: int, user: UserContext | None = Depends(get_current_user),
):
    u = require_admin(user)
    try:
        server = await asyncio.to_thread(phone_server_store.set_default, server_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    logger.info("Admin %s set default phone server: %s", mask_email(u.email), server_id)
    await notify_phone_config_changed()
    return await run_db(_decorate_server, server)


@router.put("/v1/admin/phone-servers/{server_id}/ami-secret")
async def set_phone_server_ami_secret(
    server_id: int, req: SecretSet,
    user: UserContext | None = Depends(get_current_user),
):
    u = require_admin(user)
    server = await asyncio.to_thread(phone_server_store.get_server, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Phone server not found")
    await asyncio.to_thread(
        credential_store.set_infra_credentials,
        _ami_cred_name(server_id), {AMI_SECRET_KEY: req.value},
    )
    logger.info("Admin %s set AMI secret for phone server: %s", mask_email(u.email), server_id)
    await notify_phone_config_changed()
    return {"status": "saved"}


@router.delete("/v1/admin/phone-servers/{server_id}/ami-secret")
async def delete_phone_server_ami_secret(
    server_id: int, user: UserContext | None = Depends(get_current_user),
):
    u = require_admin(user)
    await asyncio.to_thread(credential_store.delete_infra_credentials, _ami_cred_name(server_id))
    logger.info("Admin %s deleted AMI secret for phone server: %s", mask_email(u.email), server_id)
    await notify_phone_config_changed()
    return {"status": "deleted"}


@router.put("/v1/admin/phone-servers/{server_id}/twilio-auth-token")
async def set_phone_server_twilio_auth_token(
    server_id: int, req: SecretSet,
    user: UserContext | None = Depends(get_current_user),
):
    u = require_admin(user)
    server = await asyncio.to_thread(phone_server_store.get_server, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Phone server not found")
    await asyncio.to_thread(
        credential_store.set_infra_credentials,
        _twilio_cred_name(server_id), {TWILIO_AUTH_TOKEN_KEY: req.value},
    )
    logger.info("Admin %s set Twilio auth token for phone server: %s", mask_email(u.email), server_id)
    await notify_phone_config_changed()
    return {"status": "saved"}


@router.delete("/v1/admin/phone-servers/{server_id}/twilio-auth-token")
async def delete_phone_server_twilio_auth_token(
    server_id: int, user: UserContext | None = Depends(get_current_user),
):
    u = require_admin(user)
    await asyncio.to_thread(
        credential_store.delete_infra_credentials, _twilio_cred_name(server_id))
    logger.info("Admin %s deleted Twilio auth token for phone server: %s", mask_email(u.email), server_id)
    await notify_phone_config_changed()
    return {"status": "deleted"}


# ---------------------------------------------------------------------------
# Bootstrap and health, driven by the server's adapter
# ---------------------------------------------------------------------------

async def _get_server_or_404(server_id: int) -> dict:
    server = await asyncio.to_thread(phone_server_store.get_server, server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Phone server not found")
    return server


@router.get("/v1/admin/phone-servers/{server_id}/bootstrap")
async def get_phone_server_bootstrap(
    server_id: int, user: UserContext | None = Depends(get_current_user),
):
    """The one-time setup snippet + current bootstrap state for a server."""
    require_admin(user)
    server = await _get_server_or_404(server_id)
    # Mint this server's register secret (idempotent) before the adapter renders
    # the snippet, so the embedded Bearer token is populated on first view.
    await asyncio.to_thread(ensure_register_secret, server_id)
    # AMI adapters also get a generated manager-user snippet: mint the user +
    # secret (idempotent, admin-set values win) BEFORE loading the adapter so
    # the row config carries the username and Verify works with zero typing.
    ami_username = ami_secret = ""
    ami_file = getattr(phone_adapters.ADAPTER_CLASSES.get(
        server.get("adapter_type", "")), "ami_snippet_file", None)
    if ami_file:
        ami_username, ami_secret = await asyncio.to_thread(ensure_ami_user, server_id)
        server = await _get_server_or_404(server_id)  # re-read: config may have gained the username
    adapter = await _load_adapter(server)
    try:
        snippet = await adapter.get_bootstrap_snippet()
    except phone_adapters.PhoneAdapterError as e:
        raise _adapter_http_error(e) from e
    return {
        "status": server["bootstrap_status"],
        "log": server["bootstrap_log"],
        "snippet": snippet,
        "ami_snippet": (
            adapter.render_ami_user_snippet(ami_username, ami_secret)
            if ami_file else None
        ),
        "ami_snippet_file": ami_file,
        "ami_username": ami_username or None,
        "requires_bootstrap": adapter.requires_bootstrap,
        "supports_sftp": adapter.supports_sftp_bootstrap,
    }


@router.post("/v1/admin/phone-servers/{server_id}/bootstrap/verify")
async def verify_phone_server_bootstrap(
    server_id: int, user: UserContext | None = Depends(get_current_user),
):
    """Verify the one-time bootstrap (adapter-defined) and persist the result."""
    u = require_admin(user)
    server = await _get_server_or_404(server_id)
    adapter = await _load_adapter(server)
    try:
        result = await adapter.verify_bootstrap()
    except phone_adapters.PhoneAdapterError as e:
        raise _adapter_http_error(e) from e
    log = _bootstrap_log_append(
        server["bootstrap_log"], f"verify → {result.status}: {result.detail}",
    )
    server = cast("dict", await asyncio.to_thread(
        phone_server_store.update_server, server_id,
        {"bootstrap_status": result.status, "bootstrap_log": log},
    ))
    logger.info("Admin %s verified phone server %s: %s", mask_email(u.email), server_id, result.status)
    await notify_phone_config_changed()
    return await run_db(_decorate_server, server)


@router.post("/v1/admin/phone-servers/{server_id}/bootstrap/apply")
async def apply_phone_server_bootstrap(
    server_id: int, req: dict,
    user: UserContext | None = Depends(get_current_user),
):
    """Install the bootstrap over SSH/SFTP (FreePBX). SFTP creds are
    one-shot — used for this call and never persisted."""
    u = require_admin(user)
    server = await _get_server_or_404(server_id)
    adapter = await _load_adapter(server)
    try:
        result = await adapter.apply_bootstrap(req or {})
    except phone_adapters.PhoneAdapterError as e:
        log = _bootstrap_log_append(server["bootstrap_log"], f"apply failed: {e.message}")
        await asyncio.to_thread(
            phone_server_store.update_server, server_id, {"bootstrap_log": log},
        )
        raise _adapter_http_error(e) from e
    log = _bootstrap_log_append(
        server["bootstrap_log"], f"apply → {result.status}: {result.detail}",
    )
    server = cast("dict", await asyncio.to_thread(
        phone_server_store.update_server, server_id,
        {"bootstrap_status": result.status, "bootstrap_log": log},
    ))
    logger.info("Admin %s applied bootstrap on phone server %s: %s", mask_email(u.email), server_id, result.status)
    await notify_phone_config_changed()
    return await run_db(_decorate_server, server)


@router.post("/v1/admin/phone-servers/{server_id}/health")
async def check_phone_server_health(
    server_id: int, user: UserContext | None = Depends(get_current_user),
):
    """Probe the server now and persist the health columns."""
    require_admin(user)
    server = await _get_server_or_404(server_id)
    adapter = await _load_adapter(server)
    try:
        status = await adapter.health_check()
    except phone_adapters.PhoneAdapterError as e:
        status = phone_adapters.HealthStatus(healthy=False, detail=e.message)
    server = cast("dict", await asyncio.to_thread(
        phone_server_store.update_server, server_id,
        {
            "last_health_check": datetime.now(timezone.utc).isoformat(),
            "last_health_status": "healthy" if status.healthy else "unhealthy",
            "last_health_detail": status.detail,
        },
    ))
    return await run_db(_decorate_server, server)


# ---------------------------------------------------------------------------
# Call-only settings (phone_* keys; prompts, languages, fillers, timeouts, …)
# ---------------------------------------------------------------------------

@router.get("/v1/admin/phone/settings")
async def get_phone_settings(user: UserContext | None = Depends(get_current_user)):
    """Phone (call-only) settings with the ``phone_`` prefix stripped."""
    require_admin(user)
    all_settings = await asyncio.to_thread(task_store.get_all_platform_settings)
    return {
        k.removeprefix(_PHONE_SETTING_PREFIX): v
        for k, v in all_settings.items()
        if k.startswith(_PHONE_SETTING_PREFIX)
    }


@router.get("/v1/admin/phone/settings/defaults")
async def get_phone_prompt_defaults(user: UserContext | None = Depends(get_current_user)):
    """The shipped call prompts: what the seed writes and the dashboard's
    Restore Default restores."""
    require_admin(user)
    return {"context_inbound": PHONE_CONTEXT, "context_outbound": PHONE_OUTBOUND}


@router.put("/v1/admin/phone/settings")
async def update_phone_settings(
    req: dict, user: UserContext | None = Depends(get_current_user),
):
    """Partial update of phone_* settings. Keys arrive prefix-stripped; an
    unknown key or a malformed value answers 400 naming the key, and nothing
    is written until every value passed (``services.phone.phone_settings``)."""
    u = require_admin(user)
    try:
        writes = phone_settings.check_phone_settings(req)
    except phone_settings.PhoneSettingError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    for key, value in writes.items():
        await asyncio.to_thread(
            task_store.set_platform_setting, f"{_PHONE_SETTING_PREFIX}{key}", value,
        )
    logger.info("Admin %s updated phone settings: %s", mask_email(u.email), list(writes))
    await notify_phone_config_changed()
    return {"status": "updated"}


# ---------------------------------------------------------------------------
# Caller data (external routes): retention settings, usage, Forget all
# ---------------------------------------------------------------------------

class ExternalDataSettings(BaseModel):
    enabled: bool | None = None
    days: int | None = None


@router.get("/v1/admin/phone/external-data")
async def get_external_data(user: UserContext | None = Depends(get_current_user)):
    """Caller-data retention settings + what callers left behind (trees,
    bytes, phone conversations, call-log rows) — the "Caller data" card."""
    require_admin(user)
    from services.infra import external_retention
    return await asyncio.to_thread(external_retention.compute_usage)


@router.put("/v1/admin/phone/external-data")
async def update_external_data(
    req: ExternalDataSettings, user: UserContext | None = Depends(get_current_user),
):
    """Set the caller-data window: ``enabled`` and/or ``days`` (1–3650)."""
    u = require_admin(user)
    from services.infra import external_retention
    if req.days is not None and not (
            external_retention.MIN_DAYS <= req.days <= external_retention.MAX_DAYS):
        raise HTTPException(
            status_code=400,
            detail=f"days must be between {external_retention.MIN_DAYS} and "
                   f"{external_retention.MAX_DAYS}",
        )
    if req.enabled is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting, "external_retention_enabled",
            "1" if req.enabled else "0",
        )
    if req.days is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting, "external_retention_days", str(req.days),
        )
    logger.info("Admin %s updated caller-data retention: %s", mask_email(u.email), req.model_dump(exclude_none=True))
    return await asyncio.to_thread(external_retention.compute_usage)


@router.post("/v1/admin/phone/external-data/forget")
async def forget_external_data(user: UserContext | None = Depends(get_current_user)):
    """Forget all caller data now: every caller tree, every phone conversation,
    every call-log row. Trees and conversations in use by a live call are
    skipped and reported. Nothing lands in the Recover bin."""
    u = require_admin(user)
    from services.infra import external_retention, retention
    async with retention._sweep_lock:
        live = retention._build_live_snapshot()
        result = await asyncio.to_thread(
            external_retention.forget_all,
            live.busy_external_homes, live.session_ids, live.pump_chat_ids,
        )
    logger.info("Admin %s forgot all caller data: %s", mask_email(u.email), result)
    return result
