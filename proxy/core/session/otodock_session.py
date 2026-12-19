"""otodock-CLI — proxy-side orchestrator for satellite-initiated sessions.

A user runs ``otodock claude|codex`` on their remote machine. The satellite asks
the proxy (over its existing authenticated WS) to open a session — see
``satellite_connection.handle_message`` ``local_session_open``. This module is the
authoritative gate + builder for that request:

  1. Re-derive identity from the MACHINE binding (``remote_machines.registered_by``)
     — NEVER trust an identity hint in the frame (the frame is shaped by whoever
     reached the satellite's local socket, i.e. the OS user).
  2. Authorize: machine paired (user-paired, not admin-paired in v1), owner exists,
     owner has a role on the agent.
  3. Create the chat row (``origin='otodock'`` + the absolute ``work_cwd``) so the
     session surfaces on the owner's chat page and is resumable from there.
  4. Build the AgentConfig pinned to THIS machine, interactive, with the
     per-session allowed root = the cwd (config_builder), and drive the
     EXISTING remote interactive ``start_session`` (the satellite spawns the PTY).
  5. Exempt the session from the idle reaper while the local terminal is attached.

The actual terminal bytes flow satellite↔otodock over the local socket (the proxy
just brokers identity/chat/spawn); the transcript persists via the normal remote
transcript/rollout forwarding, and the dashboard can view/resume it like any
interactive chat.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid

import psycopg

from auth.providers import effective_role_of
from core import placement
from core.background import spawn
from core.permission_modes import (
    AUTO_REVIEW_MODE,
    entry_mode,
)
from core.session import session_closing, session_kind
from storage.agents.schema import DEFAULT_EXECUTION_PATH

logger = logging.getLogger(__name__)



def _allows_otodock_tui(execution_path: str) -> bool:
    """Only an engine with a native TUI makes sense for an otodock session —
    a capability question, not a valid-id one (an in-process engine is a
    perfectly valid id that has nothing to put under a PTY)."""
    from core.session.session_manager import get_layer_capabilities
    caps = get_layer_capabilities(execution_path)
    return bool(caps and caps.runtime.supports_interactive_pty)


class OtodockSessionError(Exception):
    """A user-surfaceable reason the local session could not be opened. The
    message is relayed verbatim to the otodock terminal (``local_session_error``)."""


#: A resume whose terminal a headless start of the chat's id, made while the
#: terminal started, declined (``SessionHeld``).
STARTED_ELSEWHERE = "This chat was just started somewhere else. Try again in a moment."

#: A resume of a chat whose reply still runs. A command whose program waits
#: says it waits and asks again; an older one prints it and stops.
TURN_RUNNING = "This chat is still answering in the dashboard. It can open here once the reply is done."

#: How long a turn's end keeps the chat for a command that waits and asks
#: again (each ask renews it): a command that stopped asking lets it go.
RESUME_HOLD_S = 5.0


class TurnRunning(OtodockSessionError):
    """A turn runs or starts on the chat: the named answer ``turn_running``.
    ``wait_s``: how long a command may wait for it in all, the turn's own
    ceiling."""

    def __init__(self) -> None:
        super().__init__(TURN_RUNNING)
        from core.session.state import liveness
        self.wait_s = liveness.turn_ceiling_now()


#: The timer that lets a waiting command's hold go, by chat.
_resume_holds: dict[str, asyncio.TimerHandle] = {}

#: The background work a command was warned of, by machine and chat.
_told_of_work: dict[tuple[str, str], object] = {}


def _hold_for(chat_id: str, person: str) -> None:
    """Keep the chat for ``person``'s command from its turn's end, while it
    asks again within ``RESUME_HOLD_S``."""
    from core.events import input_queue
    held = input_queue.claim_at_pump_end(chat_id, person)
    timer = _resume_holds.pop(chat_id, None)
    if timer is not None:
        timer.cancel()
    _resume_holds[chat_id] = asyncio.get_running_loop().call_later(
        RESUME_HOLD_S, _let_go, chat_id, held)


def _let_go(chat_id: str, held) -> None:
    from core.events import input_queue
    _resume_holds.pop(chat_id, None)
    input_queue.drop_end_claim(chat_id, held)


async def _work_rule(machine_id: str, chat: dict, person: str, role: str) -> None:
    """Another person's background work on the chat's idle session, which the
    close of that session would end: who may not end it waits, who may is
    warned once and runs the command again."""
    from core.session import turn_holder
    from storage.pg import run_db
    key = (machine_id, chat.get("id") or "")
    now = turn_holder.background_work(chat)
    if now is None:
        _told_of_work.pop(key, None)
        return
    found, said = await run_db(turn_holder.work_in_the_way, chat, now, person, role)
    if found is None:
        return
    if said:
        raise OtodockSessionError(turn_holder.work_refusal(found, person, role, resume=True))
    if _told_of_work.get(key) == now.token:
        del _told_of_work[key]
        return
    _told_of_work[key] = now.token
    raise OtodockSessionError(turn_holder.work_warning(found, resume=True))


async def _take_for_resume(machine_id: str, chat: dict, person: str, role: str, *, waits: bool) -> object | None:
    """The chat's claim for a resume, held to its terminal's insert so no turn
    starts in between. A live terminal of the chat is taken over as before:
    no claim. A turn that runs or starts answers ``TurnRunning``; a command
    that ``waits`` asks again, and the turn's end takes the claim for it
    first (``input_queue.claim_at_pump_end``)."""
    from core.events import input_queue
    from core.session import interactive_session, turn_holder
    cid = chat.get("id") or ""
    if interactive_session.find_live_for_chat(cid) is not None:
        return None
    await _work_rule(machine_id, chat, person, role)
    q = await input_queue.loaded(cid)
    timer = _resume_holds.pop(cid, None)
    if timer is not None:
        timer.cancel()
    token = input_queue.take_end_claim(cid, person)
    if token is None and turn_holder.live(chat) is None:
        token = q.try_claim()
    if token is not None and turn_holder.live(chat) is None:
        return token
    if token is not None:
        q.release(token)   # a turn that takes no claim started meanwhile
    if waits:
        _hold_for(cid, person)
    else:
        # Nothing is renewed for an ask that does not wait: its wait goes now.
        input_queue.give_up_end_claim(cid, person)
    raise TurnRunning()


def otodock_mode(word: str) -> str:
    """The chat mode a machine's ``otodock`` command asked for: the
    platform's word the satellite sends (Auto when the person named none)."""
    return entry_mode(word.strip() or AUTO_REVIEW_MODE)


