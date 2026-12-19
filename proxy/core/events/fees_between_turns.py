"""A paid call whose answer is read between two turns: a background
sub-agent's line, or a late line of the main agent's.

No translator reads such a line (``core/session/background_frames``). The
chat's running pump of that session takes the answer as if its own stream had
brought it, so it ends, is saved or is left to a replay with that turn. With
no pump the fee is written here, on the chat's lane: one usage row owned by
``pump_rows.usage_owner`` (the scope ``usage_scope`` says, the payer its seat
is bound to) and then ``pump_rows.fee_owner``, on whose call it was (who typed
it, on whose account its tool ran), the chat's total and the fee's own row. The session's book hands
a call out once, so a line two readers see is one fee. A tool's job counts its
work's fee here too (``count``), on the owner written when the job opened.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging

from core.background import spawn
from core.events import chat_writer, tool_fees
from core.events.common_events import TOOL_ANSWER, CommonEvent
from core.events.pump_rows import (
    _stored_binding,
    fee_owner,
    fee_row,
    tool_account,
    usage_owner,
    usage_scope,
)
from core.session import session_kind, turn_holder
from core.session.session_state import (
    _push_to_chat,
    _subagent_registries,
    get_session_client_type,
)
from storage import database as task_store

logger = logging.getLogger("otodock")


@dataclasses.dataclass(frozen=True)
class CallFacts:
    """Whose a call counted between turns was, read on the loop when its
    answer is counted (``_count_on``) and handed to the chat's lane as plain
    values: the lane runs the fee's job later, after a terminal may have
    closed, its bundles gone, or another person typed. ``person``: who typed
    the turn the call answers (``turn_holder.call_person``, or the one a
    terminal hands with the answer), "" for nobody; ``account``: whose account
    the fee's tool ran on (``pump_rows.tool_account``), "" for a key that is
    no person's."""
    person: str = ""
    account: str = ""

    @classmethod
    def now(cls, chat_id: str, session_id: str, mcp: str, typed_by: str | None = None) -> CallFacts:
        """The facts of a call of ``mcp`` answered on ``chat_id`` by
        ``session_id``, read now. ``typed_by``: who typed the call's line,
        when the reader of the answer knows it: a terminal hands its own,
        since one that is closing reads its last lines after ``typist`` stops
        answering for it. On the loop, no await."""
        person = turn_holder.call_person(chat_id, session_id) if typed_by is None else typed_by
        return cls(person=person, account=tool_account(session_id, mcp))


def read(session_id: str, frame: dict) -> None:
    """One line read between turns. Never fails its reader, which is any idle
    session's drain, for every line it reads: a line that answers no priced
    call must stay as cheap as a look at its blocks."""
    try:
        for answer in tool_fees.claude_answers(session_id, frame):
            _count(session_id, answer)
    except Exception:
        logger.exception("session %s: a paid call answered between turns was not counted", session_id[:8])


def count_answer(session_id: str, answer: dict, *, chat_id: str = "") -> None:
    """A paid call's answer read outside the turn's own stream (a Codex
    sub-agent's completed call, a terminal's own): counted by the one rule,
    once. Its ``call_key`` (the session, the thread and the call's id) is the
    guard of the fee booked between turns. ``chat_id``: the chat, when the
    reader knows it (a terminal does): the payer and whose call it was are
    then read at once, as the reader folds the answer, never after a read of
    the chat's record that a closing terminal's last steps could overtake."""
    if chat_id:
        _count_on(chat_id, session_id, answer)
    else:
        _count(session_id, answer)


def _count(session_id: str, answer: dict) -> None:
    registry = _subagent_registries.get(session_id)
    chat_id = registry.chat_id if registry is not None else ""
    if chat_id:
        _count_on(chat_id, session_id, answer)
        return
    # A session taken back idle after a restart has no registry yet: its chat
    # is the one its record names, read off the loop.
    spawn(_count_by_record(session_id, answer), name="fee_by_record", owner="fees_between_turns")


