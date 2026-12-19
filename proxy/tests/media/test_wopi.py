"""Tests for Collabora WOPI propagation + role-gating (api/media/wopi.py).

Covers:
- ``generate_wopi_url`` role-clamp: the client ``edit`` bool is gated
  server-side by ``can_write_back(file_path, role, username)`` — a viewer cannot
  mint an edit token for a shared workspace file but CAN for their own
  ``users/{u}/`` dir; editor/manager/admin get edit on the shared workspace.
- ``wopi_put_file``: persists + propagates via
  ``workspace_fanout.propagate_write`` with the agent-tree path derived from the
  token, and broadcasts ``file_updated`` (source="collabora"); view tokens 403.
- ``wopi_check_file_info``: ``HideUserList`` / ``DisableInactiveMessages``
  are ``"false"`` (co-edit presence) and ``PostMessageOrigin`` is set.
"""

import asyncio
import base64
import os
import threading
import time

import psycopg
import pytest
from fastapi import FastAPI

from tests.media.wopi_rig import (  # noqa: F401
    _REAL_PERSON_HOLDS,
    _REAL_STANDING,
    _agent_rewrite,
    _chat_mint_client,
    _collabora_signs,
    _encode_file_id,
    _fetch,
    _fresh_answers,
    _loaded_time,
    _pane_save_rig,
    _save,
    _save_rig,
    _seed_file,
    _wopi_config,
    _wopi_persons_hold,
)
from tests.media.wopi_signing import signed_client, signing

# ---------------------------------------------------------------------------
# generate_wopi_url — role-clamp
# ---------------------------------------------------------------------------


def _make_url_app(monkeypatch, tmp_path, *, role, username, is_admin=False,
                  is_api_key=False, sub=None, sign_in=None):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from auth.providers import UserContext, get_current_user
    from storage import database as db

    monkeypatch.setattr(db, "get_username_by_sub", lambda s: username)
    user = UserContext(
        sub=sub or f"{username}-sub", email=f"{username}@t.com", name=username.title(),
        role="admin" if is_admin else "creator",
        agents=["test-agent"], agent_roles={"test-agent": role},
        is_api_key=is_api_key,
        **({"sign_in_id": sign_in[0], "sign_in_iat": sign_in[1]} if sign_in else {}),
    )

    async def _stub():
        return user

    app = FastAPI()
    app.include_router(wopi.router)
    app.dependency_overrides[get_current_user] = _stub
    return app


def _ask_url(app, file_path, edit=True):
    client = signed_client(app)
    return client.post(
        "/v1/documents/wopi-url",
        json={"file_path": file_path, "agent": "test-agent", "edit": edit},
    )


def test_wopiurl_viewer_workspace_clamped_to_view(temp_db, tmp_path, monkeypatch):
    _seed_file(tmp_path, "workspace/x.docx")
    app = _make_url_app(monkeypatch, tmp_path, role="viewer", username="vic")
    resp = _ask_url(app, "workspace/x.docx", edit=True)
    assert resp.status_code == 200
    assert resp.json()["permissions"] == "view"  # viewer can't write shared workspace


def test_wopiurl_viewer_own_userdir_gets_edit(temp_db, tmp_path, monkeypatch):
    _seed_file(tmp_path, "users/vic/x.docx")
    app = _make_url_app(monkeypatch, tmp_path, role="viewer", username="vic")
    resp = _ask_url(app, "users/vic/x.docx", edit=True)
    assert resp.json()["permissions"] == "edit"  # own user dir, any role


def test_wopiurl_a_path_past_the_longest_a_disk_holds_is_refused_unread(temp_db, tmp_path, monkeypatch):
    """The editor's open refuses a path past ``PATH_MAX_CHARS`` with the
    sentence before its database thread resolves anything."""
    from api.media import wopi
    from services.infra.path_confinement import PATH_MAX_CHARS, PATH_TOO_LONG
    app = _make_url_app(monkeypatch, tmp_path, role="manager", username="mgr")
    monkeypatch.setattr(wopi, "_workspace_mint", lambda *a: pytest.fail("the path was resolved"))
    long = "workspace/" + "a/" * (PATH_MAX_CHARS // 2) + "x.docx"
    resp = _ask_url(app, long, edit=True)
    assert (resp.status_code, resp.json()["detail"]) == (400, PATH_TOO_LONG)


def test_wopiurl_viewer_other_userdir_denied(temp_db, tmp_path, monkeypatch):
    _seed_file(tmp_path, "users/alice/x.docx")
    app = _make_url_app(monkeypatch, tmp_path, role="viewer", username="vic")
    resp = _ask_url(app, "users/alice/x.docx", edit=True)
    # A viewer cannot mint ANY token (not even view) for another user's dir —
    # cross-user read is denied at the read-scope gate.
    assert resp.status_code == 403


def test_wopiurl_editor_workspace_gets_edit(temp_db, tmp_path, monkeypatch):
    _seed_file(tmp_path, "workspace/x.docx")
    app = _make_url_app(monkeypatch, tmp_path, role="editor", username="ed")
    assert _ask_url(app, "workspace/x.docx", edit=True).json()["permissions"] == "edit"


def test_wopiurl_manager_workspace_gets_edit(temp_db, tmp_path, monkeypatch):
    _seed_file(tmp_path, "workspace/x.docx")
    app = _make_url_app(monkeypatch, tmp_path, role="manager", username="mgr")
    assert _ask_url(app, "workspace/x.docx", edit=True).json()["permissions"] == "edit"


def test_wopiurl_admin_workspace_gets_edit(temp_db, tmp_path, monkeypatch):
    _seed_file(tmp_path, "workspace/x.docx")
    app = _make_url_app(monkeypatch, tmp_path, role="admin", username="adm", is_admin=True)
    assert _ask_url(app, "workspace/x.docx", edit=True).json()["permissions"] == "edit"


def test_a_manager_edits_a_live_document_in_the_checks_folder():
    # A person's own edit, as the dashboard's file editor writes it; the sync
    # still takes no change of that folder back from a computer.
    from api.media.wopi import live_permissions
    from core.remote.file_sync import can_write_back
    rel = "config/checks/lint/notes.docx"
    assert live_permissions(rel, "manager", "mgr", "agent-1", host_cache=False) == "edit"
    assert live_permissions(rel, "editor", "ed", "agent-1", host_cache=False) == "view"
    assert can_write_back(rel, "manager", "mgr") is False


def test_wopiurl_edit_false_is_view(temp_db, tmp_path, monkeypatch):
    _seed_file(tmp_path, "workspace/x.docx")
    app = _make_url_app(monkeypatch, tmp_path, role="manager", username="mgr")
    assert _ask_url(app, "workspace/x.docx", edit=False).json()["permissions"] == "view"


def test_wopiurl_masterkey_bypasses_roleclamp(temp_db, tmp_path, monkeypatch):
    # The trusted master key (sub="api-key" → SERVICE, acting_sub None) bypasses
    # the per-agent role clamp; edit is honored without a role check.
    _seed_file(tmp_path, "workspace/x.docx")
    app = _make_url_app(
        monkeypatch, tmp_path, role="viewer", username="svc",
        is_api_key=True, sub="api-key",
    )
    assert _ask_url(app, "workspace/x.docx", edit=True).json()["permissions"] == "edit"


def test_wopiurl_user_session_viewer_clamped(temp_db, tmp_path, monkeypatch):
    # A real-user session token (is_api_key + a real sub = USER_SESSION) is NO
    # longer trusted to bypass — a viewer is clamped to view-only.
    _seed_file(tmp_path, "workspace/x.docx")
    app = _make_url_app(
        monkeypatch, tmp_path, role="viewer", username="svc", is_api_key=True,
    )
    assert _ask_url(app, "workspace/x.docx", edit=True).json()["permissions"] == "view"


# ---------------------------------------------------------------------------
# generate_wopi_url — the request's agent AND file_path are confined
# ---------------------------------------------------------------------------


def test_wopiurl_agent_segment_cannot_leave_agents_tree(temp_db, tmp_path, monkeypatch):
    """``can_access_agent`` says yes to ANY name for an admin, so the agent
    field is confined to the agents tree before the file path is confined to
    the agent: a traversal agent answers 403, never a token."""
    import config
    app = _make_url_app(monkeypatch, tmp_path, role="admin", username="root", is_admin=True)
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path / "agents")
    stray = tmp_path / "stray" / "workspace" / "doc.docx"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"doc")
    r = signed_client(app).post(
        "/v1/documents/wopi-url",
        json={"file_path": "workspace/doc.docx", "agent": "../stray", "edit": False},
    )
    assert r.status_code == 403


def test_wopiurl_symlink_out_of_agent_is_403(temp_db, tmp_path, monkeypatch):
    import config
    app = _make_url_app(monkeypatch, tmp_path, role="manager", username="alice")
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path / "agents")
    outside = tmp_path / "outside-doc.docx"
    outside.write_bytes(b"doc")
    ws = tmp_path / "agents" / "test-agent" / "workspace"
    ws.mkdir(parents=True)
    os.symlink(outside, ws / "link.docx")
    assert _ask_url(app, "workspace/link.docx").status_code == 403


