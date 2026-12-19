"""The WOPI tests' shared rig: Collabora's signature on every call, the person
a token names holding, the per-document tables cleared between tests, and the
platform's addresses (``test_wopi.py``, ``test_wopi_files.py``)."""

import base64
import os
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from tests.media.wopi_signing import signed_client, signing

_REAL_PERSON_HOLDS: dict = {}
_REAL_STANDING: dict = {}


@pytest.fixture(autouse=True)
def _collabora_signs(monkeypatch):
    """Collabora signs every WOPI call (its key is the test key) and the
    clients here sign like it: the routes run in the default mode."""
    signing(monkeypatch)


@pytest.fixture(autouse=True)
def _wopi_persons_hold(monkeypatch):
    """The WOPI routes judge the person a token names (the users row, the
    credential timeline, the forced change) and what that person may do
    with its document now: these tests mint tokens for subs with no row, so
    the person holds and the token's own word stands unless a test asks
    otherwise (``_REAL_PERSON_HOLDS``, ``_REAL_STANDING``)."""
    from api.media import wopi
    _REAL_PERSON_HOLDS.setdefault("fn", wopi._person_holds_now)
    _REAL_STANDING.setdefault("fn", wopi._standing_now)
    monkeypatch.setattr("api.media.wopi_access._person_holds_now", lambda sub, iat: True)
    monkeypatch.setattr("api.media.wopi_access._standing_now", lambda sub, agent, path, chat: "edit")
    wopi._holders.answers.clear()
    wopi._documents.answers.clear()
    yield
    wopi._holders.answers.clear()
    wopi._documents.answers.clear()

def _encode_file_id(rel: str) -> str:
    return base64.urlsafe_b64encode(rel.encode()).decode().rstrip("=")


@pytest.fixture(autouse=True)
def _fresh_answers():
    # The answered LastModifiedTime and each document's base are remembered
    # per file id: tests share file ids, so each starts with none remembered.
    # So are the path locks, which a contended acquire binds to its test's
    # event loop.
    from api.hooks import preview
    from api.media import wopi, wopi_bases, wopi_files
    from core.remote import remote_file_flow
    wopi._stable_times.clear()
    wopi._doc_bases.clear()
    wopi._bad_timestamp_warned.clear()
    wopi._refusals_logged.clear()
    wopi_bases._base_stats.clear()
    wopi_bases._pending.clear()
    wopi_bases._primed.clear()
    wopi_files._runs.clear()
    preview._pushed_generations.clear()
    remote_file_flow._global_path_locks.clear()
    remote_file_flow._fanout_locks.clear()
    yield
    wopi._stable_times.clear()
    wopi._doc_bases.clear()
    wopi._refusals_logged.clear()
    wopi._wopi_locks.clear()
    wopi_bases._base_stats.clear()
    wopi_bases._pending.clear()
    wopi_bases._primed.clear()
    wopi_files._runs.clear()
    preview._pushed_generations.clear()
    remote_file_flow._global_path_locks.clear()
    remote_file_flow._fanout_locks.clear()


def _wopi_config(monkeypatch, tmp_path):
    import config
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path, raising=False)
    monkeypatch.setattr(config, "WOPI_SECRET", "test-wopi-secret", raising=False)
    monkeypatch.setattr(config, "COLLABORA_URL", "https://collabora.example", raising=False)
    monkeypatch.setattr(config, "WOPI_BASE_URL", "https://wopi.example", raising=False)
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://app.example", raising=False)


def _seed_file(tmp_path, rel, content=b"doc"):
    p = tmp_path / "test-agent" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    return p


def _chat_mint_client(monkeypatch, tmp_path):
    """A manager of test-agent who may open the chat, with the chat reads
    stubbed: the client of the two chat-gated mints."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from auth.providers import UserContext, get_current_user
    from storage import database as db
    monkeypatch.setattr(db, "get_username_by_sub", lambda s: "alice")
    monkeypatch.setattr(
        db, "get_chat", lambda cid: {"id": cid, "agent": "test-agent", "session_id": ""},
    )
    monkeypatch.setattr("core.session.visibility.can_access_chat", lambda u, c: True)
    user = UserContext(sub="alice-sub", email="a@t.com", name="Alice", role="creator",
                       agents=["test-agent"], agent_roles={"test-agent": "manager"})

    async def _stub():
        return user

    app = FastAPI()
    app.include_router(wopi.router)
    app.dependency_overrides[get_current_user] = _stub
    return signed_client(app)


def _save_rig(monkeypatch, tmp_path, content=b"agent bytes", mtime=1_700_000_000):
    """An agent-tree docx with a fixed mtime, an edit token for it and a
    client. The real propagate_write runs (its path lock, the save check
    inside it); ``pw`` is its disk write and the fan-out is a no-op."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from services.notifications import notification_manager
    from services.remote import workspace_fanout

    rel = "test-agent/workspace/x.docx"
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    os.utime(target, (mtime, mtime))

    async def _write(agent, tree_rel, body):
        (tmp_path / agent / tree_rel).write_bytes(body)

    pw = AsyncMock(side_effect=_write)
    bc = AsyncMock()
    monkeypatch.setattr(workspace_fanout, "_atomic_write_agent_file", pw)
    monkeypatch.setattr(workspace_fanout, "fan_out_write", AsyncMock())
    monkeypatch.setattr(notification_manager, "broadcast_file_updated", bc)
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
    file_id = _encode_file_id(rel)
    app = FastAPI()
    app.include_router(wopi.router)
    return signed_client(app), target, file_id, token, pw, bc


def _loaded_time(client, file_id, token):
    return client.get(f"/wopi/files/{file_id}?access_token={token}").json()["LastModifiedTime"]


def _save(client, file_id, token, body, timestamp=None, **headers):
    if timestamp is not None:
        headers["X-COOL-WOPI-Timestamp"] = timestamp
    return client.post(f"/wopi/files/{file_id}/contents?access_token={token}",
                       content=body, headers=headers)


def _fetch(client, file_id, token):
    resp = client.get(f"/wopi/files/{file_id}/contents?access_token={token}")
    assert resp.status_code == 200
    return resp.content


def _agent_rewrite(target, body=b"the agent's rewrite", mtime=1_700_000_100):
    target.write_bytes(body)
    os.utime(target, (mtime, mtime))


def _pane_save_rig(monkeypatch, tmp_path):
    """The save rig plus a chat whose newest push of the file has a version
    copy, an edit token carrying the chat, and the writer lane run inline."""
    import json

    import config
    from api.media import wopi
    from core.events import chat_writer
    from services.media import preview_snapshots
    from storage import database as db

    client, target, file_id, _token, pw, bc = _save_rig(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "PREVIEW_SNAPSHOT_DIR", tmp_path / "snaps", raising=False)
    db.create_chat("chat-p", "user-bob-sub", "test-agent")
    sid = preview_snapshots.create_snapshot("chat-p", target)
    db.add_chat_message("chat-p", "event", "", event_type="document_preview",
                        event_data=json.dumps({"type": "document_preview", "file_id": file_id,
                                               "filename": "x.docx", "snapshot_id": sid}))
    jobs = []

    def _run_now(chat_id, job, *, label=""):
        jobs.append((chat_id, label, job()))
    monkeypatch.setattr(chat_writer, "submit", _run_now)
    token, _ = wopi.create_wopi_token("test-agent/workspace/x.docx", "user-bob-sub", "Bob",
                                      "edit", "test-agent", chat_id="chat-p")
    return client, target, file_id, token, sid, jobs, tmp_path / "snaps" / "chat-p" / sid
