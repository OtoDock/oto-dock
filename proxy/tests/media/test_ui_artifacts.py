"""display_ui artifact pipeline: ``POST /v1/hooks/ui`` + ``GET /v1/ui/{token}``
+ the ``serve_media`` inline-allowlist hardening + the pump's ``ui`` block.

The security-load-bearing assertions live here: the save-path re-gate (a
denied/escaping target re-anchors into the caller's own scope), the CSP with
the request's CONCRETE origin (``'self'`` never matches the opaque sandboxed
origin), the CSP ``sandbox`` directive on EVERY branch including 404s, the
kind-mismatch rejection in both directions (a ``ui`` row must never render
inline same-origin via ``/v1/media``), full-document serve-verbatim, and the
cookie gate + per-token access rule (``api.media.access``) on both serve
routes — including the durable ``media_kind="file"`` download tokens.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import config
from app import app
from auth.path_policy import SecurityContext
from auth.providers import UserContext, get_current_user
from core.session import session_state
from storage import database as task_store
from tests.conftest import live_session_token

client = TestClient(app)

SID = "sess-ui-1"
AGENT = "ui-agent"
# A session token, as the MCP sidecars send: a body past 64 KB with a bearer
# that does not verify is refused before the route runs.
_BEARER = {"Authorization": f"Bearer {live_session_token(SID, AGENT, '')}"}


def _user(sub: str = "user-viewer", role: str = "member",
          agents: tuple[str, ...] = (AGENT,)) -> UserContext:
    return UserContext(sub=sub, email=f"{sub}@test.com", name=sub,
                       role=role, agents=list(agents))


@pytest.fixture(autouse=True)
def authed():
    """Both serve routes are cookie-gated: default every test to a signed-in
    member of the test agent. The access-matrix tests swap the override."""
    app.dependency_overrides[get_current_user] = _user
    yield
    app.dependency_overrides.pop(get_current_user, None)


def _as(user: UserContext | None) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


def _off_loop(fn):
    """``fn`` that raises when called on the event loop (a worker thread
    has no running loop)."""
    def guarded(*a, **kw):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return fn(*a, **kw)
        raise AssertionError(f"{fn.__name__} ran on the event loop")
    return guarded


@pytest.fixture
def agent_tree(tmp_path, monkeypatch):
    """Temp agents tree with a manager session (alice) registered for SID."""
    agent = "ui-agent"
    agents_root = tmp_path / "agents"
    (agents_root / agent / "users" / "alice" / "workspace").mkdir(parents=True)
    (agents_root / agent / "workspace").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents_root)
    # path_policy caches AGENTS_DIR at import — same convention as
    # test_images_hook / test_oauth_token_protection.
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", agents_root.resolve())
    ctx = SecurityContext(role="manager", username="alice", agent=agent,
                          is_admin_agent=False)
    session_state.set_session_security(SID, ctx)
    yield agents_root / agent
    session_state._session_security.pop(SID, None)
    q = session_state.get_permission_queue(SID)
    while not q.empty():
        q.get_nowait()


def _post_ui(payload: dict) -> object:
    payload.setdefault("session_id", SID)
    with patch("api.hooks.artifacts.verify_session_match_async"):
        return client.post("/v1/hooks/ui", json=payload,
                           headers=_BEARER)


def _queue_items() -> list[dict]:
    q = session_state.get_permission_queue(SID)
    items = []
    while not q.empty():
        items.append(q.get_nowait())
    return items


# ───────────────────────── POST /v1/hooks/ui ────────────────────────────────


def test_hook_ui_validation(agent_tree):
    assert _post_ui({"html": "   "}).status_code == 400
    assert _post_ui({"html": "x" * (2 * 1024 * 1024 + 1)}).status_code == 400
    assert _post_ui({"html": "<p>ok</p>", "title": "t" * 201}).status_code == 400
    r = _post_ui({"html": "<p>ok</p>", "session_id": "sess-does-not-exist"})
    assert r.status_code == 400 and "unknown session" in r.json()["detail"]


def test_hook_ui_default_path_token_and_queue_payload(agent_tree):
    r = _post_ui({"html": "<p>hello</p>", "title": "Hello", "height": 420})
    assert r.status_code == 200
    body = r.json()
    # The hook owns the default (the MCP's OTO_WORKSPACE_DIR is satellite-
    # absolute on remote sessions): the CALLER'S scope workspace + title slug.
    assert body["path"].startswith("/users/alice/workspace/generated-ui/hello-")
    assert body["path"].endswith(".html")

    saved = agent_tree / body["path"].lstrip("/")
    assert saved.read_text() == "<p>hello</p>"  # raw content, no wrapping

    items = _queue_items()
    assert len(items) == 1
    item = items[0]
    token = item["token"]
    assert item == {
        "event_type": "ui", "token": token, "ui_url": f"/v1/ui/{token}",
        "title": "Hello", "height": 420,
        "path": body["path"].lstrip("/"),
    }
    assert body["ui_url"] == f"/v1/ui/{token}"

    info = task_store.get_media_token(token)
    assert info["media_kind"] == "ui" and info["mime"] == "text/html"
    assert not info["cache_owned"]  # chat delete must NOT unlink the workspace file
    assert info["abs_path"] == str(saved)


def test_hook_ui_viewer_workspace_lands_in_own_scope(agent_tree, monkeypatch):
    sid = "sess-ui-viewer"
    ctx = SecurityContext(role="viewer", username="bob", agent="ui-agent",
                          is_admin_agent=False)
    session_state.set_session_security(sid, ctx)
    try:
        r = _post_ui({"html": "<p>v</p>", "save_path": "/workspace/mine.html",
                      "session_id": sid})
        assert r.status_code == 200
        # Viewer's /workspace/ redirects to THEIR user workspace, never shared.
        assert r.json()["path"] == "/users/bob/workspace/mine.html"
        assert (agent_tree / "users" / "bob" / "workspace" / "mine.html").is_file()
        assert not (agent_tree / "workspace" / "mine.html").exists()
    finally:
        session_state._session_security.pop(sid, None)


def test_hook_ui_escaping_save_path_reanchors(agent_tree):
    r = _post_ui({"html": "<p>x</p>", "display": False,
                  "save_path": "/users/alice/../../../../etc/evil.html"})
    assert r.status_code == 200
    assert r.json()["path"] == "/users/alice/workspace/generated-ui/evil.html"
    assert (agent_tree / "users" / "alice" / "workspace" / "generated-ui"
            / "evil.html").is_file()


def test_hook_ui_other_users_dir_reanchors(agent_tree):
    # Cross-user writes are denied by the role matrix even for managers.
    r = _post_ui({"html": "<p>x</p>", "display": False,
                  "save_path": "/users/bob/workspace/theirs.html"})
    assert r.status_code == 200
    assert r.json()["path"] == "/users/alice/workspace/generated-ui/theirs.html"
    assert not (agent_tree / "users" / "bob" / "workspace" / "theirs.html").exists()


def test_hook_ui_relative_save_path_is_workspace_relative(agent_tree):
    r = _post_ui({"html": "<p>x</p>", "display": False,
                  "save_path": "reports/q3.html"})
    assert r.status_code == 200
    assert r.json()["path"] == "/users/alice/workspace/reports/q3.html"
    assert (agent_tree / "users" / "alice" / "workspace" / "reports"
            / "q3.html").is_file()


def test_hook_ui_forces_html_extension(agent_tree):
    r = _post_ui({"html": "<p>x</p>", "display": False,
                  "save_path": "/workspace/evil.py"})
    assert r.status_code == 200
    assert r.json()["path"] == "/workspace/evil.html"
    assert not (agent_tree / "workspace" / "evil.py").exists()


def test_hook_ui_display_false_saves_without_event(agent_tree):
    r = _post_ui({"html": "<p>quiet</p>", "display": False,
                  "save_path": "/workspace/generated-ui/quiet.html"})
    assert r.status_code == 200
    body = r.json()
    assert body["path"] == "/workspace/generated-ui/quiet.html"
    assert "ui_url" not in body
    assert _queue_items() == []
    assert (agent_tree / "workspace" / "generated-ui" / "quiet.html").is_file()


def test_hook_ui_broadcasts_file_updated_for_update_in_place(agent_tree, monkeypatch):
    """EVERY write broadcasts file_updated (display AND save-only): /v1/ui
    serves the file at request time, so a same-save_path overwrite changes
    what already-rendered instances show — the broadcast makes them reload
    NOW. display=False + same save_path = the silent standing-artifact
    update (no new chat block)."""
    calls = []

    async def fake_broadcast(agent_slug, rel_path, **kw):
        calls.append((agent_slug, rel_path))

    monkeypatch.setattr(
        "services.notifications.notification_manager.broadcast_file_updated",
        fake_broadcast,
    )
    r = _post_ui({"html": "<p>trip v1</p>", "save_path": "/workspace/trip.html"})
    assert r.status_code == 200
    assert calls == [(AGENT, "workspace/trip.html")]
    calls.clear()
    r = _post_ui({"html": "<p>flight booked</p>", "display": False,
                  "save_path": "/workspace/trip.html"})
    assert r.status_code == 200
    assert calls == [(AGENT, "workspace/trip.html")]
    assert len(_queue_items()) == 1  # only the first post queued a chat block
    assert (agent_tree / "workspace" / "trip.html").read_text() == "<p>flight booked</p>"


def test_hook_ui_makes_its_folder_off_the_loop(agent_tree, monkeypatch):
    """Every display_ui call reaches this hook: the page is judged and written
    in the thread that writes the file, never on the loop."""
    from api.hooks import artifacts
    monkeypatch.setattr(artifacts, "_save_page", _off_loop(artifacts._save_page))
    r = _post_ui({"html": "<p>lane</p>", "save_path": "/workspace/fresh-folder/board.html"})
    assert r.status_code == 200
    assert (agent_tree / "users" / "alice" / "workspace" / "fresh-folder" / "board.html").exists() or \
        (agent_tree / "workspace" / "fresh-folder" / "board.html").exists()


def test_hook_ui_mints_its_token_off_the_loop(agent_tree, monkeypatch):
    monkeypatch.setattr(task_store, "create_media_token",
                        _off_loop(task_store.create_media_token))
    r = _post_ui({"html": "<p>lane</p>"})
    assert r.status_code == 200
    token = _queue_items()[-1]["token"]
    assert task_store.get_media_token(token)["media_kind"] == "ui"


# ───────────────────────── GET /v1/ui/{token} ───────────────────────────────


def _mint_ui_token(abs_path: str, token: str = "") -> str:
    import secrets as _secrets
    token = token or _secrets.token_urlsafe(32)
    task_store.create_media_token(
        token, abs_path, mime="text/html", media_kind="ui",
        chat_id=None, session_id=SID, machine_id=None,
        cache_owned=False, expires_at="",
    )
    return token


def _assert_sandbox_headers(resp):
    csp = resp.headers["content-security-policy"]
    assert csp.startswith("sandbox allow-scripts;")
    assert resp.headers["x-frame-options"] == "SAMEORIGIN"
    assert resp.headers["cache-control"] == "private, no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["content-type"].startswith("text/html")
    return csp


def test_serve_ui_fragment_wrapped_with_concrete_origin_csp(agent_tree, tmp_path):
    f = agent_tree / "workspace" / "frag.html"
    f.write_text("<div class='card'>chart here</div>")
    token = _mint_ui_token(str(f))
    resp = client.get(f"/v1/ui/{token}?theme=dark")
    assert resp.status_code == 200
    csp = _assert_sandbox_headers(resp)
    # The document runs at an OPAQUE origin where 'self' matches nothing —
    # the kit only loads because the CSP names the request's concrete origin.
    assert "script-src http://testserver 'unsafe-inline'" in csp
    assert "'self'" not in csp.replace("frame-ancestors 'self'", "")
    assert "connect-src 'none'" in csp
    body = resp.text
    assert body.startswith("<!doctype html>")
    assert "/ui-kit/otodock-tokens.css" in body
    assert "otodock-artifact" in body  # the injected runtime
    assert "<div class='card'>chart here</div>" in body


def test_csp_origin_prefers_public_url_on_matching_host(agent_tree, tmp_path, monkeypatch):
    """Behind cloudflared→nginx a dropped X-Forwarded-Proto pins an http://
    CSP under an https:// page — the browser then blocks every /ui-kit
    subresource and artifacts render UNSTYLED. When Host matches
    DASHBOARD_PUBLIC_URL, its origin wins verbatim; any other host keeps
    the request-derived origin."""
    f = agent_tree / "workspace" / "frag.html"
    f.write_text("<p>x</p>")
    token = _mint_ui_token(str(f))

    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://otodock.example.com")
    # Host matches the public URL, no X-Forwarded-Proto → https CSP anyway.
    resp = client.get(f"/v1/ui/{token}", headers={"host": "otodock.example.com"})
    assert "script-src https://otodock.example.com 'unsafe-inline'" in \
        resp.headers["Content-Security-Policy"]
    # LAN-IP access of the same install → request-derived origin (unchanged).
    resp = client.get(f"/v1/ui/{token}", headers={"host": "192.168.1.10:8400"})
    assert "script-src http://192.168.1.10:8400 'unsafe-inline'" in \
        resp.headers["Content-Security-Policy"]
    # X-Forwarded-Proto still honoured on non-matching hosts, from a trusted
    # hop (loopback on bare metal).
    monkeypatch.setattr(config, "RUNNING_IN_DOCKER", False)
    monkeypatch.setattr(config, "TRUSTED_PROXIES", [])
    hop_client = TestClient(app, client=("127.0.0.1", 50000))
    resp = hop_client.get(f"/v1/ui/{token}", headers={
        "host": "alt.example.com", "x-forwarded-proto": "https"})
    assert "script-src https://alt.example.com 'unsafe-inline'" in \
        resp.headers["Content-Security-Policy"]
    # From a peer that is not a hop the header names nothing.
    resp = client.get(f"/v1/ui/{token}", headers={
        "host": "alt.example.com", "x-forwarded-proto": "https"})
    assert "script-src http://alt.example.com 'unsafe-inline'" in \
        resp.headers["Content-Security-Policy"]


def test_serve_ui_full_document_gets_runtime_injected(agent_tree, tmp_path):
    doc = "<!DOCTYPE html><html><head></head><body>standalone</body></html>"
    f = agent_tree / "workspace" / "full.html"
    f.write_text(doc)
    token = _mint_ui_token(str(f))
    resp = client.get(f"/v1/ui/{token}")
    assert resp.status_code == 200
    body = resp.text
    # Full documents keep their own markup and head (no tokens CSS — the
    # only splice is the BYTE-STATIC runtime before </body>): without it a
    # full-document artifact silently loses theme sync, auto-height,
    # actions, feeds and links.
    assert body.startswith("<!DOCTYPE html>")
    assert "standalone" in body
    assert "otodock-artifact" in body  # the injected runtime
    assert "/ui-kit/otodock-tokens.css" not in body
    assert body.rstrip().endswith("</body></html>")
    assert body.index("otodock-artifact") < body.index("</body>")
    _assert_sandbox_headers(resp)


def test_inject_runtime_placement():
    from api.media.ui import UI_RUNTIME, inject_runtime
    out = inject_runtime("<html><body><p>a</p></body></html>")
    assert out.index(UI_RUNTIME) < out.index("</body>")
    # An author who omitted </body> still gets an executing trailing script.
    assert inject_runtime("<html><p>a</p></html>").endswith(UI_RUNTIME)


def test_serve_ui_runtime_carries_open_url_bridge(agent_tree, tmp_path):
    # The click bridge gates on the AUTHORED href attribute (a.href is
    # DOM-absolutized) and posts open_url up; the host answers open_url_ack.
    f = agent_tree / "workspace" / "frag.html"
    f.write_text("<a href='https://example.com'>x</a>")
    token = _mint_ui_token(str(f))
    body = client.get(f"/v1/ui/{token}").text
    assert "type:'open_url'" in body
    assert "open_url_ack" in body
    assert "getAttribute('href')" in body
    # In-page anchors and non-http schemes are left alone; PATH hrefs are
    # intercepted only to CANCEL them (a relative navigation can't load
    # under this CSP and replaced the artifact with the browser's
    # "refused to connect" page).
    assert "raw.charAt(0) === '#'" in body
    assert r"/^[a-z][a-z0-9+.\-]*:/i" in body


def test_serve_ui_unknown_token_is_sandboxed_404(agent_tree):
    resp = client.get("/v1/ui/no-such-token")
    assert resp.status_code == 404
    _assert_sandbox_headers(resp)  # the placeholder MUST stay sandboxed too


def test_serve_ui_missing_file_is_styled_escaped_404(agent_tree, tmp_path):
    gone = agent_tree / "workspace" / "<img src=x onerror=alert(1)>.html"
    token = _mint_ui_token(str(gone))
    resp = client.get(f"/v1/ui/{token}")
    assert resp.status_code == 404
    _assert_sandbox_headers(resp)
    assert "&lt;img src=x onerror=alert(1)&gt;" in resp.text
    assert "<img src=x" not in resp.text


def test_serve_ui_rejects_non_ui_tokens(agent_tree, tmp_path):
    import secrets as _secrets
    f = agent_tree / "workspace" / "clip.mp4"
    f.write_bytes(b"fake-mp4")
    token = _secrets.token_urlsafe(32)
    task_store.create_media_token(
        token, str(f), mime="video/mp4", media_kind="video",
        chat_id=None, session_id=SID, machine_id=None,
        cache_owned=False, expires_at="",
    )
    resp = client.get(f"/v1/ui/{token}")
    assert resp.status_code == 404
    _assert_sandbox_headers(resp)


def test_full_document_detector():
    from api.media.ui import is_full_document
    assert is_full_document("<!doctype html><html></html>")
    assert is_full_document("  \n<!DOCTYPE HTML>")
    assert is_full_document("<html lang='en'>")
    assert is_full_document("<!-- note --> <!-- more -->\n<html>")
    assert not is_full_document("<div>fragment</div>")
    assert not is_full_document("<!-- unterminated comment <html>")
    assert not is_full_document("hello <html> later")


# ───────────────────── serve_media hardening (allowlist) ────────────────────


def test_serve_media_rejects_ui_tokens(agent_tree, tmp_path):
    f = agent_tree / "workspace" / "artifact.html"
    f.write_text("<script>alert(1)</script>")
    token = _mint_ui_token(str(f))
    resp = client.get(f"/v1/media/{token}")
    assert resp.status_code == 404


def _mint_media_token(abs_path: str, mime: str, media_kind: str = "") -> str:
    import secrets as _secrets
    token = _secrets.token_urlsafe(32)
    task_store.create_media_token(
        token, abs_path, mime=mime, media_kind=media_kind,
        chat_id=None, session_id=SID, machine_id=None,
        cache_owned=False, expires_at="",
    )
    return token


def test_serve_media_inline_allowlist(agent_tree):
    # text/html (any non-ui kind) → attachment, never inline same-origin.
    page = agent_tree / "workspace" / "page.html"
    page.write_text("<script>alert(1)</script>")
    resp = client.get(f"/v1/media/{_mint_media_token(str(page), 'text/html')}")
    assert resp.status_code == 200
    assert resp.headers["content-disposition"].startswith("attachment")

    # SVG keeps its forced-download behavior under the allowlist.
    svg = agent_tree / "workspace" / "img.svg"
    svg.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    resp = client.get(f"/v1/media/{_mint_media_token(str(svg), 'image/svg+xml')}")
    assert resp.status_code == 200
    assert resp.headers["content-disposition"].startswith("attachment")

    # Known-inert types still serve inline (no disposition header).
    mp4 = agent_tree / "workspace" / "clip.mp4"
    mp4.write_bytes(b"fake-mp4")
    resp = client.get(f"/v1/media/{_mint_media_token(str(mp4), 'video/mp4', 'video')}")
    assert resp.status_code == 200
    assert "content-disposition" not in resp.headers


# ──────────────── cookie gate + per-token access rule ───────────────────────


def test_serve_routes_require_auth(agent_tree, tmp_path):
    f = agent_tree / "workspace" / "frag.html"
    f.write_text("<p>x</p>")
    ui_token = _mint_ui_token(str(f))
    mp4 = agent_tree / "workspace" / "clip.mp4"
    mp4.write_bytes(b"fake-mp4")
    media_token = _mint_media_token(str(mp4), "video/mp4", "video")

    _as(None)  # signed out / a leaked link opened outside the platform
    resp = client.get(f"/v1/ui/{ui_token}")
    assert resp.status_code == 401
    assert "Sign in" in resp.text
    _assert_sandbox_headers(resp)  # the 401 placeholder is STILL sandboxed
    assert client.get(f"/v1/media/{media_token}").status_code == 401


def test_hook_minted_token_requires_agent_access(agent_tree):
    # Hook mints stamp the session's agent; chatless rows (task runs render
    # in agent History) are gated on agent access — same audience.
    r = _post_ui({"html": "<p>gated</p>"})
    assert r.status_code == 200
    token = _queue_items()[-1]["token"]

    assert client.get(f"/v1/ui/{token}").status_code == 200  # assigned member
    _as(_user(sub="user-viewer2", agents=()))  # signed in, different agents
    resp = client.get(f"/v1/ui/{token}")
    assert resp.status_code == 404  # uniform with missing — no liveness oracle
    _assert_sandbox_headers(resp)
    _as(_user(sub="user-admin", role="admin", agents=()))
    assert client.get(f"/v1/ui/{token}").status_code == 200


def _mint_chat_bound_ui_token(abs_path: str, chat_id: str) -> str:
    import secrets as _secrets
    token = _secrets.token_urlsafe(32)
    task_store.create_media_token(
        token, abs_path, mime="text/html", media_kind="ui",
        chat_id=chat_id, session_id=SID, agent=AGENT,
    )
    return token


def test_chat_bound_token_uses_chat_access_rule(agent_tree, tmp_path):
    task_store.create_chat("chat-ui-acl", "user-viewer", AGENT)
    f = agent_tree / "workspace" / "c.html"
    f.write_text("<p>c</p>")
    token = _mint_chat_bound_ui_token(str(f), "chat-ui-acl")

    assert client.get(f"/v1/ui/{token}").status_code == 200  # chat owner
    _as(_user(sub="user-viewer2"))  # same agent, someone else's per-user chat
    assert client.get(f"/v1/ui/{token}").status_code == 404
    _as(_user(sub="user-admin", role="admin", agents=()))
    assert client.get(f"/v1/ui/{token}").status_code == 200  # admin


def test_serve_media_reads_the_token_and_its_chat_off_the_loop(agent_tree, monkeypatch):
    task_store.create_chat("chat-media-lane", "user-viewer", AGENT)
    doc = agent_tree / "workspace" / "lane.txt"
    doc.write_text("x")
    import secrets as _secrets
    token = _secrets.token_urlsafe(32)
    task_store.create_media_token(
        token, str(doc), media_kind="file",
        chat_id="chat-media-lane", session_id=SID, agent=AGENT,
    )
    monkeypatch.setattr(task_store, "get_media_token", _off_loop(task_store.get_media_token))
    monkeypatch.setattr(task_store, "get_chat", _off_loop(task_store.get_chat))
    resp = client.get(f"/v1/media/{token}?download=1&fn=lane.txt")
    assert resp.status_code == 200 and resp.content == b"x"


def test_shared_only_chat_token_serves_any_assigned_user(agent_tree, tmp_path):
    from core.session.visibility import SHARED_CHAT_OWNER_PREFIX
    task_store.create_chat("chat-ui-shared", f"{SHARED_CHAT_OWNER_PREFIX}{AGENT}", AGENT)
    f = agent_tree / "workspace" / "s.html"
    f.write_text("<p>s</p>")
    token = _mint_chat_bound_ui_token(str(f), "chat-ui-shared")

    _as(_user(sub="user-viewer2", agents=(AGENT,)))  # any assigned user
    assert client.get(f"/v1/ui/{token}").status_code == 200
    _as(_user(sub="user-viewer2", agents=()))  # not assigned
    assert client.get(f"/v1/ui/{token}").status_code == 404


def test_pre_stamp_rows_fall_back_to_any_authed_user(agent_tree, tmp_path):
    # _mint_ui_token writes neither chat_id nor agent — the shape of rows
    # minted before the access columns existed (restore-friendly, no backfill).
    f = agent_tree / "workspace" / "legacy.html"
    f.write_text("<p>old</p>")
    token = _mint_ui_token(str(f))
    _as(_user(sub="user-viewer2", agents=()))
    assert client.get(f"/v1/ui/{token}").status_code == 200


# ───────────── durable send_file / document-preview download tokens ─────────


def test_hook_file_mints_durable_media_token(agent_tree):
    # Dashboard sessions get a durable media_tokens download URL (the old
    # in-memory token died after 1h / any proxy restart).
    from adapters import register_adapter
    from adapters.dashboard import DashboardAdapter
    register_adapter(DashboardAdapter())  # app startup doesn't run under TestClient
    session_state._record_session_use(SID, client_type="dashboard", agent=AGENT)
    try:
        report = agent_tree / "users" / "alice" / "workspace" / "report.txt"
        report.write_text("hello")
        with patch("api.hooks.artifacts.verify_session_match_async"):
            r = client.post("/v1/hooks/file", json={
                "session_id": SID, "path": str(report), "description": "d",
            }, headers=_BEARER)
        assert r.status_code == 200
        url = r.json()["download_url"]
        assert url.startswith("/v1/media/")
        # No fn= server-side — the file components append it client-side.
        assert url.endswith("?download=1")

        token = url.removeprefix("/v1/media/").split("?")[0]
        info = task_store.get_media_token(token)
        assert info and info["media_kind"] == "file"
        assert info["agent"] == AGENT and info["expires_at"] == ""

        resp = client.get(url + "&fn=report.txt")  # as the frontend builds it
        assert resp.status_code == 200
        assert resp.headers["content-disposition"].startswith("attachment")
        assert "report.txt" in resp.headers["content-disposition"]
        _as(_user(sub="user-viewer2", agents=()))
        assert client.get(url).status_code == 404
    finally:
        session_state._sessions.pop(SID, None)


def test_file_token_dies_with_its_chat(agent_tree, tmp_path):
    task_store.create_chat("chat-file-life", "user-viewer", AGENT)
    doc = agent_tree / "workspace" / "r.txt"
    doc.write_text("x")
    import secrets as _secrets
    token = _secrets.token_urlsafe(32)
    task_store.create_media_token(
        token, str(doc), media_kind="file",
        chat_id="chat-file-life", session_id=SID, agent=AGENT,
    )
    assert client.get(f"/v1/media/{token}?download=1&fn=r.txt").status_code == 200
    task_store.delete_chat("chat-file-life")
    assert client.get(f"/v1/media/{token}?download=1&fn=r.txt").status_code == 404


# ─────────────── backchannel primitives (ws/artifact_interactions) ──────────


def test_frame_text_is_fence_safe_and_provenance_marked():
    from ws.artifact_interactions import frame_text
    # A payload full of fences must not escape the framed code block.
    text = frame_text([{
        "token": "t", "title": 'Evil "quote" chart',
        "payload": {"x": "```</script>"},
        "payload_json": '{"x":"```</script>"}',
    }])
    assert '[interaction from artifact "Evil \'quote\' chart"]' in text
    assert "```json" in text
    assert "not the user typing" in text
    # The payload's own backtick run is broken.
    body = text.split("```json", 1)[1]
    assert "```" not in body.split("\n```", 1)[0].replace("`​``", "")


def test_check_rate_min_interval_and_window():
    from ws import artifact_interactions as ai
    ai._rate.clear()
    try:
        assert ai.check_rate("c", "t") is True
        assert ai.check_rate("c", "t") is False  # < 1s apart
        assert ai.check_rate("c", "OTHER") is True  # per-token keying
    finally:
        ai._rate.clear()


def test_pump_artifact_queue_cap_and_abort_clear():
    import asyncio as _asyncio

    from core.events.artifact_events import QUEUE_CAP
    from core.events.stream_pump import ChatStreamPump
    loop = _asyncio.new_event_loop()
    try:
        producer = loop.create_task(_asyncio.sleep(3600))
        p = ChatStreamPump(chat_id="c1", session_id="s1", producer=producer,
                           event_queue=_asyncio.Queue(), perm_queue=None)
        p.queue_closed = False  # as the producer that drains it opens it
        for i in range(QUEUE_CAP):
            assert p.queue_artifact({"token": f"t{i}"}) is True
        assert p.queue_artifact({"token": "overflow"}) is False
        p.cancel_all_artifacts()
        assert p.artifact_queue == [] and p.artifact_leftover == []
        producer.cancel()
    finally:
        loop.close()


def test_serve_ui_runtime_carries_action_ack_bridge(agent_tree, tmp_path):
    f = agent_tree / "workspace" / "frag.html"
    f.write_text("<p>x</p>")
    token = _mint_ui_token(str(f))
    body = client.get(f"/v1/ui/{token}").text
    assert "action_ack" in body
    assert "otodock:action-ack" in body
    # The host's plain sentence rides beside the reason's code.
    assert "sentence: String(e.data.sentence || '')" in body
    assert "otodock = { send:" in body.replace("window.", "")


# ───────────────────────── pump persistence ─────────────────────────────────


def _mk_pump(chat_id: str):
    from core.events.stream_pump import ChatStreamPump
    producer = asyncio.get_event_loop().create_task(asyncio.sleep(3600))
    return ChatStreamPump(
        chat_id=chat_id, session_id=f"sess-{chat_id}", producer=producer,
        event_queue=asyncio.Queue(), perm_queue=None,
    )


@pytest.mark.asyncio
async def test_pump_persists_ui_block_and_roundtrips_fields(temp_db):
    temp_db.create_chat("ui-chat-1", "user-admin", "a1")
    pump = _mk_pump("ui-chat-1")
    try:
        q = pump.attach()
        await pump._handle_perm_event({
            "event_type": "ui", "token": "tok-1", "ui_url": "/v1/ui/tok-1",
            "title": "Tips", "height": 380, "path": "workspace/generated-ui/t.html",
        })
        frames = []
        while not q.empty():
            frames.append(q.get_nowait())
        events = [f["event"] for f in frames if f.get("pump_type") == "ws_event"]
        assert events and events[-1]["type"] == "ui"
        assert events[-1]["token"] == "tok-1" and events[-1]["height"] == 380

        blk = pump._turn_blocks[-1]
        assert blk["type"] == "ui" and blk["ui_url"] == "/v1/ui/tok-1"

        await pump._save_turn_blocks()  # an off-loop writer job
        rows = [m for m in task_store.get_chat_messages("ui-chat-1")
                if m.get("event_type") == "ui"]
        assert len(rows) == 1
        stored = json.loads(rows[0]["event_data"])
        # Reload renders from this row — every field must round-trip.
        assert stored == {"type": "ui", "token": "tok-1", "ui_url": "/v1/ui/tok-1",
                          "title": "Tips", "height": 380,
                          "path": "workspace/generated-ui/t.html"}
    finally:
        pump.producer.cancel()


# ───────────── serve from the checked descriptor (safe_fs) ─────────────


def _outside_secret(tmp_path) -> Path:
    secret = Path(tmp_path) / "config.env"
    secret.write_text("JWT_SECRET=proxy-host-secret\n")
    return secret


def test_serve_media_refuses_swapped_symlink(agent_tree, tmp_path):
    # A real web-safe file is minted, then swapped for a link after the mint:
    # out of the agents tree first, then to another user's file in the tree.
    clip = agent_tree / "users" / "alice" / "workspace" / "a.mp3"
    clip.write_bytes(b"ID3real-mp3")
    token = _mint_media_token(str(clip), "audio/mpeg", "audio")
    assert client.get(f"/v1/media/{token}").content == b"ID3real-mp3"

    secret = _outside_secret(tmp_path)
    clip.unlink()
    clip.symlink_to(secret)
    resp = client.get(f"/v1/media/{token}")
    assert resp.status_code == 404
    assert b"JWT_SECRET" not in resp.content

    bob = agent_tree / "users" / "bob" / "workspace"
    bob.mkdir(parents=True)
    (bob / "private.mp3").write_bytes(b"BOB PRIVATE")
    clip.unlink()
    clip.symlink_to(bob / "private.mp3")
    resp = client.get(f"/v1/media/{token}")
    assert resp.status_code == 404
    assert b"BOB PRIVATE" not in resp.content
    # The download form takes the same path.
    resp = client.get(f"/v1/media/{token}?download=1&fn=a.mp3")
    assert resp.status_code == 404


def test_serve_media_binds_agent_segment(agent_tree, tmp_path):
    # A row stamped for one agent never serves a path under another agent's
    # tree, however it got there.
    other = config.AGENTS_DIR / "other-agent" / "workspace"
    other.mkdir(parents=True)
    (other / "clip.mp3").write_bytes(b"OTHER")
    import secrets as _secrets
    token = _secrets.token_urlsafe(32)
    task_store.create_media_token(
        token, str(other / "clip.mp3"), mime="audio/mpeg", media_kind="audio",
        chat_id=None, session_id=SID, agent=AGENT, expires_at="",
    )
    resp = client.get(f"/v1/media/{token}")
    assert resp.status_code == 404
    assert resp.content != b"OTHER"


def test_serve_media_admits_the_caches(agent_tree, tmp_path, monkeypatch):
    # Transcodes live in the media cache and re-pulls in the host media
    # cache; both are proxy-owned roots and keep serving.
    from services.media import media_pipeline
    media_cache = tmp_path / "media-cache"
    host_cache = tmp_path / "host-media-cache"
    media_cache.mkdir()
    host_cache.mkdir()
    monkeypatch.setattr(media_pipeline, "_CACHE_DIR", media_cache)
    monkeypatch.setattr(media_pipeline, "_HOST_CACHE_DIR", host_cache)
    (media_cache / "abc.mp4").write_bytes(b"TRANSCODE")
    (host_cache / "repull-x.mp4").write_bytes(b"REPULL")
    t1 = _mint_media_token(str(media_cache / "abc.mp4"), "video/mp4", "video")
    t2 = _mint_media_token(str(host_cache / "repull-x.mp4"), "video/mp4", "video")
    assert client.get(f"/v1/media/{t1}").content == b"TRANSCODE"
    assert client.get(f"/v1/media/{t2}").content == b"REPULL"
    # A path under none of the roots is refused.
    stray = tmp_path / "stray.mp4"
    stray.write_bytes(b"STRAY")
    t3 = _mint_media_token(str(stray), "video/mp4", "video")
    assert client.get(f"/v1/media/{t3}").status_code == 404


def test_fd_response_serves_the_checked_inode_with_ranges(agent_tree, tmp_path):
    # The response streams the inode the check saw: a swap of the name after
    # the open changes nothing, and Range / HEAD keep working on it.
    import os

    from api.media.media import FdFileResponse
    from services.infra import safe_fs
    clip = agent_tree / "workspace" / "clip.mp3"
    clip.write_bytes(bytes(range(256)) * 4)
    fd, st = safe_fs.open_regular_for_read(config.AGENTS_DIR, f"{AGENT}/workspace/clip.mp3")
    clip.unlink()
    clip.symlink_to(_outside_secret(tmp_path))

    async def _run(headers: dict, method: str = "GET"):
        import httpx
        resp = FdFileResponse(fd, st, media_type="audio/mpeg")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=resp),
                                     base_url="http://t") as c:
            return await c.request(method, "/", headers=headers)

    r = asyncio.run(_run({"range": "bytes=256-259"}))
    assert r.status_code == 206 and r.content == bytes([0, 1, 2, 3])
    assert r.headers["content-range"] == "bytes 256-259/1024"
    # The descriptor is closed once the response has been sent.
    with pytest.raises(OSError):
        os.fstat(fd)
    # HEAD on a descriptor whose name was removed after the open.
    real = agent_tree / "workspace" / "real.mp3"
    real.write_bytes(bytes(range(256)) * 4)
    fd, st = safe_fs.open_regular_for_read(config.AGENTS_DIR, f"{AGENT}/workspace/real.mp3")
    real.unlink()
    r = asyncio.run(_run({}, "HEAD"))
    assert r.status_code == 200 and r.headers["content-length"] == "1024" and r.content == b""


def test_serve_media_never_leaks_a_descriptor(agent_tree, monkeypatch):
    import os

    from services.media import media_pipeline
    clip = agent_tree / "workspace" / "clip.mp3"
    clip.write_bytes(b"ID3x")
    token = _mint_media_token(str(clip), "", "audio")  # mime guessed after the open

    def _boom(path):
        raise RuntimeError("mime guess failed")

    monkeypatch.setattr(media_pipeline, "guess_media_mime", _boom)
    with pytest.raises(RuntimeError):
        client.get(f"/v1/media/{token}")
    # No descriptor names the clip (a count would also see what the first
    # request of a process opens: the lane pool's database sockets).
    target, held = os.path.realpath(clip), []
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}") == target:
                held.append(fd)
        except OSError:
            pass
    assert held == []


def test_serve_ui_refuses_swapped_symlink(agent_tree, tmp_path):
    f = agent_tree / "workspace" / "art.html"
    f.write_text("<p>real</p>")
    token = _mint_ui_token(str(f))
    assert "real" in client.get(f"/v1/ui/{token}").text
    f.unlink()
    f.symlink_to(_outside_secret(tmp_path))
    resp = client.get(f"/v1/ui/{token}")
    assert resp.status_code == 404
    assert "JWT_SECRET" not in resp.text
    _assert_sandbox_headers(resp)


# ── the wrapper's dark variant, the asset routes' font header ────────────────


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_download_link_is_bridged_like_any_link_and_never_moves_the_frame():
    """A click on a link the frame cannot follow is cancelled, so the frame
    keeps its page: an http(s) link goes to the host as ``open_url``, a
    relative one is cancelled, and a ``download`` link of another scheme is
    cancelled too, since the frame may start no download."""
    from api.media.ui import UI_RUNTIME
    body = UI_RUNTIME[UI_RUNTIME.index("<script>") + len("<script>"):]
    body = body[: body.index("</script>")]
    harness = """
      var clicks = [], posted = [];
      globalThis.window = globalThis;
      globalThis.parent = {postMessage: function(m){ posted.push(m); }};
      globalThis.addEventListener = function(t, cb){ if (t === 'click') clicks.push(cb); };
      globalThis.document = {documentElement: {scrollHeight: 1, classList: {toggle: function(){}}},
                             addEventListener: function(){}, querySelector: function(){ return null; }};
      globalThis.ResizeObserver = function(){ this.observe = function(){}; };
      globalThis.requestAnimationFrame = function(){};
      globalThis.matchMedia = function(){ return {matches: false, addEventListener: function(){}}; };
      globalThis.location = {search: '', pathname: '/v1/ui/t', protocol: 'https:', host: 'h'};
    """
    tail = """
      function click(href, download) {
        var a = {getAttribute: function(){ return href; },
                 hasAttribute: function(n){ return n === 'download' && download; }};
        var e = {target: {closest: function(){ return a; }}, cancelled: false,
                 preventDefault: function(){ this.cancelled = true; }};
        posted.length = 0;
        clicks.forEach(function(cb){ cb(e); });
        return [e.cancelled, posted.filter(function(m){ return m && m.type === 'open_url'; }).length];
      }
      console.log(JSON.stringify({
        https_download: click('https://example.com/a.pdf', true),
        relative_download: click('files/a.pdf', true),
        blob_download: click('blob:abc', true),
        data_download: click('data:text/plain,x', true),
        anchor_download: click('#top', true),
        mail: click('mailto:a@b.c', false),
        https: click('https://example.com', false),
      }));
    """
    out = subprocess.run(["node", "-e", harness + body + tail], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr[-800:]
    seen = json.loads(out.stdout.strip().splitlines()[-1])
    assert seen == {"https_download": [True, 1], "relative_download": [True, 1], "blob_download": [True, 0],
                    "data_download": [True, 0], "anchor_download": [False, 0], "mail": [False, 0],
                    "https": [True, 1]}


def test_runtime_declares_the_dark_variant_in_both_document_kinds():
    from api.media.ui import (
        DARK_VARIANT_STYLE,
        UI_RUNTIME,
        inject_runtime,
        wrap_fragment,
    )
    # Tailwind's browser build reads the style element, so `dark:` follows
    # the class the runtime toggles, never the device. The kit sheet comes
    # first, then the variant, then the runtime script, in both kinds.
    assert UI_RUNTIME.startswith(DARK_VARIANT_STYLE)
    assert 'type="text/tailwindcss"' in DARK_VARIANT_STYLE
    assert "@custom-variant dark (&:where(.dark, .dark *));" in DARK_VARIANT_STYLE
    wrapped = wrap_fragment("<p>x</p>")
    assert wrapped.index("otodock-tokens.css") < wrapped.index(DARK_VARIANT_STYLE) < wrapped.index("<script>")
    full = inject_runtime("<!doctype html><html><body><p>x</p></body></html>")
    assert full.count(DARK_VARIANT_STYLE) == 1
    assert full.index(DARK_VARIANT_STYLE) < full.index("</body>")


def test_client_fonts_carry_the_cors_header_on_both_routes(agent_tree):
    from api.apps import app_proxy
    from services.apps import releases
    # An @font-face fetch from the frame's opaque origin is a CORS request:
    # a font in client/ needs the header on the dashboard's route and on the
    # link's twin, which builds its answer with asset_response. Every other
    # file keeps its headers as they are.
    row = task_store.upsert_app(AGENT, "alice", "user-viewer", "brand", title="Brand",
                                rel_path="users/alice/workspace/apps/brand", kind="folder")
    src = agent_tree / row["rel_path"]
    (src / "client" / "fonts").mkdir(parents=True)
    (src / "app.json").write_text("{}")
    (src / "client" / "index.html").write_text("<p>brand</p>")
    (src / "client" / "app.js").write_text("console.log('brand')")
    (src / "client" / "fonts" / "brand.woff2").write_bytes(b"wOF2" + bytes(32))
    rel, sha, _n = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha)
    base = f"/v1/apps/{row['id']}/client/{sha}"
    r = client.get(f"{base}/fonts/brand.woff2")
    assert r.status_code == 200 and r.headers["content-type"].startswith("font/woff2")
    assert r.headers["access-control-allow-origin"] == "*"
    assert r.headers["x-content-type-options"] == "nosniff" and "immutable" in r.headers["cache-control"]
    assert "access-control-allow-origin" not in client.get(f"{base}/app.js").headers
    twin = app_proxy.asset_response(row, sha, "fonts/brand.woff2")
    assert twin.media_type == "font/woff2" and twin.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-origin" not in app_proxy.asset_response(row, sha, "app.js").headers


# ---- the page is written where it was authorized (stand-in folders only) ----


def _session(sid: str, *, role: str, username: str, scope: str = "user"):
    ctx = SecurityContext(role=role, username=username, agent=AGENT,
                          is_admin_agent=False, session_scope=scope)
    session_state._session_security[sid] = ctx
    return sid


def test_hook_ui_relative_dots_are_judged_where_they_land(agent_tree):
    sid = _session("sess-ui-contrib", role="contributor", username="carol")
    try:
        r = _post_ui({"html": "<p>x</p>", "display": False, "session_id": sid,
                      "save_path": "../../../config/agent.html"})
        assert r.status_code == 200
        assert r.json()["path"] == "/users/carol/workspace/generated-ui/agent.html"
        assert not (agent_tree / "config" / "agent.html").exists()
    finally:
        session_state._session_security.pop(sid, None)


def test_hook_ui_a_linked_folder_is_judged_where_it_lands(agent_tree):
    mine = agent_tree / "users" / "alice" / "workspace"
    theirs = agent_tree / "users" / "bob" / "workspace"
    mine.mkdir(parents=True, exist_ok=True)
    theirs.mkdir(parents=True, exist_ok=True)
    (mine / "out").symlink_to(theirs)
    r = _post_ui({"html": "<p>x</p>", "display": False, "save_path": "out/page.html"})
    assert r.status_code == 200
    assert r.json()["path"] == "/users/alice/workspace/generated-ui/page.html"
    assert not (theirs / "page.html").exists()


def test_hook_ui_never_writes_a_page_over_another_kind_of_file(agent_tree):
    mine = agent_tree / "users" / "alice" / "workspace"
    mine.mkdir(parents=True, exist_ok=True)
    (mine / "notes.md").write_text("# notes\n")
    (mine / "notes.html").symlink_to("notes.md")
    r = _post_ui({"html": "<p>x</p>", "display": False, "save_path": "notes.html"})
    assert r.status_code == 200
    assert r.json()["path"] == "/users/alice/workspace/generated-ui/notes.html"
    assert (mine / "notes.md").read_text() == "# notes\n"


def test_hook_ui_the_fallback_never_follows_a_link(agent_tree):
    mine = agent_tree / "users" / "alice" / "workspace"
    theirs = agent_tree / "users" / "bob" / "workspace"
    mine.mkdir(parents=True, exist_ok=True)
    theirs.mkdir(parents=True, exist_ok=True)
    (mine / "generated-ui").symlink_to(theirs)
    r = _post_ui({"html": "<p>x</p>", "display": False,
                  "save_path": "/users/bob/workspace/theirs.html"})
    assert r.status_code == 403
    assert r.json()["detail"] == "That page could not be saved there."
    assert list(theirs.iterdir()) == []


def test_hook_ui_the_fallback_asks_no_role(agent_tree):
    """The fallback is the platform's own choice of place and asks no role.
    No person's chat has this shape (a Shared-only chat starts at the editor
    role): it is what an outside session with no folder of its own would
    meet."""
    sid = _session("sess-ui-shared-viewer", role="viewer", username="dave", scope="agent")
    try:
        r = _post_ui({"html": "<p>x</p>", "display": False, "session_id": sid,
                      "save_path": "board.html"})
        assert r.status_code == 200
        assert r.json()["path"] == "/workspace/generated-ui/board.html"
        assert (agent_tree / "workspace" / "generated-ui" / "board.html").is_file()
    finally:
        session_state._session_security.pop(sid, None)


def test_hook_ui_an_editor_on_a_shared_only_agent_gets_the_page_in_the_shared_one(agent_tree):
    """An editor's chat on a Shared-only agent asks for a place in the
    agent's knowledge, which its role may not write: the page is in the
    shared workspace's ``generated-ui/``, and nothing is in the knowledge."""
    sid = _session("sess-ui-shared-editor", role="editor", username="erin", scope="agent")
    try:
        r = _post_ui({"html": "<p>x</p>", "display": False, "session_id": sid,
                      "save_path": "/knowledge/board.html"})
        assert r.status_code == 200
        assert r.json()["path"] == "/workspace/generated-ui/board.html"
        assert (agent_tree / "workspace" / "generated-ui" / "board.html").is_file()
        assert not (agent_tree / "knowledge").exists()
    finally:
        session_state._session_security.pop(sid, None)


