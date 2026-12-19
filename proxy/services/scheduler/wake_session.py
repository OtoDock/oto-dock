"""The session a finished task's result wakes: what its config is built from (the
chat's pin, credentials, delegation targets, MCPs, the prompt), its spawn, and the
re-warm of an interactive chat the wake lands in.
"""

import asyncio
import contextlib
import functools
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path  # a string annotation's name
from typing import Any, cast

import config
from auth import roles
from auth.path_policy import SecurityContext  # a string annotation's name
from core import drain, placement
from core.execution_layer import AgentConfig, ExecutionLayer
from core.session import chat_rebuild, dead_session, session_closing, session_kind
from core.session.resume_probe import RESUME_PROBE_BUDGET_BACKGROUND_S, ResumeUndecided
from core.session.visibility import VisibilityResolution  # a string annotation's name
from services.scheduler import interactive, wake_fresh
from services.scheduler.delivery_identity import (
    _wake_visibility,
    wake_role,
)
from services.scheduler.lanes import _run_echo_turn_pumped
from storage import database as task_store
from storage.remote_store import BrowserTargetSettings  # a string annotation's name

logger = logging.getLogger("otodock.scheduler")


def _chat_pin(chat: dict | None, user_sub: str | None, *, as_chat: bool = False) -> str:
    """Where a chat woken as a person runs when it is that person's own chat
    or a Shared-only chat: the chat row's own placement, as the dashboard
    resumes it (``pinned_target``), since the person's own resolution (their
    machine, the tier rule for an admin-paired one) may name a machine the
    chat never ran on. "" for every other delivery, which resolves from its
    person and role. ``as_chat``: a session built as the person's warm-up
    builds it (a key's turn) pins every chat the person drives the same way.
    A pinned computer in its update stands (``remote_status.stands``): the
    wake's build waits for it, as a chat's start does.
    Synchronous: call it on the DB executor."""
    from core.session.chat_rebuild import persons_chat
    from core.session.visibility import shared_chat_owner
    agent = (chat or {}).get("agent") or ""
    if agent and session_kind.is_task_chat_id((chat or {}).get("id") or ""):
        # A task run's chat runs where its row is pinned (where the run ran,
        # or where the agent's own move put it), whoever the wake runs as.
        pin = cast("dict", chat).get("execution_target") or ""
        if not pin:
            return ""
        if placement.is_local(pin):
            return placement.LOCAL
        from services.remote.remote_status import stands
        return pin if stands(pin, updating=True) else placement.offline_sentinel(pin)
    if not (as_chat and chat and user_sub) and not persons_chat(chat, user_sub):
        return ""
    chat = cast("dict", chat)  # persons_chat read the agent from it
    if chat.get("user_sub") != shared_chat_owner(agent):
        # A chat with no recorded placement resolves from its person, as
        # the dashboard resumes it.
        pin = chat.get("execution_target") or ""
        if not pin:
            return ""
    else:
        pin = chat.get("execution_target") or placement.LOCAL
    if placement.is_local(pin):
        return placement.LOCAL
    from services.remote.remote_status import stands
    return pin if stands(pin, updating=True) else placement.offline_sentinel(pin)


def _wake_credential_env(agent: str, session_id: str, *, user_sub: str | None, role: str,
                         vis: "VisibilityResolution", where: placement.PlacementCapabilities,
                         mcp_config: "Path | None", flat_env: dict[str, str] | None,
                         bash_env_keys: set, mcp_format: str | None, task_type: str = "",
                         cap: str = "",
                         ) -> "tuple[Path | None, dict[str, str], dict[str, str], int]":
    """The credential environment of a respawned session, as the chat builder
    (``core/config/config_builder.py``) assembles it: the MCP build's flat env,
    each manifest's ``path_env`` at the mount, the ``OTO_*`` set and a session
    token for the delivery's person (a Shared-only chat mounts no person, so
    the layers' own token would name nobody; the credential environment is
    applied last by every spawn path). A TOML config gets it injected (Codex
    stdio MCPs inherit nothing from the parent), the bash-only keys excluded.
    Returns ``(mcp_config, credential_env, multi_value_envs, minted_at)``, the
    last the token's ``iat`` (the session's floor). Synchronous: call it off
    the loop."""
    from auth.session_token import mint_session_env
    from core.sandbox import oto_env
    from services import path_roles
    from services.community import community_persona
    from services.mcp import mcp_registry
    env = dict(flat_env or {})
    multi_value_envs: dict[str, str] = {}
    for manifest in (mcp_registry.get_agent_mcps(agent, placement=where) or []):
        for env_var, decl in (manifest.path_env or {}).items():
            try:
                env[env_var] = path_roles.resolve_path_env_entry(
                    decl, username=vis.mount_username, user_role=role or "",
                )
            except ValueError as e:
                logger.warning("path_env injection failed for %s.%s: %s",
                               manifest.name, env_var, e)
                continue
            if decl.is_multi:
                multi_value_envs[env_var] = decl.join
    platform_role = ((task_store.get_user(user_sub) or {}).get("role") or "") if user_sub else ""
    if cap:
        platform_role = roles.MEMBER
    env.update(oto_env.build_oto_env(
        agent_name=agent,
        username=vis.mount_username,
        user_sub=user_sub or "",
        user_role=role or "",
        platform_role=platform_role,
        session_id=session_id,
        memory_user_enabled=vis.memory_user_enabled,
        memory_agent_enabled=vis.memory_agent_enabled,
        default_scope=vis.effective_default_scope,
        # A task kind's wake says so to its tools: the self-config tool
        # lists its two session tools alone there.
        task_type=task_type,
        available_scopes=vis.available_scopes,
        force_config=vis.config_visible,
        persona_parts=community_persona.parts_word(agent),
    ))
    minted_at = mint_session_env(env, session_id, agent, user_sub or "", external=None, role=role, cap=cap)
    multi_value_envs.update(oto_env.OTO_MULTI_VALUE_ENVS)
    mcp_config = mcp_registry.inject_toml_credentials(
        mcp_config, env, mcp_format=mcp_format, exclude_keys=bash_env_keys,
    )
    return mcp_config, env, multi_value_envs, minted_at


def _wake_delegation_targets(agent: str, user_sub: str | None, role: str) -> list[str]:
    """The agents a respawned session may delegate to, as the chat builder
    resolves them: the agent's configured targets, those of a person's wake
    narrowed to the agents the person holds (a platform admin keeps them
    all), and the agent itself first. Synchronous: call it on the DB executor."""
    from storage.agents import agent_store
    targets = agent_store.get_delegation_targets(agent)
    if user_sub and not roles.is_admin(role) and not roles.is_admin(
            (task_store.get_user(user_sub) or {}).get("role")):
        held = set(task_store.get_user_agents(user_sub))
        targets = [t for t in targets if t in held]
    return targets if agent in targets else [agent] + targets


