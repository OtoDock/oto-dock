"""The sidebar's live frames for a chat: status, read, title, rows, goal, engine and
move frames sent to the connections of the people who see it."""

import logging

from services.notifications.audience import chat_status_targets
from services.notifications.connections import _user_connections, for_chat, hears_of
from ws import chat_phase, wire_events as wire

logger = logging.getLogger("otodock.notifications")


def broadcast_chat_status(owner_sub: str, chat_id: str, status: str, agent: str = "",
                          turn_for: dict | None = None, turn_over: bool = False) -> None:
    """Tell every dashboard connection that should see ``chat_id`` that it
    started or ended a turn, so the sidebar live-dot is correct even for chats
    generating in the BACKGROUND. Emitted by the pump on every turn start/end
    (viewed, detached, or headless) and by interactive sessions on turn-open
    transitions. ``status`` is a ``ws.chat_phase.WIRE_PHASES`` word —
    ``streaming`` or ``ready`` — and nothing else (a programming error, not a
    runtime condition: every emitter passes the constant). ``owner_sub`` is
    the chat row's owner; pass ``agent`` so shared-only chats (synthetic
    ``agent::`` owner) fan out to the agent's users instead of nobody.
    ``turn_for``: on a shared chat's ``streaming``, whose turn runs there
    (``turn_holder.line``); ``turn_over`` sends it as null, no turn holds the
    chat any more (a frame without it says nothing of the turn). Best-effort."""
    if status not in chat_phase.WIRE_PHASES:
        raise ValueError(f"chat_status carries streaming or ready, not {status!r}")
    if not chat_id:
        return
    targets = chat_status_targets(owner_sub, agent)
    for sub in targets:
        for c in for_chat(sub, agent):
            c.queue.put_nowait({"type": wire.CHAT_STATUS, "chat_id": chat_id, "status": status,
                                **({"turn_for": turn_for} if turn_for or turn_over else {})})
    # The catalog's ``sessions`` feed rides the live queue (drained during a
    # turn), never the notify queue above (drained between turns); the same
    # targets, so the fan-out is computed once.
    try:
        from services.apps import catalog
        catalog.chat_status_changed(targets, chat_id, status, agent)
    except Exception as e:  # noqa: BLE001  # the catalog delta is best effort, the broadcast already went out
        logger.debug("catalog sessions delta: %s", e)


def broadcast_chat_read(owner_sub: str, chat_id: str, agent: str = "") -> None:
    """Tell every dashboard connection that should see ``chat_id`` that its
    unread marker cleared (someone opened the chat) — same fan-out as
    ``broadcast_chat_status``, so a shared-only chat clears on every user's
    sidebar and a user's other tabs stay in sync. Best-effort."""
    if not chat_id:
        return
    for sub in chat_status_targets(owner_sub, agent):
        for c in for_chat(sub, agent):
            c.queue.put_nowait({"type": wire.CHAT_READ, "chat_id": chat_id})


def broadcast_engine_switched(
    owner_sub: str, chat_id: str, execution_path: str, model: str,
    agent: str = "",
) -> None:
    """Tell every dashboard connection that should see ``chat_id`` that it now
    runs on a different execution engine (the cross-engine resume switch), so
    a second tab's locked model dropdown re-homes instead of lying about the
    old engine. Same fan-out as ``broadcast_chat_status``; the acting socket
    also gets a direct ack, so receivers must treat the frame as idempotent.
    Best-effort."""
    if not chat_id:
        return
    for sub in chat_status_targets(owner_sub, agent):
        for c in for_chat(sub, agent):
            c.queue.put_nowait({
                "type": wire.ENGINE_SWITCHED, "chat_id": chat_id,
                "execution_path": execution_path, "model": model,
            })


def chat_focused_subs(chat_id: str) -> set[str]:
    """The people with a tab that says it shows ``chat_id`` (the focus a
    client sets: a caller checks each one's read access before trusting it)."""
    return {sub for sub, conns in list(_user_connections.items())
            for c in list(conns) if c.focus and c.focus.get("chat_id") == chat_id}


