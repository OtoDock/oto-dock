"""Session lifecycle callbacks: tool results, stop, subagents, file-written
fan-out, the permission response bridge and the location request bridge.

One of the pieces of the hook callback API assembled by ``api/hooks/hooks.py``
(its docstring holds the path-form contract). Routes register on this module's
``router``; the facade includes it.
"""

import asyncio
import contextlib
import logging
import uuid
from typing import Any

from fastapi import APIRouter, Header
from pydantic import BaseModel, Field

import config
from api.hooks import routing
from api.hooks.paths import PathText
from api.sessions.sessions import verify_api_key_async, verify_session_match_async
from core.session.session_state import (
    _dashboard_notify_queues,
    _push_to_chat,
    _sessions,
    get_permission_queue,
    get_session_security,
    get_subagent_registry,
    mark_subagent_done,
    push_pump_event,
    record_hook_activity,
    wait_for_location,
)
from services.infra import pinned_http
from storage import database as task_store
from ws import wire_events as wire

logger = logging.getLogger("otodock")
router = APIRouter()


class HookToolResultRequest(BaseModel):
    session_id: str
    tool_name: str
    # Exact correlation key from the PostToolUse hook input (empty on older
    # CLIs) — lets the pump attach results to the right block when several
    # same-name tools run in parallel, and Agent reports to their task_spawn.
    tool_use_id: str = ""
    summary: str
    result_content: str = ""
    # Whether the tool call failed: the card's mark. No cost is decided by it.
    is_error: bool = False
    # Interactive TUI mcp__ calls: feed the session allow-memory only, no
    # chat rendering (the terminal already rendered the result).
    memory_only: bool = False
    # The sub-agent that made the call (the hook's own ``agent_id``; empty
    # for the main agent and on older scripts). Its call is the turn's record
    # and a sign of life, never a card in the main chat.
    agent_id: str = ""
    # The paths the call's input named (file_path / path / notebook_path) —
    # the turn's record (session_events.post_tool). Empty on older scripts.
    tool_paths: list[str] = []
    # A shell tool's command text (capped by the script) — the record's
    # ``command``, from which a check reads a commit, a push, a build.
    # Empty on older scripts and for every other tool.
    tool_command: str = ""
    # The second request for a tool whose results the platform keeps (the
    # MCP's ``result_files``): the result's image blocks and resource blobs
    # (``services/mcp/result_files.blobs_of`` reads them), nothing else.
    files_only: bool = False
    result_blocks: list[dict] = []


@router.post("/v1/hooks/tool-result")
async def hook_tool_result(req: HookToolResultRequest, authorization: str | None = Header(None)):
    """Called by PostToolUse hook to push a tool result summary to the chat,
    and by Claude Code's PostToolUseFailure for a call that failed (the same
    body, ``is_error`` set): a failed call's card shows what the model read.

    For a tool an MCP's ``result_files`` names, the answer says so
    (``result_files: true``) and the script sends the result's pictures and
    blobs again with ``files_only``: they are saved and shown, and the
    answer's ``additional_context`` is the line the agent reads."""
    await verify_session_match_async(authorization, req.session_id)
    from services.mcp import result_files

    if req.files_only:
        kept = await result_files.keep(
            req.session_id, req.tool_name,
            result_files.blobs_of(req.result_blocks), req.result_content,
        )
        return {"status": "ok", "additional_context": kept.line if kept else ""}

    # (Removed: the interactive allow-memory inference. It seeded
    # remember_session_tool_allow for any mcp__ tool that RAN in an
    # interactive session, on the premise that execution proved the user
    # clicked Allow in a PLATFORM prompt. Post-flip the platform defers the
    # residual tier to the CLI, so a tool that ran may reflect a native
    # "allow once" — feeding OUR memory from it would hard-allow every later
    # call and suppress the CLI's own re-prompt. The CLI's own allow-memory
    # ("don't ask again") now owns interactive persistence.)
    if req.memory_only:
        # A terminal's transcript tailer records the call (one source per
        # placement).
        return {"status": "ok"}

    # The headless Claude placement's ONE post_tool source is this forwarder.
    from core.session import session_events
    session_events.post_tool(
        req.session_id, req.tool_name, tool_use_id=req.tool_use_id,
        tool_input={"_paths": list(req.tool_paths)} if req.tool_paths else None,
        is_error=req.is_error, source="forwarder", command=req.tool_command,
    )

    if req.agent_id:
        get_subagent_registry(req.session_id).note_alive(req.agent_id)
        if result_files.opted_in(req.tool_name) is not None:
            return {"status": "ok", "result_files": True}
        return {"status": "ok"}

    queue = get_permission_queue(routing.resolve_hook_route(req.session_id).queue_session_id)
    await queue.put({
        "event_type": wire.ITEM_TOOL_RESULT,
        "tool_name": req.tool_name,
        "tool_use_id": req.tool_use_id,
        "summary": req.summary,
        "result_content": req.result_content,
        "is_error": req.is_error,
    })
    if result_files.opted_in(req.tool_name) is not None:
        return {"status": "ok", "result_files": True}
    return {"status": "ok"}


