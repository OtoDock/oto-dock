"""A Docker tool's call the door holds: the road of every forwarded request
of a tool whose manifest names ``server.jobs`` and whose binding is
stateless (``door._forwarded``).

A held call owns the request to the tool from its answer's first byte to its
end, and with it the tool's use (``state.in_flight``), so the engine's stream
only reads from it. Every answer passes the save first: the files the tool
declares (``_meta["otodock/outputs"]``) are given their names by the platform
(``services/mcp/result_files.land``), and the declaration never leaves.

A call of a named tool, where a tool job may open (``tool_jobs.jobs``), opens
one at its start. It is the same job a tool's helper opens, with no key: the
door beats it, hands it on when the call outlasts its wait, and ends it
through ``jobs.finish``, so its line, its count, its wake and its cancel are
the tool jobs' own. Once handed on, no session holds it and no session's end
ends it: its work runs on the server. An engine that hangs up before the
hand-on with no stop asked (a paired computer's link that drops, a session
that closes) hands the call on too.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any

from services.containers import door, state

logger = logging.getLogger("otodock.containers")

#: The door's own words after ``jobs.HANDED_ON`` when a call goes on as a job.
RUNS_ON = ("It runs on as a job. Its result comes to this chat by itself when it is ready. "
           "Do not call it again.")
#: The declaration's key in a result's ``_meta``.
OUTPUTS_KEY = "otodock/outputs"

# What the held call's inbox carries: an event of the tool's answer, the
# answer's stream ended, the engine's stream closed.
_FROM_TOOL = "from-tool"
_TOOL_ENDED = "tool-ended"
_ENGINE_LEFT = "engine-left"

_held: dict[str, HeldCall] = {}


def jobs_of(manifest) -> tuple[str, ...]:
    return tuple(getattr(getattr(manifest, "server", None), "jobs", ()) or ())


def opted_in(manifest) -> bool:
    """A tool whose calls the door holds."""
    return bool(jobs_of(manifest))


def may_go_on(manifest, tool: str) -> bool:
    """A tool whose call may go on as a job (``server.jobs``)."""
    named = jobs_of(manifest)
    return "*" in named or tool in named


@dataclass
class HeldCall:
    session_id: str
    manifest: Any
    rpc: str
    rid: Any
    upstream: Any
    started: float = 0.0
    row: dict | None = None
    wait_s: float = 0.0
    inbox: asyncio.Queue = field(default_factory=asyncio.Queue)
    out: asyncio.Queue = field(default_factory=asyncio.Queue)
    engine: bool = True
    handed: bool = False
    done: bool = False
    closed: bool = False
    task: asyncio.Task | None = None
    reader: asyncio.Task | None = None

    # -- the engine's side -------------------------------------------------

    def tell(self, chunk: bytes) -> None:
        if self.engine and not self.handed:
            self.out.put_nowait(chunk)

    def close_engine(self) -> None:
        if self.engine:
            self.out.put_nowait(None)

    def engine_gone(self) -> None:
        """The engine's stream closed (its generator ended or was cancelled)."""
        if not self.done:
            self.inbox.put_nowait((_ENGINE_LEFT,))


def _answer_event(obj: dict, sentences: list[str]) -> bytes:
    return door._event(_without_outputs(obj, sentences))


def _without_outputs(obj: dict, sentences: list[str] | None = None) -> dict:
    """The answer with its declaration removed, and the save's sentences after
    the tool's own text."""
    result = obj.get("result")
    if not isinstance(result, dict):
        return obj
    result = dict(result)
    meta = result.get("_meta")
    if isinstance(meta, dict) and OUTPUTS_KEY in meta:
        meta = {k: v for k, v in meta.items() if k != OUTPUTS_KEY}
        if meta:
            result["_meta"] = meta
        else:
            result.pop("_meta", None)
    if sentences and isinstance(result.get("content"), list):
        result["content"] = [*result["content"], *({"type": "text", "text": t} for t in sentences)]
    return {**obj, "result": result}


def declared(obj: dict) -> list:
    """The files an answer declares, as the tool wrote them (checked by the
    save)."""
    result = obj.get("result")
    meta = result.get("_meta") if isinstance(result, dict) else None
    out = meta.get(OUTPUTS_KEY) if isinstance(meta, dict) else None
    return out if isinstance(out, list) else []


