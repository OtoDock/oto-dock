"""The order of two sides on one path, as the program answers it: a push or a
delete beside a change on this machine, two pushes beside each other, and a
scan beside its session's end. Every order is made by an event the test holds.

A test whose docstring starts with "Loses a copy" states an answer that loses or
replaces a copy somebody made. It changes with that answer.
"""

import asyncio
import base64
import hashlib
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from satellite.config import SatelliteConfig
from satellite.host import safe_fs
from satellite.sessions.session_manager import SessionManager
from satellite.terminal.pty_session_base import BasePtySession
from satellite.transport import file_sync

AGENT = "test-agent"
REL = "workspace/notes.md"
OLD, NEW, EDIT = b"the old copy", b"the platform's new copy", b"an edit made on this machine"


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class _WS:
    def __init__(self):
        self.sent = []

    async def enqueue_send(self, msg):
        self.sent.append(msg)

    def ack(self):
        return self.sent[-1]


@pytest.fixture
def machine(tmp_path):
    config = SatelliteConfig(
        machine_id="m", machine_secret="s", platform_url="ws://localhost:1/v1/satellite",
        agents_dir=tmp_path / "agents", mcps_dir=tmp_path / "mcps")
    (config.agents_dir / AGENT / "workspace").mkdir(parents=True)
    manager = SessionManager(config)

    def put(rel, data, *, age=600.0):
        path = config.agents_dir / AGENT / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (time.time() - age, time.time() - age))
        return path

    def session(sid):
        manager.sessions[sid] = SimpleNamespace(
            agent_slug=AGENT,
            _file_snapshot=file_sync.snapshot_agent_dir(config.agents_dir / AGENT))
        return manager.sessions[sid]._file_snapshot

    return SimpleNamespace(manager=manager, root=config.agents_dir / AGENT, put=put,
                           session=session, ws=_WS())


def _stat(path) -> dict:
    st = os.lstat(path)
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _write(data=NEW, rel=REL, **fields) -> dict:
    return {"type": "file_push", "agent_slug": AGENT, "path": rel, "action": "write",
            "command_id": "c", "content_b64": base64.b64encode(data).decode(),
            "hash": _sha(data), **fields}


def _chunks(data, rel=REL, size=8, **fields) -> list[dict]:
    parts = [data[i:i + size] for i in range(0, len(data), size)]
    return [{"type": "file_push", "agent_slug": AGENT, "path": rel, "action": "write_chunk",
             "command_id": f"c{i}", "chunk_index": i, "total_chunks": len(parts),
             "content_b64": base64.b64encode(part).decode(),
             "hash": _sha(data) if i == len(parts) - 1 else "", **fields}
            for i, part in enumerate(parts)]


def _delete(rel=REL, **fields) -> dict:
    return {"type": "file_push", "agent_slug": AGENT, "path": rel, "action": "delete",
            "command_id": "c", **fields}


async def _push(machine, *frames) -> list[str]:
    """Each frame's status. Each frame is a ``file_push`` task of its own, made
    in their order, and each task queues its frame at its first step, so the
    writer gets them in that order. The link itself queues a frame in the step
    that reads it (``queue_push``)."""
    start = len(machine.ws.sent)
    tasks = [asyncio.ensure_future(machine.manager.file_push(f, machine.ws)) for f in frames]
    await asyncio.gather(*tasks)
    return [ack["status"] for ack in machine.ws.sent[start:]]


# -- what an expectation means to the program ------------------------------------------------


@pytest.mark.parametrize("expect", ["live", {}, {"absent": True}, {"size": 1}, "unknown"])
@pytest.mark.asyncio
async def test_an_expectation_with_no_stat_is_the_live_window_alone(machine, expect):
    """No ``hashes`` and no stat: a rolled-back platform's push, today's rule."""
    path = machine.put(REL, EDIT)
    assert await _push(machine, _write(expect=expect)) == ["ok"]
    assert path.read_bytes() == NEW
    machine.put(REL, EDIT, age=0)
    assert await _push(machine, _write(expect=expect)) == ["stale"]
    assert machine.ws.ack()["reason"] == "live" and path.read_bytes() == EDIT


@pytest.mark.asyncio
async def test_an_expectation_with_hashes_is_decided_by_content(machine):
    """The copy's hash, whatever its age: one of ``hashes`` or the push's own
    takes the push, any other is refused with its hash, and an empty list
    refuses any copy there."""
    path = machine.put(REL, EDIT)
    assert await _push(machine, _write(expect={"hashes": [_sha(OLD)]})) == ["stale"]
    assert machine.ws.ack()["hash"] == _sha(EDIT) and path.read_bytes() == EDIT
    assert await _push(machine, _write(expect={"hashes": []})) == ["stale"]
    machine.put(REL, EDIT, age=0)
    assert await _push(machine, _write(expect={"hashes": [_sha(EDIT)]})) == ["ok"]
    assert path.read_bytes() == NEW
    assert await _push(machine, _write(expect={"hashes": []})) == ["ok"]


@pytest.mark.asyncio
async def test_the_hashes_decide_whatever_stat_the_expectation_carries(machine):
    """The stat a platform sends has no change time: with ``hashes`` it is not
    asked."""
    path = machine.put(REL, EDIT, age=0)
    expect = {**_stat(path), "hashes": [_sha(OLD)]}
    assert await _push(machine, _write(expect=expect)) == ["stale"]
    assert path.read_bytes() == EDIT
    path = machine.put(REL, OLD)
    assert await _push(machine, _write(expect={"size": 1, "mtime_ns": 1, "hashes": [_sha(OLD)]})) == ["ok"]
    assert path.read_bytes() == NEW


@pytest.mark.asyncio
async def test_a_frame_with_no_expectation_replaces_anything(machine):
    path = machine.put(REL, EDIT, age=0)
    assert await _push(machine, _write()) == ["ok"] and path.read_bytes() == NEW


# -- a push beside an edit -------------------------------------------------------------------------


