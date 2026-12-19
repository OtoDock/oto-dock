"""One real answer of each kind a person's file or data goes out in, from the
real app's own route: each says who may keep it (``test_cache_rule.py`` has
the rule itself). A file may be held by the reader's own browser, which asks
before each use. Everything else is kept by nobody.

Run: cd proxy && venv/bin/pytest tests/api/test_cache_rule_kinds.py -v
"""

from __future__ import annotations

import contextlib
import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import config
from app import app
from auth.password import hash_password
from auth.providers import UserContext, get_current_user
from services.apps import releases
from storage import database as task_store
from tests.api.test_cache_rule import ASK_FIRST, KEEP_NOTHING, assert_private, rule_of
from tests.media.wopi_signing import signed_client, signing

AGENT = "cache-agent"
OWNER = "cache-owner"
ACCOUNT_PW = "owner-pass-123"
PNG = b"\x89PNG\r\n\x1a\nnot a picture of anything"
OWNER_CONTEXT = UserContext(sub=OWNER, email="o@test.com", name="Owner", role="creator", agents=[AGENT],
                            agent_roles={AGENT: "manager"})

client = TestClient(app, follow_redirects=False)


def _as(user: UserContext | None) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


@pytest.fixture(autouse=True)
def tree(tmp_path, monkeypatch):
    from storage.agents import agent_store
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    monkeypatch.setattr(agent_store, "agent_exists", lambda name: name == AGENT)
    workspace = tmp_path / AGENT / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "photo.png").write_bytes(PNG)
    (workspace / "notes.md").write_text("notes")
    (workspace / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + bytes(64))
    task_store.upsert_user(OWNER, "o@test.com", "Owner", "creator")
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE users SET password_hash=%s, username=%s WHERE sub=%s",
                     (hash_password(ACCOUNT_PW), "owner", OWNER))
        conn.commit()
    task_store.add_user_agent(OWNER, AGENT, "manager", "test")
    from auth import rate_limiter
    rate_limiter._attempts.clear()
    client.cookies.clear()
    _as(OWNER_CONTEXT)
    yield tmp_path / AGENT
    app.dependency_overrides.pop(get_current_user, None)


def _get(path: str, status: int, rule: str, at=client, **kw):
    r = at.get(path, **kw)
    assert r.status_code == status, (path, r.status_code, r.text[:200])
    assert rule_of(r.headers.multi_items()) == rule, path
    assert_private(r.headers.multi_items(), status, path)
    return r


# ── an agent's files ────────────────────────────────────────────────────────


def test_an_agents_files():
    base = f"/v1/agents/{AGENT}/files"
    picture = _get(f"{base}/workspace/photo.png", 200, ASK_FIRST)
    assert picture.content == PNG and picture.headers["content-type"] == "image/png"
    _get(f"{base}/workspace/photo.png?download=true", 200, ASK_FIRST)
    _get(f"{base}/workspace/photo.png", 206, ASK_FIRST, headers={"range": "bytes=0-3"})
    _get(f"{base}/workspace/photo.png", 416, KEEP_NOTHING, headers={"range": "bytes=9999-"})
    _get(f"{base}/workspace/photo.png", 400, KEEP_NOTHING, headers={"range": "bytes=3-1"})
    _get(f"{base}/workspace/notes.md", 200, KEEP_NOTHING)
    _get(base, 200, KEEP_NOTHING)
    _get(f"{base}/workspace/gone.png", 404, KEEP_NOTHING)
    _as(UserContext(sub="x", email="x@t", name="x", role="member", agents=[], agent_roles={}))
    _get(f"{base}/workspace/photo.png", 403, KEEP_NOTHING)
    _as(None)
    _get(f"{base}/workspace/photo.png", 401, KEEP_NOTHING)