def answer_text(obj: dict, sentences: list[str]) -> tuple[str, bool]:
    """The answer's words as the job keeps them, and whether it failed: its
    text (``result_files.text_of``), then the save's sentences. A lone
    surrogate (a name that is no text, sent as a JSON escape) is kept as
    ``?``: the database refuses it, and the job would end lost."""
    from services.mcp import result_files
    err = obj.get("error")
    if err is not None:
        msg = err.get("message") if isinstance(err, dict) else ""
        text, failed = str(msg or "The tool answered with an error."), True
    else:
        raw = obj.get("result")
        result: dict = raw if isinstance(raw, dict) else {}
        parts = [result_files.text_of(result.get("content")), *sentences]
        text, failed = "\n".join(p for p in parts if p), bool(result.get("isError"))
    return text.encode("utf-8", "replace").decode("utf-8"), failed


def _one(obj, rid) -> dict:
    """The answer of ``rid`` in a message or a batch."""
    for one in obj if isinstance(obj, list) else [obj]:
        if isinstance(one, dict) and one.get("id") == rid:
            return one
    return {}


async def relay(session_id: str, cred, manifest, access, rpc: str, rid, upstream, body: bytes,
                inbound_headers) -> AsyncGenerator[bytes, None]:
    """The engine's stream of a held call: keepalives, the tool's events, and
    the answer after the save, or the hand-on. The held call owns the request
    from this function's first line, before anything is awaited, and goes on
    after this stream ends; the job opens inside it (``_hold``)."""
    from core.background import FINISH, spawn
    call = HeldCall(session_id, manifest, rpc, rid, upstream, started=time.monotonic())
    st = state.of(manifest.name)
    st.in_flight += 1
    call.reader = spawn(_read(call), name=f"reader:{manifest.name}", owner="containers", at_stop=FINISH)
    call.task = spawn(_hold(call, cred, access, body, inbound_headers), name=f"held:{manifest.name}",
                      owner="containers", at_stop=FINISH)
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(call.out.get(), timeout=door.KEEPALIVE_S)
            except asyncio.TimeoutError:
                yield door._KEEPALIVE
                continue
            if chunk is None:
                return
            yield chunk
    finally:
        call.engine = False
        call.engine_gone()


async def _open(call: HeldCall, cred, access, body: bytes, inbound_headers) -> None:
    """The job of a named tool's call, where one may open: its row, its wait.
    A row opened here that cannot be read back is ended at once: no row is
    left running with no held call."""
    from auth.providers import user_of_session_token
    from services.tool_jobs import jobs
    from storage.mcp import tool_job_store as store
    from storage.pg import run_db
    try:
        msg = json.loads(body) if body else {}
    except ValueError:
        return
    params = msg.get("params") if isinstance(msg, dict) else None
    if not isinstance(params, dict):
        return
    name = params.get("name")
    if not isinstance(name, str) or not may_go_on(call.manifest, name):
        return
    bearers = [v for k, v in inbound_headers if k.lower() == "authorization"]
    scheme, _, token = (bearers[0] if len(bearers) == 1 else "").strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return
    u = await user_of_session_token(token.strip())
    if u is None or u.session_id != call.session_id:
        return
    title = await _title(cred, call.manifest, access, name)
    raw_args = params.get("arguments")
    args = raw_args if isinstance(raw_args, dict) else {}
    out = await run_db(lambda: jobs.open_job(u, mcp=call.manifest.name, tool=name, title=title,
                                             arguments=args, door=True))
    call.wait_s = float(out.get("wait_s") or 0)
    if not out.get("job"):
        return
    try:
        call.row = await run_db(store.get, out["job"])
    finally:
        if call.row is None:
            # The row could not be read back: no held call will beat it.
            with contextlib.suppress(Exception):
                await run_db(store.end, out["job"], store.LOST, message=jobs.REASON_DOOR)
                jobs._index_drop(u.session_id, out["job"])
    if call.row is not None:
        _held[call.row["id"]] = call