def test_hook_ui_an_in_scope_link_is_written_at_its_place(agent_tree):
    mine = agent_tree / "users" / "alice" / "workspace"
    (mine / "drafts").mkdir(parents=True, exist_ok=True)
    (mine / "site").symlink_to("drafts")
    r = _post_ui({"html": "<p>x</p>", "display": False, "save_path": "site/p.html"})
    assert r.status_code == 200
    assert r.json()["path"] == "/users/alice/workspace/drafts/p.html"
    assert (mine / "drafts" / "p.html").read_text() == "<p>x</p>"
    assert (mine / "site").is_symlink()


def test_hook_ui_a_folder_swapped_after_the_judgement_is_never_followed(agent_tree, monkeypatch):
    """The page is written at the judged place with no link followed: a folder
    turned into a link after the judgement refuses the save."""
    from api.hooks import paths
    mine = agent_tree / "users" / "alice" / "workspace"
    theirs = agent_tree / "users" / "bob" / "workspace"
    (mine / "reports").mkdir(parents=True)
    theirs.mkdir(parents=True)
    real_judge = paths._judge

    def judge_then_swap(*a, **kw):
        answer = real_judge(*a, **kw)
        if (mine / "reports").is_dir() and not (mine / "reports").is_symlink():
            (mine / "reports").rmdir()
            (mine / "reports").symlink_to(theirs)
        return answer
    monkeypatch.setattr(paths, "_judge", judge_then_swap)
    r = _post_ui({"html": "<p>x</p>", "display": False, "save_path": "reports/q.html"})
    assert r.status_code == 403
    assert list(theirs.iterdir()) == []