def _wake_mcp_build(
    agent: str, user_sub: str | None, *, username: str, role: str,
    vis: "VisibilityResolution", chat_id: str, where: placement.PlacementCapabilities,
    browser: "BrowserTargetSettings", mcp_format: str | None, session_id: str,
    targets: list[str], kind: str = "", personal_owner: str | None = None,
    account_choices: dict[str, str] | None = None, limits: dict | None = None,
    withheld: dict[str, str] | None = None,
) -> tuple:
    """The MCP build of a respawned session for the delivery's person, as the
    chat builder makes it (the delegation targets included): a task's set,
    or a dashboard chat's when ``kind`` says so (the resume after the
    agent's own move continues the chat as its person's turn would), with
    the owner filter of a personal machine when ``personal_owner`` is set
    (``config_builder.personal_owner_of``), and a run's tools held only on
    its event's account (``withheld``). Returns the build's five values.
    Synchronous: it reads agent files and platform settings, so call it off
    the loop."""
    from services.mcp import mcp_registry
    owner_kw: dict[str, Any] = {"personal_owner": personal_owner} if personal_owner is not None else {}
    if account_choices:
        owner_kw["account_choices"] = account_choices
    if limits:
        owner_kw["limits"] = limits
    if withheld:
        owner_kw["withheld"] = withheld
    # Nobody drives a respawned session: a dashboard-kind wake is not the
    # person's own chat for the MCPs that load only where a person is.
    return mcp_registry.build_session_mcp_config(
        agent, user_sub or None, task_mode=kind != session_kind.DASHBOARD.name,
        task_scope=vis.mount_scope, shared_chat=True,
        username=username or "", user_role=role or "", chat_id=chat_id or "",
        placement=where, target_browser=browser, mcp_config_format=mcp_format,
        session_id=session_id, delegation_targets=targets,
        **owner_kw,
    )


def _wake_prompt(
    agent: str, *, role: str, vis: "VisibilityResolution",
    where: placement.PlacementCapabilities, exec_path: str, security: "SecurityContext",
    excluded: dict, dynamic_contexts: list | None, kind: str = "", prompt_limits: tuple = (),
    session_id: str = "",
) -> str:
    """The system prompt of a respawned session, as the chat builder makes
    it: from the same visibility and role as the config (the mount's
    username, folders and user context, the role's view of the workspace),
    with the dynamic MCP context, followed by the identity, scope and folder
    sections of the session's security context. Synchronous: it reads agent
    files and platform settings, so call it off the loop."""
    from auth.path_policy import build_permission_context
    from services.mcp import mcp_registry
    prompt = config.build_agent_prompt(
        agent, username=vis.mount_username, role=role,
        excluded_mcps=excluded or None, dynamic_contexts=dynamic_contexts or None,
        client_type=(kind if kind == session_kind.DASHBOARD.name else session_kind.TASK.name),
        placement=where,
        mount_shared=vis.mount_shared, execution_path=exec_path or "",
        shared_chat=True,
        tool_limits=prompt_limits or None,
        session_id=session_id,
    )
    assigned = [m.name for m in (mcp_registry.get_agent_mcps(agent, placement=where) or [])
                if m.name not in excluded]
    return (prompt or "") + build_permission_context(
        security, assigned_mcp_names=tuple(assigned), execution_path=exec_path or "",
    )


# A respawned session's dynamic MCP context asks remote MCPs: bounded, so a
# slow one never holds the wake's admission slot.
_WAKE_CONTEXT_TIMEOUT_S = 30.0


async def _wake_dynamic_contexts(
    agent: str, excluded: dict, *, user_sub: str | None, role: str,
    targets: list[str], where: placement.PlacementCapabilities,
    account_choices: dict[str, str] | None = None,
    switchable: bool = False, exec_path: str = "", choice_scope: str = "user",
    kind: str = "", accounts_sub: str | None = None, fixed: tuple[str, ...] = (),
) -> list | None:
    """The dynamic MCP context of a respawned session, as the chat builder
    asks for it (the attached MCPs, the delegation roster, the meetings
    access), with the accounts block: whose accounts the session runs on
    when they are a person's and, for a turn of a dashboard chat that
    chooses (``switchable``, ``choice_scope`` the chat's), the accounts it
    may switch between, none for a tool its run's event's account holds
    (``fixed``); None when it cannot be had in time. ``accounts_sub``:
    the accounts' person when it is not ``user_sub`` (a chat the agent works
    in as itself)."""
    from services.mcp import account_context, dynamic_context, mcp_registry
    assigned = [m.name for m in (await asyncio.to_thread(
        functools.partial(mcp_registry.get_agent_mcps, agent, placement=where)) or [])
                if m.name not in (excluded or {})]

    lane_reads: dict[str, Any] = {"accounts_sub": accounts_sub} if accounts_sub is not None else {}

    async def _contexts() -> list:
        out = await dynamic_context.get_dynamic_contexts(
            agent, assigned, user_sub=user_sub or "", user_role=role,
            trigger_payload=None, delegation_targets=targets,
            delegation_roster=await asyncio.to_thread(
                dynamic_context.build_delegation_roster, targets, user_sub or ""),
            meetings_access=await asyncio.to_thread(
                dynamic_context.build_meetings_access, user_sub or "", role or ""),
            nouser_reads=not user_sub, placement=where,
            **({"account_choices": account_choices} if account_choices else {}),
            **lane_reads,
        )
        block = await asyncio.to_thread(functools.partial(
            account_context.account_lines, agent, assigned,
            user_sub=user_sub or "" if accounts_sub is None else accounts_sub,
            account_choices=account_choices, scope=choice_scope if switchable else "",
            run=kind not in ("", session_kind.DASHBOARD.name), fixed=fixed))
        if block:
            out = [*out, (account_context.AGENT_CONFIG_MCP, block)]
        return out

    try:
        return await asyncio.wait_for(_contexts(), _WAKE_CONTEXT_TIMEOUT_S)
    except Exception:  # noqa: BLE001  # the wake's MCP context is optional, the respawn goes on without it
        logger.warning("Wake respawn: the dynamic MCP context of agent '%s' was not built",
                       agent, exc_info=True)
        return None


def _wake_superseded(session_id: str, chat_id: str, *, live_ids: tuple[str, ...] = ()) -> bool:
    """Someone else is starting or using this chat's session: a live
    interactive session under the id, a live terminal or a warmup on the
    chat, a turn streaming on it, or another turn starter holding it (a
    claim on the queue, a key's turn), or its delete is under way; and with
    ``live_ids`` (a judged chat's wake that found nothing live), a session
    under one of those ids that came alive meanwhile, a warm-up that
    finished included. A background wake then spawns nothing (its wake is
    stored for the chat's next turn instead, and that turn's end replays
    it)."""
    from core.session import turn_holder as th
    from core.session.session_manager import live_session
    if any(sid and live_session(sid) is not None for sid in live_ids):
        return True
    return bool(th.taken({"id": chat_id}, (th.TERMINAL, th.WARMING, th.PUMP_RUNS, th.CLAIM, th.KEY, th.DELETING),
                         session_id=session_id))


def _release_wake_slot(session_id: str, chat_id: str) -> None:
    """A wake that reserved and gave up before its session lived frees the
    slot, unless a person took the chat over meanwhile: their warmup may
    have adopted the reservation by acquiring the same id, and its own
    lifecycle (or the reconciler) releases it then."""
    from core import concurrency
    if not _wake_superseded(session_id, chat_id):
        concurrency.release_unless_live(session_id)


