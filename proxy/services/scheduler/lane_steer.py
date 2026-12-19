"""A delegated follow-up onto a lane that is WORKING steers its live turn.

``delegate(continue_id=…)`` becomes a run of its own that waits for the
lane's turn to end (``lanes._settle_prior_lane``), never ending it. When the
running turn is the lane's own delegate run for the same person, reporting
to the same caller, the follow-up belongs INSIDE that turn — the engine
reads it at its next tool boundary, nothing is interrupted, background work
survives, and the run's report covers it. That is the dashboard's steer
branch (``ws/dashboard_dispatch._on_chat``) applied to the delegation API.

Every ``core.*`` import stays function-local so the standalone scheduler can
import this package without the platform.
"""

import functools
import json
import logging
from typing import TYPE_CHECKING, NamedTuple, cast

from services.scheduler import lanes, task_kinds
from storage import database as task_store
from storage.automation import run_status

if TYPE_CHECKING:
    from core.events.stream_pump import ChatStreamPump

logger = logging.getLogger("otodock.scheduler")


class RoundTask(NamedTuple):
    """What ``interactive.lane_terminal`` reads of the running round's task."""
    created_by: str
    role_cap: str


def running_delegate_run(chat_id: str) -> dict | None:
    """The delegate run currently driving ``chat_id``, or None."""
    runs = task_store.list_runs(limit=5, chat_id=chat_id, status=run_status.RUNNING)
    for run in runs:
        if run.get("task_type") == task_kinds.DELEGATE:
            return run
    return None


async def try_steer_continue(
    chat: dict, prompt: str, *, parent_chat_id: str, source_agent: str, created_by: str,
    cap: str = "",
) -> dict | None:
    """Steer ``prompt`` into the worker chat's running delegate turn.

    Steers only when every condition holds — a live pump on the chat whose
    kind takes a steer and is a task lane (a person's own dashboard turn on
    the worker chat keeps today's queued run), or with no pump a live terminal
    the one answer lets the running round drive (``interactive.lane_terminal``:
    a person's own terminal is theirs alone), a RUNNING delegate run on the
    chat whose callback anchor is this caller's chat (the run's report goes
    where this follow-up's answer must go) and whose creator is this
    follow-up's (``created_by``: the round acts for the same person, or is
    the agent's own as this one is) and, for a follow-up that keeps a
    capped session's role (``cap``), whose own stored role is at or below it
    (``chat_rebuild.within_cap``), a layer that declares steering, and an
    accepted steer. Returns the spawn response for the running run
    (``steered: True``) or None, in which case the caller queues a run
    exactly as before. Accept is exactly-once: an accepted steer never also
    creates a run."""
    from core.events import chat_writer, input_queue
    from core.events.common_events import TurnInput
    from core.events.stream_pump import _active_pumps
    from core.session import session_kind
    from core.session.session_delivery import chat_layer
    from services.scheduler import interactive
    from storage.pg import run_db

    chat_id = chat.get("id", "")
    if not chat_id or not parent_chat_id:
        return None
    pump = _active_pumps.get(chat_id)
    terminal = None
    if pump is not None and not pump.is_done:
        if getattr(pump, "source_type", "") != session_kind.TASK.source_type:
            return None
    elif (await interactive.lane_terminal(chat_id)).terminal is None:
        # No pump and no live terminal: nothing to steer into.
        return None
    run = await run_db(running_delegate_run, chat_id)
    if not run:
        return None
    task_row = await run_db(task_store.get_dynamic_task, run.get("task_id") or "")
    if (not task_row or (task_row.get("on_complete_chat_id") or "") != parent_chat_id
            or (task_row.get("created_by") or "") != created_by):
        return None
    from core.session.chat_rebuild import within_cap
    if not within_cap(cap, run.get("role_cap") or ""):
        return None
    if pump is None or pump.is_done:
        # No pump: the lane may be a live terminal the running round drives
        # (a fresh interactive round, a borrowed one), and the follow-up goes
        # into it the same way, covered by that round's report. Only when the
        # one answer lets that round drive it: a refusal queues a round.
        found = await interactive.lane_terminal(chat_id, RoundTask(
            created_by=task_row.get("created_by") or "", role_cap=run.get("role_cap") or ""))
        if found.terminal is None or found.refusal:
            return None
        terminal = found.terminal
    # The row and the live bubble, in the shape the runner gives a run's
    # prompt: the user row wears the delegating agent's badge.
    meta = await run_db(lanes.prompt_row_meta, source_agent, chat.get("agent") or "")
    if terminal is not None:
        # Steered into an open turn, pasted at quiescence otherwise. The
        # row (the card the lane shows) is written from the injection, after
        # what the terminal produced before it read the prompt, and the
        # tailer skips the journaled copy (the item is noted); a refused
        # queue writes nothing, the run the caller then starts does. No
        # frame: the terminal shows the text, the rich view gets the row
        # with the next history delta.
        def _persist_row() -> None:
            chat_writer.submit(
                chat_id,
                functools.partial(task_store.add_chat_message, chat_id, "user", prompt,
                                  event_data=json.dumps(meta)),
                label="lane_steer_prompt",
            )
        if terminal.queue_prompt(
            prompt, "delegate_continue", steer=True, chat_id=chat_id, note=True,
            on_injected=_persist_row,
        ) is None:
            return None
        logger.info(
            "lane steer: follow-up queued on the live terminal of run=%s "
            "chat=%s by %s", run['id'], chat_id[:8], source_agent
        )
        return {
            "task_id": run.get("task_id"),
            "run_id": run["id"],
            "chat_id": chat_id,
            "agent": chat.get("agent"),
            "steered": True,
        }
    pump = cast("ChatStreamPump", pump)  # no terminal: the live pump's branch
    layer = await chat_layer(chat)
    if layer is None:
        return None
    try:
        caps = layer.capabilities_for(pump.session_id)
        if not caps.behaviour.supports_steer:
            return None
        accepted = await layer.steer(pump.session_id, prompt)
    except Exception:  # noqa: BLE001  # a failed steer falls back to a fresh turn
        logger.warning(
            "lane steer: attempt failed for chat=%s", chat_id[:8], exc_info=True,
        )
        return None
    if not accepted:
        return None

    # The frame fans to every viewer of the lane through the pump. Recorded
    # by the pump in stream order: the blocks the worker produced before it
    # are saved first, so the row sorts where the engine read it.
    qi = input_queue.QueuedInput(queue_id="", chat_id=chat_id, author_sub="",
                                 item=TurnInput(prompt))
    if not pump.record_steer(qi, extra_meta=meta, frame_extra={"event_data": meta}):
        await input_queue.record_steer_late(chat_id, qi, pump, extra_meta=meta,
                                            frame_extra={"event_data": meta})
    logger.info(
        "lane steer: follow-up steered into run=%s chat=%s "
        "by %s", run['id'], chat_id[:8], source_agent
    )
    return {
        "task_id": run.get("task_id"),
        "run_id": run["id"],
        "chat_id": chat_id,
        "agent": chat.get("agent"),
        "steered": True,
    }