def test_hook_ui_a_save_path_naming_no_file_takes_the_title(agent_tree):
    r = _post_ui({"html": "<p>x</p>", "display": False, "title": "Board", "save_path": "/users/bob/.."})
    assert r.status_code == 200
    assert r.json()["path"].startswith("/users/alice/workspace/generated-ui/board-")


@pytest.mark.parametrize("asked,answer_name,shown", [
    ("latest.png", "v3.png", "latest.png"),
    ("C:\\Users\\alice\\Desktop\\report.docx", "f3a1-report.docx", "report.docx"),
    ("/users/alice/workspace/a.png/.", "a.png", "a.png"),
    ("/users/alice/workspace/a.png/..", "b.png", "b.png"),
], ids=["in-scope-link", "windows-path", "dot", "dot-dot"])
def test_hook_file_shows_the_name_as_it_was_asked(agent_tree, monkeypatch, asked, answer_name, shown):
    """A download card names the file as the session asked for it, never the
    place a link led to; a Windows path from a paired computer keeps its last
    part, and a path that ends in a dot name shows the file's own name."""
    from adapters import register_adapter
    from adapters.dashboard import DashboardAdapter
    from api.hooks import paths
    register_adapter(DashboardAdapter())
    session_state._record_session_use(SID, client_type="dashboard", agent=AGENT)
    answer = agent_tree / "users" / "alice" / "workspace" / answer_name
    answer.write_text("hello")

    async def _judged(session_id, raw):
        return answer, None
    monkeypatch.setattr(paths, "_classify_and_pull", _judged)
    try:
        with patch("api.hooks.artifacts.verify_session_match_async"):
            r = client.post("/v1/hooks/file", json={"session_id": SID, "path": asked}, headers=_BEARER)
        assert r.status_code == 200
        assert r.json()["filename"] == shown
    finally:
        session_state._sessions.pop(SID, None)


