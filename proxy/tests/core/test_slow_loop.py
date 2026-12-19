"""``tests._timing.slow_loop``, which the suite's ``--slow-loop-ms`` installs in
every worker: a test runs as in a worker starved of its core.

Run: cd proxy && venv/bin/pytest tests/core/test_slow_loop.py -v
"""

from __future__ import annotations

import asyncio
import asyncio.base_events
import time

from tests._timing import slow_loop

Loop = asyncio.base_events.BaseEventLoop


def test_a_slowed_loop_waits_before_each_turn(monkeypatch):
    monkeypatch.setattr(Loop, "_run_once", Loop._run_once)
    slow_loop(20)

    async def turns() -> None:
        for _ in range(10):
            await asyncio.sleep(0)

    started = time.monotonic()
    asyncio.run(turns())
    assert time.monotonic() - started >= 10 * 0.020


def test_no_delay_installs_nothing(monkeypatch):
    monkeypatch.setattr(Loop, "_run_once", Loop._run_once)
    before = Loop._run_once
    slow_loop(0)
    assert Loop._run_once is before


def test_the_suite_takes_the_option(pytestconfig):
    assert pytestconfig.getoption("--slow-loop-ms") >= 0