class HookStopRequest(BaseModel):
    session_id: str
    transcript_path: str = ""
    hook_event_name: str = "Stop"
    # Both CLIs set this once a continue verdict was delivered this turn.
    stop_hook_active: bool = False
    # The agent's final message (capped by the script) — for a turn_end
    # handler that judges the answer, not only the files.
    last_assistant_message: str = ""
    # A Claude terminal's ``background_tasks`` as the script reduces it: the
    # kind labels of the work still in flight. None from Codex and from an
    # older script. Any type: a stray value must never refuse the Stop, a
    # terminal's one turn-end signal, and the route reads only a list.
    background_kinds: Any = None


# The kinds a Stop report keeps (a forged post's list is cut to these).
_KIND_MAX = 40
_KINDS_MAX = 16


@router.post("/v1/hooks/stop")
async def hook_stop(req: HookStopRequest, authorization: str | None = Header(None)):
    """Called by the Stop hook at turn end, on both engines.

    The platform's ``turn_end`` verdict: for a
    TERMINAL session (the CLI drives the turn) the hook is the one point that
    can hold the turn open, so the verdict is answered here as
    ``{"decision": "block", "reason": …}`` and the script prints it; for a
    proxy-driven session the hook is an observation and the layer's loop
    delivers the verdict.

    The hook reads no transcript. ``transcript_path`` is the session's own
    text (the path inside its sandbox), passed on to ``turn_end`` as text:
    the terminal's own tails find its transcript in its engine folder and
    fold each batch into the session, and a tail here would move the cursor
    past the turn's end without folding it.

    A Claude terminal's Stop also says which background work is still in
    flight (``background_kinds``): the idle reaper spares the terminal while
    it waits on that work (``interactive_session.note_background_report``).
    """
    await verify_session_match_async(authorization, req.session_id)
    record_hook_activity(req.session_id)

    from core.session import interactive_session, session_events
    sess = interactive_session.get(req.session_id)
    if sess is not None and isinstance(req.background_kinds, list):
        # Before the verdict's wait: the idle reaper reads it.
        interactive_session.note_background_report(req.session_id, [
            k[:_KIND_MAX] for k in req.background_kinds if isinstance(k, str)][:_KINDS_MAX])

    engine = getattr(sess, "transcript_kind", "") if sess is not None else ""
    verdict = await session_events.turn_end(
        req.session_id, source="hook", engine=engine or "",
        driven_by="cli" if sess is not None else "proxy",
        transcript_path=req.transcript_path,
        last_message=req.last_assistant_message,
        stop_hook_active=req.stop_hook_active,
    )
    out: dict = {"status": "ok", "interactive": sess is not None}
    if verdict.should_continue:
        out["decision"] = "block"
        # A check's reason reaches the model as the platform's text.
        from core.session.start_context import fence_turn
        out["reason"] = fence_turn(verdict.continue_reason)
    return out


class HookStartContextRequest(BaseModel):
    session_id: str
    # The engine's conversation: the Claude session, the Codex thread.
    conversation: str = Field("", max_length=128)
    source: str = Field("", max_length=32)
    part: int = Field(1, ge=1, le=64)
    parts: int = Field(1, ge=1, le=64)