# ---- an agent folder that is the operator's link (stand-in folders only) ----


@pytest.fixture
def linked_agent_tree(tmp_path, monkeypatch):
    """The test agent's folder is a link the operator made to a folder
    elsewhere; alice's manager session is registered for SID."""
    agents_root = tmp_path / "agents"
    agents_root.mkdir()
    real = tmp_path / "big-disk" / AGENT
    (real / "users" / "alice" / "workspace").mkdir(parents=True)
    (real / "workspace").mkdir()
    (real / "users" / "alice" / "workspace" / "own.png").write_bytes(b"own")
    (agents_root / AGENT).symlink_to(real)
    monkeypatch.setattr(config, "AGENTS_DIR", agents_root)
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", agents_root.resolve())
    monkeypatch.setitem(session_state._session_security, SID,
                        SecurityContext(role="manager", username="alice", agent=AGENT, is_admin_agent=False))
    return agents_root / AGENT, real


def test_hook_ui_a_linked_agent_folder_still_saves_its_page(linked_agent_tree):
    """The hooks refuse the asked place, as 1.9.1 did, and the page takes the
    caller's own ``generated-ui/``, written beneath the agent's real folder."""
    _agent, real = linked_agent_tree
    r = _post_ui({"html": "<p>x</p>", "display": False, "save_path": "reports/x.html"})
    assert r.status_code == 200
    assert r.json()["path"] == "/users/alice/workspace/generated-ui/x.html"
    assert (real / "users" / "alice" / "workspace" / "generated-ui" / "x.html").read_text() == "<p>x</p>"