async def _title(cred, manifest, access, tool: str) -> str:
    """The tool's own title in its record, else its name in words."""
    with contextlib.suppress(Exception):
        listing = await door._record(cred, manifest, access)
        for t in ((listing or {}).get("lists") or {}).get("tools/list") or []:
            if isinstance(t, dict) and t.get("name") == tool:
                raw = t.get("annotations")
                ann: dict = raw if isinstance(raw, dict) else {}
                title = t.get("title") or ann.get("title")
                if isinstance(title, str) and title.strip():
                    return title.strip()
    return tool.replace("_", " ")


async def _read(call: HeldCall) -> None:
    """The tool's answer, event by event (``door.read_events``), into the
    held call's inbox."""
    async for raw, obj in door.read_events(call.upstream, call.manifest):
        call.inbox.put_nowait((_FROM_TOOL, raw, obj))
    call.inbox.put_nowait((_TOOL_ENDED,))


async def _hold(call: HeldCall, cred, access, body: bytes, inbound_headers) -> None:
    """The held call's one loop: the job's open, then the tool's events, the
    engine's hang-up, the hand-on's time and the beats, one at a time. Every
    way out of it closes the request (``_hang_up``)."""
    from services.tool_jobs import jobs
    try:
        if call.rpc == "tools/call":
            try:
                await _open(call, cred, access, body, inbound_headers)
            except Exception:
                # No job then: the call is held and answered in its call.
                logger.exception("Docker MCP %s: its job could not open", call.manifest.name)
        hand_on_at = call.started + jobs.hand_on_after(call.wait_s) if call.row else None
        next_beat = call.started + jobs.DOOR_BEAT_S
        while not call.done:
            now = time.monotonic()
            due = [t for t in (next_beat if call.row else None,
                               None if call.handed else hand_on_at) if t is not None]
            timeout = max(0.0, min(due) - now) if due else None
            item = await _next(call, timeout)
            if item is not None:
                await _take(call, item)
                continue
            if hand_on_at is not None and not call.handed and time.monotonic() >= hand_on_at:
                await _hand_on(call)
                continue
            if call.row is not None and time.monotonic() >= next_beat:
                next_beat = time.monotonic() + jobs.DOOR_BEAT_S
                go = await _beat(call)
                if go is not None and not go.get("go"):
                    await _stopped(call, go)
    except asyncio.CancelledError:
        # The platform stops: the request closes, the row stays running and
        # the boot ends it.
        raise
    except Exception:
        logger.exception("Docker MCP %s: its held call failed", call.manifest.name)
        await _failed(call)
    finally:
        await _hang_up(call)


async def _next(call: HeldCall, timeout: float | None) -> tuple | None:
    """The inbox's next item, or None when ``timeout`` passes first. A wait
    of zero takes what is already there."""
    if timeout is not None and timeout <= 0:
        try:
            return call.inbox.get_nowait()
        except asyncio.QueueEmpty:
            return None
    try:
        return await asyncio.wait_for(call.inbox.get(), timeout=timeout)
    except asyncio.TimeoutError:
        return None


async def _beat(call: HeldCall) -> dict | None:
    """One beat of the job (``jobs.beat_shown``). A beat that fails is logged
    and the next one comes, as the shared helper does with a beat that did
    not reach the platform (``mcps/_shared/tool_job.py``): only the job's own
    ``go: false`` ends the work, and the lease stays the bound."""
    from services.tool_jobs import jobs
    if call.row is None:
        return None
    try:
        return await jobs.beat_shown(call.row)
    except Exception as e:  # noqa: BLE001  # the next beat is tried; the lease bounds a door that stays mute
        logger.warning("Docker MCP %s: a beat of job %s failed: %s", call.manifest.name,
                       (call.row or {}).get("id", "")[:8], type(e).__name__)
        return None


