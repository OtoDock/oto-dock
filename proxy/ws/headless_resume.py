"""Headless dead-session resume — the connection-free twin of the dashboard's
``_resume_dead_session_for_chat`` funnel (ws/dashboard_warmup.py).

The dashboard heals a dead CLI process at its turn chokepoint, but that
helper is a ``DashboardConnection`` method: it adopts into the connection's
viewed attributes and reads the connection's user snapshot. Turn sources with
no dashboard connection — duplex voice utterances today, any future headless
dispatcher — need the same heal or they send into the corpse forever (the
soft-interrupt watchdog escalates to a hard abort on a slow satellite →
``cli_dead`` → every voice turn errors until the dashboard happens to run a
typed turn). This module rebuilds the spawn from the CHAT ROW + the DB user
row and funnels ``build_agent_config`` → ``start_session`` directly (the
ws/phone.py headless spawn precedent).

Contract mirrors the dashboard helper:
- The dead session is asked about and retired by ``core/session/dead_session``.
  One that came back raises its ``SessionCameBack``, with nothing mutated.
- Resumable → same session id, ``resume=True`` (CLI ``--resume`` reloads the
  on-disk history). Not resumable → fresh id, chat row repointed and flagged
  ``pending_history_seed`` so the next turn's seed chokepoint prepends the
  DB-history digest.
- The chat's pinned ``execution_target`` drives the rebuild, so a remote
  session resumes on its own machine (or hard-fails if that machine is
  offline — never a silent migration off the workspace).

Scope (v1): HEADLESS sessions only. An interactive-mode chat raises
``ResumeUnavailable`` — a PTY respawn needs the dashboard's streaming
consumers (theme, WS tail), and the duplex interactive path feeds from rows
of a session the dashboard owns.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from dataclasses import dataclass

import config
from auth.providers import acting_role_of
from core import placement
from core.config.config_builder import (
    build_agent_config,
    release_config_seat,
)
from core.config.task_config_builder import rewarm_task_identity
from core.events import chat_writer
from core.execution_layer import ASK_MODE, ExecutionLayer
from core.session import (
    dead_session,
    interactive_session,
    session_closing,
    session_kind,
)
from core.session.resume_probe import RESUME_PROBE_BUDGET_INLINE_S, ResumeUndecided
from core.session.session_manager import get_execution_layer, resolve_execution_path
from core.session.session_state import (
    get_user_tz,
    set_session_user_tz,
)
from storage import database as task_store

# Pure helpers of ws/dashboard_session_rules.py, through ws.dashboard (an
# intra-unit import).
from ws.dashboard import (
    _resolve_session_interactive,
    _resume_username_for_chat,
    _rewarm_chat_allowed,
)
from ws.dashboard_chat_support import coerce_chat_mode

logger = logging.getLogger("otodock")


class ResumeUnavailable(RuntimeError):
    """The chat cannot be healed headless (interactive-mode chat, missing
    chat/user row, live PTY on the session id). Callers report and keep
    today's behavior — nothing was mutated."""


@dataclass
class HeadlessSpawn:
    session_id: str
    layer: ExecutionLayer
    # False = fresh session (no engine history; the chat row carries
    # pending_history_seed for the next turn's seed chokepoint).
    resumed: bool


async def resume_dead_session_headless(
    chat_id: str, dead_sid: str, layer_for_chat: ExecutionLayer, *,
    user_sub: str,
) -> HeadlessSpawn:
    """Re-warm dead session ``dead_sid`` for ``chat_id``, headless.

    Agent / model / exec-path / pinned target resolve from the CHAT ROW,
    identity from the DB user row for ``user_sub``. Raises
    ``ResumeUnavailable`` when healing is out of scope (see module doc) and
    propagates spawn failures for the caller to report.

    A person is on the line, so the heal registers as a person opening the
    chat (a warm-up entry, as the dashboard's warm-up has): a background
    wake still waiting for its slot gives way to it and is stored for the
    chat's next turn, so the one-shot wait below is not spent behind it.
    """
    from core.session import warmup_registry
    entry = await warmup_registry.register_new(chat_id, user_sub, "") if chat_id else None
    try:
        return await _resume(chat_id, dead_sid, layer_for_chat, user_sub=user_sub)
    finally:
        if entry is not None and warmup_registry.get(chat_id) is entry:
            await warmup_registry.unregister(chat_id)
            # What a person sent while it was getting ready goes out now.
            from core.events import input_queue
            if input_queue.peek(chat_id):
                input_queue.arm(chat_id)