async def _role_after_wait(agent: str, user_sub: str, role: str, target: str,
                           session_id: str, *, agent_state: bool = False,
                           pinned: bool = False, cap: str = "") -> str | None:
    """The role a person's wake spawns at once it holds its slot (it may have
    waited minutes): their role now, the one the dashboard reads for them, as
    ``wake_role`` reads it for the person the start already holds, never
    above ``cap`` (the role work a capped session set up keeps,
    ``auth/providers.work_cap``). None when they no longer hold the agent,
    when the wake runs from the agent's own state (``agent_state``: a
    Shared-only chat) below the editor tier, or when the new role would
    place the session elsewhere (a ``pinned`` chat's placement is its own)."""
    from services.remote import remote_status
    from storage.pg import run_db
    wake = await run_db(wake_role, {"person": user_sub, "cap": cap}, {"agent": agent})
    if wake.refused or (agent_state and not roles.can_edit(wake.standing)):
        logger.info(
            "Delegate one-shot delivery dropped: %s no longer holds "
            "agent '%s': session=%s", user_sub[:8], agent, session_id[:8]
        )
        return None
    fresh = wake.role
    if fresh != role and not pinned:
        fresh_target, _ = await run_db(functools.partial(
            remote_status.resolve_execution_target, agent, user_sub, fresh, updating_stands=True))
        if fresh_target != target:
            logger.info(
                "Delegate one-shot delivery deferred: the role change moves session "
                "%s to another machine", session_id[:8]
            )
            return None
    return fresh


async def _chat_built_config(
    session_id: str, agent: str, *, user_sub: str | None, role: str, chat_id: str,
    chat_row: dict | None, exec_path: str, target: str, fresh: bool,
    permission_mode: str, client_type: str, compute: dict | None = None, cap: str = "",
) -> "AgentConfig | None":
    """The config of a session built as the person's own warm-up of the chat
    builds it (``build_agent_config``): their tools, accounts and prompt as
    stored now, at ``role``, on the chat's own place and engine, a task
    run's chat in the run's stored identity. None when the person is gone or
    has no engine to run it on (nothing starts). The placement guard and the
    agent-state floor raise as they do for a warm-up. ``compute`` is the
    compute machine the delivery took the slot on: the build prefers it.
    The person pays, as their own warm-up would: a resume of their cut turn
    is theirs (``chat_rebuild.nobody_typed``)."""
    from core.config.config_builder import build_agent_config
    from core.config.task_config_builder import rewarm_task_identity
    from services.engines import subscription_pool
    from storage.pg import run_db
    user = await run_db(task_store.get_user, user_sub) if user_sub else None
    if not user:
        logger.warning("Session rebuild skipped: no person to build it for "
                       "(agent=%s, session=%s)", agent, session_id[:8])
        return None
    task_identity = (await run_db(rewarm_task_identity, chat_id, agent)
                     if session_kind.is_task_chat_id(chat_id) else None)
    try:
        return await build_agent_config(
            agent_name=agent, user=user, user_sub=cast("str", user_sub), user_role=role,
            permission_mode=permission_mode, client_type=client_type, resume=not fresh,
            model=(chat_row or {}).get("model") or "", execution_path=exec_path,
            resume_handle="" if fresh else (chat_row or {}).get("codex_thread_id") or "",
            chat_id=chat_id, session_id=session_id, task_identity=task_identity,
            # The place the rung resolved: the layer and the config agree.
            pinned_target=target, compute_prefer=str((compute or {}).get("id") or ""),
            role_cap=cap,
        )
    except subscription_pool.NoSubscriptionError as e:
        logger.warning("Session rebuild skipped: no credentials (agent=%s, session=%s): %s",
                       agent, session_id[:8], e)
        return None