def test_wopiurl_contributor_workspace_gets_edit(temp_db, tmp_path, monkeypatch):
    _seed_file(tmp_path, "workspace/x.docx")
    app = _make_url_app(monkeypatch, tmp_path, role="contributor", username="con")
    assert _ask_url(app, "workspace/x.docx", edit=True).json()["permissions"] == "edit"


# ---------------------------------------------------------------------------


def test_preview_mint_stamps_the_agent_of_the_path(temp_db, tmp_path, monkeypatch):
    """A meeting participant's preview names the participant's tree; the
    token's agent claim follows the path, not the parent chat's agent."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from auth.providers import UserContext, get_current_user
    from storage import database as db
    (tmp_path / "participant" / "workspace").mkdir(parents=True)
    (tmp_path / "participant" / "workspace" / "r.docx").write_bytes(b"doc")
    monkeypatch.setattr(db, "get_username_by_sub", lambda s: "alice")
    monkeypatch.setattr(db, "get_chat", lambda cid: {"id": cid, "agent": "parent", "session_id": ""})
    monkeypatch.setattr(db, "get_preview_event_by_file", lambda cid, fid: {"id": 1})
    monkeypatch.setattr("core.session.visibility.can_access_chat", lambda u, c: True)
    user = UserContext(sub="alice-sub", email="a@t.com", name="Alice", role="creator",
                       agents=["parent", "participant"],
                       agent_roles={"parent": "manager", "participant": "manager"})

    async def _stub():
        return user

    app = FastAPI()
    app.include_router(wopi.router)
    app.dependency_overrides[get_current_user] = _stub
    rel = "participant/workspace/r.docx"
    resp = signed_client(app).get(
        f"/v1/documents/preview-wopi-url?chat_id=c1&file_id={_encode_file_id(rel)}",
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "access_token" not in body["wopi_url"]
    assert wopi.validate_wopi_token(body["access_token"])["agent"] == "participant"
    assert body["access_token_ttl"] > 0


# ---------------------------------------------------------------------------
# The three mints read their stores and probe their paths off the loop
# ---------------------------------------------------------------------------


def _guard_loop(monkeypatch, owner, name):
    """Wrap ``owner.name`` to record, per call, whether it ran with an event
    loop running in its thread (on the loop) or not (a worker thread)."""
    import asyncio
    real = getattr(owner, name)
    on_loop: list[bool] = []

    def _guarded(*a, **kw):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return real(*a, **kw)
    monkeypatch.setattr(owner, name, _guarded)
    return on_loop


def test_the_workspace_mint_reads_off_the_loop(temp_db, tmp_path, monkeypatch):
    from storage import database as db
    _seed_file(tmp_path, "workspace/x.docx")
    app = _make_url_app(monkeypatch, tmp_path, role="manager", username="mgr")
    on_loop = _guard_loop(monkeypatch, db, "get_username_by_sub")
    resp = _ask_url(app, "workspace/x.docx")
    assert resp.status_code == 200 and resp.json()["permissions"] == "edit"
    assert on_loop and not any(on_loop)


def test_the_workspace_mint_names_the_agent_never_where_its_folder_resolves(temp_db, tmp_path, monkeypatch):
    """The minted rel starts with the agent's own name: an agent folder
    that is a link to another agent's folder, or out of the agents folder,
    mints nothing."""
    other = tmp_path / "other-agent" / "workspace" / "x.docx"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"theirs")
    os.symlink(tmp_path / "other-agent", tmp_path / "test-agent")
    app = _make_url_app(monkeypatch, tmp_path, role="manager", username="mgr")
    moved = "This agent's folder was moved, so its documents cannot open here."
    resp = _ask_url(app, "workspace/x.docx")
    assert resp.status_code == 403 and resp.json()["detail"] == moved
    (tmp_path / "test-agent").unlink()
    away = tmp_path.parent / f"{tmp_path.name}-disk2"
    (away / "workspace").mkdir(parents=True)
    (away / "workspace" / "x.docx").write_bytes(b"moved")
    os.symlink(away, tmp_path / "test-agent")
    resp = _ask_url(app, "workspace/x.docx")
    assert resp.status_code == 403 and resp.json()["detail"] == moved


def test_the_snapshot_mint_reads_off_the_loop(temp_db, tmp_path, monkeypatch):
    from services.media import preview_snapshots
    from storage import database as db
    client = _chat_mint_client(monkeypatch, tmp_path)
    monkeypatch.setattr(db, "get_preview_event_by_snapshot",
                        lambda cid, sid: {"filename": "r.xlsx"})
    monkeypatch.setattr(preview_snapshots, "snapshot_path", lambda cid, sid: tmp_path / "s")
    reads = [_guard_loop(monkeypatch, db, "get_chat"),
             _guard_loop(monkeypatch, db, "get_preview_event_by_snapshot")]
    resp = client.get("/v1/documents/snapshot-wopi-url?chat_id=c1&snapshot_id=abc")
    assert resp.status_code == 200, resp.text
    for on_loop in reads:
        assert on_loop and not any(on_loop)


def test_the_preview_mint_reads_off_the_loop(temp_db, tmp_path, monkeypatch):
    from storage import database as db
    client = _chat_mint_client(monkeypatch, tmp_path)
    _seed_file(tmp_path, "workspace/r.docx")
    monkeypatch.setattr(db, "get_preview_event_by_file", lambda cid, fid: {"id": 1})
    reads = [_guard_loop(monkeypatch, db, "get_chat"),
             _guard_loop(monkeypatch, db, "get_preview_event_by_file"),
             _guard_loop(monkeypatch, db, "get_username_by_sub")]
    fid = _encode_file_id("test-agent/workspace/r.docx")
    resp = client.get(f"/v1/documents/preview-wopi-url?chat_id=c1&file_id={fid}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["permissions"] == "edit"
    for on_loop in reads:
        assert on_loop and not any(on_loop)


# ---------------------------------------------------------------------------
# GET /v1/documents/chat-documents — the pane's documents and versions
# ---------------------------------------------------------------------------


def _listing_rig(monkeypatch, tmp_path, *, access=True):
    import json

    import config
    from services.media import preview_snapshots
    from storage import database as db
    client = _chat_mint_client(monkeypatch, tmp_path)
    monkeypatch.setattr("core.session.visibility.can_access_chat", lambda u, c: access)
    monkeypatch.setattr(config, "PREVIEW_SNAPSHOT_DIR", tmp_path / "snaps", raising=False)
    db.create_chat("c1", "alice-sub", "test-agent")
    src = _seed_file(tmp_path, "workspace/a.docx")

    def push(file_id, filename, generation, snapshot=True, dismissed=False):
        sid = preview_snapshots.create_snapshot("c1", src) if snapshot else ""
        data = {"type": "document_preview", "file_id": file_id, "filename": filename,
                "download_url": f"/v1/media/{file_id}", "snapshot_id": sid,
                "generation": generation}
        if dismissed:
            data["dismissed"] = True
        db.add_chat_message("c1", "event", "", event_type="document_preview", event_data=json.dumps(data))
        return sid
    return client, push


def test_the_listing_numbers_versions_and_orders_documents(temp_db, tmp_path, monkeypatch):
    from services.media import preview_snapshots
    from storage import database as db
    client, push = _listing_rig(monkeypatch, tmp_path)
    a1 = push("fa", "a.docx", 1000)  # before any message of the person: turn 1
    db.add_chat_message("c1", "user", "write the sheet")
    push("fb", "b.xlsx", 2000, snapshot=False)
    db.add_chat_message("c1", "user", "again")
    push("fa", "a.docx", 2500, dismissed=True)
    a2 = push("fa", "a-renamed.docx", 3000)
    preview_snapshots.delete_snapshot("c1", a1)

    resp = client.get("/v1/documents/chat-documents?chat_id=c1")
    assert resp.status_code == 200, resp.text
    docs = resp.json()["documents"]
    assert [d["file_id"] for d in docs] == ["fa", "fb"]
    fa = docs[0]
    assert fa["filename"] == "a-renamed.docx" and fa["download_url"] == "/v1/media/fa"
    assert fa["generation"] == 3000
    assert [(v["version"], v["turn"], v["available"], v["snapshot_id"]) for v in fa["versions"]] == [
        (2, 2, True, a2), (1, 1, False, a1)]
    fb = docs[1]["versions"]
    assert [(v["version"], v["turn"], v["available"]) for v in fb] == [(1, 1, False)]
    assert "wopi_url" not in resp.text and "access_token" not in resp.text


def test_the_listing_is_gated_by_the_chat(temp_db, tmp_path, monkeypatch):
    from storage import database as db
    client, _push = _listing_rig(monkeypatch, tmp_path, access=False)
    assert client.get("/v1/documents/chat-documents?chat_id=c1").status_code == 403
    monkeypatch.setattr(db, "get_chat", lambda cid: None)
    assert client.get("/v1/documents/chat-documents?chat_id=nope").status_code == 404


def test_the_listing_reads_off_the_loop(temp_db, tmp_path, monkeypatch):
    from storage import database as db
    client, push = _listing_rig(monkeypatch, tmp_path)
    push("fa", "a.docx", 1000)
    reads = [_guard_loop(monkeypatch, db, "get_chat"),
             _guard_loop(monkeypatch, db, "get_chat_preview_listing_rows")]
    assert client.get("/v1/documents/chat-documents?chat_id=c1").status_code == 200
    for on_loop in reads:
        assert on_loop and not any(on_loop)


def test_an_earlier_rounds_document_opens_from_the_runs_page(temp_db, tmp_path, monkeypatch):
    # Each round of a multi-turn task run has its own task- chat on one
    # session, and the page shows them all: a card from round 1 opens
    # (listing, live mint, version mint) from round 2's page.
    import json

    import config
    from api.media import wopi
    from auth import tokens
    from services.media import preview_snapshots
    from storage import database as db
    client = _chat_mint_client(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "PREVIEW_SNAPSHOT_DIR", tmp_path / "snaps", raising=False)
    runs = {"r1": {"id": "r1", "chat_id": "task-r1", "session_id": "s", "started_at": "1"},
            "r2": {"id": "r2", "chat_id": "task-r2", "session_id": "s", "started_at": "2"},
            "rx": {"id": "rx", "chat_id": "task-rx", "session_id": "other", "started_at": "1"}}
    monkeypatch.setattr(db, "get_run", runs.get)
    monkeypatch.setattr(db, "list_runs", lambda limit=50, session_id=None, **_kw: [
        r for r in runs.values() if r["session_id"] == session_id])
    rel = "test-agent/workspace/a.docx"
    src = _seed_file(tmp_path, "workspace/a.docx")
    fid = _encode_file_id(rel)
    for cid in ("task-r1", "task-r2", "task-rx"):
        db.create_chat(cid, "alice-sub", "test-agent")
    sid = preview_snapshots.create_snapshot("task-r1", src)
    db.add_chat_message("task-r1", "user", "round one")
    db.add_chat_message("task-r1", "event", "", event_type="document_preview", event_data=json.dumps({
        "type": "document_preview", "file_id": fid, "filename": "a.docx",
        "download_url": "/v1/media/a", "snapshot_id": sid, "generation": 1000}))
    db.add_chat_message("task-r2", "user", "round two")

    docs = client.get("/v1/documents/chat-documents?chat_id=task-r2").json()["documents"]
    assert [(d["file_id"], [(v["snapshot_id"], v["turn"], v["available"]) for v in d["versions"]])
            for d in docs] == [(fid, [(sid, 1, True)])]

    live = client.get(f"/v1/documents/preview-wopi-url?chat_id=task-r2&file_id={fid}")
    assert live.status_code == 200, live.text
    claims = tokens.decode(live.json()["access_token"], tokens.WOPI)
    assert claims["chat_id"] == "task-r1"

    # Round 2 pushes the same file: the listing numbers the versions and
    # counts the turns across the rounds, and the live token names the
    # newest round holding a push.
    sid2 = preview_snapshots.create_snapshot("task-r2", src)
    db.add_chat_message("task-r2", "event", "", event_type="document_preview", event_data=json.dumps({
        "type": "document_preview", "file_id": fid, "filename": "a.docx",
        "download_url": "/v1/media/a", "snapshot_id": sid2, "generation": 1001}))
    docs = client.get("/v1/documents/chat-documents?chat_id=task-r2").json()["documents"]
    assert [(v["snapshot_id"], v["version"], v["turn"], v["available"]) for v in docs[0]["versions"]] \
        == [(sid2, 2, 2, True), (sid, 1, 1, True)]
    live = client.get(f"/v1/documents/preview-wopi-url?chat_id=task-r2&file_id={fid}")
    claims = tokens.decode(live.json()["access_token"], tokens.WOPI)
    assert claims["chat_id"] == "task-r2"

    version = client.get(f"/v1/documents/snapshot-wopi-url?chat_id=task-r2&snapshot_id={sid}")
    assert version.status_code == 200, version.text
    claims = tokens.decode(version.json()["access_token"], tokens.WOPI)
    assert claims["file_path"] == wopi.snapshot_rel_path("task-r1", sid)

    # A run on another session is not on the page.
    assert client.get("/v1/documents/chat-documents?chat_id=task-rx").json()["documents"] == []
    assert client.get(
        f"/v1/documents/preview-wopi-url?chat_id=task-rx&file_id={fid}").status_code == 404
    assert client.get(
        f"/v1/documents/snapshot-wopi-url?chat_id=task-rx&snapshot_id={sid}").status_code == 404


# ---------------------------------------------------------------------------
# Generation-keyed ids: the pane's live loads open the newest push's document
# ---------------------------------------------------------------------------


def _keyed(rel: str, generation: int) -> str:
    return _encode_file_id(f"{rel}\n{generation}")


def _gen_token(rel: str, generation: int, **kw) -> str:
    """An edit token for Bob opening the document of one generation."""
    from api.media import wopi
    return wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent",
                                  generation=generation, **kw)[0]


def test_a_wopi_id_is_bare_or_keyed_by_digits_after_its_last_newline():
    from api.media import wopi
    rel = "test-agent/workspace/x.docx"
    assert wopi.decode_wopi_id(_encode_file_id(rel)) == (rel, 0)
    assert wopi.decode_wopi_id(_keyed(rel, 1791234640123)) == (rel, 1791234640123)
    assert wopi.encode_wopi_id(rel, 7) == _keyed(rel, 7)
    assert wopi.encode_wopi_id(rel) == wopi.encode_wopi_id(rel, 0) == _encode_file_id(rel)
    assert wopi.decode_wopi_id(_encode_file_id("a\nb\n5")) == ("a\nb", 5)
    for bad in (f"{rel}\nabc", f"{rel}\n", f"{rel}\n12x", f"{rel}\n{'9' * 21}", f"{rel}\n٣"):
        with pytest.raises(ValueError):
            wopi.decode_wopi_id(_encode_file_id(bad))
    with pytest.raises(ValueError):
        wopi.decode_wopi_id(base64.urlsafe_b64encode(b"\xff\xfe").decode())


def test_a_keyed_id_answers_every_route_with_its_generations_token(temp_db, tmp_path, monkeypatch):
    client, target, _bare, _token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    fid = _keyed("test-agent/workspace/x.docx", 42)
    token = _gen_token("test-agent/workspace/x.docx", 42)
    info = client.get(f"/wopi/files/{fid}?access_token={token}")
    assert info.status_code == 200
    assert info.json()["BaseFileName"] == "x.docx"
    assert _fetch(client, fid, token) == b"agent bytes"
    lock = client.post(f"/wopi/files/{fid}?access_token={token}",
                       headers={"X-WOPI-Override": "LOCK", "X-WOPI-Lock": "L1"})
    assert lock.status_code == 200
    resp = _save(client, fid, token, b"person bytes", info.json()["LastModifiedTime"], **{"X-WOPI-Lock": "L1"})
    assert resp.status_code == 200
    assert target.read_bytes() == b"person bytes"


def test_a_token_opens_only_its_own_generations_document(temp_db, tmp_path, monkeypatch):
    """A token minted for one push's document cannot open another push's
    (nor make Collabora open new documents of its file by varying the
    suffix, filling the per-document tables): 403 on every route, before
    any table is touched."""
    from api.media import wopi
    client, _target, bare, bare_token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    rel = "test-agent/workspace/x.docx"
    token = _gen_token(rel, 41)
    for tok, fid in ((token, _keyed(rel, 42)), (token, bare), (bare_token, _keyed(rel, 41))):
        assert client.get(f"/wopi/files/{fid}?access_token={tok}").status_code == 403
        assert client.get(f"/wopi/files/{fid}/contents?access_token={tok}").status_code == 403
        assert _save(client, fid, tok, b"x").status_code == 403
        lock = client.post(f"/wopi/files/{fid}?access_token={tok}",
                           headers={"X-WOPI-Override": "LOCK", "X-WOPI-Lock": "L"})
        assert lock.status_code == 403
    pw.assert_not_awaited()
    assert not wopi._stable_times and not wopi._doc_bases and not wopi._wopi_locks
    assert client.get(f"/wopi/files/{_keyed(rel, 41)}?access_token={token}").status_code == 200


def test_another_spelling_of_the_same_id_is_refused(temp_db, tmp_path, monkeypatch):
    """Collabora keys a document by the id's text: leading zeros in the
    generation, or base64's unused trailing bits, would be other documents
    of the same path and generation. Only the encoder's own id opens."""
    import base64

    from api.media import wopi
    client, _target, _bare, _token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    rel = "test-agent/workspace/x.docx"
    token = _gen_token(rel, 7)
    good = wopi.encode_wopi_id(rel, 7)
    zeros = _encode_file_id(f"{rel}\n007")
    raw = base64.urlsafe_b64decode(good + "=" * (-len(good) % 4))
    alias = next(c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
                 if (cand := good[:-1] + c) != good
                 and base64.urlsafe_b64decode(cand + "=" * (-len(cand) % 4)) == raw)
    alias_id = good[:-1] + alias
    assert client.get(f"/wopi/files/{good}?access_token={token}").status_code == 200
    for fid in (zeros, alias_id):
        assert client.get(f"/wopi/files/{fid}?access_token={token}").status_code == 403
        assert _save(client, fid, token, b"x").status_code == 403
    pw.assert_not_awaited()


