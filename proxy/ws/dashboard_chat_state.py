"""A chat's state as a dashboard socket finds it: the restore payload (the newest page
of history, the cost, the todos and the goal), whether its session process lives,
whether a task run is still active on it, and when a streaming turn counts as wedged."""

import json
import logging
from typing import cast

import psycopg

from core.events import tool_roles
from core.events.stream_pump import _active_pumps
from core.session import session_kind
from storage import database as task_store
from storage.automation import run_status
from ws import wire_events as wire

logger = logging.getLogger("otodock")


# A remote turn whose satellite event stream was severed (e.g. a reconnect
# orphaned the session queue) leaves its producer parked on q.get() with no
# activity; its pump never finishes, so a resume would re-attach to a zombie
# that re-shows "streaming" forever. If a pump claims to be streaming but its
# remote session has been idle longer than this, treat it as wedged and reap it
# (well below the 300s producer ceiling; a healthy turn advances last_activity
# on every event so it never trips this).
STALE_TURN_SECS = 90.0


# Chat history loads the newest page; older turns lazy-load on scroll-up via
# GET /v1/chats/{id}?before_id= (see api/agents/chats.py, which mirrors this size).
_CHAT_PAGE = 50


def _chat_cost(chat_ids: list[str]) -> dict:
    """The cost gauge's word over the view's FULL history: a page of a long
    turn's own steps holds no cost row, and the gauge must still hide a
    subscription's estimate. ``billed`` is the account of a turn in flight
    (``session_cost_billed``), else the newest turn's stamped flag, shown when
    neither says; ``fees`` sums every tool fee row (money on any account)."""
    from services.engines import subscription_pool
    turn, fee_rows = task_store.get_cost_rows(chat_ids, wire.METADATA, wire.MCP_COST)
    live = next((p for c in chat_ids if (p := _active_pumps.get(c)) is not None and not p.is_done), None)
    if live is not None:
        billed = subscription_pool.session_cost_billed(live.session_id)
    else:
        billed = (turn or {}).get("cost_billed") is not False
    fees = 0.0
    for row in fee_rows:
        try:
            fees += max(0.0, float(row.get("cost_usd") or 0))
        except (TypeError, ValueError):
            continue
    return {"billed": billed, "fees": round(fees, 6)}


def _build_chat_restore(chat_id: str, related: list[str] | tuple[str, ...] = ()) -> dict:
    """Panel-restore state computed from FULL history (window-independent), so the
    TODO panel + meeting state survive the lazy-load message window on an idle
    reload — the frontend no longer scans the loaded messages for them. For an
    ACTIVE session the pump's live_state overrides this (sent after chat_history).
    ``cost`` covers the sibling runs a task chat's view carries (``related``)."""
    meeting = None
    m = task_store.get_active_meeting_for_chat(chat_id)
    # The row turns ``concluded`` only after the meeting's pump and its
    # sessions are torn down, while the pump persisted ``meeting_concluded``
    # before its all_done: a meeting whose end the chat already holds is over
    # (the post-turn re-send must not bring the indicator back).
    if m and task_store.chat_has_meeting_event(
            chat_id, wire.SUBTYPE_MEETING_CONCLUDED, m.get("id") or ""):
        m = None
    if m:
        try:
            participants = json.loads(m.get("participants") or "[]")
        except (ValueError, TypeError):
            participants = []
        if not isinstance(participants, list):
            participants = []
        # The DB column stores SLUG STRINGS; the live `meeting_started` event
        # sends {slug, display_name, color} objects and the frontend renders
        # that shape (MeetingIndicator crashed the whole app on the string
        # form). Enrich to the same object shape the orchestrator emits.
        from storage.agents import agent_store as _agent_store
        enriched = []
        for p in participants:
            if isinstance(p, dict):
                enriched.append(p)
                continue
            slug = str(p)
            a = _agent_store.get_agent(slug) or {}
            enriched.append({
                "slug": slug,
                "display_name": a.get("display_name", slug),
                "color": a.get("color", ""),
            })
        meeting = {
            "active": True,
            "participants": enriched,
            "max_turns": m.get("max_turns") or 30,
        }
    # Codex thread goal — chats.thread_goal JSON (NULL/garbage → no goal).
    goal = None
    raw_goal = (task_store.get_chat(chat_id) or {}).get("thread_goal")
    if raw_goal:
        try:
            parsed = json.loads(raw_goal)
            if isinstance(parsed, dict):
                goal = parsed
        except (ValueError, TypeError):
            pass
    return {"todos": task_store.get_last_todo_snapshot(chat_id, tool_roles.TODO_SNAPSHOT), "meeting": meeting,
            "goal": goal, "cost": _chat_cost([chat_id, *related])}


