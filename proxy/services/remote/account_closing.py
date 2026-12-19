"""Closing the live sessions built on an account of the agent that changed.

The removal of one of the agent's own accounts (``chat_reload.account_left``)
and the team account's switch (``chat_reload.team_account_changed``) end the
dashboard sessions built on what changed. This module picks those sessions
(``kept_on_leave``): a dashboard chat's session or terminal and a pre-warm,
never a task, a call, a meeting, an app, or a delegated worker whose round
is running, which run on to their end. A session on a machine that is away
is ended there when the machine comes back.

What runs on stops using an account its agent's own set no longer lends
(``withdraw_left``): a removal, its lender's lost seat, a build that read
the set before the removal and registers after it, and a session taken back
after a restart. Each call of such a tool is refused with one sentence
(``mcp_broker.ACCOUNT_LEFT``), here at once and on a machine at its next
pass, and the session goes on with its other tools.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from core.session import session_state, visibility
from services.remote import chat_move

logger = logging.getLogger("otodock.remote")


def kept_on_leave(session_id: str, chat: dict | None, terminal, *, turn_open: bool | None = None) -> bool:
    """Whether a session built on an account that left the agent runs on to
    its end: a task's, a call's, a meeting's and an app's, and a delegated
    worker's whose round is running (``turn_open``, None to ask the chat's
    open turn now). A dashboard chat's session or terminal, whatever its
    owner or the agent's mode, a pre-warm, and a chat's session no chat row
    names yet (its start returned first) are closed. ``chat`` is the
    session's chat row (its terminal's), None for none. The one picker the
    removal (``_sessions_to_close``) and a restart
    (``run_readopt._lost_standing``) ask. Synchronous: store reads."""
    from core.session import (
        chat_rebuild,
        prewarm_session_registry as prewarm,
        session_kind,
    )
    if session_id in prewarm._entries:
        return False
    if not chat:
        return terminal is not None or session_state.get_session_client_type(session_id) != session_kind.DASHBOARD.name
    if not visibility.runs_as_chat(chat):
        return True
    return chat_move._continues_delegated_work(chat) and (
        chat_rebuild.turn_open_while_held(chat) if turn_open is None else turn_open)


async def _sessions_to_close(session_ids: list[str], agent_name: str, *,
                             held: list[dict] | None = None) -> dict[str, tuple]:
    """``{session id: (offboarding_sessions.Live, its chat row or None)}`` of
    the sessions built on an account that left (only a session that ran on
    the agent's own accounts recorded one) that ``kept_on_leave`` closes. A
    delegated worker whose round is running has its chat in ``held``
    (closed once that turn ends, ``close_and_tell``)."""
    from core.session import (
        interactive_session,
        prewarm_session_registry as prewarm,
        session_kind,
    )
    from services.agents import offboarding_sessions as closer
    from storage import database as task_store
    from storage.pg import run_db
    out: dict[str, tuple] = {}
    for sid in session_ids:
        if sid in prewarm._entries:
            out[sid] = (closer.Live(sid, agent_name, closer.PREWARM, "", "", ""), None)
            continue
        terminal = interactive_session.get(sid)
        chat = await run_db(task_store.get_chat, terminal.chat_id) if terminal is not None \
            else await run_db(task_store.get_chat_by_session, sid)
        if kept_on_leave(sid, chat, terminal):
            if chat and held is not None and session_kind.of_chat(chat) is session_kind.DASHBOARD:
                held.append(chat)
            continue
        kind = closer.INTERACTIVE if terminal is not None else closer.POOL
        out[sid] = (closer.Live(sid, agent_name, kind, "", "", ""), chat)
    return out


def _withdraw(session_ids: list[str]) -> set[str]:
    """Withdraw from each session the tools ``accounts_left`` names; the
    machines their values were pushed to. Synchronous: the DB executor."""
    from core.credentials import mcp_broker
    from core.remote import mcp_gateway_push
    from services.agents import offboarding_sessions
    machines = set()
    for sid in dict.fromkeys(session_ids):
        ctx = session_state.get_session_security(sid)
        keys = offboarding_sessions.accounts_left(ctx) if ctx is not None else set()
        if keys:
            mcp_broker.withdraw(sid, keys)
            logger.info("account left: session %s no longer uses %s", sid[:8], ", ".join(sorted(keys)))
            machines.add(mcp_gateway_push.machine_of(sid))
    return machines - {""}


async def withdraw_left(session_ids: Iterable[str]) -> None:
    """Take out of each running session the tools built on an account its
    agent's own set no longer lends (``offboarding_sessions.accounts_left``):
    their next calls are refused, at once on the platform and at its next
    pass, asked for now, on the machine their values were pushed to. A
    session closed for it anyway loses nothing it would keep. One whose
    build waits for its start is withdrawn as it registers (``register``)."""
    from core.remote import mcp_gateway_push
    from storage.pg import run_db
    ids = list(session_ids)
    if not ids:
        return
    for machine in sorted(await run_db(_withdraw, ids)):
        mcp_gateway_push.tick_machine_soon(machine)


async def lender_left(sub: str) -> None:
    """``sub`` lends nothing while they have no seat (a hosted install's seat
    pass), and what the work of each agent took of their accounts stops as
    after a removal, with no session closed: a running session now (each
    account they lend, through ``session_state.sessions_built_on``), a build
    that read the set before and registers later as it registers
    (``session_state.note_lender_left``), and every agent they lend to builds
    its app managers again for the next press (``headless_exec.drop_idle``)."""
    from services.apps import headless_exec
    from storage.identity import credential_store
    from storage.pg import run_db
    session_state.note_lender_left(sub)
    rows = await run_db(credential_store.list_service_agent_bindings_for_owner, sub)
    await withdraw_left(sorted({sid for row in rows for sid in session_state.sessions_built_on(
        row["agent_name"], row["mcp_name"], {(sub, row["account_label"])})}))
    for agent in sorted({row["agent_name"] for row in rows}):
        await headless_exec.drop_idle(agent)


def register() -> None:
    """Withdraw from a session that registers on a build that read a row of
    the set before its latest change (``session_state.add_stale_build_hook``):
    a removal's, which ``withdraw_left`` finds, or a GitHub reach change's,
    which leaves the row in the set and withdraws nothing; and on one that
    took an account before its lender stopped lending. Once, from the
    lifespan."""
    session_state.add_stale_build_hook(_stale_build)


def _stale_build(session_id: str, _agent: str, _rows: tuple) -> None:
    """Any thread: the withdrawal runs on the loop."""
    from core import background
    background.spawn_from_thread(lambda: withdraw_left([session_id]),
                                 name=f"withdraw-{session_id[:8]}", owner="account-closing",
                                 at_stop=background.FINISH)


def _forget_on_away_machine(session_id: str) -> None:
    """A session no process holds whose context names a machine that is away
    (the platform restarted meanwhile): without its context the machine's
    report at its return is refused and the process there ends
    (``run_readopt._readopt_state``). Synchronous."""
    from core.remote.satellite_connection import get_connection_manager
    from services.scheduler import run_readopt
    context = session_state.get_session_security(session_id) if session_id else None
    machine = getattr(getattr(context, "placement", None), "machine_id", "") or ""
    if machine and not get_connection_manager().is_connected(machine):
        run_readopt._drop_local_state(session_id)


async def close_and_tell(closing: dict[str, tuple], why: str, lines: dict[str, str], *, reason: str,
                         held: tuple[dict, ...] = ()) -> None:
    """Close the sessions ``closing`` holds (``_sessions_to_close``), each
    running turn stopped, in offboarding's bounded batch, and tell each one's
    chat its line (``lines``, by chat id) once its own close is done and the
    index is on disk; a session on a machine that is away is ended there
    too. A chat ``held`` by delegated work is told now and its session closed
    once the turn open on it ends (``chat_reload.close_when_idle``), so no
    later round or turn rides it. ``reason`` is what the closes are recorded
    under. The line of each chat told is taken out of ``lines``."""
    from services.agents import offboarding_sessions as closer
    from services.remote import chat_reload
    from storage.pg import run_db
    for chat in held:
        chat_reload.close_when_idle(chat["id"], reason=reason)
        line = lines.pop(chat["id"], None)
        if line is not None:
            await chat_reload._tell({chat["id"]: line})

    async def after(v) -> None:
        await run_db(_forget_on_away_machine, v.session_id)
        await session_state.security_index_written()   # on disk before anyone is told
        chat = closing[v.session_id][1]
        line = lines.pop(chat["id"], None) if chat else None
        if line is not None:
            await chat_reload._tell({chat["id"]: line})
            logger.info("chat reload: chat=%s was closed: %s", chat["id"][:8], why)

    await closer.close_sessions([v for v, _ in closing.values()], why,
                                reason=reason, revoked=False, after=after)