def test_a_pass_with_no_generation_opens_nothing(temp_db, tmp_path, monkeypatch):
    """A pass with no generation claim opens no document of its own path,
    bare or keyed, and no other path."""
    import time as _time

    import jwt

    import config
    client, _target, _bare, _token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    rel = "test-agent/workspace/x.docx"
    now = int(_time.time())
    legacy = jwt.encode({"purpose": "wopi", "file_path": rel, "user_sub": "user-bob-sub",
                         "user_name": "Bob", "permissions": "edit", "agent": "test-agent",
                         "iat": now, "exp": now + 600}, config.WOPI_SECRET, algorithm="HS256")
    for fid in (_keyed(rel, 7), _keyed(rel, 8), _encode_file_id(rel)):
        assert client.get(f"/wopi/files/{fid}?access_token={legacy}").status_code == 403
    other = _encode_file_id("test-agent/workspace/other.docx")
    assert client.get(f"/wopi/files/{other}?access_token={legacy}").status_code == 403


def test_a_keyed_id_never_opens_a_path_beyond_the_tokens(temp_db, tmp_path, monkeypatch):
    from api.media import wopi
    client, _target, _bare, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    (tmp_path / "test-agent" / "workspace" / "x.docx.d").mkdir()
    (tmp_path / "test-agent" / "workspace" / "x.docx.d" / "secret.docx").write_bytes(b"secret")
    dir_token, _ = wopi.create_wopi_token("test-agent/workspace", "user-bob-sub", "Bob", "edit", "test-agent")
    cases = [
        (token, _keyed("test-agent/workspace/x.docx.d/secret.docx", 1)),
        (dir_token, _keyed("test-agent/workspace/x.docx", 1)),
        (token, _encode_file_id("test-agent/workspace/x.docx\nabc")),
        (token, _keyed(".preview-snapshots/chat-1/abc", 1)),
    ]
    for tok, fid in cases:
        assert client.get(f"/wopi/files/{fid}?access_token={tok}").status_code == 403
        assert client.get(f"/wopi/files/{fid}/contents?access_token={tok}").status_code == 403
        assert _save(client, fid, tok, b"x").status_code == 403
        lock = client.post(f"/wopi/files/{fid}?access_token={tok}",
                           headers={"X-WOPI-Override": "LOCK", "X-WOPI-Lock": "L"})
        assert lock.status_code == 403
    pw.assert_not_awaited()


