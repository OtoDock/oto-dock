"""Every answer says who may keep it (``middleware._cache_stamped``).

An answer that is not one of the platform's own published files leaves with
a bare ``private`` on its one ``Cache-Control`` line, whatever its handler
said: the reader's own browser may hold a file and asks before each use, and
nobody keeps the rest, every error included. The platform's own files are
named by the address their folder is served at. ``test_cache_rule_kinds.py``
holds one real answer of each kind.

Run: cd proxy && venv/bin/pytest tests/api/test_cache_rule.py -v
"""

from __future__ import annotations

import ast
import asyncio
import secrets
import socket
import time
from pathlib import Path

import jwt
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.responses import Response
from fastapi.testclient import TestClient
from starlette.routing import Mount

import config
import middleware
from app import app
from static_assets import (
    IMMUTABLE_CACHE_CONTROL,
    PrecompressedStaticFiles,
    is_hashed_asset,
)
from storage import pg
from tests.api.test_anonymous_bodies import _calls, _routes

ASK_FIRST = "private, no-cache"
KEEP_NOTHING = "private, no-store"
OWN = ("/assets/", "/kws-assets/", "/ui-kit/")
# The endings an address may have: none of them says what an answer is.
ENDINGS = ("js", "css", "map", "png", "jpg", "jpeg", "svg", "gif", "ico", "woff", "woff2", "ttf",
           "webp", "json", "txt", "mp4", "pdf")
# The words of a rule no shared cache reads as leave to keep.
WORDS = {"private", "no-store", "no-cache", "must-revalidate", "immutable", "no-transform"}
# What outranks or replaces ``Cache-Control`` at one cache or another.
OTHER_FIELDS = ("expires", "cdn-cache-control", "cloudflare-cdn-cache-control", "surrogate-control",
                "edge-control", "x-accel-expires", "vendor-cache-control")


def rule_of(headers: list[tuple[str, str]]) -> str:
    """The one rule of an answer, read here and not by the code under test."""
    lines = [v for k, v in headers if k.lower() == "cache-control"]
    assert len(lines) == 1, lines
    return lines[0]


def assert_private(headers: list[tuple[str, str]], status: int, where="") -> str:
    rule = rule_of(headers)
    words = [w.strip() for w in rule.split(",")]
    assert "private" in words, (where, rule)
    for w in words:
        assert w in WORDS or (w.startswith("max-age=") and w[8:].isascii() and w[8:].isdigit()), (where, rule)
    assert not [k for k, _ in headers if k.lower() in OTHER_FIELDS], (where, headers)
    if status >= 400:
        assert "no-store" in words or any(w.startswith("max-age=") for w in words), (where, rule)
    return rule


def stub(status: int = 200, headers=(), body: bytes = b"x"):
    """``PlatformHttpMiddleware`` over an app that answers just this, its
    header names as they are written here."""
    async def answer(scope, receive, send):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers]})
        await send({"type": "http.response.body", "body": body})
    return middleware.PlatformHttpMiddleware(answer)


def _scope(path: str, method: str = "GET", headers=()) -> dict:
    return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
            "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
            "headers": [(b"host", b"testserver"), *[(k.encode(), v.encode()) for k, v in headers]],
            "client": ("127.0.0.1", 50000), "server": ("testserver", 80), "state": {}}


async def _asked(target, path: str, method: str = "GET", headers=()) -> tuple[int, list[tuple[str, str]]]:
    out: dict = {}
    asked = False

    async def receive():
        nonlocal asked
        if asked:
            await asyncio.sleep(3600)
        asked = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            assert "status" not in out, "two answers"
            out["status"] = message["status"]
            out["headers"] = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in message["headers"]]

    try:
        await asyncio.wait_for(target(_scope(path, method, headers), receive, send), 20)
    except RuntimeError as exc:
        out["raised"] = str(exc)
    assert "status" in out, out
    return out["status"], [*out["headers"], *([("raised", out["raised"])] if "raised" in out else [])]


