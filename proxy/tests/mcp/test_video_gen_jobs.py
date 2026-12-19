"""The video tool's paid calls as jobs (video-gen-mcp's ``_as_job``): a call
that runs as a job keeps the job's deadline and hands its work on with the
platform's hand-on line; a call with no job keeps its own deadline, inside
its caller's wait; a fal job's record names its platform job."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from services.tool_jobs import jobs
from tests.mcp.test_video_gen_endings import MCP_DIR, load_mcp_server


@pytest.fixture()
def mod(monkeypatch, tmp_path):
    monkeypatch.setenv("VIDEO_SAVE_DIR", str(tmp_path))
    for key in ("PROXY_URL", "OTO_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    return load_mcp_server(MCP_DIR)


def _with_job(monkeypatch, mod, job_id: str):
    async def _open(cls=None, **kw):
        return mod.ToolJob(job_id, "key" if job_id else "", mod.DECLARED_SECONDS, title=kw.get("title", ""))
    monkeypatch.setattr(mod.ToolJob, "open", classmethod(lambda cls, **kw: _open(**kw)))


@pytest.mark.asyncio
async def test_a_call_that_runs_as_a_job_keeps_the_jobs_deadline(mod, monkeypatch):
    _with_job(monkeypatch, mod, "j1")
    monkeypatch.setattr(mod.ToolJob, "run", lambda self, work, handed_on, hand_on_after_s=None, on_end=None, noun="": work)

    async def handler(args):
        return mod._call_seconds()
    assert await mod._as_job("generate_video", {"model": mod.SEEDANCE}, handler) == mod.JOB_SECONDS


@pytest.mark.asyncio
async def test_with_no_job_the_vendor_deadline_is_the_calls_own(mod, monkeypatch):
    _with_job(monkeypatch, mod, "")

    async def handler(args):
        return mod._call_seconds()
    seconds = await mod._as_job("generate_video", {"model": mod.SEEDANCE}, handler)
    assert seconds == mod.CALL_SECONDS < mod.DECLARED_SECONDS < mod.JOB_SECONDS


@pytest.mark.asyncio
async def test_a_handed_on_call_answers_the_platforms_line_first(mod, monkeypatch):
    _with_job(monkeypatch, mod, "j1")

    async def _run(self, work, handed_on, hand_on_after_s=None, on_end=None, noun=""):
        work.close()
        return handed_on
    monkeypatch.setattr(mod.ToolJob, "run", _run)
    answer = await mod._as_job("generate_video", {"model": mod.SEEDANCE}, None)
    first, rest = answer[0].text.split("\n", 1)
    assert first == jobs.HANDED_ON
    assert rest == "The clip is being made at fal. It comes to this chat when it is ready, so do not ask for it again."


def test_a_fal_jobs_record_names_its_platform_job_and_its_note(mod, tmp_path):
    job = mod.ToolJob("j9", "key", mod.DECLARED_SECONDS)
    token = mod._call_job.set((job, mod.JOB_SECONDS))
    try:
        mod._keep_job()("req-1")
    finally:
        mod._call_job.reset(token)
    record = json.loads(open(mod._job_file("req-1")).read())
    assert record["job"] == "j9"
    assert job._note == "fal may still make this clip. Collect it with fetch_video and the id req-1."


@pytest.mark.asyncio
async def test_a_call_that_runs_as_a_job_hands_on_after_two_and_a_half_minutes(mod, monkeypatch):
    """The agent is free while a clip is made."""
    _with_job(monkeypatch, mod, "j1")
    seen: dict = {}

    async def _run(self, work, handed_on, hand_on_after_s=None, on_end=None, noun=""):
        work.close()
        seen["at"] = self.hand_on_at(hand_on_after_s)
        return handed_on
    monkeypatch.setattr(mod.ToolJob, "run", _run)
    await mod._as_job("generate_video", {"model": mod.SEEDANCE}, None)
    assert mod.HAND_ON_AFTER_SECONDS == 150.0 and seen["at"] == 150.0


@pytest.mark.asyncio
@pytest.mark.parametrize("record,collected", [({"job": "j9"}, ["j9"]), ({}, [])])
async def test_a_clip_its_job_never_counted_is_collected_and_a_2_0_record_as_before(mod, monkeypatch, record,
                                                                                    collected):
    """A record that names its job tells the platform the clip was fetched
    (it counts a job that ended uncounted, once); a record of 2.0 names none."""
    seen: list[tuple[str, str]] = []

    async def _collected(job_id, answer):
        seen.append((job_id, answer[0].text))
        return True

    async def _status(key, url):
        return mod._vg_fal.COMPLETED, ""

    async def _answer(key, url):
        return {}

    async def _save(data, path, request_id, deadline):
        return ""

    async def _player(path, label):
        return False
    monkeypatch.setattr(mod, "FAL_API_KEY", "fal-key")
    monkeypatch.setattr(mod, "_read_job", lambda request_id: dict(record))
    monkeypatch.setattr(mod._vg_fal, "status", _status)
    monkeypatch.setattr(mod._vg_fal, "answer", _answer)
    monkeypatch.setattr(mod, "_save_fal_clip", _save)
    monkeypatch.setattr(mod, "_push_video_player", _player)
    monkeypatch.setattr(mod, "collected", _collected)
    out = await mod._handle_fetch({"request_id": "req-0001"})
    assert out[0].text.startswith("Fetched the clip of job req-0001, with no new charge.\nSaved to: ")
    assert [job for job, _text in seen] == collected
    assert all(text == out[0].text for _job, text in seen)


# ---------------------------------------------------------------------------
# A stopped clip that fal billed, and a clip saved before its end was taken
# ---------------------------------------------------------------------------

@pytest.fixture()
def fal(monkeypatch, tmp_path):
    from tests.mcp import test_video_gen_endings as endings
    monkeypatch.setenv("VIDEO_SAVE_DIR", str(tmp_path))
    monkeypatch.setenv("FAL_API_KEY", "f-test")
    for key in ("PROXY_URL", "OTO_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    mod = load_mcp_server(MCP_DIR)
    monkeypatch.setattr(mod._vg_net, "POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(mod._vg_fal, "ANSWER_PAUSE_SECONDS", 0.0)
    return mod, endings


def _job_calls(monkeypatch, mod) -> dict:
    """The call runs inside a job "j1" whose run awaits the work; what the
    job is told is kept: each ``made`` (with its saved file), each ``sent``
    and the last ``stop`` it handed over."""
    seen: dict = {"made": 0, "saved": [], "sent": 0, "stop": None, "on_end": None, "noun": ""}
    _with_job(monkeypatch, mod, "j1")

    async def _run(self, work, handed_on, hand_on_after_s=None, on_end=None, noun=""):
        seen["on_end"], seen["noun"] = on_end, noun
        return await work

    def _made(self, saved=""):
        seen["made"] += 1
        if saved:
            seen["saved"].append(saved)

    def _sent(self, stop=None):
        seen["sent"] += 1
        seen["stop"] = stop or seen["stop"]
    monkeypatch.setattr(mod.ToolJob, "run", _run)
    monkeypatch.setattr(mod.ToolJob, "made", _made)
    monkeypatch.setattr(mod.ToolJob, "sent", _sent)
    return seen


@pytest.mark.parametrize("cancel_status,failed,word", [
    (200, False, "not_started"), (202, False, "running"), (400, False, "made"), (500, False, ""),
    (400, True, "not_started"),     # fal's 400 for a request that failed: its state says so
])
def test_fals_answer_to_a_stop_is_its_word_on_the_clip(fal, monkeypatch, cancel_status, failed, word):
    """The call says its submit went out, then, once fal named the job, how
    to ask fal to stop it: fal's answer is the word the job's rule reads. A
    400 covers a made clip and a failed one, so the state is read once."""
    mod, e = fal
    seen = _job_calls(monkeypatch, mod)
    wire = e._Wire(monkeypatch, mod, status=[e._says(status="IN_PROGRESS")], cancel=[e._says(cancel_status)])

    async def main():
        wire.polled = asyncio.Event()
        task = asyncio.create_task(mod.call_tool("generate_video", dict(e.SHOT)))
        await wire.polled.wait()
        if failed:
            wire.answers["status"] = [e._says(status="COMPLETED", error="The clip failed on fal.ai.")]
        said = await seen["stop"]()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return said
    assert asyncio.run(main()) == word
    assert seen["sent"] == 2 and seen["noun"] == "video"
    assert wire.asked("cancel") == 1           # the cut that follows asks fal nothing more
    helper = sys.modules[mod.ToolJob.__module__]
    assert (mod._vg_fal.NOT_STARTED, mod._vg_fal.MADE, mod._vg_fal.RUNNING) == (
        helper.NOT_STARTED, helper.MADE, helper.RUNNING)


def test_a_stop_before_fal_was_asked_makes_nothing(fal, monkeypatch):
    import threading
    mod, e = fal
    seen = _job_calls(monkeypatch, mod)
    wire = e._Wire(monkeypatch, mod)
    # The Stop lands while the call looks at its records, its last step
    # before the submit.
    reached, release = threading.Event(), threading.Event()

    def _open_jobs():
        reached.set()
        release.wait(30)
        return []
    monkeypatch.setattr(mod, "_open_jobs", _open_jobs)

    async def main():
        task = asyncio.create_task(mod.call_tool("generate_video", dict(e.SHOT)))
        await asyncio.to_thread(reached.wait, 30)
        task.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
    asyncio.run(main())
    assert wire.asked("submit") == 0 and seen["made"] == 0


def test_a_clip_saved_by_its_job_keeps_its_record_until_the_jobs_end_was_taken(fal, monkeypatch):
    mod, e = fal
    seen = _job_calls(monkeypatch, mod)
    e._Wire(monkeypatch, mod)
    out = asyncio.run(mod.call_tool("generate_video", dict(e.SHOT)))
    assert "Saved to:" in out[0].text
    assert e._records(mod) == [f"{e.ID}.json"]
    record = json.loads((Path(mod.VIDEO_SAVE_DIR) / ".video-jobs" / f"{e.ID}.json").read_text())
    assert record["job"] == "j1" and record["saved"].endswith(".mp4")
    seen["on_end"](True)
    assert e._records(mod) == []


def test_a_fetch_of_a_clip_its_job_saved_makes_no_second_copy(fal, monkeypatch):
    mod, e = fal
    saved = Path(mod.VIDEO_SAVE_DIR) / "generated-assets" / "video_kept.mp4"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"MP4")
    folder = Path(mod.VIDEO_SAVE_DIR) / ".video-jobs"
    folder.mkdir()
    (folder / f"{e.ID}.json").write_text(json.dumps({"job": "j9", "saved": str(saved)}))
    told: list[str] = []

    async def _collected(job_id, answer):
        told.append(job_id)
        return True
    monkeypatch.setattr(mod, "collected", _collected)
    wire = e._Wire(monkeypatch, mod)
    out = asyncio.run(mod._handle_fetch({"request_id": e.ID}))
    assert out[0].text == f"Fetched the clip of job {e.ID}, with no new charge.\nSaved to: {saved}."
    assert wire.seen == [] and e._clips(mod) == ["video_kept.mp4"] and told == ["j9"]
    assert e._records(mod) == []



# ---------------------------------------------------------------------------
# A record goes at its job's end only when its clip was saved and that end was
# the job's own, or when fal made nothing
# ---------------------------------------------------------------------------

def _stopped_while_fal_makes_it(mod, e, wire, seen) -> None:
    """As the job's rule stops it: fal is asked, then the work is cut."""
    async def main():
        wire.polled = asyncio.Event()
        task = asyncio.create_task(mod.call_tool("generate_video", dict(e.SHOT)))
        await wire.polled.wait()
        await seen["stop"]()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(main())


