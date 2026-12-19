"""fal.ai, which serves Seedance 2.5: uploads to its CDN, its queue, and the
cancel a call sends when it cannot wait any longer.

Uploads are publicly readable by their address, so every upload, every
submit and the finish of a draft ask fal to keep the files one day and to keep
no copy of the request (``X-Fal-Store-IO: 0``).

A job that was submitted ends in one of two ways besides its clip. ``JobEnded``:
it made nothing (fal says it failed, or cancelled it before it started), and
fal bills nothing. ``_vg_net.Unsaved``: fal made the clip or may still make it,
and bills it, so the call is counted and the clip waits for a fetch.
"""

import asyncio
import json
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import anyio
import httpx

import _vg_net

FAL_REST_BASE = "https://rest.fal.ai"
QUEUE_HOST = "queue.fal.run"
# Where the fal key may go: the manifest's exit entry for it names the same
# hosts (a test compares them).
FAL_KEY_HOSTS = ("rest.fal.ai", QUEUE_HOST)
# The four Seedance 2.5 routes, written whole so the vendor-model check sees them.
SEEDANCE_TEXT_URL = "https://queue.fal.run/bytedance/seedance-2.5/text-to-video"
SEEDANCE_IMAGE_URL = "https://queue.fal.run/bytedance/seedance-2.5/image-to-video"
SEEDANCE_REFERENCE_URL = "https://queue.fal.run/bytedance/seedance-2.5/reference-to-video"
SEEDANCE_FINISH_URL = "https://queue.fal.run/bytedance/seedance-2.5/draft/complete"

KEEP_SECONDS = 86400
_UPLOAD_CHUNK = 1024 * 1024
# The cancel of a call that is itself being cancelled.
CANCEL_SECONDS = 10.0
# fal may not know a job yet in its first minute. After it, that many answers
# in a row say the job is gone: one 404 among hundreds of reads says nothing.
YOUNG_SECONDS = 60.0
UNKNOWN_READS = 3
ANSWER_READS = 3
ANSWER_PAUSE_SECONDS = 5.0

# fal's words for a job's state, and the one for a job it does not know.
IN_QUEUE, IN_PROGRESS, COMPLETED = "IN_QUEUE", "IN_PROGRESS", "COMPLETED"
FAILED, UNKNOWN = "FAILED", "UNKNOWN"
_FAILED = (FAILED, "ERROR")


class JobEnded(RuntimeError):
    """A job that ended with nothing made and nothing billed."""

    def __init__(self, sentence: str, request_id: str) -> None:
        super().__init__(f"{sentence.rstrip('. ')}. Its request id is {request_id}.")
        self.request_id = request_id


@dataclass(frozen=True)
class Job:
    """One submitted job and where it is asked, collected and cancelled."""
    request_id: str
    status_url: str
    response_url: str
    cancel_url: str


def headers(key: str) -> dict:
    return {"Authorization": f"Key {key}"}


def _keep_one_day(key: str) -> dict:
    return {
        **headers(key),
        "X-Fal-Object-Lifecycle-Preference": json.dumps({"expiration_duration_seconds": KEEP_SECONDS}),
        "X-Fal-Store-IO": "0",
    }


async def _chunks(path: str):
    """The file at ``path`` in pieces, read off the loop: a reference video
    of 100 MB never sits in memory whole."""
    with open(path, "rb") as f:  # noqa: ASYNC230  # each read runs in a thread, one piece at a time
        while True:
            piece = await asyncio.to_thread(f.read, _UPLOAD_CHUNK)
            if not piece:
                return
            yield piece


async def upload(key: str, path: str, mime: str, size: int) -> str:
    """Upload the file at ``path`` (``size`` bytes) to the fal CDN, streamed
    from disk, and return its address. It expires after a day."""
    return await _upload(key, _chunks(path), size, mime, os.path.basename(path))


