"""Dashboard SPA catch-all: /ui-kit/* serving contract.

/ui-kit/* files are the only subresources sandboxed display_ui artifact
iframes may load (kit JS/CSS/fonts, built into dashboard/dist/ui-kit/).
Unlike every other dist path, a MISS must be a loud 404 — the generic SPA
fallback would serve index.html with HTTP 200, and a <script src> pointing at
a mis-copied kit file would then silently load HTML-as-JS (SyntaxError, no
signal). These tests pin that guard plus the untouched fallback behavior.
"""

from __future__ import annotations

import gzip

import pytest
from fastapi.testclient import TestClient

KIT_JS = b"/* echarts */ var echarts = {};\n" * 64


@pytest.fixture
def dist(tmp_path, monkeypatch):
    """A fake dashboard dist tree with a kit file, wired into config."""
    import config

    (tmp_path / "index.html").write_text("<!doctype html><title>spa</title>")
    # app.py mounts /assets from DASHBOARD_DIST at import time (check_dir)
    (tmp_path / "assets").mkdir()
    kit = tmp_path / "ui-kit"
    (kit / "fonts").mkdir(parents=True)
    (kit / "otodock-tokens.css").write_text(":root { --p-bg: #FAF9F9; }")
    (kit / "fonts" / "comfortaa-latin-400-normal.woff2").write_bytes(b"wOF2fake")
    # The build writes a gzip sibling next to the kit JS (static_assets.py).
    (kit / "echarts.min.js").write_bytes(KIT_JS)
    (kit / "echarts.min.js.gz").write_bytes(gzip.compress(KIT_JS))
    monkeypatch.setattr(config, "DASHBOARD_ENABLED", True)
    monkeypatch.setattr(config, "DASHBOARD_DIST", tmp_path)
    return tmp_path


@pytest.fixture
def client(dist):
    from app import app

    return TestClient(app)


def test_ui_kit_real_file_served(client):
    r = client.get("/ui-kit/otodock-tokens.css")
    assert r.status_code == 200
    assert r.text == ":root { --p-bg: #FAF9F9; }"
    assert r.headers["content-type"].startswith("text/css")
    # Artifact iframes fetch from an OPAQUE origin, and @font-face requests
    # are CORS-mode — kit files must carry ACAO or fonts silently fall back.
    assert r.headers["access-control-allow-origin"] == "*"


def test_ui_kit_nested_file_served(client):
    r = client.get("/ui-kit/fonts/comfortaa-latin-400-normal.woff2")
    assert r.status_code == 200
    assert r.content == b"wOF2fake"
    assert r.headers["access-control-allow-origin"] == "*"


def test_non_kit_dist_files_get_no_cors_header(client):
    r = client.get("/index.html")
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


def test_loose_dist_files_revalidate_on_every_load(client, dist):
    # public/ files keep their names across releases (the wake-word worker):
    # without an explicit policy a browser applies heuristic freshness and
    # keeps running the old file after the page reloaded onto a new build.
    (dist / "wake-word-worker.js").write_text("self.onmessage = () => {}")
    r = client.get("/wake-word-worker.js")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, no-cache"
    assert "etag" in r.headers


def test_the_boot_script_answers_a_revalidation_with_304(client, dist):
    """``/boot.js`` loads before every first paint: a cold start sends the
    ETag it holds and gets a 304, not the script again."""
    (dist / "boot.js").write_text("document.documentElement.dataset.boot = '1'\n")
    first = client.get("/boot.js")
    assert first.status_code == 200 and first.headers["cache-control"] == "private, no-cache"
    again = client.get("/boot.js", headers={"if-none-match": first.headers["etag"]})
    assert again.status_code == 304
    assert again.headers["cache-control"] == "private, no-cache"
    (dist / "boot.js").write_text("document.documentElement.dataset.boot = 'two'\n")
    changed = client.get("/boot.js", headers={"if-none-match": first.headers["etag"]})
    assert changed.status_code == 200 and "two" in changed.text


def test_ui_kit_miss_is_404_not_index(client):
    r = client.get("/ui-kit/missing.min.js")
    assert r.status_code == 404
    assert "spa" not in r.text  # never the index.html fallback