def ask(target, path: str, method: str = "GET", headers=()) -> tuple[int, list[tuple[str, str]]]:
    """One bodyless request over raw ASGI, its answer's headers as sent (and
    what the app raised, if it did)."""
    return asyncio.run(_asked(target, path, method, headers))


# ── the words a handler says, and what goes out ─────────────────────────────


@pytest.mark.parametrize("said, plain, with_validator", [
    # nothing said, or no life named
    ([], KEEP_NOTHING, ASK_FIRST),
    ([""], KEEP_NOTHING, ASK_FIRST),
    (["public"], KEEP_NOTHING, ASK_FIRST),
    (["private"], KEEP_NOTHING, ASK_FIRST),
    (["no-cache"], KEEP_NOTHING, ASK_FIRST),
    (["no-cache, must-revalidate"], KEEP_NOTHING, ASK_FIRST),
    (["s-maxage=600"], KEEP_NOTHING, ASK_FIRST),
    (["stale-while-revalidate=600"], KEEP_NOTHING, ASK_FIRST),
    (["immutable"], KEEP_NOTHING, ASK_FIRST),
    # a word about the body on its way stays beside the default too
    (["no-cache, no-transform"], "private, no-store, no-transform", "private, no-cache, no-transform"),
    (["public, No-Transform"], "private, no-store, no-transform", "private, no-cache, no-transform"),
    (["some-new-word=1"], KEEP_NOTHING, ASK_FIRST),
    # a quoted form is not the bare word
    (['private="set-cookie"'], KEEP_NOTHING, ASK_FIRST),
    (['no-cache="set-cookie"'], KEEP_NOTHING, ASK_FIRST),
    (['max-age="600"'], KEEP_NOTHING, ASK_FIRST),
    (["max-age=later"], KEEP_NOTHING, ASK_FIRST),
    (["max-age=-1"], KEEP_NOTHING, ASK_FIRST),
    (["max-age=٦٠"], KEEP_NOTHING, ASK_FIRST),
    (["max-age=60x"], KEEP_NOTHING, ASK_FIRST),
    (["no-store-at-all"], KEEP_NOTHING, ASK_FIRST),
    # a handler's stricter word stays
    (["no-store"], KEEP_NOTHING, KEEP_NOTHING),
    (["private, no-store"], KEEP_NOTHING, KEEP_NOTHING),
    (["No-Store"], KEEP_NOTHING, KEEP_NOTHING),
    (["public, no-store"], KEEP_NOTHING, KEEP_NOTHING),
    (["must-understand, no-store"], KEEP_NOTHING, KEEP_NOTHING),
    (["no-cache, no-store, must-revalidate"], "private, no-cache, no-store, must-revalidate",
     "private, no-cache, no-store, must-revalidate"),
    # a life in the reader's own browser stays, a shared cache's goes
    (["private, max-age=3600"], "private, max-age=3600", "private, max-age=3600"),
    (["private, max-age=31536000, immutable"], "private, max-age=31536000, immutable",
     "private, max-age=31536000, immutable"),
    (["max-age=60"], "private, max-age=60", "private, max-age=60"),
    (["public, max-age=60, s-maxage=600, stale-if-error=60"], "private, max-age=60", "private, max-age=60"),
    (["PUBLIC , Max-Age=60"], "private, max-age=60", "private, max-age=60"),
    (["max-age=60, proxy-revalidate, no-transform"], "private, max-age=60, no-transform",
     "private, max-age=60, no-transform"),
    (['max-age=60, no-cache="set-cookie"'], "private, max-age=60", "private, max-age=60"),
    # with no space after the comma, as many servers write it
    (["public,max-age=31536000,immutable"], "private, max-age=31536000, immutable",
     "private, max-age=31536000, immutable"),
    (["max-age=60,no-store"], "private, max-age=60, no-store", "private, max-age=60, no-store"),
    # every line counts, and one leaves
    (["max-age=60", "no-store"], "private, max-age=60, no-store", "private, max-age=60, no-store"),
    (["no-store", "public"], KEEP_NOTHING, KEEP_NOTHING),
    (["private", "public, max-age=60"], "private, max-age=60", "private, max-age=60"),
    (["no-store, no-store"], KEEP_NOTHING, KEEP_NOTHING),
])
def test_the_words_of_a_handler_and_what_goes_out(said, plain, with_validator):
    said_lines = [("Cache-Control", v.encode("utf-8").decode("latin-1")) for v in said]
    for extra, want in (([], plain), ([("etag", '"1"')], with_validator),
                        ([("Last-Modified", "Tue, 24 Nov 2026 00:00:00 GMT")], with_validator)):
        status, headers = ask(stub(200, [*said_lines, *extra]), "/v1/anything")
        assert rule_of(headers) == want, (said, extra)
        assert_private(headers, status)