def test_an_archive_and_a_persons_export(monkeypatch, tmp_path):
    r = client.post(f"/v1/agents/{AGENT}/zip", json={"paths": ["workspace"]})
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert rule_of(r.headers.multi_items()) == ASK_FIRST

    from api.agents import conversations
    from auth import tokens
    made = tmp_path / "export.zip"
    made.write_bytes(b"PK export")

    def _built(name, identity):
        fd = os.open(made, os.O_RDONLY)
        return fd, os.fstat(fd), "person.zip"
    monkeypatch.setattr(conversations, "_export_zip", _built)
    monkeypatch.setattr(conversations, "_reader", lambda user, name: (OWNER_CONTEXT, []))
    token = tokens.mint(tokens.PERSON_EXPORT, {"purpose": "person_export", "agent": AGENT, "person": "p1",
                                               "user_sub": OWNER}, ttl_s=60)
    assert _get(f"/v1/agents/{AGENT}/people/p1/export?t={token}", 200, ASK_FIRST).content == b"PK export"
    _get(f"/v1/agents/{AGENT}/people/p1/export?t=x", 403, KEEP_NOTHING)


# ── the chat's media ────────────────────────────────────────────────────────


def _token(tree, rel: str, mime: str, kind: str) -> str:
    token = f"tok-{uuid.uuid4().hex}"
    task_store.create_media_token(token, str(tree / rel), mime=mime, media_kind=kind, agent=AGENT, owner_sub=OWNER)
    return token


def test_the_chats_media(tree):
    picture = _token(tree, "workspace/photo.png", "image/png", "image")
    clip = _token(tree, "workspace/clip.mp4", "video/mp4", "video")
    _get(f"/v1/media/{picture}", 200, ASK_FIRST)
    _get(f"/v1/media/{picture}?download=1", 200, ASK_FIRST)
    part = _get(f"/v1/media/{clip}", 206, ASK_FIRST, headers={"range": "bytes=0-9"})
    # The browser's partial copy is asked for by its validator.
    again = _get(f"/v1/media/{clip}", 206, ASK_FIRST,
                 headers={"range": "bytes=10-19", "if-range": part.headers["etag"]})
    assert len(again.content) == 10
    _get(f"/v1/media/{clip}", 200, ASK_FIRST, headers={"range": "bytes=0-9", "if-range": '"other"'})
    # A prepared copy is its handler's stricter word.
    prepared = _token(tree, "workspace/notes.md", "text/markdown", "converted")
    assert "no-store" in _get(f"/v1/media/{prepared}", 200, KEEP_NOTHING).headers["cache-control"]
    _get("/v1/media/none", 404, KEEP_NOTHING)
    _as(None)
    _get(f"/v1/media/{picture}", 401, KEEP_NOTHING)


def test_an_artifact(tree):
    page = tree / "workspace" / "chart.html"
    page.write_text("<p>chart</p>")
    token = _token(tree, "workspace/chart.html", "text/html", "ui")
    _get(f"/v1/ui/{token}", 200, KEEP_NOTHING)
    _get("/v1/ui/none", 404, KEEP_NOTHING)
    _as(None)
    _get(f"/v1/ui/{token}", 401, KEEP_NOTHING)


def test_a_temporary_picture():
    from api.media import images
    images._temp_image_tokens["t1"] = images._TempImage(data=PNG, mime="image/png", session_id="s",
                                                        expires_at=time.monotonic() + 60)
    try:
        _get("/v1/images/temp/t1", 200, KEEP_NOTHING)
    finally:
        images._temp_image_tokens.pop("t1", None)
    _get("/v1/images/temp/t1", 404, KEEP_NOTHING)


# ── shares and links ────────────────────────────────────────────────────────


def _chat(tree) -> str:
    import json
    chat_id = str(uuid.uuid4())
    task_store.create_chat(chat_id, OWNER, AGENT)
    task_store.update_chat(chat_id, title="Plan")
    task_store.add_chat_message(chat_id, "user", "Show me")
    for kind, token, rel, mime in (("ui", "tok-ui", "workspace/chart.html", "text/html"),
                                   ("file", "tok-file", "workspace/photo.png", "image/png")):
        if kind == "ui":
            (tree / rel).write_text("<p>chart</p>")
        task_store.create_media_token(token, str(tree / rel), mime=mime, media_kind=kind, chat_id=chat_id,
                                      agent=AGENT, owner_sub=OWNER)
    task_store.add_chat_message(chat_id, "event", event_type="ui", event_data=json.dumps(
        {"token": "tok-ui", "ui_url": "/v1/ui/tok-ui", "title": "Chart", "height": 320}))
    task_store.add_chat_message(chat_id, "event", event_type="file", event_data=json.dumps(
        {"filename": "photo.png", "download_url": "/v1/media/tok-file?download=1"}))
    return chat_id