@pytest.mark.parametrize("cancel_status,kept", [(202, True), (200, False)])
def test_a_clip_stopped_while_fal_makes_it_keeps_its_record_unless_fal_made_nothing(fal, monkeypatch,
                                                                                  cancel_status, kept):
    """fal's 202 is its ordinary answer to a cancel: the clip may still be
    made, and it is counted, so a fetch must still find it. A cancel fal
    took before it made anything (200) leaves nothing to find."""
    mod, e = fal
    seen = _job_calls(monkeypatch, mod)
    wire = e._Wire(monkeypatch, mod, status=[e._says(status="IN_PROGRESS")], cancel=[e._says(cancel_status)])
    _stopped_while_fal_makes_it(mod, e, wire, seen)
    seen["on_end"](True)
    assert e._records(mod) == ([f"{e.ID}.json"] if kept else [])
    listed = asyncio.run(mod._handle_fetch({}))[0].text
    assert (e.ID in listed) is kept


def test_a_draft_that_could_not_be_downloaded_keeps_its_details_after_its_end(fal, monkeypatch):
    mod, e = fal
    seen = _job_calls(monkeypatch, mod)
    e._Wire(monkeypatch, mod, answer=[e._says(video={"url": e.CLIP}, draft_id="d-7")], clip=[e._says(500)])
    args = {**e.SHOT, "draft": True, "save_path": "s.mp4"}
    out = asyncio.run(mod.call_tool("generate_video", args))
    assert out[0].text.startswith("Not saved, and counted")
    seen["on_end"](True)
    told: list[str] = []

    async def _collected(job_id, answer):
        told.append(job_id)
        return False

    async def _player(path, label):
        return False
    monkeypatch.setattr(mod, "collected", _collected)
    monkeypatch.setattr(mod, "_push_video_player", _player)
    e._Wire(monkeypatch, mod, answer=[e._says(video={"url": e.CLIP}, draft_id="d-7")])
    fetched = asyncio.run(mod._handle_fetch({"request_id": e.ID, "save_path": "s.mp4"}))[0].text
    assert "Draft id d-7: finish it with finish_video by" in fetched and "were not kept" not in fetched
    assert told == ["j1"] and e._records(mod) == []