@router.post("/v1/hooks/start-context")
async def hook_start_context(req: HookStartContextRequest,
                             authorization: str | None = Header(None)):
    """An engine's ``SessionStart`` hook asks for its part of the start's
    riding part (``core/session/start_context.py``): the parts are rendered
    once per start, a part counts as delivered when it is served, and
    ``text`` is "" for a part the start does not need. The token's session
    is the only one served, whatever conversation the body names. The part
    renders off the loop and writes nothing; the record is stored here, on
    the loop, and a store that fails never costs the hook its part."""
    await verify_session_match_async(authorization, req.session_id)
    from core.session import start_context
    text, changed = await asyncio.to_thread(
        start_context.hook_part, req.session_id, req.conversation, req.source, req.part, req.parts)
    if changed:
        try:
            start_context.store(req.session_id)
        except Exception:
            # The part was served: the hook must print it.
            logger.exception("start context: the record of %s was not stored", req.session_id[:8])
    return {"text": text}


class HookSubagentRequest(BaseModel):
    session_id: str
    agent_id: str
    agent_type: str = ""
    hook_event_name: str = "SubagentStop"


@router.post("/v1/hooks/subagent")
async def hook_subagent(req: HookSubagentRequest, authorization: str | None = Header(None)):
    """Called by the SubagentStop hook — the deterministic, idle-safe subagent
    completion signal (foreground AND background).

    Marks the agent done in the per-session SubagentRegistry (keyed by the CLI
    ``agent_id`` == ``task_id``), then forwards a per-agent ``bg_agent_done``
    (keyed by the spawning ``tool_use_id``) so the dashboard clears that one
    widget regardless of finish order. When the cohort is complete the
    _bg_agent_monitor (awaiting the registry's event) fires the nudge — this
    handler never blocks on delivery.
    """
    await verify_session_match_async(authorization, req.session_id)
    # SubagentStop counts as hook activity (settle's lost-Stop safety net).
    record_hook_activity(req.session_id)

    from core.session import session_events
    reg = get_subagent_registry(req.session_id)
    # session_events.subagent_stop marks the registry with buffer=True (a
    # Stop that raced ahead of its spawn is parked) and returns True only on
    # the transition to completed — dedups against the stdout
    # task_notification backup and, on Codex, the thread router.
    if not session_events.subagent_stop(req.session_id, req.agent_id, req.agent_type):
        return {"status": "ok", "duplicate": True}

    tool_use_id = reg.tuid_for(req.agent_id)
    # Meeting participants resolve to the meeting's parent chat; normal
    # sessions to their own chat row, with the pump-stamped registry binding
    # as the last resort.
    chat_id = await routing.resolve_hook_chat_id(req.session_id) or reg.chat_id or ""

    # Live state — clear this agent's widget by id (reconnect accuracy).
    if chat_id and tool_use_id:
        mark_subagent_done(chat_id, tool_use_id)

    # Per-agent WS completion: the chat's pump while a turn streams (fg
    # agents), else every socket viewing the chat (a bg agent ending between
    # turns; a page reloaded since never registered this session). The
    # session's own socket is the fallback when no chat resolves.
    event = {"type": wire.BG_AGENT_DONE, "tool_use_id": tool_use_id}
    if chat_id:
        _push_to_chat(chat_id, event)
    else:
        nq = _dashboard_notify_queues.get(req.session_id)
        if nq:
            with contextlib.suppress(Exception):
                nq.put_nowait(event)
    return {"status": "ok"}


class HookFileWrittenRequest(BaseModel):
    session_id: str
    path: PathText


