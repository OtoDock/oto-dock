"""Who owns what is kept by a session's id: a start in flight, else the record.

A session is known by its id, and so is everything kept for it: what its
process gathered while it ran (waiting cards, remembered allows, registries)
and what its start registered (the context, the mode, the secrets, the home,
the seat, the slot). A close takes its record out first and clears by the id
last, and between the two it waits (for the engine's state, for the
machine's ack, for the disk). A start of the same id that runs inside that
wait owns what is there by the time the close's last lines run.

Three things keep them apart:

* A close holds its id while it runs (``closing``) and every start waits for
  the hold first (``wait_closed``): the layers' ``start_session`` and the
  adoptions of what a machine kept running. A hold older than ``HOLD_MAX_S`` no
  longer holds, so a close that hangs never keeps a chat from starting.
* Each start has a token while it is in flight (``starting``), and so has a
  door that builds for an id that lived before (``opening``): the build and
  the admission write by the id ahead of the layer's start.
* Every step that clears by the id asks first, right before it acts:
  ``free`` for what a start registered, ``alone`` for what a process
  gathered. A close that leaves the first kind marks the starts in flight
  (``leave_to_starts``), and one of them that comes to nothing gives it back
  (``give_back``).

Two records can share an id (a headless session beside a terminal). What is
kept is the one's whose life it is (``new_life``, made at every
registration): that one owns, and the other does not.

On the loop, but for ``free``, ``alone`` and ``is_closing``, which a worker
thread may ask: each reads a tuple or one key.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator

logger = logging.getLogger("otodock.session")

#: How long one close holds its id at most.
HOLD_MAX_S = 60.0
_POLL_S = 0.05

# session id -> the start times (monotonic) of its closes in flight.
_holds: dict[str, list[float]] = {}


class Start:
    """One start of an id in flight: a layer's (``live``), or the door's that
    builds for it. ``registered``: the id's state is this start's.
    ``owes``: a close left what is kept by the id to it. ``life`` and
    ``prior``: the life its registration made, and the one it found.
    ``replaced``: what its registration replaced under the id, for a start
    that fails beside a record (``session_state.put_back_registration``).
    ``has_queue``: the machine's queue of the id is this start's."""

    __slots__ = ("has_queue", "life", "live", "owes", "prior", "registered", "replaced", "session_id")

    def __init__(self, session_id: str, *, live: bool) -> None:
        self.session_id, self.live = session_id, live
        self.registered = self.owes = self.has_queue = False
        self.life: object | None = None
        self.prior: object | None = None
        self.replaced: dict | None = None


# session id -> its starts in flight. A tuple, replaced whole: a thread that
# reads it iterates one that nobody changes.
_starts: dict[str, tuple[Start, ...]] = {}

# The starts this task has open itself (``open_start``): its own undo of a
# failed start is not stopped by them.
_mine: contextvars.ContextVar[tuple[Start, ...]] = contextvars.ContextVar("my_starts", default=())

# The layer's starts this task runs (``starting``): a registration knows its own.
_running: contextvars.ContextVar[tuple[Start, ...]] = contextvars.ContextVar("running_starts", default=())

# session id -> the life its last registration made.
_lives: dict[str, object] = {}


# -- a close holds its id ----------------------------------------------------

@contextlib.contextmanager
def closing(session_id: str) -> Iterator[None]:
    """Hold ``session_id`` for one close, from the removal of its record to
    its last line. Counted: a second close of the id holds beside the first."""
    if not session_id:
        yield
        return
    began = time.monotonic()
    _holds.setdefault(session_id, []).append(began)
    try:
        yield
    finally:
        held = _holds.get(session_id)
        if held is not None:
            with contextlib.suppress(ValueError):
                held.remove(began)
            if not held:
                _holds.pop(session_id, None)


def is_closing(session_id: str) -> bool:
    """A close of ``session_id`` is in flight and still holds it."""
    held = _holds.get(session_id)
    if not held:
        return False
    now = time.monotonic()
    return any(now - began < HOLD_MAX_S for began in list(held))


def close_runs(session_id: str) -> bool:
    """A close of ``session_id`` is in flight, whatever its age."""
    return bool(_holds.get(session_id))


async def wait_closed(session_id: str) -> bool:
    """Wait for every close of ``session_id`` in flight, then for the disk work
    its closes left behind (``file_commit.behind``: its folders, its
    descriptor). Returns at once when there is none, and within
    ``HOLD_MAX_S`` for both together. True when the start goes on beside a
    close that still runs."""
    from core import file_commit
    began = time.monotonic()
    while True:
        if is_closing(session_id):
            # Each hold ages alone: closes that keep beginning are waited for
            # together no longer than the bound.
            while is_closing(session_id) and time.monotonic() - began < HOLD_MAX_S:  # noqa: ASYNC110  # the hold ends in a close's finally, on any loop: a poll misses none
                await asyncio.sleep(_POLL_S)
            waited = time.monotonic() - began
            if not close_runs(session_id):
                logger.info("session %s: its start waited %.2f s for its close", session_id[:8], waited)
        await file_commit.settled(session_id, max(0.0, HOLD_MAX_S - (time.monotonic() - began)))
        # A close may have begun inside that wait.
        if not is_closing(session_id) or time.monotonic() - began >= HOLD_MAX_S:
            break
    if close_runs(session_id):
        logger.warning("session %s: its close still runs after %.0f s, the start goes on",
                       session_id[:8], time.monotonic() - began)
        return True
    return False


# -- a start in flight -------------------------------------------------------

@contextlib.contextmanager
def starting(session_id: str) -> Iterator[Start]:
    """One layer's start of ``session_id``, from right after its
    ``wait_closed`` to its insert or its failure. At its end what a close
    left to it goes when nobody owns it (``give_back``)."""
    start = _begin(Start(session_id, live=True))
    _running.set((*_running.get(), start))
    try:
        yield start
    finally:
        _running.set(tuple(s for s in _running.get() if s is not start))
        end(start)


def current_start(session_id: str) -> Start | None:
    """The layer's start of ``session_id`` this task runs, None outside one."""
    return next((s for s in reversed(_running.get()) if s.session_id == session_id), None)


