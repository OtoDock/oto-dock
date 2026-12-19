"""The video tool's network plumbing: one deadline per call, polling within
it, a streamed download that sends a key only where it belongs, and the one
exception that says a vendor bills what a call did not save.

Named ``_vg_*`` like its siblings: a multi-file MCP's siblings stay cached in
``sys.modules`` under their own names, so a generic name could meet another
MCP's file. Keys never live here: ``server.py`` reads them and passes them in.
"""

import asyncio
import os
from urllib.parse import urljoin, urlsplit

import httpx

HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=60.0, pool=10.0)
DOWNLOAD_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=60.0, pool=10.0)
UPLOAD_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=300.0, pool=10.0)
# One question about a job (its state, its answer, a cancel), the whole of it.
REQUEST_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 10.0
MAX_DOWNLOAD_HOPS = 5
# Thirty seconds of 4k at 250 Mbit/s come to 0.9 GB: more is no clip of ours.
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024
HTTPS = "https"


class OutOfTime(RuntimeError):
    """The call's deadline came before the vendor took the work."""


class Unsaved(RuntimeError):
    """The vendor made the clip, or may still make it, and bills it, and the
    call has not saved it. Its answer is a plain one, so the call is counted.
    ``request_id`` names a job that can be fetched ("" when none can)."""

    def __init__(self, sentence: str, request_id: str = "") -> None:
        super().__init__(sentence)
        self.request_id = request_id


def said(e: BaseException) -> str:
    """An error's words, or its kind when it has none (a timeout). A refused
    request is its status alone: its own words name the clip's public address."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"status {e.response.status_code}"
    return str(e).rstrip(". ") or type(e).__name__


class Deadline:
    """The moment a call must have answered by, on the loop's clock."""

    def __init__(self, seconds: float) -> None:
        self._end = asyncio.get_running_loop().time() + seconds

    def left(self) -> float:
        return self._end - asyncio.get_running_loop().time()


async def poll_until(check, desc: str, deadline: Deadline, *, keep: float = 0.0):
    """Call ``await check()`` every POLL_INTERVAL_SECONDS until it returns
    something other than None. Stops with OutOfTime once waiting longer would
    leave less than ``keep`` seconds of the deadline (the download's share)."""
    while True:
        result = await check()
        if result is not None:
            return result
        if deadline.left() - POLL_INTERVAL_SECONDS <= keep:
            raise OutOfTime(f"{desc} did not finish in time")
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def download_to(url: str, path: str, *, deadline: Deadline, key_for=None) -> None:
    """Stream a (potentially large) video to ``path`` within the deadline,
    over HTTPS alone and up to MAX_DOWNLOAD_BYTES. Writes to a ``.part``
    sibling and renames on completion, so an interrupted download never leaves
    a truncated file at the final path. With ``key_for`` the download follows
    each redirect itself, every hop with the headers ``key_for(hop)`` gives
    (an HTTP client keeps a custom header across a redirect to another host),
    so a key goes only where it is meant to. Without it, one request."""
    part = path + ".part"
    try:
        async with (asyncio.timeout(max(deadline.left(), 1.0)),
                    httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT, follow_redirects=False) as client):
            for _hop in range(MAX_DOWNLOAD_HOPS + 1):
                if urlsplit(url).scheme != HTTPS:
                    raise RuntimeError("The provider named an address without encryption.")
                async with client.stream("GET", url, headers=key_for(url) if key_for else {}) as resp:
                    if key_for and resp.is_redirect:
                        location = resp.headers.get("location")
                        if not location:
                            raise RuntimeError("The provider redirected the download without saying where.")
                        url = urljoin(url, location)
                        continue
                    resp.raise_for_status()
                    await _write(resp, part)
                    break
            else:
                raise RuntimeError(f"The provider redirected the download more than {MAX_DOWNLOAD_HOPS} times, "
                                   f"last toward {urlsplit(url).hostname}.")
        if await asyncio.to_thread(os.path.getsize, part) == 0:
            raise RuntimeError("provider returned an empty video file")
        os.replace(part, path)
    except TimeoutError as e:
        raise RuntimeError("the download did not end in time") from e
    finally:
        if await asyncio.to_thread(os.path.exists, part):
            os.remove(part)


async def _write(resp: httpx.Response, part: str) -> None:
    size = 0
    with open(part, "wb") as f:  # noqa: ASYNC230  # a streamed download written one network chunk at a time
        async for chunk in resp.aiter_bytes():
            size += len(chunk)
            if size > MAX_DOWNLOAD_BYTES:
                raise RuntimeError(f"the clip is larger than {MAX_DOWNLOAD_BYTES // 1024 ** 3} GB")
            f.write(chunk)