@router.post("/v1/hooks/file-written")
async def hook_file_written(
    req: HookFileWrittenRequest,
    authorization: str | None = Header(None),
):
    """Called by Docker MCPs (file-tools) after they write a file.

    For remote sessions, this flushes the newly-written platform-cache file
    back to the satellite so subsequent reads (from the agent CLI on the
    satellite, or from display-mcp running there, or from another Docker
    MCP) see the updated content.

    On both kinds of session an agent-tree file of the session's agent then
    gets a ``file_updated(source="disk")`` unless it still holds the bytes
    its newest push's document knows (``_note_written``): every open
    view of it (another device's pane, a teammate's, a workspace preview)
    reloads when clean or offers Reload over unsaved edits.

    Returns {"ok": bool} indicating whether the push to satellite succeeded.
    Docker MCPs should log but not fail on a False result — the write has
    already happened on the platform side.
    """
    await verify_session_match_async(authorization, req.session_id, accept_callback=True)
    from core.remote import remote_file_flow
    if not remote_file_flow.is_remote_session(req.session_id):
        ctx = get_session_security(req.session_id)
        slug = getattr(ctx, "agent", "") if ctx is not None else ""
        rel = req.path.lstrip("/")
        if slug and rel.startswith(f"{slug}/"):
            rel = rel[len(slug) + 1:]
            hand = await asyncio.to_thread(_session_may_write, ctx, slug, rel)
            await after_written(slug, rel, hand=hand)
        return {"ok": True, "local": True}
    # Satellite-host cache paths push back to the original
    # absolute path via the pull's record instead of the agent-tree
    # flush. file-tools posts the agents-relative form; the proxy
    # normalizes back to absolute under AGENTS_DIR before checking.
    abs_form = req.path
    if not abs_form.startswith("/"):
        # Below the agents root or nothing: a form that leaves it names no
        # cache file (the agent-tree path below refuses it too).
        from services.infra.path_confinement import join_under
        try:
            abs_form = str(join_under(config.AGENTS_DIR, abs_form))
        except ValueError:
            abs_form = ""
    if abs_form and remote_file_flow.is_host_cache_path(abs_form):
        refused: dict = {}
        ok = await remote_file_flow.push_back_host_path(
            req.session_id, abs_form, refused_out=refused,
        )
        if refused.get("changed"):
            return {"ok": False, "kind": "satellite_host", "error": remote_file_flow.HOST_SAVE_REFUSED}
        return {"ok": bool(ok), "kind": "satellite_host"}
    rel = req.path.lstrip("/")
    # file-tools posts the SLUG-PREFIXED agents-relative form
    # ("<agent>/users/.../f.png" — the same form the resolve-path hook hands
    # back for reads), but push_back's canonical gate requires the slug-LESS
    # agent-tree rel. Fold the session's OWN slug off (never a blind strip —
    # a foreign slug stays as-is and fails the canonical gate downstream).
    from core.remote.file_sync import is_canonical_rel_path
    if not is_canonical_rel_path(rel):
        ctx = get_session_security(req.session_id)
        slug = getattr(ctx, "agent", "") if ctx is not None else ""
        prefix = f"{slug}/"
        if slug and rel.startswith(prefix) and is_canonical_rel_path(rel[len(prefix):]):
            rel = rel[len(prefix):]
    # The push hands the platform's bytes to the session's machine, so the
    # path must be one the session could have written there itself (the
    # write rule, judged where the path resolves; the push then opens the
    # path as written with no link followed, so a link swapped in since
    # refuses it), and engine machinery and credentials never travel this
    # way: the token alone would otherwise fetch another user's files to a
    # paired machine.
    ctx = get_session_security(req.session_id)
    slug = getattr(ctx, "agent", "") if ctx is not None else ""
    if not await asyncio.to_thread(_session_may_write, ctx, slug, rel):
        # Routine, not an attack: file-tools posts this for every preview,
        # of a read-only file too. Nothing is pushed.
        logger.info("file-written: %r not pushed, session %s may not write it",
                    req.path, req.session_id[:8])
        return {"ok": False, "detail": "this session may not write that file"}
    return {"ok": await after_written(slug, rel, session_id=req.session_id)}


async def after_written(agent_slug: str, rel: str, *, session_id: str = "", hand: bool = True) -> bool:
    """What follows a file written into an agent's tree, once its writer
    judged the write: the next document generation noted, the file handed to
    the session's paired computer (a remote session) or to the machines of
    the agent that may hold it (``hand``), and every open view told. The
    ``file-written`` hook and a Docker tool's saved file
    (``services/mcp/result_files.land``) take this one road. True when a
    remote session's push was acked, or none was asked."""
    from core.remote import remote_file_flow
    if session_id and remote_file_flow.is_remote_session(session_id):
        # The platform copy is final before the push: the next document
        # generation is noted now, the change announced once the push
        # answered (whatever it answered: the platform copy changed).
        changed = True
        if agent_slug:
            try:
                changed = await _note_written(agent_slug, rel)
            except ImportError:
                logger.warning("file-written: noting the write of %s failed", rel, exc_info=True)
        ok = await remote_file_flow.push_back(session_id, rel)
        if agent_slug:
            await _announce_written(agent_slug, rel, changed)
        return bool(ok)
    changed = await _note_written(agent_slug, rel)
    await _announce_written(agent_slug, rel, changed)
    if changed and hand:
        await _hand_to_machines(agent_slug, rel)
    return True