async def _failed(call: HeldCall) -> None:
    """The held call itself failed: the engine reads that the tool did not
    answer, and a job that runs ends at once with its line."""
    from services.tool_jobs import jobs
    from storage.mcp import tool_job_store as store
    from storage.pg import run_db
    call.done = True
    if call.engine and not call.handed and call.rid is not None:
        sentence = door._sentence(door.SENTENCE_SILENT, call.manifest)
        call.out.put_nowait(door._event(door._refusal_for(call.rpc, call.rid, sentence)))
    call.close_engine()
    if call.row is None:
        return
    with contextlib.suppress(Exception):
        row = await run_db(store.get, call.row["id"])
        if row is not None and not row["ended_at"]:
            await jobs.end(row, store.LOST, reason=jobs.REASON_DOOR)


async def _take(call: HeldCall, item: tuple) -> None:
    kind = item[0]
    if kind == _FROM_TOOL:
        _raw, obj = item[1], item[2]
        if door._answers(obj, call.rid):
            await _answered(call, _one(obj, call.rid))
        else:
            call.tell(item[1] + b"\n\n")
        return
    if kind == _TOOL_ENDED:
        await _no_answer(call)
        return
    # The engine hung up.
    if call.handed or call.done:
        return
    if call.row is None:
        call.done = True
        return
    await _hand_on(call)


def _drain(call: HeldCall) -> list[tuple]:
    items = []
    while True:
        try:
            items.append(call.inbox.get_nowait())
        except asyncio.QueueEmpty:
            return items


async def _hand_on(call: HeldCall) -> None:
    """The call goes on as a job, unless a stop or a cancel was asked first.
    The loop takes what the inbox already holds before it looks at the
    hand-on's time, so an answer or an ended stream that is already there is
    taken in the call; one that comes while the hand-on is written is the
    job's, a moment later."""
    from services.tool_jobs import jobs
    assert call.row is not None
    out = await jobs.hand_on_shown(call.row)
    if out.get("go"):
        jobs.detach(call.row)
        call.handed = True
        if call.engine:
            text = f"{jobs.HANDED_ON}\n{RUNS_ON}"
            call.out.put_nowait(door._event({"jsonrpc": "2.0", "id": call.rid, "result": {
                "content": [{"type": "text", "text": text}]}}))
            call.out.put_nowait(None)
        logger.info("Docker MCP %s: call went on as job %s", call.manifest.name, call.row["id"][:8])
        return
    await _stopped(call, out)


async def _stopped(call: HeldCall, go: dict) -> None:
    """A stop, a cancel or the platform's own end reached the job: the door
    hangs up, so the tool stops, and the job ends as its ask says. An answer
    already here is the work that ended before the stop."""
    from services.tool_jobs import jobs
    from storage.mcp import tool_job_store as store
    from storage.pg import run_db
    for item in _drain(call):
        if item[0] == _FROM_TOOL and door._answers(item[2], call.rid):
            await _answered(call, _one(item[2], call.rid))
            return
    if call.engine and not call.handed:
        call.out.put_nowait(door._event(door._tool_result(call.rid, go.get("say") or "")))
        call.out.put_nowait(None)
    call.done = True
    await _hang_up(call)
    assert call.row is not None
    fresh = await run_db(store.get, call.row["id"])
    if fresh is not None and not fresh["ended_at"]:
        await jobs.finish(fresh, outcome="stopped", answer="", answered_in_call=False)