async def _owner_for_machine(machine_id: str):
    """Resolve + validate the machine owner. Returns ``(machine, owner_sub, owner)``
    or raises :class:`OtodockSessionError` with a user-facing reason."""
    from storage import database as db, remote_store
    machine = await asyncio.to_thread(remote_store.get_remote_machine, machine_id)
    if not machine:
        raise OtodockSessionError("This machine is not paired with the platform.")
    if placement.machine_is_compute(machine):
        raise OtodockSessionError("A compute machine opens no session on its own request.")
    # The session runs as the machine's REGISTERED owner — for a user-paired
    # machine that's the user; for an admin-paired machine the admin who paired it
    # (i.e. the operator who set the machine up). Either is correct: access is
    # gated by the local socket's OS-level perms (0600, owned by the satellite's
    # OS user), so only someone with shell access to THIS machine can open it.
    # ``pairing_scope`` only governs file-sync fan-out, not who may start a local
    # interactive session. The owner-has-a-role-on-the-agent check still applies.
    owner_sub = machine.get("registered_by") or ""
    if not owner_sub:
        raise OtodockSessionError("This machine has no registered owner.")
    owner = await asyncio.to_thread(db.get_user, owner_sub)
    if not owner:
        raise OtodockSessionError("The machine owner's account no longer exists.")
    return machine, owner_sub, owner


