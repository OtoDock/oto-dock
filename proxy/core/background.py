"""Background tasks the proxy starts and does not await.

The event loop keeps only a WEAK reference to a task: one whose result is
never stored can be garbage-collected mid-flight, and an exception it dies
with surfaces only as "Task exception was never retrieved" at collection
time, if ever. ``spawn()`` is the one way to start such a task: it keeps the
task in its loop's registry until it is done (then drops it), logs the
exception a task died with under its owner and name, and ``cancel_all()``
ends what is still running at shutdown (``startup_shutdown._shutdown_cleanup``, after
the sessions closed themselves and before the database pool closes).

What the stop does to a job is its ``at_stop``: ``FINISH`` gives it the
grace to end its work, then a cancel; ``CANCEL`` cancels it at once, for a
loop or a timer that never ends by itself (a grace there would only make
every stop longer). A task whose owner reads its end (awaits it, or drains
it after the stop's cancel) is not started here: ``tests/core/test_background.py``
holds the list of those, each with its reason, and fails any other start.

A spawned task that awaits a task it does not own (a chat's pump) waits on it
through ``asyncio.wait``: cancelling the waiter must not cancel what it waits
for.

Each loop has a registry of its own: a task never joins another loop's, and
``running()`` and ``cancel_all()`` on a loop read only its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from typing import Any, Literal

logger = logging.getLogger("otodock.background")

FINISH: Literal["finish"] = "finish"
CANCEL: Literal["cancel"] = "cancel"
AtStop = Literal["finish", "cancel"]


class _Registry:
    __slots__ = ("cancel_at_stop", "tasks")

    def __init__(self) -> None:
        self.tasks: set[asyncio.Task[Any]] = set()
        self.cancel_at_stop: set[asyncio.Task[Any]] = set()


_registries: dict[asyncio.AbstractEventLoop, _Registry] = {}
# The platform's loop, bound once by the boot (``bind_loop``): a thread hands
# its work to it with ``spawn_from_thread``.
_bound: asyncio.AbstractEventLoop | None = None


def _registry(loop: asyncio.AbstractEventLoop) -> _Registry:
    reg = _registries.get(loop)
    if reg is None:
        for other in [lp for lp in list(_registries) if lp.is_closed()]:
            _registries.pop(other, None)
        reg = _registries[loop] = _Registry()
    return reg


def spawn(coro: Coroutine[Any, Any, Any], *, name: str, owner: str,
          at_stop: AtStop = FINISH) -> asyncio.Task[Any]:
    """Start ``coro`` on the running loop as a tracked task named
    ``"<owner>:<name>"``. Called off the loop's thread it raises, as
    ``asyncio.create_task`` does: the registry is the loop's own."""
    loop = asyncio.get_running_loop()
    task = loop.create_task(coro, name=f"{owner}:{name}")
    reg = _registry(loop)
    reg.tasks.add(task)
    if at_stop == CANCEL:
        reg.cancel_at_stop.add(task)
    task.add_done_callback(_finished)
    return task


def _finished(task: asyncio.Task[Any]) -> None:
    reg = _registries.get(task.get_loop())
    if reg is not None:
        reg.tasks.discard(task)
        reg.cancel_at_stop.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("background task %s died: %r", task.get_name(), exc, exc_info=exc)


def running(owner: str | None = None) -> list[asyncio.Task[Any]]:
    """The tracked tasks not yet done (of one owner, or all): the running
    loop's, or every loop's when no loop runs here."""
    prefix = f"{owner}:" if owner is not None else ""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        regs = list(_registries.values())
    else:
        reg = _registries.get(loop)
        regs = [reg] if reg is not None else []
    return [t for reg in regs for t in reg.tasks if not t.done() and t.get_name().startswith(prefix)]


def live(owner: str, name: str) -> asyncio.Task[Any] | None:
    """The running loop's live task named ``"<owner>:<name>"``, if any."""
    full = f"{owner}:{name}"
    for task in running(owner):
        if task.get_name() == full:
            return task
    return None


async def cancel_all(grace: float = 2.0, timeout: float = 1.0) -> int:
    """End the current loop's tracked tasks within ``grace + timeout``
    seconds in all: a ``CANCEL`` one at once, a ``FINISH`` one after
    ``grace`` seconds to finish its work, then up to ``timeout`` for their
    teardown. With no ``FINISH`` task alive the cancelled ones get the whole
    bound for their teardown. Returns how many ``FINISH`` tasks were
    cancelled after their grace."""
    reg = _registries.get(asyncio.get_running_loop())
    if reg is None:
        return 0
    pending = [t for t in reg.tasks if not t.done()]
    at_once = [t for t in pending if t in reg.cancel_at_stop]
    graced = [t for t in pending if t not in reg.cancel_at_stop]
    for task in at_once:
        task.cancel()
    teardown = timeout
    if graced and grace > 0:
        with contextlib.suppress(Exception):
            await asyncio.wait(graced + at_once, timeout=grace)
    elif not graced:
        teardown = grace + timeout
    left = [t for t in graced if not t.done()]
    for task in left:
        task.cancel()
    tearing = [t for t in at_once + left if not t.done()]
    if tearing:
        with contextlib.suppress(Exception):
            await asyncio.wait(tearing, timeout=teardown)
    return len(left)


async def stop(owner: str, *names: str, timeout: float = 5.0) -> list[str]:
    """Cancel the named live tasks of ``owner`` on the running loop, one
    after the other in the order given, each awaited up to ``timeout``.
    A task that does not end in time is logged under its name and the next
    is stopped. Returns the names of the tasks that ended."""
    stopped = []
    for name in names:
        task = live(owner, name)
        if task is None:
            continue
        task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait({task}, timeout=timeout)
        if task.done():
            stopped.append(name)
        else:
            logger.error("background task %s:%s did not stop within %.0f s", owner, name, timeout)
    return stopped


def bind_loop(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Bind the platform's loop (the running one when none is given), the
    loop ``spawn_from_thread`` hands work to."""
    global _bound
    _bound = loop or asyncio.get_running_loop()


def bound_loop() -> asyncio.AbstractEventLoop | None:
    """The platform's loop, while it is bound and open."""
    loop = _bound
    return loop if loop is not None and not loop.is_closed() else None


def unbind_loop() -> None:
    global _bound
    _bound = None


def spawn_from_thread(coro_fn: Callable[[], Coroutine[Any, Any, Any]], *, name: str, owner: str,
                      at_stop: AtStop = FINISH) -> bool:
    """Start ``coro_fn()`` on the platform's loop from any thread. True when
    the work was handed over (on the loop's own thread it starts at once),
    False when no loop is bound or it is closed: the caller keeps its own
    answer for that case. The coroutine is made on the loop, so a hop that
    never runs leaves none unawaited."""
    loop = bound_loop()
    if loop is None:
        return False
    try:
        here = asyncio.get_running_loop()
    except RuntimeError:
        here = None
    if here is loop:
        spawn(coro_fn(), name=name, owner=owner, at_stop=at_stop)
        return True
    try:
        loop.call_soon_threadsafe(lambda: spawn(coro_fn(), name=name, owner=owner, at_stop=at_stop))
    except RuntimeError:
        logger.debug("background task %s:%s not handed over: the loop closed", owner, name)
        return False
    return True


def forget_closed_loops() -> None:
    """Drop the registries of loops that closed (the suite's loops)."""
    for loop in [lp for lp in list(_registries) if lp.is_closed()]:
        _registries.pop(loop, None)
