"""What a turn's end leaves in its chat: the undelivered-input card of queued messages nothing
sent, the typed ending's ``turn_ended`` block and the error frame a card goes out with, and
the chats whose cut turn the continue pass takes (their lost ending writes no card)."""

import asyncio
import functools
import json
import logging
from typing import Any

from core.events import chat_writer, turn_ending
from core.events.common_events import TurnInput
from storage import database as task_store
from ws import wire_events as wire

logger = logging.getLogger("otodock")


# Chats whose cut turn the continue pass takes (``the_pass_takes_it``): their
# lost ending writes no card, which would tell the person to send again.
_pass_takes: set[str] = set()  # chat_id


def the_pass_takes_it(chat_id: str) -> None:
    """The chat's open turn ends lost and the continue pass carries it on
    (a machine that came back without its session): its pump writes the
    turn's rows and no card. The mark goes with the pump's end."""
    _pass_takes.add(chat_id)


def undelivered_card(items: "list[TurnInput]", *, reason: str = wire.UNDELIVERED_QUEUED,
                     why: str = "") -> dict | None:
    """The undelivered-input card of queued messages nothing will send: the
    ``system`` block a ``reason: queued`` row stores (and a viewing socket is
    sent live), the texts joined as ``queue_cleared`` joins them and the
    attachments named; ``why``, the refusal's own sentence when the server
    gave one. None when there is nothing to show."""
    text = "\n\n".join(i.text for i in items if i.text)
    names = [m.get("name") or (m.get("path") or "").rsplit("/", 1)[-1]
             for i in items for m in (*i.image_meta, *i.files)]
    names = [n for n in names if n]
    if names:
        text = (text + "\n\n" if text else "") + "Attached: " + ", ".join(names)
    if not text:
        return None
    block = {"type": wire.SYSTEM, "subtype": wire.SUBTYPE_UNDELIVERED_INPUT,
             "reason": reason, "message": text}
    if why:
        block["why"] = why
    return block


def shelve_undelivered(chat_id: str, items: "list[TurnInput]", *,
                       reason: str = wire.UNDELIVERED_QUEUED, conn=None,
                       why: str = "") -> asyncio.Future | None:
    """Queued messages nothing will send, kept in their chat as one
    undelivered-input card (the system row an abandoned terminal flush writes
    too) on the chat's writer lane, so the person finds the text there and
    sends it again (``undelivered_card``). ``reason`` says why (the wire's
    ``UNDELIVERED_*`` words). ``conn``: the card is written on it, inside
    the caller's transaction, rather than on the lane (the boot's set-aside,
    whose messages leave the queue in the same transaction). Answers the
    lane's write, which a caller that shows the card at once awaits."""
    if not chat_id or not items:
        return None
    block = undelivered_card(items, reason=reason, why=why)
    if block is None:
        return None
    written = None
    if conn is not None:
        from storage.chat import db_chats
        db_chats.add_chat_message_on(conn, chat_id, "event", "", wire.SYSTEM, json.dumps(block))
    else:
        written = chat_writer.submit(
            chat_id,
            functools.partial(task_store.add_chat_message, chat_id, "event", "",
                              event_type=wire.SYSTEM, event_data=json.dumps(block)),
            label="undelivered_input",
        )
    logger.info("chat=%s: %s queued message(s) nothing sent, "
                "kept as an undelivered-input card", chat_id[:8], len(items))
    return written


def _card_frame(ending: turn_ending.TurnEnding, err_msg: str,
                typed: turn_ending.TurnEnding | None) -> dict:
    """The error frame a turn's card goes out with: the engine's own words for
    a typed ending, the ending's line otherwise, and the line a caller on the
    phone hears when it has one."""
    frame = {"pump_type": wire.PUMP_ERROR,
             "message": err_msg if typed else ending.line(),
             "reason": ending.reason, "resets_at": ending.resets_at}
    if ending.spoken():
        frame["say"] = ending.spoken()
    return frame


def turn_ended_block(ending: "turn_ending.TurnEnding") -> dict:
    """The ``system`` block of a turn's typed ending (subtype
    ``turn_ended``): the reason, the line the card shows, the engine's
    detail, a limit's reset and an exited process's code."""
    block: dict[str, Any] = {"type": wire.SYSTEM, "subtype": wire.SUBTYPE_TURN_ENDED,
             "reason": ending.reason, "message": ending.line(),
             "detail": ending.detail, "resets_at": ending.resets_at}
    if ending.exit_code is not None:
        block["exit_code"] = ending.exit_code
    return block
