"""Agent management REST API — CRUD + package router assembly.

Create / update / delete agents and the agent-conversation views. The
file-tree, discovery, and user-context endpoints live in sibling modules
(``files`` / ``discovery`` / ``user_context``) and attach to the shared
``api.agents._router.router``, imported below so their routes register in
the original order ahead of the CRUD routes defined here.

Auth: API key (server-to-server) OR OAuth2 session cookie (dashboard users)."""

import asyncio
import logging
import shutil
from typing import Any

import psycopg
from fastapi import Depends, HTTPException
from pydantic import BaseModel

import config
from api.agents._router import router
from auth import roles
from auth.providers import (
    UserContext,
    get_current_user,
    require_admin,
    require_auth,
    require_creator,
    session_bound_to,
)
from core import layout, placement
from core.background import spawn
from services.infra.path_confinement import PathOutsideRoot
from storage import database as task_store
from storage.agents import agent_store
from storage.agents.agent_store import _get_execution_paths

logger = logging.getLogger("otodock.agents")



def _engine_label(execution_path: str) -> str:
    """The engine's display name for the enablement gate's 403s — read from
    the registry, so a fourth engine names itself."""
    from core.session.session_manager import get_layer_capabilities
    caps = get_layer_capabilities(execution_path)
    return caps.display_name if caps else execution_path

# Section route modules — imported for their ``@router`` registrations. ORDER
# MATTERS: discovery -> files -> user-context, then the CRUD routes below, to
# reproduce the original route-declaration order.
from api.agents import (
    discovery as _discovery,
    files as _files,
    user_context as _user_context,
)

# isort: split
# (the sections above register their routes first)
from api.agents import (  # noqa: F401  # each module registers its routes on the shared router at import
    activity as _activity,
    conversations as _conversations,
    knowledge_libraries as _knowledge_libraries,
    outside as _outside,
    session_reload as _session_reload,
    tool_limits as _tool_limits,
)
from storage.agents.schema import DEFAULT_EXECUTION_PATH

# Backwards-compatible re-exports: api.media.* and the test-suite import these
# helpers/handlers from ``api.agents.agents``.
safe_agent_path = _files.safe_agent_path
_check_file_role = _files._check_file_role
_build_tree = _files._build_tree
RecoverRestoreRequest = _files.RecoverRestoreRequest
restore_recover_bin = _files.restore_recover_bin
discard_recover_bin = _files.discard_recover_bin

# Reference the side-effect-only modules so linters see the imports as used
# (importing them is what registers the discovery/user-context/knowledge-
# library routes). EVERY section module MUST appear here: an import missing
# from this tuple reads as unused to ruff, and a `--fix` silently deletes it
# — which unregistered all knowledge-library routes on 2026-08-28 (404s in
# the agent config's Shared Knowledge card). tests/api/test_route_registry.py
# pins the route set against exactly that.
_SECTION_MODULES = (_discovery, _files, _user_context, _activity,
                    _knowledge_libraries, _session_reload, _outside, _conversations)


class CreateAgentRequest(BaseModel):
    display_name: str
    slug: str = ""
    admin_only: bool = False
    # Empty = auto-select the first available engine for the creator (the
    # dashboard create flow never pins one). See create_agent() below.
    execution_path: str = ""
    default_model: str = ""
    default_effort: str = ""
    color: str = ""
    description: str = ""
    # v3: per-agent default scope for memory / tasks / notifications /
    # triggers / meetings. Must be "user" or "agent".
    default_scope: str = "user"
    # Visibility-modes second axis. With default_scope → the 4 modes
    # (Personal+shared / Shared+personal / Personal only / Shared only).
    collaborative: bool = True


class UpdateAgentRequest(BaseModel):
    display_name: str | None = None
    admin_only: bool | None = None
    execution_paths: list[str] | None = None  # first = primary execution_path
    # The engines of the allowlist on which the agent runs local models only.
    local_only_engines: list[str] | None = None
    default_model: str | None = None
    default_effort: str | None = None
    color: str | None = None
    description: str | None = None
    execution_target: str | None = None  # placement.LOCAL or a machine id
    default_scope: str | None = None  # "user" | "agent"
    collaborative: bool | None = None  # visibility-modes second axis
    # Turning the agent Shared only removes its viewer and contributor rows:
    # the subs a person confirmed, which must equal the live list (409 names it).
    confirm_removals: list[str] | None = None
    # Per-agent default execution mode: "" (unset) | "interactive" | "-p".
    # Only valid when the agent's default model is a CLI execution layer.
    default_execution_mode: str | None = None
    # Departments (agents map): ONE department per agent; set BOTH to assign,
    # both "" to clear. Cookie admins + creators only (field-level gate in
    # update_agent — assigning wires delegation edges into other teams).
    department_id: str | None = None
    department_level_id: str | None = None
    # Days the agent keeps its history (services/infra/history_retention.py),
    # 0 is off. An admin's: a per-user chat can be deleted only by its owner
    # or an admin, and a window deletes every member's.
    history_retention_days: int | None = None
    # The team account (services/mcp/account_context.py): people's chats on
    # a collaborative agent run on the agent's own accounts, from the floor
    # role up. A manager's, from the settings page.
    team_account: bool | None = None
    team_account_floor: str | None = None


