"""Tests of the WOPI routes Collabora calls (api/media/wopi_files.py): PutFile
persists, propagates and broadcasts, a file on a computer goes back to it,
CheckFileInfo and GetFile serve the checked descriptor, and the save check
compares a save with the document's own time and bytes."""

import asyncio
import hashlib
import os
import threading
import time
from unittest.mock import AsyncMock

import psycopg
import pytest
from fastapi import FastAPI

from tests._timing import bound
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
from tests.media.wopi_signing import sign_request_async, signed_client

# ---------------------------------------------------------------------------
# wopi_put_file — persist + propagate + broadcast
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_put_file_propagates_and_broadcasts(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from services.notifications import notification_manager
    from services.remote import workspace_fanout

    pw = AsyncMock()
    bc = AsyncMock()
    monkeypatch.setattr(workspace_fanout, "propagate_write", pw)
    monkeypatch.setattr(notification_manager, "broadcast_file_updated", bc)

    rel = "test-agent/workspace/x.docx"
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
    file_id = _encode_file_id(rel)

    app = FastAPI()
    app.include_router(wopi.router)
    resp = signed_client(app).post(
        f"/wopi/files/{file_id}/contents?access_token={token}", content=b"new bytes",
    )
    assert resp.status_code == 200

    pw.assert_awaited_once()
    assert pw.await_args.args[:3] == ("test-agent", "workspace/x.docx", b"new bytes")
    assert pw.await_args.kwargs.get("exclude_machine_id") is None

    bc.assert_awaited_once()
    assert bc.await_args.args[:2] == ("test-agent", "workspace/x.docx")
    assert bc.await_args.kwargs.get("source") == "collabora"
    assert bc.await_args.kwargs.get("exclude_user_sub") == "user-bob-sub"


@pytest.mark.asyncio
async def test_put_file_answers_the_saved_files_last_modified_time(temp_db, tmp_path, monkeypatch):
    # Collabora keeps PutFile's LastModifiedTime and sends it back on its
    # next save, so it must be the text CheckFileInfo answers for the same
    # file; a save whose file is gone before the stat still answers 200
    # (the save happened).
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from services.notifications import notification_manager
    from services.remote import workspace_fanout

    monkeypatch.setattr(workspace_fanout, "propagate_write", AsyncMock())
    monkeypatch.setattr(notification_manager, "broadcast_file_updated", AsyncMock())

    rel = "test-agent/workspace/x.docx"
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    target.write_bytes(b"saved bytes")
    os.utime(target, (1700000000, 1700000000))
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
    file_id = _encode_file_id(rel)

    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    resp = client.post(f"/wopi/files/{file_id}/contents?access_token={token}", content=b"saved bytes")
    assert resp.status_code == 200
    assert resp.json() == {"LastModifiedTime": "2023-11-14T22:13:20.000Z"}
    info = client.get(f"/wopi/files/{file_id}?access_token={token}").json()
    assert info["LastModifiedTime"] == resp.json()["LastModifiedTime"]

    target.unlink()
    resp = client.post(f"/wopi/files/{file_id}/contents?access_token={token}", content=b"again")
    assert resp.status_code == 200 and resp.content == b""


@pytest.mark.asyncio
async def test_put_file_view_token_rejected(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from services.remote import workspace_fanout

    pw = AsyncMock()
    monkeypatch.setattr(workspace_fanout, "propagate_write", pw)

    rel = "test-agent/workspace/x.docx"
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "view", "test-agent")
    file_id = _encode_file_id(rel)

    app = FastAPI()
    app.include_router(wopi.router)
    resp = signed_client(app).post(
        f"/wopi/files/{file_id}/contents?access_token={token}", content=b"x",
    )
    assert resp.status_code == 403
    pw.assert_not_awaited()


def test_validate_rejects_purposeless_jwt(temp_db, tmp_path, monkeypatch):
    # WOPI_SECRET defaults to JWT_SECRET, so a non-WOPI platform JWT with a
    # coincidentally-fitting claim shape must NOT validate — only tokens
    # minted with the "wopi" purpose discriminator pass.
    _wopi_config(monkeypatch, tmp_path)
    import time as _time

    import jwt as _jwt

    import config
    from api.media import wopi

    rel = "test-agent/workspace/x.docx"
    forged = _jwt.encode(
        {
            "file_path": rel, "user_sub": "u", "user_name": "U",
            "permissions": "edit", "agent": "test-agent",
            "iat": int(_time.time()), "exp": int(_time.time()) + 60,
        },
        config.WOPI_SECRET, algorithm="HS256",
    )
    assert wopi.validate_wopi_token(forged) is None
    minted, _ = wopi.create_wopi_token(rel, "u", "U", "edit", "test-agent")
    assert wopi.validate_wopi_token(minted) is not None


# ---------------------------------------------------------------------------
# wopi_check_file_info — co-edit presence
# ---------------------------------------------------------------------------


def test_check_file_info_presence_fields(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi

    rel = "test-agent/workspace/x.docx"
    f = tmp_path / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"hello")
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
    file_id = _encode_file_id(rel)

    app = FastAPI()
    app.include_router(wopi.router)
    resp = signed_client(app).get(f"/wopi/files/{file_id}?access_token={token}")
    assert resp.status_code == 200
    j = resp.json()
    assert j["HideUserList"] == "false"
    assert j["DisableInactiveMessages"] == "false"
    assert j["PostMessageOrigin"] == "https://app.example"
    assert j["UserCanWrite"] is True


def test_a_document_over_one_save_is_never_writable_whatever_its_pass(temp_db, tmp_path, monkeypatch):
    """Each save sends the whole document: CheckFileInfo answers read only
    for one larger than one save may carry, also for a pass minted for edit
    and for a computer's document. One of exactly the bound stays writable."""
    import config
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    monkeypatch.setattr(config, "UPLOAD_ONE_REQUEST_MAX_BYTES", 1024)
    client = _serve_client()
    _seed_file(tmp_path, "workspace/big.docx", b"x" * 4096)
    _seed_file(tmp_path, "workspace/fits.docx", b"x" * 1024)
    _, cache_rel = _seed_host_cache(tmp_path, content=b"x" * 4096)
    for rel, writes in (("test-agent/workspace/big.docx", False), ("test-agent/workspace/fits.docx", True),
                        (cache_rel, False)):
        token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
        j = client.get(f"/wopi/files/{_encode_file_id(rel)}", params={"access_token": token}).json()
        assert (j["UserCanWrite"], j["SupportsUpdate"]) == (writes, writes), rel


# ---------------------------------------------------------------------------
# wopi_put_file — host-cache docs push back to the origin machine (2026-07-19)
# ---------------------------------------------------------------------------


def _seed_host_cache(tmp_path, session_id="sess-1", digest="abc123",
                     name="x.docx", content=b"old bytes"):
    d = tmp_path / ".remote-host-cache" / session_id / digest
    d.mkdir(parents=True)
    (d / "_meta.json").write_text(
        '{"machine_id": "m-1", "abs_path": "C:/Users/u/Desktop/x.docx"}'
    )
    p = d / name
    p.write_bytes(content)
    return p, f".remote-host-cache/{session_id}/{digest}/{name}"


@pytest.mark.asyncio
async def test_put_file_host_cache_pushes_back(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from core.remote import remote_file_flow
    from services.remote import workspace_fanout

    pw = AsyncMock()

    async def _push(session_id, path, **kw):
        # A fixed mtime after the save's write: the answer must come from
        # the mirror's stat, which a clock-built answer cannot match.
        os.utime(path, (1_800_000_000, 1_800_000_000))
        return True

    push = AsyncMock(side_effect=_push)
    monkeypatch.setattr(workspace_fanout, "propagate_write", pw)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", push)

    cache_file, rel = _seed_host_cache(tmp_path)
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "edit", "test-agent")
    file_id = _encode_file_id(rel)

    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    assert client.get(f"/wopi/files/{file_id}/contents?access_token={token}").content == b"old bytes"
    resp = client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        content=b"edited bytes",
    )
    assert resp.status_code == 200
    assert cache_file.read_bytes() == b"edited bytes"
    # The host-cache save answers the mirror's LastModifiedTime too.
    assert resp.json() == {"LastModifiedTime": "2027-01-15T08:00:00.000Z"}
    # It expects the bytes its document was built from.
    push.assert_awaited_once_with("sess-1", str(cache_file), pane=True,
                                  base="sha256:" + hashlib.sha256(b"old bytes").hexdigest(),
                                  refused_out={})
    # Host files have no agent-tree fan-out.
    pw.assert_not_awaited()


@pytest.mark.asyncio
async def test_put_file_host_cache_offline_fails_and_restores(
    temp_db, tmp_path, monkeypatch,
):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from core.remote import remote_file_flow

    push = AsyncMock(return_value=False)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", push)

    cache_file, rel = _seed_host_cache(tmp_path)
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "edit", "test-agent")
    file_id = _encode_file_id(rel)

    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    client.get(f"/wopi/files/{file_id}/contents?access_token={token}")
    from services.infra import safe_fs
    read = safe_fs.read_bytes_beneath
    reads: list[str] = []
    monkeypatch.setattr(safe_fs, "read_bytes_beneath", lambda root, rel, **kw: reads.append(rel) or read(root, rel, **kw))
    resp = client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        content=b"edited bytes",
    )
    # Save FAILS loudly and the cache keeps mirroring the machine (old bytes) —
    # a diverged cache copy must never be served as truth by later reads.
    assert resp.status_code == 500
    assert cache_file.read_bytes() == b"old bytes"
    # Putting the earlier copy back reads nothing: one read, the copy the save replaced.
    assert reads == [rel]