def test_a_stop_during_the_download_of_a_made_clip_counts_it_and_keeps_its_record(fal, monkeypatch):
    """fal made and billed the clip before the Stop: its job counts it, and
    a fetch can still save it."""
    mod, e = fal
    seen = _job_calls(monkeypatch, mod)
    e._Wire(monkeypatch, mod)
    gate: dict = {}

    async def _download(url, path, *, deadline, key_for=None):
        gate["started"].set()
        await asyncio.Event().wait()
    monkeypatch.setattr(mod._vg_net, "download_to", _download)

    async def main():
        gate["started"] = asyncio.Event()
        task = asyncio.create_task(mod.call_tool("generate_video", dict(e.SHOT)))
        await gate["started"].wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(main())
    assert seen["made"] == 1
    seen["on_end"](True)
    assert e._records(mod) == [f"{e.ID}.json"] and e._clips(mod) == []


def test_a_fetch_after_a_late_end_makes_no_second_copy(fal, monkeypatch):
    """The platform had ended the job (its computer was away). The program
    saved the clip, and its end arrived late: the record stays, and the
    agent's fetch answers the saved file."""
    mod, e = fal
    seen = _job_calls(monkeypatch, mod)
    wire = e._Wire(monkeypatch, mod)
    out = asyncio.run(mod.call_tool("generate_video", dict(e.SHOT)))
    saved = out[0].text.split("Saved to: ", 1)[1].split(".mp4", 1)[0] + ".mp4"
    seen["on_end"](False)
    assert e._records(mod) == [f"{e.ID}.json"]
    asked = len(wire.seen)
    told: list[str] = []

    async def _collected(job_id, answer):
        told.append(job_id)
        return False
    monkeypatch.setattr(mod, "collected", _collected)
    fetched = asyncio.run(mod._handle_fetch({"request_id": e.ID}))[0].text
    assert fetched == f"Fetched the clip of job {e.ID}, with no new charge.\nSaved to: {saved}."
    assert len(wire.seen) == asked and len(e._clips(mod)) == 1 and told == ["j1"] and e._records(mod) == []