class DeleteAgentRequest(BaseModel):
    confirm_slug: str


def _check_default_effort(effort: str | None) -> None:
    """400 unless ``effort`` is empty (the default) or a level some
    registered engine offers. Not only the agent's own engines: every
    engine folds a level it lacks onto its ladder (Claude reads ``ultra``
    as ``max``), and the settings page saves the engines and the effort in
    separate requests, which a per-agent check would race."""
    if not effort:
        return
    from core.session.session_manager import get_all_layers
    offered = {lvl for layer in get_all_layers().values()
               for lvl in layer.capabilities.effort_levels}
    if effort not in offered:
        from core.execution_layer import EFFORT_LADDER
        levels = ", ".join(lvl for lvl in EFFORT_LADDER if lvl in offered)
        raise HTTPException(400, f"The effort is one of {levels}, or empty for the default.")


class SetDefaultForNewUsersBody(BaseModel):
    enabled: bool
    role: str | None = None  # required when enabled=True; one of viewer/editor/manager


@router.post("/v1/agents")
async def create_agent(req: CreateAgentRequest, user: UserContext = Depends(get_current_user)):
    """Create a new agent with folder structure and DB record."""
    u = require_creator(user)

    if req.admin_only and not u.is_admin:
        raise HTTPException(403, "Only admins can create admin-only agents")

    # Generate/validate slug
    slug = req.slug.strip() if req.slug else agent_store.sanitize_slug(req.display_name)
    if not slug or len(slug) < 2:
        raise HTTPException(400, "Slug must be at least 2 characters")
    # Re-sanitize even if provided
    slug = agent_store.sanitize_slug(slug)
    refusal = agent_store.reserved_slug_refusal(slug)
    if refusal:
        raise HTTPException(400, refusal)

    # Check uniqueness
    if agent_store.agent_exists(slug):
        raise HTTPException(409, f"Agent '{slug}' already exists")

    try:
        agent_dir = config.get_agent_dir(slug)
    except PathOutsideRoot:
        raise HTTPException(400, "This slug cannot name an agent folder.") from None
    if agent_dir.exists():
        raise HTTPException(409, f"Agent directory '{slug}' already exists on disk")

    # Agent-count limit: a hosted install's plan (its cloud licence's agents,
    # the free plan's one without one), asked as every installing door asks
    # it. A self-hosted install is never refused here, at any licence status.
    from auth import license
    if full := await asyncio.to_thread(license.refuse_new_agents):
        raise HTTPException(status_code=402, detail=full)

    # Resolve the execution layer (AI engine). When the client doesn't pin one
    # (the dashboard create flow never does), auto-enable the first engine that's
    # connected on BOTH the platform and the creator's own account — claude-code-cli,
    # then codex-cli, never direct-llm — so the agent works zero-config. Falls back
    # to claude-code-cli. See subscription_pool.default_execution_layer_for_creator.
    from core.session.session_manager import valid_execution_paths
    valid_paths = valid_execution_paths()
    if req.execution_path:
        if req.execution_path not in valid_paths:
            raise HTTPException(
                400, f"This engine is not known. Pick one of {sorted(valid_paths)}.")
        # Same platform-configured gate as PATCH (cookie-admin bypass; see
        # update_agent). The no-picker auto-default below is deliberately NOT
        # gated — it may fall back to claude-code-cli on a bare platform so a
        # fresh install can always create its first agent.
        if not (u.is_admin and not u.is_api_key):
            from services.engines import subscription_pool
            if not await asyncio.to_thread(
                subscription_pool.layer_platform_configured, req.execution_path
            ):
                raise HTTPException(
                    403,
                    f"No {_engine_label(req.execution_path)} "
                    "subscription is connected on this platform",
                )
        execution_path = req.execution_path
    else:
        from services.engines import subscription_pool
        execution_path = await asyncio.to_thread(
            subscription_pool.default_execution_layer_for_creator, u.sub
        )

    # Validate default_scope
    if req.default_scope not in ("user", "agent"):
        raise HTTPException(400, "The default scope is user or agent.")
    _check_default_effort(req.default_effort)

    # Create folder structure
    try:
        (agent_dir / layout.CONFIG / layout.CONTEXT).mkdir(parents=True, exist_ok=True)
        (agent_dir / layout.WORKSPACE).mkdir(parents=True, exist_ok=True)
        (agent_dir / layout.USERS).mkdir(parents=True, exist_ok=True)

        persona_file = agent_dir / layout.CONFIG / "agent.md"
        persona_file.write_text(f"# {req.display_name}\n\n")
    except Exception as e:
        logger.exception("Creating the folder of agent %s failed", slug)
        if agent_dir.exists():
            shutil.rmtree(agent_dir, ignore_errors=True)
        raise HTTPException(
            500, "Could not create the agent's files. The server log has the details.",
        ) from e

    # Insert DB record. Every registered engine is allowed on a new agent:
    # the switches are an allowlist a person's own account may serve
    # (services/engines/engine_resolution.py), the default stays the one
    # resolved above.
    from services.engines.engine_resolution import every_engine
    try:
        agent = await asyncio.to_thread(
            agent_store.create_agent,
            slug, req.display_name,
            admin_only=req.admin_only,
            execution_path=execution_path,
            execution_paths=every_engine(execution_path),
            default_model=req.default_model,
            default_effort=req.default_effort,
            created_by=u.sub,
            color=req.color,
            description=req.description,
            default_scope=req.default_scope,
            collaborative=req.collaborative,
        )
    except Exception as e:
        logger.exception("Saving the record of agent %s failed", slug)
        shutil.rmtree(agent_dir, ignore_errors=True)
        raise HTTPException(
            500, "Could not save the new agent. The server log has the details.",
        ) from e

    # Auto-assign core MCPs. ``exclude_from`` values (``phone``, ``task``) are
    # session-time filters and don't affect assignment — they're handled in
    # mcp_registry.get_agent_mcps() at session config time.
    from services.mcp import mcp_registry
    try:
        await asyncio.to_thread(mcp_registry.assign_core_mcps, slug)
    except psycopg.Error as exc:
        # Non-critical
        logger.debug("Seeding core MCPs/skills for new agent %s failed: %s", slug, exc)

    # The creator manages the new agent. One additive insert: rewriting the
    # person's whole role list here would undo an admin's concurrent change.
    from storage import database as task_store
    try:
        await asyncio.to_thread(task_store.add_user_agent, u.sub, slug, roles.MANAGER, u.sub)
        from services.notifications.notification_manager import invalidate_audience
        invalidate_audience(slug)
    except (ImportError, psycopg.Error) as exc:
        # Non-critical
        logger.debug("Assigning creator as manager of new agent %s failed: %s", slug, exc)

    return agent