def _send_move_frame(owner_sub: str, agent: str, actor_sub: str, frame: dict,
                     readers: frozenset[str] | set[str]) -> None:
    """One move frame to the chat's audience (``chat_status_targets``), the
    person who moved it, and a focused tab of a person in ``readers`` (one who
    may read the chat, checked by the caller: an admin reading a colleague's
    chat)."""
    chat_id = frame.get("chat_id") or ""
    if not chat_id:
        return
    subs = set(chat_status_targets(owner_sub, agent))
    if actor_sub:
        subs.add(actor_sub)
    for sub, conns in list(_user_connections.items()):
        for c in list(conns):
            focused = bool(c.focus and c.focus.get("chat_id") == chat_id)
            if (sub in subs and hears_of(c, agent)) or (focused and sub in readers):
                c.queue.put_nowait(frame)


def broadcast_chat_moved(owner_sub: str, agent: str, actor_sub: str, frame: dict, *,
                         readers: frozenset[str] | set[str] = frozenset()) -> None:
    """Tell every dashboard connection that sees a chat that it moved to
    another place, or that its move did not finish (``frame``: the
    ``chat_moved`` fields; the audience and ``readers`` as
    ``_send_move_frame``). A viewing tab opens the chat again where it went;
    the move's own socket gets no other answer. Best-effort."""
    _send_move_frame(owner_sub, agent, actor_sub, {"type": wire.CHAT_MOVED, **frame}, readers)


def broadcast_chat_move_progress(owner_sub: str, agent: str, actor_sub: str, frame: dict, *,
                                 readers: frozenset[str] | set[str] = frozenset()) -> None:
    """A running move's progress (``frame``: the ``chat_move_progress``
    fields) to the same connections as ``chat_moved``. Not kept in a full
    notify queue: the next frame, or the move's outcome, supersedes it."""
    _send_move_frame(owner_sub, agent, actor_sub,
                     {"type": wire.CHAT_MOVE_PROGRESS, **frame}, readers)


def broadcast_goal_update(user_sub: str, chat_id: str, goal: dict | None, *, agent: str) -> None:
    """Tell a user's dashboard connections on the chat's ``agent`` that ``chat_id``'s codex
    thread goal changed OUTSIDE a turn (codex accounts goal progress at turn
    stop, so the final update — often the completion — lands after
    turn/completed with no pump to carry it). ``goal=None`` clears the panel.
    The frontend's per-chat frame gate scopes it to the viewing client.
    Best-effort, sync (mirrors broadcast_chat_status)."""
    if not chat_id or not user_sub:
        return
    for c in for_chat(user_sub, agent):
        c.queue.put_nowait({"type": wire.GOAL_UPDATE, "chat_id": chat_id, "goal": goal})


def broadcast_chat_rows(user_sub: str, chat_id: str, agent: str) -> None:
    """Tell a user's dashboard connections that new HISTORY rows were persisted
    for an interactive chat (transcript tail batch). The frontend uses it to
    live-refresh an open rich-history view (the terminal ⇄ transcript toggle);
    everything else ignores it. Deliberately payload-free (no row content) —
    the viewer refetches through the normal authorized GET. Best-effort, sync
    (mirrors broadcast_chat_title)."""
    if not chat_id or not user_sub:
        return
    for c in for_chat(user_sub, agent):
        c.queue.put_nowait(
            {"type": wire.CHAT_ROWS, "chat_id": chat_id, "agent": agent})


def broadcast_chat_title(user_sub: str, chat_id: str, title: str, agent: str = "") -> None:
    """Tell every dashboard connection that should see ``chat_id`` that it was
    (re)titled, so the sidebar + Active-now rows update without waiting for a
    navigation refetch. Used by the transcript tailer to surface the backfilled
    title of an interactive chat (which can't title at send-time). Same
    ``title_updated`` event the headless send-path emits per-socket; the
    frontend's onTitleUpdated refetches the list. Fan-out mirrors
    ``broadcast_chat_status`` — pass ``agent`` so a shared-only chat's synthetic
    ``agent::`` owner reaches the agent's users instead of nobody. Best-effort."""
    if not chat_id or not user_sub:
        return
    for sub in chat_status_targets(user_sub, agent):
        for c in for_chat(sub, agent):
            c.queue.put_nowait({"type": wire.TITLE_UPDATED, "chat_id": chat_id, "title": title})
    # The catalog's ``sessions`` feed carries the title too (a chat created
    # untitled is filled in when the title lands). The row's agent as the
    # caller holds it, an empty one included: the catalog reads the chat
    # row only for a caller that passes none.
    try:
        from services.apps import catalog
        catalog.chat_meta_changed(chat_id, {"title": title}, owner=user_sub, agent=agent)
    except Exception as e:  # noqa: BLE001  # the catalog delta is best effort, the broadcast already went out
        logger.debug("catalog sessions title delta: %s", e)
