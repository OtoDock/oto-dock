"""How a video call ends, and what the platform counts for it.

The rule: a call that leaves something the vendor bills, or may bill, is a
plain answer, so its own row counts it; a call the vendor does not bill is an
error result, and nothing is counted. Each test is one ending, on a mocked
wire (``httpx.MockTransport``), through the tool's real modules, its real
manifest and the platform's own charge step (``media_charge``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from pathlib import Path

import anyio
import httpx
import pytest

from tests._paths import CUSTOM_MCPS, load_mcp_server
from tests.mcp.media_charge import charge, text_of

MCP_DIR = CUSTOM_MCPS / "video-gen-mcp"
MCP = "video-gen-mcp"
ID = "req-0001"
BASE = f"https://queue.fal.run/bytedance/seedance-2.5/requests/{ID}"
CLIP = "https://cdn.fal.test/out.mp4"
# 10 seconds at 1080p with no reference clip: $1.164 a second at fal.
SHOT = {"prompt": "a chase", "model": "seedance-2.5", "duration_seconds": 10, "resolution": "1080p"}
PRICE = 11.64
OMNI = {"prompt": "a pond", "duration_seconds": 8}
OMNI_PRICE = 0.56


@pytest.fixture()
def mod(monkeypatch, tmp_path):
    monkeypatch.setenv("VIDEO_SAVE_DIR", str(tmp_path))
    monkeypatch.setenv("FAL_API_KEY", "f-test")
    monkeypatch.setenv("GOOGLE_AI_API_KEY", "g-test")
    for key in ("PROXY_URL", "OTO_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    mod = load_mcp_server(MCP_DIR)
    monkeypatch.setattr(mod._vg_net, "POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(mod._vg_fal, "ANSWER_PAUSE_SECONDS", 0.0)
    return mod


def _short(monkeypatch, mod, seconds: float = 0.3) -> None:
    """A call whose wait ends soon, its download's share and all."""
    monkeypatch.setattr(mod, "CALL_SECONDS", seconds)
    monkeypatch.setattr(mod, "DOWNLOAD_SECONDS", seconds / 4)
    monkeypatch.setattr(mod, "LEAST_WAIT_SECONDS", 0.0)


def _next(answers: list):
    """The next answer of a list, its last one for ever; an exception is raised."""
    got = answers.pop(0) if len(answers) > 1 else answers[0]
    if isinstance(got, Exception):
        raise got
    return got


_CLIENT = httpx.AsyncClient


def _says(code: int = 200, /, **body) -> httpx.Response:
    return httpx.Response(code, json=body)


def _answers_through(monkeypatch, mod, handler) -> None:
    """Every client the tool opens is answered by ``handler``."""
    monkeypatch.setattr(mod._vg_fal.httpx, "AsyncClient",
                        lambda *a, **kw: _CLIENT(*a, transport=httpx.MockTransport(handler), **kw))


class _Wire:
    """fal's queue and its CDN, and Google: what each is asked, in order."""

    def __init__(self, monkeypatch, mod, **answers):
        self.seen: list[httpx.Request] = []
        self.polled: asyncio.Event | None = None
        self.answers = {
            "submit": [_says(request_id=ID)],
            "status": [_says(status="COMPLETED")],
            "answer": [_says(video={"url": CLIP})],
            "cancel": [_says(202, status="CANCELLATION_REQUESTED")],
            "clip": [httpx.Response(200, content=b"MP4")],
            "interaction": [_says(steps=[{"content": [{
                "mime_type": "video/mp4", "uri": "https://generativelanguage.googleapis.com/v1beta/files/abc"}]}])],
            "file": [_says(state="ACTIVE")],
            **{name: list(given) for name, given in answers.items()},
        }
        _answers_through(monkeypatch, mod, self)

    def what(self, request: httpx.Request) -> str:
        url = str(request.url).split("?")[0]
        if request.url.host == "generativelanguage.googleapis.com":
            return ("interaction" if url.endswith("/interactions")
                    else "clip" if url.endswith(":download") else "file")
        if url == CLIP:
            return "clip"
        if request.method == "POST":
            return "submit"
        return {f"{BASE}/status": "status", BASE: "answer", f"{BASE}/cancel": "cancel"}[url]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if self.polled is not None and self.what(request) == "status":
            self.polled.set()
        got = _next(self.answers[self.what(request)])
        return httpx.Response(got.status_code, headers=got.headers, content=got.content)

    def asked(self, what: str) -> int:
        return sum(self.what(r) == what for r in self.seen)


