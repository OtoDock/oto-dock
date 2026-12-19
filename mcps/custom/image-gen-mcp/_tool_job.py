"""A tool's own job: a long call whose work may outlast its caller's wait.

Vendored into a tool's folder as ``_tool_job.py``, byte for byte. It serves a
stdio program, one per session: the program lives as long as its session,
and the platform keeps the session open while a job runs.

    job = await ToolJob.open(mcp="video-gen-mcp", tool="generate_video",
                             arguments=args, title="Seedance 2.5 clip, 10 seconds")
    answer = await job.run(work(job), handed_on=handed_on_answer)

The work reports its progress with ``job.progress(fraction, message)`` (no
I/O) and the sentence its chat should get if the job is lost with
``job.note(text)``. ``run`` waits for the work up to the caller's wait. If it
ends in time, the job ends inside the call and the call answers the work's
answer. If not, the call answers ``handed_on`` (whose first line must be
``HANDED_ON``) and the work goes on in this program; its end reaches the
chat through the platform. With no job (the platform answered none, or did
not answer), ``run`` awaits the work: the tool keeps it inside the call's own
deadline (``call_deadline_s``).

Only the job's own answer ``{"go": false}`` ends the work early, and the
call's own cancel. A connection error, a 5xx, a 401 of a session that ended,
and a paired computer's own 502, 503 or 504 end nothing: the session's close
ends its job on the platform's side. A call whose job stops before the
hand-on answers the platform's sentence (who stopped it).

A stopped work is settled by one rule for every tool (``_settle``). The tool
says ``job.sent(stop)`` when its request goes out to its provider, with how
to ask that provider to stop it (none for a request held open); it says
``job.made()`` when its provider named the result, and ``job.made(saved=path)``
for a file it saved of it; and it reads ``job.stopping`` before each further
paid request. A work stopped before ``sent`` counts nothing. After it, the job
is counted on the provider's word, or once no word can come any more, and
its provider is given up to ``LOOK_S`` to name what it made, which is saved.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import httpx

logger = logging.getLogger("tool_job")

#: The first line of every answer that hands a call's work on.
HANDED_ON = "Still running as a job."
#: Hand on this long before the caller's wait ends.
MARGIN_S = 30.0
#: A beat at most this often while the work runs.
BEAT_EVERY_S = 10.0
#: How long the open is tried before the call runs without a job.
OPEN_TRIES_S = 5.0
#: How long the end is tried: the job's own ceiling on the platform.
END_TRIES_S = 7200.0
#: How long a cancelled work is given to run its own cancel path.
CANCEL_GRACE_S = 15.0
#: The provider's words on a stopped work (what a tool's ``stop`` answers).
NOT_STARTED, MADE, RUNNING = "not_started", "made", "running"
#: How long a stopped work's provider is given to name what it made.
LOOK_S = 60.0
#: How long a provider's stop is waited for: past it, no word comes.
STOP_ASK_S = 10.0
#: How long a stopped work that named its result is given to save it.
SAVE_S = 600.0

# The works this program carries on after their call's hand-on, and the
# tasks that end their jobs.
_running: set[asyncio.Task] = set()
_followers: set[asyncio.Future] = set()
# The jobs of this program not yet ended (``close_all``).
_live: set[ToolJob] = set()


class ToolJob:
    """One call's job. ``id`` is "" where no job opened."""

    def __init__(self, job_id: str = "", key: str = "", wait_s: float = 0.0, *,
                 title: str = "", mcp: str = "") -> None:
        self.id = job_id
        self.title = title
        self.mcp = mcp
        self.wait_s = float(wait_s or 0.0)
        self.stop_reason = ""
        self._key = key
        self._fraction: float | None = None
        self._message: str | None = None
        self._note: str | None = None
        self._dirty = False
        self._started = time.monotonic()
        self._work: asyncio.Task | None = None
        self._made = False
        self._say = ""
        self._on_end: Callable[[bool], None] | None = None
        self._kept: tuple[str, str] = ("", "")
        # The central rule's state (``_settle``).
        self._sent = False
        self._stop: Callable[[], Awaitable[str]] | None = None
        self._stop_heard = asyncio.Event()
        self._stopping = False
        self._settling: asyncio.Future | None = None
        self._look_end = float("inf")
        self._wake = asyncio.Event()
        self._saved: list[str] = []
        self._made_at = 0.0
        self._counted = False
        self._ended = False
        self._noun = ""

    # -- the platform ---------------------------------------------------

    @staticmethod
    def _base() -> tuple[str, str, str]:
        return (os.environ.get("PROXY_URL", ""), os.environ.get("PROXY_API_KEY", ""),
                os.environ.get("OTO_AGENT_NAME", ""))

    def _headers(self) -> dict[str, str]:
        token = self._base()[1]
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        if self._key:
            headers["X-Tool-Job-Key"] = self._key
        return headers

    def _url(self, step: str = "") -> str:
        base, _, agent = self._base()
        path = f"{base}/v1/agents/{agent}/tool-jobs"
        return f"{path}/{self.id}/{step}" if step else path

    async def _post(self, step: str, body: dict, *, timeout: float = 10.0) -> dict | None:
        """One post. The answer's JSON, or None when it did not arrive or
        the platform answered no job (404)."""
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(self._url(step), json=body, headers=self._headers())
        except httpx.HTTPError as e:
            logger.info("tool job %s: %s did not reach the platform: %s", self.id[:8], step or "open", e)
            return None
        if resp.status_code != 200:
            logger.info("tool job %s: %s answered %s", self.id[:8], step or "open", resp.status_code)
            return {"_status": resp.status_code}
        try:
            out = resp.json()
        except ValueError:
            return None
        return out if isinstance(out, dict) else None

    # -- the open -------------------------------------------------------

    @classmethod
    async def open(cls, *, mcp: str, tool: str, arguments: dict, title: str,
                   declared_s: float = 0.0) -> ToolJob:
        """Ask the platform for a job. Tried for ``OPEN_TRIES_S``; with no job
        the tool runs inside its call, waited for ``declared_s`` (its own
        declared limit) unless the platform said otherwise."""
        job = cls(title=title, mcp=mcp, wait_s=declared_s)
        base, token, agent = cls._base()
        if not base or not token or not agent:
            return job
        deadline = time.monotonic() + OPEN_TRIES_S
        while True:
            out = await job._post("", {"mcp": mcp, "tool": tool, "title": title,
                                       "arguments": arguments}, timeout=OPEN_TRIES_S)
            if out is not None and "_status" not in out:
                job.wait_s = float(out.get("wait_s") or job.wait_s)
                if out.get("job") and out.get("key"):
                    job.id, job._key = str(out["job"]), str(out["key"])
                return job
            if (out is not None and out.get("_status", 500) < 500) or time.monotonic() >= deadline:
                return job
            await asyncio.sleep(1.0)

    @property
    def call_deadline_s(self) -> float:
        """How long, from its start, a call with no job may work: its caller's
        wait less the margin."""
        return max(1.0, self.wait_s - MARGIN_S) if self.wait_s else 0.0

    # -- what the work reports -----------------------------------------

    def progress(self, fraction: float | None = None, message: str | None = None) -> None:
        """How far the work is; sent with the next beat."""
        if fraction is not None:
            self._fraction = fraction
        if message is not None:
            self._message = message
        self._dirty = True

    def note(self, text: str) -> None:
        """The sentence the chat gets if this job ends without an answer."""
        self._note = text
        self._dirty = True

    def sent(self, stop: Callable[[], Awaitable[str]] | None = None) -> None:
        """The work's request went out to its provider: from here a stop may
        count it. ``stop`` asks that provider to stop the request and answers
        ``NOT_STARTED``, ``MADE`` or ``RUNNING`` ("" when it cannot tell). A
        request held open gives none: its own end decides. A second call gives
        the ``stop`` of a request whose submit has answered."""
        self._sent = True
        if stop is not None:
            self._stop = stop
        self._wake.set()

    def made(self, saved: str = "") -> None:
        """The provider made or billed this work: it named the result, or
        its cancel came too late. ``saved``: a file the work saved of it."""
        self._made = True
        self._made_at = self._made_at or time.monotonic()
        if saved:
            self._saved.append(saved)
        self._wake.set()

    @property
    def stopping(self) -> bool:
        """A stop was asked: a work that asks its provider again (the next
        picture, a second send) asks nothing more."""
        return self._stopping

    def keep(self, ref: str, until: str) -> None:
        """A later call names this work by ``ref`` (a draft's id), until the
        day ``until``: the platform keeps the job's row for it, and answers
        its record (``kept``) by that name."""
        self._kept = (ref, until)

    # -- the run ----------------------------------------------------------

    def hand_on_at(self, hand_on_after_s: float | None = None) -> float:
        """When the call hands its work on, from its start: the tool's own
        ``hand_on_after_s`` when it is sooner, never later than the caller's
        wait less the margin."""
        latest = max(1.0, self.wait_s - MARGIN_S)
        return min(latest, hand_on_after_s) if hand_on_after_s else latest

    async def run(self, work: Coroutine[Any, Any, Any], *, handed_on: Any,
                  hand_on_after_s: float | None = None, on_end: Callable[[bool], None] | None = None,
                  noun: str = "") -> Any:
        """Run the work for the call. See the module's text.
        ``hand_on_after_s``: the tool hands its work on this soon (a video's
        two and a half minutes), never later than the caller's wait. With no
        job it changes nothing: the call ends inside its call. ``on_end``
        runs once the platform took the job's end, told whether that end was
        the job's own (False: the platform had ended the job, and this late
        end only added the fee of work that was made). ``noun``: what the
        work makes ("video", "picture"), for the chat's line when it stops."""
        if not self.id:
            return await work
        self._on_end = on_end
        self._noun = noun
        task = asyncio.ensure_future(work)
        self._work = task
        _live.add(self)
        beats = asyncio.ensure_future(self._beats(task))
        heard = asyncio.ensure_future(self._stop_heard.wait())
        try:
            done, _ = await asyncio.wait({task, heard}, timeout=self.hand_on_at(hand_on_after_s),
                                         return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            # The call's own cancel (a reply's Stop, the engine's own limit):
            # the call answers nothing more, and the job settles on.
            heard.cancel()
            self.stop_reason = self.stop_reason or "stop"
            self._start_settle(task, beats)
            raise
        heard.cancel()
        if task in done and not self._stop_heard.is_set():
            beats.cancel()
            # The job ends before the call answers, a work that raised too.
            await self._finish(task, answered_in_call=self._answers_in_call(task))
            return self._call_answer(task)
        if not self._stop_heard.is_set():
            out = await self._post("hand-on", {})
            if out is not None and out.get("go") is False:
                self.stop_reason = str(out.get("why") or "stop")
                self._say = str(out.get("say") or "")
                self._stop_heard.set()
        if self._stop_heard.is_set():
            # A stop before the hand-on: the call answers its sentence now,
            # never after the look, and the job settles on.
            self._start_settle(task, beats)
            return self._said()
        _running.add(task)
        task.add_done_callback(_running.discard)
        self._spawn(self._follow(task, beats))
        return handed_on

    def _answers_in_call(self, task: asyncio.Task) -> bool:
        """The call answers the work's own result and the reply gets it: the
        work is done and no Stop cut the call. Only then does the call's
        answer count the fee, and not the job."""
        return task.done() and not task.cancelled() and self.stop_reason != "stop"

    def _call_answer(self, task: asyncio.Task) -> Any:
        """What a call whose work ended before its hand-on answers: the
        work's own result, else the platform's sentence."""
        return self._answer_of(task) if task.done() and not task.cancelled() else self._said()

    @staticmethod
    def _answer_of(task: asyncio.Task) -> Any:
        if task.exception() is not None:
            raise task.exception()  # type: ignore[misc]
        return task.result()

    def _said(self) -> Any:
        """The answer of a call whose job stopped before its hand-on: the
        platform's sentence, who stopped it and not to make it again. An
        error answer, as a call a Stop cut is: the reply never prices it, and
        the job counts the work only on its provider's word."""
        from mcp.types import CallToolResult, TextContent
        return CallToolResult(content=[TextContent(type="text", text=self._say or "This job was stopped.")],
                              isError=True)

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Future:
        follower = asyncio.ensure_future(coro)
        _followers.add(follower)
        follower.add_done_callback(_followers.discard)
        return follower

    async def _beats(self, task: asyncio.Task) -> None:
        """A beat every ``BEAT_EVERY_S`` while the work runs. ``go: false``
        is the platform's stop with its reason, and so is an answer that the
        platform knows no such job (its chat or its person was removed): the
        job settles (``_settle``)."""
        while not task.done():
            await asyncio.sleep(BEAT_EVERY_S)
            body: dict = {}
            if self._dirty:
                body = {"fraction": self._fraction, "message": self._message, "note": self._note}
                self._dirty = False
            out = await self._post("beat", body)
            if out is not None and (out.get("go") is False or out.get("_status") == 404):
                self.stop_reason = str(out.get("why") or "stop")
                self._say = str(out.get("say") or "")
                self._stop_heard.set()
                return

    async def _follow(self, task: asyncio.Task, beats: asyncio.Future) -> None:
        """The work after the hand-on: its end reaches the chat through the
        platform, or a stop settles it."""
        heard = asyncio.ensure_future(self._stop_heard.wait())
        with _suppress():
            await asyncio.wait({task, heard}, return_when=asyncio.FIRST_COMPLETED)
        heard.cancel()
        if self._stop_heard.is_set() and not task.done():
            self._start_settle(task, beats)
            return
        beats.cancel()
        if self._settling is None:
            await self._finish(task, answered_in_call=False)

    # -- the central rule: a work stopped while its provider makes it ----------

    def _start_settle(self, task: asyncio.Task, beats: asyncio.Future | None) -> None:
        """Settle the job once, outside its call (``_settle``)."""
        if beats is not None:
            beats.cancel()
        if self._settling is None:
            self._settling = self._spawn(self._settle(task))

    async def _settle(self, task: asyncio.Task) -> None:
        """THE RULE, one for every tool and provider. A stopped work whose
        request went out is counted only on its provider's word (``MADE``,
        ``RUNNING``), or once no word can come any more; while a request with
        no ``stop`` is still open, its own end decides. Its provider is then
        given up to ``LOOK_S`` to name what it made, and a work that named it
        saves it to its end. Never ended as done: the chat gets one line."""
        self._stopping = True
        self._look_end = min(self._look_end, time.monotonic() + LOOK_S)
        word = await self._word(task)
        if word == NOT_STARTED:
            await self._cut(task)
            await self._end_settled(task)
            return
        if word is not None:
            await self._count_now()
        await self._look(task)
        await self._end_settled(task)

    async def _word(self, task: asyncio.Task) -> str | None:
        """The provider's word on a stopped work: ``NOT_STARTED``, ``MADE``,
        ``RUNNING``, "" when none can come any more, None when the work had
        ended by itself or a request held open ends so (its own end
        decides)."""
        if not self._sent:
            return NOT_STARTED
        while True:
            if task.done():
                # A work that is over decides by its own end: its provider is
                # never asked about a request that ended (fal answers that
                # with its word for made).
                return MADE if self._made else None
            if self._stop is not None:
                try:
                    word = await asyncio.wait_for(self._stop(), STOP_ASK_S)
                except Exception:  # noqa: BLE001  # an answer that did not come is no word
                    logger.info("tool job %s: the provider's stop did not answer", self.id[:8], exc_info=True)
                    word = ""
                return word if word in (NOT_STARTED, MADE, RUNNING) else ""
            if self._made:
                return MADE
            left = self._look_end - time.monotonic()
            if left <= 0:
                return ""
            await self._until_woken(task, left)

    async def _look(self, task: asyncio.Task) -> None:
        """Up to ``LOOK_S`` for the work to end by itself; a work that named
        its result in it (``made``) finishes its save. A work still running
        then is cut, and counted: no word can come any more."""
        while not task.done():
            limit = self._made_at + SAVE_S if self._made_at else self._look_end
            left = limit - time.monotonic()
            if left <= 0:
                break
            await self._until_woken(task, left)
        if not task.done():
            await self._count_now()
            await self._cut(task)

    async def _until_woken(self, task: asyncio.Task, timeout: float) -> None:
        self._wake.clear()
        woken = asyncio.ensure_future(self._wake.wait())
        with _suppress():
            await asyncio.wait({task, woken}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        woken.cancel()

    async def _count_now(self) -> None:
        """The provider had started the work: the platform counts it at
        once, and keeps the mark on the job's row."""
        if self._counted:
            return
        self._counted = True
        await self._post("beat", {"made": True})

    async def _cut(self, task: asyncio.Task) -> None:
        task.cancel()
        with _suppress():
            await asyncio.wait_for(asyncio.shield(task), CANCEL_GRACE_S)

    async def _end_settled(self, task: asyncio.Task) -> None:
        """A settled job's end: stopped, cancelled or lost by who asked, never
        done. ``settled`` says what the chat's line says: ``saved``,
        ``counted`` or ``none``."""
        if self._ended:
            return
        self._ended = True
        _live.discard(self)
        plain = task.done() and not task.cancelled() and task.exception() is None and not _is_error(task.result())
        counted = self._counted or self._made or (self._sent and plain)
        settled = "saved" if counted and self._saved else "counted" if counted else "none"
        body = {"outcome": _outcome_of(self.stop_reason or "stop"), "answer": self._text_of(task),
                "answered_in_call": False, "made": counted, "settled": settled, "noun": self._noun}
        if self._saved:
            body["saved_in"] = os.path.basename(os.path.dirname(self._saved[0]))
        await self._end_body(body)

    async def _finish(self, task: asyncio.Task, *, answered_in_call: bool) -> None:
        if self._ended:
            return
        self._ended = True
        _live.discard(self)
        if not task.done() or task.cancelled():
            outcome = _outcome_of(self.stop_reason or "stop")
        elif task.exception() is not None:
            outcome = "failed"
        else:
            outcome = "failed" if _is_error(task.result()) else "done"
        await self._end_body({"outcome": outcome, "answer": self._text_of(task),
                              "answered_in_call": answered_in_call, "made": self._made or outcome == "done"})

    def _text_of(self, task: asyncio.Task) -> str:
        if task.cancelled() or not task.done():
            return self._note or ""
        if task.exception() is not None:
            return str(task.exception())
        return _text(task.result())

    async def _end_body(self, body: dict) -> None:
        """The job's end, tried until the ceiling or a refusal."""
        if self._kept[0]:
            body |= {"ref": self._kept[0], "keep_until": self._kept[1]}
        deadline = time.monotonic() + END_TRIES_S
        pause = 1.0
        while True:
            out = await self._post("finish", body)
            if out is not None and out.get("_status", 200) < 500:
                if out.get("_status", 200) == 200 and self._on_end is not None:
                    with _suppress():
                        self._on_end(not out.get("late"))
                return
            if time.monotonic() >= deadline:
                return
            await asyncio.sleep(pause)
            pause = min(pause * 2, 60.0)

    def _closing(self) -> asyncio.Future | None:
        """The program ends: a stopped job's look gets the grace in place of
        the minute, and a running work is settled with it."""
        self._look_end = min(self._look_end, time.monotonic() + CANCEL_GRACE_S)
        self._wake.set()
        if self._settling is None and self._work is not None and not self._work.done() and not self._ended:
            self.stop_reason = self.stop_reason or "stop"
            self._start_settle(self._work, None)
        return self._settling

def _outcome_of(reason: str) -> str:
    return {"cancel": "cancelled", "ended": "cancelled"}.get(reason, "stopped")


def _is_error(answer: Any) -> bool:
    return bool(getattr(answer, "isError", False))


def _text(answer: Any) -> str:
    """The text of a tool's answer: a ``CallToolResult``, a list of content
    blocks, or a string."""
    content = getattr(answer, "content", answer)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(getattr(c, "text", "")) for c in content if getattr(c, "text", None))
    return ""


class _suppress:
    """Swallow what a cancelled or failed work raises while it is waited on."""

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        return kind is not None and issubclass(kind, (Exception, asyncio.CancelledError))


async def collected(job_id: str, answer: Any) -> bool:
    """The work of an ended job, collected later by a call that names it (a
    record that kept the job's id): the platform counts its fee once. Sent
    with this session's pass and no key. True when it was counted."""
    if not job_id:
        return False
    out = await ToolJob(job_id)._post("collected", {"answer": _text(answer)})
    return bool(out and out.get("counted"))


async def kept(mcp: str, ref: str) -> dict | None:
    """The platform's record of the work a job named ``ref`` (``keep``):
    ``{"tool", "arguments", "ref", "keep_until"}``, the call's arguments as
    its job's open wrote them. None where there is none: no job opened for
    that call, its day is past, or the platform did not answer."""
    base, token, agent = ToolJob._base()
    if not (base and token and agent and ref):
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{base}/v1/agents/{agent}/tool-jobs/kept/{ref}", params={"mcp": mcp},
                                    headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as e:
        logger.info("the record of %s did not come: %s", ref, e)
        return None
    if resp.status_code != 200:
        return None
    try:
        out = resp.json()
    except ValueError:
        return None
    return out if isinstance(out, dict) and isinstance(out.get("arguments"), dict) else None


async def close_all() -> None:
    """The program's end: every job still at work settles with the grace in
    place of the minute (``_settle``): its provider is asked, it is counted
    when its provider had started it, and its work is cut. A work that named
    its result and still saves is cut when the wait ends too: its count stays
    on the job's row. The platform ends the jobs when it forgets the
    session."""
    settling = [f for job in list(_live) if (f := job._closing()) is not None]
    if settling:
        await asyncio.wait(settling, timeout=STOP_ASK_S + 2 * CANCEL_GRACE_S)