async def _wake_built_config(
    session_id: str, agent: str, *, user_sub: str | None, role: str, chat_id: str,
    chat_row: dict | None, exec_path: str, target: str, username: str, fresh: bool,
    permission_mode: str, client_type: str, woken: bool, compute: dict | None = None,
    cap: str = "",
) -> "AgentConfig | None":
    """The config of a session a delivery starts for whoever it names: the
    person on the delivery (their own tree on a personal chat, the agent
    scope on a Shared-only one) or nobody at ``role``. None when no
    credentials can pay for it (nothing starts)."""
    from core.config.task_config_builder import build_delivery_security_context
    from services.remote import machine_away
    from storage import remote_store
    from storage.pg import run_db
    # The placement of this (possibly remote) one-shot. `target` is already
    # resolved above (local | machine_id; offline returned earlier); the
    # object threads the display and the grants so a remote agent's device
    # MCPs aren't dropped from the resume config + prompt.
    try:
        _os_placement = await machine_away.settled_placement(target, user_sub, agent, compute=compute)
    except machine_away.MachineAway as e:
        # Still in its update past the wait: kept for later, as for a
        # machine that is offline.
        logger.info("Session rebuild skipped: %s (agent=%s, session=%s)", e, agent, session_id[:8])
        return None
    _os_browser = await run_db(remote_store.get_target_browser_settings, _os_placement)
    # Who the session is: the person on the delivery (their own tree on a
    # personal chat, the agent scope on a Shared-only one or in a chat the
    # agent works in as itself) or nobody.
    from core.session.visibility import lane_scope
    agents_work = bool(chat_row) and await run_db(lane_scope, chat_row) is not None
    vis = await run_db(_wake_visibility, agent, username, role, user_sub, agents_work=agents_work)
    # Close/reap dropped the session's security context (JWT-replay defense):
    # rebuilt for the resumed turn, or every hook fail-closes with "Session
    # is no longer active" and the callback runs tool-dead. The prompt's
    # identity sections are rendered from it.
    # The agent's tool limits for the session's kind, and a task kind's own
    # limit on the self-config tool (``tool_limits``).
    from services.mcp import mcp_registry, tool_limits
    task_kind = client_type != session_kind.DASHBOARD.name
    limits = await run_db(functools.partial(
        tool_limits.load, agent, tool_limits.governs_of(external=False, person=user_sub)))
    # In the engine's own format (Codex reads TOML), as every config builder
    # does, for the delivery's person at the session's mount scope: at agent
    # scope the MCP accounts are the agent's service bindings, at user scope
    # the person's own. All five values are kept: the credential environment
    # and the per-MCP secret bundles reach the session through its config.
    from core.session.session_manager import capabilities_for_path
    _mcp_format = capabilities_for_path(exec_path).mcp_config_format
    targets = await run_db(_wake_delegation_targets, agent, user_sub, role)
    # The resume of a shared chat the agent moved to its person's computer
    # carries what is that person's there, as the chat's own turn does.
    from core.config.config_builder import personal_machine_bundles, personal_owner_of
    from services.mcp import account_context
    _identity = await run_db(functools.partial(
        account_context.credential_identity, agent, user_sub,
        mount_scope=vis.mount_scope, role=role or ""))
    _agents_accounts = _identity.agents
    _owner = personal_owner_of(_os_placement, _agents_accounts, user_sub, _os_browser)
    _on_personal = _os_placement.user_paired and _agents_accounts
    # The chat's own choice of account per tool: a person's own chat's in
    # their own tree, a chat on the agent's accounts among the agent's own,
    # none for any other chat (``account_context.choice_scope``).
    # A run's wake reads the run's own choice (``chat_reload.schedule_for_run``).
    run_chat = client_type == session_kind.TASK.name
    choice_scope = ""
    if chat_id and (user_sub or not vis.mount_username):
        choice_scope = await run_db(functools.partial(
            account_context.choice_scope, chat_id, mount_scope=vis.mount_scope, role=role or "",
            task=run_chat))
    choices: dict[str, str] = {}
    if choice_scope:
        choices = await run_db(functools.partial(
            account_context.session_choices, chat_id, user_sub or "",
            mount_scope=vis.mount_scope, role=role or "", task=run_chat))
    # A run's chat whose run a vendor's event started: the source on its row.
    pin = await run_db(functools.partial(account_context.run_pin, chat_id, agent, _identity))
    choices, withheld = account_context.pinned_build(pin, choices)
    mcp_config, flat_env, excluded, secret_bundles, bash_env_keys = await asyncio.to_thread(
        functools.partial(
            _wake_mcp_build, agent, user_sub, username=username, role=role, vis=vis,
            chat_id=chat_id, where=_os_placement, browser=_os_browser,
            mcp_format=_mcp_format, session_id=session_id, targets=targets, kind=client_type,
            personal_owner=_owner if _on_personal else None,
            account_choices=choices, limits=limits, withheld=withheld,
        ))
    secret_bundles = personal_machine_bundles(secret_bundles or {}, _os_placement,
                                              _agents_accounts, agent, who="wake", owner=_owner)
    limit_pairs = manager_pairs = tool_limits.grants(limits, [
        m for m in (await run_db(mcp_registry.get_agent_mcps, agent, placement=_os_placement) or [])
        if m.name not in (excluded or {})])
    if task_kind:
        limit_pairs = tool_limits.merged(limit_pairs, tool_limits.TASK_SESSION_LIMIT)
    # After the MCP build: the context carries the limits of the servers
    # that attached.
    oneshot_security = await build_delivery_security_context(
        agent, user_sub=user_sub, role=role, target=target, compute=compute or None,
        tool_limits=limit_pairs, role_cap=cap, agents_work=agents_work,
    )
    contexts = await _wake_dynamic_contexts(
        agent, excluded or {}, user_sub=user_sub, role=role, targets=targets,
        where=_os_placement, account_choices=choices,
        # The switch is offered where the chat, or the run, chooses.
        switchable=bool(choice_scope),
        exec_path=exec_path, choice_scope=choice_scope, kind=client_type,
        accounts_sub=(_identity.sub or "") if agents_work else None,
        fixed=pin.fixed if pin is not None else ())
    agent_prompt = await asyncio.to_thread(functools.partial(
        _wake_prompt, agent, role=role, vis=vis, where=_os_placement, exec_path=exec_path,
        security=oneshot_security, excluded=excluded or {}, dynamic_contexts=contexts,
        kind=client_type, prompt_limits=manager_pairs, session_id=session_id,
    ))
    mcp_config, credential_env, multi_value_envs, token_minted_at = await asyncio.to_thread(
        functools.partial(
            _wake_credential_env, agent, session_id,
            user_sub=user_sub, role=role, vis=vis, where=_os_placement,
            mcp_config=mcp_config, flat_env=flat_env,
            bash_env_keys=bash_env_keys, mcp_format=_mcp_format,
            task_type=session_kind.TASK.name if task_kind else "", cap=cap,
        ),
    )
    # The SAME persistent config dir the session was built with (its mount:
    # the person's tree for a personal chat, else agent/workspace), on every
    # machine, as the chat builder resolves it: a compute machine's spawn is
    # prepared there and --resume finds its conversation there, and on a
    # paired computer (whose satellite owns its own copy of the config) the
    # folder still names the session's account key and its home.
    from core.sandbox.sandbox import ensure_persistent_agent_dir
    from core.sandbox.session_config_dir import session_home_for
    oneshot_claude_dir = str(await asyncio.to_thread(
        ensure_persistent_agent_dir, agent,
        execution_path=exec_path,
        username=vis.mount_username,
        scope=vis.mount_scope,
    ))
    home = session_home_for(oneshot_claude_dir, session_id, execution_path=exec_path, ctx=oneshot_security)
    # The chat's pinned model, else the agent's model for the chat's engine
    # (``get_cli_model`` on ``exec_path``, as the chat builder resolves it):
    # never empty, since an engine started with no model runs the vendor's
    # own default, and never the agent's default of another engine.
    _os_model = ((chat_row or {}).get("model")
                 or await run_db(config.get_cli_model, agent, layer=exec_path))
    # The resumed session draws on a subscription like every other spawn,
    # through the one owner (``core/config/spender.py``): a lane's chat pays
    # as its newest round, a task chat as its run, any other chat as the
    # person the delivery names (the sender pays on a Shared-only chat too,
    # as their own turn there does), the platform pool with nobody. The
    # layer binds the seat at start and the session's close releases it;
    # every exit of the spawn that starts nothing gives it back. Without
    # usable credentials nothing spawns (the wake is stored for the chat's
    # next turn, which fails visibly if it has none either).
    from core.config import spender
    from services.engines import subscription_pool
    from storage.agents import agent_store
    payer = await run_db(functools.partial(
        spender.chat_spender, chat_row or {"id": chat_id, "agent": agent}, user_sub or None, woken=woken))
    try:
        spent = await asyncio.to_thread(functools.partial(
            spender.spend_env, payer, exec_path,
            model=_os_model, agent_info=await run_db(agent_store.get_agent, agent),
            sticky_scope=subscription_pool.scope_key_for(target, oneshot_claude_dir, home),
            agent=agent))
    except subscription_pool.NoSubscriptionError as e:
        logger.warning(
            "Delegate one-shot delivery skipped: no credentials for the wake "
            "(agent=%s, session=%s): %s", agent, session_id[:8], e
        )
        return None
    subscription_id, sub_env = spent.subscription_id, spent.env
    return AgentConfig(
        agent_name=agent,
        user_sub=user_sub or "",
        system_prompt=agent_prompt or "",
        mcp_config_path=str(mcp_config) if mcp_config else "",
        credential_env=credential_env,
        mcp_secret_bundles=secret_bundles or {},
        excluded_mcps=frozenset(excluded or ()),
        multi_value_envs=multi_value_envs,
        permission_mode=permission_mode,
        client_type=client_type,
        resume=not fresh,
        security_context=oneshot_security,
        execution_target=target,
        execution_path=exec_path,
        sandbox_host_claude_dir=oneshot_claude_dir,
        session_home=home,
        model=_os_model,
        # The chat's own thread: without it a Codex resume starts a new one
        # (Claude resumes by the session id and stores none).
        resume_handle="" if fresh else (chat_row or {}).get("codex_thread_id") or "",
        token_minted_at=token_minted_at,
        extra_env=sub_env,
        subscription_id=subscription_id,
        subscription_user_sub=spent.bound_sub,
        account_choices=choices,
    )