def _call(monkeypatch, mod, args: dict, tool: str = "generate_video") -> tuple[str, bool, float]:
    """The answer's text, whether it is a failed call, and the dollars counted."""
    result = asyncio.run(mod.call_tool(tool, dict(args)))
    failed, dollars = charge(monkeypatch, MCP, tool, args, result)
    assert failed is bool(getattr(result, "isError", False)), "the flag and the words say the same"
    return text_of(result), failed, dollars


def _not_counted(monkeypatch, mod, args=SHOT, *words: str) -> str:
    text, failed, dollars = _call(monkeypatch, mod, args)
    assert failed and dollars == 0, text
    for word in words:
        assert word in text, text
    return text


def _counted(monkeypatch, mod, args=SHOT, *words: str, price: float = PRICE) -> str:
    text, failed, dollars = _call(monkeypatch, mod, args)
    assert not failed and dollars == pytest.approx(price), text
    assert text.startswith("Not saved, and counted: the provider made this clip or may still make it.\n")
    for word in words:
        assert word in text, text
    return text


def _fetchable(text: str) -> None:
    assert f"Its request id is {ID}. Fetch the clip with fetch_video and that id, free" in text
    assert "Do not make the clip again before a fetch says there is none." in text


def _records(mod) -> list[str]:
    folder = Path(mod.VIDEO_SAVE_DIR) / ".video-jobs"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _clips(mod) -> list[str]:
    return sorted(p.name for p in Path(mod.VIDEO_SAVE_DIR).rglob("*.mp4"))


# ───────────────────────────── nothing the vendor bills ──────────────────────


class TestNothingIsBilled:
    def test_a_refused_argument(self, mod, monkeypatch):
        wire = _Wire(monkeypatch, mod)
        _not_counted(monkeypatch, mod, {**SHOT, "duration_seconds": 31}, "between 4 and 30")
        assert not wire.seen

    @pytest.mark.parametrize("answer, words", [
        (_says(422, detail="bad prompt"), "fal.ai API error 422"),
        (_says(503, detail="try later"), "fal.ai API error 503"),
        (httpx.ConnectTimeout(""), "ConnectTimeout"),
    ])
    def test_a_submit_fal_did_not_take(self, mod, monkeypatch, answer, words):
        _Wire(monkeypatch, mod, submit=[answer])
        _not_counted(monkeypatch, mod, SHOT, words)
        assert not _records(mod)

    @pytest.mark.parametrize("status, words", [
        (_says(status="FAILED"), "Seedance 2.5 failed on fal.ai"),
        # fal's own page: a failed job is COMPLETED with an error beside it.
        (_says(status="COMPLETED", error="content policy"), "failed on fal.ai: content policy"),
    ])
    def test_a_job_fal_reports_failed(self, mod, monkeypatch, status, words):
        wire = _Wire(monkeypatch, mod, status=[_says(status="IN_PROGRESS"), status])
        _not_counted(monkeypatch, mod, SHOT, words, f"Its request id is {ID}.")
        assert not wire.asked("cancel") and not _records(mod)

    def test_an_answer_that_is_fals_refusal(self, mod, monkeypatch):
        _Wire(monkeypatch, mod, answer=[_says(422, detail="no faces")])
        _not_counted(monkeypatch, mod, SHOT, "failed on fal.ai", "no faces", ID)
        assert not _records(mod)

    def test_a_job_cancelled_before_it_started(self, mod, monkeypatch):
        _short(monkeypatch, mod)
        wire = _Wire(monkeypatch, mod, status=[_says(status="IN_QUEUE")], cancel=[_says(200, status="OK")])
        text = _not_counted(monkeypatch, mod, SHOT, "did not finish in time", "nothing was made or billed", ID)
        assert "fetch_video" not in text
        assert wire.asked("cancel") == 1 and not _records(mod)

    def test_a_failure_seen_at_the_last_look_is_a_failure(self, mod, monkeypatch):
        wire = _Wire(monkeypatch, mod, status=[_says(status="COMPLETED", error="out of memory")])

        async def out_of_time(check, desc, deadline, *, keep=0.0):
            raise mod._vg_net.OutOfTime(desc)

        monkeypatch.setattr(mod._vg_net, "poll_until", out_of_time)
        _not_counted(monkeypatch, mod, SHOT, "failed on fal.ai: out of memory")
        assert not wire.asked("cancel")