async def upload_bytes(key: str, data: bytes, mime: str, name: str) -> str:
    """Upload bytes held in memory (a junction frame) the same way."""
    async def one():
        yield data
    return await _upload(key, one(), len(data), mime, name)


async def _upload(key: str, body, size: int, mime: str, name: str) -> str:
    async with httpx.AsyncClient(timeout=_vg_net.HTTP_TIMEOUT) as client:
        resp = await client.post(
            f"{FAL_REST_BASE}/storage/auth/token?storage_type=fal-cdn-v3",
            headers={**headers(key), "Content-Type": "application/json"},
            json={},
        )
        resp.raise_for_status()
        tok = resp.json()
    base_url = tok.get("base_url", "")
    token = tok.get("token", "")
    token_type = tok.get("token_type", "Bearer")
    if not base_url or not token:
        raise RuntimeError(f"fal storage token response was unexpected: {json.dumps(tok)[:200]}")
    async with httpx.AsyncClient(timeout=_vg_net.UPLOAD_TIMEOUT) as client:
        resp = await client.post(
            f"{base_url}/files/upload",
            headers={
                "Authorization": f"{token_type} {token}",
                "Content-Type": mime,
                "Content-Length": str(size),
                "X-Fal-File-Name": name,
                "X-Fal-Object-Lifecycle": json.dumps({"expiration_duration_seconds": KEEP_SECONDS}),
            },
            content=body,
        )
        resp.raise_for_status()
        access_url = resp.json().get("access_url", "")
    if not access_url:
        raise RuntimeError("fal upload returned no access_url")
    return access_url


def requests_base(request_id: str) -> str:
    """A Seedance 2.5 job's queue address by its id alone: fal names a
    request under its app, whichever of the app's routes took it."""
    return f"https://{QUEUE_HOST}/bytedance/seedance-2.5/requests/{request_id}"