def test_a_lingering_old_generation_cannot_save_over_a_new_push(temp_db, tmp_path, monkeypatch):
    # The document of an earlier push still open on another device: its save
    # after the agent's next push is refused, the new push's view saves.
    client, target, _bare, _token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    rel = "test-agent/workspace/x.docx"
    old, new = _keyed(rel, 1), _keyed(rel, 2)
    old_token, new_token = _gen_token(rel, 1), _gen_token(rel, 2)
    old_loaded = _loaded_time(client, old, old_token)
    assert _fetch(client, old, old_token) == b"agent bytes"
    _agent_rewrite(target)
    new_loaded = _loaded_time(client, new, new_token)
    assert _fetch(client, new, new_token) == b"the agent's rewrite"
    for stamp in (old_loaded, new_loaded):
        resp = _save(client, old, old_token, b"stale edits", stamp)
        assert resp.status_code == 409
        assert resp.json() == {"COOLStatusCode": 1010}
    assert target.read_bytes() == b"the agent's rewrite"
    resp = _save(client, new, new_token, b"fresh edits", new_loaded)
    assert resp.status_code == 200
    assert target.read_bytes() == b"fresh edits"


def test_a_save_through_a_keyed_id_refreshes_the_chats_version(temp_db, tmp_path, monkeypatch):
    client, _target, _bare, _token, _sid, jobs, copy = _pane_save_rig(monkeypatch, tmp_path)
    fid = _keyed("test-agent/workspace/x.docx", 9)
    token = _gen_token("test-agent/workspace/x.docx", 9, chat_id="chat-p")
    resp = _save(client, fid, token, b"edited by the person", _loaded_time(client, fid, token))
    assert resp.status_code == 200
    assert jobs == [("chat-p", "preview_version_refresh", True)]
    assert copy.read_bytes() == b"edited by the person"


def test_the_preview_mint_opens_the_newest_push_of_the_file(temp_db, tmp_path, monkeypatch):
    import urllib.parse
    from collections import OrderedDict

    from api.hooks import preview
    from storage import database as db
    monkeypatch.setattr(preview, "_pushed_generations", OrderedDict())
    client = _chat_mint_client(monkeypatch, tmp_path)
    _seed_file(tmp_path, "workspace/r.docx")
    rel = "test-agent/workspace/r.docx"
    fid = _encode_file_id(rel)
    row = {"id": 1, "generation": 5}
    monkeypatch.setattr(db, "get_preview_event_by_file", lambda cid, f: dict(row))

    def opened():
        url = client.get(f"/v1/documents/preview-wopi-url?chat_id=c1&file_id={fid}").json()["wopi_url"]
        src = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["WOPISrc"][0]
        return src.rsplit("/", 1)[-1]

    # After a restart: the row's generation, which seeds the noted map.
    assert opened() == _keyed(rel, 5)
    assert preview.pushed_generation(fid) == 5
    # Another chat's newer row replaces an older seed (chats mint in any
    # order after a restart), and the document its push opened is the one
    # its stored URL names, not its push time.
    row.update(generation=8, wopi_url=(
        "https://c/browser/dist/cool.html?WOPISrc=" + urllib.parse.quote(
            f"https://w/wopi/files/{_keyed(rel, 7)}", safe="") + "&closebutton=0"))
    assert opened() == _keyed(rel, 7)
    row.update(generation=6, wopi_url="")
    assert opened() == _keyed(rel, 7)
    # A push this process made later, in this chat or another: its row may
    # not be stored yet. An older note never wins.
    preview.note_pushed_generation(fid, 9, "abc")
    assert opened() == _keyed(rel, 9)
    preview.note_pushed_generation(fid, 3)
    assert opened() == _keyed(rel, 9)
    row.update(generation=0)
    preview._pushed_generations.clear()
    assert opened() == fid


def test_the_workspace_tab_opens_the_panes_document(temp_db, tmp_path, monkeypatch):
    import urllib.parse

    from api.hooks import preview
    app = _make_url_app(monkeypatch, tmp_path, role="manager", username="alice")
    _seed_file(tmp_path, "workspace/x.docx")
    fid = _encode_file_id("test-agent/workspace/x.docx")

    def opened():
        body = _ask_url(app, "workspace/x.docx").json()
        assert body["file_id"] == fid
        src = urllib.parse.parse_qs(urllib.parse.urlparse(body["wopi_url"]).query)["WOPISrc"][0]
        return src.rsplit("/", 1)[-1]

    assert opened() == fid
    preview.note_pushed_generation(fid, 77, "abc")
    assert opened() == _keyed("test-agent/workspace/x.docx", 77)


def test_a_lingering_views_refused_saves_log_once_a_minute(temp_db, tmp_path, monkeypatch, caplog):
    client, target, _bare, _token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    fid = _keyed("test-agent/workspace/x.docx", 1)
    token = _gen_token("test-agent/workspace/x.docx", 1)
    loaded = _loaded_time(client, fid, token)
    _fetch(client, fid, token)
    _agent_rewrite(target)
    with caplog.at_level("INFO", logger="otodock"):
        for _ in range(3):
            assert _save(client, fid, token, b"stale", loaded).status_code == 409
    assert caplog.text.count("changed since it was loaded") == 1


# ---------------------------------------------------------------------------
# The token in the header, and the person behind it
# ---------------------------------------------------------------------------


def test_a_token_in_the_header_alone_is_an_unsigned_call(temp_db, tmp_path, monkeypatch):
    """A frame posted with ``access_header`` puts the token in no URI, and
    Collabora signs only a call whose URI carries ``access_token``: the
    header-only call is unsigned, refused by default, and taken from the
    header only while ``WOPI_ACCEPT_UNSIGNED`` is on and Collabora has no
    key. No token at all is 401, never a validation error."""
    import config
    from tests.media.wopi_signing import discovery
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    auth = {"Authorization": f"Bearer {token}"}
    assert client.get(f"/wopi/files/{file_id}", headers=auth).status_code == 401
    signing(monkeypatch, discovery(None))
    monkeypatch.setattr(config, "WOPI_ACCEPT_UNSIGNED", True, raising=False)
    info = client.get(f"/wopi/files/{file_id}", headers=auth)
    assert info.status_code == 200
    assert client.get(f"/wopi/files/{file_id}/contents", headers=auth).content == b"agent bytes"
    lock = client.post(f"/wopi/files/{file_id}",
                       headers={**auth, "X-WOPI-Override": "LOCK", "X-WOPI-Lock": "L1"})
    assert lock.status_code == 200
    resp = client.post(f"/wopi/files/{file_id}/contents", content=b"edited", headers={
        **auth, "X-WOPI-Lock": "L1", "X-COOL-WOPI-Timestamp": info.json()["LastModifiedTime"]})
    assert resp.status_code == 200 and target.read_bytes() == b"edited"
    for method, path in (("get", f"/wopi/files/{file_id}"), ("get", f"/wopi/files/{file_id}/contents"),
                         ("post", f"/wopi/files/{file_id}/contents"), ("post", f"/wopi/files/{file_id}")):
        assert getattr(client, method)(path).status_code == 401


