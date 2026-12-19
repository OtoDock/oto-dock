"""The render browser's server: one job, then the container's run ends.

The entrypoint wrote the firewall and dropped to ``render``. This server
first marks itself not dumpable, so the browser it starts cannot attach to
it, then proves the wall (``wall.prove``) and only then opens its port. It
answers ``GET /health`` and one ``POST /render`` whose token the proxy
verified (``render.handle_render``). Once that job's answer is sent it
exits, and the proxy starts the container again for the next job: no job
sees another's browser, profile, cookie, token or process.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from urllib.parse import urlsplit

import render
import uvicorn
import wall
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger("render-browser")

PORT = int(os.environ.get("RENDER_PORT", "8941"))
PR_SET_DUMPABLE = 4

_server: uvicorn.Server | None = None


def not_dumpable() -> bool:
    """No process of the same user may attach to this one or read its
    memory, the browser it starts included."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
    except OSError:
        return False


def end_run() -> None:
    """The job is answered: the server stops, and with it the container."""
    if _server is not None:
        _server.should_exit = True


async def handle_health(request: Request) -> JSONResponse:
    """Ready for a job; once this run's job is taken, 503 "spent": the run
    ends, and the proxy waits for the container's exit before it starts the
    next one. ``wall`` is always true here: nothing serves before the proof."""
    body = {"status": "ok", "render": render.render_available(), "wall": True,
            "version": os.environ.get("OTODOCK_VERSION", "dev")}
    if render.spent():
        return JSONResponse({**body, "status": "spent"}, status_code=503)
    return JSONResponse(body)


app = Starlette(routes=[
    Route("/health", endpoint=handle_health),
    Route("/render", endpoint=render.handle_render, methods=["POST"]),
])


def main() -> int:
    global _server
    if not not_dumpable():
        logger.error("the server could not mark itself not dumpable, so nothing serves")
        return 1
    proxy_url = render.PROXY_URL
    port = urlsplit(proxy_url).port or 80
    why = wall.prove(proxy_url, render.PROXY_ADDR, port)
    if why == wall.NOT_UP:
        # The stack's own start runs this container beside a server still starting: no failure.
        logger.info("The server is not up yet, so this run ends. The next picture starts it again.")
        return 0
    if why == wall.NO_ANSWER:
        logger.error("The server cannot be reached at %s:%s, so nothing serves", render.PROXY_ADDR, port)
        return 1
    if why:
        logger.error("the wall does not hold (%s), so nothing serves", why)
        return 1
    logger.info("the wall holds: out to %s:%s alone", render.PROXY_ADDR, port)
    render.after_job = end_run
    _server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="info"))
    _server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