async def _answered(call: HeldCall, obj: dict) -> None:
    """The tool's answer. The job's ask is read ONCE, before the save, and
    that reading alone decides who answers the engine and how the job ends.
    Then the save: as the session for an answer in its call or a call that
    never had a job; as the job's wake for a job that answers later; nothing
    for a job the platform removed or work a person stopped that nobody pays
    for. A save that fails by the platform's own fault is tried once more,
    then leaves the hidden files in place (``result_files.land_declared``)."""
    from services.mcp import result_files
    from services.tool_jobs import jobs
    from storage.mcp import tool_job_store as store
    from storage.pg import run_db
    call.done = True
    had_job = call.row is not None
    row = await run_db(store.get, call.row["id"]) if call.row is not None else None
    asked = ""
    if row is not None:
        asked = row.get("asked") or ("stop" if row["id"] in jobs._stop_marked and row["state"] == store.CALLING
                                     else "")
    in_call = call.engine and not call.handed and not asked
    files = declared(obj)
    agent = (call.row or {}).get("agent") or ""
    saved: list[str] = []
    sentences: list[str] = []
    priced = row is not None and _priced(row, obj)
    try:
        if had_job and row is None:
            # The platform removed the job (its chat or its person's account):
            # nobody is left to save as.
            sentences = await result_files.drop_declared(files, agent=agent, why=jobs.SAVE_REMOVED)
        elif asked and not priced:
            # The person stopped work nobody pays for: its file is not kept.
            await result_files.drop_declared(files, agent=agent)
        elif in_call or not had_job:
            saved, sentences = await result_files.land_declared(files, session_id=call.session_id)
        else:
            saved, sentences = await result_files.land_declared(files, session_id=call.session_id, row=row)
    except Exception:
        logger.exception("Docker MCP %s: a declared file could not be saved", call.manifest.name)
        sentences = result_files.kept_declared(files, agent=agent)
    if in_call and not call.engine:
        # The engine left while the file was saved: the job tells instead.
        in_call = False
    text, failed = answer_text(obj, sentences)
    if in_call or (not had_job and call.engine):
        call.out.put_nowait(_answer_event(obj, sentences))
        call.out.put_nowait(None)
    elif call.engine and not call.handed and row is not None:
        said = await run_db(jobs.stop_answer, row)
        call.out.put_nowait(door._event(door._tool_result(call.rid, said.get("say") or "")))
        call.out.put_nowait(None)
    if row is None:
        return
    if asked:
        if priced:
            await jobs.finish(row, outcome="done", answer=text, answered_in_call=False, made=True,
                              settled="saved" if saved else "counted", noun="file")
        else:
            await jobs.finish(row, outcome="stopped", answer="", answered_in_call=False)
        return
    state_ = store.FAILED if failed else store.DONE
    if in_call:
        # The ask read above decided this: a Stop that lands during the save
        # finds the engine answered, and the job ends in its call.
        ended = await jobs.end(row, state_, answer=text, in_call=True)
    else:
        ended = await jobs.finish(row, outcome="failed" if failed else "done", answer=text,
                                  answered_in_call=False)
    if ended is None and saved:
        logger.info("Docker MCP %s: job %s ended another way while its file was saved",
                    call.manifest.name, row["id"][:8])


def _priced(row: dict, obj: dict) -> bool:
    """Whether the job's work has a price (``jobs.fee_of_job``)."""
    from services.tool_jobs import jobs
    text, _failed = answer_text(obj, [])
    return jobs.fee_of_job(row, text) is not None


async def _no_answer(call: HeldCall) -> None:
    """The tool's stream ended with no answer: its container stopped, or its
    process ended."""
    from services.tool_jobs import jobs
    from storage.mcp import tool_job_store as store
    from storage.pg import run_db
    call.done = True
    sentence = door._sentence(door.SENTENCE_SILENT, call.manifest)
    if call.engine and not call.handed and call.rid is not None:
        logger.warning("Docker MCP %s: no answer to its %s", call.manifest.name, call.rpc or "request")
        call.out.put_nowait(door._event(door._refusal_for(call.rpc, call.rid, sentence)))
    call.close_engine()
    if call.row is None:
        return
    row = await run_db(store.get, call.row["id"])
    if row is None or row["ended_at"]:
        return
    if call.handed or row.get("asked"):
        if row.get("asked"):
            await jobs.finish(row, outcome="stopped", answer="", answered_in_call=False)
        else:
            await jobs.end(row, store.LOST, reason=jobs.REASON_TOOL)
        return
    await jobs.finish(row, outcome="failed", answer=sentence, answered_in_call=True)


async def _hang_up(call: HeldCall) -> None:
    """The request to the tool closed, once: the tool's server ends the call's
    handler when its caller hangs up. The tool's use ends with it."""
    if call.reader is not None and not call.reader.done():
        call.reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await call.reader
    if call.closed:
        return
    call.closed = True
    with contextlib.suppress(Exception):
        await call.upstream.aclose()
    st = state.of(call.manifest.name)
    st.in_flight -= 1
    st.last_use = time.monotonic()
    if call.row is not None:
        _held.pop(call.row["id"], None)


def held(job_id: str) -> HeldCall | None:
    return _held.get(job_id)


def reset_for_tests() -> None:
    _held.clear()