@pytest.mark.parametrize("status", [201, 202, 204, 301, 302, 303, 307, 308])
def test_an_answer_with_no_validator_is_kept_by_nobody(status):
    assert rule_of(ask(stub(status), "/v1/x")[1]) == KEEP_NOTHING


@pytest.mark.parametrize("status", [201, 301, 302, 303, 307, 308])
def test_an_answer_below_400_with_a_validator_is_asked_about(status):
    assert rule_of(ask(stub(status, [("etag", '"1"')]), "/v1/x")[1]) == ASK_FIRST


@pytest.mark.parametrize("status", [200, 206, 302, 304, 404])
@pytest.mark.parametrize("said", [
    [], [("etag", '"1"')], [("last-modified", "Tue, 24 Nov 2026 00:00:00 GMT")],
    [("cache-control", "max-age=600")], [("cache-control", "private, max-age=600"), ("etag", '"1"')],
    [("cache-control", "no-cache"), ("etag", '"1"')], [("cache-control", "public, immutable, must-revalidate")],
])
def test_an_answer_that_sets_a_cookie_is_kept_by_nobody(status, said):
    for name in ("set-cookie", "Set-Cookie"):
        _, headers = ask(stub(status, [*said, (name, "a=1; Path=/")]), "/v1/x")
        assert rule_of(headers) == KEEP_NOTHING, (status, said, name)
        assert (name, "a=1; Path=/") in headers


def test_a_304_asks_first_even_with_no_validator_on_it():
    # It speaks of a copy its reader already holds.
    assert rule_of(ask(stub(304), "/v1/x")[1]) == ASK_FIRST
    assert rule_of(ask(stub(304, [("cache-control", "public, max-age=60")]), "/v1/x")[1]) == "private, max-age=60"
    assert rule_of(ask(stub(304, [("cache-control", "no-store")]), "/v1/x")[1]) == KEEP_NOTHING


@pytest.mark.parametrize("status", [400, 401, 403, 404, 405, 409, 410, 413, 416, 422, 429, 500, 502, 503])
def test_an_error_is_kept_by_nobody(status):
    for said in ([], [("etag", '"1"')], [("cache-control", "public, max-age=600")],
                 [("cache-control", "max-age=600"), ("etag", '"1"')], [("cache-control", "no-cache")],
                 [("cache-control", 'private="set-cookie", max-age=600')]):
        assert rule_of(ask(stub(status, said), "/v1/x")[1]) == KEEP_NOTHING, (status, said)
    # A handler that gave its own reader a life by name keeps it.
    _, headers = ask(stub(status, [("cache-control", "private, max-age=300")]), "/v1/x")
    assert rule_of(headers) == "private, max-age=300"


@pytest.mark.parametrize("name", [n for f in OTHER_FIELDS for n in (f, f.title())])
def test_the_fields_that_speak_over_the_rule_are_dropped(name):
    for said in ([], [("Cache-Control", "private, max-age=60")], [("cache-control", "no-store")]):
        _, headers = ask(stub(200, [*said, (name, "max-age=600"), ("x-kept", "1")]), "/v1/x")
        assert name.lower() not in [k.lower() for k, _ in headers]
        assert ("x-kept", "1") in headers