# ───────────────────────────── what the vendor bills or may bill ─────────────


class TestCounted:
    def test_a_saved_clip(self, mod, monkeypatch):
        _Wire(monkeypatch, mod, status=[_says(status="IN_PROGRESS"), _says(status="COMPLETED")])
        text, failed, dollars = _call(monkeypatch, mod, SHOT)
        assert not failed and dollars == pytest.approx(PRICE) and "Saved to: " in text
        assert len(_clips(mod)) == 1 and not _records(mod)

    @pytest.mark.parametrize("args", [
        {"save_path": "error.mp4"}, {"save_path": "Errors/terror.mp4"},
        {"reference_images": ["error.png"]}, {"reference_images": ["a.png", "Error and error.png"]},
        {"image_path": "error.png"}])
    def test_a_files_own_name_never_reads_as_a_failure(self, mod, monkeypatch, args):
        """Claude Code's hook reads "error" in a first line as a failed call,
        and a failed call is never counted: a name an agent chose, or words of
        a vendor's, stand on the next line."""
        async def probe(path):
            return mod._vg_media.Probe(kind="picture", mime="image/png", width=64, height=64)

        async def upload(key, path, mime, size):
            return "https://cdn.fal.test/1"

        monkeypatch.setattr(mod._vg_media, "probe", probe)
        monkeypatch.setattr(mod._vg_fal, "upload", upload)
        root = Path(mod.VIDEO_SAVE_DIR)
        for name in ("error.png", "a.png", "Error and error.png"):
            (root / name).write_bytes(b"x")
        for key in ("reference_images", "image_path"):
            if key in args:
                value = args[key]
                args = {**args, key: str(root / value) if isinstance(value, str) else [str(root / v) for v in value]}
        _Wire(monkeypatch, mod)
        text, failed, dollars = _call(monkeypatch, mod, {**SHOT, **args})
        assert not failed and dollars == pytest.approx(PRICE), text
        assert "error" not in text.splitlines()[0].lower()

    @pytest.mark.parametrize("cancel, words", [
        (_says(202), "and was asked to stop. It may still finish the clip and bill it, so it is counted. If fal "
                     "stops it, the count is one clip high."),
        (_says(400), "had already finished, so fal billed it"),
        (_says(404), "fal did not confirm the cancel: the job may still finish and be billed"),
        (_says(500), "fal did not confirm the cancel"),
        (httpx.ConnectError("no route"), "Its cancel did not reach fal"),
    ])
    def test_the_deadline_and_every_answer_to_the_cancel_but_a_stop(self, mod, monkeypatch, cancel, words):
        _short(monkeypatch, mod)
        wire = _Wire(monkeypatch, mod, status=[_says(status="IN_PROGRESS")], cancel=[cancel])
        _fetchable(_counted(monkeypatch, mod, SHOT, "did not finish in time", words))
        assert wire.asked("cancel") == 1 and _records(mod) == [f"{ID}.json"]

    @pytest.mark.parametrize("lost", [httpx.ReadTimeout(""), httpx.ReadError(""), httpx.RemoteProtocolError("gone"),
                                      httpx.Response(200, content=b"not json"), _says(status="IN_QUEUE")])
    def test_a_submit_whose_answer_was_lost(self, mod, monkeypatch, lost):
        wire = _Wire(monkeypatch, mod, submit=[lost])
        text = _counted(monkeypatch, mod, SHOT, "fal's answer did not arrive", "Check the requests of the fal.ai account")
        assert "fetch_video" not in text and len(wire.seen) == 1

    def test_every_read_failing_until_the_deadline(self, mod, monkeypatch):
        _short(monkeypatch, mod)
        wire = _Wire(monkeypatch, mod, status=[_says(502)])
        _fetchable(_counted(monkeypatch, mod, SHOT, "did not finish in time"))
        assert wire.asked("status") > 2 and wire.asked("cancel") == 1

    def test_a_job_fal_no_longer_knows(self, mod, monkeypatch):
        monkeypatch.setattr(mod._vg_fal, "YOUNG_SECONDS", -1.0)
        wire = _Wire(monkeypatch, mod, status=[_says(404)], cancel=[_says(404)])
        _fetchable(_counted(monkeypatch, mod, SHOT, "fal no longer knows the job"))
        assert wire.asked("status") == mod._vg_fal.UNKNOWN_READS and wire.asked("cancel") == 1

    @pytest.mark.parametrize("code", [400, 401, 404, 503])
    def test_an_answer_that_cannot_be_read(self, mod, monkeypatch, code):
        wire = _Wire(monkeypatch, mod, answer=[_says(code)])
        _fetchable(_counted(monkeypatch, mod, SHOT, "fal made and billed the clip", f"fal answered {code}"))
        assert wire.asked("answer") == mod._vg_fal.ANSWER_READS and not wire.asked("cancel")
        assert _records(mod) == [f"{ID}.json"]

    @pytest.mark.parametrize("clip, words", [
        (_says(403), "status 403"),
        (httpx.ReadError("dropped"), "dropped"),
        (httpx.Response(200, content=b""), "empty video file"),
        (httpx.Response(302, headers={"location": "https://cdn.other.test/x"}), "status 302"),
    ])
    def test_a_download_that_failed(self, mod, monkeypatch, clip, words):
        _Wire(monkeypatch, mod, clip=[clip])
        text = _counted(monkeypatch, mod, SHOT, "fal made and billed the clip", words)
        _fetchable(text)
        assert CLIP not in text, "the clip's public address is not the chat's"
        assert not _clips(mod) and _records(mod) == [f"{ID}.json"]

    def test_a_download_over_the_bound(self, mod, monkeypatch):
        monkeypatch.setattr(mod._vg_net, "MAX_DOWNLOAD_BYTES", 2)
        _Wire(monkeypatch, mod)
        _fetchable(_counted(monkeypatch, mod, SHOT, "the clip is larger than"))
        assert not _clips(mod) and not list(Path(mod.VIDEO_SAVE_DIR).rglob("*.part"))

    @pytest.mark.parametrize("url", ["http://cdn.fal.test/out.mp4", "ftp://cdn.fal.test/out.mp4", "file:///etc/hosts"])
    def test_a_clips_address_without_encryption(self, mod, monkeypatch, url):
        wire = _Wire(monkeypatch, mod, answer=[_says(video={"url": url})])
        _fetchable(_counted(monkeypatch, mod, SHOT, "an address without encryption"))
        assert not wire.asked("clip")

    @pytest.mark.parametrize("answer", [_says(draft_id="d"), _says(video=None), _says(video={"url": None})])
    def test_an_answer_that_names_no_clip(self, mod, monkeypatch, answer):
        _Wire(monkeypatch, mod, answer=[answer])
        _counted(monkeypatch, mod, SHOT, "its answer names no video")

    def test_a_draft_that_was_not_saved_gives_its_name_back(self, mod, monkeypatch):
        _Wire(monkeypatch, mod, answer=[_says(video={"url": CLIP}, draft_id="d-7")], clip=[_says(500)])
        args = {**SHOT, "draft": True, "save_path": "s.mp4"}
        _counted(monkeypatch, mod, args, "Its draft id is d-7.", price=2.205)
        folder = Path(mod.VIDEO_SAVE_DIR) / "generated-assets"
        assert not (folder / "s.draft.json").exists()
        record = json.loads((Path(mod.VIDEO_SAVE_DIR) / ".video-jobs" / f"{ID}.json").read_text())
        assert record.pop("submitted_at") and record == {"draft": True, "duration_seconds": 10, "reference_seconds": 0}