@pytest.mark.parametrize("edited", ["before the look", "between the look and the rename", "after the rename"])
@pytest.mark.asyncio
async def test_an_edit_beside_a_write(machine, monkeypatch, edited):
    """The write looks again right before its rename: an edit between its first
    look and the rename is refused, one after the rename stands."""
    path = machine.put(REL, OLD)
    expect = _stat(path)
    real = safe_fs.atomic_write_beneath

    def write(*a, **kw):
        if edited == "between the look and the rename":
            path.write_bytes(EDIT)
        real(*a, **kw)

    monkeypatch.setattr(safe_fs, "atomic_write_beneath", write)
    if edited == "before the look":
        path.write_bytes(EDIT)
    answer = await _push(machine, _write(expect=expect))
    if edited == "after the rename":
        path.write_bytes(EDIT)
    ends = {"before the look": (["stale"], EDIT), "between the look and the rename": (["stale"], EDIT),
            "after the rename": (["ok"], EDIT)}
    assert (answer, path.read_bytes()) == ends[edited]


@pytest.mark.parametrize("edited", ["between two chunks", "between the last look and the rename"])
@pytest.mark.asyncio
async def test_an_edit_beside_a_chunked_write(machine, monkeypatch, edited):
    path = machine.put(REL, OLD)
    frames = _chunks(NEW, expect=_stat(path))
    real = safe_fs.commit_partial

    def commit(*a, **kw):
        if edited == "between the last look and the rename":
            path.write_bytes(EDIT)
        real(*a, **kw)

    monkeypatch.setattr(safe_fs, "commit_partial", commit)
    answers = await _push(machine, frames[0])
    if edited == "between two chunks":
        path.write_bytes(EDIT)
    answers += await _push(machine, *frames[1:])
    assert answers == ["ok", "ok", "stale"] and path.read_bytes() == EDIT
    assert sorted(p.name for p in path.parent.iterdir()) == ["notes.md"]


@pytest.mark.asyncio
async def test_a_program_that_holds_the_file_open_writes_on_into_the_replaced_one(machine):
    """What an append after the rename reaches is no longer the file."""
    path = machine.put(REL, OLD)
    held = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        assert await _push(machine, _write(expect=_stat(path))) == ["ok"]
        os.write(held, b" and more")
    finally:
        os.close(held)
    assert path.read_bytes() == NEW


# -- two pushes of one path -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_chunked_pushes_never_share_a_staging_file(machine):
    """Each transfer stages in a file of its own word: the second one's first
    chunk ends the first, whose later chunks find no transfer, and the second
    lands whole."""
    path = machine.put(REL, OLD)
    one, two = _chunks(b"1" * 24, transfer="0" * 12), _chunks(b"2" * 24, transfer="1" * 12)
    answers = await _push(machine, one[0], two[0], one[1], two[1], one[2], two[2])
    assert answers == ["ok", "ok", "error", "ok", "error", "ok"]
    assert path.read_bytes() == b"2" * 24 and sorted(p.name for p in path.parent.iterdir()) == ["notes.md"]


@pytest.mark.asyncio
async def test_one_chunked_push_after_another_lands(machine):
    path = machine.put(REL, OLD)
    assert set(await _push(machine, *_chunks(b"1" * 24), *_chunks(b"2" * 24))) == {"ok"}
    assert path.read_bytes() == b"2" * 24


@pytest.mark.asyncio
async def test_a_chunked_push_leaves_a_persons_file_of_the_old_staging_name(machine):
    """A person's own ``film.mkv.partial`` is no staging file of the writer's."""
    own = machine.put("workspace/film.mkv.partial", b"a download of my own")
    assert set(await _push(machine, *_chunks(NEW, rel="workspace/film.mkv"))) == {"ok"}
    assert own.read_bytes() == b"a download of my own"


@pytest.mark.asyncio
async def test_a_cut_chunked_push_leaves_its_staging_file_until_the_next_one(machine):
    """Hidden, of the transfer's word (one minted when the platform sends none),
    never listed, and removed by the next push's first chunk."""
    path = machine.put(REL, OLD)
    await _push(machine, _chunks(NEW)[0])
    (staged,) = [p for p in path.parent.iterdir() if p.name != "notes.md"]
    assert safe_fs._TEMP_SHAPE.fullmatch(staged.name) and staged.name.startswith(".notes.md.")
    assert staged.read_bytes() == NEW[:8] and path.read_bytes() == OLD
    assert not [k for k in file_sync.snapshot_agent_dir(machine.root) if k.endswith(".partial")]
    assert set(await _push(machine, *_chunks(NEW))) == {"ok"}
    assert path.read_bytes() == NEW and not staged.exists()


@pytest.mark.asyncio
async def test_frames_of_one_path_are_applied_in_the_order_they_came(machine):
    path = machine.put(REL, OLD)
    assert await _push(machine, _write(b"one"), _delete(), _write(b"two"), _write(b"three")) == ["ok"] * 4
    assert path.read_bytes() == b"three"
    assert await _push(machine, _write(b"four"), _delete()) == ["ok"] * 2 and not path.exists()


# -- a delete ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("age", [600.0, 0.0], ids=["an older edit", "an edit of this moment"])
@pytest.mark.asyncio
async def test_a_delete_over_an_edit_is_refused_whatever_its_age(machine, age):
    """The copy there is not the one the platform expects: the delete answers
    ``stale`` with its stat and hash, and the edit stays."""
    path = machine.put(REL, EDIT, age=age)
    expect = {"size": len(OLD), "mtime_ns": 1, "hashes": [_sha(OLD)]}
    assert await _push(machine, _delete(expect=expect)) == ["stale"]
    assert machine.ws.ack()["hash"] == _sha(EDIT) and path.read_bytes() == EDIT


