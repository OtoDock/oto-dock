"""Who may do what to a task or a run: the calling agent and its reach, the scope a
caller may create, the creator a task records, the gate of every act on a task
(``auth/automations``), the callback checks, and the row filter of the run lists."""

import asyncio

from fastapi import HTTPException

from auth import automations, roles
from auth.providers import UserContext, require_agent_access
from core.session import visibility as _vis
from core.session.visibility import nouser_read_targets
from storage import database as task_store
from storage.agents import agent_store

# --- Auth helpers ---

def _caller_agent(user: UserContext, x_agent_name: str | None) -> str | None:
    """The agent a token caller acts as. A session token's is its own
    ``agent`` claim — the header is not read, so a session cannot name
    another agent (a phone or agent-scope run reaches its own agent and
    its wired targets, like a trigger or a notification); the master key
    names its agent in ``X-Agent-Name``."""
    return user.agent if user.is_session else x_agent_name


def _check_agent_access_s2s(body_agent: str, x_agent_name: str | None) -> None:
    """Validate that the calling agent (``_caller_agent``) can manage this
    agent's tasks: itself, or a wired delegation target."""
    if not x_agent_name:
        raise HTTPException(status_code=403, detail="X-Agent-Name header required")
    if x_agent_name == body_agent:
        return  # self-management always allowed
    # Cross-agent: check delegation targets
    allowed = agent_store.get_delegation_targets(x_agent_name)
    if body_agent in allowed:
        return
    raise HTTPException(
        status_code=403,
        detail=f"Agent '{x_agent_name}' cannot manage tasks for agent '{body_agent}'",
    )


# --- Scope + permission helpers ---

def _enforce_task_scope(user: UserContext, scope: str, agent: str) -> None:
    """Check that the user has permission to create tasks with this scope.

    Editor + manager + admin can create agent-scope tasks
    (collaborative workspace tier). Each editor's tasks are visible to
    the whole team but only the creator (or an owner) can mutate them
    (``require_task_act``).
    """
    # Visibility-modes: the agent's mode determines which scopes it offers.
    # Personal-only → "user" only; Shared-only (incl. internal/caller) →
    # "agent" only; collaborative → both. Defense-in-depth on top of the
    # schedules-mcp scope-enum filter.
    from core.session.visibility import available_scopes_for
    _row = agent_store.get_agent(agent) or {}
    _avail = available_scopes_for(
        bool(_row.get("collaborative", True)), _row.get("default_scope") or "user",
    )
    if scope not in _avail:
        raise HTTPException(
            status_code=400,
            detail=f"This agent does not take {scope!r} tasks. "
                   f"Its scopes are {', '.join(_avail)}.",
        )
    if scope == _vis.SCOPE_USER:
        return  # any authenticated user
    # No-user / service sessions create agent-scope work for their own
    # agent (the agent gate, ``_check_agent_access_s2s`` on the token's
    # agent, keeps them to it and its wired targets); a real user (cookie
    # or USER_SESSION) is gated by editor role.
    if not user.can_edit_agent(agent) and not (
        user.is_no_user_session or user.is_service
    ):
        raise HTTPException(
            status_code=403,
            detail="Agent-scoped tasks require editor, manager, or admin role for this agent.",
        )


def _resolve_creator_identity(
    user: UserContext, scope: str, x_agent_name: str | None,
) -> tuple[str, str | None]:
    """Authoritatively resolve ``(created_by, acting_sub)`` for a new task from
    the AUTHENTICATED identity only. Any client-supplied ``created_by`` /
    ``X-On-Behalf-Of`` is ignored — the server attributes.

    - Real user (dashboard cookie / real-user-backed session token):
      ``created_by = acting_sub = user.sub``.
    - No-user session (phone/agent service): user-scope → 403 (no identity);
      agent-scope → ``created_by = user.agent`` (``x_agent_name`` is the
      token's agent here, ``_caller_agent``), no acting_sub.
    - Master key (s2s): user-scope → 400 (must come from a real session);
      agent-scope → ``created_by = x_agent_name or "api"``, no acting_sub.
    """
    acting = user.acting_sub
    if acting is not None:
        return acting, acting
    # No real user identity (master key or no-user service session).
    if scope == _vis.SCOPE_USER:
        if user.is_no_user_session:
            raise HTTPException(
                status_code=403,
                detail="This session has no user identity and cannot create "
                       "user-scoped tasks.",
            )
        raise HTTPException(
            status_code=400,
            detail="The master API key cannot create a person's own tasks. "
                   "Create them from that person's session.",
        )
    return (x_agent_name or user.agent or "api"), None


def session_reach(user: UserContext) -> frozenset[str]:
    """The agents beside its own on which a session changes tasks: its
    agent's delegation targets (a task is the one write an edge carries),
    for the flags of a listing. Empty for every other caller. Synchronous:
    the DB executor."""
    if not (user.is_session and user.agent):
        return frozenset()
    return frozenset(agent_store.get_delegation_targets(user.agent))