def test_a_shared_chat_and_its_link(tree):
    task_store.upsert_user("cache-other", "other@test.com", "Other", "member")
    chat_id = _chat(tree)
    made = client.post("/v1/shares", json={"target_kind": "chat", "target_id": chat_id, "grantee": "cache-other"})
    assert made.status_code == 200, made.text
    share = made.json()["share"]["id"]
    _get(f"/v1/shares/{share}/snapshot", 200, KEEP_NOTHING)
    _get(f"/v1/shares/{share}/media/tok-file", 200, ASK_FIRST)
    _get(f"/v1/shares/{share}/ui/tok-ui", 200, KEEP_NOTHING)
    _get(f"/v1/shares/{share}/media/none", 404, KEEP_NOTHING)

    made = client.post("/v1/shares", json={"target_kind": "chat", "target_id": chat_id, "scope": "external",
                                           "public": True, "password": ACCOUNT_PW})
    assert made.status_code == 200, made.text
    link, share = made.json()["link"].rsplit("/s/", 1)[1], made.json()["share"]["id"]
    _as(None)
    _get(f"/s/{link}", 200, KEEP_NOTHING)
    _get(f"/s/{link}/snapshot", 200, KEEP_NOTHING)
    held = {"if-none-match": _get(f"/s/{link}/media/tok-file", 200, ASK_FIRST).headers["etag"]}
    _get(f"/s/{link}/media/tok-file", 304, ASK_FIRST, headers=held)
    _get(f"/s/{link}/media/tok-file", 206, ASK_FIRST, headers={"range": "bytes=0-3"})
    _get(f"/s/{link}/ui/tok-ui", 200, KEEP_NOTHING)
    _get(f"/s/{link}/media/none", 404, KEEP_NOTHING)
    _get(f"/s/{link}/nowhere", 404, KEEP_NOTHING)
    # After the link's end its addresses answer nothing a cache may keep.
    _as(OWNER_CONTEXT)
    assert client.patch(f"/v1/shares/{share}", json={"revoke": True}).status_code == 200
    _as(None)
    for path in ("", "/snapshot", "/media/tok-file", "/ui/tok-ui"):
        _get(f"/s/{link}{path}", 404, KEEP_NOTHING)
    # A visitor who still holds the file is refused like any other.
    _get(f"/s/{link}/media/tok-file", 404, KEEP_NOTHING, headers=held)


# ── an app's pages, files and server ────────────────────────────────────────


def _folder_app(tree) -> tuple[dict, str]:
    row = task_store.upsert_app(AGENT, "owner", OWNER, "board", title="Board",
                                rel_path="users/owner/workspace/apps/board", kind="folder")
    src = tree / row["rel_path"]
    (src / "client").mkdir(parents=True)
    (src / "app.json").write_text("{}")
    (src / "client" / "index.html").write_text("<p>board</p>")
    (src / "client" / "app.js").write_text("console.log(1)")
    (src / "client" / "pic.png").write_bytes(PNG)
    rel, sha, _n = releases.cut_folder_release(row, src)
    return task_store.set_app_release(row["id"], rel, sha), sha


def test_an_apps_pages_and_release_files(tree):
    row, sha = _folder_app(tree)
    base = f"/v1/apps/{row['id']}"
    _get(f"{base}/html", 200, KEEP_NOTHING)
    _get(f"{base}/client/{sha}/", 200, KEEP_NOTHING)
    for name in ("app.js", "pic.png"):
        _get(f"{base}/client/{sha}/{name}", 200, "private, max-age=31536000, immutable")
        _get(f"{base}/client/{'0' * 64}/{name}", 404, KEEP_NOTHING)
    _get(f"{base}/client/media?t=none", 404, KEEP_NOTHING)
    _get(base, 200, KEEP_NOTHING)
    _as(None)
    _get(f"{base}/client/{sha}/", 401, KEEP_NOTHING)


UPSTREAM = [("Content-Type", "application/json"), ("Cache-Control", "public, max-age=60, s-maxage=600"),
            ("CDN-Cache-Control", "max-age=600"), ("Surrogate-Control", "max-age=600"),
            ("X-Accel-Expires", "600"), ("Expires", "Tue, 24 Nov 2037 00:00:00 GMT"), ("X-App", "kept")]