@router.patch("/v1/agents/{name}", dependencies=[Depends(session_bound_to("name"))])
async def update_agent(name: str, req: UpdateAgentRequest, user: UserContext = Depends(get_current_user)):
    """Update agent configuration."""
    # Editing an agent's config requires manager authority OVER THIS AGENT and
    # nothing more: the platform role is deliberately not consulted — a platform
    # member who manages this agent may configure it, while a platform creator
    # who is only a viewer of someone else's agent may not.
    u = require_auth(user)
    if not u.can_manage_agent(name):
        raise HTTPException(403, "Manager or admin access required for this agent")

    if not agent_store.agent_exists(name):
        raise HTTPException(404, "Agent not found")

    if req.admin_only and not u.is_admin:
        raise HTTPException(403, "Only admins can set admin-only flag")

    for check in _UPDATE_CHECKS:
        await check(name, req, u)

    _req_default_scope = getattr(req, "default_scope", None)
    switch = await _shared_only_switch(
        name, u, getattr(req, "collaborative", None), _req_default_scope,
        getattr(req, "confirm_removals", None))

    fields = req.model_dump(exclude_none=True)
    fields.pop("confirm_removals", None)
    # Whose accounts people's chats run on, and the floor, before the write:
    # a change tells the chats (``_after_update``).
    from services.mcp import account_context
    lent_before = await asyncio.to_thread(account_context.people_use_agents_accounts, name)
    floor_before = (await asyncio.to_thread(account_context.team_account, name))[1]
    if fields.get("collaborative") is False:
        # A mode without both spaces has no team account: off in the same write.
        fields["team_account"] = False
    if "department_id" in fields or "department_level_id" in fields:
        # The pair is cleared together: one empty value empties the other.
        fields["department_id"] = (fields.get("department_id") or "").strip()
        fields["department_level_id"] = (fields.get("department_level_id") or "").strip()
    if switch is not None and switch["clear_default"]:
        # The new-user default follows the rule with the mode, in the same write.
        fields["default_for_new_users_role"] = ""
    # Keep the PRIMARY execution layer consistent with the default model whenever
    # EITHER is updated. A no-picker session/task uses (primary layer + default
    # model), and a model only runs on its OWN layer (e.g. gpt-6.3-astra is codex-cli-
    # only), so a mismatch makes delegated/no-picker runs hard-reject the model
    # (the personal-assistant delegate bug). resolve_execution_path reads the
    # scalar `execution_path`, so reconciling it here is what fixes those runs.
    # We MUST handle a default_model-only change too: the UI sends just
    # default_model when the layer checkboxes didn't change, which would
    # otherwise leave a stale primary that can't run the new model.
    if "execution_paths" in fields or "default_model" in fields:
        _reconcile_primary_layer(name, fields)
    if "local_only_engines" in fields:
        import json as _json
        _lo = [p for p in fields.pop("local_only_engines") if p]
        fields["local_only_engines"] = _json.dumps(_lo) if _lo else ""

    # Route execution-target changes through remote_store so BOTH stores stay
    # in lockstep: `agents.execution_target` (what the resolver reads) AND
    # `agent_remote_targets` (what the admin Remote Machines page lists).
    # Writing only the column here left the machine's agent list blind to
    # assignments made from Agent Settings — the same agent could then be
    # "added again" from the machine page. The store helpers write both.
    if "execution_target" in fields:
        await _move_execution_target(name, fields, u)
        if not fields:
            return agent_store.get_agent(name)
    if not fields:
        return agent_store.get_agent(name)

    result = await asyncio.to_thread(agent_store.update_agent, name, **fields)
    if not result:
        raise HTTPException(404, "Agent not found")
    await _after_update(name, fields, result, lent_before=lent_before, floor_before=floor_before)
    if switch is not None:
        result = dict(result)
        result["shared_only_switch"] = await _finish_shared_only_switch(name, u, switch)
    return result


