"""A tool's half of its job: one reference (``mcps/_shared/tool_job.py``) and a
byte copy as ``_tool_job.py`` in each tool whose call may outlast its
caller's wait. The helper ends the job inside the call or hands the work on,
lets only the job's own answer end the work, and tries its end past a
platform that is away."""

from __future__ import annotations

import asyncio
import datetime
import importlib.util
import json
import time

import httpx
import pytest

from services.tool_jobs import jobs
from tests._paths import CUSTOM_MCPS, REPO_ROOT

# A day a tool may keep a record until, read from the clock: a fixed one comes due.
_KEEP_UNTIL = (datetime.date.today() + datetime.timedelta(days=14)).isoformat()

REFERENCE = REPO_ROOT / "mcps" / "_shared" / "tool_job.py"
TOOLS: tuple[str, ...] = ("image-gen-mcp", "video-gen-mcp")


def _load():
    spec = importlib.util.spec_from_file_location("tool_job_reference", REFERENCE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("tool", TOOLS)
def test_each_tool_carries_the_reference_copy(tool):
    assert (CUSTOM_MCPS / tool / "_tool_job.py").read_bytes() == REFERENCE.read_bytes(), (
        f"{tool}/_tool_job.py drifted from mcps/_shared/tool_job.py: copy it again")


def test_the_rigs_stand_in_carries_the_reference_copy():
    stub = REPO_ROOT / "rig" / "fixtures" / "tool-job-stub" / "_tool_job.py"
    assert stub.read_bytes() == REFERENCE.read_bytes(), "the rig's stand-in drifted: copy it again"


def test_every_tool_with_a_copy_is_listed_here():
    assert {p.parent.name for p in CUSTOM_MCPS.glob("*/_tool_job.py")} == set(TOOLS)


def test_the_hand_on_line_is_the_platforms():
    assert _load().HANDED_ON == jobs.HANDED_ON


class _Platform:
    """A fake platform: answers each step from a script and records the
    posts."""

    def __init__(self, answers: dict[str, list]):
        self.answers = {k: list(v) for k, v in answers.items()}
        self.posts: list[tuple[str, dict]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        step = request.url.path.rsplit("/", 1)[-1]
        step = "open" if step == "tool-jobs" else step
        self.posts.append((step, json.loads(request.content or b"{}")))
        queue = self.answers.get(step) or [{"go": True}]
        out = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(out, Exception):
            raise out
        if isinstance(out, int):
            return httpx.Response(out, json={"detail": "x"})
        return httpx.Response(200, json=out)

    def steps(self) -> list[str]:
        return [s for s, _ in self.posts]

    def finish(self) -> dict:
        return [b for s, b in self.posts if s == "finish"][-1]


@pytest.fixture
def helper(monkeypatch):
    mod = _load()
    monkeypatch.setenv("PROXY_URL", "http://platform.test")
    monkeypatch.setenv("PROXY_API_KEY", "session-pass")
    monkeypatch.setenv("OTO_AGENT_NAME", "studio")
    monkeypatch.setattr(mod, "MARGIN_S", 0.0)
    monkeypatch.setattr(mod, "BEAT_EVERY_S", 0.02)
    monkeypatch.setattr(mod, "OPEN_TRIES_S", 0.2)
    monkeypatch.setattr(mod, "CANCEL_GRACE_S", 1.0)
    monkeypatch.setattr(mod.asyncio, "sleep", _quick_sleep)
    return mod


_real_sleep = asyncio.sleep


async def _quick_sleep(seconds: float) -> None:
    await _real_sleep(min(seconds, 0.02))


def _wire(monkeypatch, mod, platform: _Platform) -> None:
    transport = httpx.MockTransport(platform.handler)
    real = httpx.AsyncClient

    def _client(*a, **kw):
        kw["transport"] = transport
        return real(*a, **kw)
    monkeypatch.setattr(mod.httpx, "AsyncClient", _client)


async def _open(mod, wait_s: float = 0.3):
    return await mod.ToolJob.open(mcp="video-gen-mcp", tool="generate_video", arguments={"p": 1},
                                  title="clip", declared_s=wait_s)


def _open_answer(wait_s: float = 0.3) -> dict:
    return {"job": "j1", "key": "k1", "wait_s": wait_s}


@pytest.mark.asyncio
async def test_a_work_that_ends_in_time_ends_its_job_inside_the_call(helper, monkeypatch):
    p = _Platform({"open": [_open_answer()], "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)

    async def work():
        return "Saved to: clip.mp4"
    assert await job.run(work(), handed_on="handed") == "Saved to: clip.mp4"
    assert p.steps() == ["open", "finish"]
    assert p.finish() == {"outcome": "done", "answer": "Saved to: clip.mp4", "answered_in_call": True, "made": True}


@pytest.mark.asyncio
async def test_a_work_past_the_wait_is_handed_on_and_ends_through_the_platform(helper, monkeypatch):
    p = _Platform({"open": [_open_answer(0.05)], "hand-on": [{"go": True}], "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)
    release = asyncio.Event()

    async def work():
        job.progress(0.5, "half")
        await release.wait()
        return "Saved to: late.mp4"
    assert await job.run(work(), handed_on="handed") == "handed"
    release.set()
    for _ in range(100):
        if "finish" in p.steps():
            break
        await _real_sleep(0.01)
    assert p.finish() == {"outcome": "done", "answer": "Saved to: late.mp4", "answered_in_call": False, "made": True}


@pytest.mark.asyncio
async def test_only_the_jobs_own_answer_ends_the_work(helper, monkeypatch):
    """A connection error, a 5xx, a paired computer's 502 and a session's 401
    end nothing; ``go: false`` cancels the work with its reason."""
    p = _Platform({"open": [_open_answer(0.05)], "hand-on": [{"go": True}],
                   "beat": [httpx.ConnectError("down"), 503, 502, 401, {"go": False, "why": "cancel"}],
                   "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)
    cancelled = asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
    await job.run(work(), handed_on="handed")
    await asyncio.wait_for(cancelled.wait(), 5)
    for _ in range(100):
        if "finish" in p.steps():
            break
        await _real_sleep(0.01)
    assert p.steps().count("beat") == 5
    assert p.finish()["outcome"] == "cancelled"


@pytest.mark.asyncio
async def test_a_job_the_platform_no_longer_knows_stops_its_work(helper, monkeypatch):
    """Its chat or its person was removed: the beat answers 404."""
    p = _Platform({"open": [_open_answer(0.05)], "hand-on": [{"go": True}], "beat": [404], "finish": [404]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)
    cancelled = asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
    await job.run(work(), handed_on="handed")
    await asyncio.wait_for(cancelled.wait(), 5)
    for _ in range(100):
        if "finish" in p.steps():
            break
        await _real_sleep(0.01)
    assert p.steps().count("beat") == 1 and p.steps().count("finish") == 1
    assert p.finish()["outcome"] == "stopped"


@pytest.mark.asyncio
async def test_a_stop_asked_before_the_hand_on_stops_the_work(helper, monkeypatch):
    p = _Platform({"open": [_open_answer(0.05)], "hand-on": [{"go": False, "why": "stop"}],
                   "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)

    async def work():
        await asyncio.Event().wait()
    answer = await job.run(work(), handed_on="handed")
    await job._settling
    assert p.finish()["outcome"] == "stopped" and p.finish()["made"] is False
    assert answer.isError is True and [c.text for c in answer.content] == ["This job was stopped."]


@pytest.mark.asyncio
async def test_the_end_is_tried_again_past_a_platform_that_is_away(helper, monkeypatch):
    p = _Platform({"open": [_open_answer()], "finish": [503, httpx.ConnectError("restart"), {"ok": True}]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)

    async def work():
        return "ok"
    await job.run(work(), handed_on="handed")
    assert p.steps().count("finish") == 3


@pytest.mark.asyncio
async def test_with_no_answer_to_the_open_the_call_runs_without_a_job(helper, monkeypatch):
    p = _Platform({"open": [httpx.ConnectError("down")]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper, wait_s=600)
    assert job.id == "" and job.call_deadline_s == 600

    async def work():
        return "ok"
    assert await job.run(work(), handed_on="handed") == "ok"
    assert set(p.steps()) == {"open"}


@pytest.mark.asyncio
async def test_the_calls_own_cancel_through_the_mcp_server_stops_the_work(helper, monkeypatch):
    """The SDK's own server cancels the call's handler on a client's
    ``notifications/cancelled`` (anyio's cancel, not a fake): the work stops
    and the job ends stopped."""
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.shared.memory import create_connected_server_and_client_session

    p = _Platform({"open": [_open_answer(30)], "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    started, stopped = asyncio.Event(), asyncio.Event()
    server = Server("stub")

    @server.list_tools()
    async def _tools():
        return [types.Tool(name="long", inputSchema={"type": "object"})]

    @server.call_tool()
    async def _call(name, arguments):
        job = await _open(helper, wait_s=30)

        async def work():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                raise
        return await job.run(work(), handed_on=[types.TextContent(type="text", text="handed")])

    async with create_connected_server_and_client_session(server) as client:
        request_id = client._request_id
        call = asyncio.ensure_future(client.call_tool("long", {}))
        await asyncio.wait_for(started.wait(), 5)
        await client.send_notification(types.ClientNotification(types.CancelledNotification(
            params=types.CancelledNotificationParams(requestId=request_id, reason="stop"))))
        await asyncio.wait_for(stopped.wait(), 5)
        call.cancel()
    for _ in range(100):
        if "finish" in p.steps():
            break
        await _real_sleep(0.01)
    assert p.finish()["outcome"] == "stopped"


@pytest.mark.asyncio
async def test_a_tool_may_hand_its_work_on_early_but_never_after_the_wait(helper, monkeypatch):
    """The tool's own ``hand_on_after_s`` hands on sooner (the video tool's
    150 s), never later than the caller's wait less the margin."""
    p = _Platform({"open": [_open_answer(5.0)], "hand-on": [{"go": True}], "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)
    release = asyncio.Event()

    async def work():
        await release.wait()
        return "ok"
    started = asyncio.get_running_loop().time()
    assert await job.run(work(), handed_on="handed", hand_on_after_s=0.1) == "handed"
    assert asyncio.get_running_loop().time() - started < 2.0
    release.set()
    job2 = await _open(helper)
    assert job2.hand_on_at(1000.0) == job2.wait_s - helper.MARGIN_S


@pytest.mark.asyncio
async def test_with_no_job_an_early_hand_on_changes_nothing(helper, monkeypatch):
    p = _Platform({"open": [httpx.ConnectError("down")]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper, wait_s=600)

    async def work():
        await _real_sleep(0.2)
        return "made"
    assert await job.run(work(), handed_on="handed", hand_on_after_s=0.01) == "made"


@pytest.mark.asyncio
async def test_a_collected_work_is_told_with_the_sessions_pass_and_no_key(helper, monkeypatch):
    p = _Platform({"collected": [{"counted": True}]})
    keys: list[str | None] = []
    real = p.handler

    def _handler(request):
        keys.append(request.headers.get("X-Tool-Job-Key"))
        return real(request)
    p.handler = _handler
    _wire(monkeypatch, helper, p)
    assert await helper.collected("j7", "Saved to: clip.mp4") is True
    assert p.posts == [("collected", {"answer": "Saved to: clip.mp4"})] and keys == [None]
    assert await helper.collected("", "Saved to: clip.mp4") is False
    assert len(p.posts) == 1


# ---------------------------------------------------------------------------
# The fix round: what a stopped call answers, made work, a work that raises
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["beat", "hand-on"])
async def test_a_call_whose_job_stops_before_its_hand_on_answers_the_platforms_sentence(helper, monkeypatch, where):
    said = {"go": False, "why": "cancel", "say": "Ana cancelled this job. Do not make it again."}
    answers = {"beat": [said]} if where == "beat" else {"hand-on": [said]}
    p = _Platform({"open": [_open_answer(0.3 if where == "beat" else 0.05)], **answers, "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)

    async def work():
        await asyncio.Event().wait()
    answer = await job.run(work(), handed_on="handed")
    # An error answer the reply never prices, with who stopped it.
    assert answer.isError is True
    assert [c.text for c in answer.content] == ["Ana cancelled this job. Do not make it again."]
    await job._settling
    assert p.finish()["outcome"] == "cancelled" and p.finish()["made"] is False


@pytest.mark.asyncio
async def test_a_stopped_work_its_vendor_billed_says_it_was_made(helper, monkeypatch):
    p = _Platform({"open": [_open_answer(0.05)], "hand-on": [{"go": True}],
                   "beat": [{"go": False, "why": "cancel", "say": "x"}], "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)

    async def work():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            job.made()      # the vendor's cancel came too late: it billed
            raise
    await job.run(work(), handed_on="handed")
    for _ in range(100):
        if "finish" in p.steps():
            break
        await _real_sleep(0.01)
    assert p.finish()["outcome"] == "cancelled" and p.finish()["made"] is True


@pytest.mark.asyncio
async def test_a_work_that_raises_inside_its_wait_ends_its_job(helper, monkeypatch):
    p = _Platform({"open": [_open_answer(0.3)], "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)

    async def work():
        raise RuntimeError("the vendor refused the prompt")
    with pytest.raises(RuntimeError):
        await job.run(work(), handed_on="handed")
    assert p.steps() == ["open", "finish"]
    assert p.finish() == {"outcome": "failed", "answer": "the vendor refused the prompt", "answered_in_call": True,
                          "made": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("answers,told", [
    ([{"ok": True}], [True]),                                   # the job's own end
    ([{"ok": True, "late": True, "counted": True}], [False]),   # the platform had ended it
    ([404], []),
])
async def test_the_tool_hears_once_the_platform_took_its_jobs_end_and_whose_end_it_was(helper, monkeypatch, answers,
                                                                                    told):
    p = _Platform({"open": [_open_answer()], "finish": answers})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)
    ended: list[bool] = []

    async def work():
        return "ok"
    await job.run(work(), handed_on="handed", on_end=ended.append)
    assert ended == told


@pytest.mark.asyncio
async def test_a_work_still_in_its_cancel_path_answers_the_sentence_at_a_refused_hand_on(helper, monkeypatch):
    p = _Platform({"open": [_open_answer(0.05)],
                   "hand-on": [{"go": False, "why": "cancel", "say": "Ana cancelled this job. Do not make it again."}],
                   "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    monkeypatch.setattr(helper, "CANCEL_GRACE_S", 0.05)
    job = await _open(helper)
    cleaning = asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await cleaning.wait()           # its vendor's cancel takes longer than the grace
    answer = await job.run(work(), handed_on="handed")
    await job._settling
    cleaning.set()
    assert answer.isError is True
    assert [c.text for c in answer.content] == ["Ana cancelled this job. Do not make it again."]
    assert p.finish()["outcome"] == "cancelled" and p.finish()["answered_in_call"] is False


@pytest.mark.asyncio
async def test_a_stopped_call_answers_the_sentence_through_the_tool_server(monkeypatch):
    """The rig's stand-in, called through the MCP SDK's own handler: the
    answer is the platform's sentence (an error answer, which no reply
    prices), never an empty answer the SDK turns into its own odd error."""
    import sys

    from mcp import types

    from tests._paths import load_mcp_server
    stub = load_mcp_server(REPO_ROOT / "rig" / "fixtures" / "tool-job-stub")
    tj = sys.modules[stub.ToolJob.__module__]
    monkeypatch.setenv("PROXY_URL", "http://platform.test")
    monkeypatch.setenv("PROXY_API_KEY", "session-pass")
    monkeypatch.setenv("OTO_AGENT_NAME", "studio")
    for name, value in (("MARGIN_S", 0.0), ("BEAT_EVERY_S", 0.02), ("OPEN_TRIES_S", 0.2), ("CANCEL_GRACE_S", 1.0)):
        monkeypatch.setattr(tj, name, value)
    p = _Platform({"open": [_open_answer(5.0)],
                   "beat": [{"go": False, "why": "cancel", "say": "Ana cancelled this job. Do not make it again."}],
                   "finish": [{"ok": True}]})
    _wire(monkeypatch, tj, p)
    handler = stub.server.request_handlers[types.CallToolRequest]
    out = await handler(types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(
        name="wait", arguments={"seconds": 3})))
    result = out.root
    assert result.isError is True
    assert [c.text for c in result.content] == ["Ana cancelled this job. Do not make it again."]



@pytest.mark.asyncio
async def test_a_name_kept_for_a_later_call_rides_the_jobs_end(helper, monkeypatch):
    p = _Platform({"open": [_open_answer()], "finish": [{"ok": True}]})
    _wire(monkeypatch, helper, p)
    job = await _open(helper)

    async def work():
        job.keep("d-1", _KEEP_UNTIL)
        return "Draft id d-1."
    await job.run(work(), handed_on="handed")
    assert p.finish()["ref"] == "d-1" and p.finish()["keep_until"] == _KEEP_UNTIL


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,record", [
    ({"tool": "generate_video", "arguments": {"duration_seconds": 10}, "ref": "d-1", "keep_until": _KEEP_UNTIL},
     True),
    (404, False),
    ({"tool": "generate_video", "arguments": "not a record"}, False),
])
async def test_a_kept_record_is_read_by_its_name(helper, monkeypatch, answer, record):
    p = _Platform({"d-1": [answer]})
    _wire(monkeypatch, helper, p)
    got = await helper.kept("video-gen-mcp", "d-1")
    assert (got == answer) if record else got is None
    assert p.steps() == ["d-1"]


# ---------------------------------------------------------------------------
# The central rule: a work stopped while its provider makes it (_settle)
# ---------------------------------------------------------------------------

SAVED = "/w/generated-assets/clip.mp4"


def _stopped_by(why: str = "stop", say: str = "This job was stopped with the reply.") -> dict:
    return {"open": [_open_answer(5.0)], "beat": [{"go": False, "why": why, "say": say}, {"go": True}],
            "finish": [{"ok": True}]}


def _counts(p: _Platform) -> int:
    return sum(1 for step, body in p.posts if step == "beat" and body.get("made"))


@pytest.fixture
def rule(helper, monkeypatch):
    monkeypatch.setattr(helper, "LOOK_S", 0.5)
    monkeypatch.setattr(helper, "STOP_ASK_S", 0.3)
    monkeypatch.setattr(helper, "CANCEL_GRACE_S", 0.2)
    return helper


async def _settled(job, answer_of_run) -> tuple:
    answer = await answer_of_run
    await job._settling
    return answer


@pytest.mark.asyncio
async def test_a_stop_before_the_request_went_out_counts_nothing(rule, monkeypatch):
    p = _Platform(_stopped_by())
    _wire(monkeypatch, rule, p)
    job = await _open(rule)

    async def work():
        await asyncio.Event().wait()        # still reading its files: nothing was sent
    await _settled(job, job.run(work(), handed_on="handed", noun="video"))
    assert _counts(p) == 0 and p.finish()["made"] is False and p.finish()["settled"] == "none"


@pytest.mark.asyncio
async def test_a_provider_that_never_started_the_work_counts_nothing(rule, monkeypatch):
    p = _Platform(_stopped_by())
    _wire(monkeypatch, rule, p)
    job = await _open(rule)

    async def stop():
        return rule.NOT_STARTED

    async def work():
        job.sent(stop)
        await asyncio.Event().wait()
    await _settled(job, job.run(work(), handed_on="handed", noun="video"))
    assert _counts(p) == 0 and p.finish()["made"] is False and p.finish()["settled"] == "none"


@pytest.mark.asyncio
@pytest.mark.parametrize("why,outcome", [("stop", "stopped"), ("cancel", "cancelled")])
async def test_work_the_provider_still_made_is_saved_and_counted_once(rule, monkeypatch, why, outcome):
    """The provider was asked to stop and made the work all the same: it is
    saved, counted once at the provider's word, and the job never ends as
    done (no wake)."""
    p = _Platform(_stopped_by(why))
    _wire(monkeypatch, rule, p)
    job = await _open(rule)
    stopped = asyncio.Event()

    async def stop():
        stopped.set()
        return rule.RUNNING

    async def work():
        job.sent(stop)
        await stopped.wait()
        job.made()                          # the provider named the clip
        job.made(saved=SAVED)
        return f"Saved to: {SAVED}."
    await _settled(job, job.run(work(), handed_on="handed", noun="video"))
    assert _counts(p) == 1
    assert p.finish() == {"outcome": outcome, "answer": f"Saved to: {SAVED}.", "answered_in_call": False,
                          "made": True, "settled": "saved", "noun": "video", "saved_in": "generated-assets"}


@pytest.mark.asyncio
async def test_work_the_provider_stopped_is_counted_with_nothing_saved(rule, monkeypatch):
    p = _Platform(_stopped_by())
    _wire(monkeypatch, rule, p)
    job = await _open(rule)
    stopped = asyncio.Event()

    async def stop():
        stopped.set()
        return rule.RUNNING

    async def work():
        job.sent(stop)
        job.note("fal may still make this clip. Collect it with fetch_video and the id req-1.")
        await stopped.wait()
        raise RuntimeError("The clip failed on fal.ai.")
    await _settled(job, job.run(work(), handed_on="handed", noun="video"))
    assert _counts(p) == 1 and p.finish()["settled"] == "counted" and p.finish()["made"] is True


@pytest.mark.asyncio
async def test_the_look_ends_at_its_minute_and_still_counts(rule, monkeypatch):
    p = _Platform(_stopped_by())
    _wire(monkeypatch, rule, p)
    job = await _open(rule)

    async def stop():
        return rule.RUNNING

    async def work():
        job.sent(stop)
        await asyncio.Event().wait()        # the provider never names it
    started = time.monotonic()
    await _settled(job, job.run(work(), handed_on="handed", noun="video"))
    assert _counts(p) == 1 and p.finish()["settled"] == "counted"
    assert time.monotonic() - started < rule.LOOK_S + rule.CANCEL_GRACE_S + 2


@pytest.mark.asyncio
async def test_the_minute_bounds_the_providers_word_and_not_the_save(rule, monkeypatch):
    p = _Platform(_stopped_by())
    _wire(monkeypatch, rule, p)
    job = await _open(rule)

    async def stop():
        return rule.RUNNING

    async def work():
        job.sent(stop)
        job.made()                          # named inside the minute
        await _real_sleep(rule.LOOK_S + 0.3)    # its download outlasts the minute
        job.made(saved=SAVED)
        return f"Saved to: {SAVED}."
    await _settled(job, job.run(work(), handed_on="handed", noun="video"))
    assert p.finish()["settled"] == "saved"


@pytest.mark.asyncio
@pytest.mark.parametrize("answers,settled,counts", [
    ("saved", "saved", 1),      # it answered with the picture inside the minute
    ("refused", "none", 0),     # the provider refused it: an error answer counts nothing
])
async def test_a_request_held_open_gets_its_minute_and_its_own_end_decides(rule, monkeypatch, answers, settled,
                                                                           counts):
    from mcp.types import CallToolResult, TextContent
    p = _Platform(_stopped_by())
    _wire(monkeypatch, rule, p)
    job = await _open(rule)

    async def work():
        job.sent()                          # one request, held open: nothing to ask
        await _real_sleep(0.2)
        if answers == "refused":
            return CallToolResult(content=[TextContent(type="text", text="Error: the prompt was refused.")],
                                  isError=True)
        job.made()
        job.made(saved="/w/generated-assets/cat.png")
        return "Generated 1 image(s). Saved to: /w/generated-assets/cat.png"
    await _settled(job, job.run(work(), handed_on="handed", noun="picture"))
    assert p.finish()["settled"] == settled and _counts(p) == counts


@pytest.mark.asyncio
async def test_a_stop_while_the_request_is_on_its_way_waits_for_the_providers_word(rule, monkeypatch):
    """A submit on its way when the stop comes: it is not cut, and once it
    names its job the provider is asked. Never started counts nothing."""
    p = _Platform(_stopped_by())
    _wire(monkeypatch, rule, p)
    job = await _open(rule)
    asked: list[str] = []

    async def stop():
        asked.append("stop")
        return rule.NOT_STARTED

    async def work():
        job.sent()                          # the submit's POST is on its way
        await _real_sleep(0.15)
        job.sent(stop)                      # it named the job
        await asyncio.Event().wait()
    await _settled(job, job.run(work(), handed_on="handed", noun="video"))
    assert asked == ["stop"] and _counts(p) == 0 and p.finish()["settled"] == "none"


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["stop", "cancel"])
async def test_a_stop_before_the_hand_on_answers_the_call_at_once(rule, monkeypatch, why):
    """The call answers who stopped it while the provider is still looked
    at: the look never holds the call."""
    p = _Platform(_stopped_by(why, "Ana cancelled this job. Do not make it again."))
    _wire(monkeypatch, rule, p)
    job = await _open(rule)
    release = asyncio.Event()

    async def stop():
        return rule.RUNNING

    async def work():
        job.sent(stop)
        await release.wait()
        job.made(saved=SAVED)
        return f"Saved to: {SAVED}."
    answer = await job.run(work(), handed_on="handed", noun="video")
    assert answer.isError is True and "finish" not in p.steps()
    release.set()
    await job._settling
    assert p.finish()["settled"] == "saved" and p.finish()["outcome"] != "done"


@pytest.mark.asyncio
async def test_a_job_the_calls_own_cancel_stopped_still_settles(rule, monkeypatch):
    p = _Platform({"open": [_open_answer(5.0)], "finish": [{"ok": True}]})
    _wire(monkeypatch, rule, p)
    job = await _open(rule)

    async def stop():
        return rule.RUNNING

    async def work():
        job.sent(stop)
        await asyncio.Event().wait()
    call = asyncio.ensure_future(job.run(work(), handed_on="handed", noun="video"))
    await _real_sleep(0.05)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await job._settling
    assert _counts(p) == 1 and p.finish()["outcome"] == "stopped" and p.finish()["settled"] == "counted"


@pytest.mark.asyncio
@pytest.mark.parametrize("ended,counts,settled", [("failed", 0, "none"), ("saved", 1, "saved")])
async def test_a_work_that_ended_as_its_stop_came_decides_by_its_own_end(rule, monkeypatch, ended, counts,
                                                                          settled):
    """The stop meets a work that has just ended: its provider is never asked
    about a request that is over (fal answers that with its word for made).
    A clip that failed counts nothing, one that was saved counts once."""
    from mcp.types import CallToolResult, TextContent
    p = _Platform({"open": [_open_answer(0.3)], "finish": [{"ok": True}],
                   "hand-on": [{"go": False, "why": "stop", "say": "This job was stopped with the reply."}]})
    at_hand_on = asyncio.Event()
    answer = p.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/hand-on"):
            at_hand_on.set()                # the work ends while the stop is on its way back
        return answer(request)
    p.handler = handler
    _wire(monkeypatch, rule, p)
    job = await _open(rule)
    asked: list[str] = []

    async def stop():
        asked.append("stop")
        return rule.MADE

    async def work():
        job.sent(stop)
        await at_hand_on.wait()
        if ended == "failed":
            return CallToolResult(content=[TextContent(type="text", text="The clip failed on fal.ai.")],
                                  isError=True)
        job.made()
        job.made(saved=SAVED)
        return f"Saved to: {SAVED}."
    await _settled(job, job.run(work(), handed_on="handed", noun="video"))
    assert asked == [] and _counts(p) == counts and p.finish()["settled"] == settled


@pytest.mark.asyncio
@pytest.mark.parametrize("says", ["raises", "times out", "names no word"])
async def test_a_stop_the_provider_gives_no_word_on_counts_the_job_at_once(rule, monkeypatch, says):
    """No word on the stop can come: the job is counted at once, and the
    work's error after it takes nothing back."""
    p = _Platform(_stopped_by())
    _wire(monkeypatch, rule, p)
    job = await _open(rule)
    asked = asyncio.Event()

    async def stop():
        asked.set()
        if says == "raises":
            raise httpx.ConnectError("fal did not answer")
        if says == "times out":
            await _real_sleep(rule.STOP_ASK_S + 1)
        return "unknown"

    async def work():
        job.sent(stop)
        await asked.wait()
        await _real_sleep(rule.STOP_ASK_S + 0.1)
        raise RuntimeError("The clip failed on fal.ai.")
    await _settled(job, job.run(work(), handed_on="handed", noun="video"))
    assert _counts(p) == 1 and p.finish()["settled"] == "counted"


@pytest.mark.asyncio
async def test_the_programs_end_bounds_the_look_by_its_grace(rule, monkeypatch):
    monkeypatch.setattr(rule, "LOOK_S", 60.0)
    p = _Platform({"open": [_open_answer(0.05)], "hand-on": [{"go": True}], "finish": [{"ok": True}]})
    _wire(monkeypatch, rule, p)
    job = await _open(rule)

    async def stop():
        return rule.RUNNING

    async def work():
        job.sent(stop)
        await asyncio.Event().wait()
    assert await job.run(work(), handed_on="handed", noun="video") == "handed"
    started = time.monotonic()
    await rule.close_all()
    assert time.monotonic() - started < 2 * rule.CANCEL_GRACE_S + rule.STOP_ASK_S + 1
    assert _counts(p) == 1 and p.finish()["settled"] == "counted"


@pytest.mark.asyncio
async def test_a_work_that_asks_again_reads_that_a_stop_came(rule, monkeypatch):
    p = _Platform(_stopped_by())
    _wire(monkeypatch, rule, p)
    job = await _open(rule)
    seen: list[bool] = []

    async def work():
        job.sent()
        seen.append(job.stopping)
        await _real_sleep(0.15)             # the stop comes while the first picture is made
        seen.append(job.stopping)           # so no second picture is asked
        return "Generated 1 image(s)."
    await _settled(job, job.run(work(), handed_on="handed", noun="picture"))
    assert seen == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("answers,settled,files", [
    ("running", "saved", 1), ("made", "saved", 1), ("never_started", "none", 0), ("stopped", "counted", 0),
])
async def test_the_stand_in_provider_answers_a_stop_with_each_word(monkeypatch, tmp_path, answers, settled, files):
    """The stand-in for a paid provider: stopped at its first beat, it
    says each of the rule's words, through the tool's own server."""
    import sys

    from mcp import types

    from tests._paths import load_mcp_server
    stub = load_mcp_server(REPO_ROOT / "rig" / "fixtures" / "tool-job-stub")
    tj = sys.modules[stub.ToolJob.__module__]
    for name, value in (("PROXY_URL", "http://platform.test"), ("PROXY_API_KEY", "session-pass"),
                        ("OTO_AGENT_NAME", "studio"), ("STUB_SAVE_DIR", str(tmp_path))):
        monkeypatch.setenv(name, value)
    for name, value in (("MARGIN_S", 0.0), ("BEAT_EVERY_S", 0.05), ("OPEN_TRIES_S", 0.2), ("CANCEL_GRACE_S", 0.5),
                        ("LOOK_S", 5.0)):
        monkeypatch.setattr(tj, name, value)
    p = _Platform({"open": [_open_answer(60.0)],
                   "beat": [{"go": False, "why": "stop", "say": "This job was stopped with the reply."}, {"go": True}],
                   "finish": [{"ok": True}]})
    _wire(monkeypatch, tj, p)
    handler = stub.server.request_handlers[types.CallToolRequest]
    out = await handler(types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(
        name="make", arguments={"seconds": 1, "answers": answers})))
    assert out.root.isError is True
    await asyncio.wait_for(asyncio.gather(*tj._followers), 10)
    assert p.finish()["settled"] == settled and p.finish()["noun"] == "file"
    assert len(list((tmp_path / "generated-assets").glob("*.txt"))) == files
