"""``tests._timing.thread_cpu``, the clock of every CPU cost row: the
collector's full passes are left out of the thread that ran them, its young
passes stay in.

Run: cd proxy && venv/bin/pytest tests/core/test_thread_cpu.py -v
"""

from __future__ import annotations

import gc
import importlib
import threading
import time

import tests._timing
from tests._timing import cpu_bound, thread_cpu


def _held(count: int) -> list[list[int]]:
    return [[] for _ in range(count)]


def _full_pass() -> tuple[float, float]:
    """The plain thread clock and ``thread_cpu()`` across one full pass."""
    raw, own = time.thread_time(), thread_cpu()
    gc.collect()
    return time.thread_time() - raw, thread_cpu() - own


def test_a_full_pass_moves_the_plain_clock_and_not_thread_cpu():
    held = _held(300_000)
    raw, own = _full_pass()
    assert len(held) == 300_000
    assert raw > 0.005, raw
    assert own < raw / 10, (raw, own)


def test_a_young_pass_stays_in():
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        young = _held(200_000)
        raw, own = time.thread_time(), thread_cpu()
        gc.collect(0)
        raw, own = time.thread_time() - raw, thread_cpu() - own
    finally:
        if was_enabled:
            gc.enable()
    assert len(young) == 200_000
    assert abs(raw - own) < 0.001, (raw, own)


def test_a_second_threads_full_pass_is_not_charged_to_the_first():
    held = _held(300_000)
    seen: list[tuple[float, float]] = []
    worker = threading.Thread(target=lambda: seen.append(_full_pass()))
    raw, own = time.thread_time(), thread_cpu()
    worker.start()
    worker.join()
    raw, own = time.thread_time() - raw, thread_cpu() - own
    assert len(held) == 300_000
    assert abs(raw - own) < 0.0001, (raw, own)
    (worker_raw, worker_own), = seen
    assert worker_own < worker_raw / 10, seen


def test_a_row_with_a_full_pass_inside_it_meets_its_bound():
    # The redirections row of the floor gaps file, 0.3 to 0.4 seconds on a first read, bound at 1: a full pass over
    # a long-lived worker's old heap inside its read cost it 0.8 seconds more.
    from auth import path_shell
    from tests.auth.test_floor_corpus import _matrix

    editor = _matrix()["editor"]
    held = _held(1_000_000)
    gc.collect()
    started, plain = thread_cpu(), time.thread_time()
    passes = gc.get_stats()[2]["collections"]
    path_shell._check_bash("((1))" + " " * 30000 + "x " + "<<1 " * 6000, editor)
    gc.collect()
    took, plain = thread_cpu() - started, time.thread_time() - plain
    assert len(held) == 1_000_000
    assert gc.get_stats()[2]["collections"] - passes >= 1
    assert plain - took > 0.02, (plain, took)
    assert took < cpu_bound(1), (plain, took)


def test_a_reload_keeps_one_callback():
    importlib.reload(tests._timing)
    importlib.reload(tests._timing)
    ours = [c for c in gc.callbacks
            if (getattr(c, "__module__", None), getattr(c, "__name__", None)) == ("tests._timing", "_note_full_pass")]
    assert len(ours) == 1
