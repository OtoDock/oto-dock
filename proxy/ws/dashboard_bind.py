"""Putting a socket on a chat, taking it off one, and what a page is told of a session.

A dashboard socket shows one chat at a time and holds what belongs to it: its
session, its layer, its terminal's viewer, a promised attach, a pick that waits
for a session, the plan its turns write, and requests to the engine that wait
for the end of a turn. ``bind`` and ``off_chat`` are the only writers of the
chat: nothing of the chat left stays, so no frame, pick or request of it
reaches another. ``adopt_live_session`` puts the socket back on the session its
chat has running.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, NamedTuple

import config
from core import placement
from core.permission_modes import ASK_MODE
from core.session.session_manager import resolve_execution_path
from core.session.session_state import recorded_session_mode
from storage.pg import run_db
from ws import wire_events as wire

if TYPE_CHECKING:
    from core.events.stream_pump import ChatStreamPump
    from core.session.interactive_session import InteractiveSession
    from ws.dashboard_host import DashboardHost

logger = logging.getLogger("otodock")


# -- on a chat, off a chat ---------------------------------------------------

def bind(conn: DashboardHost, chat_id: str, agent: str, *, keep_session: bool = False,
         minted: bool = False) -> None:
    """Put ``conn`` on a chat. ``keep_session``: the session it holds is this
    chat's own (a re-warm, a resume of the chat it is on), else it holds none
    until this chat's own is adopted: the session a joined chat runs may be
    one this person only watches. ``minted``: a new chat, which takes the pick
    made on the new-chat page, where any other drops it. The caller reads the
    layer (``onto_chat`` does both) and sets ``_view_only`` by its own gate."""
    _leave(conn, chat_id)
    conn.chat_id, conn.agent_name = chat_id, agent
    if not keep_session:
        conn.session_id = None
    # A pick made for another chat must not follow the socket into this one's
    # re-warm. One made for this chat while its session was away waits.
    if conn.deferred_for != chat_id and not (minted and not conn.deferred_for):
        conn.deferred_model = conn.deferred_mode = conn.deferred_for = ""


async def onto_chat(conn: DashboardHost, chat: dict) -> None:
    """``bind`` to a chat's row, with the chat's own layer. A send then finds
    or starts this chat's session, the one its gates judged."""
    from ws.dashboard import _role_and_layer
    bind(conn, chat["id"], chat["agent"])
    conn.layer = None
    _, layer = await run_db(
        _role_and_layer, conn.user_sub, conn.agent_name, chat, fallback_user=conn.user,
    )
    # A warmup of this socket's own that ended meanwhile adopted its session.
    if conn.layer is None:
        conn.layer = layer


def off_chat(conn: DashboardHost) -> None:
    """Put ``conn`` on no chat: the chat it was on goes with its session, its
    terminal viewer and a promised attach, so nothing of that chat counts as
    viewed here any more (a result, a server turn, a chat's frame). Its
    notify registrations stay, as on a switch: they serve that chat's kicks.
    The agent and the layer stay, the new-chat page's list of modes reads
    them, and so does a pick made there."""
    _leave(conn, None)
    conn.chat_id, conn.session_id = None, None


def _leave(conn: DashboardHost, to: str | None) -> None:
    """What belongs to the chat ``conn`` is on goes, unless it stays on it."""
    if to is not None and conn.chat_id == to:
        return
    conn._detach_pty_viewer()
    conn.promised_pump_chat = conn._resume_live = conn._resume_cards = None
    conn.chat_plan_filename = conn.implementing_plan = ""
    leave_requests(conn, to)


# -- back on the session a chat has running -------------------------------------

#: What a door does when the box has no room for the slot of a session that
#: runs: the page is put on it all the same (a refusal frees nothing and hides
#: work that runs), or it is told why and put on nothing.
ATTACH, REFUSE = "attach", "refuse"
#: A chat's live terminal, at a visit and at a message typed into it.
TERMINAL_WITHOUT_ROOM = ATTACH


async def adopt_live_session(conn: DashboardHost, chat: dict, session_id: str, *,
                             terminal: InteractiveSession | None = None,
                             pump: ChatStreamPump | None = None, on_refused: str = REFUSE) -> bool:
    """Put ``conn`` back on the session the chat it is on has running, in
    ``terminal``, under ``pump`` or headless, and tell its page. False when the
    slot was refused, said in the admission's own words, with nothing adopted.

    The slot's owner is named by a connection that drives the chat, and a
    re-attach is never capped. A headless session's is asked for where the
    chat is placed, a terminal's where it runs: one on a machine counts there."""
    from core.concurrency import acquire_chat_slot
    where: dict[str, Any] = ({"target": terminal.target} if terminal is not None else
             {"target": chat.get("execution_target") or placement.LOCAL,
              "execution_path": chat.get("execution_path")})
    adm = await acquire_chat_slot(session_id, user_sub=None if conn._view_only else conn.user_sub,
                                  per_user_cap=False, **where)
    if not adm and on_refused == REFUSE:
        await conn._send_error(adm.user_message or "")
        return False
    conn.session_id = session_id
    await conn._send(await _live_frame(conn, chat, session_id, terminal, pump))
    return True


