"""How many walks, builds and file operations of the files API run off the loop at once:
one semaphore per (name, running loop), a 503 when no slot frees in time."""

import asyncio
import contextlib

from fastapi import HTTPException

# Bounded concurrency for the walks and builds that run off the loop: one
# semaphore per (name, running loop). A module-level asyncio.Semaphore binds
# to the first loop that waits on it and raises on the next; a stale loop's
# entry is dropped when a new loop shows up.
_slot_tables: dict[str, dict[asyncio.AbstractEventLoop, asyncio.Semaphore]] = {}


def _loop_slots(name: str, n: int) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    table = _slot_tables.setdefault(name, {})
    sem = table.get(loop)
    if sem is None:
        for stale in [l for l in table if l.is_closed()]:
            table.pop(stale, None)
        sem = table[loop] = asyncio.Semaphore(n)
    return sem


@contextlib.asynccontextmanager
async def _slot(name: str, n: int, wait_s: float, busy_detail: str):
    sem = _loop_slots(name, n)
    try:
        async with asyncio.timeout(wait_s):
            await sem.acquire()
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail=busy_detail) from exc
    try:
        yield
    finally:
        sem.release()


_FILE_OPS_SLOTS = 4


@contextlib.asynccontextmanager
async def _file_ops_slot():
    async with _slot("file-ops", _FILE_OPS_SLOTS, 30.0,
                     "the server is busy with file operations, try again in a moment"):
        yield