# ───────────────────────────── a wait that goes on ───────────────────────────


class TestTheWaitGoesOn:
    """One bad read among hundreds never ends a paid job."""

    @pytest.mark.parametrize("bad", [
        _says(502), _says(429), httpx.ReadTimeout(""), httpx.ConnectError("x"), httpx.Response(200, content=b"<html>"),
        httpx.Response(200, json=["no state"]), _says(404), _says(422), _says(401),
    ])
    def test_one_bad_read(self, mod, monkeypatch, bad):
        wire = _Wire(monkeypatch, mod, status=[_says(status="IN_PROGRESS"), bad, _says(status="COMPLETED")])
        text, failed, _dollars = _call(monkeypatch, mod, SHOT)
        assert not failed and "Saved to: " in text
        assert wire.asked("status") == 3 and not wire.asked("cancel")

    def test_one_unknown_after_the_first_minute(self, mod, monkeypatch):
        monkeypatch.setattr(mod._vg_fal, "YOUNG_SECONDS", -1.0)
        unknown = [_says(404), _says(404), _says(status="IN_PROGRESS")]
        _Wire(monkeypatch, mod, status=[*unknown, *unknown, _says(status="COMPLETED")])
        text, failed, _dollars = _call(monkeypatch, mod, SHOT)
        assert not failed and "Saved to: " in text

    def test_unknowns_in_the_first_minute(self, mod, monkeypatch):
        _Wire(monkeypatch, mod, status=[_says(404), _says(422), _says(410), _says(404), _says(status="COMPLETED")])
        text, failed, _dollars = _call(monkeypatch, mod, SHOT)
        assert not failed and "Saved to: " in text

    def test_an_answer_read_a_second_time(self, mod, monkeypatch):
        _Wire(monkeypatch, mod, answer=[_says(503), _says(video={"url": CLIP})])
        text, failed, _dollars = _call(monkeypatch, mod, SHOT)
        assert not failed and "Saved to: " in text

    def test_a_job_that_finished_at_the_deadline_is_collected(self, mod, monkeypatch):
        async def out_of_time(check, desc, deadline, *, keep=0.0):
            raise mod._vg_net.OutOfTime(desc)

        monkeypatch.setattr(mod._vg_net, "poll_until", out_of_time)
        wire = _Wire(monkeypatch, mod)
        text, failed, _dollars = _call(monkeypatch, mod, SHOT)
        assert not failed and "Saved to: " in text and not wire.asked("cancel")

    def test_a_record_that_cannot_be_written(self, mod, monkeypatch):
        (Path(mod.VIDEO_SAVE_DIR) / ".video-jobs").write_text("a file stands where the folder goes")
        _Wire(monkeypatch, mod)
        text, failed, dollars = _call(monkeypatch, mod, SHOT)
        assert not failed and dollars == pytest.approx(PRICE) and "Saved to: " in text

    def test_a_link_where_the_records_go_is_never_followed(self, mod, monkeypatch, tmp_path):
        other = tmp_path / "other"
        other.mkdir()
        old = other / "notes-of-mine.json"
        old.write_text("{}")
        os.utime(old, (time.time() - 30 * 86400,) * 2)
        os.symlink(other, Path(mod.VIDEO_SAVE_DIR) / ".video-jobs")
        _short(monkeypatch, mod)
        _Wire(monkeypatch, mod, status=[_says(status="IN_PROGRESS")])
        _counted(monkeypatch, mod, SHOT)
        assert [p.name for p in other.iterdir()] == ["notes-of-mine.json"]