@pytest.mark.asyncio
@pytest.mark.parametrize("opened", [True, False])
async def test_a_host_save_the_computer_refuses_answers_changed_in_storage(
    temp_db, tmp_path, monkeypatch, opened,
):
    """The computer's copy changed after the document was opened, or the bytes it
    was opened from are not known (a restart): Collabora's own "changed in
    storage" dialog, nothing written there, the cache as it was. A save that
    names no time with no bytes known expects the cache's own copy there,
    and its keep is taken back when the computer refuses it."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from core.remote import remote_file_flow

    async def _refused(session_id, path, *, refused_out, **kw):
        refused_out["changed"] = True
        return False

    push = AsyncMock(side_effect=_refused)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", push)
    cache_file, rel = _seed_host_cache(tmp_path)
    _bob()
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
    file_id = _encode_file_id(rel)
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    if opened:
        client.get(f"/wopi/files/{file_id}/contents?access_token={token}")
    resp = client.post(f"/wopi/files/{file_id}/contents?access_token={token}", content=b"edited bytes")
    assert resp.status_code == 409 and resp.json() == {"COOLStatusCode": 1010}
    assert cache_file.read_bytes() == b"old bytes"
    assert push.await_count == 1
    assert all(r["rel_path"] != "workspace/x.docx" for r in _kept())   # a keep the push refused is taken back


def test_a_computers_save_reads_the_copy_it_replaces_under_its_own_bound(tmp_path, monkeypatch):
    """A save of a computer's file holds the copy it replaces in memory: no
    more than one request carries, whatever the sync's larger limit."""
    import config
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi_files
    from services.infra import safe_fs
    cache_file, rel = _seed_host_cache(tmp_path, content=b"x" * 2048)
    monkeypatch.setattr(config, "SYNC_MAX_FILE_BYTES", 1024 * 1024)
    monkeypatch.setattr(config, "UPLOAD_ONE_REQUEST_MAX_BYTES", 1024)
    with pytest.raises(safe_fs.FileTooLarge):
        wopi_files._host_cache_write(rel, b"new")
    assert cache_file.read_bytes() == b"x" * 2048
    monkeypatch.setattr(config, "UPLOAD_ONE_REQUEST_MAX_BYTES", 4096)
    assert wopi_files._host_cache_write(rel, b"new") == b"x" * 2048
    assert cache_file.read_bytes() == b"new"


@pytest.mark.asyncio
@pytest.mark.parametrize("opened", [True, False], ids=["opened", "after a restart"])
async def test_after_a_refused_host_save_discard_opens_the_computers_version(
    temp_db, tmp_path, monkeypatch, opened,
):
    """The cache takes the computer's copy before the 409, so Discard (the
    document opened again) shows the computer's version and a save after it
    lands."""
    _wopi_config(monkeypatch, tmp_path)
    from pathlib import Path

    from api.media import wopi
    from core.remote import remote_file_flow

    def sha(data: bytes) -> str:
        return "sha256:" + hashlib.sha256(data).hexdigest()

    computer = {"data": b"the agent's edit"}

    async def _push(session_id, path, *, pane, base, refused_out):
        if base != sha(computer["data"]):
            refused_out["changed"] = True
            return False
        computer["data"] = Path(path).read_bytes()  # noqa: ASYNC240  # a test's own temporary file
        return True

    async def _refresh(session_id, path):
        Path(path).write_bytes(computer["data"])  # noqa: ASYNC240  # a test's own temporary file
        return True

    refresh = AsyncMock(side_effect=_refresh)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", AsyncMock(side_effect=_push))
    monkeypatch.setattr(remote_file_flow, "refresh_host_cache", refresh)
    cache_file, rel = _seed_host_cache(tmp_path)
    _bob()
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
    contents = f"/wopi/files/{_encode_file_id(rel)}/contents?access_token={token}"
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    if opened:
        assert client.get(contents).content == b"old bytes"
    resp = client.post(contents, content=b"the person's edit")
    assert resp.status_code == 409 and resp.json() == {"COOLStatusCode": 1010}
    assert refresh.await_count == 1 and cache_file.read_bytes() == b"the agent's edit"
    assert client.get(contents).content == b"the agent's edit"
    assert client.post(contents, content=b"saved after Discard").status_code == 200
    assert computer["data"] == b"saved after Discard"


@pytest.mark.asyncio
@pytest.mark.parametrize("there", ["the copy it was opened from", "a copy changed since"])
async def test_a_host_document_past_the_hash_cap_saves_from_the_pane(temp_db, tmp_path, monkeypatch, there):
    """The hash cap does not apply to a document on a computer: its save expects
    the hash of the bytes it was opened from, at any size, and lands. A copy
    changed there still answers Collabora's "changed in storage". The file is
    dated an hour ago, so no two moments share one second."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from core.remote import remote_file_flow

    monkeypatch.setattr("api.media.wopi_bases._HASH_MAX_BYTES", 4)
    bases: list = []

    async def _push(session_id, path, *, pane, base, refused_out):
        bases.append((pane, base))
        if there == "a copy changed since":
            refused_out["changed"] = True
            return False
        return True

    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", AsyncMock(side_effect=_push))
    monkeypatch.setattr(remote_file_flow, "refresh_host_cache", refresh)
    cache_file, rel = _seed_host_cache(tmp_path)
    an_hour_ago = time.time() - 3600
    os.utime(cache_file, (an_hour_ago, an_hour_ago))
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "edit", "test-agent")
    contents = f"/wopi/files/{_encode_file_id(rel)}/contents?access_token={token}"
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    assert client.get(contents).content == b"old bytes"
    loaded = client.get(f"/wopi/files/{_encode_file_id(rel)}?access_token={token}").json()["LastModifiedTime"]
    answers = [client.post(contents, content=b"edited bytes", headers={"X-COOL-WOPI-Timestamp": loaded})]
    # The next save names the time the last save answered, or the loaded one
    # after a refusal, which answers none.
    then = answers[0].json().get("LastModifiedTime", loaded)
    answers.append(client.post(contents, content=b"edited again", headers={"X-COOL-WOPI-Timestamp": then}))
    if there == "a copy changed since":
        assert bases == [(True, _sha(b"old bytes"))] * 2
        assert [a.status_code for a in answers] == [409, 409] and refresh.await_count == 2
        assert answers[0].json() == {"COOLStatusCode": 1010} and cache_file.read_bytes() == b"old bytes"
    else:
        assert bases == [(True, _sha(b"old bytes")), (True, _sha(b"edited bytes"))]
        assert [a.status_code for a in answers] == [200, 200] and cache_file.read_bytes() == b"edited again"


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _judged_by_its_base(monkeypatch, computer: dict):
    """A computer that judges a pane's save by the hash it expects, and a refresh
    that writes the cache from it, as a read does."""
    from pathlib import Path

    from core.remote import remote_file_flow

    async def _push(session_id, path, *, pane, base, refused_out):
        if base != _sha(computer["data"]):
            refused_out["changed"] = True
            return False
        computer["data"] = Path(path).read_bytes()  # noqa: ASYNC240  # a test's own temporary file
        return True

    async def _refresh(session_id, path):
        Path(path).write_bytes(computer["data"])  # noqa: ASYNC240  # a test's own temporary file
        return True

    push = AsyncMock(side_effect=_push)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", push)
    monkeypatch.setattr(remote_file_flow, "refresh_host_cache", AsyncMock(side_effect=_refresh))
    return push


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [4, None], ids=["past the hash cap", "under it"])
async def test_an_overwrite_of_a_computers_file_keeps_the_computers_version(
        temp_db, tmp_path, monkeypatch, cap):
    """After a refused save and its refresh, the editor's Overwrite (the same
    save with no time) keeps the computer's version in the Recover bin and
    saves the person's over it, expecting exactly the version kept; a third
    change there refuses it again. At any size."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi

    if cap is not None:
        monkeypatch.setattr("api.media.wopi_bases._HASH_MAX_BYTES", cap)
    computer = {"data": b"old bytes"}
    _judged_by_its_base(monkeypatch, computer)
    cache_file, rel = _seed_host_cache(tmp_path)
    an_hour_ago = time.time() - 3600
    os.utime(cache_file, (an_hour_ago, an_hour_ago))
    username = _bob()
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
    file_id = _encode_file_id(rel)
    info = f"/wopi/files/{file_id}?access_token={token}"
    contents = f"/wopi/files/{file_id}/contents?access_token={token}"
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    assert client.get(contents).content == b"old bytes"
    loaded = client.get(info).json()["LastModifiedTime"]
    computer["data"] = b"the agent's edit"
    saved = client.post(contents, content=b"the person's edit", headers={"X-COOL-WOPI-Timestamp": loaded})
    assert saved.status_code == 409 and saved.json() == {"COOLStatusCode": 1010}
    assert cache_file.read_bytes() == b"the agent's edit"
    overwrite = client.post(contents, content=b"the person's edit")
    assert overwrite.status_code == 200 and computer["data"] == b"the person's edit"
    replaced = [r for r in _kept() if r["rel_path"] == f"users/{username}/workspace/x.docx"]
    assert [_kept_bytes(r) for r in replaced] == [b"the agent's edit"]
    assert replaced[0]["notice"]["kind"] == "overwritten"
    assert [_kept_bytes(r) for r in _not_saved(username)] == [b"the person's edit"]
    computer["data"] = b"a third change"
    again = client.post(contents, content=b"the person's edit, more")
    assert again.status_code == 409 and computer["data"] == b"a third change"