def _model_for_path(agent: str, execution_path: str, requested: str) -> str:
    """The model an ``otodock`` session runs, read as a chat's: an explicit
    or resumed model as it runs today on its engine (``live_model_id``),
    kept when the engine offers it; else the agent's model for that engine
    (``get_cli_model``), which falls down the tiers from the engine's
    declared default. The machine's owner pays for it, so it is never the
    engine's first registry row, which is its dearest."""
    import config
    m = config.live_model_id((requested or "").strip(), execution_path)
    if m and execution_path in config.get_model_layers(m):
        return m
    try:
        return config.get_cli_model(agent, layer=execution_path)
    except (RuntimeError, psycopg.Error):
        return ""


async def _owner_role_for_agent(owner_sub: str, owner: dict, agent: str) -> str:
    """The owner's effective role on ``agent`` (admins → 'admin'); '' = no access."""
    from storage.agents import agent_store
    if not await asyncio.to_thread(agent_store.get_agent, agent):
        raise OtodockSessionError(f"The agent '{agent}' was not found.")
    return await asyncio.to_thread(effective_role_of, owner_sub, agent, fallback_user=owner)


def _chat_ids_with_messages(chat_ids: list) -> set:
    """The subset of ``chat_ids`` that have ≥1 chat_message (a real turn) — used to
    drop empty otodock sessions (no conversation → no transcript → not resumable)
    from the picker. One batched query."""
    if not chat_ids:
        return set()
    from storage.pg import get_conn
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT chat_id FROM chat_messages WHERE chat_id = ANY(%s)",
            (list(chat_ids),),
        ).fetchall()
    return {r["chat_id"] for r in rows}


async def list_local_sessions(machine_id: str, args: dict) -> dict:
    """otodock-CLI ``--resume``: the owner's recent resumable chats for an agent,
    filtered to the requested CLI. Returns ``{"chats": [...]}`` (most-recent first)."""
    from storage import database as db
    _machine, owner_sub, _owner = await _owner_for_machine(machine_id)
    agent = (args.get("agent") or "").strip()
    execution_path = (args.get("execution_path") or "").strip()
    if not agent:
        raise OtodockSessionError("Name an agent.")
    # The list asks what the open asks: no chat of an agent the owner has no
    # place on is listed, their own included.
    if not await _owner_role_for_agent(owner_sub, _owner, agent):
        raise OtodockSessionError(f"You do not have access to the agent '{agent}'.")
    # Scope-aware history owner — the SAME resolver the dashboard chat list uses
    # (api/agents/chats.py), so otodock sees the same chats: a personal agent → the
    # owner's own chats; a Shared-only (agent-scoped) agent → the ONE shared
    # history across every assigned user (e.g. an admin on an admin machine
    # resuming a chat another user started). Shared-only agents are blocked from
    # user-paired machines (see open_local_session), so on a user machine this
    # only ever yields the user's own chats.
    from core.session.visibility import chat_history_owner
    history_owner = await asyncio.to_thread(chat_history_owner, agent, owner_sub)
    chats = await asyncio.to_thread(db.list_chats, history_owner, agent, 80)
    # Keep every chat whose CLI session files actually live on THIS machine and is
    # loadable by `--resume` — REGARDLESS of whether it started via the otodock CLI
    # or the dashboard (any session that RAN here is resumable here):
    #  - ran on THIS machine (execution_target == machine_id). Platform ('local')
    #    / other-machine chats have their files elsewhere → DB-fallback (deferred).
    #  - has a persisted session_id (else `--resume` has no id to load).
    #  - matches the requested CLI.
    candidates = [
        c for c in chats
        if placement.runs_on(c.get("execution_target"), machine_id)
        and c.get("session_id")
        and (not execution_path or (c.get("execution_path") or "") == execution_path)
    ]
    # ...and has at least one real message (an empty session wrote no transcript →
    # `--resume` would 404). One batched count query.
    have_msgs = await asyncio.to_thread(
        _chat_ids_with_messages, [c["id"] for c in candidates]
    )
    out = []
    for c in candidates:
        if c["id"] not in have_msgs:
            continue
        out.append({
            "chat_id": c.get("id"),
            "title": c.get("title") or "",
            "updated_at": c.get("updated_at") or "",
            "origin": c.get("origin") or "dashboard",
            "work_cwd": c.get("work_cwd") or "",
        })
        if len(out) >= 20:
            break
    return {"chats": out}