def _hand_saves_their_road() -> None:
    """A Docker tool's saved file takes this module's road (a service may not
    import the API layer, so the road is handed down)."""
    from services.mcp import result_files
    result_files.on_written(after_written)


_hand_saves_their_road()


def _session_may_write(ctx, agent_slug: str, rel: str) -> bool:
    """Whether ``rel`` of the session's own agent is a path the session could
    have written itself, judged where the path resolves. What a machine then
    receives never goes further than the session's own rights, so the token
    alone cannot fetch another user's file to a machine. Engine machinery and
    credentials never travel this way."""
    from auth.path_policy import check_host_path_access
    from core.remote.file_sync import is_canonical_rel_path, is_engine_machinery_path
    try:
        agent_dir = config.get_agent_dir(agent_slug) if agent_slug else None
    except ValueError:
        return False
    return (ctx is not None and agent_dir is not None and is_canonical_rel_path(rel)
            and not is_engine_machinery_path(rel)
            and check_host_path_access((agent_dir / rel).resolve(), ctx, writing=True).allowed)


async def _hand_to_machines(agent_slug: str, rel: str) -> None:
    """A local chat's file-tools write, handed to the machines of the agent
    that may hold it, as a tool's ``Write`` is. The fan-out judges each machine
    and opens the path as written with no link followed."""
    from services.remote import workspace_fanout
    shared_only = await workspace_fanout.shared_only_of(agent_slug, rel)
    if workspace_fanout.has_fanout_candidates(agent_slug, rel, include_idle=True,
                                              shared_only=shared_only):
        await workspace_fanout.fan_out_write(agent_slug, rel, config.get_agent_dir(agent_slug) / rel,
                                             include_idle=True)


async def _note_written(agent_slug: str, rel: str) -> bool:
    """Whether a file-tools write changed an agent tree file (a canonical
    agent-tree path only): not when the file still holds the bytes its
    newest push's document knows (a ``preview_document`` of an untouched
    file changed nothing: a view with unsaved edits must not be told
    otherwise). For a file with a noted document generation that changed,
    the next generation is noted here, before the change is announced: a
    load that mints on the ``file_updated`` opens the new document, and the
    push that follows reuses it (it would open the previous push's
    document, then load once more on the push)."""
    from core.remote.file_sync import is_canonical_rel_path
    if not is_canonical_rel_path(rel):
        return False
    try:
        agent_dir = config.get_agent_dir(agent_slug)
    except ValueError:
        return False
    from api.hooks import preview
    from api.media.wopi import encode_file_id
    agents_rel = f"{agent_slug}/{rel}"
    file_id = encode_file_id(agents_rel)
    if preview.pushed_generation(file_id):
        digest = await asyncio.to_thread(preview.file_digest, agent_dir / rel)
        if preview.unchanged_since_push(file_id, agents_rel, digest):
            return False
        preview.note_next_generation(file_id, digest)
    return True


async def _announce_written(agent_slug: str, rel: str, changed: bool) -> None:
    """``file_updated(source="disk")`` for a file-tools write that changed
    an agent tree file (``_note_written``)."""
    if not changed:
        return
    from services.notifications import notification_manager
    await notification_manager.broadcast_file_updated(agent_slug, rel, source="disk")


# --- Location bridge (MCP -> proxy -> WS -> dashboard -> WS -> proxy -> MCP) ---


GOOGLE_MAPS_MCP = "google-maps"
GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"


def _maps_geocode_key(agent: str) -> str:
    """The key the agent's Google Maps MCP runs with: the ``GOOGLE_MAPS_API_KEY``
    field of the env-delivered instance the agent takes (assigned to it or to
    all; ``mcp_registry.env_instance_values``), and only while that MCP is on
    the agent (visible, enabled by its manager and on the platform). "" for
    none. Blocking (store reads)."""
    from services.mcp import mcp_registry
    manifest = next((m for m in mcp_registry.get_agent_mcps_all_placements(agent)
                     if m.name == GOOGLE_MAPS_MCP), None)
    if manifest is None:
        return ""
    return mcp_registry.env_instance_values(manifest, agent).get("GOOGLE_MAPS_API_KEY", "")