@pytest.mark.asyncio
async def test_an_overwrite_of_a_computers_file_keeps_only_in_a_persons_folder(temp_db, tmp_path, monkeypatch):
    """The computer's version an Overwrite replaces goes to its person's own
    folder of the bin: a pass whose person has none saves nothing over it, and
    nothing lands in the shared part."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    computer = {"data": b"old bytes"}
    _judged_by_its_base(monkeypatch, computer)
    _cache_file, rel = _seed_host_cache(tmp_path)
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "edit", "test-agent")
    file_id = _encode_file_id(rel)
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    loaded = _loaded_time(client, file_id, token)
    computer["data"] = b"the agent's edit"
    assert _save(client, file_id, token, b"edited", loaded).status_code == 409
    overwrite = _save(client, file_id, token, b"edited")
    assert overwrite.status_code == 409 and computer["data"] == b"the agent's edit"
    assert _kept() == []


@pytest.mark.asyncio
async def test_an_overwrite_with_no_base_known_saves_over_the_computers_version(temp_db, tmp_path, monkeypatch):
    """A document on a computer whose own bytes are not known (open across a
    restart before the bases were kept): a save naming its time is refused,
    and its person is told the version it was opened from is not known; the
    editor's Overwrite keeps the computer's version and saves."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    told = _told(monkeypatch)
    computer = {"data": b"old bytes"}
    _judged_by_its_base(monkeypatch, computer)
    _cache_file, rel = _seed_host_cache(tmp_path)
    username = _bob()
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
    file_id = _encode_file_id(rel)
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    loaded = _loaded_time(client, file_id, token)
    assert _save(client, file_id, token, b"edited", loaded).status_code == 409
    assert told == [("unknown", True)]
    assert _save(client, file_id, token, b"edited").status_code == 200
    assert computer["data"] == b"edited"
    assert [_kept_bytes(r) for r in _kept() if r["rel_path"] == f"users/{username}/workspace/x.docx"] == [b"old bytes"]
    assert [_kept_bytes(r) for r in _not_saved(username)] == [b"edited"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [4, None], ids=["past the hash cap", "under it"])
async def test_a_host_save_that_names_no_time_lands_when_nothing_changed_there(
        temp_db, tmp_path, monkeypatch, cap):
    """A pane's save with no timestamp is judged by the document's own hash, at
    any size: with the computer's copy as the document was opened, it lands."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi

    if cap is not None:
        monkeypatch.setattr("api.media.wopi_bases._HASH_MAX_BYTES", cap)
    computer = {"data": b"old bytes"}
    push = _judged_by_its_base(monkeypatch, computer)
    _cache_file, rel = _seed_host_cache(tmp_path)
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "edit", "test-agent")
    contents = f"/wopi/files/{_encode_file_id(rel)}/contents?access_token={token}"
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    assert client.get(contents).content == b"old bytes"
    assert client.post(contents, content=b"saved, no time named").status_code == 200
    assert computer["data"] == b"saved, no time named" and push.await_count == 1


@pytest.mark.asyncio
async def test_put_file_host_cache_view_token_still_403(
    temp_db, tmp_path, monkeypatch,
):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from core.remote import remote_file_flow

    push = AsyncMock(return_value=True)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", push)

    _cache_file, rel = _seed_host_cache(tmp_path)
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "view", "test-agent")
    file_id = _encode_file_id(rel)

    app = FastAPI()
    app.include_router(wopi.router)
    resp = signed_client(app).post(
        f"/wopi/files/{file_id}/contents?access_token={token}", content=b"x",
    )
    assert resp.status_code == 403
    push.assert_not_awaited()


# GetFile / CheckFileInfo serve the checked descriptor
# ---------------------------------------------------------------------------


def _serve_client():
    from api.media import wopi
    app = FastAPI()
    app.include_router(wopi.router)
    return signed_client(app)


def test_wopi_get_file_refuses_post_mint_symlink_swap(temp_db, tmp_path, monkeypatch):
    """A view token for the PM's own file keeps serving the PM's file only:
    swapped for a link into another project's credentials, into another
    user's folder of the same project, or out of the agents tree, both
    GetFile and CheckFileInfo answer 404 and leak nothing."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    doc = _seed_file(tmp_path, "users/pm/workspace/r.docx", b"PK real docx")
    rel = "test-agent/users/pm/workspace/r.docx"
    token, _ = wopi.create_wopi_token(rel, "pm-sub", "PM", "view", "test-agent")
    file_id = _encode_file_id(rel)
    client = _serve_client()
    assert client.get(f"/wopi/files/{file_id}/contents",
                      params={"access_token": token}).content == b"PK real docx"

    victim = tmp_path / "proj-b" / "knowledge" / ".credentials" / "google-tokens" / "t.json"
    victim.parent.mkdir(parents=True)
    victim.write_bytes(b'{"refresh_token":"SECRET"}')
    bob = tmp_path / "test-agent" / "users" / "bob" / "workspace" / "private.docx"
    bob.parent.mkdir(parents=True)
    bob.write_bytes(b"BOB SECRET")
    outside = tmp_path.parent / f"{tmp_path.name}-config.env"
    outside.write_text("JWT_SECRET=SECRET\n")
    for target in (victim, bob, outside):
        doc.unlink()
        doc.symlink_to(os.path.relpath(target, doc.parent))
        r = client.get(f"/wopi/files/{file_id}/contents", params={"access_token": token})
        assert r.status_code == 404, target
        assert b"SECRET" not in r.content
        info = client.get(f"/wopi/files/{file_id}", params={"access_token": token})
        assert info.status_code == 404, target
        assert b"SECRET" not in info.content and b"Size" not in info.content
    outside.unlink()
    # A directory link in the middle of the path is refused too.
    doc.unlink()
    doc.write_bytes(b"PK real docx")
    ws = doc.parent
    real_ws = ws.with_name("real-ws")
    ws.rename(real_ws)
    ws.symlink_to("real-ws")
    assert client.get(f"/wopi/files/{file_id}/contents",
                      params={"access_token": token}).status_code == 404


def test_wopi_check_file_info_and_get_file_from_the_descriptor(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    _seed_file(tmp_path, "workspace/x.docx", b"hello world")
    rel = "test-agent/workspace/x.docx"
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "view", "test-agent")
    file_id = _encode_file_id(rel)
    client = _serve_client()
    j = client.get(f"/wopi/files/{file_id}", params={"access_token": token}).json()
    assert j["BaseFileName"] == "x.docx" and j["Size"] == 11 and j["UserCanWrite"] is False
    r = client.get(f"/wopi/files/{file_id}/contents", params={"access_token": token})
    assert r.status_code == 200 and r.content == b"hello world"
    assert r.headers["content-type"] == "application/octet-stream"
    assert "x-wopi-itemversion" in r.headers
    # Range requests (Collabora fetches ranges of large documents).
    r = client.get(f"/wopi/files/{file_id}/contents", params={"access_token": token},
                   headers={"range": "bytes=0-4"})
    assert r.status_code == 206 and r.content == b"hello"