@pytest.mark.parametrize("status, rule", [(200, "private, max-age=60"), (404, KEEP_NOTHING)])
def test_an_apps_server_answers_for_one_person(tree, monkeypatch, status, rule):
    from api.apps import app_proxy
    row, _sha = _folder_app(tree)
    inst = SimpleNamespace(state="up", row_id=row["id"])
    monkeypatch.setattr(app_proxy, "instance_for", AsyncMock(return_value=inst))

    async def forward(*_a):
        return httpx.Response(status, headers=UPSTREAM, stream=httpx.ByteStream(b"{}"))
    monkeypatch.setattr(app_proxy, "forward", forward)
    token = client.post(f"/v1/apps/{row['id']}/viewer-token").json()["token"]
    r = _get(f"/v1/apps/{row['id']}/api/data.json", status, rule, headers={"Authorization": f"Bearer {token}"})
    assert r.headers["x-app"] == "kept"
    app_proxy._buckets.clear()
    _get(f"/v1/apps/{row['id']}/api/data.json", 401, KEEP_NOTHING)


# ── the document editor and its server ──────────────────────────────────────


def test_what_the_editors_server_reads(tree, monkeypatch):
    from api.media import wopi
    signing(monkeypatch)
    monkeypatch.setattr(config, "WOPI_SECRET", "test-wopi-secret", raising=False)
    monkeypatch.setattr("api.media.wopi_access._person_holds_now", lambda sub, iat: True)
    monkeypatch.setattr("api.media.wopi_access._standing_now", lambda sub, agent, path, chat: "edit")
    (tree / "workspace" / "x.docx").write_bytes(b"PK document")
    rel = f"{AGENT}/workspace/x.docx"
    token, _ = wopi.create_wopi_token(rel, OWNER, "Owner", "view", AGENT)
    file_id = wopi.encode_file_id(rel)
    signed = signed_client(app)
    _get(f"/wopi/files/{file_id}?access_token={token}", 200, KEEP_NOTHING, at=signed)
    _get(f"/wopi/files/{file_id}/contents?access_token={token}", 200, ASK_FIRST, at=signed)
    _get(f"/wopi/files/{file_id}/contents?access_token=x", 401, KEEP_NOTHING, at=signed)
    wopi._holders.answers.clear()
    wopi._documents.answers.clear()


def test_what_the_editor_relays(monkeypatch):
    from api.media import collabora_proxy
    monkeypatch.setattr(collabora_proxy, "_is_subpath_mode", lambda: True)
    monkeypatch.setattr(collabora_proxy, "_collabora_authorized", AsyncMock(return_value=True))
    for said, cookie, rule in (("max-age=11059200", "", "private, max-age=11059200"),
                               ("public, max-age=11059200", "", "private, max-age=11059200"),
                               (None, "", KEEP_NOTHING),
                               ("max-age=11059200", "editor=1; Path=/collabora/", KEEP_NOTHING)):
        upstream = MagicMock(status_code=200, content=b"1", headers=httpx.Headers(
            {"content-type": "text/javascript", **({"cache-control": said} if said else {}),
             **({"set-cookie": cookie} if cookie else {})}))
        backend = MagicMock()
        backend.__aenter__ = AsyncMock(return_value=backend)
        backend.__aexit__ = AsyncMock(return_value=None)
        backend.request = AsyncMock(return_value=upstream)
        with patch("api.media.collabora_proxy.httpx.AsyncClient", return_value=backend):
            _get("/collabora/browser/0/bundle.js", 200, rule)
    monkeypatch.setattr(collabora_proxy, "_collabora_authorized", AsyncMock(return_value=False))
    _get("/collabora/browser/0/bundle.js", 403, KEEP_NOTHING)


# ── the rest ────────────────────────────────────────────────────────────────


def test_an_icon_keeps_its_hour_in_the_readers_own_browser(monkeypatch):
    from services.community import community_icons
    monkeypatch.setattr(community_icons, "installed_icon", lambda name: PNG)
    r = _get("/v1/mcps/memory-mcp/icon.png", 200, "private, max-age=3600")
    _get("/v1/mcps/memory-mcp/icon.png", 304, "private, max-age=3600", headers={"if-none-match": r.headers["etag"]})
    _get("/v1/mcps/.hidden/icon.png", 404, "private, max-age=300")