async def _spawn_wake_session(
    layer: "ExecutionLayer", session_id: str, agent: str, result_prompt: str, *,
    user_sub: str | None, role: str, chat_id: str, chat_row: dict | None,
    exec_path: str, target: str, username: str, dead: dead_session.Settled, fresh: bool = False,
    permission_mode: str, client_type: str, build: str, compute: dict | None = None,
    driven_by: str = "", cap: str = "", opened=None,
) -> tuple[bool, str | None]:
    """Build the resumed session's config and start it (headless, or the
    chat's own terminal). Returns whether a session was started and the rung's
    answer; after a start the session's lifecycle owns the slot. ``dead``:
    what was settled about the chat's session (``dead_session``), retired
    right before a resume of it, with nothing between the last look at who
    has the chat and that, so a wake that gives way touched nothing. Raises
    ``SessionCameBack`` when it runs again. With ``fresh`` the session starts
    fresh under ``session_id`` and runs the wake through the fresh-spawn rung
    (``wake_fresh``), which retires it under the chat's claim.
    ``permission_mode``, ``client_type`` and ``build`` as
    ``_deliver_via_oneshot`` takes them, with no default
    (``chat_rebuild.CHAT_OWN_MODE``: the chat's mode read now): ``build`` picks the
    builder (``core/session/chat_rebuild.py``), and everything after the
    config is the same for both. ``opened``: the wake's start in flight, over
    once its session is."""
    from core.config.config_builder import release_config_seat
    from core.events.common_events import TEXT
    from core.session import chat_rebuild
    from storage.pg import run_db
    if permission_mode == chat_rebuild.CHAT_OWN_MODE:
        # A wake of a person's chat runs in the chat's mode as it is now,
        # after the slot's wait: a mode lowered meanwhile is the one taken.
        fresh_row = await run_db(task_store.get_chat, chat_id) if chat_id else None
        if not fresh_row:
            return False, None
        chat_row = fresh_row
        permission_mode = await run_db(chat_rebuild.own_mode, fresh_row)
    if build == chat_rebuild.AS_CHAT:
        oneshot_cfg = await _chat_built_config(
            session_id, agent, user_sub=user_sub, role=role, chat_id=chat_id,
            chat_row=chat_row, exec_path=exec_path, target=target, fresh=fresh,
            permission_mode=permission_mode, client_type=client_type, cap=cap,
            **({"compute": compute} if compute else {}))
    else:
        # Who pays reads the gate's own rule: a key's message is its
        # person's, anything else built as a wake is nobody's typing, which
        # a lane's chat pays as its newest round.
        oneshot_cfg = await _wake_built_config(
            session_id, agent, user_sub=user_sub, role=role, chat_id=chat_id,
            chat_row=chat_row, exec_path=exec_path, target=target, username=username,
            fresh=fresh, permission_mode=permission_mode, client_type=client_type,
            woken=chat_rebuild.nobody_typed(driven_by, build), cap=cap,
            **({"compute": compute} if compute else {}))
    if oneshot_cfg is None:
        return False, None
    # A chat pinned interactive gets its wake in ITS OWN MODE: re-warm the
    # terminal session, inject the result, await the orchestrator's turn,
    # close (unless a viewer attached meanwhile). The headless echo below
    # would run the wake invisibly outside the terminal the chat lives in
    # (previously: "interactive resume/delegation is future work"). On any
    # failure return None — the caller's path="none" stores the wake for
    # durable replay at the chat's next warmup.
    from core import execution_mode as _exec_mode
    # Until the layer binds the seat at start (or the re-warm takes it over),
    # every exit gives it back: a superseded wake, a raise, a cancel.
    handed_over = False
    try:
        if _wake_superseded(session_id, chat_id):
            logger.info(
                "Delegate one-shot delivery deferred (superseded): session=%s, "
                "chat=%s",
                session_id[:8], chat_id[:8] if chat_id else '-'
            )
            return False, None
        interactive = bool(chat_row) and await run_db(functools.partial(
            _exec_mode.is_interactive, chat_override=cast("dict", chat_row).get("execution_mode") or None,
        ))
        if interactive and fresh:
            return False, None   # a terminal chat's fresh start is its next warmup's
        if not fresh and (await dead_session.retire(dead)).alive:
            raise dead_session.SessionCameBack(session_id)
        if interactive:
            # The re-warm owns the seat from here: a failed one closes any
            # terminal it started (the close releases) and returns the seat
            # of one it never started.
            handed_over = True
            out = await _rewarm_interactive_and_wake(
                layer, session_id, agent, result_prompt,
                chat_id=chat_id, base_cfg=oneshot_cfg, chat_row=cast("dict", chat_row),  # interactive needs a row
                ends_with_turn=_ends_with_its_turn(build, chat_row), opened=opened,
            )
            return out is not None, out
        await layer.start_session(session_id, oneshot_cfg)
        session_closing.end(opened)
        handed_over = True
        if build == chat_rebuild.AS_CHAT and user_sub:
            # The per-turn time line reads the session's zone, and no
            # client is here to send one: the person's last known.
            from core.session.session_state import get_user_tz, set_session_user_tz
            zone = get_user_tz(user_sub)
            if zone:
                set_session_user_tz(session_id, zone)
    finally:
        if not handed_over:
            release_config_seat(session_id, oneshot_cfg)
    if fresh or chat_id:
        try:
            if fresh:
                answer = await wake_fresh.run_echo(
                    layer, session_id, dead, chat_id, agent, result_prompt,
                    person=user_sub or "", source=driven_by)
            else:
                answer = await _run_echo_turn_pumped(
                    layer, session_id, chat_id, agent, result_prompt, person=user_sub or "",
                    source=driven_by,
                )
        finally:
            # Background work the turn started keeps the session, as a chat's
            # own turn keeps it: the reaper spares it while the work runs.
            from core.session import background_leash
            if (_ends_with_its_turn(build, chat_row)
                    and not background_leash.holds_session(session_id)):
                await layer.close_session(session_id)
        return True, answer
    parts: list[str] = []
    async with layer.session_lock(session_id):
        async for event in layer.send_message(session_id, result_prompt):
            if event.type == TEXT:
                content = event.data.get("content", "")
                if content:
                    parts.append(content)
    return True, "".join(parts) if parts else ""


def _woken_turn_over(isess) -> bool:
    """The woken turn ended by the terminal's own facts: its turn is closed
    and no question parks it. A turn that ends inside the minimum turn age
    never calls back (``_maybe_fire_turn_complete``), so the wait reads this."""
    return not isess.turn_open and not isess.question_parked


async def _end_woken_terminal(session_id: str, isess) -> None:
    """Close a terminal a wake built for nobody, unless the work its turn
    started runs on: the reaper spares it then, as for a chat's own turn, and
    it stays read-only to everyone (``runs_for_nobody``)."""
    from core.session import interactive_registry, interactive_session
    if interactive_registry.background_reported(isess):
        logger.info("Delegate wake turn complete: session=%s keeps its background work, "
                    "left to the idle reaper", session_id[:8])
        return
    await interactive_session.close_session(session_id, reason="wake_turn_done")


def _ends_with_its_turn(build: str, chat_row: dict | None) -> bool:
    """A session a wake builds the unattended way on the agent's shared chat,
    which people open: it closes when its wake's turn ends, so a person's
    next message warms their own session."""
    from core.session import chat_rebuild
    from core.session.visibility import is_shared_chat_owner
    return build == chat_rebuild.AS_WAKE and is_shared_chat_owner((chat_row or {}).get("user_sub"))


def _arm_chat_queue(chat_id: str) -> None:
    from core.events import input_queue
    if input_queue.peek(chat_id):
        input_queue.arm(chat_id)


# Turn-open verification window for interactive wakes: covers CLI spawn →
# readiness gate → paste flush → one transcript-tail poll of lag. Two windows
# run back to back (initial submit, then the bare-Enter nudge).
_WAKE_TURN_OPEN_S = 45.0


async def _wait_turn_open(isess, timeout: float) -> bool:
    """Poll until the session's transcript-derived turn-open flag flips."""
    waited = 0.0
    while waited < timeout:
        if isess.turn_open:
            return True
        if not isess.alive:
            return False
        await asyncio.sleep(1.0)
        waited += 1.0
    return bool(isess.turn_open)


#: How long a woken terminal's turn waits on the question its engine asked
#: on screen (the hook handed the call to it, nothing ran since) before its
#: person is told.
_WAKE_QUIET_S = 60.0
#: How often the re-warm looks at its woken turn.
_WAKE_POLL_S = 5.0


def _waits_on_person(isess) -> bool:
    """A woken terminal's turn that stopped at the engine's own question:
    open, nobody viewing, the question its last hook and ``_WAKE_QUIET_S``
    old. The screen is no signal: the engine redraws it while it asks."""
    import time

    from core.session.session_state import terminal_ask_since
    if not isess.turn_open or isess.has_viewer:
        return False
    asked = terminal_ask_since(isess.session_id)
    return bool(asked) and time.monotonic() - asked >= _WAKE_QUIET_S


