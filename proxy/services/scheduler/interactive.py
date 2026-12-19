"""Interactive (PTY) task runs: the max-time backstop, ``_run_interactive_task``
and the session close.

One piece of the task scheduler; ``services/scheduler/scheduler.py`` is the
facade that assembles them and holds the registry API. Every ``core.*`` and
service import stays function-local so the standalone scheduler can import
this package without the platform.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

import config

logger = logging.getLogger("otodock.scheduler")


# Hard max-time backstop for an interactive task run:
# if the turn-end signal never lands (CLI hung / crashed), the run is failed with
# a clear timeout rather than awaiting forever. Reuses the CLI turn ceiling (2h).
INTERACTIVE_TASK_MAX_S = float(getattr(config, "INTERACTIVE_TASK_MAX_S", config.CLAUDE_TIMEOUT))


#: How often a run reads whether its terminal still lives while it waits for
#: its turn's end.
TURN_POLL_S = 5.0

#: The runs that drive their own terminal now, by its session id: a machine
#: that comes back without the terminal names the run on the chat's record
#: (``machine_sessions.terminals_lost``).
_driving: dict[str, str] = {}


def driving_run(session_id: str) -> str:
    """The run that drives the terminal ``session_id`` now, ``""`` for none."""
    return _driving.get(session_id, "")


class _InteractiveSessionDied(RuntimeError):
    """The interactive worker's PTY ended before the turn-end signal.

    ``had_viewer`` distinguishes a deliberate user stop (someone was watching
    the PTY and closed/killed the CLI → the run reports "user_interrupted")
    from an unattended crash (plain "failed")."""

    def __init__(self, message: str, *, had_viewer: bool = False):
        super().__init__(message)
        self.had_viewer = had_viewer


async def _run_interactive_task(
    session_id: str, chat_id: str, prompt: str, first_prompt_in_argv: bool, *, run_id: str = "",
) -> None:
    """Drive a FRESH interactive task to completion.

    There is no pump for an interactive session (the PTY emits raw bytes, not
    CommonEvents), so completion is detected from the turn-end signal: the
    transcript/rollout tailer (already running on the output-quiet debounce +
    close + reaper sweep) fires ``interactive_session.on_turn_complete`` once a
    turn ends with the bg ``SubagentRegistry`` empty + min-turn-time elapsed. We
    register that callback, inject the cold first prompt, and await it under a
    hard max-time backstop. The tailer has already persisted the turns to
    ``chat_messages`` by the time it fires, so the caller's ``lanes._collect_task_output``,
    the run's end and its delivery work unchanged. A terminal its machine
    came back without (``machine_sessions.lost_by_its_machine``) leaves the
    run ``run_id`` live for the continue pass, which the record of the
    chat names it to (``LeftForReopen``)."""
    from core.session import interactive_session
    from core.session.transcript_tool_events import drop_sent_prompt, note_sent_prompt

    isess = interactive_session.get(session_id)
    if isess is None:
        raise RuntimeError("interactive task session was not registered")

    done = asyncio.Event()

    def _on_complete(_last_message: str) -> None:
        done.set()

    # Register BEFORE injecting the prompt so no turn can complete unobserved.
    isess.on_turn_complete = _on_complete
    # Cold first prompt: Codex fresh delivered it via the launch argv (auto-runs
    # after MCP warm; noted where the argv was decided); Claude needs the PTY
    # flush (buffered behind the readiness gate until the TUI accepts input).
    # A trailing CR submits. The prompt's row is the run's, so the text is
    # noted first and the transcript tailer skips the journaled copy; a write
    # that did not happen takes the note back.
    if not first_prompt_in_argv:
        note_sent_prompt(chat_id, prompt, owner=session_id)
        if not isess.submit_prompt(prompt):
            drop_sent_prompt(chat_id, prompt, owner=session_id)

    # Wait for the turn-end signal — but FAIL FAST if the PTY dies (CLI crash /
    # idle reap) instead of hanging until the max-time backstop. Poll liveness
    # between short waits on the completion event. (Without this, a Codex exit-1
    # on a bad config left the run stuck "running" for the full timeout.)
    if run_id:
        _driving[session_id] = run_id
    try:
        await _wait_turn_end(isess, done, run_id, TURN_POLL_S)
    finally:
        if _driving.get(session_id) == run_id:
            _driving.pop(session_id, None)


async def _wait_turn_end(isess, done: asyncio.Event, run_id: str, step: float) -> None:
    """``_run_interactive_task``'s wait for its turn's end."""
    from services.remote import machine_sessions
    waited = 0.0
    while True:
        try:
            await asyncio.wait_for(done.wait(), timeout=step)
            return  # turn completed (on_turn_complete fired)
        except asyncio.TimeoutError as exc:
            if not isess.alive:
                # The report that ends a terminal its machine lost marks it in
                # the step after: one turn of the loop reads that mark.
                await asyncio.sleep(0)
                if run_id and machine_sessions.lost_by_its_machine(isess):
                    from services.scheduler.task_run import LeftForReopen
                    raise LeftForReopen(run_id) from exc
                raise _InteractiveSessionDied(
                    "Interactive task session ended before completing "
                    "(the CLI exited or was reaped)",
                    had_viewer=isess.had_viewer,
                ) from exc
            waited += step
            if waited >= INTERACTIVE_TASK_MAX_S:
                raise RuntimeError(
                    f"Interactive task did not complete within "
                    f"{int(INTERACTIVE_TASK_MAX_S)}s (no turn-end signal)"
                ) from exc


# Per-chat terminal holds: the rounds that drive a chat's interactive
# terminal (a fresh interactive round, a borrowed round) serialize on one
# lock per chat, so a continue for another caller waits for the round in
# flight instead of steering into its turn and reporting its output twice.
_terminal_locks: dict[str, asyncio.Lock] = {}
_TERMINAL_HOLD_CEILING_S = 1800.0


class TerminalHold:
    """A held per-chat terminal lock; ``release`` is idempotent. The lock
    stays in the table: a waiter already holds a reference to it, so
    dropping the entry on release would let a third round take a fresh one."""

    def __init__(self, chat_id: str, lock: asyncio.Lock) -> None:
        self.chat_id = chat_id
        self._lock: asyncio.Lock | None = lock

    def release(self) -> None:
        lock, self._lock = self._lock, None
        if lock is not None and lock.locked():
            lock.release()


async def hold_terminal(chat_id: str) -> TerminalHold:
    """Take the chat's terminal hold, waiting out a round in flight (bounded
    like the lane quiescence wait: past the ceiling the round proceeds)."""
    lock = _terminal_locks.setdefault(chat_id, asyncio.Lock())
    try:
        await asyncio.wait_for(lock.acquire(), timeout=_TERMINAL_HOLD_CEILING_S)
    except asyncio.TimeoutError:
        logger.warning(
            "Terminal hold ceiling reached for chat %s "
            "(%ss) — proceeding",
            chat_id[:8], int(_TERMINAL_HOLD_CEILING_S)
        )
        return TerminalHold(chat_id, asyncio.Lock())
    return TerminalHold(chat_id, lock)


class LaneTerminal(NamedTuple):
    """A chat's live terminal as a delegated round meets it: the terminal
    (None when the chat has none) and why the round may not drive it ("" when
    it may, or when no round asked)."""
    terminal: Any
    refusal: str


async def lane_terminal(chat_id: str, task=None) -> LaneTerminal:
    """The one answer to what terminal the chat has for a round: a live one is
    there whoever holds it, so no reader takes a terminal the round may not
    drive for none. With ``task``, the round drives it only when it is who the
    round is (``spender.names_the_round``: a typist's in a chat the agent
    works in as itself is theirs alone) and the person and role rules let it
    (``terminal_refusal``)."""
    from core.config import spender
    from core.session import interactive_session
    from storage.pg import run_db
    live = interactive_session.find_live_for_chat(chat_id)
    if live is None or not live.alive:
        return LaneTerminal(None, "")
    if task is None:
        return LaneTerminal(live, "")
    if not await run_db(spender.names_the_round, chat_id, live.session_id):
        return LaneTerminal(live, TERMINAL_HOLDS_LANE)
    return LaneTerminal(live, terminal_refusal(live, task))


#: Why a follow-up's round does not drive the chat's live terminal.
TERMINAL_OF_ANOTHER = ("This chat's live terminal belongs to another person; "
                       "a delegated follow-up cannot drive it.")
TERMINAL_ABOVE_ROLE = ("This chat's live terminal runs at a higher role than this follow-up "
                       "may use. Send the follow-up again once the terminal is closed.")
#: A round whose lane a person's terminal holds: there before the round, or
#: opened while it started (``SessionHeld``). It names no place: the
#: delegating chat's people may not know of that person's computer.
TERMINAL_HOLDS_LANE = ("A person has this chat open in a terminal, so the agent could not continue it. "
                       "Send the follow-up again once that terminal is closed.")


def terminal_refusal(isess, task) -> str:
    """Why a round does not drive the chat's live terminal ``isess``, "" when
    it may or there is none. The terminal runs as whoever warmed it, with
    their token, role and subscription: a round for someone else never
    drives it, and neither does a round whose stored role is below the role
    the terminal was built with (``chat_rebuild.within_cap``)."""
    if isess is None:
        return ""
    if not isess.may_drive(task.created_by):
        return TERMINAL_OF_ANOTHER
    from core.session import chat_rebuild, session_state
    if not chat_rebuild.within_cap(task.role_cap, session_state.built_role(isess.session_id)):
        return TERMINAL_ABOVE_ROLE
    return ""


def terminal_ending(isess):
    """The typed ending a run reads from a terminal it drove or borrowed, with
    no pump of its own: its limit while the limit holds, else the last turn's
    ending (None for a turn that ended clean)."""
    if isess is None:
        return None
    mark = isess.limit_mark
    return mark.ending if mark is not None and mark.holds() else isess.last_ending


async def _run_borrowed_terminal_turn(
    isess, prompt: str, *, persist_row: Callable[[], Awaitable[int]] | None = None,
    cap: str = "",
) -> int:
    """Drive a delegated follow-up through a LIVE interactive terminal the
    round did not spawn: queue the prompt for injection (steered into an
    open turn, pasted at quiescence otherwise) and wait for the first turn
    end AFTER it was injected — the person's own in-flight turn cannot
    satisfy it, since the waiter is armed by the injection hook, which the
    drain calls right after the paste with no yield in between. The tailer
    persists the turn, so the caller's output collection and delivery work
    unchanged; the prompt's own row (``persist_row``, the run's job) is
    written from the same hook, after what the terminal produced before it
    read the prompt, and the tailer skips the journaled copy (the queued
    item is noted). The item keeps the round's stored role (``cap``), so a
    hand-back never joins a turn that may run above it. Returns the row's
    id, 0 when none was written. A cancel drops the prompt if it is still
    queued and leaves the terminal alone."""
    if isess.limit_ending() is not None:
        # The terminal is at its usage limit: the follow-up is not typed, and
        # the round ends with the limit (the run reads it before it asks).
        return 0
    injected = asyncio.Event()
    done = asyncio.Event()
    rows: list[Awaitable[int]] = []

    def _on_turn_end(_last_message: str) -> None:
        done.set()

    def _on_injected() -> None:
        injected.set()
        if persist_row is not None:
            rows.append(persist_row())
        isess.add_turn_end_waiter(_on_turn_end)

    item = isess.queue_prompt(
        prompt, "delegate_continue", steer=True, chat_id=isess.chat_id, note=True,
        on_injected=_on_injected, cap=cap,
    )
    if item is None:
        raise _InteractiveSessionDied(
            "the terminal closed before the follow-up could be queued",
            had_viewer=isess.had_viewer,
        )
    waited = 0.0
    _STEP = 5.0
    try:
        while True:
            try:
                await asyncio.wait_for(done.wait(), timeout=_STEP)
                return (await rows[0]) if rows else 0
            except asyncio.TimeoutError as exc:
                if not isess.alive:
                    raise _InteractiveSessionDied(
                        "the terminal closed before the follow-up's turn ended",
                        had_viewer=isess.had_viewer,
                    ) from exc
                waited += _STEP
                if waited >= INTERACTIVE_TASK_MAX_S:
                    raise RuntimeError(
                        f"The follow-up's turn did not end within "
                        f"{int(INTERACTIVE_TASK_MAX_S)}s (no turn-end signal)"
                    ) from exc
    finally:
        if not injected.is_set():
            isess.cancel_prompt(item)
        isess.remove_turn_end_waiter(_on_turn_end)


async def _close_interactive_task_session(session_id: str) -> None:
    """Tear down an interactive task's PTY session (no-op if it wasn't one).

    ``layer.close_session`` only closes pump/daemon sessions — an interactive
    session lives in ``core.session.interactive_session`` — so completion/cancel/failure
    cleanup must close it here too (its final tail persists any tail-end output,
    then the slot is released)."""
    try:
        from core.session import interactive_session
        await interactive_session.close_session(session_id, reason="task_end")
    except Exception:
        logger.exception("interactive task %s: session close failed", session_id[:8])