async def open_start(session_id: str) -> Start:
    """One door that builds for an id that lived before: its close is
    waited for, and from that moment to ``end`` the build, the admission and
    the layer's start are one start in flight. It makes nothing live by
    itself: a token of the id is judged by the layer's start."""
    await wait_closed(session_id)
    start = _begin(Start(session_id, live=False))
    _mine.set((*_mine.get(), start))
    return start


@contextlib.asynccontextmanager
async def opening(session_id: str) -> AsyncIterator[Start]:
    """``open_start``, for a door whose start ends with the block."""
    start = await open_start(session_id)
    try:
        yield start
    finally:
        end(start)


def _begin(start: Start) -> Start:
    if start.session_id:
        _starts[start.session_id] = (*_starts.get(start.session_id, ()), start)
    return start


def end(start: Start | None) -> None:
    """``start`` is over, whatever it came to. Safe to call again."""
    if start is None:
        return
    if start in _mine.get():
        _mine.set(tuple(s for s in _mine.get() if s is not start))
    sid = start.session_id
    held = _starts.get(sid, ())
    if start not in held:
        return
    left = tuple(s for s in held if s is not start)
    if left:
        _starts[sid] = left
    else:
        _starts.pop(sid, None)
    if start.owes:
        if left:
            leave_to_starts(sid)
        else:
            give_back(sid)


def start_in_flight(session_id: str) -> bool:
    """A layer's start of ``session_id`` is in flight (never a door's)."""
    return any(s.live for s in _starts.get(session_id, ()))


def any_start(session_id: str) -> bool:
    """A start of ``session_id`` is in flight: a layer's, or a door's that
    builds for it."""
    return bool(_starts.get(session_id))