def test_the_hooks_still_refuse_a_linked_agent_folder(linked_agent_tree):
    from api.hooks import paths
    agent, _real = linked_agent_tree
    ctx = session_state._session_security[SID]
    for writing in (False, True):
        answer, _why = paths._judge(SID, ctx, agent / "users" / "alice" / "workspace" / "own.png", writing=writing)
        assert answer is None


def test_hook_ui_a_linked_data_folder_still_saves_its_page(tmp_path, monkeypatch):
    real = tmp_path / "real-agents"
    (real / AGENT / "users" / "alice" / "workspace").mkdir(parents=True)
    agents_root = tmp_path / "data-link"
    agents_root.symlink_to(real)
    monkeypatch.setattr(config, "AGENTS_DIR", agents_root)
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", agents_root.resolve())
    monkeypatch.setitem(session_state._session_security, SID,
                        SecurityContext(role="manager", username="alice", agent=AGENT, is_admin_agent=False))
    r = _post_ui({"html": "<p>x</p>", "display": False, "save_path": "reports/x.html"})
    assert r.status_code == 200
    assert r.json()["path"] == "/users/alice/workspace/reports/x.html"
    assert (real / AGENT / "users" / "alice" / "workspace" / "reports" / "x.html").read_text() == "<p>x</p>"