def test_a_draft_made_as_a_job_names_itself_for_its_finish(fal, monkeypatch):
    mod, e = fal
    _job_calls(monkeypatch, mod)
    named: list = []
    monkeypatch.setattr(mod.ToolJob, "keep", lambda self, ref, until: named.append((ref, until)))
    e._Wire(monkeypatch, mod, answer=[e._says(video={"url": e.CLIP}, draft_id="d-7")])
    out = asyncio.run(mod.call_tool("generate_video", {**e.SHOT, "draft": True, "save_path": "s.mp4"}))
    assert "Draft id d-7" in out[0].text
    assert named == [("d-7", mod._finish_day())]


# ---------------------------------------------------------------------------
# The central rule end to end: the shared helper, a stand-in platform, a
# stand-in provider. No paid call.
# ---------------------------------------------------------------------------

class _Platform:
    """The platform's side of one job: a Stop at its first beat."""

    def __init__(self):
        self.posts: list[tuple[str, dict]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        step = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content or b"{}")
        self.posts.append((step, body))
        if step == "tool-jobs":
            return httpx.Response(200, json={"job": "j1", "key": "k1", "wait_s": 120.0})
        beats = [b for s, b in self.posts if s == "beat" and not b.get("made")]
        if step == "beat" and len(beats) == 1:
            return httpx.Response(200, json={"go": False, "why": "stop", "say": "This job was stopped with the reply."})
        return httpx.Response(200, json={"go": True, "ok": True})

    def finish(self) -> dict:
        return [b for s, b in self.posts if s == "finish"][-1]

    def counts(self) -> int:
        return sum(1 for s, b in self.posts if s == "beat" and b.get("made"))