@pytest.mark.parametrize("stands", ["nothing", "a folder", "a link", "nothing, and no folder"])
@pytest.mark.asyncio
async def test_what_a_delete_answers(machine, tmp_path, stands):
    """No file at the name removes nothing: ``ok`` with ``removed`` false, no stat;
    a link there (into the agent's folder) and its target stay."""
    path = machine.root / REL
    target = machine.root / "workspace" / "target.md"
    target.write_bytes(OLD)
    if stands == "a folder":
        path.mkdir()
    elif stands == "a link":
        path.symlink_to(target)
    rel = "workspace/no/such/notes.md" if "no folder" in stands else REL
    assert await _push(machine, _delete(rel)) == ["ok"]
    assert machine.ws.ack()["removed"] is False and "size" not in machine.ws.ack()
    assert target.read_bytes() == OLD
    assert path.is_dir() is (stands == "a folder") and path.is_symlink() is (stands == "a link")


@pytest.mark.asyncio
async def test_a_delete_the_platform_wants_no_answer_to_gets_none(machine):
    machine.put(REL, OLD)
    frame = _delete()
    del frame["command_id"]
    assert await _push(machine, frame) == []
    assert not (machine.root / REL).exists()


@pytest.mark.asyncio
async def test_a_delete_is_no_change_of_the_sessions_whose_baseline_holds_the_file(machine):
    machine.put(REL, OLD)
    baseline = machine.session("s-1")
    await _push(machine, _delete())
    assert REL not in baseline and file_sync.detect_changes(machine.root, baseline) == []


# -- a scan ------------------------------------------------------------------------------------------


def test_an_emptied_folder_is_its_files_deleted(machine):
    """The folder of a disk that is not mounted is there and empty."""
    for n in range(8):
        machine.put(f"workspace/media/f{n}.jpg", OLD)
    machine.put(REL, OLD)
    baseline = machine.session("s-1")
    for n in range(8):
        (machine.root / f"workspace/media/f{n}.jpg").unlink()
    changes = file_sync.detect_changes(machine.root, baseline)
    assert sorted(c["path"] for c in changes if c["action"] == "delete") == [
        f"workspace/media/f{n}.jpg" for n in range(8)]


