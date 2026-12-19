"""The render browser's job contract (render.py): one token, bound to one
app, verified by the proxy before a browser starts; one job a run; the page
gate; the browser's name rules; a job's whole time and a picture's size."""

from __future__ import annotations

import asyncio

import pytest
import render
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

APP = "0b1e7c1a-2f3d-4e5f-8a9b-0c1d2e3f4a5b"
OTHER = "9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
PAGE = f"/apps/{APP}?render=" + "a" * 64
ORIGIN = "http://otodock-proxy:8400"


@pytest.fixture
def job(monkeypatch):
    """A fresh run: the browser present, the proxy vouching for APP, the
    browser itself replaced by a stand-in that records what it was given."""
    monkeypatch.setattr(render, "_spent", False)
    monkeypatch.setattr(render, "_slots", asyncio.Semaphore(1))
    monkeypatch.setattr(render, "PROXY_URL", ORIGIN)
    monkeypatch.setattr(render, "render_available", lambda: True)
    seen: dict = {"verified": [], "rendered": [], "ended": 0}

    async def verify(token):
        seen["verified"].append(token)
        return APP if token == "good-token" else ""

    async def fake_render(url, cookie, app, widths, timeout_s, settle_ms, theme, second):
        seen["rendered"].append({"url": url, "cookie": cookie, "app": app, "widths": widths})
        return {"ready": True, "pages": []}

    def ended():
        seen["ended"] += 1

    monkeypatch.setattr(render, "_verify", verify)
    monkeypatch.setattr(render, "_render", fake_render)
    monkeypatch.setattr(render, "after_job", ended)
    client = TestClient(Starlette(routes=[Route("/render", render.handle_render, methods=["POST"])]))
    return client, seen


def _post(client, token="good-token", **body):
    return client.post("/render", json={"path": PAGE, **body},
                       headers={"Authorization": f"Bearer {token}"} if token else {})


def test_a_job_draws_its_own_app_with_its_token_as_the_cookie_and_ends_the_run(job):
    client, seen = job
    r = _post(client, widths=[390, 1280])
    assert r.status_code == 200 and r.json()["ready"] is True
    [drawn] = seen["rendered"]
    assert drawn == {"url": ORIGIN + PAGE, "cookie": "good-token", "app": APP, "widths": [390, 1280]}
    assert seen["ended"] == 1


def test_a_token_the_proxy_does_not_vouch_for_starts_no_browser_and_spends_nothing(job):
    client, seen = job
    assert _post(client, token="junk").status_code == 401
    assert _post(client, token="").status_code == 401
    assert seen["rendered"] == [] and seen["ended"] == 0
    # The run is not spent: the proxy's own job still goes through.
    assert _post(client).status_code == 200


@pytest.mark.parametrize("path", [
    f"/apps/{OTHER}?render=" + "a" * 64,
    "/s/some-link-token",
    f"/apps/{APP}",
    f"/v1/apps/{APP}/html",
    f"//evil.example/apps/{APP}?render=abc",
])
def test_a_page_that_is_not_the_token_s_own_app_page_is_refused(job, path):
    client, seen = job
    r = client.post("/render", json={"path": path}, headers={"Authorization": "Bearer good-token"})
    assert r.status_code == 400
    assert seen["rendered"] == []
    # A verified token spends the run whatever its page.
    assert seen["ended"] == 1


def test_one_job_a_run(job):
    client, seen = job
    assert _post(client).status_code == 200
    second = _post(client)
    assert second.status_code == 503
    assert len(seen["rendered"]) == 1


def test_the_page_gate_admits_the_proxy_and_never_a_link_or_another_app():
    origin = ORIGIN
    allowed = [f"{origin}/apps/{APP}?render=x", f"{origin}/assets/index.js", f"{origin}/ui-kit/kit.css",
               f"{origin}/v1/apps/{APP}/state", f"{origin}/auth/me", f"{origin}/v1/apps/{APP}"]
    refused = [f"{origin}/s/abc", f"{origin}/v1/apps/{OTHER}/state", f"{origin}/apps/{OTHER}",
               "http://otodock-proxy:8401/v1/x", "http://example.com/x", "ws://example.com/socket",
               f"{origin}.evil.example/x"]
    for url in allowed:
        assert render.page_may_load(url, origin, APP), url
    for url in refused:
        assert not render.page_may_load(url, origin, APP), url


def test_the_browser_resolves_the_proxy_alone_and_sends_no_direct_udp():
    args = render.browser_args("http://otodock-proxy:8400", "172.30.250.2")
    assert "--host-resolver-rules=MAP otodock-proxy 172.30.250.2, MAP * ~NOTFOUND" in args
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in args
    # With no address known, no name resolves at all.
    assert "--host-resolver-rules=MAP * ~NOTFOUND" in render.browser_args("http://x:1", "")


def test_a_job_ends_before_the_proxy_stops_waiting(job, monkeypatch):
    """The whole job, the token's check included, is held under the 45
    seconds the proxy waits."""
    assert render.JOB_MAX_S < 45
    client, seen = job

    async def slow_render(*a, **k):
        await asyncio.sleep(5)
        return {"ready": True, "pages": []}

    monkeypatch.setattr(render, "_render", slow_render)
    monkeypatch.setattr(render, "JOB_MAX_S", 1)
    r = _post(client, timeout_s=30)
    assert r.status_code == 504 and seen["ended"] == 1


def test_a_picture_past_its_bound_is_left_out_and_named():
    class Locator:
        @property
        def first(self):
            return self

        async def bounding_box(self):
            return {"x": 0, "y": 0, "width": 390, "height": 844}

    class Page:
        def __init__(self):
            self.qualities = []

        async def set_viewport_size(self, size):
            return None

        def locator(self, sel):
            return Locator()

        async def evaluate(self, js):
            return 0

        async def screenshot(self, type, quality, clip):
            self.qualities.append(quality)
            return b"x" * (render.IMAGE_MAX_BYTES + 1)

    page = Page()
    got = asyncio.run(render._capture(page, 390, 844, "light"))
    assert page.qualities == [render.JPEG_QUALITY, 45]
    assert "jpeg_b64" not in got and got["omitted"] == "the picture is larger than 2 MB"