# ───────────────────────────── the deadline ──────────────────────────────────


class TestTheDeadlineBoundsEverything:
    def _upload(self, mod, monkeypatch, seconds: float):
        async def slow(key, path, mime, size):
            await asyncio.sleep(seconds)
            return "https://cdn.fal.test/1"

        async def probe(path):
            return mod._vg_media.Probe(kind="picture", mime="image/png", width=64, height=64)

        monkeypatch.setattr(mod._vg_fal, "upload", slow)
        monkeypatch.setattr(mod._vg_media, "probe", probe)
        picture = Path(mod.VIDEO_SAVE_DIR) / "p.png"
        picture.write_bytes(b"x")
        return {**SHOT, "reference_images": [str(picture)]}

    def test_uploads_that_outlast_their_share_are_never_followed_by_a_submit(self, mod, monkeypatch):
        _short(monkeypatch, mod, 0.4)
        wire = _Wire(monkeypatch, mod)
        before = time.monotonic()
        _not_counted(monkeypatch, mod, self._upload(mod, monkeypatch, 30.0), "nothing was made")
        assert time.monotonic() - before < 10, "the upload is cut, not waited for"
        assert not wire.seen

    def test_a_submit_with_no_time_to_wait_for_it_never_goes_out(self, mod, monkeypatch):
        _short(monkeypatch, mod, 0.8)
        monkeypatch.setattr(mod, "LEAST_WAIT_SECONDS", 0.5)
        wire = _Wire(monkeypatch, mod)
        _not_counted(monkeypatch, mod, self._upload(mod, monkeypatch, 0.2), "nothing was made")
        assert not wire.seen

    def test_reading_the_files_is_part_of_the_call(self, mod, monkeypatch):
        _short(monkeypatch, mod, 0.4)
        args = self._upload(mod, monkeypatch, 0.0)

        async def slow_probe(path):
            await asyncio.sleep(0.5)
            return mod._vg_media.Probe(kind="picture", mime="image/png", width=64, height=64)

        monkeypatch.setattr(mod._vg_media, "probe", slow_probe)
        wire = _Wire(monkeypatch, mod)
        _not_counted(monkeypatch, mod, args, "nothing was made")
        assert not wire.seen

    def test_a_download_that_runs_out_of_time(self, mod, monkeypatch):
        _short(monkeypatch, mod, 0.2)
        _Wire(monkeypatch, mod)

        async def drip(self):
            for _ in range(100):
                await asyncio.sleep(0.1)
                yield b"x"

        monkeypatch.setattr(httpx.Response, "aiter_bytes", drip)
        before = time.monotonic()
        _fetchable(_counted(monkeypatch, mod, SHOT, "the download did not end in time"))
        assert time.monotonic() - before < 5

    def test_one_question_about_a_job_never_hangs_it(self, mod, monkeypatch):
        """A read is bounded as a whole, not by each network operation."""
        monkeypatch.setattr(mod._vg_net, "REQUEST_SECONDS", 0.05)
        polls = 0
        wire = _Wire(monkeypatch, mod)
        real_call = wire.__call__

        async def answer(request: httpx.Request) -> httpx.Response:
            nonlocal polls
            if wire.what(request) == "status":
                polls += 1
                if polls == 1:
                    await asyncio.sleep(30)
            return real_call(request)

        _answers_through(monkeypatch, mod, answer)
        before = time.monotonic()
        text, failed, _dollars = _call(monkeypatch, mod, SHOT)
        assert not failed and "Saved to: " in text and time.monotonic() - before < 10


