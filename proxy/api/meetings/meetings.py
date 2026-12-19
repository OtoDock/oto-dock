"""Meeting rooms REST API endpoints.

Who may read a meeting: the master key, a platform admin, a user-scope
meeting's creator, and, for an agent-scope meeting (what its agents do on
their own behalf), a caller who sees that work on EVERY participant agent
(the editor tier, ``UserContext.sees_agent_automations``; a no-user session's
own agent and its delegation targets). One participant never opens a
meeting with others: the record names the host chat and the transcript
carries every agent's turns, thinking and tool inputs. Who may act on one:
its creator, an admin, the master key, or a session acting for one of its
agents (the session token's own agent, never a header a cookie caller
sends). A caller who may neither read nor act gets 404, so ids never leak.
"""

import json
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel

from auth import roles
from auth.providers import (
    UserContext,
    automation_agents,
    get_current_user,
    require_auth,
    require_user,
    work_cap,
)
from core import drain, work_gate
from core.background import spawn
from core.session.visibility import (
    SCOPE_AGENT,
    SCOPE_USER,
    holds_place,
    nouser_read_targets,
)
from storage import database as task_store
from storage.agents import agent_store
from storage.chat import meeting_status
from storage.pg import run_db

# No route here takes an anonymous caller (auth.providers.require_user).
router = APIRouter(dependencies=[Depends(require_user)])

# The routes' own answer words beside the meeting statuses they echo:
# ``starting`` (the orchestrator was kicked) and ``left`` (a participant
# left) are results, never a row's status.
ANSWER_STARTING = "starting"

# What a person reads when they may not start a meeting.
START_PERSONAL = "Only the person who made this meeting or its moderator can start it."
START_AGENTS = "Only the person who made this meeting, its moderator or an admin can start it."
START_BELOW_EDITOR = ("This meeting runs as its agents. The person who made it starts it with the editor role or "
                      "above on each of them. Ask an admin for that role.")


def _participants(meeting: dict) -> list[str]:
    try:
        return list(json.loads(meeting.get("participants") or "[]"))
    except (json.JSONDecodeError, TypeError):
        return []


def _readable_agents(u: UserContext) -> set[str] | None:
    """The agents whose meetings the caller may read (None: unfiltered).
    Synchronous: the no-user branch reads the delegation roster."""
    if u.is_service or u.is_admin:
        return None
    if u.is_external:
        return set()
    if u.is_no_user_session:
        return ({u.agent} if u.agent else set()) | nouser_read_targets(u)
    reach = set(automation_agents(u) or ())
    if u.agent and u.sees_agent_automations(u.agent):
        reach.add(u.agent)
    return reach


def _can_read(meeting: dict, u: UserContext, readable: set[str] | None) -> bool:
    if readable is None:
        return True
    if (meeting.get("scope") or SCOPE_USER) == SCOPE_USER:
        # Its creator, while they hold a place on the agent that hosts it.
        return (u.acting_sub is not None and meeting.get("created_by") == u.acting_sub
                and holds_place(u, meeting.get("moderator") or ""))
    participants = _participants(meeting)
    return bool(participants) and set(participants) <= readable


def _is_creator(meeting: dict, u: UserContext) -> bool:
    return u.acting_sub is not None and meeting.get("created_by") == u.acting_sub


def _acting_agent(u: UserContext, x_agent_name: str | None) -> str:
    """The agent a caller acts for: a session token's own agent (the
    header is not read: a session names another agent no more than it
    names another person), the header's for the master key, none for a
    cookie."""
    if u.is_service:
        return x_agent_name or ""
    if u.is_session:
        return u.agent or ""
    return ""