def _check_task_permission(task_data: dict, user: UserContext, act: str = automations.USE) -> None:
    """403 unless ``user`` may do ``act`` to a task, by the one rule
    (``automations.refusal``) and the AUTHENTICATED identity only (never a
    client header). The caller's reach is judged before
    (``require_task_act``). Synchronous: the DB executor."""
    row = automations.row_of(automations.TASK, task_data)
    said = automations.refusal(user, automations.TASK, row, act, reach=(row.agent,))
    if said:
        raise HTTPException(403, said)
    if (row.scope == _vis.SCOPE_AGENT and user.acting_sub is not None
            and not task_store.get_user(user.acting_sub)):
        raise HTTPException(403, "Unknown user")


def require_task_act(task_data: dict, user: UserContext, x_agent_name: str | None, act: str) -> None:
    """The gate of every route that acts on a stored task: the caller's
    reach, then the rule. A token caller reaches its own agent and its wired
    targets, a dashboard user the agents they can open. A delegation edge is
    the agent's reach, not the person's: the rule asks the person's own role
    or access on top. Synchronous: the DB executor."""
    if user.is_api_key:
        _check_agent_access_s2s(task_data["agent"], _caller_agent(user, x_agent_name))
    else:
        require_agent_access(user, task_data["agent"])
    _check_task_permission(task_data, user, act)


def _check_run_access(run: dict, user: UserContext) -> None:
    """Check if user can access a task run based on scope/creator.

    Rules:
    - master key (s2s): full access
    - Agent-scoped runs (or legacy runs without scope): the editor tier and up
      on the agent (``sees_agent_automations``: what the agent does on its own
      behalf), the agent's own no-user sessions and their delegation edges
    - User-scoped runs: only the creator (or admin)

    Only the master key bypasses — a session token (interactive USER_SESSION or a
    no-user AGENT_SESSION) is held to the same agent-access + ownership checks as
    a dashboard cookie, so it cannot read another user's run by id.
    """
    if user.is_service:
        return
    if not user.can_access_agent(run["agent"]):
        # A delegation edge lets a NO-USER session read the target's
        # AGENT-SCOPE runs by id (user-scope stays out — rule 1).
        if not (run.get("scope", _vis.SCOPE_AGENT) != _vis.SCOPE_USER
                and run["agent"] in nouser_read_targets(user)):
            raise HTTPException(403, "Not authorized to access this agent's runs")
    run_scope = run.get("scope") or _vis.SCOPE_AGENT
    if run_scope == _vis.SCOPE_USER and run.get("created_by") != user.sub:
        if not user.is_admin:
            raise HTTPException(403, "Not authorized to access this run")
    if run_scope != _vis.SCOPE_USER and not user.sees_agent_automations(run["agent"]):
        raise HTTPException(403, "Not authorized to access this run")


async def _check_callback_anchor(
    user: UserContext, agent: str | None, session_id: str | None, chat_id: str | None,
) -> None:
    """An on-complete callback hands the run's result to a live session as a
    prompt, so a caller names only its own: its session (the token's
    ``sid``), that session's chat and its agent — the anchor
    ``spawn_delegate`` takes. A cookie has no session and names none. The
    master key is trusted s2s. Raises 403."""
    if user.is_service:
        return
    if agent and agent != user.agent:
        raise HTTPException(403, "An on-complete callback returns only to the calling agent.")
    if session_id and session_id != user.session_id:
        raise HTTPException(403, "An on-complete callback returns only to the calling session.")
    if chat_id:
        own = (await asyncio.to_thread(task_store.get_chat_by_session, user.session_id)
               if user.session_id else None)
        if not own or own["id"] != chat_id:
            raise HTTPException(
                403, "An on-complete callback returns only to the calling session's chat.",
            )


def _scope_filter_sub(user: UserContext, agent: str | None, audit: bool = False) -> str | None:
    """Return user.sub for scope filtering, or None to skip filtering.

    Skipped for the master key and the admin AUDIT surface (``audit=true`` — the
    admin Task History page) so it sees every user's runs. An admin on an agent's
    settings tab (``audit=false``) still gets the user-view, like any other user.
    ``agent`` stays a plain filter in both modes.
    """
    if user.is_service:
        return None  # master key (service-to-service) — unfiltered
    if user.is_admin and audit:
        return None  # admin audit page: show all runs
    # Real user (cookie / USER_SESSION) → own runs. A no-user session owns no
    # user-scope run: its synthetic ``session:<sid>`` sub matches no creator,
    # so it reads agent-scope runs only, as list_tasks shows it.
    return user.acting_sub if user.acting_sub is not None else user.sub


def _manages_agent(user: UserContext, agent: str) -> bool:
    """Whether the acting person holds the manager tier on ``agent``
    (a platform admin does everywhere). Synchronous: the DB executor."""
    acting = user.acting_sub
    if not acting:
        return False
    if not task_store.get_user(acting):
        return False
    return roles.can_manage(user.effective_role(agent))  # a session's cap included