# ───────────────────────────── Omni ──────────────────────────────────────────


class TestOmni:
    def test_a_saved_clip(self, mod, monkeypatch):
        _Wire(monkeypatch, mod)
        text, failed, dollars = _call(monkeypatch, mod, OMNI)
        assert not failed and dollars == pytest.approx(OMNI_PRICE) and "Saved to: " in text

    @pytest.mark.parametrize("answer, words", [
        (_says(400, error="no"), "Google AI API error 400"),
        (_says(503, error="later"), "Google AI API error 503"),
        # The request never went out whole.
        (httpx.ConnectError("no route"), "no route"), (httpx.ConnectTimeout(""), "ConnectTimeout"),
        (httpx.WriteError("cut"), "cut"), (httpx.WriteTimeout(""), "WriteTimeout"),
        (httpx.PoolTimeout(""), "PoolTimeout"),
        # Google answered, and made nothing.
        (_says(steps=[]), "returned no video"),
    ])
    def test_a_call_that_made_nothing(self, mod, monkeypatch, answer, words):
        _Wire(monkeypatch, mod, interaction=[answer])
        _not_counted(monkeypatch, mod, OMNI, words)

    @pytest.mark.parametrize("lost, why", [
        (httpx.ReadTimeout(""), "ReadTimeout"), (httpx.ReadError(""), "ReadError"),
        (httpx.RemoteProtocolError("cut off"), "cut off"), (httpx.Response(200, content=b"<html>"), "no JSON"),
        (httpx.Response(200, json=["x"]), "no answer about a clip")])
    def test_an_answer_lost_after_the_request_went_out(self, mod, monkeypatch, lost, why):
        """The one request is the whole job, so Google may have made the clip
        and billed it: the same faults on fal's submit are counted too."""
        wire = _Wire(monkeypatch, mod, interaction=[lost])
        text = _counted(monkeypatch, mod, OMNI, "Google may have made the clip and billed it", why,
                        "cannot be fetched later. Making it again is billed again.", price=OMNI_PRICE)
        assert "fetch_video" not in text and len(wire.seen) == 1

    def test_the_same_in_a_transition(self, mod, monkeypatch):
        async def probe(path):
            return mod._vg_media.Probe(kind="video", mime="video/mp4", seconds=5.0, width=640, height=360, fps=24.0)

        async def frame(path, position):
            return b"PNG"

        monkeypatch.setattr(mod._vg_media, "probe", probe)
        monkeypatch.setattr(mod._vg_media, "extract_frame", frame)
        clip = Path(mod.VIDEO_SAVE_DIR) / "a.mp4"
        clip.write_bytes(b"x")
        _Wire(monkeypatch, mod, interaction=[httpx.ReadError("")])
        args = {"video_a_path": str(clip), "video_b_path": str(clip), "duration_seconds": 5}
        text, failed, dollars = _call(monkeypatch, mod, args, "generate_transition")
        assert not failed and dollars == pytest.approx(0.35) and "Google may have made the clip" in text

    def test_an_answer_past_the_calls_deadline(self, mod, monkeypatch):
        _short(monkeypatch, mod, 0.2)

        async def never(request):
            await asyncio.sleep(30)

        _answers_through(monkeypatch, mod, never)
        _counted(monkeypatch, mod, OMNI, "Google may have made the clip and billed it", price=OMNI_PRICE)

    def test_a_download_that_fails_once_is_asked_again(self, mod, monkeypatch):
        wire = _Wire(monkeypatch, mod, clip=[_says(502), httpx.Response(200, content=b"MP4")])
        text, failed, _dollars = _call(monkeypatch, mod, OMNI)
        assert not failed and "Saved to: " in text and wire.asked("clip") == 2

    @pytest.mark.parametrize("answers, words", [
        ({"clip": [_says(502)]}, "status 502"),
        ({"file": [_says(state="FAILED")]}, "Google could not prepare its file"),
    ])
    def test_a_clip_google_made_that_was_not_saved(self, mod, monkeypatch, answers, words):
        wire = _Wire(monkeypatch, mod, **answers)
        text = _counted(monkeypatch, mod, OMNI, "Google made the clip and billed it", words, price=OMNI_PRICE)
        assert "fetch_video" not in text and wire.asked("clip") == (2 if "clip" in answers else 0)

    def test_no_time_left_to_ask_google(self, mod, monkeypatch):
        _short(monkeypatch, mod, 0.0)
        wire = _Wire(monkeypatch, mod)
        _not_counted(monkeypatch, mod, OMNI, "nothing was made")
        assert not wire.seen

    def test_a_file_google_never_made_ready(self, mod, monkeypatch):
        _short(monkeypatch, mod, 0.3)
        _Wire(monkeypatch, mod, file=[_says(502)])
        _counted(monkeypatch, mod, OMNI, "Google made the clip and billed it", price=OMNI_PRICE)

    def test_an_inline_clip_that_cannot_be_written(self, mod, monkeypatch):
        _Wire(monkeypatch, mod, interaction=[_says(steps=[{"content": [{"mime_type": "video/mp4", "data": "TVA0"}]}])])

        def full(self, data):
            raise OSError("no space left")

        monkeypatch.setattr(Path, "write_bytes", full)
        _counted(monkeypatch, mod, OMNI, "Google made the clip and billed it", "no space left", price=OMNI_PRICE)