def _person(email="pat@t.com", **kw):
    from storage import database as task_store
    return task_store.create_local_user(email, "Pat Person", "Pat", "member", "x", **kw)


def _token_for(sub, iat, rel="test-agent/workspace/x.docx"):
    import jwt

    import config
    return jwt.encode({"purpose": "wopi", "file_path": rel, "generation": 0, "user_sub": sub,
                       "user_name": "Pat", "permissions": "edit", "agent": "test-agent",
                       "iat": iat, "exp": iat + 3600}, config.WOPI_SECRET, algorithm="HS256")


def test_a_token_stops_at_its_persons_sign_out_everywhere(temp_db, tmp_path, monkeypatch):
    """A sign out everywhere (the person's token epoch) ends their WOPI
    tokens on every route, whatever reaches the WOPI host: the editor's
    relay is not in front of Collabora's own calls."""
    import time as _time

    from api.media import wopi
    from storage import database as task_store
    client, _target, file_id, _token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    monkeypatch.setattr("api.media.wopi_access._person_holds_now", _REAL_PERSON_HOLDS["fn"])
    sub = _person()
    token = _token_for(sub, int(_time.time()) - 3)
    assert client.get(f"/wopi/files/{file_id}?access_token={token}").status_code == 200
    task_store.bump_token_epoch(sub)
    wopi._holders.answers.clear()
    assert client.get(f"/wopi/files/{file_id}?access_token={token}").status_code == 401
    assert client.get(f"/wopi/files/{file_id}/contents?access_token={token}").status_code == 401
    assert _save(client, file_id, token, b"x").status_code == 401
    pw.assert_not_awaited()


def test_a_held_or_gone_person_is_refused_and_no_person_is_not_judged(temp_db, tmp_path, monkeypatch):
    import asyncio
    import time as _time

    from api.media import wopi
    monkeypatch.setattr("api.media.wopi_access._person_holds_now", _REAL_PERSON_HOLDS["fn"])
    held = _person("held@t.com", must_change_password=True)
    free = _person("free@t.com")
    now = int(_time.time())

    async def _go():
        return [await wopi.person_holds(sub, now) for sub in (
            held, free, "gone-sub", "agent", "api-key", "session:abc", "")]

    assert asyncio.run(_go()) == [False, True, False, True, True, True, False]
    assert asyncio.run(wopi.person_holds(free, None)) is False


def test_a_person_whose_sub_spells_a_principal_is_still_judged(monkeypatch):
    """An identity provider's raw sub could be "agent": a users row bearing
    the sub is a person, judged on their timeline and their gate."""
    import time as _time

    from storage import database as task_store
    monkeypatch.setattr(task_store, "get_user", lambda sub: {
        "sub": sub, "auth_provider": "local", "must_change_password": True} if sub == "agent" else None)
    now = int(_time.time())
    assert _REAL_PERSON_HOLDS["fn"]("agent", now) is False
    assert _REAL_PERSON_HOLDS["fn"]("api-key", now) is True
    assert _REAL_PERSON_HOLDS["fn"]("gone", now) is False


@pytest.mark.asyncio
async def test_the_person_is_read_once_per_issue_time_and_a_failure_is_not_kept(monkeypatch):
    import asyncio

    from api.media import wopi
    calls = []

    def _slow(sub, iat):
        calls.append((sub, iat))
        import time as _time
        _time.sleep(0.05)
        return True

    monkeypatch.setattr("api.media.wopi_access._person_holds_now", _slow)
    answers = await asyncio.gather(*(wopi.person_holds("pat", 7) for _ in range(20)))
    assert answers == [True] * 20 and calls == [("pat", 7)]
    assert await wopi.person_holds("pat", 7) is True and len(calls) == 1

    def _down(sub, iat):
        calls.append("down")
        raise psycopg.OperationalError("store down")

    monkeypatch.setattr("api.media.wopi_access._person_holds_now", _down)
    assert await wopi.person_holds("pat", 8) is False
    assert await wopi.person_standing("pat", 8) is None
    assert calls.count("down") == 2          # a failure refuses, and is read again
    # Every answer expires: the forced change can clear with the same cookie.
    wopi._holders.answers[("pat", 7, "")] = (True, 0.0)
    assert await wopi.person_holds("pat", 7) is False
    # An epoch bump can drop a person's kept answers at once.
    wopi._holders.answers[("pat", 9, "")] = (True, float("inf"))
    wopi._holders.answers[("kim", 9, "")] = (True, float("inf"))
    wopi.forget_person("pat")
    assert ("pat", 9, "") not in wopi._holders.answers and ("kim", 9, "") in wopi._holders.answers
    # The sites that bump an epoch call the holder cache's forget once; the
    # WOPI cache hears it from there.
    from auth import token_holder
    token_holder.forget("kim")
    assert ("kim", 9, "") not in wopi._holders.answers


@pytest.mark.asyncio
async def test_a_forget_during_a_read_in_flight_keeps_nothing(monkeypatch):
    """The read may predate the change that caused the forget: its answer
    reaches the requests that waited for it and no one else, and a request
    arriving after the forget starts its own read. The overtaken read lands
    last here, and still keeps nothing."""
    import asyncio

    from api.media import wopi
    wopi._holders.answers.clear()
    wopi._holders.reads.clear()
    started = threading.Event()                      # the reads run on the DB executor's threads
    releases = [threading.Event(), threading.Event()]
    calls = []

    def _slow(sub, iat):
        n = len(calls)
        calls.append((sub, iat))
        started.set()
        releases[n].wait(5)
        return n == 1                                # the overtaken read says no, the late one yes

    async def _reading():
        while not started.is_set():  # noqa: ASYNC110  # a thread sets this event: there is nothing to await
            await asyncio.sleep(0.005)

    monkeypatch.setattr("api.media.wopi_access._person_holds_now", _slow)
    first = asyncio.ensure_future(wopi.person_standing("pat", 7))
    await _reading()
    wopi.forget_person("pat")                        # the epoch moved under the read
    started.clear()
    second = asyncio.ensure_future(wopi.person_standing("pat", 7))
    await _reading()                                 # the late request reads for itself
    releases[1].set()
    assert await second is True
    releases[0].set()
    assert await first is False
    assert calls == [("pat", 7), ("pat", 7)]
    assert wopi._holders.answers[("pat", 7, "")][0] is True   # the late read's answer is the one kept
    assert not wopi._holders.reads


def test_the_mints_claim_the_generation_their_url_opens(temp_db, tmp_path, monkeypatch):
    import urllib.parse

    from api.hooks import preview
    from auth import tokens
    app = _make_url_app(monkeypatch, tmp_path, role="manager", username="alice")
    _seed_file(tmp_path, "workspace/x.docx")
    fid = _encode_file_id("test-agent/workspace/x.docx")
    preview.note_pushed_generation(fid, 77, "abc")
    body = _ask_url(app, "workspace/x.docx").json()
    src = urllib.parse.parse_qs(urllib.parse.urlparse(body["wopi_url"]).query)["WOPISrc"][0]
    claims = tokens.decode(body["access_token"], tokens.WOPI)
    assert src.rsplit("/", 1)[-1] == _keyed("test-agent/workspace/x.docx", 77)
    assert claims["generation"] == 77


def test_the_per_document_tables_stay_bounded(monkeypatch, tmp_path):
    """The lock table, the answered times and the document bases are kept
    per document (raw id): each stays at its bound, the expired locks and
    then the oldest entries out first."""
    import os as _os
    import time as _time

    from api.media import wopi
    monkeypatch.setattr("api.media.wopi_access._WOPI_LOCKS_MAX", 8)
    monkeypatch.setattr("api.media.wopi_bases._STABLE_TIMES_MAX", 8)
    for i in range(20):
        wopi._set_lock(f"id-{i}", f"L{i}")
    assert len(wopi._wopi_locks) == 8 and "id-19" in wopi._wopi_locks and "id-0" not in wopi._wopi_locks
    wopi._wopi_locks["id-12"]["expires"] = _time.time() - 1
    wopi._set_lock("id-new", "Ln")
    assert "id-12" not in wopi._wopi_locks and "id-13" in wopi._wopi_locks
    for i in range(20):
        wopi._note_doc_base(f"id-{i}", f"h{i}")
    assert list(wopi._doc_bases) == [f"id-{i}" for i in range(12, 20)]
    (tmp_path / "f").write_bytes(b"bytes")
    fd = _os.open(tmp_path / "f", _os.O_RDONLY)
    try:
        st = _os.fstat(fd)
        for i in range(20):
            wopi._stable_last_modified(f"id-{i}", fd, st)
    finally:
        _os.close(fd)
    assert len(wopi._stable_times) == 8 and "id-19" in wopi._stable_times