def test_hook_ui_a_page_never_lands_in_the_sessions_host_cache(agent_tree):
    """A save path that leads into the session's own host cache takes the
    fallback: the cache holds copies of the machine's files only."""
    mine = agent_tree / "users" / "alice" / "workspace"
    cache = config.AGENTS_DIR / ".remote-host-cache" / SID
    cache.mkdir(parents=True)
    (mine / "c").symlink_to(cache)
    r = _post_ui({"html": "<p>x</p>", "display": False, "save_path": "c/p.html"})
    assert r.status_code == 200
    assert r.json()["path"] == "/users/alice/workspace/generated-ui/p.html"
    assert list(cache.iterdir()) == []


def test_hook_ui_a_read_only_session_saves_no_page(agent_tree):
    """A check's judge writes no files, as through the files routes: no page
    at the asked place and none in the fallback."""
    sid = "sess-ui-judge"
    session_state._session_security[sid] = SecurityContext(
        role="manager", username="", agent=AGENT, is_admin_agent=False,
        session_scope="agent", read_only=True)
    try:
        for save_path in ("board.html", "/knowledge/board.html"):
            r = _post_ui({"html": "<p>x</p>", "display": False, "session_id": sid,
                          "save_path": save_path})
            assert r.status_code == 403, save_path
        assert list((agent_tree / "workspace").iterdir()) == []
    finally:
        session_state._session_security.pop(sid, None)