async def _count_by_record(session_id: str, answer: dict) -> None:
    from storage.pg import run_db
    chat_id = str((await run_db(task_store.get_chat_by_session, session_id) or {}).get("id") or "")
    if not chat_id:
        logger.warning("session %s: a paid call answered with no chat known is not counted", session_id[:8])
        return
    _count_on(chat_id, session_id, answer)


def _count_on(chat_id: str, session_id: str, answer: dict) -> None:
    from core.events.stream_pump import _active_pumps
    pump = _active_pumps.get(chat_id)
    # A pump whose producer ended reads nothing more from its queue.
    if (pump is not None and pump.session_id == session_id
            and not pump.is_done and not pump.producer.done()):
        pump.event_queue.put_nowait(CommonEvent(TOOL_ANSWER, answer))
        return
    fee = None if answer["is_error"] else tool_fees.fee_of(answer["name"], answer["tool_input"], answer["answer"])
    if fee is None:
        return
    from services.engines import subscription_pool
    _sub, payer = subscription_pool.bound_attribution(session_id)
    booked = chat_writer.submit(chat_id, functools.partial(
        _write, chat_id, session_id, fee, get_session_client_type(session_id), payer,
        str(answer.get("call_key") or ""), CallFacts.now(chat_id, session_id, fee.mcp, answer.get("typed_by"))),
        label="fee_between_turns")
    booked.add_done_callback(
        lambda done: _push_to_chat(chat_id, fee.event())
        if not done.cancelled() and not done.exception() and done.result() else None)


def count(chat_id: str, fee: tool_fees.Fee, owner: dict) -> asyncio.Future:
    """A fee counted between turns whose owner its caller already holds: a
    tool's job, on the owner the platform wrote when the job opened
    (``services/tool_jobs``), never one read at the count. The same writing
    as ``read``'s, on the chat's lane; the future resolves once it is in."""
    done = chat_writer.submit(chat_id, functools.partial(_book, chat_id, fee, owner), label="fee_of_a_job")
    _push_to_chat(chat_id, fee.event())
    return done


def _write(chat_id: str, session_id: str, fee: tool_fees.Fee, client_type: str | None,
           payer: str | None, call_key: str = "", facts: CallFacts | None = None) -> bool:
    """The fee's job on the chat's lane: everything live (the payer, whose
    call it was) was read on the loop when the answer was counted, and this
    job reads none of it again. ``facts`` is whose call it was: the fee is
    that person's, in their limit unless their own account paid
    (``pump_rows.fee_owner``)."""
    chat = task_store.get_chat(chat_id)
    if not chat:
        return False
    from core.session.visibility import runs_as_chat
    source_type = session_kind.driver_source_type(client_type, chat, as_chat=runs_as_chat(chat))
    if payer is None:   # a seat the pool's memory does not know: the stored binding, as a pump reads it
        payer = (_stored_binding(session_id) or {}).get("user_sub") or ""
    owner = usage_owner(chat, chat_id, scope=usage_scope(chat, source_type, session_id),
                        source_type=source_type, payer=payer)
    if facts is not None:
        owner = fee_owner(owner, person=facts.person, account=facts.account)
    return _book(chat_id, fee, owner, call_key=call_key)


def _book(chat_id: str, fee: tool_fees.Fee, owner: dict, *, call_key: str = "") -> bool:
    """The usage row, the chat's total and the fee's own row, in one
    transaction; ``call_key`` (the session, the thread and the call's id)
    books a call once, whoever reads its answer again. False when nothing
    was booked."""
    event = fee.event()
    if call_key:
        event["call_key"] = call_key
    booked = task_store.book_fee_once(chat_id, fee_row(owner, fee.provider, fee.model, fee.amount),
                                      fee.amount, event["type"], event)
    if booked:
        logger.info("chat=%s: a paid tool call answered between turns is counted: %s", chat_id[:8], fee.mcp)
    return booked