def test_an_agent_folder_that_is_there_and_empty_is_all_its_files_deleted(machine):
    """The whole folder the same. Gone altogether it is no delete."""
    machine.put(REL, OLD)
    machine.put("knowledge/guide.md", OLD)
    baseline = machine.session("s-1")
    for path in sorted(machine.root.rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    changes = file_sync.detect_changes(machine.root, dict(baseline))
    assert {c["path"] for c in changes} == {REL, "knowledge/guide.md"}
    machine.root.rmdir()
    assert file_sync.detect_changes(machine.root, baseline) == []


def test_changes_a_scan_found_and_nobody_sent_are_found_again(machine):
    """The scan moves no entry: a change is claimed as it is sent."""
    machine.put(REL, OLD)
    baseline = machine.session("s-1")
    machine.put(REL, EDIT, age=0)
    assert [c.path for c in file_sync.scan_changes(machine.root, baseline)] == [REL]
    [change] = file_sync.scan_changes(machine.root, baseline)
    assert baseline[REL] == _sha(OLD) and change.claim() and baseline[REL] == _sha(EDIT)
    assert file_sync.scan_changes(machine.root, baseline) == []


def _terminal(machine) -> BasePtySession:
    sess = BasePtySession("sess-1", machine.root, config={}, sat_config=SimpleNamespace(), ws=machine.ws)
    sess._file_snapshot = file_sync.snapshot_agent_dir(machine.root)
    return sess


def _slow_scan(monkeypatch):
    """The walk of a scan stops once it has listed the tree: ``(reached, go_on)``."""
    reached, go_on = threading.Event(), threading.Event()
    real = file_sync.snapshot_agent_dir

    def slow(agent_dir):
        out = real(agent_dir)
        reached.set()
        go_on.wait(10)
        return out

    monkeypatch.setattr(file_sync, "snapshot_agent_dir", slow)
    return reached, go_on


def _held_scan(monkeypatch):
    """A scan's thread stops once it found its changes: ``(reached, go_on,
    left)``, ``left`` set as the thread returns."""
    reached, go_on, left = threading.Event(), threading.Event(), threading.Event()
    real = file_sync.scan_changes

    def held(agent_dir, snapshot):
        out = real(agent_dir, snapshot)
        reached.set()
        go_on.wait(10)
        left.set()
        return out

    monkeypatch.setattr(file_sync, "scan_changes", held)
    return reached, go_on, left


@pytest.mark.asyncio
async def test_a_cancelled_scan_moves_nothing(machine, monkeypatch):
    """The scan's thread runs on once its caller is cancelled, and claims
    nothing: the next scan reports what it found."""
    sess = _terminal(machine)
    before = dict(sess._file_snapshot)
    machine.put(REL, EDIT, age=0)
    reached, go_on, left = _held_scan(monkeypatch)
    scan = asyncio.ensure_future(sess._scan_and_forward_files())
    assert await asyncio.to_thread(reached.wait, 10)
    scan.cancel()
    await asyncio.gather(scan, return_exceptions=True)
    go_on.set()
    assert await asyncio.to_thread(left.wait, 10)
    assert sess._file_snapshot == before and not machine.ws.sent
    await sess._scan_and_forward_files()
    assert [(m["type"], m["path"]) for m in machine.ws.sent] == [("file_changed", REL)]


@pytest.mark.parametrize("first", ["the push", "the claim"])
@pytest.mark.asyncio
async def test_a_push_between_a_claim_and_its_send_cannot_be(machine, monkeypatch, first):
    """A scan's report of a path and a push of it: the claim and the report
    are one loop step, so either the push began first and the scan says
    nothing of the path, or the report is queued before the push's ack.
    Never a report of the older copy after the push's ack."""
    machine.put(REL, OLD)
    sess = _terminal(machine)
    machine.manager.pty_sessions["sess-1"] = sess
    machine.put(REL, EDIT, age=0)
    reached, go_on, _left = _held_scan(monkeypatch)
    if first == "the claim":
        go_on.set()
    scan = asyncio.ensure_future(sess._scan_and_forward_files())
    assert await asyncio.to_thread(reached.wait, 10)
    if first == "the claim":
        await scan
    assert await _push(machine, _write(expect={"hashes": [_sha(EDIT)]})) == ["ok"]
    go_on.set()
    await scan
    await _idle(machine)
    sent = [m["type"] for m in machine.ws.sent]
    assert sent == (["ack"] if first == "the push" else ["file_changed", "ack"])
    assert sess._file_snapshot[REL] == _sha(NEW) and (machine.root / REL).read_bytes() == NEW


@pytest.mark.asyncio
async def test_a_report_is_queued_in_the_loop_step_of_its_claim(machine, monkeypatch):
    """Nothing runs on the loop between a change's claim and the queueing
    of its frame, so no push's ack can come between them: a callback the
    claim schedules has not run when the link takes the frame."""
    machine.put(REL, EDIT, age=0)
    machine.put("workspace/other.md", EDIT, age=0)
    sess = _terminal(machine)
    machine.put(REL, NEW, age=0)
    machine.put("workspace/other.md", NEW, age=0)
    stepped: list[str] = []
    real = file_sync.Change.claim

    def claim(change):
        asyncio.get_running_loop().call_soon(stepped.append, change.path)
        return real(change)

    monkeypatch.setattr(file_sync.Change, "claim", claim)

    class _Link(_WS):
        async def enqueue_send(self, msg):
            assert msg["path"] not in stepped, "the loop ran between the claim and the send"
            await super().enqueue_send(msg)

    sess._ws = link = _Link()
    await sess._scan_and_forward_files()
    assert sorted(m["path"] for m in link.sent) == ["workspace/notes.md", "workspace/other.md"]


@pytest.mark.asyncio
async def test_a_close_scans_after_the_running_scan_ended(machine, monkeypatch):
    """The tail's scan is cut by the close while its thread runs: the close
    waits for that thread to end, and its own scan reports what the cut one
    found (which claimed nothing)."""
    sess = _terminal(machine)
    monkeypatch.setattr("satellite.sessions.session_files.wipe", lambda _sid: None)
    machine.put(REL, EDIT, age=0)
    reached, release, ended = threading.Event(), threading.Event(), threading.Event()
    after_the_first: list[bool] = []
    real = file_sync.scan_changes

    def scan(agent_dir, snapshot):
        if reached.is_set():          # the close's own scan
            after_the_first.append(ended.is_set())
            release.set()
            return real(agent_dir, snapshot)
        out = real(agent_dir, snapshot)
        reached.set()
        assert release.wait(10)
        ended.set()
        return out

    monkeypatch.setattr(file_sync, "scan_changes", scan)
    real_wait = sess._running_scan_ended

    async def waits():
        release.set()
        return await real_wait()

    monkeypatch.setattr(sess, "_running_scan_ended", waits)
    sess._tail_task = asyncio.ensure_future(sess._scan_and_forward_files())
    assert await asyncio.to_thread(reached.wait, 10)
    await sess.close()
    assert after_the_first == [True]
    assert [m["path"] for m in machine.ws.sent if m["type"] == "file_changed"] == [REL]


@pytest.mark.parametrize("hangs", ["the cut scan", "its own scan"])
@pytest.mark.asyncio
async def test_a_close_waits_a_bounded_time_for_a_scan_that_hangs(machine, monkeypatch, hangs):
    """A share that hangs holds a scan's thread: the close waits for it no
    longer than its bound, starts no scan beside one that hangs, reports
    nothing and ends the terminal."""
    from satellite.terminal import pty_session_base
    sess = _terminal(machine)
    monkeypatch.setattr("satellite.sessions.session_files.wipe", lambda _sid: None)
    monkeypatch.setattr(pty_session_base, "_CLOSE_SCAN_S", 0.2)
    machine.put(REL, EDIT, age=0)
    reached, go_on, _left = _held_scan(monkeypatch)
    held, scans = file_sync.scan_changes, []
    monkeypatch.setattr(file_sync, "scan_changes", lambda *a: scans.append(1) or held(*a))
    closed = []
    monkeypatch.setattr(sess, "_on_close", lambda: closed.append(True))
    try:
        if hangs == "the cut scan":
            sess._tail_task = asyncio.ensure_future(sess._scan_and_forward_files())
            assert await asyncio.to_thread(reached.wait, 10)
        await asyncio.wait_for(sess.close(), 5)
        assert closed == [True] and not machine.ws.sent and len(scans) == 1
    finally:
        go_on.set()


@pytest.mark.asyncio
async def test_a_scan_cut_between_two_of_its_reports_leaves_the_rest_to_the_next(machine):
    """What was found and not yet queued was never claimed."""
    sess = _terminal(machine)
    machine.put("workspace/a.md", EDIT, age=0)
    machine.put("workspace/b.md", EDIT, age=0)
    first, hold = asyncio.Event(), asyncio.Event()

    class _Slow(_WS):
        async def enqueue_send(self, msg):
            await super().enqueue_send(msg)
            first.set()
            await hold.wait()

    sess._ws = ws = _Slow()
    scan = asyncio.ensure_future(sess._scan_and_forward_files())
    await first.wait()
    scan.cancel()
    await asyncio.gather(scan, return_exceptions=True)
    assert len(ws.sent) == 1
    left = [c["path"] for c in file_sync.detect_changes(machine.root, sess._file_snapshot)]
    assert left == sorted({"workspace/a.md", "workspace/b.md"} - {ws.sent[0]["path"]})


@pytest.mark.asyncio
async def test_a_write_pushed_while_a_scan_looks_is_left_to_the_push(machine, monkeypatch):
    machine.put(REL, OLD)
    sess = _terminal(machine)
    machine.manager.pty_sessions["sess-1"] = sess
    reached, go_on = _slow_scan(monkeypatch)
    (machine.root / REL).unlink()
    scan = asyncio.ensure_future(sess._scan_and_forward_files())
    await asyncio.to_thread(reached.wait, 10)
    assert await _push(machine, _write()) == ["ok"]
    go_on.set()
    await scan
    assert not [m for m in machine.ws.sent if m["type"] == "file_changed"]
    assert (machine.root / REL).read_bytes() == NEW


# -- a push onto a path outside the agent's folder ------------------------------------------------------


@pytest.fixture
def desktop(machine, tmp_path, monkeypatch):
    from satellite.host import satellite_policy
    monkeypatch.setitem(satellite_policy._state, "allow_full_fs", True)
    folder = tmp_path / "Desktop"
    folder.mkdir()
    return folder


def _host(path, data=NEW, **fields) -> dict:
    return {**_write(data, rel=str(path)), "path_kind": "satellite_host", **fields}


@pytest.mark.asyncio
async def test_a_host_write_over_an_edit_is_refused(machine, desktop):
    """A host save expects the bytes it pulled: an edit made since stays, nothing
    is written beside it, and the refusal names the copy there."""
    path = desktop / "report.md"
    path.write_bytes(EDIT)
    assert await _push(machine, _host(path, expect={"hashes": [_sha(OLD)], "size": 1, "mtime_ns": 1})) == [
        "stale"]
    assert machine.ws.ack()["hash"] == _sha(EDIT) and path.read_bytes() == EDIT
    assert await _push(machine, _host(path, expect={"size": 1, "mtime_ns": 1})) == ["stale"]
    assert path.read_bytes() == EDIT and sorted(p.name for p in desktop.iterdir()) == ["report.md"]


@pytest.mark.asyncio
async def test_a_host_write_lands_and_answers_its_stat(machine, desktop):
    path = desktop / "report.md"
    path.write_bytes(OLD)
    assert await _push(machine, _host(path, expect={"hashes": [_sha(OLD)]})) == ["ok"]
    assert path.read_bytes() == NEW and machine.ws.ack()["size"] == len(NEW)
    assert machine.ws.ack()["mtime_ns"] == os.lstat(path).st_mtime_ns


@pytest.mark.asyncio
async def test_a_host_write_leaves_a_persons_file_of_the_old_staging_name(machine, desktop):
    own = desktop / "film.mkv.partial"
    own.write_bytes(b"a download of my own")
    assert await _push(machine, _host(desktop / "film.mkv")) == ["ok"]
    assert own.read_bytes() == b"a download of my own"


@pytest.mark.asyncio
async def test_a_host_write_replaces_a_link_at_the_name_and_leaves_its_target(machine, desktop):
    target = desktop / "target.md"
    target.write_bytes(OLD)
    (desktop / "link.md").symlink_to(target)
    assert await _push(machine, _host(desktop / "link.md")) == ["ok"]
    assert target.read_bytes() == OLD and not (desktop / "link.md").is_symlink()


# -- the rest of the write path: what section 18 of the plan changed, and what H2c will --------


@pytest.mark.asyncio
async def test_a_whole_write_stages_hidden_beside_the_name_and_leaves_a_persons_partial(machine, monkeypatch):
    """A whole write stages at ``.<name>.<transfer>.partial`` (a fresh word when
    the platform sends none), so a person's own ``notes.md.partial`` stays."""
    staged: list[str] = []
    real = safe_fs._temp_name

    def temp_name(name, word=None):
        staged.append(real(name, word))
        return staged[-1]

    monkeypatch.setattr(safe_fs, "_temp_name", temp_name)
    own = machine.put("workspace/notes.md.partial", b"a file of my own")
    machine.put(REL, OLD)
    assert await _push(machine, _write(transfer="0123456789ab"), _write(b"again")) == ["ok", "ok"]
    assert staged[0] == ".notes.md.0123456789ab.partial"
    assert staged[1].startswith(".notes.md.") and len(staged[1]) == len(".notes.md.") + 12 + len(".partial")
    assert own.read_bytes() == b"a file of my own" and (machine.root / REL).read_bytes() == b"again"


@pytest.mark.asyncio
async def test_a_push_whose_first_chunk_was_lost_never_reaches_a_cut_ones_staging_file(machine):
    """A staging file per transfer: a chunk of a transfer the worker does not
    know is refused, and the cut one's staging file is not touched (the next
    push's first chunk or its hour removes it)."""
    path = machine.put(REL, OLD)
    await _push(machine, _chunks(NEW[:24], transfer="0" * 12)[0])
    (staged,) = [p for p in path.parent.iterdir() if p.name != "notes.md"]
    assert staged.name == f".notes.md.{'0' * 12}.partial" and staged.read_bytes() == NEW[:8]
    later = _chunks(b"2" * 24, transfer="1" * 12)
    assert await _push(machine, later[1], later[2]) == ["error", "error"]
    assert "no transfer in progress" in machine.ws.ack()["error"]
    assert path.read_bytes() == OLD and staged.read_bytes() == NEW[:8]


@pytest.mark.asyncio
async def test_a_last_chunk_that_is_not_its_hash_leaves_nothing_staged(machine):
    path = machine.put(REL, OLD)
    frames = _chunks(b"3" * 24)
    frames[-1]["hash"] = _sha(b"other bytes")
    assert await _push(machine, *frames) == ["ok", "ok", "error"]
    assert path.read_bytes() == OLD and sorted(p.name for p in path.parent.iterdir()) == ["notes.md"]


@pytest.mark.asyncio
async def test_a_push_whose_frame_task_is_cancelled_still_lands_and_answers(machine, monkeypatch):
    """The disk work and its ack are the writer's: the frame's task cancelled
    while the thread commits changes neither. The new file is whole and the ack
    is queued with the baseline's end."""
    path = machine.put(REL, OLD)
    committed, go_on = threading.Event(), threading.Event()
    real = file_sync.prime_hash_cache

    def held(*a, **kw):
        committed.set()
        assert go_on.wait(30)
        return real(*a, **kw)

    monkeypatch.setattr(file_sync, "prime_hash_cache", held)
    task = asyncio.ensure_future(machine.manager.file_push(_write(), machine.ws))
    assert await asyncio.to_thread(committed.wait, 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    go_on.set()
    await _idle(machine)
    assert path.read_bytes() == NEW and machine.ws.ack()["status"] == "ok"
    assert machine.ws.ack()["size"] == len(NEW)


async def _idle(machine) -> None:
    """The writer has ended every frame it was handed."""
    writer = machine.manager._writer().writer
    for _ in range(4000):
        if not writer.workers:
            return
        await asyncio.sleep(0.005)
    raise AssertionError("the writer never ended its frames")


@pytest.mark.asyncio
async def test_a_delete_removes_the_folders_it_empties_but_the_scopes(machine):
    """H2b keeps the pruning, under the root's shape lock (18.4 step 3)."""
    machine.put("workspace/a/b/c.md", OLD)
    assert await _push(machine, _delete("workspace/a/b/c.md")) == ["ok"]
    assert not (machine.root / "workspace/a").exists() and (machine.root / "workspace").is_dir()


@pytest.mark.asyncio
async def test_a_delete_under_an_engine_home_is_refused(machine):
    """A write and a delete under an engine home alike answer ``rejected``
    ``engine_home``: the CLI's own file stays."""
    rel = "users/alice/.claude/history.jsonl"
    path = machine.put(rel, OLD)
    assert await _push(machine, _write(rel=rel)) == ["rejected"]
    assert machine.ws.ack()["reason"] == "engine_home" and path.read_bytes() == OLD
    assert await _push(machine, _delete(rel=rel)) == ["rejected"]
    assert machine.ws.ack()["reason"] == "engine_home" and path.read_bytes() == OLD


@pytest.mark.asyncio
async def test_a_delete_out_of_the_agent_folder_is_refused(machine, tmp_path):
    """The path rules run for a delete as for a write: a ``..`` part, and a link
    at the name that points out of the agent's folder, answer ``rejected``
    ``path``, and nothing is removed."""
    other = machine.put("x.md", OLD)
    assert await _push(machine, _delete("workspace/../x.md")) == ["rejected"]
    assert machine.ws.ack()["reason"] == "path" and other.read_bytes() == OLD
    outside = tmp_path / "outside.md"
    outside.write_bytes(OLD)
    (machine.root / REL).symlink_to(outside)
    assert await _push(machine, _delete()) == ["rejected"] and machine.ws.ack()["reason"] == "path"
    assert (machine.root / REL).is_symlink() and outside.read_bytes() == OLD


@pytest.mark.parametrize("rel", ["workspace/10:30 call.md", "workspace/why?.md", "workspace/CON.txt",
                                 "workspace/report.", "folder /x.md"])
@pytest.mark.asyncio
async def test_a_name_windows_cannot_hold_is_rejected(machine, monkeypatch, rel):
    """On Windows, ``layout``'s rule before any byte: ``rejected`` ``name``."""
    from satellite import config
    monkeypatch.setattr(config, "HOST", config.of(config.WINDOWS))
    assert await _push(machine, _write(rel=rel)) == ["rejected"]
    assert machine.ws.ack()["reason"] == "name" and "size" not in machine.ws.ack()
    monkeypatch.undo()
    assert not (machine.root / rel).exists()


@pytest.mark.asyncio
async def test_a_drive_rooted_path_is_refused_on_every_host(machine):
    """``C:/x.md`` names a drive: ``rejected`` ``path``, nothing written."""
    assert await _push(machine, _write(rel="C:/x.md")) == ["rejected"]
    assert machine.ws.ack()["reason"] == "path" and not (machine.root / "C:").exists()


def test_a_folder_emptied_on_this_machine_is_its_files_absent_from_the_manifest(machine):
    """A folder that is there and empty, a disk not mounted among them: the manifest
    lists none of its files and no skipped entry, so a merge reads them as deleted.
    The walk never compares a folder's device with its parent's (fs's walk), so a
    mount point answers the same. H2c: a folder of the unmounted set is one
    ``skipped: "unmounted"`` entry (18.3, W13)."""
    for n in range(3):
        machine.put(f"workspace/disk/f{n}.md", OLD)
    machine.put("workspace/other.md", OLD)
    for n in range(3):
        (machine.root / f"workspace/disk/f{n}.md").unlink()
    listed = file_sync.compute_manifest(machine.root, report_skipped=True)
    assert [e["path"] for e in listed] == ["workspace/other.md"]
    assert all("skipped" not in e for e in listed)


@pytest.mark.asyncio
async def test_a_host_chunked_writes_middle_chunk_of_no_transfer_is_refused(machine, desktop):
    """A host path takes the one writer's staging and its checks: a chunk past the
    first of a transfer the worker does not know stages nothing."""
    path = desktop / "film.mkv"
    path.write_bytes(OLD)
    frames = [{**f, "path": str(path), "path_kind": "satellite_host"} for f in _chunks(b"4" * 24)]
    assert await _push(machine, frames[1], frames[2]) == ["error", "error"]
    assert path.read_bytes() == OLD and sorted(p.name for p in desktop.iterdir()) == ["film.mkv"]



# -- the writer's frames: a scan beside its end, refusals, cancels, the link's end ------------


@pytest.mark.asyncio
async def test_a_scan_between_the_rename_and_the_ack_leaves_the_path(machine, monkeypatch):
    """The push has renamed its file and not yet ended: a scan meets the path
    marked and leaves it. The baseline's move and the ack are one loop step, so
    a report the loop queues after the move goes after the ack, and the next
    scan reports the edit made meanwhile."""
    machine.put(REL, OLD)
    baseline = machine.session("s-1")
    committed, go_on = threading.Event(), threading.Event()
    real_prime, real_end = file_sync.prime_hash_cache, file_sync.push_end

    def held(*a, **kw):
        committed.set()
        assert go_on.wait(30)
        return real_prime(*a, **kw)

    def end(*a, **kw):
        real_end(*a, **kw)
        asyncio.get_running_loop().call_soon(machine.ws.sent.append, {"type": "file_changed", "path": REL})

    monkeypatch.setattr(file_sync, "prime_hash_cache", held)
    monkeypatch.setattr(file_sync, "push_end", end)
    task = asyncio.ensure_future(machine.manager.file_push(_write(expect={"hashes": [_sha(OLD)]}), machine.ws))
    assert await asyncio.to_thread(committed.wait, 30)
    (machine.root / REL).write_bytes(EDIT)
    assert await asyncio.to_thread(file_sync.detect_changes, machine.root, baseline) == []
    assert baseline[REL] == file_sync._PUSHING
    go_on.set()
    await task
    await _idle(machine)
    assert [m["type"] for m in machine.ws.sent] == ["ack", "file_changed"]
    changes = file_sync.detect_changes(machine.root, baseline)
    assert [(c["path"], c["hash"]) for c in changes] == [(REL, _sha(EDIT))]


@pytest.mark.parametrize("word", ["../x", "a/b", "0123456789abc", "0123456789AB", "", 12])
@pytest.mark.asyncio
async def test_a_transfer_word_that_is_not_twelve_hex_is_rejected(machine, word):
    path = machine.put(REL, OLD)
    assert await _push(machine, _write(transfer=word), *_chunks(NEW, transfer=word)[:1]) == [
        "rejected", "rejected"]
    assert {a["reason"] for a in machine.ws.sent} == {"transfer"}
    assert path.read_bytes() == OLD and sorted(p.name for p in path.parent.iterdir()) == ["notes.md"]


@pytest.mark.asyncio
async def test_a_host_path_under_the_agents_root_is_refused(machine, desktop):
    """The platform resolves an in-tree path as the agent tree and sends no slug
    with a host path: one under the agents root is refused whole."""
    path = machine.put(REL, OLD)
    frame = {**_host(path), "agent_slug": ""}
    assert await _push(machine, frame, {**frame, "action": "delete"}) == ["rejected", "rejected"]
    assert {a["reason"] for a in machine.ws.sent} == {"path"} and path.read_bytes() == OLD


def _hold_the_commits_look(monkeypatch, name="notes.md"):
    """A step held in its thread at the look right before its commit, its
    staging file written: ``(reached, go_on)``."""
    reached, go_on = threading.Event(), threading.Event()
    real = safe_fs._name_stat_posix

    def staged(pfd) -> bool:
        lfd = safe_fs._listing_fd(pfd)
        try:
            return any(e.startswith(f".{name}.") and e.endswith(".partial") for e in os.listdir(lfd))
        finally:
            os.close(lfd)

    def look(pfd, n):
        if n == name and not reached.is_set() and staged(pfd):
            reached.set()
            assert go_on.wait(30)
        return real(pfd, n)

    monkeypatch.setattr(safe_fs, "_name_stat_posix", look)
    return reached, go_on


@pytest.mark.asyncio
async def test_the_links_end_drops_its_frames_and_voids_the_one_in_work(machine, monkeypatch):
    """Nothing that came on a link that ended changes the disk: the frame in work
    neither renames nor leaves its staging file, the ones behind it are dropped,
    and none of them is answered."""
    path = machine.put(REL, OLD)
    reached, go_on = _hold_the_commits_look(monkeypatch)
    tasks = [asyncio.ensure_future(machine.manager.file_push(f, machine.ws))
             for f in (_write(transfer="0" * 12), _write(b"two", transfer="1" * 12), _delete())]
    assert await asyncio.to_thread(reached.wait, 30)
    assert machine.manager.drop_pushes() == 3
    go_on.set()
    await asyncio.gather(*tasks)
    assert path.read_bytes() == OLD and sorted(p.name for p in path.parent.iterdir()) == ["notes.md"]
    assert machine.ws.sent == []


@pytest.mark.asyncio
async def test_a_cancel_drops_a_push_before_its_commit(machine, monkeypatch):
    """The platform gave up on the push with the link up: its last chunk, held
    before its commit, writes nothing; its staging file goes; the cancel is
    answered ``dropped``."""
    path = machine.put(REL, OLD)
    frames = _chunks(NEW, transfer="0" * 12)
    assert await _push(machine, *frames[:-1]) == ["ok", "ok"]
    reached, go_on = _hold_the_commits_look(monkeypatch)
    last = asyncio.ensure_future(machine.manager.file_push(frames[-1], machine.ws))
    assert await asyncio.to_thread(reached.wait, 30)
    start = len(machine.ws.sent)
    machine.manager.file_push_cancel({"type": "file_push_cancel", "transfer": "0" * 12,
                                      "command_id": frames[-1]["command_id"]}, machine.ws)
    go_on.set()
    await last
    await _idle(machine)
    await _until_sent(machine, start + 1)
    assert machine.ws.sent[start:] == [{"type": "ack", "command_id": frames[-1]["command_id"],
                                        "transfer": "0" * 12, "status": "dropped", "error": ""}]
    assert path.read_bytes() == OLD and sorted(p.name for p in path.parent.iterdir()) == ["notes.md"]


async def _until_sent(machine, n: int) -> None:
    for _ in range(4000):
        if len(machine.ws.sent) >= n:
            return
        await asyncio.sleep(0.005)
    raise AssertionError("never answered")


class _Batch:
    """Frames the link's socket holds already: the loop reads them one after
    the other with no wait between them."""

    def __init__(self, frames: list[dict]) -> None:
        self._frames = [json.dumps(f) for f in frames]

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)


async def _read_by_the_link(machine, frames: list[dict]) -> None:
    """``frames`` read in one batch by the program's own link, over the test's
    session manager, and every task they started ended."""
    from satellite import background
    from satellite.transport.ws_client import SatelliteWSClient
    link = SatelliteWSClient(machine.manager.config, machine.manager)
    link.enqueue_send = machine.ws.enqueue_send
    link._ws = _Batch(frames)
    await link._message_loop()
    for _ in range(4000):
        started = [t for t in background._tasks if not t.done()]
        if not started:
            return
        await asyncio.wait(started, timeout=0.05)
    raise AssertionError("the frames' tasks never ended")


@pytest.mark.parametrize("shape", ["a whole write", "a chunked write"])
@pytest.mark.asyncio
async def test_a_cancel_read_in_one_batch_with_its_push_drops_it(machine, shape):
    """The platform gave a push up while its frames were still on their way,
    and its cancel follows them on the link: the loop reads them all in one
    batch. The push is queued before the cancel is read, so nothing is written
    and the only answer is ``dropped``."""
    path = machine.put(REL, OLD)
    expect = {"hashes": [_sha(OLD)]}
    frames = ([_write(expect=expect, transfer="0" * 12)] if shape == "a whole write"
              else _chunks(NEW, expect=expect, transfer="0" * 12))
    named = frames[-1]["command_id"]
    await _read_by_the_link(machine, [
        *frames, {"type": "file_push_cancel", "transfer": "0" * 12, "command_id": named}])
    assert machine.ws.sent == [{"type": "ack", "command_id": named, "transfer": "0" * 12,
                                "status": "dropped", "error": ""}]
    assert path.read_bytes() == OLD and sorted(p.name for p in path.parent.iterdir()) == ["notes.md"]


@pytest.mark.parametrize("how", ["appended to", "linked"])
@pytest.mark.asyncio
async def test_a_staging_file_changed_between_two_chunks_is_refused(machine, how):
    """The writer appends only to the file it staged: one grown or given a
    second name since its last chunk is refused, the staging name goes, and
    the file stays as it was."""
    from satellite.transport import pushed_files
    path = machine.put(REL, OLD)
    frames = _chunks(NEW, transfer="0" * 12)
    assert await _push(machine, frames[0]) == ["ok"]
    staged = machine.root / pushed_files.staging_rel(REL, "0" * 12)
    if how == "appended to":
        with open(staged, "ab") as fh:  # noqa: ASYNC230  # a test's own temporary file
            fh.write(b"x")
    else:
        os.link(staged, path.parent / "another name")
    assert await _push(machine, frames[1]) == ["error"]
    assert "is not what this push wrote" in machine.ws.ack()["error"]
    assert path.read_bytes() == OLD and not staged.exists()
    assert sorted(p.name for p in path.parent.iterdir()) == (
        ["notes.md"] if how == "appended to" else ["another name", "notes.md"])


@pytest.mark.asyncio
async def test_a_cancel_between_two_chunks_removes_its_staging_file(machine):
    """The platform gave the push up between two of its chunks: its staging
    file goes, and a later chunk of it finds no transfer."""
    path = machine.put(REL, OLD)
    frames = _chunks(NEW, transfer="0" * 12)
    assert await _push(machine, frames[0]) == ["ok"]
    machine.manager.file_push_cancel({"type": "file_push_cancel", "transfer": "0" * 12,
                                      "command_id": frames[-1]["command_id"]}, machine.ws)
    await _idle(machine)
    await _until_sent(machine, 2)
    assert machine.ws.ack()["status"] == "dropped"
    assert sorted(p.name for p in path.parent.iterdir()) == ["notes.md"]
    assert await _push(machine, *frames[1:]) == ["error", "error"]
    assert "no transfer in progress" in machine.ws.sent[-2]["error"] and path.read_bytes() == OLD


@pytest.mark.asyncio
async def test_a_cancel_after_the_commit_answers_the_pushs_own_ok(machine):
    path = machine.put(REL, OLD)
    frames = _chunks(NEW, transfer="0" * 12)
    assert await _push(machine, *frames) == ["ok"] * 3
    own = machine.ws.ack()
    machine.manager.file_push_cancel({"type": "file_push_cancel", "transfer": "0" * 12,
                                      "command_id": frames[-1]["command_id"]}, machine.ws)
    await _until_sent(machine, 4)
    assert machine.ws.ack() == {**own, "transfer": "0" * 12} and path.read_bytes() == NEW


@pytest.mark.asyncio
async def test_a_delete_the_platform_gave_up_on_never_runs(machine, monkeypatch):
    """Held while it hashes the copy, the delete is cancelled by its command id:
    the file stays and the cancel is answered ``dropped``."""
    path = machine.put(REL, OLD)
    reached, go_on = threading.Event(), threading.Event()
    real = file_sync.hash_for_gate

    def held(*a, **kw):
        reached.set()
        assert go_on.wait(30)
        return real(*a, **kw)

    monkeypatch.setattr(file_sync, "hash_for_gate", held)
    task = asyncio.ensure_future(machine.manager.file_push(_delete(expect={"hashes": [_sha(OLD)]}), machine.ws))
    assert await asyncio.to_thread(reached.wait, 30)
    machine.manager.file_push_cancel({"type": "file_push_cancel", "command_id": "c"}, machine.ws)
    go_on.set()
    await task
    await _until_sent(machine, 1)
    assert machine.ws.sent == [{"type": "ack", "command_id": "c", "status": "dropped", "error": ""}]
    assert path.read_bytes() == OLD


@pytest.mark.asyncio
async def test_a_disk_error_answers_its_words_and_puts_the_baseline_back(machine, monkeypatch):
    path = machine.put(REL, OLD)
    baseline = machine.session("s-1")
    before = dict(baseline)
    real = os.fsync

    def full(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    assert await _push(machine, _write(expect={"hashes": [_sha(OLD)]})) == ["error"]
    monkeypatch.setattr(os, "fsync", real)
    assert machine.ws.ack()["error"] == "OSError: [Errno 28] No space left on device"
    assert baseline == before and path.read_bytes() == OLD
    assert sorted(p.name for p in path.parent.iterdir()) == ["notes.md"]


@pytest.mark.parametrize("slug", ["../outside", "a/b", "", ".", 7])
@pytest.mark.asyncio
async def test_a_manifest_of_a_refused_slug_is_an_error(machine, tmp_path, slug):
    """Never ``files: []``, which reads as every file deleted, and never a walk
    of a folder out of the agents folder."""
    (tmp_path / "outside" / "workspace").mkdir(parents=True)
    (tmp_path / "outside" / "workspace" / "secret.md").write_bytes(b"not an agent's")
    await machine.manager.request_manifest({"agent_slug": slug, "command_id": "m", "page_size": 300},
                                           machine.ws)
    assert machine.ws.sent == [{"type": "ack", "command_id": "m", "status": "error",
                                "error": "path not authorized: unsafe agent_slug"}]