def test_wopi_agent_claim_may_differ_from_path(temp_db, tmp_path, monkeypatch):
    """A meeting participant's preview is re-minted with the parent chat's
    agent; the signed path is the binding, so it still serves."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    _seed_file(tmp_path, "workspace/p.docx", b"participant doc")
    rel = "test-agent/workspace/p.docx"
    token, _ = wopi.create_wopi_token(rel, "u", "U", "view", "parent-agent")
    file_id = _encode_file_id(rel)
    r = _serve_client().get(f"/wopi/files/{file_id}/contents", params={"access_token": token})
    assert r.status_code == 200 and r.content == b"participant doc"


def test_wopi_first_segment_must_be_an_agent_name(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    stray = tmp_path / ".hidden-dir" / "x.docx"
    stray.parent.mkdir()
    stray.write_bytes(b"stray")
    rel = ".hidden-dir/x.docx"
    token, _ = wopi.create_wopi_token(rel, "u", "U", "view", "test-agent")
    file_id = _encode_file_id(rel)
    client = _serve_client()
    assert client.get(f"/wopi/files/{file_id}/contents",
                      params={"access_token": token}).status_code == 404
    assert client.get(f"/wopi/files/{file_id}", params={"access_token": token}).status_code == 404


def test_wopi_snapshot_and_host_cache_still_serve(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    import config
    from api.media import wopi
    client = _serve_client()
    # A lazy-pull host cache document (a remote-machine preview).
    cache_file, rel = _seed_host_cache(tmp_path, content=b"desktop doc")
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "view", "test-agent")
    r = client.get(f"/wopi/files/{_encode_file_id(rel)}/contents", params={"access_token": token})
    assert r.status_code == 200 and r.content == b"desktop doc"
    # A version-pinned preview snapshot.
    snap_root = tmp_path / "preview-snapshots"
    monkeypatch.setattr(config, "PREVIEW_SNAPSHOT_DIR", snap_root, raising=False)
    (snap_root / "chat-1").mkdir(parents=True)
    (snap_root / "chat-1" / "abc123").write_bytes(b"pinned")
    rel = wopi.snapshot_rel_path("chat-1", "abc123")
    token, _ = wopi.create_wopi_token(rel, "u", "U", "view", "test-agent",
                                      display_name="report.xlsx")
    fid = _encode_file_id(rel)
    assert client.get(f"/wopi/files/{fid}/contents",
                      params={"access_token": token}).content == b"pinned"
    j = client.get(f"/wopi/files/{fid}", params={"access_token": token}).json()
    assert j["BaseFileName"] == "report.xlsx" and j["Size"] == 6
    # A swapped snapshot file is refused like any other.
    (snap_root / "chat-1" / "abc123").unlink()
    (snap_root / "chat-1" / "abc123").symlink_to(cache_file)
    assert client.get(f"/wopi/files/{fid}/contents",
                      params={"access_token": token}).status_code == 404


# ---------------------------------------------------------------------------
# PutFile writes beneath the agents root; a malformed token path is
# refused instead of written
# ---------------------------------------------------------------------------


def _swap_on_open(monkeypatch, tree, victim):
    """``tree/workspace/sub`` becomes a link to the victim as the helper opens
    the root, after every check: the strict open must refuse it."""
    import contextlib

    from services.infra import safe_fs
    real = safe_fs.open_root
    state = {"done": False}

    @contextlib.contextmanager
    def _patched(root, rel=""):
        if not state["done"]:
            state["done"] = True
            d = tree / "workspace" / "sub"
            d.rmdir()
            os.symlink(victim, d)
        with real(root, rel) as fd:
            yield fd

    monkeypatch.setattr(safe_fs, "open_root", _patched)


@pytest.mark.asyncio
async def test_put_file_refuses_a_component_swapped_after_the_check(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from services.notifications import notification_manager
    monkeypatch.setattr(notification_manager, "broadcast_file_updated", AsyncMock())
    (tmp_path / "test-agent" / "workspace" / "sub").mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "x.docx").write_bytes(b"ORIGINAL")
    _swap_on_open(monkeypatch, tmp_path / "test-agent", victim)

    rel = "test-agent/workspace/sub/x.docx"
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
    app = FastAPI()
    app.include_router(wopi.router)
    resp = signed_client(app, raise_server_exceptions=False).post(
        f"/wopi/files/{_encode_file_id(rel)}/contents?access_token={token}", content=b"NEW",
    )
    assert resp.status_code >= 400
    assert (victim / "x.docx").read_bytes() == b"ORIGINAL"
    assert sorted(p.name for p in victim.iterdir()) == ["x.docx"]


@pytest.mark.asyncio
async def test_put_file_malformed_token_path_is_refused_not_written(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    for rel in ("loose.docx", "../escape.docx", "test-agent/../x.docx"):
        token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
        app = FastAPI()
        app.include_router(wopi.router)
        resp = signed_client(app, raise_server_exceptions=False).post(
            f"/wopi/files/{_encode_file_id(rel)}/contents?access_token={token}", content=b"NEW",
        )
        assert resp.status_code == 403, rel
    assert not (tmp_path / "loose.docx").exists()
    assert not (tmp_path.parent / "escape.docx").exists()


@pytest.mark.asyncio
async def test_put_file_host_cache_refuses_a_linked_cache_file(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from core.remote import remote_file_flow
    push = AsyncMock(return_value=True)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", push)
    d = tmp_path / ".remote-host-cache" / "sess-1" / "abc123"
    d.mkdir(parents=True)
    (d / "_meta.json").write_text('{"machine_id": "m-1", "abs_path": "C:/Users/u/Desktop/x.docx"}')
    victim = tmp_path / "victim.docx"
    victim.write_bytes(b"ORIGINAL")
    (d / "x.docx").symlink_to(victim)
    rel = ".remote-host-cache/sess-1/abc123/x.docx"
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "edit", "test-agent")
    # As if the document had been opened from the file before the link was put there.
    wopi._note_doc_base(_encode_file_id(rel), "0" * 64)
    app = FastAPI()
    app.include_router(wopi.router)
    resp = signed_client(app, raise_server_exceptions=False).post(
        f"/wopi/files/{_encode_file_id(rel)}/contents?access_token={token}", content=b"NEW",
    )
    assert resp.status_code == 403
    assert victim.read_bytes() == b"ORIGINAL"
    push.assert_not_awaited()


# ---------------------------------------------------------------------------
# The save check: X-COOL-WOPI-Timestamp against the file's current answer
# ---------------------------------------------------------------------------


def test_a_save_naming_the_loaded_time_lands(temp_db, tmp_path, monkeypatch):
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    resp = _save(client, file_id, token, b"person bytes", loaded)
    assert resp.status_code == 200, resp.text
    assert target.read_bytes() == b"person bytes"
    pw.assert_awaited_once()


def test_a_save_answers_while_its_fan_out_waits_on_a_stalled_machine(temp_db, tmp_path, monkeypatch):
    """A machine that stalls (its socket drops after 30 s) made Collabora's
    upload time out and retry into a refusal of its own save: the save
    answers once its bytes are stored, the fan-out runs after the answer."""
    import threading
    import time as _time

    from services.remote import workspace_fanout
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    started, release = threading.Event(), threading.Event()

    async def _stalled_fan_out(agent, rel, source, **kw):
        started.set()
        while not release.is_set():  # noqa: ASYNC110  # a thread sets this event: there is nothing to await
            await asyncio.sleep(0.01)

    monkeypatch.setattr(workspace_fanout, "mark_fan_out_targets",
                        AsyncMock(return_value={"m-stalled": (1, 1)}))
    monkeypatch.setattr(workspace_fanout, "fan_out_write", _stalled_fan_out)
    with client:
        began = _time.monotonic()
        resp = _save(client, file_id, token, b"the person's edit",
                     timestamp=_loaded_time(client, file_id, token))
        assert resp.status_code == 200
        assert _time.monotonic() - began < bound(5)
        assert target.read_bytes() == b"the person's edit"
        assert started.wait(5)              # the fan-out runs after the answer
        assert workspace_fanout._save_fan_out_tasks
        release.set()
        deadline = _time.monotonic() + 5
        while workspace_fanout._save_fan_out_tasks and _time.monotonic() < deadline:
            _time.sleep(0.01)
    assert not workspace_fanout._save_fan_out_tasks


def test_a_save_after_another_write_is_refused_and_writes_nothing(temp_db, tmp_path, monkeypatch):
    client, target, file_id, token, pw, bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    # The agent writes the file after the person loaded it.
    target.write_bytes(b"the agent's rewrite")
    os.utime(target, (1_700_000_100, 1_700_000_100))
    resp = _save(client, file_id, token, b"person bytes", loaded)
    assert resp.status_code == 409
    assert resp.json() == {"COOLStatusCode": 1010}
    assert target.read_bytes() == b"the agent's rewrite"
    pw.assert_not_awaited()
    bc.assert_not_awaited()


def test_a_changed_file_of_the_same_size_is_a_conflict(temp_db, tmp_path, monkeypatch):
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path, content=b"aaaa")
    loaded = _loaded_time(client, file_id, token)
    target.write_bytes(b"bbbb")
    os.utime(target, (1_700_000_100, 1_700_000_100))
    assert _save(client, file_id, token, b"cccc", loaded).status_code == 409
    pw.assert_not_awaited()


def test_the_same_bytes_rewritten_keep_their_time_and_the_save_lands(temp_db, tmp_path, monkeypatch):
    # A satellite pull or a fan-out echo rewrites identical bytes with a new
    # mtime: not a change, neither for CheckFileInfo nor for the check.
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    target.write_bytes(b"agent bytes")
    os.utime(target, (1_700_000_100, 1_700_000_100))
    assert _loaded_time(client, file_id, token) == loaded
    assert _save(client, file_id, token, b"person bytes", loaded).status_code == 200
    pw.assert_awaited_once()


def test_a_save_answer_is_the_next_saves_timestamp(temp_db, tmp_path, monkeypatch):
    client, _target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    first = _save(client, file_id, token, b"one", _loaded_time(client, file_id, token))
    assert first.status_code == 200
    second = _save(client, file_id, token, b"two", first.json()["LastModifiedTime"])
    assert second.status_code == 200
    assert pw.await_count == 2


def test_a_save_without_the_header_lands(temp_db, tmp_path, monkeypatch):
    # Collabora's Overwrite after a refusal sends no timestamp.
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    target.write_bytes(b"the agent's rewrite")
    os.utime(target, (1_700_000_100, 1_700_000_100))
    assert _save(client, file_id, token, b"person bytes").status_code == 200
    assert target.read_bytes() == b"person bytes"


def test_an_unreadable_header_saves_and_warns_once(temp_db, tmp_path, monkeypatch, caplog):
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    caplog.set_level("WARNING", logger="otodock")
    assert _save(client, file_id, token, b"one", "not a time").status_code == 200
    assert _save(client, file_id, token, b"two", "still not").status_code == 200
    assert pw.await_count == 2
    assert sum("X-COOL-WOPI-Timestamp" in r.getMessage() for r in caplog.records) == 1


def test_the_file_gone_since_the_load_is_a_conflict(temp_db, tmp_path, monkeypatch):
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    target.unlink()
    assert _save(client, file_id, token, b"person bytes", loaded).status_code == 409
    assert not target.exists()
    pw.assert_not_awaited()


def test_a_refused_closing_save_is_logged(temp_db, tmp_path, monkeypatch, caplog):
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    target.write_bytes(b"the agent's rewrite")
    os.utime(target, (1_700_000_100, 1_700_000_100))
    caplog.set_level("WARNING", logger="otodock")
    resp = _save(client, file_id, token, b"person bytes", loaded, **{"X-COOL-WOPI-IsExitSave": "true"})
    assert resp.status_code == 409
    assert any("closing editor" in r.getMessage() for r in caplog.records)


def test_the_lock_refusal_still_comes_first(temp_db, tmp_path, monkeypatch):
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    from api.media import wopi
    loaded = _loaded_time(client, file_id, token)
    wopi._set_lock(file_id, "someone-else")
    try:
        target.write_bytes(b"the agent's rewrite")
        resp = _save(client, file_id, token, b"x", loaded, **{"X-WOPI-Lock": "mine"})
        assert resp.status_code == 409
        assert resp.headers.get("X-WOPI-Lock") == "someone-else"
    finally:
        wopi._wopi_locks.pop(file_id, None)
    pw.assert_not_awaited()


@pytest.mark.parametrize("text, seconds", [
    ("2023-11-14T22:13:20.000Z", 1_700_000_000),
    ("2023-11-14T22:13:20Z", 1_700_000_000),
    ("2023-11-14T22:13:20.999999Z", 1_700_000_000),
    ("2023-11-15T01:13:20.000+03:00", 1_700_000_000),
    ("2023-11-14T22:13:20", 1_700_000_000),
    ("yesterday", None),
    ("", None),
])
def test_timestamp_texts_read_as_whole_utc_seconds(text, seconds):
    from api.media import wopi
    assert wopi._answer_seconds(text) == seconds


@pytest.mark.asyncio
async def test_a_host_cache_save_after_a_pull_is_refused_and_not_pushed(temp_db, tmp_path, monkeypatch):
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from core.remote import remote_file_flow

    push = AsyncMock(return_value=True)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", push)
    cache_file, rel = _seed_host_cache(tmp_path)
    os.utime(cache_file, (1_700_000_000, 1_700_000_000))
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "edit", "test-agent")
    file_id = _encode_file_id(rel)
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    loaded = _loaded_time(client, file_id, token)
    cache_file.write_bytes(b"pulled again, changed")
    os.utime(cache_file, (1_700_000_100, 1_700_000_100))
    resp = _save(client, file_id, token, b"edited bytes", loaded)
    assert resp.status_code == 409
    assert cache_file.read_bytes() == b"pulled again, changed"
    push.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_comparison_waits_for_a_write_in_flight(temp_db, tmp_path, monkeypatch):
    # A platform write holding the path lock lands before the save is
    # compared, so the save sees it and is refused.
    import httpx

    from core.remote import remote_file_flow

    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    app = client.app
    lock = await remote_file_flow._acquire_global_path_lock("test-agent", "workspace/x.docx")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                 event_hooks={"request": [sign_request_async]}) as ac:
        async with lock:
            task = asyncio.create_task(ac.post(
                f"/wopi/files/{file_id}/contents?access_token={token}",
                content=b"person bytes", headers={"X-COOL-WOPI-Timestamp": loaded},
            ))
            await asyncio.sleep(0.2)
            assert not task.done()
            target.write_bytes(b"written while the lock was held")
            os.utime(target, (1_700_000_100, 1_700_000_100))
        resp = await task
    assert resp.status_code == 409
    assert target.read_bytes() == b"written while the lock was held"
    pw.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_write_queued_during_the_comparison_lands_after_the_save(temp_db, tmp_path, monkeypatch):
    # A satellite's applier asks for the path lock while the save is being
    # compared: it lands after the person's save, never between the check
    # and the write, so the save cannot overwrite it unseen.
    import httpx

    from api.media import wopi
    from core.remote import remote_file_flow

    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    order = []
    loop = asyncio.get_running_loop()
    queued: list[asyncio.Task] = []
    asked, waiting = threading.Event(), threading.Event()

    async def _agent_write():
        lock = await remote_file_flow._acquire_global_path_lock("test-agent", "workspace/x.docx")
        acquiring = asyncio.ensure_future(lock.acquire())
        await asyncio.sleep(0)          # the acquire runs up to its wait on the lock the save holds
        waiting.set()
        await acquiring
        try:
            order.append("agent write")
            target.write_bytes(b"the agent's write")
        finally:
            lock.release()

    real_answer = wopi._current_answer

    def _answer_while_a_write_queues(fid, claims):
        order.append("check")
        if not asked.is_set():
            asked.set()
            loop.call_soon_threadsafe(lambda: queued.append(asyncio.ensure_future(_agent_write())))
            # The comparison's thread: bounded inside the suite's per-test cap,
            # since a pool thread waiting for ever would hold the worker's exit.
            assert waiting.wait(60), "the agent's write never reached the path lock"
        return real_answer(fid, claims)

    monkeypatch.setattr("api.media.wopi_files._current_answer", _answer_while_a_write_queues)
    real_write = pw.side_effect

    async def _person_write(agent, tree_rel, body):
        order.append("person write")
        await real_write(agent, tree_rel, body)
    pw.side_effect = _person_write

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://t",
                                 event_hooks={"request": [sign_request_async]}) as ac:
        resp = await ac.post(
            f"/wopi/files/{file_id}/contents?access_token={token}",
            content=b"person bytes", headers={"X-COOL-WOPI-Timestamp": loaded},
        )
    assert resp.status_code == 200
    await queued[0]
    assert order[:3] == ["check", "person write", "agent write"]
    assert target.read_bytes() == b"the agent's write"


@pytest.mark.asyncio
async def test_a_refused_precheck_writes_and_fans_out_nothing(temp_db, tmp_path, monkeypatch):
    import config
    from services.remote import workspace_fanout as wf
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path, raising=False)
    fo = AsyncMock()
    monkeypatch.setattr(wf, "fan_out_write", fo)
    monkeypatch.setattr(wf, "mark_fan_out_targets", AsyncMock(return_value={"mA": (5, 1)}))

    async def _no():
        return False
    assert await wf.propagate_write("agent-1", "workspace/x.md", b"hello", precheck=_no) is False
    assert not (tmp_path / "agent-1" / "workspace" / "x.md").exists()
    await wf.drain_save_fan_outs()
    fo.assert_not_awaited()

    async def _yes():
        return True
    assert await wf.propagate_write("agent-1", "workspace/x.md", b"hello", precheck=_yes) is True
    assert (tmp_path / "agent-1" / "workspace" / "x.md").read_bytes() == b"hello"
    await wf.drain_save_fan_outs()
    fo.assert_awaited_once()


def test_a_view_joining_after_a_write_does_not_let_the_old_save_through(temp_db, tmp_path, monkeypatch):
    # A second view of the open document (another device, a teammate) is
    # answered the file's new time, and Collabora then sends that time back
    # on the first view's save: the bytes the document was built from still
    # tell the write apart.
    client, target, file_id, token, pw, bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    assert _fetch(client, file_id, token) == b"agent bytes"
    _agent_rewrite(target)
    joined = _loaded_time(client, file_id, token)
    assert joined != loaded
    resp = _save(client, file_id, token, b"person bytes", joined)
    assert resp.status_code == 409
    assert resp.json() == {"COOLStatusCode": 1010}
    assert target.read_bytes() == b"the agent's rewrite"
    pw.assert_not_awaited()
    bc.assert_not_awaited()


def test_a_landed_save_is_the_documents_base(temp_db, tmp_path, monkeypatch):
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    _fetch(client, file_id, token)
    first = _save(client, file_id, token, b"one", _loaded_time(client, file_id, token))
    assert first.status_code == 200
    second = _save(client, file_id, token, b"two", first.json()["LastModifiedTime"])
    assert second.status_code == 200
    assert target.read_bytes() == b"two"
    assert pw.await_count == 2


def test_an_overwrite_after_a_refusal_is_the_new_base(temp_db, tmp_path, monkeypatch):
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    _fetch(client, file_id, token)
    _agent_rewrite(target)
    joined = _loaded_time(client, file_id, token)
    assert _save(client, file_id, token, b"person bytes", joined).status_code == 409
    forced = _save(client, file_id, token, b"person bytes")
    assert forced.status_code == 200
    assert target.read_bytes() == b"person bytes"
    after = _save(client, file_id, token, b"person bytes, more", forced.json()["LastModifiedTime"])
    assert after.status_code == 200


def test_the_same_bytes_rewritten_after_the_fetch_still_save(temp_db, tmp_path, monkeypatch):
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    _fetch(client, file_id, token)
    _agent_rewrite(target, b"agent bytes")
    assert _save(client, file_id, token, b"person bytes", loaded).status_code == 200
    pw.assert_awaited_once()


def test_a_file_past_the_hash_cap_keeps_the_timestamp_check_only(temp_db, tmp_path, monkeypatch):
    from api.media import wopi
    monkeypatch.setattr("api.media.wopi_bases._HASH_MAX_BYTES", 4)
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    _fetch(client, file_id, token)
    assert wopi._doc_base(file_id) == wopi._PAST_CAP
    _agent_rewrite(target)
    assert _save(client, file_id, token, b"person bytes", _loaded_time(client, file_id, token)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [None, 4], ids=["under the hash cap", "past it"])
async def test_a_host_cache_save_after_a_pull_and_a_joining_view_is_refused(temp_db, tmp_path, monkeypatch, cap):
    """A tool's read pulled the computer's new copy into the cache, and a view
    that joins is answered its time: the first view's save naming that time is
    refused by the bytes it was opened from, at any size."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from core.remote import remote_file_flow

    if cap is not None:
        monkeypatch.setattr("api.media.wopi_bases._HASH_MAX_BYTES", cap)

    push = AsyncMock(return_value=True)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", push)
    cache_file, rel = _seed_host_cache(tmp_path)
    os.utime(cache_file, (1_700_000_000, 1_700_000_000))
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "edit", "test-agent")
    file_id = _encode_file_id(rel)
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    _fetch(client, file_id, token)
    _agent_rewrite(cache_file, b"pulled again, changed")
    resp = _save(client, file_id, token, b"edited bytes", _loaded_time(client, file_id, token))
    assert resp.status_code == 409
    assert cache_file.read_bytes() == b"pulled again, changed"
    push.assert_not_awaited()