def test_a_file_on_the_sessions_machine_is_edited_only_by_its_person():
    """A host-cache document is a file on the session's own machine: a
    teammate who can open the chat (an agent-scope run's chat opens to
    every user of the agent) views it, and a run with no person edits
    nothing there."""
    from api.media.wopi import live_permissions
    rule = lambda user, role, person: live_permissions(
        "x.docx", role, user, "agent-1", host_cache=True, session_person=person)
    assert rule("alice", "editor", "alice") == "edit"
    assert rule("bob", "manager", "alice") == "view"
    assert rule("alice", "viewer", "alice") == "view"
    assert rule("alice", "editor", "") == "view"
    assert rule("", "editor", "") == "view"


# ---------------------------------------------------------------------------
# What a token's person may do with its document now: the rule that made the
# token, at the person's role now, on every route
# ---------------------------------------------------------------------------


def _judged_for_real(monkeypatch):
    """The real person check and the real judgement of their document."""
    monkeypatch.setattr("api.media.wopi_access._person_holds_now", _REAL_PERSON_HOLDS["fn"])
    monkeypatch.setattr("api.media.wopi_access._standing_now", _REAL_STANDING["fn"])


def _member(role, email="pat@t.com"):
    """A person of test-agent with ``role``."""
    from storage import database as task_store
    sub = _person(email)
    task_store.add_user_agent(sub, "test-agent", role, "test")
    return sub


def _lock_op(client, file_id, token, override, lock="L1"):
    return client.post(f"/wopi/files/{file_id}?access_token={token}",
                       headers={"X-WOPI-Override": override, "X-WOPI-Lock": lock})


def test_a_person_lowered_to_reading_keeps_the_view_and_cannot_save(temp_db, tmp_path, monkeypatch):
    """An editor lowered to viewer: the open document goes on reading, a
    save is refused with the answer a read-only token gets and writes
    nothing, a lock is neither taken nor renewed, and the editor still gives
    back the lock it holds."""
    from api.media import wopi
    from storage import database as task_store
    client, target, file_id, _token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    _judged_for_real(monkeypatch)
    wopi._wopi_locks.clear()
    sub = _member("editor")
    token, _ = wopi.create_wopi_token("test-agent/workspace/x.docx", sub, "Pat", "edit", "test-agent")
    info = client.get(f"/wopi/files/{file_id}?access_token={token}")
    assert info.status_code == 200 and info.json()["UserCanWrite"] is True
    assert _lock_op(client, file_id, token, "LOCK").status_code == 200

    task_store.set_user_agent_role(sub, "test-agent", "viewer")
    wopi.forget_person(sub)                          # what the offboarding event does

    info = client.get(f"/wopi/files/{file_id}?access_token={token}")
    assert info.status_code == 200 and info.json()["UserCanWrite"] is False
    assert client.get(f"/wopi/files/{file_id}/contents?access_token={token}").content == b"agent bytes"
    resp = _save(client, file_id, token, b"x", **{"X-WOPI-Lock": "L1"})
    assert resp.status_code == 403 and resp.json()["detail"] == "Write permission required"
    pw.assert_not_awaited()
    assert target.read_bytes() == b"agent bytes"
    assert _lock_op(client, file_id, token, "REFRESH_LOCK").status_code == 403
    assert _lock_op(client, file_id, token, "LOCK", "L2").status_code == 403
    assert _lock_op(client, file_id, token, "UNLOCK").status_code == 200
    assert wopi._get_lock(file_id) is None


def test_a_person_removed_from_the_agent_is_refused_on_every_route(temp_db, tmp_path, monkeypatch):
    """A person removed from the agent: every request of their open
    document is refused at once and nothing is written. Their editor can
    still give back the lock it took, so the lock keeps no one out."""
    from api.media import wopi
    from storage import database as task_store
    client, target, file_id, _token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    _judged_for_real(monkeypatch)
    wopi._wopi_locks.clear()
    sub = _member("editor")
    token, _ = wopi.create_wopi_token("test-agent/workspace/x.docx", sub, "Pat", "edit", "test-agent")
    assert client.get(f"/wopi/files/{file_id}?access_token={token}").status_code == 200
    assert _lock_op(client, file_id, token, "LOCK").status_code == 200

    task_store.set_user_agents(sub, [], "test")
    wopi.forget_person(sub)

    assert client.get(f"/wopi/files/{file_id}?access_token={token}").status_code == 401
    assert client.get(f"/wopi/files/{file_id}/contents?access_token={token}").status_code == 401
    assert _save(client, file_id, token, b"x", **{"X-WOPI-Lock": "L1"}).status_code == 401
    for override in ("GET_LOCK", "LOCK", "REFRESH_LOCK"):
        assert _lock_op(client, file_id, token, override).status_code == 401, override
    pw.assert_not_awaited()
    assert target.read_bytes() == b"agent bytes"
    assert _lock_op(client, file_id, token, "UNLOCK").status_code == 200
    assert wopi._get_lock(file_id) is None


def test_a_chats_documents_follow_the_chats_own_rule(temp_db, tmp_path, monkeypatch):
    """A document of a chat's pane, and a version of it, are judged by the
    chat's own access rule, and a save by the live document rule, at the
    person's role now."""
    from api.media import wopi
    from storage import database as task_store
    client, _target, file_id, _token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    _judged_for_real(monkeypatch)
    sub = _member("editor")
    task_store.create_chat("pool", "agent::test-agent", "test-agent")
    live, _ = wopi.create_wopi_token("test-agent/workspace/x.docx", sub, "Pat", "edit", "test-agent",
                                     chat_id="pool")
    version = {"user_sub": sub, "agent": "test-agent", "permissions": "view",
               "file_path": wopi.snapshot_rel_path("pool", "s1")}
    assert asyncio.run(wopi.document_standing(version)) == "view"
    assert client.get(f"/wopi/files/{file_id}?access_token={live}").json()["UserCanWrite"] is True

    task_store.set_user_agent_role(sub, "test-agent", "viewer")
    wopi.forget_person(sub)
    assert client.get(f"/wopi/files/{file_id}?access_token={live}").json()["UserCanWrite"] is False
    assert _save(client, file_id, live, b"x").status_code == 403

    task_store.set_user_agents(sub, [], "test")
    wopi.forget_person(sub)
    assert client.get(f"/wopi/files/{file_id}?access_token={live}").status_code == 401
    assert asyncio.run(wopi.document_standing(version)) == ""
    pw.assert_not_awaited()


def test_the_answer_is_kept_seconds_and_dropped_at_the_events(temp_db, tmp_path, monkeypatch):
    """One store read answers a burst. A change no event names shows once
    the answer's seconds pass. The offboarding event, an epoch move and an
    agent deleted drop it at once. A store that cannot be read refuses and
    keeps nothing."""
    from types import SimpleNamespace

    from api.media import wopi
    from auth import token_holder
    from services.agents import offboarding
    from storage import database as task_store
    _wopi_config(monkeypatch, tmp_path)
    reads: list = []

    def _counted(*key):
        reads.append(key)
        return _REAL_STANDING["fn"](*key)

    monkeypatch.setattr("api.media.wopi_access._standing_now", _counted)
    sub = _member("editor")
    claims = {"user_sub": sub, "agent": "test-agent", "file_path": "test-agent/workspace/x.docx",
              "permissions": "edit"}

    async def _burst():
        return await asyncio.gather(*(wopi.document_standing(claims) for _ in range(10)))

    def _now():
        return asyncio.run(wopi.document_standing(claims))

    assert asyncio.run(_burst()) == ["edit"] * 10 and len(reads) == 1
    task_store.set_user_agent_role(sub, "test-agent", "viewer")
    assert _now() == "edit"                          # kept for its seconds
    monkeypatch.setattr(offboarding, "_subscribers", {})
    wopi.register_offboarding()
    priority, on_offboard = offboarding._subscribers["documents"]
    assert priority == 1
    asyncio.run(on_offboard(SimpleNamespace(sub=sub, reason="demoted")))
    assert _now() == "view"
    task_store.set_user_agent_role(sub, "test-agent", "editor")   # a promotion names no event
    assert _now() == "view"
    for key, (answer, _until) in list(wopi._documents.answers.items()):
        wopi._documents.answers[key] = (answer, 0.0)
    assert _now() == "edit"
    task_store.set_user_agent_role(sub, "test-agent", "viewer")
    token_holder.forget(sub)                         # an epoch move
    assert _now() == "view"
    task_store.set_user_agent_role(sub, "test-agent", "editor")
    wopi.forget_agent("test-agent")                  # the agent deleted
    assert _now() == "edit"

    def _down(*key):
        raise psycopg.OperationalError("store down")

    monkeypatch.setattr("api.media.wopi_access._standing_now", _down)
    wopi.forget_agent("test-agent")
    assert _now() is None and _now() is None
    assert not wopi._documents.answers


def test_a_principal_that_is_no_person_keeps_what_its_token_says(temp_db, tmp_path, monkeypatch):
    from api.media import wopi
    _wopi_config(monkeypatch, tmp_path)
    monkeypatch.setattr("api.media.wopi_access._standing_now", _REAL_STANDING["fn"])

    def standing(sub):
        return asyncio.run(wopi.document_standing({
            "user_sub": sub, "agent": "test-agent", "file_path": "test-agent/workspace/x.docx"}))

    assert [standing(s) for s in ("api-key", "session:abc", "agent")] == ["edit"] * 3
    assert standing("gone-sub") == "" and standing("") == ""