async def _address_hint(agent: str, lat, lng) -> str:
    """A street address for a position from the Geocoding API, with the
    agent's Maps key; "" without a key or on any failure (the hint is
    optional). The key needs the Geocoding API enabled in its Google Cloud
    project: Google answers ``REQUEST_DENIED`` otherwise."""
    if not agent or lng is None:
        return ""
    from storage.pg import run_db
    try:
        api_key = await run_db(_maps_geocode_key, agent)
        if not api_key:
            return ""
        # Google's public host: the dial is checked.
        async with pinned_http.checked_client(
                GEOCODE_URL, pinned_http.public_only, timeout=5) as gc:
            resp = await gc.get(GEOCODE_URL, params={"latlng": f"{lat},{lng}", "key": api_key})
        if resp.status_code != 200:
            logger.info("Location address hint: Geocoding answered HTTP %s", resp.status_code)
            return ""
        data = resp.json()
        results = data.get("results") or []
        if not results:
            if data.get("status") == "REQUEST_DENIED":
                logger.info("Location address hint: Geocoding refused the agent's Maps key "
                            "(REQUEST_DENIED: enable the Geocoding API in its Google Cloud project)")
            return ""
        return str(results[0].get("formatted_address") or "")
    except Exception as exc:  # noqa: BLE001  # the address hint is optional, the location answers without it
        logger.debug("Reverse geocode for location address hint failed: %s", exc)
        return ""


@router.post("/v1/location/request")
async def request_user_location(
    authorization: str | None = Header(None),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Called by location-mcp to request the user's GPS location via the dashboard.

    Routes to the CALLER'S OWN session (resolved from its session token's
    ``sid``) so a location_request can never be pushed to — or GPS harvested
    from — a DIFFERENT user's dashboard. Only a trusted master-key caller (no
    session sid) falls back to the explicit X-Agent-Name lookup. Then pushes a
    location_request event to that session's WS and blocks for the response.
    """
    await verify_api_key_async(authorization)

    # Resolve the caller's OWN session id from its session token. Empty for a
    # master-key caller (trusted s2s — may use the agent-name fallback below).
    from auth.session_token import validate_session_token
    _token = authorization.split(" ", 1)[1] if authorization and " " in authorization else ""
    claims = validate_session_token(_token) or {}
    caller_sid = claims.get("sid", "")

    if caller_sid:
        latest_sid = caller_sid
    else:
        if not x_agent_name:
            return {"error": "X-Agent-Name header required"}
        # Master-key fallback: most-recently-active non-task session for the agent.
        agent_sessions = [
            (sid, meta) for sid, meta in _sessions.items()
            if meta.get("agent") == x_agent_name and not meta.get("is_task")
        ]
        if not agent_sessions:
            return {"error": "No active dashboard session -- user may not be online"}
        dashboard_sessions = [
            (sid, meta) for sid, meta in agent_sessions if sid in _dashboard_notify_queues
        ]
        pool = dashboard_sessions if dashboard_sessions else agent_sessions
        latest_sid, _ = max(pool, key=lambda x: x[1].get("last_active", ""))

    if latest_sid not in _dashboard_notify_queues:
        return {"error": "No active dashboard session -- user may not be online"}

    # Find chat_id for this session
    chat = await asyncio.to_thread(task_store.get_chat_by_session, latest_sid)
    chat_id = chat["id"] if chat else None

    # Generate request ID and push to dashboard
    request_id = str(uuid.uuid4())
    location_event = {"type": wire.LOCATION_REQUEST, "request_id": request_id}

    # Try pump first (works during streaming), fallback to notify queue
    pushed = push_pump_event(chat_id, location_event) if chat_id else False
    if not pushed:
        notify_queue = _dashboard_notify_queues.get(latest_sid)
        if notify_queue:
            await notify_queue.put({"type": wire.LOCATION_REQUEST, "data": location_event})
        else:
            return {"error": "No active dashboard session -- user may not be online"}

    logger.info("Location request: session=%s, request_id=%s", latest_sid[:8], request_id)

    # Block waiting for dashboard response
    result = await wait_for_location(request_id, timeout=30.0, session_id=latest_sid)

    # Optional: reverse geocode for an address hint, with the Maps key of the
    # calling session's agent (the token's agent is signed with its sid).
    if result.get("lat") is not None and not result.get("error"):
        agent = (claims.get("agent") if caller_sid else x_agent_name) or ""
        hint = await _address_hint(agent, result["lat"], result.get("lng"))
        if hint:
            result["address_hint"] = hint

    return result