def test_a_head_and_a_preflight_carry_the_rule():
    file = [("etag", '"1"'), ("content-length", "1")]
    assert rule_of(ask(stub(200, file), "/v1/x", "HEAD")[1]) == ASK_FIRST
    assert rule_of(ask(stub(204), "/v1/x", "OPTIONS")[1]) == KEEP_NOTHING


# ── the platform's own files ────────────────────────────────────────────────

WEAK = [("Cache-Control", "public, max-age=60, s-maxage=600"), ("ETag", '"1"')]


@pytest.mark.parametrize("folder", OWN)
def test_a_file_of_the_platform_keeps_its_handlers_word(folder):
    for status in (200, 206, 304):
        _, headers = ask(stub(status, WEAK), folder + "a.js")
        assert rule_of(headers) == "public, max-age=60, s-maxage=600"
        # Nothing is written where its handler said nothing.
        assert "cache-control" not in [k.lower() for k, _ in ask(stub(status), folder + "a.png")[1]]


@pytest.mark.parametrize("folder", OWN)
@pytest.mark.parametrize("status", [201, 202, 203, 204, 301, 302, 307, 400, 401, 403, 404, 405, 416, 500])
def test_only_a_file_answered_there_is_one(folder, status):
    assert_private(ask(stub(status, WEAK), folder + "a.js")[1], status)


@pytest.mark.parametrize("path", [
    "/assets", "/assetsx/a.js", "/Assets/a.js", "//assets/a.js", "/x/assets/a.js", "/v1/assets/a.js",
    "/kws-assets", "/kws-assetsx/a", "/ui-kit", "/ui-kitx/a.js", "/v1/ui-kit/a.js", "/s/t/ui-kit/a.js",
    "/ui-kit/../boot.js", "/ui-kit/./a.js", "/assets/../v1/x", "/assets/a/..", "/ui-kit/%2e%2e/a.js",
    "/ui-kit/..\\a.js",
])
def test_an_address_that_only_looks_like_an_own_files(path):
    for status in (200, 206, 304):
        assert_private(ask(stub(status, WEAK), path)[1], status, path)


@pytest.mark.parametrize("ending", ENDINGS)
def test_no_ending_of_an_address_makes_an_answer_public(ending):
    for path in (f"/v1/agents/a/files/workspace/x.{ending}", f"/v1/media/t.{ending}", f"/s/t/media/x.{ending}",
                 f"/v1/apps/a/api/x.{ending}", f"/collabora/browser/x.{ending}", f"/x.{ending}",
                 f"/dashboard/x.{ending}", f"/v1/shares/s/media/x.{ending}"):
        for status in (200, 206, 304):
            assert_private(ask(stub(status, WEAK), path)[1], status, path)


@pytest.fixture
def dist(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<!doctype html><title>spa</title>")
    (tmp_path / "boot.js").write_text("1")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG logo")
    (tmp_path / "ui-kit").mkdir()
    (tmp_path / "ui-kit" / "kit.js").write_text("1")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "index-XGlNw2dg.js").write_text("1")
    (tmp_path / "assets" / "favicon.png").write_bytes(b"\x89PNG plain")
    monkeypatch.setattr(config, "DASHBOARD_ENABLED", True)
    monkeypatch.setattr(config, "DASHBOARD_DIST", tmp_path)
    return tmp_path


@pytest.fixture
def assets_mount(dist):
    """The real app with its ``/assets`` mount, which it has only when the
    dashboard was built before it was imported (``app.py``, the same call)."""
    mount = Mount("/assets", app=PrecompressedStaticFiles(
        directory=str(dist / "assets"), immutable=is_hashed_asset), name="dashboard-assets")
    app.router.routes.insert(0, mount)
    yield
    app.router.routes.remove(mount)