def test_each_mint_writes_the_claims_of_the_rule_that_judges_its_tokens(temp_db, tmp_path, monkeypatch):
    """The judgement reads which rule made a token from its claims: each
    mint's tokens must read as its own rule (the push's is pinned beside its
    hook)."""
    import json

    import config
    from api.media import wopi
    from auth import tokens
    from services.media import preview_snapshots
    from storage import database as db
    client = _chat_mint_client(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "PREVIEW_SNAPSHOT_DIR", tmp_path / "snaps", raising=False)
    src = _seed_file(tmp_path, "workspace/a.docx")
    fid = _encode_file_id("test-agent/workspace/a.docx")
    db.create_chat("c1", "alice-sub", "test-agent")
    sid = preview_snapshots.create_snapshot("c1", src)
    db.add_chat_message("c1", "event", "", event_type="document_preview", event_data=json.dumps({
        "type": "document_preview", "file_id": fid, "filename": "a.docx",
        "download_url": "/v1/media/a", "snapshot_id": sid, "generation": 1000}))

    def rule_of(resp):
        assert resp.status_code == 200, resp.text
        return wopi._rule_of(tokens.decode(resp.json()["access_token"], tokens.WOPI))

    workspace = client.post("/v1/documents/wopi-url",
                            json={"file_path": "workspace/a.docx", "agent": "test-agent", "edit": True})
    assert rule_of(workspace) == wopi._FILE_RULE
    live = client.get(f"/v1/documents/preview-wopi-url?chat_id=c1&file_id={fid}")
    assert rule_of(live) == wopi._CHAT_RULE
    version = client.get(f"/v1/documents/snapshot-wopi-url?chat_id=c1&snapshot_id={sid}")
    assert rule_of(version) == wopi._SNAPSHOT_RULE


# A token made through each real mint reads back the same under the real
# judge, at the moment of the mint (the stubbed fixtures above never ask it).


def _mint_member(role, email):
    from storage import database as db
    sub = db.create_local_user(email, role.title(), role.title(), "member", "x")
    db.add_user_agent(sub, "test-agent", role, "test")
    return sub, db.get_username_by_sub(sub)


def _real_client_for(sub, monkeypatch, tmp_path):
    """The mint routes for ``sub``'s real principal, with the real judge."""
    from api.media import wopi
    from auth.providers import get_current_user, user_context_for_sub
    _wopi_config(monkeypatch, tmp_path)
    _judged_for_real(monkeypatch)
    user = user_context_for_sub(sub)

    async def _stub():
        return user

    app = FastAPI()
    app.include_router(wopi.router)
    app.dependency_overrides[get_current_user] = _stub
    wopi._documents.answers.clear()
    return signed_client(app)


def _minted_and_judged(resp):
    from api.media import wopi
    from auth import tokens
    assert resp.status_code == 200, resp.text
    claims = tokens.decode(resp.json()["access_token"], tokens.WOPI)
    wopi._documents.answers.clear()
    return claims["permissions"], asyncio.run(wopi.document_standing(claims))


@pytest.mark.parametrize("role", ["manager", "editor", "contributor", "viewer"])
def test_the_workspace_mint_agrees_with_the_judge(role, temp_db, tmp_path, monkeypatch):
    sub, username = _mint_member(role, f"{role}@t.com")
    paths = ["workspace/x.docx", f"users/{username}/workspace/own.docx", "knowledge/k.docx",
             "config/c.docx"]
    for p in paths:
        _seed_file(tmp_path, p)
    client = _real_client_for(sub, monkeypatch, tmp_path)
    seen = 0
    for p in paths:
        resp = client.post("/v1/documents/wopi-url",
                           json={"file_path": p, "agent": "test-agent", "edit": True})
        if resp.status_code == 403:
            continue
        minted, judged = _minted_and_judged(resp)
        assert minted == judged, (role, p, minted, judged)
        seen += 1
    assert seen >= 2


@pytest.mark.parametrize("role", ["manager", "editor", "contributor", "viewer"])
@pytest.mark.parametrize("owner", ["own", "pool"])
def test_the_pane_mint_agrees_with_the_judge(role, owner, temp_db, tmp_path, monkeypatch):
    import json

    from storage import database as db
    sub, username = _mint_member(role, f"{role}@t.com")
    rels = ["workspace/a.docx", f"users/{username}/workspace/b.docx"]
    db.create_chat("c1", sub if owner == "own" else "agent::test-agent", "test-agent")
    for rel in rels:
        _seed_file(tmp_path, rel)
        db.add_chat_message("c1", "event", "", event_type="document_preview", event_data=json.dumps({
            "type": "document_preview", "file_id": _encode_file_id(f"test-agent/{rel}"),
            "filename": rel.rsplit("/", 1)[-1], "download_url": "/v1/media/a", "snapshot_id": "",
            "generation": 1000}))
    client = _real_client_for(sub, monkeypatch, tmp_path)
    for rel in rels:
        fid = _encode_file_id(f"test-agent/{rel}")
        minted, judged = _minted_and_judged(client.get(f"/v1/documents/preview-wopi-url?chat_id=c1&file_id={fid}"))
        assert minted == judged, (role, owner, rel, minted, judged)


def test_a_sub_spelled_like_no_person_is_a_person_once_a_users_row_bears_it(temp_db, tmp_path, monkeypatch):
    """A principal that is no person keeps its token's word only when no
    users row bears its sub: an identity provider's raw sub could spell one."""
    from api.media import wopi
    from storage import database as task_store
    _wopi_config(monkeypatch, tmp_path)
    monkeypatch.setattr("api.media.wopi_access._standing_now", _REAL_STANDING["fn"])
    task_store.upsert_user("session:x", "sx@t.com", "Sx", "member")
    claims = {"user_sub": "session:x", "agent": "test-agent",
              "file_path": "test-agent/workspace/x.docx", "permissions": "edit"}
    assert asyncio.run(wopi.document_standing(claims)) == ""


def test_a_kept_answer_is_per_chat_claim(temp_db, tmp_path, monkeypatch):
    """The same person and path answer by their own rule for a workspace
    token and for a chat's token: another person's file is refused from the
    workspace and shown read only in a shared chat that holds it."""
    from api.media import wopi
    from storage import database as task_store
    _wopi_config(monkeypatch, tmp_path)
    monkeypatch.setattr("api.media.wopi_access._standing_now", _REAL_STANDING["fn"])
    sub = _member("editor")
    task_store.create_chat("pool", "agent::test-agent", "test-agent")
    path = "test-agent/users/bob/workspace/x.docx"
    workspace = {"user_sub": sub, "agent": "test-agent", "file_path": path, "permissions": "view"}
    assert asyncio.run(wopi.document_standing(workspace)) == ""
    assert asyncio.run(wopi.document_standing({**workspace, "chat_id": "pool"})) == "view"


def test_a_store_that_cannot_be_read_refuses_every_editor_request(temp_db, tmp_path, monkeypatch):
    """What the person may do now could not be read: the routes refuse, and
    nothing is written."""
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)

    def _down(*key):
        raise psycopg.OperationalError("store down")

    monkeypatch.setattr("api.media.wopi_access._standing_now", _down)
    assert client.get(f"/wopi/files/{file_id}?access_token={token}").status_code == 401
    assert client.get(f"/wopi/files/{file_id}/contents?access_token={token}").status_code == 401
    assert _save(client, file_id, token, b"x").status_code == 401
    pw.assert_not_awaited()
    assert target.read_bytes() == b"agent bytes"


# ---------------------------------------------------------------------------
# POST /v1/documents/wopi-renew — a new pass for the document a frame holds
# ---------------------------------------------------------------------------


def _renew(app, token):
    return signed_client(app).post("/v1/documents/wopi-renew", json={"access_token": token})


def _pass(**over):
    from api.media import wopi
    args = {"file_path": "test-agent/workspace/x.docx", "user_sub": "bob-sub", "user_name": "Bob",
            "permissions": "edit", "agent": "test-agent", "display_name": "x.docx", "chat_id": "chat-1",
            "generation": 7, **over}
    token, _ = wopi.create_wopi_token(args.pop("file_path"), args.pop("user_sub"), args.pop("user_name"),
                                      args.pop("permissions"), args.pop("agent"), **args)
    return token