async def _meeting_for(meeting_id: str, u: UserContext,
                       x_agent_name: str | None = None) -> tuple[dict, str, bool]:
    """The row, the agent the caller acts for, and whether the caller may
    read it. 404 when the caller may neither read it nor act in it."""
    meeting = await run_db(task_store.get_meeting, meeting_id)
    if not meeting:
        raise HTTPException(404, "Meeting not found")
    readable = await run_db(_readable_agents, u)
    can_read = _can_read(meeting, u, readable)
    acting = _acting_agent(u, x_agent_name)
    can_act = (u.is_service or u.is_admin or _is_creator(meeting, u)
               or (bool(acting) and acting in _participants(meeting)))
    if not (can_read or can_act):
        raise HTTPException(404, "Meeting not found")
    return meeting, acting, can_read


# ---------------------------------------------------------------------------
# List meetings
# ---------------------------------------------------------------------------

@router.get("/v1/meetings")
async def list_meetings_endpoint(
    agent: str | None = Query(None),
    status: str | None = Query(None),
    created_by: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: UserContext | None = Depends(get_current_user),
):
    """List the meetings the caller may read (the module docstring); the
    page and its total come from one predicate."""
    u = require_auth(user)

    # Only admin / master key can use the created_by filter
    if created_by and not u.is_service and not u.is_admin:
        created_by = None

    # Scope filtering (same logic as _scope_filter_sub in task_access.py). A
    # no-user session has no creator identity: "" matches no user-scope row.
    scope_sub: str | None = None
    if not u.is_service and not (u.is_admin and not agent):
        scope_sub = u.acting_sub if u.acting_sub is not None else ""
    readable = await run_db(_readable_agents, u)
    readable_list = sorted(readable) if readable is not None else None

    meetings = await run_db(
        task_store.list_meetings, limit, offset, agent, status,
        scope_user_sub=scope_sub, created_by=created_by, readable_agents=readable_list,
    )
    total = await run_db(
        task_store.get_meeting_count, agent, status,
        scope_user_sub=scope_sub, created_by=created_by, readable_agents=readable_list,
    )
    return {"meetings": meetings, "total": total, "limit": limit, "offset": offset}


# ---------------------------------------------------------------------------
# Create meeting
# ---------------------------------------------------------------------------

class CreateMeetingRequest(BaseModel):
    topic: str
    agents: list[str]
    max_turns: int = 30
    strategy: str = "round_robin"
    parent_chat_id: str | None = None
    parent_run_id: str | None = None
    scope: str = "user"


def _check_participants(u: UserContext, req: CreateMeetingRequest) -> None:
    """Validate that every participant exists and the caller may convene
    it. Synchronous: call it on the DB executor (the agent rows, the
    Shared-only reads and a no-user session's delegation roster).

    A participant runs AGENT scope (writing the shared ``/workspace/`` with
    manager capability) when the meeting itself is agent-scoped OR the agent
    is Shared-only (which is always agent-scope). Agent-scope participation
    requires editor+ on that agent, mirroring ``_enforce_task_scope`` in
    api/tasks/task_access.py: a real-human viewer must NOT be able to convene a
    meeting that performs agent-scope writes they couldn't do via a task.
    User-scope participants run as the caller's OWN per-agent role
    (self-limiting), so read access suffices. A no-user session (agent-scope
    task/trigger, phone) has no roles to derive access from: its participant
    reach is its agent's DELEGATION ROSTER and itself (autonomy needs
    explicit wiring; the roster is that wiring), the source agent read from
    the session JWT, never the X-Agent-Name header."""
    from core.session.visibility import is_shared_only
    nouser_allowed: set[str] | None = None
    if u.is_no_user_session:
        source = u.agent or ""
        nouser_allowed = {source} | set(
            agent_store.get_delegation_targets(source) if source else [])
    for slug in req.agents:
        agent = agent_store.get_agent(slug)
        if not agent:
            raise HTTPException(400, f"Agent '{slug}' not found")
        if nouser_allowed is not None:
            if slug not in nouser_allowed:
                raise HTTPException(
                    403,
                    f"This session has no user identity; it can only meet its "
                    f"own agent's delegation targets: '{slug}' is not wired.",
                )
            continue
        if u.is_service:
            continue
        shared_only = is_shared_only(slug)
        runs_agent_scope = req.scope == "agent" or shared_only
        if runs_agent_scope and u.acting_sub is not None:
            if not u.can_edit_agent(slug):
                if shared_only:
                    # The sentence the participant's session would be refused with.
                    from core.sandbox.session_config_dir import (
                        AgentStateRefused,
                        refuse_agent_state_below_editor,
                    )
                    try:
                        refuse_agent_state_below_editor(SCOPE_AGENT, u.acting_role(slug))
                    except AgentStateRefused as e:
                        raise HTTPException(403, f"'{slug}': {e}") from None
                raise HTTPException(
                    403,
                    f"Agent-scoped participation in '{slug}' requires editor, "
                    f"manager, or admin role for this agent",
                )
        elif not u.can_access_agent(slug):
            raise HTTPException(403, f"No access to agent '{slug}'")