def _end_to_end(monkeypatch, mod, provider) -> _Platform:
    """The helper's own run and posts; the platform at platform.test, every
    other address the stand-in provider's."""
    from tests.mcp import test_video_gen_endings as endings
    helper = sys.modules[mod.ToolJob.__module__]
    for name, value in (("PROXY_URL", "http://platform.test"), ("PROXY_API_KEY", "pass"),
                        ("OTO_AGENT_NAME", "studio")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(helper, "BEAT_EVERY_S", 0.05)
    monkeypatch.setattr(helper, "LOOK_S", 2.0)
    monkeypatch.setattr(helper, "CANCEL_GRACE_S", 0.5)
    platform = _Platform()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "platform.test":
            return platform.answer(request)
        return await provider(request)
    endings._answers_through(monkeypatch, mod, handler)
    return platform


def test_a_clip_fal_still_made_after_a_stop_is_saved_and_counted_once(fal, monkeypatch):
    mod, e = fal
    wire = e._Wire(monkeypatch, mod, cancel=[e._says(202)])

    async def provider(request):
        if wire.what(request) == "status":     # fal finishes the clip after the Stop asked it to stop
            return e._says(status="COMPLETED" if wire.asked("cancel") else "IN_PROGRESS")
        return wire(request)
    platform = _end_to_end(monkeypatch, mod, provider)

    async def main():
        answer = await mod.call_tool("generate_video", dict(e.SHOT))
        helper = sys.modules[mod.ToolJob.__module__]
        await asyncio.wait_for(asyncio.gather(*helper._followers), 10)
        return answer
    answer = asyncio.run(main())
    assert answer.isError is True               # the call said who stopped it, at once
    assert platform.counts() == 1 and wire.asked("cancel") == 1
    end = platform.finish()
    assert end["settled"] == "saved" and end["noun"] == "video" and end["saved_in"] == "generated-assets"
    assert end["outcome"] == "stopped" and end["answered_in_call"] is False
    assert len(e._clips(mod)) == 1


def test_a_clip_google_still_answers_after_a_stop_is_saved(fal, monkeypatch):
    """Google's one request, held open: it is not cut, and the clip it
    answers inside the minute is saved and counted."""
    mod, e = fal
    monkeypatch.setattr(mod, "GOOGLE_AI_API_KEY", "g-test")
    wire = e._Wire(monkeypatch, mod)

    async def provider(request):
        if wire.what(request) == "interaction":
            await asyncio.sleep(0.4)            # the Stop comes while Google makes it
        return wire(request)
    platform = _end_to_end(monkeypatch, mod, provider)

    async def main():
        answer = await mod.call_tool("generate_video", dict(e.OMNI))
        helper = sys.modules[mod.ToolJob.__module__]
        await asyncio.wait_for(asyncio.gather(*helper._followers), 10)
        return answer
    answer = asyncio.run(main())
    assert answer.isError is True and platform.counts() == 1
    assert platform.finish()["settled"] == "saved" and len(e._clips(mod)) == 1


def test_a_clip_google_named_inside_the_minute_finishes_its_save_past_it(fal, monkeypatch):
    """The minute bounds the wait for Google's word, not the download: a clip
    named inside it is saved though its download outlasts it."""
    mod, e = fal
    monkeypatch.setattr(mod, "GOOGLE_AI_API_KEY", "g-test")
    wire = e._Wire(monkeypatch, mod)

    async def provider(request):
        what = wire.what(request)
        if what == "interaction":
            await asyncio.sleep(0.3)            # the Stop comes while Google makes it
        elif what == "clip":
            await asyncio.sleep(1.0)            # the download outlasts the minute
        return wire(request)
    platform = _end_to_end(monkeypatch, mod, provider)
    monkeypatch.setattr(sys.modules[mod.ToolJob.__module__], "LOOK_S", 0.6)

    async def main():
        await mod.call_tool("generate_video", dict(e.OMNI))
        helper = sys.modules[mod.ToolJob.__module__]
        await asyncio.wait_for(asyncio.gather(*helper._followers), 10)
    asyncio.run(main())
    assert platform.finish()["settled"] == "saved" and len(e._clips(mod)) == 1


def test_the_list_names_a_clip_saved_after_its_job_ended_apart(fal, monkeypatch):
    mod, e = fal
    folder = Path(mod.VIDEO_SAVE_DIR) / ".video-jobs"
    folder.mkdir()
    (folder / "req-0001.json").write_text(json.dumps({"job": "j1"}))
    (folder / "req-0002.json").write_text(json.dumps({"job": "j2", "saved": "/w/generated-assets/video_2.mp4"}))
    text = asyncio.run(mod._handle_fetch({}))[0].text
    never, saved = text.split(" Clips saved here after their job ended: ")
    assert never.startswith("Jobs whose clip was never saved here: req-0001, submitted ") and "req-0002" not in never
    assert saved.startswith("req-0002 at /w/generated-assets/video_2.mp4. A fetch with the request_id")