async def _mark_attached_read(chat_id: str) -> None:
    """An otodock terminal is now attached to ``chat_id``: the attach replay
    just rendered the transcript — any answer pending unread included — on the
    local terminal, so clear the unread marker + sidebar dot under the chat's
    history-owner identity (the chat row's user_sub carries it already).
    Best-effort: never blocks the open."""
    from services.notifications import notification_manager
    from storage import database as db
    try:
        chat = await asyncio.to_thread(db.get_chat, chat_id)
        owner = (chat or {}).get("user_sub") or ""
        if not owner:
            return
        await asyncio.to_thread(db.mark_chat_read, chat_id, owner)
        notification_manager.broadcast_chat_read(
            owner, chat_id, agent=(chat or {}).get("agent") or "",
        )
    except Exception:
        logger.exception("otodock attach: mark-read failed for chat %s", chat_id[:8])


async def open_local_session(machine_id: str, args: dict) -> dict:
    """Open (or resume) an interactive session requested by an `otodock` CLI on
    ``machine_id``. Returns ``{"session_id", "chat_id"}`` on success. Raises
    :class:`OtodockSessionError` with a user-facing reason on any authz/validation
    failure (the caller relays it). Other exceptions bubble as internal errors."""
    from core.session import interactive_session
    from storage import database as db

    model = (args.get("model") or "").strip()
    perm_mode = otodock_mode(args.get("mode") or "")
    resume_chat_id = (args.get("resume_chat_id") or "").strip()
    # The local otodock terminal forwards its $TERM so the remote PTY renders to
    # match it; empty → the satellite keeps its xterm-256color default.
    term = (args.get("term") or "").strip()

    _machine, owner_sub, owner = await _owner_for_machine(machine_id)

    if resume_chat_id:
        # --- RESUME an existing chat (identity-checked) ----------------------
        chat = await asyncio.to_thread(db.get_chat, resume_chat_id)
        # Identity check against the SAME scope-aware owner the --resume picker
        # listed under (visibility.chat_history_owner): a Shared-only agent's
        # chats live under the synthetic agent::{slug} owner, not the human's
        # sub — comparing against the human made every Shared-only resume fail
        # with "not found".
        resume_owner = None
        if chat:
            from core.session.visibility import chat_history_owner
            resume_owner = await asyncio.to_thread(
                chat_history_owner, chat.get("agent") or "", owner_sub,
            )
        if not chat or chat.get("user_sub") != resume_owner:
            raise OtodockSessionError("That chat was not found.")
        # Its CLI session files must live on THIS machine — otherwise pinning the
        # resume here would force-spawn elsewhere's session on this satellite (and
        # `--resume` would 404). Resume an off-machine chat from the dashboard.
        if not placement.runs_on(chat.get("execution_target"), machine_id):
            raise OtodockSessionError(
                "That chat did not run on this machine, so resume it from the dashboard."
            )
        if (_machine.get("pairing_scope") or "") == placement.PAIRING_USER:
            from services.remote import chat_targets
            if await asyncio.to_thread(chat_targets.agent_started, chat):
                raise OtodockSessionError(chat_targets.AGENTS_OWN_WORK)
        agent = chat.get("agent") or ""
        execution_path = chat.get("execution_path") or DEFAULT_EXECUTION_PATH
        chat_id = resume_chat_id
        session_id = chat.get("session_id") or str(uuid.uuid4())
        resume_handle = chat.get("codex_thread_id") or ""
        model = chat.get("model") or model  # continue with the chat's model
        resume = True
        work_cwd_for_build = ""  # build_agent_config recovers it from the chat row
        created_chat = False
    else:
        # --- FRESH session in the given folder -------------------------------
        agent = (args.get("agent") or "").strip()
        execution_path = (args.get("execution_path") or DEFAULT_EXECUTION_PATH).strip()
        work_cwd = (args.get("cwd") or "").strip()
        if not work_cwd:
            raise OtodockSessionError("No working folder was given.")
        chat_id = str(uuid.uuid4())
        session_id = str(uuid.uuid4())
        resume_handle = ""
        resume = False
        work_cwd_for_build = work_cwd
        created_chat = False

    if not agent:
        raise OtodockSessionError("Name an agent.")
    if not _allows_otodock_tui(execution_path):
        raise OtodockSessionError(f"This engine cannot run here: {execution_path}.")

    role = await _owner_role_for_agent(owner_sub, owner, agent)
    if not role:
        raise OtodockSessionError(f"You do not have access to the agent '{agent}'.")

    # Shared-only (agent-scoped) agents have ONE shared chat history across all
    # users — they belong on ADMIN machines, never a personal one (a user machine
    # must hold only that user's own scoped chats). Block them on user-paired
    # machines (assignment is blocked too — this is defense-in-depth + a clearer
    # message than the generic not-assigned-to-this-machine error below).
    if (_machine.get("pairing_scope") or "") == placement.PAIRING_USER:
        from core.session import visibility
        if await asyncio.to_thread(visibility.is_shared_only, agent):
            raise OtodockSessionError(
                f"The agent '{agent}' is Shared only, so it cannot run on a personal "
                "machine. Run it on a machine an admin paired."
            )

    # The agent must actually be CONFIGURED to run on THIS machine (the user-level
    # override or agent default resolves to it). Without this, `build_agent_config`
    # below would FORCE the agent onto this machine via `pinned_target` (which only
    # checks reachability, not assignment) → `start_session` then hangs provisioning
    # an unassigned agent here and the otodock client times out ("the platform did
    # not respond"). For a FRESH session only — a resume is already validated to
    # this machine (the chat ran here). Mirrors the dashboard's per-machine agent
    # assignment: only agents you've assigned to a machine run there.
    if not resume:
        from services.remote import remote_status
        nat_target, _reason = await asyncio.to_thread(
            remote_status.resolve_execution_target, agent, owner_sub, role,
        )
        if not placement.runs_on(nat_target, machine_id):
            raise OtodockSessionError(
                f"The agent '{agent}' is not set to run on this machine. To use it "
                "here, pick it for this machine in User Settings, Remote Machines, "
                "or in the agent's settings."
            )

    # Resolve a model valid for the chosen CLI (codex must not get a Claude model).
    model = await asyncio.to_thread(_model_for_path, agent, execution_path, model)

    # dual-control: if a session for this chat is ALREADY LIVE on this machine
    # (open in the dashboard, or held by another otodock terminal), ATTACH to it
    # instead of killing + re-spawning — the in-flight turn survives (the heart of
    # the dual-control design). Placed AFTER the role + shared-only + model checks so attach can't
    # skip authz, and BEFORE the close and the spawn. Skipped when the satellite is
    # mid-reconnect (PTY-grace): the proxy still holds the handle as `alive`, but a
    # restarted satellite may have lost the PTY — attaching then would hang (no
    # `pty_sessions` entry), so we fall through to a clean re-spawn. Held under the
    # registry lock so the live session can't be closed (reap / exit / supersede)
    # between the find and the mark. For FRESH sessions chat_id is brand-new → no
    # live match → falls through to the normal spawn path. (The satellite also
    # re-checks `pty_sessions[session_id]` and errors the client if it vanished, so
    # the residual race after this check can never silently hang — see local_socket.)
    from core.remote.satellite_connection import get_connection_manager
    async with interactive_session._get_lock():
        live = interactive_session.find_live_for_chat(chat_id, target=machine_id)
        if live is not None and not get_connection_manager().is_pty_in_grace(machine_id):
            live.evict_viewer(reason="superseded_otodock")  # kick the dashboard viewer
            live.otodock_attached = True                      # otodock is now the controller
            live._note_activity()                             # don't hand back a stale-clock session
            logger.info(
                "otodock session attached-to-live: machine=%s agent=%s chat=%s session=%s",
                machine_id[:8], agent, chat_id, live.session_id[:8],
            )
        else:
            live = None
    if live is not None:
        await _mark_attached_read(chat_id)  # DB round-trips stay outside the lock
        return {"session_id": live.session_id, "chat_id": chat_id, "attach": True}

    if not resume:
        # Persist up-front so the session surfaces (origin badge) + is resumable in
        # the SAME folder later. source_type stays 'chat' (chat page, not the
        # agent-settings Conversations tab); origin drives only the badge.
        # Scope-aware owner: a Shared-only agent's chats live under the synthetic
        # agent::{slug} owner (the SAME owner the dashboard list + the --resume
        # picker query) — writing the human's sub here made these chats invisible
        # in the dashboard and unresumable.
        from core.session.visibility import chat_history_owner
        chat_owner = await asyncio.to_thread(chat_history_owner, agent, owner_sub)
        await asyncio.to_thread(
            db.create_chat, chat_id, chat_owner, agent, perm_mode, model,
            execution_path, "chat", "interactive", "otodock", work_cwd_for_build,
        )
        created_chat = True

    async def _cleanup_chat():
        if created_chat:
            from services.agents import chat_removal
            await asyncio.to_thread(chat_removal.delete_rows, chat_id)

    held = (await _take_for_resume(machine_id, chat, owner_sub, role, waits=bool(args.get("wait")))
            if resume and chat else None)
    opened = False
    try:
        result = await _open_held(machine_id, chat_id, session_id, resume, held, _cleanup_chat, build=dict(
            agent=agent, owner=owner, owner_sub=owner_sub, role=role, perm_mode=perm_mode, model=model,
            execution_path=execution_path, resume_handle=resume_handle, work_cwd=work_cwd_for_build,
            term=term))
        opened = True
        return result
    finally:
        if held is not None:
            # An open that failed leaves the chat to the dashboard's queue,
            # which stood back for it at the reply's end.
            from core.events import input_queue
            input_queue.get(chat_id).release(held, rearm=not opened)