def _is_queue(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == _vg_net.HTTPS and parts.netloc == QUEUE_HOST


def _queue_address(url: str) -> str:
    """``url``, refused unless it is fal's queue: the key goes nowhere else."""
    if not _is_queue(url):
        raise RuntimeError("the address is not fal's queue")
    return url


def built_job(request_id: str) -> Job:
    """A job's addresses built from its id alone."""
    base = requests_base(request_id)
    return Job(request_id, f"{base}/status", base, f"{base}/cancel")


def _job(submit: dict) -> Job:
    """The job a submit's answer names. An address of the answer that is not
    fal's queue is replaced by the one built from the id."""
    request_id = str(submit.get("request_id") or "")
    built = built_job(request_id)

    def at(name: str, fallback: str) -> str:
        url = str(submit.get(name) or "")
        return url if _is_queue(url) else fallback

    return Job(request_id, at("status_url", built.status_url), at("response_url", built.response_url),
               at("cancel_url", built.cancel_url))


# fal's answers to a cancel: the sentence a person reads, and whether fal
# made the clip or may still make it (and bills it).
_CANCELLED = {
    200: ("The job had not started, so nothing was made or billed.", False),
    202: ("fal was still making the clip and was asked to stop. It may still finish the clip and bill it, so it is "
          "counted. If fal stops it, the count is one clip high.", True),
    400: ("The job had already finished, so fal billed it.", True),
}
_UNCONFIRMED = ("fal did not confirm the cancel: the job may still finish and be billed.", True)

# fal's word on a job a stop asked it to cancel, as the shared job helper
# reads it (its NOT_STARTED, MADE and RUNNING).
NOT_STARTED, MADE, RUNNING = "not_started", "made", "running"
_WORDS = {200: NOT_STARTED, 202: RUNNING, 400: MADE}


async def cancel(key: str, cancel_url: str) -> tuple[str, bool]:
    """Ask fal to stop a job: the sentence for what it answered, and whether
    fal made the clip or may still make it."""
    try:
        async with (asyncio.timeout(_vg_net.REQUEST_SECONDS),
                    httpx.AsyncClient(timeout=_vg_net.HTTP_TIMEOUT) as client):
            resp = await client.put(_queue_address(cancel_url), headers=headers(key))
    except (httpx.HTTPError, TimeoutError):
        return "Its cancel did not reach fal: the job may still finish and be billed.", True
    return _CANCELLED.get(resp.status_code, _UNCONFIRMED)


async def ask_stop(key: str, job: "Job") -> str:
    """Ask fal to stop a job a stop reached: its word on it, "" when its
    answer did not come or names none (the job may still be made). fal's 400
    covers a job that failed as well as a made one: its state is read once,
    and a failed job reads as never started."""
    try:
        async with (asyncio.timeout(_vg_net.REQUEST_SECONDS),
                    httpx.AsyncClient(timeout=_vg_net.HTTP_TIMEOUT) as client):
            resp = await client.put(_queue_address(job.cancel_url), headers=headers(key))
    except (httpx.HTTPError, TimeoutError):
        return ""
    word = _WORDS.get(resp.status_code, "")
    if word == MADE:
        try:
            state, _why = await status(key, job.status_url)
        except (httpx.HTTPError, TimeoutError, ValueError):
            return word
        if state in _FAILED:
            return NOT_STARTED
    return word


async def status(key: str, status_url: str) -> tuple[str, str]:
    """fal's word for a job's state, and why it failed ("" when it did not).
    fal reports a failed job as COMPLETED with an error: that is FAILED here.
    UNKNOWN when this account knows no such job."""
    async with (asyncio.timeout(_vg_net.REQUEST_SECONDS),
                httpx.AsyncClient(timeout=_vg_net.HTTP_TIMEOUT) as client):
        r = await client.get(_queue_address(status_url), headers=headers(key))
    if r.status_code in (404, 410, 422):
        return UNKNOWN, ""
    r.raise_for_status()
    body = r.json()
    if not isinstance(body, dict):
        raise ValueError("no state")
    if body.get("error"):
        return FAILED, str(body["error"])[:300]
    return str(body.get("status", "")), ""


async def answer(key: str, response_url: str) -> dict:
    """A finished job's answer (the clip's address, a draft's id)."""
    async with (asyncio.timeout(_vg_net.REQUEST_SECONDS),
                httpx.AsyncClient(timeout=_vg_net.HTTP_TIMEOUT) as client):
        r = await client.get(_queue_address(response_url), headers=headers(key))
        r.raise_for_status()
        return r.json()


async def _submit(key: str, url: str, body: dict, what: str) -> Job:
    """Hand the job to fal. An answer that was lost after the request went out
    leaves a job nobody can name: it is counted."""
    try:
        async with (asyncio.timeout(2 * _vg_net.REQUEST_SECONDS),
                    httpx.AsyncClient(timeout=_vg_net.HTTP_TIMEOUT) as client):
            resp = await client.post(_queue_address(url), headers=_keep_one_day(key), json=body)
        resp.raise_for_status()
        submit = resp.json()
    except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError, TimeoutError, ValueError) as e:
        raise _lost(what, _vg_net.said(e)) from e
    if not isinstance(submit, dict) or not submit.get("request_id"):
        raise _lost(what, "fal named no job")
    return _job(submit)


def _lost(what: str, why: str) -> _vg_net.Unsaved:
    return _vg_net.Unsaved(
        f"{what} was sent to fal, and fal's answer did not arrive ({why}). The job may be running and be billed, "
        "and it has no id here to fetch it by. Check the requests of the fal.ai account before making it again.")


