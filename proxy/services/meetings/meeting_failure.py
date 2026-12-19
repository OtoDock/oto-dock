"""A meeting that fails before its pump runs: the failed row, the failure's pump in the
host chat (or its bare line when the chat stays busy), the claim waits, and the
meeting pump's session id and convener it reads."""

import asyncio
import functools
import json
import logging
from typing import cast

from core.events import input_queue
from core.events.common_events import PRODUCER_DONE, SYSTEM, CommonEvent
from core.events.stream_pump import ChatStreamPump, _active_pumps
from core.session import session_kind
from core.session.session_state import forget_session, get_permission_queue
from storage import database as task_store
from storage.chat import meeting_status
from storage.pg import run_db
from ws import wire_events as wire

logger = logging.getLogger("otodock")


def pump_session_of(meeting_id: str) -> str:
    """The session id of a meeting's own pump in its host chat."""
    return "meeting-" + meeting_id


# ---------------------------------------------------------------------------
# Pre-pump failure surfacing
# ---------------------------------------------------------------------------

# How long the failure pump lingers before PRODUCER_DONE: the dashboard WS
# polls an idle chat every 3 s (_task_pump_poll) and, on finding an active
# pump, re-sends chat history — which carries the persisted meeting_failed
# banner and the cleared restore.meeting (status is already failed).
_FAIL_PUMP_LINGER_S = 10.0


# The chat's claim: a meeting waits for the turn that called it (and any
# other starter) this long, its failure's pump this long.
_START_CLAIM_WAIT_S = 600.0


_FAIL_CLAIM_WAIT_S = 120.0


async def _notify_meeting_failed(meeting_id: str, reason: str, *,
                                 claim: object | None = None, wait: bool = True,
                                 refusal: str = "") -> None:
    """Surface a pre-pump meeting failure into the requesting chat.
    ``refusal`` is the ``NoSubscriptionError`` word when one refused it
    (the card's connect button).

    Every early-exit path in start_meeting() (usage pre-check, config build,
    admission denial, participant spawn) used to fail the meeting with only a
    proxy log line — the moderator's ack turn had already told the user the
    meeting was set up, and the chat kept a live-looking meeting pill with no
    error. Persist a ``meeting_failed`` system event through a minimal
    meeting pump so an open chat attaches and shows the reason, and mark the
    row failed (summary = reason, shown on the Meetings tabs). Best-effort:
    surfacing must never mask the original failure path.

    The pump takes the chat's claim: ``claim`` is the one ``start_meeting``
    already holds, else it is waited for (``wait``). A chat that stays busy
    gets the line on its lane and its viewers without a pump.
    """
    try:
        await run_db(task_store.update_meeting, meeting_id, status=meeting_status.FAILED,
                     summary=(reason or "")[:5000])
    except Exception:
        logger.exception("Meeting %s: failed-status update failed", meeting_id)
    parent_chat_id = ""
    try:
        meeting = await run_db(task_store.get_meeting, meeting_id)
        if not meeting:
            return
        parent_chat_id = meeting["parent_chat_id"]
        if not parent_chat_id:
            # A meeting made through the API asked from no chat: the failed
            # row and its summary are the whole record.
            return
        if claim is None and wait:
            # The usage pre-check fires while the moderator's ack turn may
            # still be streaming.
            claim = await input_queue.claim_when_free(parent_chat_id,
                                                      timeout=_FAIL_CLAIM_WAIT_S)
        if claim is None:
            _write_failed_line(parent_chat_id, meeting_id, reason, refusal=refusal)
            return

        pump_session_id = pump_session_of(meeting_id)
        event_queue: asyncio.Queue = asyncio.Queue()
        convener = await _convener_of(meeting)

        async def _produce_failure() -> None:
            await event_queue.put(CommonEvent(type=SYSTEM, data={
                "subtype": wire.SUBTYPE_MEETING_FAILED,
                "meeting_id": meeting_id,
                "message": reason,
                **({"reason": refusal} if refusal else {}),
            }))
            await asyncio.sleep(_FAIL_PUMP_LINGER_S)
            await event_queue.put(CommonEvent(type=PRODUCER_DONE, data={}))

        pump = ChatStreamPump(
            chat_id=parent_chat_id,
            session_id=pump_session_id,
            producer=cast("asyncio.Task", None),  # set below, before the pump starts
            event_queue=event_queue,
            perm_queue=get_permission_queue(pump_session_id),
            scope=meeting.get("scope", "user"),
            source_type=session_kind.MEETING.source_type,
        )
        pump.convener = convener
        pump.producer = asyncio.create_task(_produce_failure())
        _active_pumps[parent_chat_id] = pump
        input_queue.get(parent_chat_id).release(claim)
        try:
            pump.start()
            await cast("asyncio.Task", pump._task)  # start() set it
        finally:
            await forget_session(pump_session_id)
    except Exception:
        logger.exception("Meeting %s: failure surfacing failed", meeting_id)
    finally:
        if parent_chat_id:
            input_queue.get(parent_chat_id).release(claim)


async def _convener_of(meeting: dict) -> str:
    """The person who convened ``meeting``, "" for the agent's own (no person,
    or an agent's slug): its pump's turn is theirs."""
    from core.session import chat_rebuild
    return await run_db(chat_rebuild.wake_creator, meeting.get("created_by") or "", "")


def _write_failed_line(chat_id: str, meeting_id: str, reason: str, *, refusal: str = "") -> None:
    """The failure's line with no pump (the chat stayed busy): written on
    the chat's lane, in the row shape a reload renders, and sent to the
    chat's viewers."""
    from core.events import chat_writer
    from core.session.session_state import broadcast_chat_frame
    block = {"type": wire.SYSTEM, "subtype": wire.SUBTYPE_MEETING_FAILED,
             "meeting_id": meeting_id, "message": reason, **({"reason": refusal} if refusal else {})}
    chat_writer.submit(chat_id, functools.partial(
        task_store.add_chat_message, chat_id, "event", "",
        event_type=wire.SYSTEM, event_data=json.dumps(block)), label="meeting_failed")
    broadcast_chat_frame(chat_id, {**block, "chat_id": chat_id})