async def _live_frame(conn: DashboardHost, chat: dict, session_id: str,
                      terminal: InteractiveSession | None, pump: ChatStreamPump | None) -> dict:
    """``warmup_ready`` for a session that runs. Every field the page reads
    is there: it takes an absent one as its empty value, the banner of a chat
    that runs elsewhere and the terminal included."""
    cid = conn.chat_id or ""

    def _fields() -> dict[str, Any]:
        agent = chat.get("agent") or conn.agent_name
        return {"model": chat.get("model") or config.get_cli_model(agent),
                "execution_path": resolve_execution_path(agent, chat.get("execution_path") or ""),
                **conn._target_mismatch_fields(cid)}

    fields = await run_db(_fields)
    # A run's or a wake's session under a pump records a mode no person picks.
    mode = shown_mode(session_id, chat) if pump is None else chat.get("permission_mode") or ASK_MODE
    frame = {"type": wire.WARMUP_READY, "session_id": session_id, "chat_id": cid, "mode": mode, **fields,
             "interactive": terminal is not None}
    if terminal is not None:
        # A terminal has no live state of a pump's, and its status goes out on
        # a change alone: the page reads here whether a turn is open.
        frame["turn_open"] = terminal.turn_open
    return frame


# -- a request to the engine that waits for the end of a turn -------------------

class ControlRequest(NamedTuple):
    """One queued while a turn streams, with the chat and the session it was
    made on: no flush sends it to another's."""
    chat_id: str
    session_id: str
    subtype: str
    kwargs: dict[str, Any]


def queue_request(conn: DashboardHost, subtype: str, **kwargs) -> None:
    """``subtype`` for the viewed chat's engine, once its turn ends."""
    conn.pending_control_requests.append(
        ControlRequest(conn.chat_id or "", conn.session_id or "", subtype, kwargs))


def take_requests(conn: DashboardHost, chat_id: str | None) -> list[ControlRequest]:
    """The requests that wait on ``chat_id``, taken out."""
    mine = [r for r in conn.pending_control_requests if r.chat_id == (chat_id or "")]
    conn.pending_control_requests[:] = [r for r in conn.pending_control_requests if r not in mine]
    return mine


def leave_requests(conn: DashboardHost, to: str | None = None) -> None:
    """The requests of the chats left for ``to`` go (a switch of chat; with
    no ``to``, a Stop and a socket's end): the row has what was picked, and a
    model is owed to its session's engine, which takes it at its next send.
    A mode is never queued: the engine's own takes it at once or at its next
    reply's start (``RemoteExecutionLayer.change_mode``)."""
    kept = take_requests(conn, to) if to else []
    for r in conn.pending_control_requests:
        if r.subtype == "set_model" and r.session_id:
            owe_engine_model(r.session_id, r.kwargs.get("model") or "")
    conn.pending_control_requests[:] = kept


# Sessions whose engine still runs its earlier model after a pick made while
# a reply ran on a turn its socket left or stopped: the pick reached the row
# at once; the engine's own model follows at the session's next send, while
# the row still names it (a socket's deferral goes with the socket).
_ENGINE_MODEL_OWED_MAX = 4096
_engine_model_owed: dict[str, str] = {}


def owe_engine_model(sid: str, model: str) -> None:
    _engine_model_owed.pop(sid, None)
    if len(_engine_model_owed) >= _ENGINE_MODEL_OWED_MAX:
        _engine_model_owed.pop(next(iter(_engine_model_owed)))
    _engine_model_owed[sid] = model


def take_owed_engine_model(sid: str) -> str:
    return _engine_model_owed.pop(sid, "") if sid else ""


async def apply_owed_model(layer, sid: str, chat_id: str) -> None:
    """Give a live session's engine the model a pick made while a reply ran,
    on a socket that left it or stopped it, while the chat's row still names
    that model (a later choice by anyone wins)."""
    owed = take_owed_engine_model(sid)
    if not owed or layer is None:
        return
    from storage import database as task_store
    if ((await run_db(task_store.get_chat, chat_id) or {}).get("model") or "") != owed:
        return
    caps = layer.capabilities_for(sid)
    if "set_model" not in (caps.control_commands if caps.supports_control_commands else []):
        return
    try:
        await layer.change_model(sid, owed)
        logger.info("WS dashboard: session %s takes the model %s picked while it worked",
                    sid[:8], owed)
    except Exception as e:  # noqa: BLE001  # a change the engine refuses is logged, the chat keeps its session
        logger.warning("Owed model change failed for session %s: %s", sid[:8], e)


# -- what a page is told ----------------------------------------------------------

def shown_mode(session_id: str, chat: dict) -> str:
    """The mode a page is told for a chat's session: the recorded one, the
    chat's own for a session that recorded none, else Ask. Never the gate's
    ``auto`` (``get_session_mode``), which is a task's or a call's."""
    return recorded_session_mode(session_id) or chat.get("permission_mode") or ASK_MODE