async def _resume(chat_id: str, dead_sid: str, layer_for_chat: ExecutionLayer, *,
                  user_sub: str) -> HeadlessSpawn:
    """``resume_dead_session_headless`` while the chat reads as opened."""
    chat = await asyncio.to_thread(task_store.get_chat, chat_id) if chat_id else None
    if not chat:
        raise ResumeUnavailable("chat_not_found")
    agent = chat.get("agent") or ""
    if not agent:
        raise ResumeUnavailable("chat_has_no_agent")
    user = await asyncio.to_thread(task_store.get_user, user_sub) if user_sub else None
    if not user:
        raise ResumeUnavailable("user_not_found")
    # Spawn-collision guard: a LIVE PTY on this id means the dashboard owns
    # it — never start a headless twin on the same session id.
    live_isess = interactive_session.get(dead_sid)
    if live_isess is not None and live_isess.alive:
        raise ResumeUnavailable("live_interactive_session")

    chat_model = chat.get("model") or ""
    exec_path = chat.get("execution_path") or ""
    # The stored mode as the chat's engine offers it (a Direct LLM chat
    # stored in Auto resumes in Ask, the row written), as the warm-up reads it.
    perm_mode = await coerce_chat_mode(
        chat_id, chat.get("permission_mode") or ASK_MODE, resolve_execution_path(agent, exec_path))
    pinned = chat.get("execution_target") or ""
    exec_mode = chat.get("execution_mode") or ""

    # A chat on a place this person may not use (a shared chat another person
    # moved to their computer) is never healed here: the person's own send
    # hands it over first (ws/dashboard_chat_move.py).
    from services.remote import chat_move
    _role = await asyncio.to_thread(acting_role_of, user_sub, agent, fallback_user=user)
    if await asyncio.to_thread(chat_move.placement_blocked, chat, user_sub, _role):
        raise ResumeUnavailable("placement")
    # The warm-up's own rule (the door admitted this person to the chat's
    # agent): another person's own chat is never started as them.
    if not _rewarm_chat_allowed(chat, chat_id, user_sub, [agent]):
        raise ResumeUnavailable("not_the_chats_person")

    # A one-shot wake still writing this chat's conversation file finishes
    # first (the dashboard warmup's rule): the heal never renders a
    # half-written turn or dual-writes the file. A person is on the line (the
    # duplex voice heal), so the probe waits the inline budget and a machine
    # that did not answer refuses the heal with nothing mutated: the caller
    # reads the sentinel as a failed heal, like the offline one.
    from storage.pg import run_db
    try:
        settled = await dead_session.settle_dead(
            layer_for_chat, dead_sid, agent=agent,
            username=await run_db(
                _resume_username_for_chat, chat_id, agent, user.get("username", "") or "",
            ),
            budget_s=RESUME_PROBE_BUDGET_INLINE_S, chat_id=chat_id, thread=chat.get("codex_thread_id") or "",
            oneshot_wait_s=dead_session.ONESHOT_WAIT_S)
    except ResumeUndecided:
        raise RuntimeError("session_machine_busy") from None
    retired = await dead_session.retire(settled)
    if retired.alive:
        raise dead_session.SessionCameBack(dead_sid)
    sid, can_resume = retired.session_id, retired.resume

    # One start in flight of the id over its build, its admission and its
    # start: a close of the id that still runs is waited for first.
    async with session_closing.opening(sid):
        effective_role = await run_db(acting_role_of, user_sub, agent, fallback_user=user)
        task_identity = (await run_db(rewarm_task_identity, chat_id, agent)
                         if session_kind.is_task_chat_id(chat_id) else None)
        agent_cfg = await build_agent_config(
            agent_name=agent, user=user, user_sub=user_sub,
            user_role=effective_role, permission_mode=perm_mode,
            client_type=session_kind.DASHBOARD.name, resume=can_resume, model=chat_model,
            execution_path=exec_path, chat_id=chat_id, session_id=sid,
            task_identity=task_identity, pinned_target=pinned,
        )
        # Every exit below abandons the spawn after the build acquired its pool
        # seat — give it back, or the counter drifts up one per refused heal.
        if placement.is_offline_sentinel(agent_cfg.execution_target):
            # Pinned remote machine offline with fallback disabled — surface it;
            # migrating the session off its workspace would be worse.
            release_config_seat(sid, agent_cfg)
            raise RuntimeError("session_machine_offline")
        if await run_db(_resolve_session_interactive, agent_cfg, exec_mode):
            # v1 scope guard — nothing mutated yet beyond prepare_resume, which
            # is what a refused dashboard resume does too.
            release_config_seat(sid, agent_cfg)
            raise ResumeUnavailable("interactive_chat")
        agent_cfg.interactive = False

        # Waits its turn in the admission queue like a new chat; a Direct-LLM
        # session reserves for its stdio MCPs.
        from core.concurrency import acquire_chat_slot
        _ctx = getattr(agent_cfg, "security_context", None)
        _built = placement.compute_of(getattr(_ctx, "placement", None) if _ctx is not None else None)
        adm = await acquire_chat_slot(sid, target=placement.admission_target(agent_cfg.execution_target, _built),
                                      execution_path=agent_cfg.execution_path,
                                      user_sub=user_sub,
                                      queue_wait_s=config.ADMISSION_QUEUE_WAIT_S,
                                      mcp_config_path=agent_cfg.mcp_config_path or "")
        if not adm:
            release_config_seat(sid, agent_cfg)
            raise RuntimeError(adm.user_message)

        resolved_layer = get_execution_layer(
            agent, execution_path=agent_cfg.execution_path or exec_path,
            user_sub=user_sub, role=effective_role,
            execution_target=agent_cfg.execution_target,
            **({"placement_built": _built} if _built else {}),
        )
        try:
            await resolved_layer.start_session(sid, agent_cfg)
        except Exception:
            session_closing.release_slot_unstarted(sid)
            release_config_seat(sid, agent_cfg)
            raise

    # Per-turn time injection needs the session's TZ; no client_info frame
    # exists on a headless heal, so seed from the user's last known TZ.
    tz = get_user_tz(user_sub)
    if tz:
        set_session_user_tz(sid, tz)
    if not pinned and not placement.is_offline_sentinel(agent_cfg.execution_target):
        await asyncio.to_thread(
            task_store.update_chat, chat_id,
            execution_target=agent_cfg.execution_target,
        )
    if not can_resume:
        await chat_writer.submit(
            chat_id, functools.partial(dead_session.write_fresh_row, chat_id, settled, sid),
            label="resume_failed_flag")
    logger.info(
        "headless_resume: chat %s session %s → %s (resumed=%s, target=%s)",
        chat_id[:8], dead_sid[:8], sid[:8], can_resume,
        agent_cfg.execution_target or placement.LOCAL,
    )
    return HeadlessSpawn(session_id=sid, layer=resolved_layer, resumed=can_resume)