# ---------------------------------------------------------------------------
# A save from a chat's document pane refreshes the file's newest version
# ---------------------------------------------------------------------------


def test_a_pane_save_refreshes_its_chats_newest_version(temp_db, tmp_path, monkeypatch):
    client, target, file_id, token, _sid, jobs, copy = _pane_save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    resp = _save(client, file_id, token, b"edited by the person", loaded)
    assert resp.status_code == 200
    assert jobs == [("chat-p", "preview_version_refresh", True)]
    assert copy.read_bytes() == b"edited by the person"
    # A second save from the same pane keeps folding into that version.
    resp = _save(client, file_id, token, b"edited twice", resp.json()["LastModifiedTime"])
    assert resp.status_code == 200 and copy.read_bytes() == b"edited twice"


def test_an_agent_change_without_a_push_keeps_the_version(temp_db, tmp_path, monkeypatch):
    client, target, file_id, token, _sid, jobs, copy = _pane_save_rig(monkeypatch, tmp_path)
    target.write_bytes(b"the agent's unpushed edit")
    os.utime(target, (1_700_000_200, 1_700_000_200))
    loaded = _loaded_time(client, file_id, token)
    assert _save(client, file_id, token, b"person on top", loaded).status_code == 200
    assert jobs == [("chat-p", "preview_version_refresh", False)]
    assert copy.read_bytes() == b"agent bytes"


