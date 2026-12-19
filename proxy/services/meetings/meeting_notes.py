"""The lines a meeting writes beside its turns: the system notes drained to the
moderator, a participant's departure, the ending's words and the host chat's note
when the meeting ends."""

import asyncio
import contextlib
import json
import logging
from datetime import datetime, timezone

from core.events.common_events import SYSTEM, CommonEvent
from core.events.stream_pump import ChatStreamPump
from core.session import session_kind
from core.session.session_state import cleanup_meeting_session_info
from services.meetings.meeting_context import departure_entry, parent_note
from services.meetings.meeting_sessions import _session_layer
from storage import database as task_store
from storage.agents import agent_store
from storage.pg import run_db
from ws import wire_events as wire

logger = logging.getLogger("otodock")


def _drain_system_notes(
    pump: ChatStreamPump, transcript: list[dict],
    pending: dict[str, list], moderator: str,
) -> None:
    """Deliver ``pump.system_queue`` entries to the moderator as system notes.

    The bg monitors' review nudges arrive via ``queue_pump_prompt(system=True)``
    → ``pump.system_queue`` — meetings have no WS turn loop to drain it, so
    without this the nudges would sit unread until meeting end. The note goes
    on the transcript (all agents see it) and queues the moderator, who
    decides which participant reviews the finished work.
    """
    while pump.system_queue:
        note = pump.system_queue.pop(0)
        entry = {"agent": "system", "content": note,
                 "thinking": "", "tools": [], "role": "system"}
        transcript.append(entry)
        pending.setdefault(moderator, []).append(entry)


def _departed(active: list[str], meeting: dict | None) -> list[str]:
    """The agents of the round loop's list that the row's
    ``active_participants`` no longer holds; none when the row or its list
    cannot be read; the loop never takes an agent back from the row."""
    if not meeting:
        return []
    try:
        row_active = json.loads(meeting.get("active_participants") or "")
    except (TypeError, ValueError):
        return []
    if not isinstance(row_active, list):
        return []
    return [a for a in active if a not in row_active]


async def _note_departure(agent_slug: str, transcript: list[dict]) -> dict | None:
    """The departure's line on the transcript (``departure_entry``); returns
    the agent's row for the caller's announcement."""
    ad = await run_db(agent_store.get_agent, agent_slug)
    transcript.append(departure_entry(agent_slug, (ad or {}).get("display_name", agent_slug)))
    return ad


async def _announce_departure(
    agent_slug: str, agent_sessions: dict[str, str], event_queue: asyncio.Queue,
    transcript: list[dict],
) -> None:
    """A participant is out of the meeting: the others read it in their next
    prompt, the dashboard greys it out, its hook route is dropped and its
    session closes now (the meeting's end closes every session again, which a
    closed one tolerates)."""
    ad = await _note_departure(agent_slug, transcript)
    await event_queue.put(CommonEvent(type=SYSTEM, data={
        "subtype": wire.SUBTYPE_MEETING_AGENT_LEFT,
        "agent": agent_slug,
        "agent_display_name": (ad or {}).get("display_name", agent_slug),
        "agent_color": (ad or {}).get("color", ""),
    }))
    sid = agent_sessions.get(agent_slug, "")
    cleanup_meeting_session_info(sid)
    if sid:
        with contextlib.suppress(Exception):
            layer = _session_layer(sid, agent_slug)
            await layer.close_session(sid)


_ENDED, _STOPPED, _FAILED = "ended", "stopped", "failed"


async def _leave_parent_note(meeting_id: str, transcript: list[dict], turns: int,
                             ending: str, *, summary: bool) -> None:
    """Store the host chat's note (``meeting_context.parent_note``) as a
    note in the chat's pending wakes (``WAKE_NOTE``): the chat's next typed
    message claims and prepends it, and nothing runs it as a turn of its own
    (the redelivery sweeps, a pump end and a terminal's start leave it).
    Only for a meeting that ended (a stop or a shutdown cancels the
    producer, an error fails it) with at least one turn, never on a task
    run's chat (its run takes the summary as its result). ``summary``: the
    moderator ended it, so its last turn is the meeting's summary."""
    if ending != _ENDED or turns <= 0:
        return
    try:
        meeting = await run_db(task_store.get_meeting, meeting_id)
        chat_id = (meeting or {}).get("parent_chat_id") or ""
        if (not meeting or not chat_id or session_kind.is_task_chat_id(chat_id)
                or meeting.get("parent_run_id")):
            return
        moderator = meeting.get("moderator", "")
        last_words = next((e.get("content") or "" for e in reversed(transcript)
                           if e.get("agent") == moderator), "")

        def _write() -> bool:
            from auth.providers import acting_role_of
            chat = task_store.get_chat(chat_id)
            if not chat:
                return False
            slugs = json.loads(meeting.get("participants") or "[]")
            names = [(agent_store.get_agent(a) or {}).get("display_name", a) for a in slugs]
            creator = meeting.get("created_by") or ""
            person = creator if creator and task_store.get_user(creator) else ""
            role = acting_role_of(person, chat.get("agent") or "") if person else ""
            note = parent_note(
                meeting, turns=turns, names=names, last_words=last_words, summary=summary,
                ended_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
            )
            return bool(task_store.append_pending_delegate_wake(
                chat_id, note, person=person, role=role, note=True))

        if await run_db(_write):
            logger.info("Meeting %s: its note waits for chat %s's next typed message",
                        meeting_id, chat_id[:8])
    except Exception:  # noqa: BLE001  # the host chat's note is best effort; the meeting's end must go out
        logger.warning("Meeting %s: the host chat's note was not stored", meeting_id, exc_info=True)