def test_the_own_files_of_the_real_app_keep_their_life(assets_mount):
    client = TestClient(app)
    hashed = client.get("/assets/index-XGlNw2dg.js")
    assert hashed.status_code == 200 and hashed.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL
    again = client.get("/assets/index-XGlNw2dg.js", headers={"if-none-match": hashed.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL
    part = client.get("/assets/index-XGlNw2dg.js", headers={"range": "bytes=0-0"})
    assert part.status_code == 206 and part.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL
    plain = client.get("/assets/favicon.png")
    assert plain.status_code == 200 and "cache-control" not in plain.headers
    kws = client.get("/kws-assets/encoder/tokens.txt")
    assert kws.status_code == 200 and kws.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL
    kit = client.get("/ui-kit/kit.js")
    assert kit.status_code == 200 and kit.headers["cache-control"] == "no-cache"
    # A miss, a wrong method and an escape below them are errors like any other.
    for method, path, status in (("GET", "/assets/nope-AbCdEfGh.js", 404), ("POST", "/assets/favicon.png", 405),
                                 ("GET", "/kws-assets/nope.js", 404), ("GET", "/ui-kit/nope.js", 404),
                                 ("GET", "/assets/%2e%2e/index.html", 404)):
        r = client.request(method, path)
        assert r.status_code == status, path
        assert rule_of(r.headers.multi_items()) == KEEP_NOTHING, path


def test_the_pages_and_the_builds_root_files_are_private(dist):
    client = TestClient(app)
    for path in ("/boot.js", "/logo.png", "/index.html"):
        r = client.get(path)
        assert r.status_code == 200 and rule_of(r.headers.multi_items()) == ASK_FIRST, path
        again = client.get(path, headers={"if-none-match": r.headers["etag"]})
        assert again.status_code == 304 and rule_of(again.headers.multi_items()) == ASK_FIRST, path
    for path in ("/", "/chat/a/b", "/chat/a/b.png"):
        assert "no-store" in assert_private(client.get(path).headers.multi_items(), 200, path)
    for path in ("/auth/callback", "/dashboard/chat/a", "/dashboard/logo.png"):
        r = client.get(path)
        assert r.status_code == 200 and rule_of(r.headers.multi_items()) == ASK_FIRST, path


def test_the_list_is_what_the_app_serves_as_its_own():
    """Every static mount of ``app.py`` and its kit branch, read from the
    source: the ``/assets`` mount is there only when the build is."""
    tree = ast.parse((Path(middleware.__file__).parent / "app.py").read_text())
    mounts = [n.args[0].value for n in ast.walk(tree) if isinstance(n, ast.Call)
              and isinstance(n.func, ast.Attribute) and n.func.attr == "mount"
              and isinstance(n.func.value, ast.Name) and n.func.value.id == "app"]
    assert sorted(mounts) == ["/assets", "/kws-assets"]
    assert middleware._OWN_FILES == OWN == ("/assets/", "/kws-assets/", "/ui-kit/")
    assert {r.path for r in app.router.routes if isinstance(r, Mount)} <= set(mounts)


def test_no_other_route_answers_below_an_own_address():
    for r in _routes(app.routes):
        below = [f for f in OWN if r.path.startswith(f) or r.path_regex.match(f + "x/y.js")]
        assert not below or r.path == "/{path:path}", (r.path, below)


# ── the whole route table ───────────────────────────────────────────────────


@pytest.fixture
def nothing_outside(monkeypatch):
    """No connection leaves this process from Python, this machine's own
    services included (the test database is reached in C), and no name but
    this machine's is looked up."""
    def refused(*_a, **_k):
        raise ConnectionRefusedError("no connection in this test")
    real = socket.getaddrinfo

    def lookup(host, *a, **k):
        if host in (None, "", "localhost", "127.0.0.1", "::1"):
            return real(host, *a, **k)
        raise socket.gaierror(f"no lookup in this test ({host})")
    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket.socket, "connect_ex", refused)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(config, "PHONE_SERVER_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(config, "COLLABORA_BACKEND_URL", "http://127.0.0.1:1")
    yield
    from auth import rate_limiter
    rate_limiter._attempts.clear()


def test_every_route_of_the_table_answers_with_the_rule(temp_db, nothing_outside, dist):
    """A caller with no sign-in, on every method of every route: whatever the
    route answers (a refusal, mostly), it says who may keep it."""
    client = TestClient(app, raise_server_exceptions=False, follow_redirects=False)
    seen, kinds = 0, set()
    for r, method, url, kw in _calls(app):
        resp = client.request(method, url, **kw)
        assert_private(resp.headers.multi_items(), resp.status_code, (method, r.path, resp.status_code))
        seen += 1
        kinds.add(resp.status_code)
        for other in ("HEAD", "OPTIONS"):
            if method == "GET":
                resp = client.request(other, url)
                assert_private(resp.headers.multi_items(), resp.status_code, (other, r.path, resp.status_code))
    assert seen > 600 and {200, 401, 403, 404} <= kinds, (seen, sorted(kinds))


def test_no_address_of_the_table_is_taken_for_an_own_file():
    """The same addresses over a handler that answers a file and lets every
    cache keep it: a person's data never hangs on the handler's word."""
    urls = {url for _r, _m, url, _kw in _calls(app)}
    assert len(urls) > 500

    async def walk():
        for status in (200, 206, 304):
            target = stub(status, WEAK)
            for url in urls:
                path = url.split("?", 1)[0]
                for address in (path, path + ".png"):
                    answered, headers = await _asked(target, address)
                    assert_private(headers, answered, address)
    asyncio.run(walk())


# ── errors made outside a route ─────────────────────────────────────────────


def _failing(exc: BaseException) -> FastAPI:
    from app import install_db_unavailable_guards
    mini = FastAPI()
    middleware.register_middlewares(mini)

    @mini.get("/v1/agents/boom")
    @mini.get("/v1/media/boom")
    @mini.get("/assets/boom")
    async def _boom():
        raise exc

    @mini.get("/v1/media/begun")
    async def _begun():
        from fastapi.responses import StreamingResponse

        async def body():
            yield b"x"
            raise exc
        return StreamingResponse(body())
    install_db_unavailable_guards(mini)
    return mini


@pytest.mark.parametrize("path", ["/v1/agents/boom", "/v1/media/boom", "/assets/boom"])
def test_an_unhandled_error_is_a_stamped_json_500(path):
    r = TestClient(_failing(RuntimeError("a bug")), raise_server_exceptions=False).get(path)
    assert r.status_code == 500 and r.json() == {"detail": "Internal Server Error"}
    assert rule_of(r.headers.multi_items()) == KEEP_NOTHING
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"


def test_an_unhandled_error_outside_the_logged_paths_still_reaches_the_server():
    """The server logs its traceback from the raise."""
    with pytest.raises(RuntimeError, match="a bug"):
        TestClient(_failing(RuntimeError("a bug"))).get("/v1/media/boom")


def test_an_error_after_the_answer_began_sends_no_second_one():
    status, headers = ask(_failing(RuntimeError("a bug")), "/v1/media/begun")
    assert status == 200 and ("raised", "a bug") in headers


@pytest.mark.parametrize("path", ["/v1/agents/boom", "/v1/media/boom"])
@pytest.mark.parametrize("exc", [
    pg.DatabaseUnavailable("breaker open"),
    psycopg.OperationalError("gone"),
])
def test_a_database_outage_stays_a_503_on_every_path(path, exc):
    r = TestClient(_failing(exc), raise_server_exceptions=False).get(path)
    assert r.status_code == 503 and r.headers["retry-after"] == "5"


@pytest.mark.parametrize("path", ["/v1/agents", "/v1/media/t", "/s/t"])
def test_an_outage_met_before_a_route_is_the_guards_503(path, monkeypatch):
    """Raised inside the middleware, past the route-level handler: the guard
    outside it answers."""
    from auth import api_keys

    async def down(request):
        raise pg.DatabaseUnavailable("breaker open")
    monkeypatch.setattr(api_keys, "gate", down)
    r = TestClient(app, raise_server_exceptions=False).get(path)
    assert r.status_code == 503 and r.json() == {"detail": "Database temporarily unavailable"}
    assert rule_of(r.headers.multi_items()) == KEEP_NOTHING
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"


@pytest.mark.parametrize("method, path, kw, status", [
    ("POST", "/auth/login/local", {"content": b"x" * 70_000}, 413),
    ("GET", "/v1/tasks", {"headers": {"Authorization": f"Bearer {config.API_KEY}"}}, 403),
    ("POST", "/v1/triggers", {"headers": {"Cookie": "session=x", "Origin": "https://else.example"}}, 403),
    ("GET", "/v1/api/me", {"headers": {"Authorization": "Bearer otok_none"}}, 401),
    ("POST", "/", {}, 405),
    ("GET", "/v1/no-such-route", {}, 404),
    ("POST", "/auth/login/local", {"json": {}}, 422),
])
def test_the_middlewares_own_answers_and_the_refusals_before_a_route(method, path, kw, status, temp_db):
    r = TestClient(app).request(method, path, **kw)
    assert r.status_code == status, r.text[:200]
    assert rule_of(r.headers.multi_items()) == KEEP_NOTHING


# ── the session refresh ─────────────────────────────────────────────────────


@pytest.fixture
def worn(temp_db):
    """A valid session cookie past the halfway mark of its life, its
    person's row older than it."""
    with pg.get_conn() as conn:
        conn.execute("UPDATE users SET created_at=%s WHERE sub='user-admin'", ("2020-01-01T00:00:00+00:00",))
        conn.commit()
    now = int(time.time())
    return "session=" + jwt.encode(
        {"purpose": "session", "sub": "user-admin", "email": "a@b.c", "name": "A", "role": "admin",
         "auth_provider": "local", "iat": now - 10 * 3600, "exp": now + 3600, "jti": secrets.token_urlsafe(8)},
        config.JWT_SECRET, algorithm="HS256")


def _renewed(headers: list[tuple[str, str]]) -> bool:
    return any(k.lower() == "set-cookie" and v.startswith("session=") for k, v in headers)


@pytest.mark.parametrize("path, status, said, renewed", [
    ("/v1/chats", 200, [], True),
    ("/v1/chats", 401, [], True),
    ("/v1/chats", 200, [("cache-control", "no-store")], True),
    ("/v1/tasks/runs/r/stream", 200, [("cache-control", "no-cache")], True),
    ("/chat/a", 200, [("cache-control", "no-cache, no-store, must-revalidate")], True),
    # an answer somebody may keep
    ("/v1/agents/a/files/x.png", 200, [("etag", '"1"')], False),
    ("/v1/agents/a/files/x.pdf", 206, [("etag", '"1"')], False),
    ("/v1/media/t", 304, [("etag", '"1"')], False),
    ("/v1/media/t", 304, [("cache-control", "no-store"), ("etag", '"1"')], False),
    ("/v1/mcps/m/icon.png", 200, [("cache-control", "private, max-age=3600"), ("etag", '"1"')], False),
    ("/v1/mcps/m/icon.png", 404, [("cache-control", "private, max-age=300")], False),
    ("/v1/apps/a/client/s/main.js", 200, [("cache-control", "private, max-age=31536000, immutable")], False),
    ("/v1/apps/a/api/x", 200, [("cache-control", "public, max-age=60")], False),
    ("/boot.js", 200, [("cache-control", "no-cache"), ("etag", '"1"')], False),
    ("/logo.png", 304, [("cache-control", "no-cache"), ("etag", '"1"')], False),
    # the own files, whatever they say
    ("/assets/index-XGlNw2dg.js", 200, [("cache-control", IMMUTABLE_CACHE_CONTROL)], False),
    ("/assets/favicon.png", 200, [], False),
    ("/kws-assets/v/a.data", 200, [("cache-control", IMMUTABLE_CACHE_CONTROL)], False),
    ("/ui-kit/kit.js", 200, [("cache-control", "no-cache")], False),
    ("/ui-kit/kit.js", 200, [("cache-control", "no-store")], False),
    # a link stays a link
    ("/s/t", 200, [("cache-control", "no-store")], False),
    ("/s/t/media/x.png", 404, [], False),
])
def test_a_worn_session_is_renewed_only_where_nobody_keeps_the_answer(worn, path, status, said, renewed):
    _, headers = ask(stub(status, said), path, headers=[("cookie", worn)])
    assert _renewed(headers) is renewed


def test_the_real_app_renews_on_its_data_and_never_on_its_files(worn, assets_mount):
    client = TestClient(app, headers={"Cookie": worn})
    for path in ("/auth/config", "/v1/users/me/passkeys", "/"):
        assert _renewed(client.get(path).headers.multi_items()), path
    for path in ("/assets/index-XGlNw2dg.js", "/assets/favicon.png", "/kws-assets/encoder/tokens.txt",
                 "/ui-kit/kit.js", "/boot.js", "/logo.png"):
        r = client.get(path)
        assert r.status_code == 200 and not _renewed(r.headers.multi_items()), path


# ── the handlers' own words ─────────────────────────────────────────────────

# The middleware hides a handler's weak word, so a new one would show nowhere.
# A new word here is a decision: the decision on who may keep an answer names
# them (the two private lives are an icon's and an app release file's).
HANDLER_WORDS = {"no-store", "private, no-store", "no-cache", "no-cache, no-store, must-revalidate",
                 "private, max-age=3600", "private, max-age=300", "private, max-age=31536000, immutable"}
HANDLER_NAMES = {"IMMUTABLE_CACHE_CONTROL"}


def _is_the_field(node) -> bool:
    if not isinstance(node, ast.Constant) or not isinstance(node.value, (str, bytes)):
        return False
    text = node.value.decode("latin-1") if isinstance(node.value, bytes) else node.value
    return text.lower() == "cache-control"


def _said(tree):
    """Every value the source gives the field: a dict's, a pair's, an
    assignment's to an item, a call's second argument (``setdefault``)."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            yield from (v for k, v in zip(node.keys, node.values, strict=True) if k is not None and _is_the_field(k))
        elif isinstance(node, ast.Tuple) and len(node.elts) == 2 and _is_the_field(node.elts[0]):
            yield node.elts[1]
        elif isinstance(node, ast.Assign):
            yield from (node.value for t in node.targets if isinstance(t, ast.Subscript) and _is_the_field(t.slice))
        elif isinstance(node, ast.Call) and len(node.args) >= 2 and _is_the_field(node.args[0]):
            yield node.args[1]


def test_a_handlers_word_on_caching_is_one_of_a_short_list():
    root = Path(middleware.__file__).parent
    strays, seen = [], 0
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if rel.parts[0] in ("tests", "venv") or rel.name == "middleware.py":
            continue
        for value in _said(ast.parse(path.read_text())):
            seen += 1
            if isinstance(value, ast.Constant):
                word = value.value.decode() if isinstance(value.value, bytes) else value.value
                ok = word in HANDLER_WORDS
            else:
                name = value.attr if isinstance(value, ast.Attribute) else getattr(value, "id", "")
                ok = name in HANDLER_NAMES
            if not ok:
                strays.append((str(rel), value.lineno, ast.unparse(value)))
    assert not strays, strays
    assert seen > 15


def test_the_scan_reads_every_form_of_the_field():
    source = ('h = {"Cache-Control": "a"}\nh["cache-control"] = "b"\nh.setdefault("Cache-Control", "c")\n'
              'p = (b"cache-control", b"d")\n')
    assert sorted(str(ast.literal_eval(v)) for v in _said(ast.parse(source))) == ["a", "b", "b'd'", "c"]


def test_a_response_object_is_stamped_through_the_real_response_class():
    """The stamp works on what Starlette's own responses send."""
    mini = FastAPI()
    middleware.register_middlewares(mini)

    @mini.get("/v1/x")
    async def _x():
        return Response(b"x", headers={"Cache-Control": "public, s-maxage=9", "CDN-Cache-Control": "max-age=9"})
    r = TestClient(mini).get("/v1/x")
    assert rule_of(r.headers.multi_items()) == KEEP_NOTHING and "cdn-cache-control" not in r.headers