async def _check_engines(name: str, req: UpdateAgentRequest, u: UserContext) -> None:
    """The engines: known ones, at least one; the local-only engines known
    and able to serve a local model; and the agent's DEFAULT engine, when the
    write moves it, connected on the platform (a cookie admin excepted)."""
    from core.session.session_manager import valid_execution_paths
    valid_paths = valid_execution_paths()

    if req.execution_paths is not None:
        for p in req.execution_paths:
            if p not in valid_paths:
                raise HTTPException(
                    400,
                    f"Invalid execution path: {p}. Valid: {sorted(valid_paths)}")
        if len(req.execution_paths) == 0:
            raise HTTPException(400, "At least one execution path required")
    if req.local_only_engines is not None:
        from services.engines.engine_resolution import local_providers_of
        for p in req.local_only_engines:
            if p not in valid_paths:
                raise HTTPException(
                    400,
                    f"Invalid execution path: {p}. Valid: {sorted(valid_paths)}")
            if not local_providers_of(p):
                raise HTTPException(
                    400,
                    f"{_engine_label(p)} has no local models, so it cannot be "
                    "limited to them.")
    if req.execution_paths is not None or req.default_model is not None:
        # The engines are an allowlist a person's own account may serve, so
        # ticking one is free. The DEFAULT engine is what the agent's own
        # work (its scheduled tasks, calls, meetings) runs on, and that work
        # draws on the platform pool alone: a write that MOVES the default
        # onto an engine the pool lacks is refused. Bypass is COOKIE admins
        # only: the config-MCP authenticates with a session token carrying
        # the session owner's sub, so an admin-created task/trigger session
        # would otherwise hand the bypass to a prompt-injectable LLM turn.
        if not (u.is_admin and not u.is_api_key):
            from services.engines import subscription_pool
            _stored = agent_store.get_agent(name) or {}
            _old = _stored.get("execution_path") or DEFAULT_EXECUTION_PATH
            _fields = req.model_dump(exclude_none=True)
            _reconcile_primary_layer(name, _fields)
            _new = _fields.get("execution_path") or _old
            if _new != _old and not await asyncio.to_thread(
                subscription_pool.layer_platform_configured, _new
            ):
                # The step a manager can take is the ask; the admin's own
                # step is named to an admin alone (an admin on a session
                # token lands here too).
                step = ("Connect one" if u.is_admin
                        else "Ask an administrator to connect one")
                raise HTTPException(
                    403,
                    f"The platform has no {_engine_label(_new)} subscription, so "
                    f"the agent's own tasks cannot run there. {step} in "
                    f"Setup, AI Engines, or keep {_engine_label(_old)} as the default.",
                )


async def _check_scope_and_effort(name: str, req: UpdateAgentRequest, u: UserContext) -> None:
    """The default scope's two words and the default effort."""
    # ``getattr`` defends against test mocks that don't declare every
    # optional field on their ``_Req`` subclass.
    _req_default_scope = getattr(req, "default_scope", None)
    if _req_default_scope is not None and _req_default_scope not in ("user", "agent"):
        raise HTTPException(400, "The default scope is user or agent.")
    _check_default_effort(getattr(req, "default_effort", None))