def test_the_public_api_and_plain_data():
    for path in ("/v1/api/openapi.json", "/v1/api/otodock.py"):
        r = client.get(path)
        if r.status_code == 200:
            assert rule_of(r.headers.multi_items()) == ASK_FIRST, path
        else:
            assert rule_of(r.headers.multi_items()) == KEEP_NOTHING, path
    for path in ("/health", "/auth/config", "/v1/agents", "/v1/chats"):
        _get(path, 200, KEEP_NOTHING)
    _as(None)
    for path in ("/v1/agents", "/v1/api/openapi.json", "/v1/api/otodock-platform.zip"):
        _get(path, 401, KEEP_NOTHING)


def test_a_redirect_of_an_old_address(monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://dock.example.com")
    _get("/dashboard/chat/a", 307, KEEP_NOTHING)


def test_a_spoken_answer(monkeypatch):
    from services.media import audio_service
    from tests.audio.test_audio_tts_generate_api import Harness
    harness = Harness()
    monkeypatch.setattr(audio_service, "build_generate_provider", harness.build)
    monkeypatch.setattr(audio_service, "record_audio_usage", harness.record)
    audio_service._tts_windows.clear()
    r = client.post("/v1/audio/tts/generate", json={"text": "Hello."})
    assert r.status_code == 200 and rule_of(r.headers.multi_items()) == KEEP_NOTHING
    audio_service._tts_windows.clear()


def test_a_tools_server_answers_for_one_session(monkeypatch):
    """The credential gateway passes a vendor's answer on: its word is made
    private on the way."""
    from api.mcp import gateway
    from core.credentials import mcp_gateway
    monkeypatch.setattr(gateway, "_session_of", lambda request: {"sid": "s1"})
    monkeypatch.setattr(gateway.token_holder, "holder_ok", AsyncMock(return_value=True))

    async def aiter_raw():
        yield b"{}"
    answered = mcp_gateway.Answered(200, dict(UPSTREAM), stream=aiter_raw())
    monkeypatch.setattr(mcp_gateway, "prepare_forward", AsyncMock(return_value=answered))
    monkeypatch.setattr(config, "INTERNAL_LISTENER_PORT", 0)
    _get("/v1/mcp-gateway/some-mcp/x", 200, "private, max-age=60")


def _open_in(folder: Path) -> list[str]:
    """What this process holds open of ``folder``: the folder itself and
    everything beneath it. The database's sockets, which its pools open when
    they please, are none of them."""
    root = os.path.realpath(folder)
    held = []
    for fd in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):  # closed while the list was read
            target = os.readlink(f"/proc/self/fd/{fd}")
            if target == root or target.startswith(root + os.sep):
                held.append(target)
    return held


def test_a_reader_that_holds_the_file_gets_a_304(tree):
    """A picture drawn again costs a question, not the file. The question is
    judged like the first one."""
    picture = f"/v1/agents/{AGENT}/files/workspace/photo.png"
    media = f"/v1/media/{_token(tree, 'workspace/photo.png', 'image/png', 'image')}"
    for path in (picture, f"{picture}?download=true", media):
        held = {"if-none-match": _get(path, 200, ASK_FIRST).headers["etag"]}
        again = _get(path, 304, ASK_FIRST, headers=held)
        assert again.content == b"" and again.headers["etag"] == held["if-none-match"]
        _get(path, 200, ASK_FIRST, headers={"if-none-match": '"other"'})
        _get(path, 206, ASK_FIRST, headers={**held, "range": "bytes=0-3"})
        _as(None)
        _get(path, 401, KEEP_NOTHING, headers=held)
        _as(OWNER_CONTEXT)
    assert _open_in(config.AGENTS_DIR) == []
    (tree / "workspace" / "photo.png").write_bytes(PNG + b"changed")
    _get(media, 200, ASK_FIRST, headers=held)
    # A prepared copy stays its handler's stricter word on the 304 too.
    prepared = f"/v1/media/{_token(tree, 'workspace/notes.md', 'text/markdown', 'converted')}"
    _get(prepared, 304, KEEP_NOTHING, headers={"if-none-match": _get(prepared, 200, KEEP_NOTHING).headers["etag"]})