# ───────────────────────────── a call that is cut ────────────────────────────


class TestACutCall:
    async def _served(self, mod, monkeypatch, cut):
        """Run the real server over the SDK's own streams, let a call reach its
        wait, then ``cut`` it. Returns what the cancel did."""
        from mcp import ClientSession
        from mcp.shared.memory import create_client_server_memory_streams

        waiting, ended = asyncio.Event(), []
        wire = _Wire(monkeypatch, mod, status=[_says(status="IN_PROGRESS")])
        real_call = wire.__call__

        async def answer(request: httpx.Request) -> httpx.Response:
            if wire.what(request) == "status":
                waiting.set()
            if wire.what(request) == "cancel":
                await asyncio.sleep(0.05)
                ended.append(str(request.url))
            return real_call(request)

        _answers_through(monkeypatch, mod, answer)
        async with create_client_server_memory_streams() as (client, server), anyio.create_task_group() as group:
            async def serve():
                await mod.server.run(*server, mod.server.create_initialization_options())

            async def call():
                async with ClientSession(*client) as session:
                    await session.initialize()
                    await session.list_tools()
                    await cut(session, waiting, client)

            group.start_soon(serve)
            with anyio.move_on_after(20):
                await call()
            group.cancel_scope.cancel()
        return ended

    def test_a_session_that_ends_still_sends_the_cancel(self, mod, monkeypatch):
        async def cut(session, waiting, client):
            async def call():
                with contextlib.suppress(Exception):     # the connection closes under it
                    await session.call_tool("generate_video", dict(SHOT))

            async with anyio.create_task_group() as calls:
                calls.start_soon(call)
                await waiting.wait()
                await client[1].aclose()            # the client's end of file
                await asyncio.sleep(0.5)
                calls.cancel_scope.cancel()

        ended = asyncio.run(self._served(mod, monkeypatch, cut))
        assert ended == [f"{BASE}/cancel"]
        assert _records(mod) == [f"{ID}.json"], "the job is still listed for a fetch"

    def test_a_cancelled_call_sends_the_cancel(self, mod, monkeypatch):
        """``task.cancel()``, as ``asyncio.run`` ends what is left."""
        wire = _Wire(monkeypatch, mod, status=[_says(status="IN_PROGRESS")])

        async def main():
            wire.polled = asyncio.Event()
            task = asyncio.create_task(mod.call_tool("generate_video", dict(SHOT)))
            await wire.polled.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(main())
        assert wire.asked("cancel") == 1

    def test_a_cancel_that_hangs_is_given_up(self, mod, monkeypatch):
        monkeypatch.setattr(mod._vg_fal, "CANCEL_SECONDS", 0.1)
        wire = _Wire(monkeypatch, mod, status=[_says(status="IN_PROGRESS")])

        async def hangs(key, url):
            await asyncio.sleep(30)

        monkeypatch.setattr(mod._vg_fal, "cancel", hangs)

        async def main():
            wire.polled = asyncio.Event()
            task = asyncio.create_task(mod.call_tool("generate_video", dict(SHOT)))
            await wire.polled.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        before = time.monotonic()
        asyncio.run(main())
        assert time.monotonic() - before < 5


@pytest.mark.parametrize("failed", [False, True])
def test_a_fetch_is_free_on_every_engine(monkeypatch, failed):
    """The clip was counted when it was made."""
    from mcp.types import CallToolResult, TextContent
    result = CallToolResult(content=[TextContent(type="text", text="Fetched the clip.")], isError=failed)
    assert charge(monkeypatch, MCP, "fetch_video", {"request_id": ID}, result) == (failed, 0.0)