async def _check_execution_mode(name: str, req: UpdateAgentRequest, u: UserContext) -> None:
    """A default execution mode the agent's model and engines can run."""
    # Per-agent default execution mode. Only meaningful for CLI execution
    # layers — reject when the agent's default model only runs on direct-llm
    # (which can't run the interactive TUI).
    _req_exec_mode = getattr(req, "default_execution_mode", None)
    if _req_exec_mode is not None:
        if _req_exec_mode not in ("", "interactive", "-p"):
            raise HTTPException(400, "The default session mode is interactive, -p, or empty.")
        if _req_exec_mode in ("interactive", "-p"):
            _existing = agent_store.get_agent(name) or {}
            _dm = req.default_model or _existing.get("default_model", "")
            _layers = set(config.get_model_layers(_dm)) if _dm else set()
            # The CLI layer must be one THIS AGENT uses: a local model served
            # by both Direct LLM and Codex resolves to codex-cli too, which
            # would let a Direct-LLM-only agent store an interactive default
            # it can never run.
            _paths = set(
                req.execution_paths if req.execution_paths is not None
                else _get_execution_paths(_existing)
            )
            from core.session.session_manager import get_all_layers
            _pty_layers = {
                p for p, l in get_all_layers().items()
                if l.capabilities.runtime.supports_interactive_pty
            }
            if _layers and not (_pty_layers & _layers & _paths):
                raise HTTPException(
                    400,
                    "A default session mode can be set only when the agent's model runs on "
                    f"{' or '.join(sorted(_pty_layers))}, an engine this agent uses.",
                )


async def _check_execution_target(name: str, req: UpdateAgentRequest, u: UserContext) -> None:
    """A remote default target: an admin's, an admin-paired machine, an engine
    that runs on a satellite."""
    # Validate execution_target
    if req.execution_target is not None and not placement.is_local(req.execution_target):
        # Per-user satellite isolation: setting an agent's default
        # execution target is admin-only AND the target machine must be
        # admin-owned. Non-admin users (managers) cannot point an agent at
        # any remote machine via this endpoint; they may set a personal
        # override via PUT /v1/users/me/remote-target instead.
        if not u.is_admin:
            raise HTTPException(
                403,
                "Only an admin can choose where this agent runs for everyone. "
                "You can choose your own machine in User Settings, Remote Machines.",
            )
        from storage import remote_store
        machine = remote_store.get_remote_machine(req.execution_target)
        if not machine:
            raise HTTPException(400, "Remote machine not found")
        if placement.machine_is_compute(machine):
            raise HTTPException(400, remote_store.COMPUTE_PLACE_REFUSED)
        if not placement.machine_is_admin_paired(machine):
            raise HTTPException(
                403,
                "Pick a machine an admin paired as the agent's default. "
                "The machine " + (machine.get("name") or req.execution_target) + " "
                "was paired by a person, for their own chats only.",
            )
        # An engine that cannot run on a satellite refuses a remote target
        agent = agent_store.get_agent(name)
        ep = req.execution_paths[0] if req.execution_paths else (agent or {}).get("execution_path", "")
        from core.session.session_manager import get_layer_capabilities
        _ec = get_layer_capabilities(ep)
        if _ec is not None and not _ec.runtime.supports_remote_execution:
            raise HTTPException(400, f"{_ec.display_name} agents always run locally")


async def _check_department(name: str, req: UpdateAgentRequest, u: UserContext) -> None:
    """A department and its level, set together, by an admin or a creator."""
    # Department assignment (agents map). The endpoint gate above
    # (can_manage_agent) still applies — this field gate NARROWS within it,
    # same layering as execution_target: a manager reaches the endpoint and is
    # rejected only on this field. Wiring an agent into a department creates
    # delegation edges into OTHER teams, so it is platform-role territory. A
    # session's pass never sends these keys (``_check_session_fields``): the
    # agent-config-mcp ``set_department`` tool puts a ``move_agent`` card in
    # the chat, whose press runs the placement service with the presser.
    _req_dept = getattr(req, "department_id", None)
    _req_dept_level = getattr(req, "department_level_id", None)
    if _req_dept is not None or _req_dept_level is not None:
        # The rule is the placement service's (the move card and the set
        # installer read the same one).
        from services.departments import assignment
        try:
            await asyncio.to_thread(assignment.validate, name, _req_dept, _req_dept_level, u)
        except assignment.AssignmentRefused as exc:
            raise HTTPException(exc.status, exc.detail) from exc


# update_agent's field checks in the order they run; each raises on its
# first refusal, so the first check that fails answers the request.
async def _check_history_window(name: str, req: UpdateAgentRequest, u: UserContext) -> None:
    """The history window: an admin sets it, never a session token (an agent
    must not shorten the window that deletes its own history)."""
    days = req.history_retention_days
    if days is None:
        return
    if not u.is_admin:
        raise HTTPException(403, "Only an admin can change how long this agent's history is kept.")
    from services.infra import history_retention
    if days != 0 and not history_retention.MIN_DAYS <= days <= history_retention.MAX_DAYS:
        raise HTTPException(400, "Enter 0 to keep everything, or a number of days from "
                                 f"{history_retention.MIN_DAYS} to {history_retention.MAX_DAYS}.")


TEAM_ACCOUNT_WHO = ("Only a manager, from Agent Settings, can change whose accounts this "
                    "agent's chats use.")
TEAM_ACCOUNT_MODE = "This setting is for an agent with both a shared and a personal space."