def _moderator_scopes(moderator: str) -> tuple[str, ...]:
    """The meeting scopes the moderator agent's visibility mode offers.
    Synchronous: call it on the DB executor."""
    from core.session.visibility import available_scopes_for
    row = agent_store.get_agent(moderator) or {}
    return available_scopes_for(
        bool(row.get("collaborative", True)), row.get("default_scope") or "user",
    )


def _scope_refusal(offered: tuple[str, ...]) -> str:
    """What a caller reads when the moderator's mode offers other scopes."""
    kinds = {SCOPE_USER: "a personal meeting", SCOPE_AGENT: "a meeting of its own"}
    return (f"This agent can hold {' or '.join(kinds[s] for s in offered)}. "
            f"Set the scope to {' or '.join(offered)}.")


def _host(u: UserContext, chat_id: str) -> str | None:
    """The session a meeting hosted in ``chat_id`` inherits its permission
    mode from, read off the chat's row once the caller may host there: the
    meeting's pump takes over the chat, its turns are the chat's rows, and
    that session's viewers answer its prompts. A session hosts only in its
    own chat; a person needs to open and drive the chat (the drive gate of
    ``duplex_service.chat_access_denied_reason``); the master key names
    any chat. With no host chat, a session keeps its own session and
    anyone else none. Synchronous: call it on the DB executor."""
    if not chat_id:
        return u.session_id or None
    chat = task_store.get_chat(chat_id)
    if not chat:
        raise HTTPException(404, "Chat not found")
    if u.is_session:
        if not u.session_id or (chat.get("session_id") or "") != u.session_id:
            raise HTTPException(403, "A session can host a meeting only in its own chat")
    elif not u.is_service:
        from services.media.duplex_service import chat_access_denied_reason
        refusal = chat_access_denied_reason(chat_id, u)
        if refusal is not None:
            raise HTTPException(403, refusal)
    return chat.get("session_id") or None


# The admin's per-creator participant limit when it is empty, negative or
# not a number. 0 allows no meeting, as the delegation MCP's limit allows no
# worker: the limit is a number, ``mcp_state`` is what turns the MCP off.
DEFAULT_MAX_MEETING_PARTICIPANTS = 4


def _meeting_cap(u: UserContext, agents: list[str]) -> str:
    """The role a meeting a capped session convenes keeps: the lowest the
    session acts at on any of its agents (``work_cap``), "" for none."""
    caps = [c for c in (work_cap(u, a) for a in agents if a) if c]
    return min(caps, key=roles.rank) if caps else ""


def _max_meeting_participants(raw) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_MAX_MEETING_PARTICIPANTS
    return value if value >= 0 else DEFAULT_MAX_MEETING_PARTICIPANTS


def _refuse_while_updating(agent: str = "") -> None:
    """No meeting starts while the platform refuses new work (a full disk,
    ``core.work_gate``) or holds it for an update (``core.drain``): its turns
    would be cut by the stop."""
    if refused := work_gate.refusal(agent):
        raise HTTPException(503, refused)
    if drain.holding():
        raise HTTPException(
            503, drain.refusal("OtoDock is updating. Start the meeting again in a few minutes."),
            headers={"Retry-After": "60"})