async def _wait(key: str, job: Job, what: str, deadline: "_vg_net.Deadline", keep: float) -> str:
    """Wait for the job's clip: "" once it is made, or why the wait ended. A
    read that failed, or a state fal did not give, is asked again."""
    started = deadline.left()
    unknown = 0

    async def check() -> str | None:
        nonlocal unknown
        try:
            state, why = await status(key, job.status_url)
        except (httpx.HTTPError, TimeoutError, ValueError):
            return None
        if state in _FAILED:
            raise JobEnded(f"{what} failed on fal.ai{f': {why}' if why else ''}.", job.request_id)
        if state != UNKNOWN:
            unknown = 0
            return "" if state == COMPLETED else None
        if started - deadline.left() > YOUNG_SECONDS:
            unknown += 1
        return f"fal no longer knows the job of {what}." if unknown >= UNKNOWN_READS else None

    try:
        return await _vg_net.poll_until(check, what, deadline, keep=keep)
    except _vg_net.OutOfTime:
        # One last look: a job that just finished is collected, not cancelled.
        last = await check()
        return f"{what} did not finish in time." if last is None else last


async def _read_answer(key: str, job: Job, what: str, deadline: "_vg_net.Deadline") -> dict:
    """The finished job's answer, asked again when a read fails. fal's refusal
    of what the request asks for (422) is a job that made nothing."""
    for left in reversed(range(ANSWER_READS)):
        try:
            data = await answer(key, job.response_url)
            if isinstance(data, dict):
                return data
            why = "it is no answer about a clip"
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            if code == 422:
                raise JobEnded(f"{what} failed on fal.ai: {e.response.text[:300]}", job.request_id) from e
            why = f"fal answered {code}"
        except (httpx.HTTPError, TimeoutError, ValueError) as e:
            why = _vg_net.said(e)
        if not left or deadline.left() < ANSWER_PAUSE_SECONDS:
            break
        await asyncio.sleep(ANSWER_PAUSE_SECONDS)
    raise _vg_net.Unsaved(f"fal made and billed the clip, and its answer could not be read ({why}).", job.request_id)


async def run(key: str, url: str, body: dict, what: str, deadline: "_vg_net.Deadline",
              *, keep: float, on_submit=None, on_sent=None, on_stoppable=None) -> tuple[dict, str]:
    """Submit to a fal queue route, wait within ``deadline`` (leaving ``keep``
    seconds for the download), and return the answer with the request id.
    ``on_submit(request_id)`` keeps the job before the wait, best effort, so a
    clip a cut call never collected can still be fetched. ``on_sent()`` says
    the submit goes out, and ``on_stoppable(stop)`` hands over, once fal named
    the job, how to ask fal to stop it (``stop()`` answers fal's word): the
    shared job helper's rule for a stopped work. Every other way out after
    the submit cancels a job that is not finished and raises ``JobEnded`` or
    ``_vg_net.Unsaved``, each with the job's id."""
    if on_sent is not None:
        on_sent()
    job = await _submit(key, url, body, what)
    made = asked = False

    async def stop() -> str:
        nonlocal asked
        asked = True
        return await ask_stop(key, job)
    try:
        if on_submit is not None:
            await asyncio.to_thread(on_submit, job.request_id)
        if on_stoppable is not None:
            on_stoppable(stop)
        ended = await _wait(key, job, what, deadline, keep)
        made = not ended
        if made:
            return await _read_answer(key, job, what, deadline), job.request_id
    except asyncio.CancelledError:
        # A cut call, a session that ends: the cancel goes out on its own,
        # once, unless a stop already asked fal or fal made the clip.
        if not asked and not made:
            with anyio.move_on_after(CANCEL_SECONDS, shield=True):
                await cancel(key, job.cancel_url)
        raise
    except (JobEnded, _vg_net.Unsaved):
        raise
    except Exception as e:
        ended = f"{what} was interrupted here ({_vg_net.said(e)})."
        sentence, billed = await cancel(key, job.cancel_url)
        raise (_vg_net.Unsaved if billed else JobEnded)(f"{ended} {sentence}", job.request_id) from e
    sentence, billed = await cancel(key, job.cancel_url)
    raise (_vg_net.Unsaved if billed else JobEnded)(f"{ended} {sentence}", job.request_id)