async def _check_team_account(name: str, req: UpdateAgentRequest, u: UserContext) -> None:
    """The team account: a manager sets it from the settings page, never a
    session token or an API key (an agent must not put every chat on its own
    accounts); on with the request's or the stored mode collaborative; the
    floor one of the agent roles."""
    if req.team_account is None and req.team_account_floor is None:
        return
    if u.is_api_key:
        raise HTTPException(403, TEAM_ACCOUNT_WHO)
    if req.team_account_floor is not None and req.team_account_floor not in roles.AGENT_ROLES:
        raise HTTPException(400, "The lowest role that may use the agent's own accounts is one of: "
                            + ", ".join(roles.AGENT_ROLES) + ".")
    if req.team_account:
        collaborative = req.collaborative
        if collaborative is None:
            collaborative = bool((agent_store.get_agent(name) or {}).get("collaborative", True))
        if not collaborative:
            raise HTTPException(409, TEAM_ACCOUNT_MODE)


async def _check_session_fields(name: str, req: UpdateAgentRequest, u: UserContext) -> None:
    """A session's pass sends only the fields a tool of the platform sends
    here, and under a tool limit only those an allowed tool sends
    (``auth/external_endpoints.session_route_refusal`` with the fields). The
    department's keys are a person's own act: the agent's tool puts a card
    in the chat for them. A person's sign-in is not judged here."""
    if not u.is_session:
        return
    from auth.external_endpoints import PERSON_ROUTES_DETAIL, session_route_refusal
    sent = sorted(req.model_fields_set)
    if {"department_id", "department_level_id"} & set(sent):
        raise HTTPException(403, PERSON_ROUTES_DETAIL)
    from core.session.session_state import get_session_security
    ctx = get_session_security(u.session_id) if u.session_id else None
    refusal = session_route_refusal("PATCH", f"/v1/agents/{name}", ctx, words=sent)
    if refusal:
        raise HTTPException(403, refusal)


_UPDATE_CHECKS = (
    _check_session_fields,
    _check_history_window,
    _check_team_account,
    _check_engines,
    _check_scope_and_effort,
    _check_execution_mode,
    _check_execution_target,
    _check_department,
)


def _reconcile_primary_layer(name: str, fields: dict) -> None:
    """Keep the primary engine one that runs the default model (see above)."""
    import json
    existing = agent_store.get_agent(name) or {}
    if "execution_paths" in fields:
        paths = list(fields.pop("execution_paths"))
    else:
        paths = _get_execution_paths(existing)  # current enabled set [primary, …]
    primary = paths[0] if paths else (
        existing.get("execution_path") or DEFAULT_EXECUTION_PATH)
    dm = fields.get("default_model") or existing.get("default_model", "")
    if dm:
        dm_layers = config.get_model_layers(dm)
        # The frontend sends execution_paths in checkbox order, which need not
        # put the default model's layer first — so if the primary can't run
        # the default model, promote the model's layer (if it's enabled).
        if dm_layers and primary not in dm_layers:
            promoted = next((p for p in paths if p in dm_layers), "")
            if promoted:
                primary = promoted
    if paths:
        fields["execution_path"] = primary
        additional = [p for p in paths if p != primary]
        fields["execution_paths"] = json.dumps(additional) if additional else ""


async def _move_execution_target(name: str, fields: dict, u: UserContext) -> None:
    """Take ``execution_target`` out of the write and route the change
    through the remote store, which keeps both of its records in step."""
    from storage import remote_store
    _target = fields.pop("execution_target")
    current = (agent_store.get_agent(name) or {}).get("execution_target") or placement.LOCAL
    if _target != current:
        if placement.is_local(_target):
            await asyncio.to_thread(remote_store.remove_agent_remote_target, name)
        else:
            await asyncio.to_thread(
                remote_store.set_agent_remote_target, name, _target, u.sub,
            )
            from services.remote import tools_ahead
            tools_ahead.after_assignment(_target)


async def _after_update(name: str, fields: dict, result: dict, *,
                        lent_before: bool = False, floor_before: str = "") -> None:
    """What the written fields set off: the department edges recompiled, a
    Shared-only agent's personal-machine overrides dropped, a Personal-only
    agent's own accounts taken out, and the chats told when whose accounts
    they run on changed (``lent_before``, ``floor_before``: read before the
    write; a mode change that keeps the answer tells nothing)."""
    # Membership changed → the department edge set changed with it.
    if "department_id" in fields or "department_level_id" in fields:
        from services.departments import edge_compiler
        await asyncio.to_thread(edge_compiler.recompile)
    from services.mcp import account_context
    lends = await asyncio.to_thread(account_context.people_use_agents_accounts, name)
    floor = str(result.get("team_account_floor") or roles.EDITOR)
    if lends != lent_before or (bool(result.get("team_account")) and floor != floor_before):
        # The closes wait for open turns and for machines: off the request.
        from services.remote import chat_reload
        spawn(chat_reload.team_account_changed(name, lends=lends if lends != lent_before else None),
              name=f"team-account:{name}", owner="agents")
    # If this update put the agent into Shared-only mode (one shared chat history
    # across all users), drop any user→personal-machine overrides for it: a
    # shared-only agent may not run on a personal machine. Admin defaults (admin
    # machines) are untouched; reverting to any other mode re-allows personal
    # overrides. Computed from the returned row (no stale cache).
    if "default_scope" in fields or "collaborative" in fields:
        from core.session.visibility import MODE_PERSONAL_ONLY, mode_for
        if mode_for(bool(result.get("collaborative", True)),
                    result.get("default_scope") or "user") == MODE_PERSONAL_ONLY:
            # A Personal-only agent has no accounts of its own: they go
            # through the one remover, with their subscriptions and sessions.
            from services.agents import offboarding_bindings
            await offboarding_bindings.clear_personal_only(name)
        now_shared_only = (
            not result.get("collaborative", True)
            and (result.get("default_scope") or "user") == "agent"
        )
        if now_shared_only:
            from storage import remote_store
            removed = await asyncio.to_thread(
                remote_store.clear_user_remote_targets_for_agent, name
            )
            if removed:
                logger.info(
                    "agent %s → shared-only: cleared %d personal-machine remote "
                    "override(s)", name, removed,
                )