@router.post("/v1/meetings")
async def create_meeting(
    req: CreateMeetingRequest,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Create a meeting record."""
    u = require_auth(user)
    _refuse_while_updating(x_agent_name or "")

    # Validate at least 2 agents
    if len(req.agents) < 2:
        raise HTTPException(400, "Meetings require at least 2 agents")

    await run_db(_check_participants, u, req)

    parent_chat_id = req.parent_chat_id or ""
    parent_session_id = await run_db(_host, u, parent_chat_id)

    # Check no active meeting on parent chat
    if parent_chat_id:
        existing = await run_db(
            task_store.get_active_meeting_for_chat, parent_chat_id,
        )
        if existing:
            raise HTTPException(409, "An active meeting already exists on this chat")

    # The moderator: a session's own agent (its header is not read), the
    # master key's header, a person's pick; the first participant otherwise.
    # Always a participant: the round loop queues the moderator first.
    if u.is_session or u.is_service:
        moderator = _acting_agent(u, x_agent_name) or req.agents[0]
    else:
        moderator = x_agent_name or req.agents[0]
    if moderator not in req.agents:
        raise HTTPException(400, f"The moderator '{moderator}' must be one of the participants")

    # Visibility-modes: reject a scope the moderator agent's mode doesn't offer
    # (Personal-only → no "agent"; Shared-only → no "user"), any other word
    # included. Defense-in-depth: the meetings-mcp already resolves scope from
    # the (clamped) default.
    _avail = await run_db(_moderator_scopes, moderator)
    if req.scope not in _avail:
        raise HTTPException(400, _scope_refusal(_avail))

    # Resolve created_by token-authoritatively (mirrors the task-create path).
    # Identity comes from the session token, NEVER a client-supplied created_by:
    # a no-user (phone/agent) session has no identity and cannot create
    # user-scoped meetings; the master key can't either; a real user is always
    # attributed to self; an agent-scope meeting from a service session is
    # attributed to the agent.
    acting = u.acting_sub
    if req.scope == "user":
        if acting is None:
            if u.is_no_user_session:
                raise HTTPException(
                    403,
                    "This session has no user identity and cannot create "
                    "user-scoped meetings.",
                )
            raise HTTPException(
                400,
                "User-scoped meetings cannot be created with the master API key; "
                "they must be created from a user session.",
            )
        created_by = acting
    else:
        created_by = acting if acting is not None else (_acting_agent(u, x_agent_name) or "api")

    # Platform kill-switch + per-creator participant cap. The CREATE endpoint
    # is where these actually bite: meetings-mcp reaches sessions via the
    # extra_mcps force-inject, which bypasses mcp_state at config build. A
    # MISSING state row means enabled (unscanned fresh install) — only an
    # explicit admin disable blocks.
    from storage.mcp import mcp_store
    state = await run_db(mcp_store.get_mcp_state, "meetings-mcp")
    if state is not None and not state.get("enabled"):
        raise HTTPException(
            403, "Meetings are disabled on this platform (meetings-mcp is turned off).")
    cap = _max_meeting_participants((await run_db(
        mcp_store.get_mcp_config_values, "meetings-mcp")).get("MAX_PARALLEL_SPAWNS"))
    if cap == 0:
        raise HTTPException(
            403,
            "Meetings are limited to 0 participants on this platform "
            "(MAX_PARALLEL_SPAWNS for meetings-mcp).",
        )
    active = await run_db(
        task_store.count_active_meeting_participants, created_by)
    if active + len(req.agents) > cap:
        raise HTTPException(
            403,
            f"Meeting limit reached: {active} participant(s) already active "
            f"in your meetings (max {cap} total). End a meeting first, or ask "
            f"an admin to raise MAX_PARALLEL_SPAWNS for meetings-mcp.",
        )

    meeting_id = f"mtg-{uuid.uuid4().hex[:12]}"
    participants_json = json.dumps(req.agents)

    meeting = await run_db(
        task_store.create_meeting,
        meeting_id, req.topic, participants_json, moderator,
        req.strategy, req.max_turns,
        parent_chat_id, parent_session_id,
        req.parent_run_id, req.scope, created_by,
        _meeting_cap(u, [*req.agents, moderator]),
    )
    return {"meeting_id": meeting_id, "status": meeting_status.PENDING, "meeting": meeting}


def _start_refusal(meeting: dict, u: UserContext, *, own_session: bool) -> str:
    """Why the caller may not start the meeting, "" when they may. The
    creator and the moderator's own session (the hosting chat's session while
    it acts for the convener, never another session of the moderator's agent)
    may, and the master key. A person's own meeting runs on their accounts,
    so nobody else starts it. Any other runs as its agents: an admin may too,
    and a person needs the editor tier on every participant, by their role
    now, as on the create (``_check_participants``). The build asks the
    convener's role again, whoever started it."""
    if u.is_service:
        return ""
    convened = own_session or _is_creator(meeting, u)
    if (meeting.get("scope") or SCOPE_USER) == SCOPE_USER:
        return "" if convened else START_PERSONAL
    if u.is_admin:
        return ""
    if not convened:
        return START_AGENTS
    participants = _participants(meeting)
    if u.acting_sub is None or (participants and all(u.can_edit_agent(a) for a in participants)):
        return ""
    return START_BELOW_EDITOR


@router.post("/v1/meetings/{meeting_id}/start")
async def start_meeting_endpoint(
    meeting_id: str,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Trigger the meeting orchestrator (``_start_refusal``)."""
    from services.meetings import meeting_orchestrator
    u = require_auth(user)
    meeting, acting, _ = await _meeting_for(meeting_id, u, x_agent_name)
    own_session = bool(acting) and await meeting_orchestrator.own_session(
        meeting, u.session_id or "", person=u.acting_sub, agent=meeting["moderator"])
    if said := _start_refusal(meeting, u, own_session=own_session):
        raise HTTPException(403, said)
    if meeting["status"] != meeting_status.PENDING:
        raise HTTPException(400, f"Meeting status is '{meeting['status']}', expected 'pending'")
    _refuse_while_updating(meeting.get("moderator") or "")
    # A meeting runs once: started on a capped session's word, it runs at most
    # at that session's role, as one run of a task does.
    await run_db(task_store.lower_meeting_role_cap, meeting_id,
                 _meeting_cap(u, [*_participants(meeting), meeting.get("moderator") or ""]))

    spawn(meeting_orchestrator.start_meeting(meeting_id), name="start_meeting", owner="meetings")
    return {"status": ANSWER_STARTING, "meeting_id": meeting_id}


@router.get("/v1/meetings/{meeting_id}")
async def get_meeting_endpoint(
    meeting_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Get meeting status and details, for a reader of every participant."""
    u = require_auth(user)
    meeting, _, can_read = await _meeting_for(meeting_id, u)
    if not can_read:
        raise HTTPException(404, "Meeting not found")
    return meeting


@router.post("/v1/meetings/{meeting_id}/end")
async def end_meeting_endpoint(
    meeting_id: str,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """End a meeting: the moderator's own session in it (its meeting session,
    or the hosting chat's session while it acts for the convener), the
    creator, an admin or the master key. Another session of the moderator's
    agent is none of them, and a header alone grants nothing to a cookie."""
    from services.meetings import meeting_orchestrator
    u = require_auth(user)
    meeting, acting, _ = await _meeting_for(meeting_id, u, x_agent_name)
    if meeting["status"] not in meeting_status.REQUEST_ENDABLE:
        raise HTTPException(400, "Meeting not active")
    moderator = bool(acting) and acting == meeting["moderator"] and await meeting_orchestrator.own_session(
        meeting, u.session_id or "", person=u.acting_sub, agent=acting, moderator=True)
    if not (moderator or u.is_service or u.is_admin or _is_creator(meeting, u)):
        raise HTTPException(
            403, "Only the moderator, the creator, or an admin can end the meeting",
        )

    result = await meeting_orchestrator.end_meeting(meeting_id, acting if moderator else None)
    if "error" in result:
        raise HTTPException(400, result["error"])
    return result


class LeaveMeetingRequest(BaseModel):
    reason: str = ""


_NO_LEAVE_REASON = LeaveMeetingRequest()


async def _participant_named(meeting: dict, u: UserContext, acting: str,
                             x_agent_name: str | None) -> str:
    """The participant a leave or a pause request is about: a session's own
    agent; for the creator, an admin or the master key, the header's agent.
    403 for anyone else, 400 without a name or for a stranger to the meeting."""
    from services.meetings import meeting_orchestrator
    if acting:
        # A participant's own meeting session, never another session of its agent.
        if not await meeting_orchestrator.own_session(meeting, u.session_id or "", person=u.acting_sub,
                                                      agent=acting):
            raise HTTPException(403, "Only a participant's own session, the creator or an admin may")
        agent = acting
    elif u.is_service or u.is_admin or _is_creator(meeting, u):
        agent = x_agent_name or ""
    else:
        raise HTTPException(403, "Only a participant's own session, the creator or an admin may")
    if not agent:
        raise HTTPException(400, "X-Agent-Name header required")
    active = json.loads(meeting["active_participants"])
    if agent not in active:
        raise HTTPException(400, f"Agent '{agent}' not in meeting")
    return agent


@router.post("/v1/meetings/{meeting_id}/leave")
async def leave_meeting_endpoint(
    meeting_id: str,
    req: LeaveMeetingRequest = _NO_LEAVE_REASON,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Leave a meeting: a participant's own session pulls its agent out."""
    u = require_auth(user)
    meeting, acting, _ = await _meeting_for(meeting_id, u, x_agent_name)
    if meeting["status"] not in meeting_status.REQUEST_LEAVABLE:
        raise HTTPException(400, "Meeting not active")
    agent = await _participant_named(meeting, u, acting, x_agent_name)

    from services.meetings import meeting_orchestrator
    result = await meeting_orchestrator.leave_meeting(meeting_id, agent, req.reason)
    if "error" in result:
        raise HTTPException(400, result["error"])
    return result


@router.post("/v1/meetings/{meeting_id}/propose-conclude")
async def propose_conclude_endpoint(
    meeting_id: str,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Propose concluding the meeting (a participant's own session): pauses
    and lets the moderator decide."""
    u = require_auth(user)
    meeting, acting, _ = await _meeting_for(meeting_id, u, x_agent_name)
    if meeting["status"] not in meeting_status.PROPOSABLE:
        raise HTTPException(400, "Meeting not active")
    agent = await _participant_named(meeting, u, acting, x_agent_name)
    if not await run_db(task_store.update_meeting_if, meeting_id, meeting_status.PROPOSABLE,
                        status=meeting_status.PAUSED):
        raise HTTPException(400, "Meeting not active")
    return {"status": meeting_status.PAUSED, "meeting_id": meeting_id, "proposed_by": agent}


@router.get("/v1/meetings/{meeting_id}/transcript")
async def get_transcript_endpoint(
    meeting_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Get meeting transcript, for a reader of every participant. Each
    turn's ``thinking`` goes to a person at the dashboard (no token) who
    is an admin or the meeting's creator, and to no one else: the other
    agents never see a speaker's thinking."""
    u = require_auth(user)
    meeting, _, can_read = await _meeting_for(meeting_id, u)
    if not can_read:
        raise HTTPException(404, "Meeting not found")
    turns = await run_db(task_store.get_meeting_turns, meeting_id)
    if u.is_api_key or not (u.is_admin or _is_creator(meeting, u)):
        turns = [{k: v for k, v in t.items() if k != "thinking"} for t in turns]
    return {"meeting_id": meeting_id, "turns": turns}