def leave_to_starts(session_id: str) -> None:
    """What is kept by the id was left to the starts in flight: one that
    comes to nothing gives it back."""
    for start in _starts.get(session_id, ()):
        start.owes = True


# -- whose it is -------------------------------------------------------------

def new_life(session_id: str) -> object:
    """A registration of ``session_id``: what is kept by the id is this
    life's from here."""
    life = _lives[session_id] = object()
    return life


def life_of(session_id: str) -> object | None:
    return _lives.get(session_id)


def forget_life(session_id: str) -> None:
    _lives.pop(session_id, None)


def put_back_life(session_id: str, start: Start) -> None:
    """A start beside a record of the id failed: the life it found is the
    id's again, while its own is still the id's last."""
    if start.life is not None and life_of(session_id) is start.life:
        if start.prior is None:
            _lives.pop(session_id, None)
        else:
            _lives[session_id] = start.prior


def hand_on(start: Start) -> None:
    """``start`` failed while a later start of the id registered over it:
    what ``start`` replaced, and the life it found, are that later start's to
    put back, with the secrets the later one put in place."""
    if start.replaced is None or start.life is None:
        return
    for later in _starts.get(start.session_id, ()):
        was = later.replaced
        if later is start or was is None or was.get("life") is not start.life:
            continue
        handed = dict(start.replaced)
        mine, theirs = start.replaced.get("secrets"), was.get("secrets")
        if theirs is not None:
            handed["secrets"] = (mine[0], theirs[1]) if mine is not None else theirs
        later.replaced, later.prior = handed, start.prior
        return


def secrets_replaced(start: Start, before: object, now: object) -> tuple[object, object]:
    """What ``start``'s secrets replaced, for its put-back: the first half a
    failed start handed on to it (``hand_on``) stands, since what that one
    found is what was there before both; ``now`` is what the put-back
    takes back."""
    was = (start.replaced or {}).get("secrets")
    return (was[0] if was is not None else before, now)


def registered(start: Start, prior: object | None, *, life: object | None = None,
               replaced: dict | None = None) -> None:
    """``start`` registered the id's state. ``prior``: the life it found,
    ``life`` the one it made (the id's last when not given), ``replaced``
    what it replaced. A registration told already is not told again."""
    if start.registered and life is None:
        return
    start.registered, start.prior = True, prior
    start.life = life if life is not None else life_of(start.session_id)
    start.replaced = replaced


def queue_made(session_id: str) -> None:
    """A start in flight made the machine's queue of the id."""
    for start in _starts.get(session_id, ()):
        start.has_queue = start.live


def queue_is_a_starts(session_id: str) -> bool:
    return any(s.has_queue for s in _starts.get(session_id, ()))


#: The record of a session the headless pool holds: it has ids and no object.
HEADLESS_POOL = object()


def records(session_id: str) -> list[object]:
    """Every record registered under ``session_id``: a layer's, a
    terminal's, the headless pool's."""
    if not session_id:
        return []
    from core.session import interactive_registry, session_manager
    from core.session.state import liveness
    found = [layer.record_of(session_id) for layer in session_manager.holding_layers()
             if layer.owns_session(session_id)]
    found.append(interactive_registry.get(session_id))
    if session_id in liveness._headless_live:
        found.append(HEADLESS_POOL)
    return [r for r in found if r is not None]


def headless_holds(session_id: str) -> bool:
    """A layer's headless record of ``session_id`` that lives: a terminal's
    insert never writes beside it. No await."""
    from core.session import session_manager
    from core.session.state import liveness
    return session_id in liveness._headless_live or any(
        layer.owns_session(session_id) and getattr(layer.record_of(session_id), "alive", True)
        for layer in session_manager.holding_layers())


def terminal_holds(session_id: str) -> bool:
    """A live terminal of ``session_id``: a layer's insert never writes
    beside it. No await."""
    from core.session import interactive_registry
    terminal = interactive_registry.get(session_id)
    return terminal is not None and terminal.alive