def test_saves_that_refresh_nothing(temp_db, tmp_path, monkeypatch):
    from api.media import wopi
    client, target, file_id, token, _sid, jobs, copy = _pane_save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    # A forced overwrite (no timestamp): the agent's delivery stays the version.
    assert _save(client, file_id, token, b"forced").status_code == 200
    # A workspace tab's token carries no chat.
    plain, _ = wopi.create_wopi_token("test-agent/workspace/x.docx", "user-bob-sub", "Bob",
                                      "edit", "test-agent")
    assert _save(client, file_id, plain, b"from the tab", _loaded_time(client, file_id, plain)).status_code == 200
    # A refused save.
    assert _save(client, file_id, token, b"stale", loaded).status_code == 409
    assert jobs == [] and copy.read_bytes() == b"agent bytes"


def test_a_pending_push_is_the_version_a_save_refreshes(temp_db, tmp_path, monkeypatch):
    from core.events import stream_pump
    from services.media import preview_snapshots
    client, target, file_id, token, sid, jobs, copy = _pane_save_rig(monkeypatch, tmp_path)
    pending = preview_snapshots.create_snapshot("chat-p", target)
    monkeypatch.setattr(stream_pump, "pending_preview_snapshot",
                        lambda chat_id, fid: pending if (chat_id, fid) == ("chat-p", file_id) else None)
    assert _save(client, file_id, token, b"edited", _loaded_time(client, file_id, token)).status_code == 200
    assert (tmp_path / "snaps" / "chat-p" / pending).read_bytes() == b"edited"
    assert copy.read_bytes() == b"agent bytes"


def test_a_save_replaced_before_the_stat_refreshes_nothing(temp_db, tmp_path, monkeypatch):
    # Another write of the same size lands between the save and its stat:
    # the version keeps the push's bytes rather than taking the other write's.
    from services.remote import workspace_fanout
    client, target, file_id, token, _sid, jobs, copy = _pane_save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)

    async def _write_then_replaced(agent, tree_rel, body, **_kw):
        (tmp_path / agent / tree_rel).write_bytes(b"x" * len(body))
    monkeypatch.setattr(workspace_fanout, "propagate_write", AsyncMock(side_effect=_write_then_replaced))
    assert _save(client, file_id, token, b"edited by the person", loaded).status_code == 200
    assert jobs == [] and copy.read_bytes() == b"agent bytes"


def test_another_chats_token_refreshes_only_its_own_chat(temp_db, tmp_path, monkeypatch):
    from api.media import wopi
    client, target, file_id, _token, _sid, jobs, copy = _pane_save_rig(monkeypatch, tmp_path)
    other, _ = wopi.create_wopi_token("test-agent/workspace/x.docx", "user-bob-sub", "Bob",
                                      "edit", "test-agent", chat_id="chat-q")
    assert _save(client, file_id, other, b"from chat q", _loaded_time(client, file_id, other)).status_code == 200
    assert jobs == [("chat-q", "preview_version_refresh", False)]
    assert copy.read_bytes() == b"agent bytes"


def test_a_file_the_check_cannot_read_saves_without_it(temp_db, tmp_path, monkeypatch):
    # Only a file gone since the load is a conflict; one that is there but
    # cannot be read (descriptors exhausted, an I/O error) fails open.
    import errno

    from api.media import wopi
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)

    def _emfile(root, rel):
        raise OSError(errno.EMFILE, "Too many open files")
    monkeypatch.setattr(wopi.safe_fs, "open_regular_for_read", _emfile)
    assert _save(client, file_id, token, b"person bytes", loaded).status_code == 200
    pw.assert_awaited_once()


def test_the_live_remint_names_its_chat(temp_db, tmp_path, monkeypatch):
    from auth import tokens
    from storage import database as db
    client = _chat_mint_client(monkeypatch, tmp_path)
    _seed_file(tmp_path, "workspace/r.docx")
    monkeypatch.setattr(db, "get_preview_event_by_file", lambda cid, fid: {"id": 1})
    fid = _encode_file_id("test-agent/workspace/r.docx")
    body = client.get(f"/v1/documents/preview-wopi-url?chat_id=c1&file_id={fid}").json()
    claims = tokens.decode(body["access_token"], tokens.WOPI)
    assert claims["chat_id"] == "c1"


# ---------------------------------------------------------------------------
# The bases and the answered times survive a restart of the server
# ---------------------------------------------------------------------------


def _restart_memory():
    """The proxy's memory as after a restart: no answered time, no base, no
    row read from the store yet."""
    from api.media import wopi_bases
    for table in (wopi_bases._stable_times, wopi_bases._doc_bases, wopi_bases._base_stats,
                  wopi_bases._pending, wopi_bases._primed):
        table.clear()


def test_a_restart_keeps_the_documents_base(temp_db, tmp_path, monkeypatch):
    """A document loaded before a restart is judged by the bytes it was built
    from after it too: a save over an agent's rewrite in the same second is
    refused, and the rewrite stays."""
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    _fetch(client, file_id, token)
    loaded = _loaded_time(client, file_id, token)
    target.write_bytes(b"the agent's rewrite")
    os.utime(target, ns=(1_700_000_000_500_000_000, 1_700_000_000_500_000_000))
    _restart_memory()
    resp = _save(client, file_id, token, b"person bytes", loaded)
    assert resp.status_code == 409
    assert target.read_bytes() == b"the agent's rewrite"
    pw.assert_not_awaited()


def test_a_landed_save_is_the_documents_base_after_a_restart(temp_db, tmp_path, monkeypatch):
    """A save lands, the server restarts, and the next save of the same
    document, naming the time that save answered, lands too."""
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    _fetch(client, file_id, token)
    loaded = _loaded_time(client, file_id, token)
    first = _save(client, file_id, token, b"first save", loaded)
    assert first.status_code == 200
    _restart_memory()
    second = _save(client, file_id, token, b"second save", first.json()["LastModifiedTime"])
    assert second.status_code == 200 and target.read_bytes() == b"second save"