async def _rewarm_interactive_and_wake(
    layer, session_id: str, agent: str, result_prompt: str,
    *, chat_id: str, base_cfg, chat_row: dict, ends_with_turn: bool = False, opened=None,
) -> str | None:
    """Re-warm a DEAD interactive-pinned chat and inject the delegate wake.

    The interactive sibling of the headless one-shot: resume the chat's
    session as a PTY (``interactive=True``, chat-bound, the chat's own
    permission mode + baked TUI theme), submit the wake with the settle
    Enter, VERIFY the turn opened (transcript-derived — an unverified submit
    silently loses the payload), await the orchestrator's continuation turn
    (``interactive._run_interactive_task`` shape: turn-end callback + liveness poll + max
    backstop), then leave the terminal to the idle reaper so a user opening
    the chat shortly after still attaches to it. The chat-bound tailer
    persists the whole exchange to chat history as it runs.

    A ``warmup_registry`` entry brackets the spawn so a racing delivery's
    ``_oneshot_blocked`` defers to this re-warm and a dashboard opening the
    chat mid-wake attaches instead of double-spawning.

    Returns "" on success (the tailer persisted the turn — no echo row to
    save) or None on any failure (the caller stores the wake for durable
    replay)."""
    from core.config.config_builder import release_config_seat
    from core.session import interactive_session, warmup_registry

    cfg = base_cfg
    cfg.interactive = True
    # The chat binding is LOAD-BEARING: the InteractiveSession registers with
    # cfg.chat_id, and transcript tailing → chat_messages, the turn-open /
    # turn-complete signals, the streaming-status broadcasts AND the
    # dashboard's pty_attach chat guard all gate on it. Without it the wake
    # turn runs invisibly and unpersisted, and an open chat refuses to attach
    # to the live terminal (the original wake-recovery shipped that way).
    cfg.chat_id = chat_id
    # The wake turn keeps base_cfg's mode: the chat's own on a person's chat
    # (a step its mode asks about waits on the terminal's question, and the
    # person is told once, below), the unattended word on any other.
    cfg.interactive_theme = chat_row.get("tui_theme") or ""

    registered = False
    spawned = False
    try:
        try:
            await warmup_registry.register(chat_id, cfg.user_sub or "", agent)
            registered = True
        except RuntimeError:
            pass  # registry is an optimization, never a spawn blocker

        await layer.start_session(session_id, cfg)
        session_closing.end(opened)
        spawned = True
        isess = interactive_session.get(session_id)
        if isess is None:
            logger.warning(
                "Delegate interactive re-warm: no PTY registered for "
                "session=%s (chat=%s)", session_id[:8], chat_id[:8]
            )
            # A terminal that ended gave its seat and slot back by its close.
            from core.session import session_manager
            session_manager.release_unheld(session_id)
            return None

        done = asyncio.Event()
        isess.on_turn_complete = lambda _msg: done.set()
        isess.chat_terminal_rewarmed = True
        # Cold wake prompt: buffered behind the readiness gate, flushed with
        # the settle Enter (large pastes were losing the fixed-gap Enter). Its
        # row is the ladder's (the result's or the wake's event row), so the
        # text is noted first and the transcript tailer writes no person's
        # row for it; a write that did not happen takes the note back.
        from core.session.transcript_tool_events import (
            drop_sent_prompt,
            note_sent_prompt,
        )
        note_sent_prompt(chat_id, result_prompt, owner=session_id)
        if not isess.submit_prompt(result_prompt, settle=True):
            drop_sent_prompt(chat_id, result_prompt, owner=session_id)
        else:
            # The terminal holds the wake from here, whatever ends this wait:
            # the delivery's take is marked with no await between.
            from services.scheduler.wake_take import _took
            _took()
        logger.info(
            "Delegate wake re-warmed interactive: session=%s, "
            "chat=%s, agent=%s", session_id[:8], chat_id[:8], agent
        )
        if registered:
            # Spawn is live — release the registry so the queued-prompt drain
            # and dashboard attach gates stop deferring to it, and what a
            # person sent while it got ready goes out (input_queue).
            await warmup_registry.unregister(chat_id)
            registered = False
            _arm_chat_queue(chat_id)

        # Verify the turn actually OPENED before counting the wake delivered.
        # turn_open is transcript-derived (both CLIs write the user line at
        # submit), so a paste that never submitted leaves it False while the
        # PTY idles — previously that "delivery" silently lost the payload.
        # One bare-Enter nudge covers a paste that ate its settle Enter.
        if not await _wait_turn_open(isess, _WAKE_TURN_OPEN_S):
            # The nudge never answers the terminal's own question.
            if isess.alive and not isess.dialog_gate():
                isess.submit_prompt("", settle=True)
            if not await _wait_turn_open(isess, _WAKE_TURN_OPEN_S):
                logger.warning(
                    "Delegate wake never opened a turn (paste lost?): "
                    "session=%s, chat=%s — storing "
                    "for durable replay", session_id[:8], chat_id[:8]
                )
                if isess.alive and not isess.has_viewer:
                    await interactive_session.close_session(
                        session_id, reason="delegate_wake_unsubmitted",
                    )
                return None

        waited = 0.0
        _STEP = _WAKE_POLL_S
        told = False
        over_polls = 0
        while True:
            try:
                await asyncio.wait_for(done.wait(), timeout=_STEP)
                break  # orchestrator's continuation turn completed
            except asyncio.TimeoutError:
                if isess.has_viewer:
                    told = False  # a later question after the person left is told again
                if not told and _waits_on_person(isess):
                    told = True
                    from services.scheduler.lanes import tell_chat_waits
                    await tell_chat_waits(agent, chat_id, cfg.user_sub or "", chat_row)
                if not isess.alive:
                    logger.warning(
                        "Delegate wake interactive session died mid-turn: "
                        "session=%s (chat=%s)",
                        session_id[:8], chat_id[:8]
                    )
                    # The turn opened; the tailer persisted whatever ran.
                    # Treat as delivered — a re-store would double-wake.
                    return ""
                # Two looks in a row with the turn over: it ended without a
                # callback (a turn faster than the minimum turn age).
                over_polls = over_polls + 1 if _woken_turn_over(isess) else 0
                if over_polls >= 2:
                    break
                waited += _STEP
                if waited >= interactive.INTERACTIVE_TASK_MAX_S:
                    logger.warning(
                        "Delegate wake turn exceeded %ss "
                        "backstop: session=%s — leaving session to "
                        "the idle reaper", int(interactive.INTERACTIVE_TASK_MAX_S), session_id[:8]
                    )
                    if ends_with_turn:
                        await _end_woken_terminal(session_id, isess)
                    return ""

        # Turn done. A person's chat keeps the terminal ALIVE: the idle reaper
        # owns its end, and a user opening the chat within the idle window
        # attaches to the real terminal with the wake turn on screen.
        if ends_with_turn:
            # Built for nobody on a chat people open: it ends with its turn,
            # whoever watches (``_ends_with_its_turn``).
            await _end_woken_terminal(session_id, isess)
            return ""
        logger.info(
            "Delegate wake turn complete: session=%s, "
            "viewer=%s — terminal left "
            "to the idle reaper", session_id[:8], 'yes' if isess.has_viewer else 'no'
        )
        return ""
    except (asyncio.CancelledError, dead_session.SessionHeld):
        # Cancelled before the terminal started, or declined for another
        # door's record of the id (the caller delivers to that one): the seat
        # the config holds goes back (a started terminal's close releases
        # its own).
        if not spawned:
            release_config_seat(session_id, cfg)
        raise
    except Exception:
        logger.exception(
            "Delegate interactive re-warm failed: session=%s, "
            "chat=%s", session_id[:8], chat_id[:8]
        )
        if spawned:
            try:
                isess = interactive_session.get(session_id)
                if isess is not None and not isess.has_viewer:
                    await interactive_session.close_session(
                        session_id, reason="delegate_wake_failed",
                    )
            except Exception:  # noqa: BLE001  # closing a re-warmed terminal nobody watches after a failed wake
                pass
        else:
            # Nothing started: the seat the config holds goes back.
            release_config_seat(session_id, cfg)
        return None
    finally:
        if registered:
            with contextlib.suppress(Exception):
                await warmup_registry.unregister(chat_id)
            _arm_chat_queue(chat_id)


