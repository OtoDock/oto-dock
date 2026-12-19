"""Wall-clock bounds that hold on every host.

A test that asserts an operation ends within some seconds guards an
algorithm, not a machine: the bound was written on one machine, the reference
machine below, and a shared CI runner that packs eight workers onto four
cores takes two to three times as long for the same work. ``bound(seconds)``
scales the written bound by how much slower this process runs right now,
measured by a fixed reference run at the moment of the comparison (the run
never touches the measured interval: the bound is read after it). The factor
is never below one, so a fast host still meets the written bound, and never
above ten, so a quadratic blow-up (minutes at the sizes these tests use)
still fails::

    from tests._timing import bound

    started = time.monotonic()
    lint_tree(root, walked, declared)
    assert time.monotonic() - started < bound(5)

``cpu_bound(seconds)`` is the same bound on the CPU time of the calling
thread, read with ``thread_cpu()``, for work that runs on one thread and
holds the interpreter lock all through (a regex pass, a parse): what it
guards is how long that work freezes the process, and a runner that packs
eight workers onto two cores stretches its wall time many times over while
its CPU time stays the work's own::

    from tests._timing import cpu_bound, thread_cpu

    started = thread_cpu()
    lint_tree(root, walked, declared)
    assert thread_cpu() - started < cpu_bound(5)

``thread_cpu()`` leaves out the CPU seconds its thread spends in the garbage
collector's full passes: a full pass walks the whole old heap of a long-lived
worker, costs the better part of a second there, and lands in whichever row
runs at that moment, so it is no cost of the work measured. The collector's
young passes stay in: they are the work's own. ``full_pass_wall()`` gives the
wall seconds of those full passes, for a gap of an event loop: on a loaded
runner one pass holds a worker's loop for seconds.

Work that crosses threads, waits on I/O or sleeps keeps ``bound()`` and the
wall clock: its CPU time says nothing about how long it took.

The reference run holds its thread for about 0.1 s. A test that measures how
late an event loop ran reads its bounds outside the measured block: two or
three on the loop's thread with no await between them are a 0.3 s gap the
code under test never caused.

``cpu_share(call)`` runs a call and says how much of its wall time this
process spent on the CPU, for a test whose premise is that the process ran
all through the call (a loaded host may not grant that; the test skips).

``slow_loop(ms)`` delays every asyncio loop iteration by ``ms``, as a worker
starved of its core runs: the suite's ``--slow-loop-ms`` installs it in every
worker. A race between a test and its loop shows there before a loaded box
finds it. It slows the standard loop, not uvloop.
"""

from __future__ import annotations

import asyncio.base_events
import gc
import json
import statistics
import threading
import time
from collections.abc import Callable

# json.dumps(list(range(300_000))): 0.031 to 0.035 s on the reference
# machine, the one every bound of the suite was measured on.
_REFERENCE_S = 0.032
_REFERENCE_N = 300_000
_REFERENCE_RUNS = 3
_MAX_FACTOR = 10.0


def _reference_run() -> float:
    started = time.perf_counter()
    json.dumps(list(range(_REFERENCE_N)))
    return time.perf_counter() - started


def host_factor() -> float:
    """How many times slower than the reference machine this process runs
    right now: the median of three reference runs over the reference
    machine's time, between one and ten."""
    measured = statistics.median(_reference_run() for _ in range(_REFERENCE_RUNS))
    return min(max(1.0, measured / _REFERENCE_S), _MAX_FACTOR)


def bound(seconds: float) -> float:
    """``seconds`` as written on the reference machine, scaled to this host
    right now."""
    return seconds * host_factor()


_full_pass_started: dict[int, tuple[float, float]] = {}
_full_pass_cpu: dict[int, float] = {}
_full_pass_wall: dict[int, float] = {}


def _note_full_pass(phase: str, info: dict) -> None:
    if info["generation"] != 2:
        return
    thread = threading.get_ident()
    if phase == "start":
        _full_pass_started[thread] = (time.thread_time(), time.perf_counter())
        return
    started = _full_pass_started.pop(thread, None)
    if started is not None:
        _full_pass_cpu[thread] = _full_pass_cpu.get(thread, 0.0) + time.thread_time() - started[0]
        _full_pass_wall[thread] = _full_pass_wall.get(thread, 0.0) + time.perf_counter() - started[1]


# A reload of this module runs this line again: the callback it replaces
# would count every full pass a second time.
gc.callbacks[:] = [c for c in gc.callbacks
                   if (getattr(c, "__module__", None), getattr(c, "__name__", None)) != (__name__, "_note_full_pass")]
gc.callbacks.append(_note_full_pass)


def thread_cpu() -> float:
    """The CPU seconds the calling thread has used so far, less those it
    spent in the collector's full passes."""
    return time.thread_time() - _full_pass_cpu.get(threading.get_ident(), 0.0)


def full_pass_wall() -> float:
    """The wall seconds the calling thread has spent in the collector's full
    passes so far. A measure of how late an event loop ran takes them out of
    a gap, as ``thread_cpu()`` takes out their CPU seconds."""
    return _full_pass_wall.get(threading.get_ident(), 0.0)


def _reference_cpu_run() -> float:
    started = thread_cpu()
    json.dumps(list(range(_REFERENCE_N)))
    return thread_cpu() - started


def cpu_factor() -> float:
    """``host_factor`` on the thread's CPU clock: how many times more CPU the
    reference run costs here than on the reference machine (a slower core,
    a sibling hyperthread at work), between one and ten. Waiting for a core
    is not in it: that is the point."""
    measured = statistics.median(_reference_cpu_run() for _ in range(_REFERENCE_RUNS))
    return min(max(1.0, measured / _REFERENCE_S), _MAX_FACTOR)


def cpu_bound(seconds: float) -> float:
    """``seconds`` of one thread's CPU as written on the reference machine,
    scaled to this host's cores right now. Compare with a ``thread_cpu()``
    interval."""
    return seconds * cpu_factor()


def cpu_share(call: Callable[[], object]) -> tuple[float, float]:
    """Run ``call``; return its wall seconds and the share of them this
    process spent on the CPU (1.0 when nothing else ran on its cores)."""
    wall0, cpu0 = time.perf_counter(), time.process_time()
    call()
    wall = time.perf_counter() - wall0
    cpu = time.process_time() - cpu0
    return wall, (cpu / wall if wall > 0 else 1.0)


def slow_loop(ms: float) -> None:
    """Every iteration of every asyncio loop of this process first waits ``ms``
    milliseconds; 0 installs nothing."""
    if ms <= 0:
        return
    run_once = asyncio.base_events.BaseEventLoop._run_once

    def _run_once(self):
        time.sleep(ms / 1000)
        run_once(self)

    asyncio.base_events.BaseEventLoop._run_once = _run_once