@pytest.mark.asyncio
async def test_a_host_document_keeps_its_base_across_a_restart(temp_db, tmp_path, monkeypatch):
    """A document on a computer loaded before a restart saves after it: the
    pane's save expects the bytes the document was built from, read from the
    store."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from core.remote import remote_file_flow

    push = AsyncMock(return_value=True)
    monkeypatch.setattr(remote_file_flow, "push_back_host_path", push)
    cache_file, rel = _seed_host_cache(tmp_path)
    token, _ = wopi.create_wopi_token(rel, "agent", "Agent", "edit", "test-agent")
    file_id = _encode_file_id(rel)
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    loaded = _loaded_time(client, file_id, token)
    assert _fetch(client, file_id, token) == b"old bytes"
    _restart_memory()
    resp = _save(client, file_id, token, b"edited bytes", loaded)
    assert resp.status_code == 200, resp.text
    push.assert_awaited_once_with("sess-1", str(cache_file), pane=True,
                                  base="sha256:" + hashlib.sha256(b"old bytes").hexdigest(),
                                  refused_out={})


def test_a_files_answer_never_writes_its_base(temp_db, tmp_path, monkeypatch):
    """Only a load and a landed save write a document's base: CheckFileInfo
    after an agent's rewrite answers its new time and leaves the stored base
    the bytes the document was built from."""
    from storage.files import db_document_bases
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    _fetch(client, file_id, token)
    _agent_rewrite(target)
    _loaded_time(client, file_id, token)
    row = db_document_bases.get(file_id)
    assert row["base_hash"] == hashlib.sha256(b"agent bytes").hexdigest()
    assert row["agent"] == "test-agent"
    assert row["answer_size"] == len(b"the agent's rewrite")


def test_a_prime_never_overwrites_a_newer_base(temp_db):
    """A row read from the store fills only what memory has not noted since."""
    from api.media import wopi_bases
    wopi_bases._note_doc_base("doc-1", "newer", (5, 7))
    wopi_bases._prime_from("doc-1", {"base_hash": "older", "base_size": 1, "base_mtime_ns": 2,
                                     "answer": "2026-01-01T00:00:00.000Z", "answer_size": 1,
                                     "answer_mtime_ns": 2, "answer_hash": "older"})
    assert wopi_bases._doc_base("doc-1") == "newer"
    assert wopi_bases._base_stat("doc-1") == (5, 7)
    assert wopi_bases._stable_times["doc-1"][0] == "2026-01-01T00:00:00.000Z"


@pytest.mark.asyncio
async def test_a_missing_row_is_read_once_and_a_failed_read_again(temp_db, monkeypatch):
    from api.media import wopi_bases
    from storage.files import db_document_bases
    calls = []

    def _get(file_id):
        calls.append(file_id)
        if len(calls) == 1:
            raise psycopg.OperationalError("store down")
        return None

    monkeypatch.setattr(db_document_bases, "get", _get)
    await wopi_bases.prime("doc-2")
    assert "doc-2" not in wopi_bases._primed
    await wopi_bases.prime("doc-2")
    await wopi_bases.prime("doc-2")
    assert calls == ["doc-2", "doc-2"]


def test_a_store_that_cannot_be_read_answers_as_today(temp_db, tmp_path, monkeypatch):
    from storage.files import db_document_bases
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)

    def _down(*_a, **_k):
        raise psycopg.OperationalError("store down")

    monkeypatch.setattr(db_document_bases, "get", _down)
    monkeypatch.setattr(db_document_bases, "put", _down)
    loaded = _loaded_time(client, file_id, token)
    resp = _save(client, file_id, token, b"person bytes", loaded)
    assert resp.status_code == 200, resp.text
    assert target.read_bytes() == b"person bytes"


def test_an_older_write_never_replaces_a_newer_row(temp_db):
    from storage.files import db_document_bases
    base = {"file_id": "doc-3", "kind": "base", "base_size": 1, "base_mtime_ns": 1}
    db_document_bases.put("test-agent", [{**base, "base_hash": "newer", "at": 20.0}])
    db_document_bases.put("test-agent", [{**base, "base_hash": "older", "at": 10.0}])
    assert db_document_bases.get("doc-3")["base_hash"] == "newer"
    db_document_bases.put("test-agent", [{**base, "base_hash": "newest", "at": 30.0}])
    assert db_document_bases.get("doc-3")["base_hash"] == "newest"


# ---------------------------------------------------------------------------
# A save no one can answer goes to its person's Recover bin
# ---------------------------------------------------------------------------


def _bob():
    from storage import database as task_store
    task_store.upsert_user("user-bob-sub", "bob@t.com", "Bob", "member")
    return task_store.get_username_by_sub("user-bob-sub")


def _kept():
    from storage.pg import get_conn
    with get_conn() as conn:
        return conn.execute("SELECT * FROM recover_bin ORDER BY binned_at").fetchall()


def _kept_bytes(entry):
    from storage.files import recover_bin_store
    return recover_bin_store.read_bytes(entry)


_CLOSING = {"X-COOL-WOPI-IsExitSave": "true"}


def _not_saved(username):
    return [r for r in _kept() if r["rel_path"] == f"users/{username}/workspace/Not saved/x.docx"]


def _told(monkeypatch):
    from services.notifications import file_updates
    told = []

    async def _tell(sub, **kw):
        told.append((kw["why"], kw.get("kept", False)))

    monkeypatch.setattr(file_updates, "tell_refused_save", _tell)
    return told


def test_each_refused_version_is_kept_in_place_of_the_one_before(temp_db, tmp_path, monkeypatch):
    """A save refused as changed while its editor is open goes to the person's
    own Recover bin under "Not saved", with its notice. The same bytes again
    ask the bin nothing; a newer version takes the older one's place once it
    is kept, and the person is told the bin holds their version."""
    from core.remote.sync import keep
    username = _bob()
    told = _told(monkeypatch)
    asked = []
    real = keep.keep_bytes

    async def _counted(*a, **kw):
        asked.append(a[2])
        return await real(*a, **kw)

    monkeypatch.setattr(keep, "keep_bytes", _counted)
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    _agent_rewrite(target)
    assert _save(client, file_id, token, b"person bytes", loaded).status_code == 409
    assert _save(client, file_id, token, b"person bytes", loaded).status_code == 409
    assert asked == [b"person bytes"]
    rows = _not_saved(username)
    assert [_kept_bytes(r) for r in rows] == [b"person bytes"]
    assert rows[0]["agent_slug"] == "test-agent" and rows[0]["owner_sub"] == "user-bob-sub"
    assert rows[0]["notice"]["kind"] == "not saved" and rows[0]["notice"]["person"] == username
    assert _save(client, file_id, token, b"person bytes, more", loaded).status_code == 409
    assert [_kept_bytes(r) for r in _not_saved(username)] == [b"person bytes, more"]
    assert told == [("changed", True)]
    assert target.read_bytes() == b"the agent's rewrite"
    pw.assert_not_awaited()


def test_a_version_refused_after_an_overwrite_landed_is_kept_too(temp_db, tmp_path, monkeypatch):
    """Her version is kept, her Overwrite lands, the agent writes again and her
    next save is refused: that version is kept beside the first."""
    username = _bob()
    told = _told(monkeypatch)
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    _agent_rewrite(target)
    assert _save(client, file_id, token, b"version one", loaded).status_code == 409
    landed = _save(client, file_id, token, b"version one")
    assert landed.status_code == 200
    _agent_rewrite(target, b"the agent again", 1_700_000_200)
    assert _save(client, file_id, token, b"version two", landed.json()["LastModifiedTime"]).status_code == 409
    assert sorted(_kept_bytes(r) for r in _not_saved(username)) == [b"version one", b"version two"]
    assert told == [("changed", True), ("saved", False), ("changed", True)]


def test_a_document_loaded_again_keeps_each_sittings_version(temp_db, tmp_path, monkeypatch):
    """Her version is kept, then the editor loads the document again from the
    file (Discard, a reopened tab), the agent writes again and her next save is
    refused: that version is kept beside the first. A save that lands still
    takes the bar away."""
    username = _bob()
    told = _told(monkeypatch)
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    _agent_rewrite(target)
    assert _save(client, file_id, token, b"monday's version", loaded).status_code == 409
    _fetch(client, file_id, token)
    again = _loaded_time(client, file_id, token)
    _agent_rewrite(target, b"the agent again", 1_700_000_200)
    assert _save(client, file_id, token, b"tuesday's version", again).status_code == 409
    assert sorted(_kept_bytes(r) for r in _not_saved(username)) == [b"monday's version", b"tuesday's version"]
    assert _save(client, file_id, token, b"tuesday's version").status_code == 200
    assert told == [("changed", True), ("changed", True), ("saved", False)]


def test_the_bar_hears_kept_only_when_the_bin_holds_the_version(temp_db, tmp_path, monkeypatch):
    """A version the bin could not keep is told as not kept, and the copy kept
    before it stays; the next version the bin keeps takes the older's place."""
    from core.remote.sync import keep
    username = _bob()
    told = _told(monkeypatch)
    real = keep.keep_bytes
    full = {"on": False}

    async def _maybe_full(*a, **kw):
        return keep.Copy(keep.Kept.NO_ROOM) if full["on"] else await real(*a, **kw)

    monkeypatch.setattr(keep, "keep_bytes", _maybe_full)
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    _agent_rewrite(target)
    assert _save(client, file_id, token, b"version one", loaded).status_code == 409
    full["on"] = True
    assert _save(client, file_id, token, b"version two", loaded).status_code == 409
    assert [_kept_bytes(r) for r in _not_saved(username)] == [b"version one"]
    full["on"] = False
    assert _save(client, file_id, token, b"version three", loaded).status_code == 409
    assert [_kept_bytes(r) for r in _not_saved(username)] == [b"version three"]
    assert told == [("changed", True), ("changed", False), ("changed", True)]


def test_two_documents_of_one_file_each_keep_their_own_version(temp_db, tmp_path, monkeypatch):
    """Two documents of one file (two generations) are two runs: the version
    refused in one never takes the place of the other's."""
    from api.media import wopi
    username = _bob()
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    other_id = wopi.encode_wopi_id("test-agent/workspace/x.docx", 1)
    other, _ = wopi.create_wopi_token("test-agent/workspace/x.docx", "user-bob-sub", "Bob", "edit",
                                      "test-agent", generation=1)
    loaded = _loaded_time(client, file_id, token)
    other_loaded = _loaded_time(client, other_id, other)
    _agent_rewrite(target)
    assert _save(client, file_id, token, b"first document", loaded).status_code == 409
    assert _save(client, other_id, other, b"second document", other_loaded).status_code == 409
    assert sorted(_kept_bytes(r) for r in _not_saved(username)) == [b"first document", b"second document"]


@pytest.mark.parametrize("renewed", [False, True])
def test_a_renewal_keeps_the_save_of_a_document_open_for_editing(renewed, temp_db, tmp_path, monkeypatch):
    """A file that grew past one save under an open document: the person's
    save is refused as changed and kept, and so is the editor's last save,
    with the pass they held and with the pass its renewal gave them. The
    renewal names the bound for a pane that loads with it."""
    import config
    from api.media import wopi
    from auth.providers import UserContext, get_current_user
    username = _bob()
    told = _told(monkeypatch)
    monkeypatch.setattr("api.media.wopi_access._person_holds_now", lambda *a: True)
    client, target, file_id, _token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    sign_in = ("sign-in-b", int(time.time()))
    token, _ = wopi.create_wopi_token("test-agent/workspace/x.docx", "user-bob-sub", "Bob", "edit",
                                      "test-agent", sign_in=sign_in)
    loaded = _loaded_time(client, file_id, token)
    monkeypatch.setattr(config, "UPLOAD_ONE_REQUEST_MAX_BYTES", 1024)
    _agent_rewrite(target, b"y" * 4096)
    if renewed:
        bob = UserContext(sub="user-bob-sub", email="bob@t.com", name="Bob", role="creator",
                          agents=["test-agent"], agent_roles={"test-agent": "editor"},
                          sign_in_id=sign_in[0], sign_in_iat=sign_in[1])

        async def _bob_asks():
            return bob

        app = FastAPI()
        app.include_router(wopi.router)
        app.dependency_overrides[get_current_user] = _bob_asks
        answer = signed_client(app).post("/v1/documents/wopi-renew", json={"access_token": token}).json()
        assert (answer["permissions"], answer["read_only_over"]) == ("edit", 1024)
        token = answer["access_token"]
    assert _save(client, file_id, token, b"person bytes", loaded).status_code == 409
    assert [_kept_bytes(r) for r in _not_saved(username)] == [b"person bytes"]
    assert told == [("changed", True)]
    last = _save(client, file_id, token, b"person bytes, last", loaded, **_CLOSING)
    assert not 200 <= last.status_code < 300
    assert [_kept_bytes(r) for r in _not_saved(username)] == [b"person bytes, last"]
    assert target.read_bytes() == b"y" * 4096
    pw.assert_not_awaited()


