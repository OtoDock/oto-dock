"""video-gen-mcp's fal.ai client on the wire (``_vg_fal``, ``_vg_net``).

Every request goes to an ``httpx.MockTransport``: the uploads stream from
disk with their size and a day's lifecycle, every submit asks fal to keep its
files a day and no copy of the request, and the key goes to fal's queue alone.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests._paths import CUSTOM_MCPS, load_mcp_server

MCP_DIR = CUSTOM_MCPS / "video-gen-mcp"
QUEUE = "https://queue.fal.run/bytedance/seedance-2.5/requests/r1"


@pytest.fixture()
def mod(monkeypatch, tmp_path):
    monkeypatch.setenv("VIDEO_SAVE_DIR", str(tmp_path))
    monkeypatch.setenv("FAL_API_KEY", "f-test")
    return load_mcp_server(MCP_DIR)


def _use(monkeypatch, mod, handler):
    """Every httpx client the siblings open answers through ``handler``."""
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(mod._vg_fal.httpx, "AsyncClient", factory)


class _Queue:
    """fal's queue: a submit that names the job's addresses, a status that
    stays IN_PROGRESS until ``polls_before_done`` checks have passed, and the
    answer."""

    def __init__(self, *, polls_before_done: int = 0, **addresses):
        self.seen: list[httpx.Request] = []
        self.polls = 0
        self.polls_before_done = polls_before_done
        self.submitted = {"request_id": "r1", "status_url": f"{QUEUE}/status", "response_url": QUEUE,
                          "cancel_url": f"{QUEUE}/cancel", **addresses}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        url = str(request.url)
        if request.method == "POST":
            return httpx.Response(200, json=self.submitted)
        if url == f"{QUEUE}/status":
            self.polls += 1
            done = self.polls > self.polls_before_done
            return httpx.Response(200, json={"status": "COMPLETED" if done else "IN_PROGRESS"})
        if url == QUEUE:
            return httpx.Response(200, json={"video": {"url": "https://cdn.fal.test/out.mp4"}, "draft_id": "d"})
        if url == f"{QUEUE}/cancel":
            return httpx.Response(202, json={})
        raise AssertionError(f"unexpected {request.method} {url}")


def _run_job(mod, queue=None, *, seconds=100.0, keep=0.0, on_submit=None):
    async def main():
        return await mod._vg_fal.run("f-test", mod._vg_fal.SEEDANCE_REFERENCE_URL, {"prompt": "x"}, "Seedance 2.5",
                                     mod._vg_net.Deadline(seconds), keep=keep, on_submit=on_submit)
    return asyncio.run(main())


class TestRun:
    """The wait's endings are ``test_video_gen_endings.py``'s."""

    def test_a_submit_keeps_fal_from_keeping_anything(self, mod, monkeypatch):
        queue = _Queue()
        _use(monkeypatch, mod, queue)
        data, request_id = _run_job(mod)
        assert (data["draft_id"], request_id) == ("d", "r1")
        submit = queue.seen[0]
        assert submit.headers["Authorization"] == "Key f-test"
        assert submit.headers["X-Fal-Store-IO"] == "0"
        assert json.loads(submit.headers["X-Fal-Object-Lifecycle-Preference"]) == {
            "expiration_duration_seconds": 86400}
        assert json.loads(submit.content) == {"prompt": "x"}
        assert not any(r.method == "PUT" for r in queue.seen)

    def test_it_polls_until_the_job_is_done(self, mod, monkeypatch):
        monkeypatch.setattr(mod._vg_net, "POLL_INTERVAL_SECONDS", 0.0)
        queue = _Queue(polls_before_done=3)
        _use(monkeypatch, mod, queue)
        _run_job(mod)
        assert queue.polls == 4

    def test_the_job_is_kept_before_the_wait(self, mod, monkeypatch):
        queue = _Queue()
        _use(monkeypatch, mod, queue)
        kept: list[tuple[str, int]] = []
        _run_job(mod, on_submit=lambda request_id: kept.append((request_id, queue.polls)))
        assert kept == [("r1", 0)]

    def test_the_wait_leaves_the_download_its_share(self, mod, monkeypatch):
        monkeypatch.setattr(mod._vg_net, "POLL_INTERVAL_SECONDS", 0.01)
        queue = _Queue(polls_before_done=10_000)
        _use(monkeypatch, mod, queue)
        with pytest.raises(mod._vg_net.Unsaved):
            _run_job(mod, seconds=50.0, keep=49.995)
        assert queue.polls == 2               # the one wait's check, then the last look

    @pytest.mark.parametrize("bad", [
        "https://queue.fal.test/s", "http://queue.fal.run/bytedance/seedance-2.5/requests/r1/status",
        "https://queue.fal.run@evil.test/s", "https://queue.fal.run:8443/s", "", None, 7])
    def test_an_address_that_is_not_fals_queue_is_built_from_the_id(self, mod, monkeypatch, bad):
        """The key never follows an answer's address off fal's queue."""
        queue = _Queue(status_url=bad, response_url=bad, cancel_url=bad)
        _use(monkeypatch, mod, queue)
        _run_job(mod)
        assert [str(r.url) for r in queue.seen[1:]] == [f"{QUEUE}/status", QUEUE]
        job = mod._vg_fal._job(queue.submitted)
        assert job.cancel_url == f"{QUEUE}/cancel"

    @pytest.mark.parametrize("ask", ["status", "answer", "cancel"])
    @pytest.mark.parametrize("url", [
        "http://queue.fal.run/x", "https://queue.fal.run.evil.test/x", "https://queue.fal.run@evil.test/x",
        "https://queue.fal.run:8443/x", "https://rest.fal.ai/x", "//queue.fal.run/x", ""])
    def test_no_question_about_a_job_goes_off_fals_queue(self, mod, monkeypatch, ask, url):
        seen: list = []
        _use(monkeypatch, mod, lambda request: seen.append(request) or httpx.Response(200, json={}))
        with pytest.raises(RuntimeError, match="not fal's queue"):
            asyncio.run(getattr(mod._vg_fal, ask)("f-test", url))
        assert not seen


class TestUpload:
    def test_a_file_streams_with_its_size_and_a_days_lifecycle(self, mod, monkeypatch, tmp_path):
        clip = tmp_path / "layout.mp4"
        clip.write_bytes(b"0123456789" * 300_000)        # three pieces of the upload's chunk
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/storage/auth/token":
                assert request.headers["Authorization"] == "Key f-test"
                return httpx.Response(200, json={"token": "t", "token_type": "Bearer",
                                                 "base_url": "https://cdn.fal.test"})
            if request.url.path == "/files/upload":
                seen["headers"] = request.headers
                seen["body"] = request.read()
                return httpx.Response(200, json={"access_url": "https://cdn.fal.test/layout"})
            raise AssertionError(str(request.url))

        _use(monkeypatch, mod, handler)
        url = asyncio.run(mod._vg_fal.upload("f-test", str(clip), "video/mp4", clip.stat().st_size))
        assert url == "https://cdn.fal.test/layout"
        assert seen["body"] == clip.read_bytes()
        assert seen["headers"]["Content-Length"] == str(clip.stat().st_size)
        assert seen["headers"]["Content-Type"] == "video/mp4"
        assert seen["headers"]["X-Fal-File-Name"] == "layout.mp4"
        assert seen["headers"]["Authorization"] == "Bearer t"
        assert json.loads(seen["headers"]["X-Fal-Object-Lifecycle"]) == {"expiration_duration_seconds": 86400}

    def test_the_cdn_never_gets_the_fal_key(self, mod, monkeypatch):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path == "/storage/auth/token":
                return httpx.Response(200, json={"token": "t", "base_url": "https://cdn.fal.test"})
            return httpx.Response(200, json={"access_url": "https://cdn.fal.test/f"})

        _use(monkeypatch, mod, handler)
        asyncio.run(mod._vg_fal.upload_bytes("f-test", b"PNG", "image/png", "a_last.png"))
        cdn = [r for r in seen if r.url.host == "cdn.fal.test"]
        assert cdn and all("f-test" not in r.headers.get("Authorization", "") for r in cdn)