# ---- a file from a paired computer outlives its session's copy ----


def _from_the_machine(monkeypatch, cached: Path, origin: str, machine_id: str = "m1"):
    """``_classify_and_pull`` answers a file of a paired computer, pulled into
    the session's own cache, and the session runs on ``machine_id``."""
    from api.hooks import paths
    from core.remote import remote_file_flow
    from services.path_policy_v2 import PathRef, PathResolution

    async def _pulled(session_id, raw):
        return cached, PathResolution(access_path=str(cached), allowed=True,
                                      path_ref=PathRef("satellite_host", origin))
    monkeypatch.setattr(paths, "_classify_and_pull", _pulled)
    monkeypatch.setattr(remote_file_flow, "_get_remote_session_info",
                        lambda sid: type("Info", (), {"machine_id": machine_id})())


def test_hook_file_from_a_machine_names_where_the_file_lives(agent_tree, monkeypatch):
    """A file card of a paired computer's file records the computer and the
    file's place there, so its download fetches it again once the session's
    copy is gone (the session's close removes its cache)."""
    from adapters import register_adapter
    from adapters.dashboard import DashboardAdapter
    register_adapter(DashboardAdapter())
    session_state._record_session_use(SID, client_type="dashboard", agent=AGENT)
    cached = agent_tree.parent / ".remote-host-cache" / SID / "d1" / "report.pdf"
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"%PDF-")
    _from_the_machine(monkeypatch, cached, "/home/alice/Desktop/report.pdf")
    try:
        with patch("api.hooks.artifacts.verify_session_match_async"):
            r = client.post("/v1/hooks/file", json={"session_id": SID, "path": "/home/alice/Desktop/report.pdf"},
                            headers=_BEARER)
        assert r.status_code == 200
        token = r.json()["download_url"].removeprefix("/v1/media/").split("?")[0]
        info = task_store.get_media_token(token)
        assert info["origin_path"] == "/home/alice/Desktop/report.pdf"
        assert info["machine_id"] == "m1"
    finally:
        session_state._sessions.pop(SID, None)