def test_ui_kit_compressed_sibling_served_with_cors(client):
    r = client.get("/ui-kit/echarts.min.js", headers={"accept-encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers["content-encoding"] == "gzip"
    assert r.content == KIT_JS  # httpx decoded the sibling back to the source
    assert r.headers["content-type"].startswith("text/javascript")
    assert r.headers["access-control-allow-origin"] == "*"
    assert r.headers["vary"].lower() == "accept-encoding"
    # Kit names are stable across releases: revalidated on every load through
    # the ETag, never immutable and never left to heuristic freshness (the
    # share host's runtime is a kit file).
    assert r.headers["cache-control"] == "no-cache"


def test_ui_kit_identity_when_not_accepted(client):
    r = client.get("/ui-kit/echarts.min.js", headers={"accept-encoding": "identity"})
    assert r.status_code == 200
    assert "content-encoding" not in r.headers
    assert r.content == KIT_JS


def test_ui_kit_304_keeps_cors_header(client):
    first = client.get("/ui-kit/echarts.min.js", headers={"accept-encoding": "identity"})
    r = client.get("/ui-kit/echarts.min.js", headers={
        "accept-encoding": "identity", "if-none-match": first.headers["etag"]})
    assert r.status_code == 304
    # A font revalidation from the opaque-origin iframe is a CORS request
    # too: the 304 must carry the header, not rely on cache freshening.
    assert r.headers["access-control-allow-origin"] == "*"


def test_ui_kit_traversal_escape_is_404(client):
    # uvicorn percent-decodes scope['path'] before routing, so dot-segments
    # reach the handler literally. A path escaping dist resolves to None in
    # _safe_dashboard_file and must hit the ui-kit 404 guard — without it,
    # this fell through to index.html with 200.
    r = client.get("/ui-kit/%2e%2e/%2e%2e/whatever.js")
    assert r.status_code == 404


def test_spa_fallback_unaffected(client):
    r = client.get("/chat/some-agent/some-chat-id")
    assert r.status_code == 200
    assert "spa" in r.text
    assert "no-store" in r.headers["cache-control"]



def test_an_address_past_the_doors_length_is_refused_before_routing(client):
    from middleware import _PATH_MAX_CHARS
    r = client.get("/" + "a" * _PATH_MAX_CHARS)
    assert r.status_code == 414 and r.json() == {"detail": "This address is too long."}
    assert client.get("/" + "a" * (_PATH_MAX_CHARS - 1)).status_code == 200


def _status_of(path: str, query: bytes = b"") -> int:
    """One GET through the app as the server hands it over: the decoded path,
    its escaped bytes as the raw path (httpx sends no address this long), and
    the query as it came."""
    import asyncio
    import urllib.parse

    from app import app
    sent: list = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": path, "raw_path": urllib.parse.quote(path).encode(), "query_string": query, "root_path": "",
             "headers": [(b"host", b"testserver")], "client": ("127.0.0.1", 50000), "server": ("testserver", 80)}
    asyncio.run(app(scope, receive, send))
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


def test_the_door_counts_the_characters_of_the_address(dist):
    from middleware import _PATH_MAX_CHARS
    letters = "/" + "α" * (_PATH_MAX_CHARS - 1)
    assert len(letters) == _PATH_MAX_CHARS < len(letters.encode())
    assert _status_of(letters) == 200
    assert _status_of(letters + "α") == 414


def _deepest_document() -> tuple[str, str, int]:
    """The deepest file a system holds, folders named in Greek: its WOPI id,
    and the token and the time an editor of it carries."""
    from api.media.wopi_access import create_wopi_token
    from api.media.wopi_bases import encode_wopi_id
    agents_dir, name, folder = "/opt/otodock/agents", "Έγγραφο συνάντησης.docx", "Α" * 127
    rel = "personal-assistant/users/alice/workspace/"
    while len(f"{agents_dir}/{rel}{folder}/{name}".encode()) <= 4095:
        rel += folder + "/"
    rel += name
    token, exp_ms = create_wopi_token(rel, "u-" + "1" * 34, "Δημήτρης Παπαδόπουλος", "edit", "personal-assistant",
                                      display_name=name, chat_id="c" * 36, generation=10 ** 19,
                                      sign_in=("s" * 36, 1_800_000_000))
    return encode_wopi_id(rel, generation=10 ** 19), token, exp_ms


def _longest_office_address() -> str:
    """The office editor's download of the deepest document, as its client
    asks it: the WOPI source, with the file's id and its token, in the path."""
    import urllib.parse
    file_id, token, exp_ms = _deepest_document()
    src = f"https://otodock.example.com/wopi/files/{file_id}?access_token={token}&access_token_ttl={exp_ms}"
    return "/collabora/cool/" + urllib.parse.quote(src, safe="") + "/download/" + "d" * 40


def test_the_office_editors_longest_address_passes_the_door(client):
    import urllib.parse

    from middleware import _PATH_MAX_CHARS
    address = _longest_office_address()
    assert 8 * 1024 < len(address) < _PATH_MAX_CHARS
    assert client.get(address).status_code != 414
    # The editor asks the WOPI routes with the token in the query.
    file_id, token, exp_ms = _deepest_document()
    for path in (f"/wopi/files/{file_id}", f"/wopi/files/{file_id}/contents"):
        query = f"access_token={urllib.parse.quote(token, safe='')}&access_token_ttl={exp_ms}".encode()
        assert 16 * 1024 < len(path) + len(query) < _PATH_MAX_CHARS
        assert _status_of(path, query) != 414


def test_the_door_counts_the_query_with_the_path(dist):
    from middleware import _PATH_MAX_CHARS
    at_the_bound = b"q=" + b"a" * (_PATH_MAX_CHARS - 3)
    assert len("/") + len(at_the_bound) == _PATH_MAX_CHARS
    assert _status_of("/", at_the_bound) == 200
    assert _status_of("/", at_the_bound + b"a") == 414


def test_a_page_path_of_the_holds_length_is_looked_up(dist):
    import app as app_module
    folder = dist / "ui-kit"
    while len(str(folder.relative_to(dist))) < app_module._PAGE_PATH_MAX_CHARS - 260:
        folder = folder / ("d" * 200)
    folder.mkdir(parents=True)
    rel = str(folder.relative_to(dist)) + "/"
    rel += "f" * (app_module._PAGE_PATH_MAX_CHARS - len(rel) - 4) + ".css"
    assert len(rel) == app_module._PAGE_PATH_MAX_CHARS
    (dist / rel).write_text(":root {}")
    assert app_module._safe_dashboard_file(rel) == (dist / rel).resolve()


def test_a_page_path_no_file_of_the_build_has_is_never_resolved(dist, monkeypatch):
    import pathlib

    import app as app_module
    resolved: list = []
    real = pathlib.Path.resolve

    def resolve(self, *a, **k):
        resolved.append(str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "resolve", resolve)
    for path in ("a" * (app_module._PAGE_PATH_MAX_CHARS + 1), "ui-kit/\x00otodock-tokens.css"):
        resolved.clear()
        assert app_module._safe_dashboard_file(path) is None
        assert resolved == []
    assert app_module._safe_dashboard_file("ui-kit/otodock-tokens.css") == (dist / "ui-kit" / "otodock-tokens.css").resolve()


def test_a_page_name_no_system_opens_answers_the_page(client):
    for path in ("/" + "a" * 300, "/ui-kit/" + "b" * 300 + ".css"):
        r = client.get(path)
        assert r.status_code in (200, 404), (path[:20], r.status_code)


@pytest.mark.asyncio
async def test_the_page_routes_resolve_off_the_loops_thread(dist, monkeypatch):
    import threading

    import app as app_module
    loop_thread, ran_on = threading.get_ident(), []
    real = app_module._safe_dashboard_file

    def spy(path):
        ran_on.append(threading.get_ident())
        return real(path)

    import config
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "")
    monkeypatch.setattr(app_module, "_safe_dashboard_file", spy)
    from types import SimpleNamespace

    from starlette.datastructures import Headers
    await app_module.spa_catchall("ui-kit/otodock-tokens.css", SimpleNamespace(headers=Headers()))
    await app_module.dashboard_legacy_redirect("ui-kit/otodock-tokens.css")
    assert len(ran_on) == 2 and loop_thread not in ran_on