@pytest.mark.parametrize("held, may, answer", [
    ("edit", "edit", ("edit", 200)),
    ("edit", "view", (None, 403)),
    ("edit", "", (None, 403)),
    ("view", "edit", ("view", 200)),
    ("view", "view", ("view", 200)),
])
def test_a_renewal_is_judged_by_the_pass_s_own_rule(held, may, answer, tmp_path, monkeypatch):
    """A renewal asks what every WOPI call of its pass asks, and never grants
    more than the pass held. Its pass opens the same document."""
    from api.media import wopi
    app = _make_url_app(monkeypatch, tmp_path, role="editor", username="bob")
    asked = []

    def _standing(sub, agent, path, chat):
        asked.append((sub, agent, path, chat))
        return may

    monkeypatch.setattr("api.media.wopi_access._standing_now", _standing)
    monkeypatch.setattr(wopi, "live_document", lambda *a: pytest.fail("a renewal reads no preview row"))
    resp = _renew(app, _pass(permissions=held))
    assert (resp.json().get("permissions"), resp.status_code) == answer
    assert asked == [("bob-sub", "test-agent", "test-agent/workspace/x.docx", "chat-1")]
    if resp.status_code == 200:
        claims = wopi.validate_wopi_token(resp.json()["access_token"])
        assert (claims["file_path"], claims["generation"], claims["chat_id"], claims["display_name"],
                claims["permissions"], claims["user_sub"]) == (
            "test-agent/workspace/x.docx", 7, "chat-1", "x.docx", held, "bob-sub")
        assert resp.json()["access_token_ttl"] == claims["exp"] * 1000


def test_a_document_over_one_save_opens_to_read_only(temp_db, tmp_path, monkeypatch):
    """Each save sends the whole document: the mints and the trade of a push's
    pass open one larger than one save may carry to read only, with the bound
    the pane names, a push's pass the size already lowered too. A pass that
    names a sign-in keeps its word at a renewal and names the bound. One of
    exactly the bound still opens to edit."""
    import config
    from api.media import wopi
    from storage import database as db
    _seed_file(tmp_path, "workspace/big.docx", b"x" * 4096)
    _seed_file(tmp_path, "workspace/fits.docx", b"x" * 1024)
    app = _make_url_app(monkeypatch, tmp_path, role="manager", username="bob")
    monkeypatch.setattr(config, "UPLOAD_ONE_REQUEST_MAX_BYTES", 1024)
    big = _ask_url(app, "workspace/big.docx").json()
    assert (big["permissions"], big["read_only_over"]) == ("view", 1024)
    assert wopi.validate_wopi_token(big["access_token"])["permissions"] == "view"
    fits = _ask_url(app, "workspace/fits.docx").json()
    assert fits["permissions"] == "edit" and "read_only_over" not in fits

    monkeypatch.setattr("api.media.wopi_access._standing_now", lambda *a: "edit")
    renewed = _renew(app, _pass(file_path="test-agent/workspace/big.docx")).json()
    assert (renewed["permissions"], renewed["read_only_over"]) == ("view", 1024)
    traded = _renew(app, _pass(file_path="test-agent/workspace/big.docx", permissions="view")).json()
    assert (traded["permissions"], traded["read_only_over"]) == ("view", 1024)
    signed = _renew(app, _pass(file_path="test-agent/workspace/big.docx", sign_in=("sign-in-b", 1))).json()
    assert (signed["permissions"], signed["read_only_over"]) == ("edit", 1024)
    assert _renew(app, _pass(file_path="test-agent/workspace/fits.docx")).json()["permissions"] == "edit"
    fits_view = _renew(app, _pass(file_path="test-agent/workspace/fits.docx", permissions="view")).json()
    assert (fits_view["permissions"], fits_view.get("read_only_over")) == ("view", None)

    client = _chat_mint_client(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "UPLOAD_ONE_REQUEST_MAX_BYTES", 1024)
    monkeypatch.setattr(db, "get_preview_event_by_file", lambda cid, fid: {"id": 1})
    for name, answer in (("big.docx", ("view", 1024)), ("fits.docx", ("edit", None))):
        fid = _encode_file_id(f"test-agent/workspace/{name}")
        j = client.get(f"/v1/documents/preview-wopi-url?chat_id=c1&file_id={fid}").json()
        assert (j["permissions"], j.get("read_only_over")) == answer, name


@pytest.mark.parametrize("why", ["another person's pass", "ended a day ago", "not a pass", "no sign-in",
                                 "no document generation"])
def test_a_renewal_is_refused_to_anyone_else(why, tmp_path, monkeypatch):
    from api.media import wopi, wopi_access
    from auth import tokens
    app = _make_url_app(monkeypatch, tmp_path, role="editor", username="bob")
    if why == "ended a day ago":
        monkeypatch.setattr(wopi_access, "_WOPI_TOKEN_TTL", -25 * 3600)
    token = _pass(user_sub="alice-sub") if why == "another person's pass" else _pass()
    if why == "not a pass":
        token = "forged"
    if why == "no document generation":
        claims = wopi.validate_wopi_token(token)
        del claims["generation"]
        token = tokens.mint(tokens.WOPI, claims)
    if why == "no sign-in":
        from auth.providers import get_current_user
        app.dependency_overrides.pop(get_current_user)
    resp = _renew(app, token)
    assert resp.status_code == (401 if why == "no sign-in" else 403)


def test_a_renewed_pass_names_the_sign_in_that_asked(temp_db, tmp_path, monkeypatch):
    """A renewed pass, the trade of a pushed one included, names the sign-in
    of the page that asked: a sign-out of that device ends it at its next
    call."""
    from api.media import wopi
    from auth import session_revocation
    from storage import database as task_store
    monkeypatch.setattr("api.media.wopi_access._person_holds_now", _REAL_PERSON_HOLDS["fn"])
    task_store.upsert_user("user-bob-sub", "bob@t.com", "Bob", "member")
    client, _target, _file_id, _token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    now = int(time.time())
    app = _make_url_app(monkeypatch, tmp_path, role="editor", username="bob", sub="user-bob-sub",
                        sign_in=("sign-in-b", now))
    resp = _renew(app, _pass(user_sub="user-bob-sub"))
    assert resp.status_code == 200
    renewed = resp.json()["access_token"]
    claims = wopi.validate_wopi_token(renewed)
    assert (claims["sid"], claims["sid_iat"]) == ("sign-in-b", now)
    info = f"/wopi/files/{wopi.encode_wopi_id('test-agent/workspace/x.docx', 7)}?access_token={renewed}"
    assert client.get(info).status_code == 200
    try:
        session_revocation.revoke({"jti": "sign-in-b", "exp": now + 3600}, lifetime_s=3600)
        wopi.forget_person("user-bob-sub")
        assert client.get(info).status_code == 401
    finally:
        session_revocation.reset_for_tests()


def test_a_pass_that_ended_an_hour_ago_is_renewed(tmp_path, monkeypatch):
    from api.media import wopi_access
    app = _make_url_app(monkeypatch, tmp_path, role="editor", username="bob")
    monkeypatch.setattr(wopi_access, "_WOPI_TOKEN_TTL", -3600)
    old = _pass()
    monkeypatch.setattr(wopi_access, "_WOPI_TOKEN_TTL", 14400)
    assert _renew(app, old).status_code == 200


# ---------------------------------------------------------------------------
# A pass names the sign-in it came from
# ---------------------------------------------------------------------------


def test_a_signed_out_device_saves_nothing(temp_db, tmp_path, monkeypatch):
    """A sign-out of one device ends the passes minted from that sign-in at
    once; a pass of the person's other sign-in still works, and a pass that
    names no sign-in follows the person, as before."""
    from api.media import wopi
    from auth import session_revocation
    from storage import database as task_store
    monkeypatch.setattr("api.media.wopi_access._person_holds_now", _REAL_PERSON_HOLDS["fn"])
    task_store.upsert_user("user-bob-sub", "bob@t.com", "Bob", "member")
    client, _target, file_id, _token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    rel = "test-agent/workspace/x.docx"
    now = int(time.time())

    def _mint(sign_in):
        return wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent", sign_in=sign_in)[0]

    this, other, plain = _mint(("sign-in-this", now)), _mint(("sign-in-other", now)), _mint(None)
    assert wopi.validate_wopi_token(this)["sid"] == "sign-in-this"
    assert "sid" not in wopi.validate_wopi_token(plain)

    def _status(token):
        return client.get(f"/wopi/files/{file_id}?access_token={token}").status_code

    assert [_status(t) for t in (this, other, plain)] == [200, 200, 200]
    try:
        session_revocation.revoke({"jti": "sign-in-this", "exp": now + 3600}, lifetime_s=3600)
        wopi.forget_person("user-bob-sub")
        assert [_status(t) for t in (this, other, plain)] == [401, 200, 200]
    finally:
        session_revocation.reset_for_tests()


def test_fresh_opens_a_new_document_only_for_changed_bytes(temp_db, tmp_path, monkeypatch):
    """"Open the new version": a new document when the file's bytes are not the
    ones its document was built from, the same one while they are."""
    from api.media import wopi
    app = _make_url_app(monkeypatch, tmp_path, role="editor", username="bob")
    target = _seed_file(tmp_path, "workspace/report.docx", b"first")

    def _generation(**extra):
        resp = signed_client(app).post("/v1/documents/wopi-url", json={
            "file_path": "workspace/report.docx", "agent": "test-agent", "edit": True, **extra})
        assert resp.status_code == 200, resp.text
        return wopi.validate_wopi_token(resp.json()["access_token"])["generation"]

    first = _generation(fresh=True)
    assert first > 0
    assert _generation(fresh=True) == first == _generation()
    target.write_bytes(b"second")
    assert _generation() == first
    second = _generation(fresh=True)
    assert second > first
    assert _generation() == second