async def _open_held(machine_id: str, chat_id: str, session_id: str, resume: bool, held: object | None,
                     _cleanup_chat, *, build: dict) -> dict:
    """``open_local_session`` from its closes on, under the chat's claim
    ``held`` for a resume that took it."""
    from core.concurrency import acquire_chat_slot
    from core.config.config_builder import build_agent_config, release_config_seat
    from core.session import chat_rebuild, interactive_session
    from core.session.session_manager import get_execution_layer
    from storage import database as db
    agent, owner, owner_sub, role = build["agent"], build["owner"], build["owner_sub"], build["role"]
    perm_mode, model, execution_path = build["perm_mode"], build["model"], build["execution_path"]
    resume_handle, work_cwd_for_build, term = build["resume_handle"], build["work_cwd"], build["term"]
    if held is not None:
        # The chat's headless session goes first: one record per id, and the
        # terminal is the one that runs it from here. Idle by now: a turn
        # takes the chat's claim, and one that takes none answers as running.
        try:
            await chat_rebuild.close_chat_session(
                {"id": chat_id, "session_id": session_id}, reason="superseded", require_idle=True,
                lock=False, headless_only=True, drop_away=True)
        except chat_rebuild.ChatBusy:
            raise TurnRunning() from None

    # Take over any live session for this chat (single live process per chat —
    # resuming a chat that's live in the dashboard / a duplicate otodock run).
    await chat_rebuild.close_chat_session({"id": chat_id}, reason="superseded", require_idle=False, lock=False,
                                          terminals_only=True)

    # One start in flight of the id over its build, its admission and its
    # start: a close of the id that still runs is waited for first.
    async with session_closing.opening(session_id):
        try:
            agent_cfg = await build_agent_config(
                agent_name=agent, user=owner, user_sub=owner_sub, user_role=role,
                permission_mode=perm_mode, client_type=session_kind.DASHBOARD.name,
                model=model, execution_path=execution_path, resume=resume,
                resume_handle=resume_handle, chat_id=chat_id, session_id=session_id,
                pinned_target=machine_id, work_cwd=work_cwd_for_build, is_otodock=True,
                term=term,
            )
        except Exception:
            await _cleanup_chat()
            raise

        # Must run on THIS machine — refuse rather than silently spawn elsewhere.
        # (Each refusal below also returns the pool seat the build acquired.)
        if not placement.runs_on(agent_cfg.execution_target, machine_id):
            release_config_seat(session_id, agent_cfg)
            await _cleanup_chat()
            raise OtodockSessionError(
                "The session could not start on this machine. Check where the "
                "agent runs in its settings."
            )
        agent_cfg.interactive = True

        adm = await acquire_chat_slot(session_id, target=machine_id)
        if not adm:
            release_config_seat(session_id, agent_cfg)
            await _cleanup_chat()
            raise OtodockSessionError(adm.user_message)
        try:
            layer = get_execution_layer(
                agent, execution_path=execution_path, user_sub=owner_sub,
                role=role, execution_target=machine_id,
            )
            await layer.start_session(session_id, agent_cfg)
        except Exception as e:
            session_closing.release_slot_unstarted(session_id)
            release_config_seat(session_id, agent_cfg)
            await _cleanup_chat()
            from core.session.dead_session import SessionHeld
            if isinstance(e, SessionHeld):
                raise OtodockSessionError(STARTED_ELSEWHERE) from None
            raise

    # Exempt from the idle reaper while the local terminal is attached.
    sess = interactive_session.get(session_id)
    if sess is not None:
        sess.otodock_attached = True

    if resume:
        # `--resume` replays the chat's transcript into the local terminal —
        # whatever was pending unread has now been seen. Fresh chats skip it
        # (just created, nothing to read).
        await _mark_attached_read(chat_id)

    # Persist the session_id (so a later `otodock --resume` can `--resume` it
    # natively; without it the chat row keeps session_id=NULL and resume invents a
    # random id → "No conversation found") AND the execution_target = this machine
    # (so the resume picker can show every chat whose CLI session files live HERE —
    # otodock chats + dashboard chats that ran on this same satellite).
    if not resume:
        await asyncio.to_thread(
            db.update_chat, chat_id, session_id=session_id, execution_target=machine_id,
        )

    if held is not None:
        # What waited in the queue for the reply's end goes back to its
        # authors: the chat runs in this machine's terminal now, and the
        # dashboard's input does not reach it while the terminal holds it.
        from core.events import input_queue
        await input_queue.return_all(chat_id, "drive_refused")

    logger.info(
        "otodock session %s: machine=%s agent=%s path=%s chat=%s session=%s",
        "resumed" if resume else "opened",
        machine_id[:8], agent, execution_path, chat_id, session_id[:8],
    )
    return {"session_id": session_id, "chat_id": chat_id}