async def _shared_only_switch(name: str, u: UserContext, collaborative: bool | None,
                              default_scope: str | None,
                              confirm_removals: list[str] | None) -> dict | None:
    """When this PATCH turns the agent Shared only (the stored row, read
    uncached, is not; the row with the request's axes is: one axis can do
    it), what the switch takes away: the viewer and contributor rows a
    person must confirm, and a below-editor new-user default. None when the
    PATCH is not that switch. Refuses (nothing written) a switch that would
    remove someone without the exact live list confirmed by a person; an
    agent session or API key never reads the list."""
    if collaborative is None and default_scope is None:
        return None
    from services.agents import shared_only_members as som
    stored = await asyncio.to_thread(som.agent_row, name) or {}
    merged = dict(stored)
    if collaborative is not None:
        merged["collaborative"] = collaborative
    if default_scope is not None:
        merged["default_scope"] = default_scope
    if som.is_shared_only_row(stored) or not som.is_shared_only_row(merged):
        return None
    people = await asyncio.to_thread(som.below_editor_members, name)
    default = stored.get("default_for_new_users_role") or ""
    switch: dict[str, Any] = {"subs": [p["sub"] for p in people],
                              "clear_default": bool(default) and not roles.allowed_on_shared_only(default)}
    if not people:
        return switch
    if u.is_api_key:
        n = len(people)
        raise HTTPException(
            403,
            f"{n} {'person holds' if n == 1 else 'people hold'} the viewer or contributor "
            "role on this agent and would lose it. A manager confirms the "
            "switch to Shared only in the agent's settings.")
    if confirm_removals is None or set(confirm_removals) != set(switch["subs"]):
        raise HTTPException(409, {
            "code": "shared_only_removals",
            "message": ("Shared only takes the editor role or above to chat: these "
                        "people's viewer or contributor assignment is removed."),
            "people": people,
        })
    return switch


async def _finish_shared_only_switch(name: str, u: UserContext, switch: dict) -> dict:
    """After the mode is written: remove the confirmed rows still below the
    editor tier (read again now), report a row the confirmation did not name
    (someone assigned during the switch: kept, marked in the panels)."""
    from services.agents import shared_only_members as som
    confirmed = set(switch["subs"])
    try:
        live = [p["sub"] for p in await asyncio.to_thread(som.below_editor_members, name)]
        removed, failed = await som.remove_members(
            name, [s for s in live if s in confirmed], u.sub)
    except Exception:
        # The mode is written: the answer reports the rows kept, never a 500.
        logger.exception("agent %s → shared-only: the assignments were not removed", name)
        live, removed, failed = [], [], sorted(confirmed)
    not_removed = [s for s in live if s not in confirmed] + failed
    if not_removed:
        logger.warning("agent %s → shared-only: %d assignment(s) below the editor tier kept "
                       "(not in the confirmation, or not removed)", name, len(not_removed))
    return {"removed": removed, "not_removed": not_removed,
            "default_cleared": switch["clear_default"]}


@router.put("/v1/admin/agents/{name}/default-for-new-users")
async def admin_set_default_for_new_users(
    name: str,
    body: SetDefaultForNewUsersBody,
    user: UserContext | None = Depends(get_current_user),
):
    """Toggle whether every new user signing up is auto-attached to this agent.

    Admin-only — agent managers cannot make their agent the default for
    every platform user. When ``enabled=False`` the role column is cleared
    to the empty string (auto-attach disabled). When ``enabled=True`` the
    role must be one of ``viewer`` / ``editor`` / ``manager`` and is
    persisted to ``agents.default_for_new_users_role``.

    Does NOT backfill existing users — only NEW user creations trigger
    the attach pass. Admin can manually attach existing users via the
    user settings page.
    """
    require_admin(user)
    if not agent_store.agent_exists(name):
        raise HTTPException(404, "Agent not found")
    if body.enabled:
        if body.role not in roles.AGENT_ROLES:
            raise HTTPException(
                400,
                "When enabled=True, role must be one of "
                + ", ".join(repr(r) for r in roles.AGENT_ROLES),
            )
        from services.agents import shared_only_members
        if await asyncio.to_thread(shared_only_members.refused_assignments, {name: body.role}, {}):
            raise HTTPException(400, shared_only_members.refusal_message([name]))
        new_role = body.role
    else:
        new_role = ""
    await asyncio.to_thread(
        agent_store.set_default_for_new_users_role, name, new_role,
    )
    logger.info(
        "Admin updated default-for-new-users for %s: enabled=%s role=%r",
        name, body.enabled, new_role,
    )
    return {
        "agent_slug": name,
        "enabled": bool(new_role),
        "default_for_new_users_role": new_role,
    }