async def _deliver_via_persistent(
    session_id: str, agent: str, result_prompt: str,
    *, user_sub: str | None = None, role: str, chat_id: str = "", driven_by: str = "",
) -> str | None:
    """Path A/B: Use alive persistent session. ``driven_by``: what started
    the turn (``rebuild_and_resume``'s source), for the pump that runs it.

    With a delegating chat the echo turn runs through a headless pump (see
    ``_run_echo_turn_pumped``) and returns "" — the pump persisted it.
    Chat-less deliveries keep the direct collection so the caller can save the
    response as a pending result. None = this rung could not deliver."""
    from core.events.common_events import TEXT
    from core.session import session_state as _state
    from storage.pg import run_db
    if drain.holding():
        # A planned stop holds new turns: the caller stores the wake, and
        # the boot (or the drain's resume) delivers it.
        return None
    chat_row = await run_db(task_store.get_chat, chat_id) if chat_id else None
    if chat_row and user_sub:
        # The placement lock: a live session on another person's computer
        # is never driven for this person. The next rung's spawn meets the
        # guard and the wake is kept for the chat's next turn.
        from services.remote import chat_move
        if await run_db(chat_move.lock_sentence, chat_row, user_sub):
            return None
    pin = await run_db(_chat_pin, chat_row if user_sub else None, user_sub)
    # The CHAT's engine, as the next rung reads it: asked of the agent's
    # default, a chat on its other engine has no live session to find.
    try:
        from core.session.session_manager import layer_for_chat
        layer = layer_for_chat(agent, {**(chat_row or {}), "execution_target": pin},
                               user_sub=user_sub, role=role)
    except RuntimeError:
        # Resolved remote target offline / disabled — session unreachable here.
        return None
    if not await layer.is_session_alive(session_id):
        return None
    try:
        # Update last_active so this session stays "most recent" for the agent.
        # Without this, task sessions could have a more recent timestamp and
        # /v1/session/current would return the wrong session during re-delegation.
        if session_id in _state._sessions:
            _state._sessions[session_id]["last_active"] = datetime.now(timezone.utc).isoformat()
            _state._save_sessions()
        if chat_id:
            return await _run_echo_turn_pumped(
                layer, session_id, chat_id, agent, result_prompt, person=user_sub or "",
                source=driven_by,
            )
        parts: list[str] = []
        async with layer.session_lock(session_id):
            async for event in layer.send_message(session_id, result_prompt):
                if event.type == TEXT:
                    content = event.data.get("content", "")
                    if content:
                        parts.append(content)
        return "".join(parts) if parts else ""
    except asyncio.TimeoutError:
        # Lock held too long — session may be stuck but don't close it
        return None
    except Exception:  # noqa: BLE001  # a failed persistent delivery falls through to the next rung
        # Session broken (BrokenPipeError, OSError, RuntimeError, etc.)
        await layer.close_session(session_id)
        return None