@pytest.mark.parametrize("ended", [False, True])
def test_an_unsigned_last_save_is_kept_only_while_its_pass_is_good(ended, temp_db, tmp_path, monkeypatch):
    """With the switch that accepts Collabora's unsigned calls, a pass that has
    ended names no sender: its last save keeps nothing."""
    from fastapi.testclient import TestClient

    import config
    username = _bob()
    monkeypatch.setattr(config, "WOPI_ACCEPT_UNSIGNED", True, raising=False)

    async def _no_key_advertised():
        return None

    monkeypatch.setattr("api.media.wopi_proof._unsigned", _no_key_advertised)
    if ended:
        monkeypatch.setattr("api.media.wopi_access._WOPI_TOKEN_TTL", -60)
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    client = TestClient(client.app)
    loaded = None
    if not ended:
        loaded = _loaded_time(client, file_id, token)
        _agent_rewrite(target)
    resp = _save(client, file_id, token, b"closing bytes", loaded, **_CLOSING)
    assert not 200 <= resp.status_code < 300
    assert [_kept_bytes(r) for r in _not_saved(username)] == ([] if ended else [b"closing bytes"])


@pytest.mark.parametrize("why", ["changed", "expired", "signed out", "lowered to view", "write failed"])
def test_a_closing_editors_refused_save_is_kept_for_its_person(why, temp_db, tmp_path, monkeypatch):
    """The last save of a closing editor that is not answered 2xx goes to the
    person's own Recover bin, never to the file."""
    username = _bob()
    if why == "expired":
        monkeypatch.setattr("api.media.wopi_access._WOPI_TOKEN_TTL", -60)
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = None
    if why == "changed":
        loaded = _loaded_time(client, file_id, token)
        _agent_rewrite(target)
    elif why == "signed out":
        monkeypatch.setattr("api.media.wopi_access._person_holds_now", lambda sub, iat: False)
    elif why == "lowered to view":
        monkeypatch.setattr("api.media.wopi_access._standing_now", lambda sub, agent, path, chat: "view")
    elif why == "write failed":
        pw.side_effect = OSError("disk")
    try:
        resp = _save(client, file_id, token, b"closing bytes", loaded, **_CLOSING)
    except OSError:
        assert why == "write failed"
    else:
        assert not 200 <= resp.status_code < 300
    rows = _kept()
    assert [r["rel_path"] for r in rows] == [f"users/{username}/workspace/Not saved/x.docx"]
    assert _kept_bytes(rows[0]) == b"closing bytes"
    assert target.read_bytes() != b"closing bytes"


@pytest.mark.parametrize("why", ["no proof", "a view pass", "no username", "ended a day ago", "answered 2xx"])
def test_a_save_that_may_not_be_kept_keeps_nothing(why, temp_db, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import config
    if why != "no username":
        _bob()
    if why in ("no proof", "ended a day ago"):
        monkeypatch.setattr("api.media.wopi_access._WOPI_TOKEN_TTL", -60 if why == "no proof" else -25 * 3600)
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    if why == "a view pass":
        from api.media import wopi
        token, _ = wopi.create_wopi_token("test-agent/workspace/x.docx", "user-bob-sub", "Bob", "view",
                                          "test-agent")
    if why == "no proof":
        monkeypatch.setattr(config, "WOPI_ACCEPT_UNSIGNED", False, raising=False)
        client = TestClient(client.app)
    loaded = None
    if why == "no username":
        loaded = _loaded_time(client, file_id, token)
        _agent_rewrite(target)
    if why == "answered 2xx":
        _fetch(client, file_id, token)
    resp = _save(client, file_id, token, b"closing bytes", loaded, **_CLOSING)
    assert (resp.status_code == 200) == (why == "answered 2xx")
    assert _kept() == []


def test_a_full_bin_makes_room_for_a_persons_unsaved_work(temp_db, tmp_path, monkeypatch):
    """A person's own unsaved work takes the place of the bin's oldest copies,
    as a refused save on a computer does."""
    import asyncio as _asyncio

    from core.remote.sync import keep
    from storage.files import recover_bin_store
    username = _bob()
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: 100)
    older = _asyncio.run(keep.keep_bytes("test-agent", "workspace/old.txt", b"o" * 80, "deleted"))
    assert older.kept is keep.Kept.KEPT
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    _agent_rewrite(target)
    assert _save(client, file_id, token, b"p" * 50, loaded, **_CLOSING).status_code == 409
    assert [r["rel_path"] for r in _kept()] == [f"users/{username}/workspace/Not saved/x.docx"]


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["the computer changed it", "the computer is offline"])
async def test_a_closing_save_of_a_computers_file_is_kept(why, temp_db, tmp_path, monkeypatch):
    """The last save of a document on a computer that the computer refuses, or
    cannot take, goes to the person's own Recover bin."""
    _wopi_config(monkeypatch, tmp_path)
    from api.media import wopi
    from core.remote import remote_file_flow
    username = _bob()

    async def _push(session_id, path, **kw):
        if why == "the computer changed it":
            kw["refused_out"]["changed"] = True
        return False

    monkeypatch.setattr(remote_file_flow, "push_back_host_path", AsyncMock(side_effect=_push))
    monkeypatch.setattr(remote_file_flow, "refresh_host_cache", AsyncMock(return_value=True))
    _cache_file, rel = _seed_host_cache(tmp_path)
    token, _ = wopi.create_wopi_token(rel, "user-bob-sub", "Bob", "edit", "test-agent")
    file_id = _encode_file_id(rel)
    app = FastAPI()
    app.include_router(wopi.router)
    client = signed_client(app)
    _fetch(client, file_id, token)
    resp = _save(client, file_id, token, b"closing bytes", **_CLOSING)
    assert resp.status_code == (409 if why == "the computer changed it" else 500)
    rows = _kept()
    assert [r["rel_path"] for r in rows] == [f"users/{username}/workspace/Not saved/x.docx"]
    assert _kept_bytes(rows[0]) == b"closing bytes"


# ---------------------------------------------------------------------------
# The editor's Overwrite keeps what it replaces; a refusal tells its person
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["changed", "no base known", "past the cap", "unchanged", "the bin full"])
def test_an_overwrite_keeps_what_it_replaces(case, temp_db, tmp_path, monkeypatch):
    """A save that names no time replaces bytes its document was not built
    from only once the bin kept them; when it cannot, the save is refused and
    the file stays."""
    from core.remote.sync import keep
    _bob()
    if case == "past the cap":
        monkeypatch.setattr("api.media.wopi_bases._HASH_MAX_BYTES", 4)
    if case == "the bin full":
        async def _no_room(*_a, **_kw):
            return keep.Copy(keep.Kept.NO_ROOM)
        monkeypatch.setattr(keep, "keep_platform_copy", _no_room)
    client, target, file_id, token, pw, _bc = _save_rig(monkeypatch, tmp_path)
    if case != "no base known":
        _fetch(client, file_id, token)
    if case != "unchanged":
        _agent_rewrite(target)
    resp = _save(client, file_id, token, b"person bytes")
    shared = [r for r in _kept() if r["rel_path"] == "workspace/x.docx"]
    if case == "the bin full":
        assert resp.status_code == 409
        assert target.read_bytes() == b"the agent's rewrite"
        return
    assert resp.status_code == 200 and target.read_bytes() == b"person bytes"
    if case == "unchanged":
        assert shared == []
    else:
        assert [_kept_bytes(r) for r in shared] == [b"the agent's rewrite"]
        assert shared[0]["notice"]["kind"] == "overwritten"


def test_a_refusal_tells_its_person_once_a_minute(temp_db, tmp_path, monkeypatch):
    from services.notifications import file_updates
    told = []

    async def _tell(sub, **kw):
        told.append((sub, kw["why"], kw.get("kept", False), kw["file_id"], kw["agent_slug"], kw["rel_path"]))

    monkeypatch.setattr(file_updates, "tell_refused_save", _tell)
    client, target, file_id, token, _pw, _bc = _save_rig(monkeypatch, tmp_path)
    loaded = _loaded_time(client, file_id, token)
    _agent_rewrite(target)
    assert _save(client, file_id, token, b"a", loaded).status_code == 409
    assert _save(client, file_id, token, b"b", loaded).status_code == 409
    assert _save(client, file_id, token, b"c", loaded, **_CLOSING).status_code == 409
    assert told == [("user-bob-sub", "changed", False, file_id, "test-agent", "workspace/x.docx")]
    # The editor's Overwrite lands: the bar goes, once.
    assert _save(client, file_id, token, b"d").status_code == 200
    assert _save(client, file_id, token, b"e").status_code == 200
    assert told[1:] == [("user-bob-sub", "saved", False, file_id, "test-agent", "workspace/x.docx")]