async def chat_process_alive(chat: dict) -> bool:
    """Is the chat's session PROCESS alive right now — the one predicate behind
    the cross-engine switch gate and the client's ``process_alive`` signal.

    Registry membership picks the layer (the stored execution_path may be
    stale relative to where the session actually lives — same trap
    ``_close_chat_session`` documents). All checks are in-memory dict lookups;
    no RPC. Rules:
      - a live interactive PTY for the chat counts (any target);
      - a remote session counts when alive OR grace-held (a satellite WS blip
        deregisters the machine, so ``is_session_alive`` alone reads a
        reconnecting session as dead — it will be re-adopted);
      - direct-llm sessions NEVER count: no OS process exists and every turn
        rebuilds full DB history, so there is nothing to lose by abandoning
        one (its in-memory object reads "alive" until idle-reap, which would
        otherwise block switching for no benefit).
    """
    from core.session import interactive_session

    chat_id = chat.get("id") or ""
    if interactive_session.find_live_for_chat(chat_id) is not None:
        return True
    sid = chat.get("session_id") or ""
    if not sid:
        return False
    try:
        from core.session.session_manager import live_session
        live = live_session(sid)
        if live is None:
            return False
        if live.machine_id:
            if await live.layer.is_session_alive(sid):
                return True
            return live.grace
        # An engine with no OS process is excluded: its in-memory session
        # object reads "alive" with nothing behind it, and abandoning one
        # loses nothing (it rebuilds full history from the DB).
        if live.layer.capabilities.runtime.has_os_process:
            return bool(await live.layer.is_session_alive(sid))
    except Exception:  # noqa: BLE001  # a liveness probe across engines and machines: a failure reads as dead
        logger.debug("chat_process_alive: liveness probe failed for %s",
                     sid[:8], exc_info=True)
    return False


def task_run_active(chat_id: str) -> bool:
    """True when a ``task-`` chat's run row is still pending/running — run
    lifecycle a session-registry probe can't see: a PARKED run pre-admission
    (the chat row exists before the slot), the SPAWN window (session_id
    stamped minutes before any registry entry), and restart-recovery parking.
    The model/engine-switch surfaces must treat all of these as ALIVE — a
    rebind there would corrupt the run's usage attribution (the pump reads
    ``chats.model`` at record time) and can kill a launching run. Non-task
    chats and lookup errors return False (this augments, never replaces,
    ``chat_process_alive``)."""
    if not session_kind.is_task_chat_id(chat_id):
        return False
    try:
        run = (task_store.get_run(session_kind.run_id_of_chat(chat_id))
               or task_store.get_run_for_chat(chat_id))
        return bool(run) and run_status.is_live(cast("dict", run).get("status"))
    except psycopg.Error:
        logger.debug("task_run_active: lookup failed for %s", chat_id,
                     exc_info=True)
        return False


async def task_run_active_async(chat_id: str) -> bool:
    """``task_run_active`` with its two run reads on the DB executor — for
    the async handlers (non-task chats short-circuit without a job)."""
    if not session_kind.is_task_chat_id(chat_id):
        return False
    from storage.pg import run_db
    return await run_db(task_run_active, chat_id)