@router.delete("/v1/agents/{name}")
async def delete_agent(name: str, req: DeleteAgentRequest, user: UserContext = Depends(get_current_user)):
    """Delete an agent permanently. Admin only, requires slug confirmation."""
    require_admin(user)

    if req.confirm_slug != name:
        raise HTTPException(400, "Slug confirmation does not match")

    if not agent_store.agent_exists(name):
        raise HTTPException(404, "Agent not found")
    try:
        agent_dir = config.get_agent_dir(name)
    except PathOutsideRoot:
        raise HTTPException(404, "Agent not found") from None

    # Best-effort vendor DELETE for any service-scope webhook
    # subscriptions bound to this agent. Must run BEFORE agent_store.delete_agent
    # so service account OAuth tokens (used to call vendor delete APIs)
    # are still readable.
    try:
        from services.webhooks import subscription_manager
        await subscription_manager.cleanup_agent_subscriptions(name)
    except Exception:
        logger.exception(
            "Subscription cleanup raised for agent %s (continuing with agent delete)",
            name,
        )

    # App servers stop BEFORE the tree goes (a process on an unlinked
    # release would linger until its idle stop).
    try:
        from services.apps import app_lifecycle
        await app_lifecycle.stop_agent_apps(name)
    except Exception:
        logger.exception("App servers of agent %s did not stop cleanly (continuing)", name)

    # Knowledge-library consumers must be read BEFORE the DB cascade wipes
    # the attachment rows — their mirror dirs live in OTHER agents' trees,
    # which the rmtree below never reaches.
    from storage.knowledge import db_knowledge_libraries
    _lib_consumers = [
        a["consumer_agent"] for a in await asyncio.to_thread(
            db_knowledge_libraries.consumers_of, name)
    ]

    # Delete from DB (all related tables)
    deleted = await asyncio.to_thread(agent_store.delete_agent, name)
    if not deleted:
        raise HTTPException(404, "Agent not found")
    # An open document of the agent is judged again at its next request.
    from api.media import wopi
    wopi.forget_agent(name)
    # The apps' event index was marked stale before the row went (the apps'
    # stop above): an index built in between still counts this agent as a
    # department's member.
    from services.apps import app_handlers
    app_handlers.mark_dirty()

    if _lib_consumers:
        from services.knowledge import library_projector
        spawn(library_projector.teardown_source(name, consumers=_lib_consumers),
              name="teardown_source", owner="agents")
        logger.info("knowledge-library teardown on agent delete: %s → %d consumers",
                    name, len(_lib_consumers))

    # Delete filesystem: the agent folder (all user/agent workspace, knowledge,
    # config + Claude/Codex session files) AND the recover-bin tree, which lives
    # OUTSIDE the agent folder (under RECOVER_BIN_DIR/<slug>/) so the rmtree below
    # doesn't reach it. delete_agent already dropped the recover_bin metadata rows.
    if agent_dir.exists():
        try:
            shutil.rmtree(agent_dir)
        except OSError as e:
            logger.warning("Failed to remove agent directory %s: %s", name, e)
    try:
        from storage.files import recover_bin_store
        await asyncio.to_thread(recover_bin_store.remove_agent_files, name)
    except (ImportError, OSError) as e:
        logger.warning("Failed to remove recover-bin files for %s: %s", name, e)

    # After the removal's last write: the next agent in the rule's order runs
    # in the place it freed (a hosted install).
    from api.auth import seat_lock
    await seat_lock.after_removal()
    return {"status": "deleted", "slug": name}


@router.get("/v1/chats/{chat_id}/detail")
async def get_chat_detail(
    chat_id: str,
    user: UserContext = Depends(get_current_user),
):
    """Get chat metadata with access control (``can_access_chat``): the
    owner, an admin, an assigned user for a Shared-only agent's shared
    history or an agent-scope task run, a manager for a phone conversation.
    """
    from core.session.visibility import can_access_chat
    u = require_auth(user)
    chat = await asyncio.to_thread(task_store.get_chat, chat_id)
    if not chat:
        raise HTTPException(404, "Chat not found")
    if not await asyncio.to_thread(can_access_chat, u, chat):
        raise HTTPException(403, "Access denied")
    return chat