def owns(session_id: str, record: object) -> bool:
    """Whether what is kept by the id is ``record``'s: its life is the id's.
    A record with no life of its own (one no start made) owns."""
    life = getattr(record, "life", None)
    return life is None or life is life_of(session_id)


def alone(session_id: str, record: object | None = None) -> bool:
    """No other record owns what is kept by ``session_id``. A start in
    flight does not count: what a process gathered is no start's."""
    return not any(r is not record and owns(session_id, r) for r in records(session_id))


def free(session_id: str, record: object | None = None, *, start: Start | None = None) -> bool:
    """Nobody else owns what a start registered under ``session_id``: no
    other start is in flight, no machine's report is awaited for it
    (``run_recovery``'s mark after a restart) and no other record owns. ``record`` and ``start`` are
    the asker's own."""
    from core.session.state import liveness
    if any(s is not start for s in _starts.get(session_id, ())):
        return False
    return not liveness.marked_starting(session_id) and alone(session_id, record)


def another_start(session_id: str) -> bool:
    """A start of ``session_id`` is in flight that this task did not open
    (a door's or a layer's)."""
    mine = _mine.get()
    return any(s not in mine for s in _starts.get(session_id, ()))


def free_but_for_mine(session_id: str) -> bool:
    """``free``, for the undo of a door whose start failed: the starts it
    opened itself do not stop it."""
    from core.session.state import liveness
    if another_start(session_id):
        return False
    return not liveness.marked_starting(session_id) and alone(session_id)


def release_slot_unstarted(session_id: str) -> None:
    """The slot a door took for a start that failed, unless another start or
    a record of the id has it by now."""
    if free_but_for_mine(session_id):
        from core.concurrency import release_chat_slot
        release_chat_slot(session_id)


def untaken(session_id: str) -> bool:
    """Nothing here has ``session_id``: no close of it runs (however long), no
    start of it is in flight, no record holds it. What a machine reports of
    the id is taken back only then."""
    return not close_runs(session_id) and not any_start(session_id) and not records(session_id)


def strangers(session_id: str, record: object | None = None) -> list[object]:
    """The other records under ``session_id`` that own nothing of what is
    kept there: they run by a state that was never theirs."""
    return [r for r in records(session_id) if r is not record and not owns(session_id, r)]


async def end_strangers(session_id: str, record: object | None = None) -> None:
    """The owner closed and what was kept by the id went with it: another
    record of the id ends too, for nothing of its own is there to run by."""
    from core.session import session_manager
    for other in strangers(session_id, record):
        logger.info("session %s: another session of the id ends with its owner", session_id[:8])
        try:
            close = getattr(other, "close", None)
            if close is not None:
                await close(reason="superseded")
                continue
            for layer in session_manager.holding_layers():
                if layer.record_of(session_id) is other:
                    await layer.close_session(session_id)
        except Exception:
            logger.exception("session %s: the other session of the id did not close", session_id[:8])


# -- what is given back ------------------------------------------------------

#: What gives back everything a start registered under an id, set by the
#: session hub at its import (``session_state.give_back_started``).
_give_back: Callable[[str], None] | None = None


def on_give_back(fn: Callable[[str], None]) -> None:
    global _give_back
    _give_back = fn


def give_back(session_id: str) -> None:
    """Everything a start registered under ``session_id``, when nobody owns
    it. No wait of the disk."""
    if _give_back is not None and free(session_id):
        _give_back(session_id)


def release_held(session_id: str, record: object | None = None) -> None:
    """A close's last lines: the seat and the slot, when nobody else owns
    them, else left to the starts in flight."""
    if not free(session_id, record):
        leave_to_starts(session_id)
        return
    from core.concurrency import release_chat_slot
    from services.engines.subscription_pool import release_subscription
    release_subscription(session_id)
    release_chat_slot(session_id)


def reset() -> None:
    """Forget every hold, start and life (tests)."""
    _holds.clear()
    _starts.clear()
    _lives.clear()