def detach_local_session(session_id: str) -> None:
    """The local `otodock` terminal detached from this session — it disconnected on
    its own (orphan lifecycle), OR the dashboard took it over (dual-control:
    this is the CONFIRMATION of a ``pty_local_detach``, or the fallback timer when
    the satellite never confirmed). Clear the controller flag so the dashboard's
    input/resize apply again + the session reaps on the normal idle timeout. If a
    dashboard viewer is now in control, give it a clean re-render at ITS size via
    the reconnect rail (xterm reset + scrollback replay; the frontend then
    re-sends its resize so the remote TUI reflows for future output). Idempotent
    (best-effort; the PTY itself stays alive)."""
    from core.session import interactive_session
    sess = interactive_session.get(session_id)
    if sess is None or not sess.otodock_attached:
        return
    sess.otodock_attached = False
    timer = sess._otodock_kick_timer
    if timer is not None:
        with contextlib.suppress(Exception):
            timer.cancel()
        sess._otodock_kick_timer = None
    if sess.has_viewer:
        sess.notify_status("reconnected")
    # Server prompts held for the satellite injection path now belong to the
    # proxy path (the backstop would get there within seconds; this is prompt).
    if sess._prompt_queue:
        spawn(sess._try_drain_prompt_queue(),
              name="try_drain_prompt_queue", owner="otodock_session")
