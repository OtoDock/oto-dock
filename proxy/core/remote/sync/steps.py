"""Steps that run to their end though the caller was cancelled."""

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger("otodock.file-sync")


async def to_its_end(task: asyncio.Future[Any]) -> None:
    """Wait for ``task``, however often the caller is cancelled meanwhile."""
    while not task.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({task})


async def whole(steps: Coroutine[Any, Any, Any]) -> Any:
    """``steps`` to their end, whatever happens to the caller meanwhile: a cancel
    is raised once they are done (the locks around them stand until then)."""
    task = asyncio.ensure_future(steps)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await to_its_end(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("steps failed after their caller left", exc_info=task.exception())
        raise