async def _deliver_via_oneshot(
    session_id: str, agent: str, result_prompt: str,
    *, user_sub: str | None = None, role: str, chat_id: str = "",
    permission_mode: str, client_type: str, build: str,
    fresh_without_session: bool = False, driven_by: str = "", cap: str = "",
) -> str | None:
    """Path C: Dead session, use one-shot --resume via execution layer.

    With a delegating chat the resumed turn runs through a headless pump (see
    ``_run_echo_turn_pumped``) and returns "" — the pump persisted it.
    Chat-less deliveries keep the direct collection so the caller can save the
    response as a pending result. The spawn takes a slot of the admission
    budget first (``concurrency.reserve_background``); None when the wake
    waited out its turn or gave way to a person on the chat.

    The mode, the kind and the builder of the session it starts are the
    caller's words (``core/session/chat_rebuild.py``), with no default: a
    wake names the unattended mode and no client kind, the platform's resume
    after the agent's own move the chat's own mode and kind
    (``permission_mode``, ``client_type``: the hook judges the turn as the
    chat's), and ``build`` the builder (``chat_rebuild.AS_WAKE``, or
    ``AS_CHAT`` for what the person's own warm-up builds, at the role the
    dashboard reads for them). ``fresh_without_session`` opts in to a fresh
    start for a chat with no session at all (a summarised move, nothing to
    probe). A
    terminal a wake re-warms notes the prompt it types, so the transcript
    tailer writes no person's row for it (the row is the ladder's)."""
    from core.session import session_state as _state
    from core.session.session_manager import get_execution_layer, resolve_execution_path
    from services.remote import remote_status
    from storage.pg import run_db

    if drain.holding():
        return None
    # Update last_active upfront so concurrent lookups (e.g. delegate_task
    # calling /v1/session/current during the resumed session) see this session
    # as most recent before the layer sends the message.
    if session_id in _state._sessions:
        _state._sessions[session_id]["last_active"] = datetime.now(timezone.utc).isoformat()
        _state._save_sessions()
    # Resolve the target once so the layer and the config agree — a bare
    # resolve would default the config target to "local" and the remote layer
    # would reject the start (RemoteExecutionLayer called with local target).
    # The CHAT's pinned layer beats the agent default: a wake for a chat on
    # the non-default layer (agent default codex, chat on claude) resolved
    # the wrong layer and always failed the resumability pre-check.
    _chat_row: dict | None = None
    chat_exec = ""
    live_ids: tuple[str, ...] = ()
    if chat_id:
        _chat_row = await asyncio.to_thread(task_store.get_chat, chat_id)
        chat_exec = (_chat_row or {}).get("execution_path") or ""
        from core.session.visibility import judged
        if _chat_row and await run_db(judged, _chat_row):
            # A judged chat's wake starts nothing beside a session that came
            # alive since its place was decided: it is kept for that turn.
            live_ids = tuple(dict.fromkeys(
                i for i in (session_id, _chat_row.get("session_id") or "") if i))
    exec_path = resolve_execution_path(agent, chat_exec)
    # An engine that runs on the platform's place alone is built there
    # whoever's chat it is, as its builders place it.
    pin = remote_status.engine_place(exec_path) or await run_db(functools.partial(
        _chat_pin, _chat_row, user_sub, as_chat=build == chat_rebuild.AS_CHAT))
    target = pin or (await run_db(functools.partial(
        remote_status.resolve_execution_target, agent, user_sub, role, updating_stands=True)))[0]
    if placement.is_offline_sentinel(target):
        logger.warning(
            "Delegate one-shot delivery skipped — agent '%s' remote target "
            "offline: session=%s", agent, session_id[:8]
        )
        return None
    # The compute machine serving the platform's place, read once for this
    # delivery: the slot, the layer and the session's config agree on it
    # (the builders take it as their ``prefer``). With none the wake is
    # kept for later, as for a machine that is offline.
    from services.remote import remote_status
    place = remote_status.chat_place(_chat_row)
    try:
        compute_row = await asyncio.to_thread(functools.partial(
            remote_status.compute_row_for, target, exec_path,
            prefer=place.machine, shared_folder=place.shared, agent=place.agent_for(agent)))
    except placement.NoComputeMachine:
        logger.warning(
            "Delegate one-shot delivery skipped: no compute machine serves "
            "agent '%s' now: session=%s", agent, session_id[:8]
        )
        return None
    built = placement.from_machine(placement.KIND_COMPUTE, compute_row) if compute_row else None
    layer = get_execution_layer(
        agent, execution_path=exec_path, user_sub=user_sub, role=role,
        execution_target=target, **({"placement_built": built} if built else {}),
    )
    # Resumability pre-check: if the session has no conversation file to
    # --resume, the oneshot would emit a "No conversation found" error that we'd
    # otherwise collect and save as the delegate's response. Skip instead — the
    # delegate_result event (saved by _do_deliver) already carries the output.
    username = (await run_db(task_store.get_username_by_sub, user_sub)) if user_sub else ""
    # The conversation lives in the session's MOUNT: a Shared-only chat's in
    # the agent scope even when a person is on the delivery.
    from core.session.visibility import lane_scope
    vis = await run_db(_wake_visibility, agent, username or "", role, user_sub,
                       agents_work=bool(_chat_row) and await run_db(lane_scope, _chat_row) is not None)
    from core.session.session_manager import capabilities_for_path
    thread = (_chat_row or {}).get("codex_thread_id") or ""
    settled, fresh = dead_session.Settled(session_id, dead_session.Outcome.RESUMABLE, layer, thread), False
    if fresh_without_session and chat_id and wake_fresh.applies_without_session(
            session_id, _chat_row):
        # No session to ask about anywhere (a summarised move): a fresh one
        # starts under a new id, the chat's pending seed riding ahead.
        settled = dead_session.Settled("", dead_session.Outcome.FRESH, None, thread)
        fresh, session_id = True, str(uuid.uuid4())
    elif not capabilities_for_path(exec_path).behaviour.rebuilds_history_from_db:
        # (an engine that rebuilds its history from the chat's rows resumes
        # under the same id with no file to ask about)
        try:
            settled = await dead_session.settle_dead(
                layer, session_id, agent=agent, username=vis.mount_username,
                budget_s=RESUME_PROBE_BUDGET_BACKGROUND_S, thread=thread)
        except ResumeUndecided:
            # The machine did not answer within the budget: this rung could not
            # deliver, and the caller stores the wake for the chat's next turn.
            logger.info(
                "Delegate one-shot delivery deferred — the machine of session %s did "
                "not answer the resume probe (agent=%s)", session_id[:8], agent
            )
            return None

    async def _on_the_live_one() -> str | None:
        """The session runs again: the wake goes to it once, and is kept when
        it took none. Kept at once where whom it acts for was judged before
        this rung: a judged chat's wake, a capped one, a key's message (which
        is not sent)."""
        logger.info("Delegate one-shot delivery: session %s came back", settled.session_id[:8])
        if live_ids or cap or driven_by in chat_rebuild.TYPED:
            return None
        return await _deliver_via_persistent(settled.session_id, agent, result_prompt, user_sub=user_sub,
                                             role=role, chat_id=chat_id, driven_by=driven_by)

    if settled.outcome is dead_session.Outcome.ALIVE:
        return await _on_the_live_one()
    if settled.outcome is dead_session.Outcome.FRESH and not fresh:
        if not (chat_id and wake_fresh.applies(session_id, target, _chat_row)):
            logger.info(
                "Delegate one-shot delivery skipped — session %s has no "
                "resumable conversation (agent=%s)", session_id[:8], agent
            )
            return None
        session_id, fresh = str(uuid.uuid4()), True
    # Reserve before anything is built for the spawn: on a full box the wake
    # waits here like a task (never taking the last slot a person needs) and
    # gives way to a person who opens the chat meanwhile. A wake that gives
    # up returns None: the caller stores it for the chat's next turn. The id is
    # in flight from here to the session's start: a close of it that still runs
    # is waited for, and leaves what this wake takes under it.
    opened = await session_closing.open_start(session_id)
    try:
        return await _reserve_and_spawn(
            opened, layer, session_id, agent, result_prompt, user_sub=user_sub, role=role, chat_id=chat_id,
            chat_row=_chat_row, exec_path=exec_path, target=target, built=built, compute_row=compute_row, pin=pin,
            vis=vis, username=username or "", dead=settled, fresh=fresh, live_ids=live_ids,
            permission_mode=permission_mode, client_type=client_type, build=build, driven_by=driven_by, cap=cap)
    except dead_session.SessionCameBack:
        pass
    finally:
        session_closing.end(opened)
    return await _on_the_live_one()


async def _reserve_and_spawn(
    opened, layer, session_id: str, agent: str, result_prompt: str,
    *, user_sub: str | None, role: str, chat_id: str, chat_row: dict | None, exec_path: str, target: str,
    built, compute_row: dict | None, pin: str, vis, username: str, dead: dead_session.Settled, fresh: bool,
    live_ids: tuple[str, ...], permission_mode: str, client_type: str, build: str, driven_by: str, cap: str,
) -> str | None:
    """``_deliver_via_oneshot`` from its reserve on."""
    from core import concurrency
    from core.session.visibility import SCOPE_USER
    from storage.pg import run_db
    state = await concurrency.reserve_background(
        session_id, target=placement.admission_target(target, built), execution_path=exec_path,
        timeout_s=config.ADMISSION_WAKE_WAIT_S,
        superseded=lambda: _wake_superseded(session_id, chat_id, live_ids=live_ids),
    )
    if state in ("superseded", "timeout"):
        logger.info(
            "Delegate one-shot delivery deferred (%s): session=%s, "
            "chat=%s",
            state, session_id[:8], chat_id[:8] if chat_id else '-'
        )
        return None
    reserved = state == "reserved"
    try:
        spawn_role = (await _role_after_wait(agent, user_sub, role, target, session_id,
                                             agent_state=SCOPE_USER not in vis.available_scopes,
                                             pinned=bool(pin), cap=cap)
                      if user_sub else role)
        if spawn_role is not None and build == chat_rebuild.AS_CHAT and driven_by in chat_rebuild.TYPED:
            # A key's message runs in the chat's mode as it is now, read
            # again after the slot's wait as the role is: a mode changed
            # meanwhile starts nothing, and the request is sent again.
            fresh_row = await run_db(task_store.get_chat, chat_id) if chat_id else None
            if not fresh_row or await run_db(chat_rebuild.chat_mode, fresh_row) != permission_mode:
                spawn_role = None
            else:
                chat_row = fresh_row
        started, response = False, None
        if spawn_role is not None:
            started, response = await _spawn_wake_session(
                layer, session_id, agent, result_prompt, user_sub=user_sub, role=spawn_role,
                chat_id=chat_id, chat_row=chat_row, exec_path=exec_path, target=target,
                username=username, dead=dead, fresh=fresh,
                permission_mode=permission_mode, client_type=client_type, build=build,
                driven_by=driven_by, cap=cap, opened=opened,
                **({"compute": compute_row} if compute_row else {}),
            )
    except BaseException:
        if reserved:
            _release_wake_slot(session_id, "" if fresh else chat_id)
        raise
    if not started and reserved:
        # A fresh id is this wake's alone: nobody else can have adopted it.
        _release_wake_slot(session_id, "" if fresh else chat_id)
    return response