def test_hook_file_of_the_agents_own_folder_names_no_machine_place(agent_tree):
    """A file of the agent's synced folder is kept by the platform: its card
    records no place on a computer."""
    from adapters import register_adapter
    from adapters.dashboard import DashboardAdapter
    register_adapter(DashboardAdapter())
    session_state._record_session_use(SID, client_type="dashboard", agent=AGENT)
    report = agent_tree / "users" / "alice" / "workspace" / "own.txt"
    report.write_text("hello")
    try:
        with patch("api.hooks.artifacts.verify_session_match_async"):
            r = client.post("/v1/hooks/file", json={"session_id": SID, "path": str(report)}, headers=_BEARER)
        token = r.json()["download_url"].removeprefix("/v1/media/").split("?")[0]
        assert task_store.get_media_token(token)["origin_path"] == ""
    finally:
        session_state._sessions.pop(SID, None)


def _machine_file_row(agent_tree, monkeypatch, tmp_path, kind: str = "file"):
    """A row of a machine's own file (a file card's, or a clip's) whose copy
    in the session's cache is gone (the session closed), and the host media
    cache it is fetched again into."""
    from services.media import media_pipeline
    host_cache = tmp_path / "host-media-cache"
    host_cache.mkdir()
    monkeypatch.setattr(media_pipeline, "_HOST_CACHE_DIR", host_cache)
    gone = agent_tree.parent / ".remote-host-cache" / SID / "d1" / "report.pdf"
    import secrets as _secrets
    token = _secrets.token_urlsafe(32)
    task_store.create_media_token(
        token, str(gone), media_kind=kind, chat_id=None, session_id=SID,
        machine_id="m1", cache_owned=False, expires_at="",
        origin_path="/home/alice/Desktop/report.pdf", agent=AGENT,
    )
    return token, host_cache


def test_a_machine_files_card_fetches_it_again_after_its_session(agent_tree, monkeypatch, tmp_path):
    from core.remote import satellite_connection
    from services.media import media_pipeline
    token, host_cache = _machine_file_row(agent_tree, monkeypatch, tmp_path)

    class _Machine:
        def get_connection(self, machine_id):
            return object() if machine_id == "m1" else None

        async def pull_file_to_path(self, machine_id, ref, dest):
            assert (machine_id, ref.kind, ref.value) == ("m1", "satellite_host", "/home/alice/Desktop/report.pdf")
            await asyncio.to_thread(Path(dest).write_bytes, b"%PDF-again")
            return True
    monkeypatch.setattr(satellite_connection, "get_connection_manager", _Machine)

    async def _never(*a, **kw):
        raise AssertionError("a file card's file is no clip to make playable")
    monkeypatch.setattr(media_pipeline, "ensure_playable_async", _never)
    resp = client.get(f"/v1/media/{token}?download=1&fn=report.pdf")
    assert resp.status_code == 200
    assert resp.content == b"%PDF-again"
    assert 'filename="report.pdf"' in resp.headers["content-disposition"]
    assert Path(task_store.get_media_token(token)["abs_path"]).parent == host_cache


@pytest.mark.parametrize("kind", ["file", "video"])
@pytest.mark.parametrize(("connected", "status", "detail"), [
    (False, 503, "This file lives on the remote machine, which is offline. Reconnect it and try again."),
    (True, 404, "media file no longer exists"),
], ids=["machine-away", "pull-failed-while-connected"])
def test_a_machine_files_answer_says_only_what_is_true(agent_tree, monkeypatch, tmp_path,
                                                       kind, connected, status, detail):
    """Only a machine with no connection is called offline. A pull that gave
    nothing while the machine is connected (the file deleted or moved there,
    a refused read) answers the plain 404, for a file card and a clip alike,
    and nothing more."""
    from core.remote import satellite_connection
    token, _ = _machine_file_row(agent_tree, monkeypatch, tmp_path, kind)
    pulls: list[str] = []

    class _Machine:
        def get_connection(self, machine_id):
            return object() if connected else None

        async def pull_file_to_path(self, machine_id, ref, dest):
            pulls.append(ref.value)
            return False
    monkeypatch.setattr(satellite_connection, "get_connection_manager", _Machine)
    resp = client.get(f"/v1/media/{token}?download=1&fn=report.pdf")
    assert resp.status_code == status
    assert resp.json()["detail"] == detail
    assert pulls == (["/home/alice/Desktop/report.pdf"] if connected else [])
