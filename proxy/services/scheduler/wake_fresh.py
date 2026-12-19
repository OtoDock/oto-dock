"""The delivery ladder's fresh-spawn rung: a wake for a dead LOCAL chat whose
session left no conversation to resume (its file was removed, or never
written before the process died) starts a fresh session on the chat, with
the chat's history digest ahead of the wake, instead of waiting stored until
a person opens the chat.

Only a local answer is definite (the file is checked on this host); a remote
machine's "no" can be a failed probe, so a remote chat keeps the
skip-and-store, and its reconnect's sweep resumes it with full context. An
engine that rebuilds its history from the database never needs the rung (the
one-shot resumes it under the same id).

Order (each step owns its undo): the new id is minted before the admission
reserve, so the reserve, the superseded check and the release all name it;
the chat's claim is taken before anything on the chat changes; the dead
session is retired, the chat repointed and its digest consumed under the
claim; the echo turn's pump registration releases it. A chat busy at the
claim closes the new session and the wake is stored, with the chat and the
dead session untouched.
"""

from __future__ import annotations

import functools
import logging

from core import placement
from core.session import dead_session
from storage import database as task_store

logger = logging.getLogger("otodock")


def applies(session_id: str, target: str, chat_row: dict | None) -> bool:
    """The wake's chat is LOCAL and still runs ``session_id`` (the caller
    has ruled out an engine that rebuilds its history from the database)."""
    if target != placement.LOCAL or not chat_row:
        return False
    return (chat_row.get("session_id") or "") == session_id


def applies_without_session(session_id: str, chat_row: dict | None) -> bool:
    """A chat with no session at all (a move summarised it): nothing exists
    to resume anywhere, so the answer is definite on every place. Asked only
    by a caller that opts in (the platform's resume after the agent's own
    move)."""
    return bool(chat_row) and not session_id and not (chat_row or {}).get("session_id")


async def run_echo(layer, new_sid: str, dead: dead_session.Settled, chat_id: str, agent: str,
                   result_prompt: str, *, person: str, source: str = "") -> str | None:
    """The wake's turn on the started fresh session: "" when it ran, None
    when the chat was busy (the new session is closed; the caller stores the
    wake). ``dead``: the chat's session that left no conversation, of no id
    for a chat that had none, whose pending seed (a summarised move's) stays
    the one its fresh turn consumes. Raises ``SessionCameBack`` when that one
    runs again: the new session is closed and the chat untouched."""
    from core.events import chat_writer, input_queue
    from core.events.stream_pump import _active_pumps
    from core.session.history_seed import consume_pending_seed_card
    from core.session.session_manager import record_chat_place
    from services.scheduler.lanes import _run_echo_turn_pumped
    from storage import remote_store
    from storage.pg import run_db

    q = input_queue.get(chat_id)
    claim = q.try_claim()
    try:
        if claim is None or _active_pumps.get(chat_id) is not None:
            await _close(layer, new_sid)
            return None
        if dead.session_id and (await dead_session.retire(dead)).alive:
            await _close(layer, new_sid)
            raise dead_session.SessionCameBack(dead.session_id)
        before = (await run_db(task_store.get_chat, chat_id)) or {}
        # Where the chat's record was, for the undo: the fresh session's
        # place replaces it (a wake builds with no chat, so no start wrote it).
        place_before = str(before.get("compute_machine") or "")
        await chat_writer.submit(chat_id, functools.partial(_point_at, chat_id, dead, new_sid),
                                 label="wake_fresh")
        await run_db(record_chat_place, chat_id, new_sid)
        prompt, card = await run_db(consume_pending_seed_card, chat_id, result_prompt)
        logger.info("Wake on chat %s: session %s left no "
                    "conversation, continued on a fresh session %s",
                    chat_id[:8], dead.session_id[:8] or "(none)", new_sid[:8])
        out = await _run_echo_turn_pumped(layer, new_sid, chat_id, agent, prompt,
                                          person=person, claim=claim, source=source)
        if out is None:
            # Not run after all (a starter that takes no claim registered a
            # pump meanwhile): the chat goes back to what it named, and its
            # next turn restores the history instead, with the one card.
            if await chat_writer.submit(chat_id, functools.partial(_put_back, chat_id, new_sid, dead, before,
                                                                   card),
                                        label="wake_fresh_undo"):
                await run_db(remote_store.set_chat_compute_machine, chat_id, place_before)
            await _close(layer, new_sid)
        return out
    finally:
        q.release(claim)


def _point_at(chat_id: str, dead: dead_session.Settled, new_sid: str) -> None:
    """The chat's row on its fresh session, in one job of its lane."""
    if dead.session_id:
        dead_session.write_fresh_row(chat_id, dead, new_sid)
        task_store.update_chat(chat_id, context_used=0)
        return
    row = task_store.get_chat(chat_id) or {}
    own = {} if row.get("codex_thread_id") != (dead.thread or None) else {"codex_thread_id": None}
    task_store.update_chat(chat_id, session_id=new_sid, context_used=0, **own)


def _put_back(chat_id: str, new_sid: str, dead: dead_session.Settled, before: dict,
              card: int = 0) -> bool:
    """Every field the rung wrote, as it was, while the row still names the
    fresh session, and the card its seed's claim wrote. False when the chat
    went on meanwhile."""
    from core.session.history_seed import take_back_card
    row = task_store.get_chat(chat_id) or {}
    if row.get("session_id") != new_sid:
        return False
    task_store.update_chat(chat_id, session_id=dead.session_id or None, codex_thread_id=dead.thread or None,
                           context_used=before.get("context_used") or 0,
                           pending_history_seed=before.get("pending_history_seed") or "")
    take_back_card(chat_id, card)
    return True


async def _close(layer, session_id: str) -> None:
    try:
        await layer.close_session(session_id)
    except Exception:  # noqa: BLE001  # closing a fresh session the wake did not use
        logger.warning("Wake: closing the unused fresh session %s failed",
                       session_id[:8],
                       exc_info=True)
