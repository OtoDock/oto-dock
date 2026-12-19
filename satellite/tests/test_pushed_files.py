"""The paired program's one writer (``satellite/transport/pushed_files.py``):
its queues, its threads, and what every exit of a step leaves.

A step that is held is held on an event the test controls. ``ManualPool``
stands for the writer's executor where the order of the threads' calls is
the question: a call runs when the test says.
"""

import asyncio
import concurrent.futures
import hashlib
import os
import threading
import time

import pytest

from satellite import config
from satellite._vendored import file_hash
from satellite.host import safe_fs
from satellite.transport import file_sync, pushed_files as pf

ROOT = "/agents/a"
REL = "workspace/notes.md"
OLD, NEW = "sha256:" + "0" * 64, "sha256:" + "1" * 64


class ManualPool(concurrent.futures.Executor):
    """An executor whose calls wait for the test: ``run(i)`` makes call ``i``
    in the test's thread."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.submitted = asyncio.Event()

    def submit(self, fn, /, *args, **kwargs):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self.calls.append((fn, args, fut))
        self.submitted.set()
        return fut

    def run(self, i: int) -> None:
        fn, args, fut = self.calls[i]
        try:
            fut.set_result(fn(*args))
        except BaseException as exc:  # noqa: BLE001  # the call's raise is its future's
            fut.set_exception(exc)


async def _turns(n: int = 5) -> None:
    """Every callback already scheduled on the loop runs."""
    for _ in range(n):
        await asyncio.sleep(0)


def _ok(job: pf.Job) -> pf.Outcome:
    return pf.Outcome("ok", changed=True, after=NEW, wrote=True)


def _job(rel=REL, step=_ok, *, root=ROOT, **kw) -> pf.Job:
    return pf.Job(pf.key_of(root, rel), step, rel_path=rel, **kw)


@pytest.mark.asyncio
async def test_frames_of_one_path_keep_their_order_while_a_hash_is_held():
    """The first frame's disk step is held (its call not run): the second of
    the same path is not handed to a thread until the first has ended."""
    pool = ManualPool()
    w = pf.Writer(executor=pool)
    first, second = w.submit(_job()), w.submit(_job())
    await pool.submitted.wait()
    await _turns()
    assert len(pool.calls) == 1 and not first.done()
    pool.run(0)
    await first
    await _turns()
    assert len(pool.calls) == 2 and not second.done()
    pool.run(1)
    assert (await second).status == "ok"


@pytest.mark.asyncio
async def test_two_paths_do_not_wait_for_each_other():
    pool = ManualPool()
    w = pf.Writer(executor=pool)
    held = w.submit(_job("workspace/a.md"))
    other = w.submit(_job("workspace/b.md"))
    await pool.submitted.wait()
    await _turns()
    assert len(pool.calls) == 2
    pool.run(1)
    assert (await other).status == "ok" and not held.done()
    pool.run(0)
    await held


@pytest.mark.asyncio
async def test_two_twins_wait_for_each_other():
    """Two names that fold together are one queue on every host."""
    pool = ManualPool()
    w = pf.Writer(executor=pool)
    assert pf.key_of(ROOT, "workspace/Notes.md") == pf.key_of(ROOT, "workspace/notes.md ")
    first, second = w.submit(_job("workspace/Notes.md")), w.submit(_job("workspace/notes.md"))
    await pool.submitted.wait()
    await _turns()
    assert len(pool.calls) == 1
    pool.run(0)
    await first
    await _turns()
    pool.run(1)
    await second


@pytest.mark.asyncio
async def test_a_queue_with_no_frame_ends():
    w = pf.Writer()
    await asyncio.gather(w.submit(_job()), w.submit(_job("workspace/b.md")))
    await _turns()
    assert w.queues == {} and w.workers == {} and w.in_work == {}


@pytest.mark.asyncio
async def test_end_runs_after_a_raise_in_the_worker():
    """The baseline is put back and the frame answers its error."""
    snap = {REL: OLD}
    seen, answered = [], []

    def raises(job):
        seen.append(snap[REL])
        raise OSError(28, "No space left on device")

    async def answer(job, outcome):
        answered.append((outcome.status, outcome.fields.get("error"), dict(snap)))

    w = pf.Writer()
    outcome = await w.submit(_job(step=raises, claims=True, targets=lambda: [snap], answer=answer))
    assert seen == [file_sync._PUSHING]
    assert outcome.status == "error" and snap == {REL: OLD}
    assert answered == [("error", "OSError: [Errno 28] No space left on device", {REL: OLD})]


@pytest.mark.asyncio
async def test_a_step_that_lands_moves_the_baseline_and_answers_in_one_step(monkeypatch):
    """Nothing else runs on the loop between the baseline's move and the ack's
    queueing: a callback the move schedules runs after the ack."""
    snap: dict[str, str] = {}
    answered, between = [], []
    real = file_sync.push_end

    def end(*a, **kw):
        real(*a, **kw)
        asyncio.get_running_loop().call_soon(between.append, "another step")

    async def answer(job, outcome):
        answered.append((dict(snap), list(between)))

    monkeypatch.setattr(file_sync, "push_end", end)
    w = pf.Writer()
    await w.submit(_job(claims=True, targets=lambda: [snap], answer=answer))
    assert snap == {REL: NEW} and answered == [({REL: NEW}, [])]


@pytest.mark.asyncio
async def test_a_hung_thread_is_given_up_and_its_baseline_put_back(monkeypatch):
    """The thread is held on an event, and the writer's bound runs out when the
    test says so: its frame answers an error, the baseline is put back, and the
    path's next frame begins on it and goes. The thread let go later finds its
    frame given up at its commit and writes nothing."""
    snap = {REL: OLD}
    reached, let_go = threading.Event(), threading.Event()
    wrote: list[str] = []
    begun: list[dict] = []
    over = asyncio.Event()
    real_wait, real_begin = asyncio.wait_for, file_sync.push_begin

    async def bound(aw, timeout):
        if timeout == pf.HUNG_S and not over.is_set():
            await over.wait()
            raise asyncio.TimeoutError
        return await real_wait(aw, timeout)

    def begin(targets, rel_path):
        begun.extend(dict(t) for t in targets)
        return real_begin(targets, rel_path)

    def hangs(job):
        reached.set()
        assert let_go.wait(30)
        job.commit_gate()
        wrote.append("the commit")
        return pf.Outcome("ok", changed=True, after=NEW, wrote=True)

    monkeypatch.setattr(asyncio, "wait_for", bound)
    monkeypatch.setattr(file_sync, "push_begin", begin)
    w = pf.Writer()
    first = w.submit(_job(step=hangs, claims=True, targets=lambda: [snap]))
    second = w.submit(_job(claims=True, targets=lambda: [snap]))
    assert await asyncio.to_thread(reached.wait, 30)
    over.set()
    outcome = await first
    assert outcome.status == "error" and "ten minutes" in outcome.fields["error"]
    assert (await second).status == "ok" and snap == {REL: NEW}
    assert begun == [{REL: OLD}, {REL: OLD}]
    let_go.set()
    await _until(lambda: not w._busy.get(0))
    assert wrote == []


async def _until(check, rounds: int = 2000) -> None:
    for _ in range(rounds):
        if check():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("never")


@pytest.mark.asyncio
async def test_one_device_takes_at_most_two_threads():
    pool = ManualPool()
    w = pf.Writer(executor=pool)
    slow = [w.submit(_job(f"workspace/{n}.md", device=7)) for n in range(3)]
    other = w.submit(_job("workspace/x.md", device=8))
    await pool.submitted.wait()
    await _turns()
    assert [c[1][0].device for c in pool.calls] == [7, 7, 8]
    pool.run(2)
    await other
    pool.run(0)
    await slow[0]
    await _turns()
    assert [c[1][0].device for c in pool.calls] == [7, 7, 8, 7]
    pool.run(1)
    pool.run(3)
    await asyncio.gather(*slow)


@pytest.mark.asyncio
async def test_the_writers_threads_leave_the_default_pool_free():
    """Four steps held on two devices fill the writer's threads; a thread of the
    loop's own pool (two threads here) still runs."""
    loop = asyncio.get_running_loop()
    default = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    loop.set_default_executor(default)
    let_go = threading.Event()
    names: list[str] = []
    started = threading.Semaphore(0)

    def held(job):
        names.append(threading.current_thread().name)
        started.release()
        assert let_go.wait(30)
        return pf.Outcome("ok")

    w = pf.Writer()
    jobs = [w.submit(_job(f"workspace/{n}.md", step=held, device=n % 2)) for n in range(4)]
    try:
        for _ in range(4):
            assert await asyncio.to_thread(started.acquire, True, 30)
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 30) == "free"
        assert len(names) == 4 and all(n.startswith("pushed-files") for n in names)
    finally:
        let_go.set()
        await asyncio.gather(*jobs)
        w.close()


@pytest.mark.asyncio
async def test_a_frame_given_up_before_its_turn_is_dropped_unbegun():
    pool = ManualPool()
    w = pf.Writer(executor=pool)
    snap = {REL: OLD}
    answered = []

    async def answer(job, outcome):
        answered.append(outcome.status)

    first = w.submit(_job(claims=True, targets=lambda: [snap], answer=answer))
    second = w.submit(_job(claims=True, targets=lambda: [snap], answer=answer, command_id="c2"))
    await pool.submitted.wait()
    assert [j.command_id for j in w.void(lambda j: j.command_id == "c2", "a cancel")] == ["c2"]
    pool.run(0)
    await first
    assert (await second).status == pf.DROPPED and len(pool.calls) == 1
    assert answered == ["ok"] and snap == {REL: NEW}


@pytest.mark.asyncio
async def test_a_worker_cancelled_at_a_stop_ends_after_its_thread():
    """The program stops while a step's thread runs: the worker waits for the
    thread, the baseline follows what it did, and the frames behind it get no
    answer."""
    snap = {REL: OLD}
    reached, let_go = threading.Event(), threading.Event()
    answered = []

    def held(job):
        reached.set()
        assert let_go.wait(30)
        return pf.Outcome("ok", changed=True, after=NEW, wrote=True)

    async def answer(job, outcome):
        answered.append(outcome.status)

    w = pf.Writer()
    first = w.submit(_job(step=held, claims=True, targets=lambda: [snap], answer=answer))
    behind = w.submit(_job(claims=True, targets=lambda: [snap], answer=answer))
    assert await asyncio.to_thread(reached.wait, 30)
    worker = w.workers[pf.key_of(ROOT, REL)]
    worker.cancel()
    await _turns()
    assert snap == {REL: file_sync._PUSHING}
    let_go.set()
    await asyncio.gather(worker, return_exceptions=True)
    assert (await first).status == "ok" and snap == {REL: NEW} and answered == ["ok"]
    assert behind.cancelled()


# -- the rule: by content, and today's rule without hashes ------------------------------------

B, P, EDIT = b"the base both sides held", b"the platform's new copy", b"an edit made on this machine"
CAP = 1024 * 1024


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.fixture
def copy(tmp_path, monkeypatch):
    """A file on this machine, and the rule asked of it as a push asks it."""
    monkeypatch.setattr(file_sync, "HASHES", file_hash.HashCache())
    path = tmp_path / "notes.md"
    reads = []
    real = file_sync._open_listed

    def counted(*a, **kw):
        reads.append(a[1])
        return real(*a, **kw)

    monkeypatch.setattr(file_sync, "_open_listed", counted)

    def put(data, *, age=600.0):
        path.write_bytes(data)
        os.utime(path, (time.time() - age, time.time() - age))
        return os.lstat(path)

    def ask(expect, own=None, st=None, *, cap=CAP):
        with safe_fs.open_root(tmp_path) as root:
            look = os.lstat(path) if st is None and path.exists() else st
            return pf.expectation_holds(
                look, expect, own,
                hash_of=lambda st: file_sync.hash_for_gate(root, path.name, path, st, cap), cap=cap)

    return type("Copy", (), {"put": staticmethod(put), "ask": staticmethod(ask), "path": path,
                             "reads": reads})


def test_a_copy_that_is_b_takes_the_push(copy):
    copy.put(B)
    got = copy.ask({"hashes": [_sha(B)]}, _sha(P))
    assert got.holds and got.hash == _sha(B)


def test_a_copy_that_is_the_push_itself_is_ok(copy):
    """The platform's earlier push landed and its ack was lost: the copy is P."""
    copy.put(P, age=0)
    got = copy.ask({"hashes": [_sha(B)]}, _sha(P))
    assert got.holds and got.hash == _sha(P)


def test_a_third_copy_is_refused_with_its_hash(copy):
    copy.put(EDIT)
    got = copy.ask({"hashes": [_sha(B)], "size": len(B), "mtime_ns": 1}, _sha(P))
    assert (got.holds, got.hash, got.reason) == (False, _sha(EDIT), "changed")


def test_nothing_known_refuses_any_copy_there(copy, tmp_path):
    copy.put(B)
    assert not copy.ask({"hashes": []}, _sha(P)).holds
    assert copy.ask({"hashes": []}, _sha(B)).holds
    assert copy.ask({"hashes": []}, None, st=os.lstat(tmp_path)).holds  # a folder there: no file
    copy.path.unlink()
    assert copy.ask({"hashes": []}, _sha(P), st=None).holds


@pytest.mark.parametrize("expect", ["live", {}, {"size": 1}, "unknown"])
def test_an_older_platforms_live_push_keeps_the_window(copy, expect):
    """No ``hashes``: a copy written in the last five seconds is being written."""
    copy.put(EDIT)
    assert copy.ask(expect, _sha(P)).holds
    copy.put(EDIT, age=0)
    got = copy.ask(expect, _sha(P))
    assert (got.holds, got.hash, got.reason) == (False, None, "live")
    assert copy.reads == []


def test_an_older_platforms_stat_decides_within_its_rounding(copy):
    st = copy.put(EDIT, age=0)
    assert copy.ask({"size": st.st_size, "mtime_ns": st.st_mtime_ns + 900}).holds
    got = copy.ask({"size": st.st_size, "mtime_ns": st.st_mtime_ns + 1_500})
    assert (got.holds, got.reason) == (False, "changed")
    assert copy.ask(None, _sha(P)).holds


def test_the_gate_reads_a_settled_copy_once(copy, monkeypatch):
    """An entry made well after the copy's own last time is trusted: the copy
    is read once. The copy was just written, so its change time is now: the
    hash is taken with the clock three seconds on."""
    copy.put(B)
    real = time.time_ns
    monkeypatch.setattr(time, "time_ns", lambda: real() + 3_000_000_000)
    assert copy.ask({"hashes": [_sha(B)]}).holds
    monkeypatch.setattr(time, "time_ns", real)
    assert copy.ask({"hashes": [_sha(B)]}).holds
    assert copy.reads == ["notes.md"]


def test_a_rewrite_that_puts_the_size_and_time_back_is_refused(copy):
    """The stat the platform knows is the base's; the bytes are another's."""
    st = copy.put(B)
    assert copy.ask({"hashes": [_sha(B)]}).holds
    copy.path.write_bytes(EDIT[:len(B)].ljust(len(B), b"."))
    os.utime(copy.path, ns=(st.st_atime_ns, st.st_mtime_ns))
    again = os.lstat(copy.path)
    assert (again.st_size, again.st_mtime_ns) == (st.st_size, st.st_mtime_ns)
    got = copy.ask({"hashes": [_sha(B)], "size": st.st_size, "mtime_ns": st.st_mtime_ns}, _sha(P))
    assert not got.holds and got.hash != _sha(B)


def test_a_same_size_rewrite_in_the_tick_of_its_hash_is_hashed_again(copy, monkeypatch):
    """A coarse clock (FAT, HFS+, some shares) gives the rewrite the hash's own
    times: the entry was made within the racy window of them, so it is read
    again. The hash is taken at the put's own moment, however slow the box."""
    now = time.time_ns()
    monkeypatch.setattr(time, "time_ns", lambda: now)
    st = copy.put(B, age=0.5)
    assert copy.ask({"hashes": [_sha(B)]}).holds
    copy.path.write_bytes(EDIT[:len(B)].ljust(len(B), b"."))
    got = copy.ask({"hashes": [_sha(B)]}, _sha(P), st=st)
    assert not got.holds and got.hash != _sha(B) and len(copy.reads) == 2


def test_a_same_size_rewrite_in_the_tick_of_a_pushs_own_write_is_hashed_again(copy, monkeypatch):
    """A push primes the cache in its commit's own tick: the gate reads the copy.
    The prime is taken at the put's own moment, however slow the box."""
    now = time.time_ns()
    monkeypatch.setattr(time, "time_ns", lambda: now)
    st = copy.put(EDIT)
    file_sync.prime_hash_cache(copy.path, _sha(P))
    got = copy.ask({"hashes": [_sha(P)]}, None, st=st)
    assert not got.holds and got.hash == _sha(EDIT) and copy.reads == ["notes.md"]


def test_a_copy_past_the_limit_under_a_push_is_refused_unhashed(copy):
    copy.put(B * 4)
    got = copy.ask({"hashes": [_sha(B * 4)]}, _sha(P), cap=len(B) * 4 - 1)
    assert (got.holds, got.hash) == (False, None) and copy.reads == []


def _filetime(unix_ns: int) -> int:
    """A time as Windows keeps it: 100 ns units since 1601."""
    return unix_ns // 100 + 116_444_736_000_000_000


def test_on_windows_the_gate_keys_by_the_change_time_windows_keeps(copy, monkeypatch):
    """``st_ctime`` is the creation time there: the change time is read apart."""
    monkeypatch.setattr(config, "HOST", config.of(config.WINDOWS))
    change = [_filetime(time.time_ns() - 600 * 10**9)]
    monkeypatch.setattr(file_sync, "_w_change_filetime", lambda path: change[0])
    copy.put(B)
    assert copy.ask({"hashes": [_sha(B)]}).holds and copy.ask({"hashes": [_sha(B)]}).holds
    assert len(copy.reads) == 1
    change[0] += 10_000_000
    assert copy.ask({"hashes": [_sha(B)]}).holds and len(copy.reads) == 2
    change[0] = None
    assert copy.ask({"hashes": [_sha(B)]}).holds and copy.ask({"hashes": [_sha(B)]}).holds
    assert len(copy.reads) == 4


def test_on_windows_a_copy_changed_in_the_tick_of_its_hash_is_read_again(copy, monkeypatch):
    """Windows answers the change time as a FILETIME: read as the status's own
    time, a copy whose mtime is old and whose change is of the hash's own tick
    is read again, as on POSIX."""
    monkeypatch.setattr(config, "HOST", config.of(config.WINDOWS))
    now = time.time_ns()
    monkeypatch.setattr(time, "time_ns", lambda: now)
    monkeypatch.setattr(file_sync, "_w_change_filetime", lambda path: _filetime(now))
    copy.put(B)
    assert copy.ask({"hashes": [_sha(B)]}).holds and copy.ask({"hashes": [_sha(B)]}).holds
    assert len(copy.reads) == 2


def test_a_prime_keeps_only_the_file_it_wrote(tmp_path, monkeypatch):
    monkeypatch.setattr(file_sync, "HASHES", file_hash.HashCache())
    path = tmp_path / "f.md"
    path.write_bytes(P)
    wrote = os.lstat(path)
    path.unlink()
    path.write_bytes(EDIT)
    file_sync.prime_hash_cache(path, _sha(P), wrote)
    assert str(path) not in file_sync.HASHES.entries
    file_sync.prime_hash_cache(path, _sha(EDIT), os.lstat(path))
    assert file_sync.HASHES.entries[str(path)][4] == hashlib.sha256(EDIT).digest()


# -- the road of a write: staging per transfer, its two looks ----------------------------------

AGENT = "test-agent"
W1, W2 = "0123456789ab", "ba9876543210"


class Road:
    """The writer over a real agents folder, frames handed in arrival order."""

    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setattr(file_sync, "HASHES", file_hash.HashCache())
        self.agents = tmp_path / "agents"
        self.root = self.agents / AGENT
        (self.root / "workspace").mkdir(parents=True)
        self.snaps: list[dict] = []
        self.pushes = pf.Pushes(self.agents, sessions_of=lambda slug: self.snaps)
        self.acks: list[dict] = []

    async def _answer(self, job, outcome):
        self.acks.append(pf.ack_of(job, outcome))

    def place(self, frame):
        if frame.get("path_kind") == "satellite_host":
            return self.pushes.host_place(frame["path"])
        return self.pushes.agent_place(AGENT, frame["path"])

    async def push(self, *frames) -> list[str]:
        futs = [self.pushes.submit(f, self.place(f), answer=self._answer) for f in frames]
        return [o.status for o in await asyncio.gather(*futs)]

    def put(self, rel, data, *, age=600.0):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (time.time() - age, time.time() - age))
        return path

    def names(self, folder="workspace"):
        return sorted(p.name for p in (self.root / folder).iterdir())


@pytest.fixture
def road(tmp_path, monkeypatch):
    return Road(tmp_path, monkeypatch)


def _write(data=P, rel=REL, **fields):
    import base64
    return {"type": "file_push", "agent_slug": AGENT, "path": rel, "action": "write", "command_id": "c",
            "content_b64": base64.b64encode(data).decode(), "hash": _sha(data), **fields}


def _chunks(data=P, rel=REL, size=8, **fields):
    import base64
    parts = [data[i:i + size] for i in range(0, len(data), size)]
    return [{"type": "file_push", "agent_slug": AGENT, "path": rel, "action": "write_chunk",
             "command_id": f"c{i}", "chunk_index": i, "total_chunks": len(parts),
             "content_b64": base64.b64encode(part).decode(),
             "hash": _sha(data) if i == len(parts) - 1 else "", **fields}
            for i, part in enumerate(parts)]


def _staged_beside(path) -> bool:
    """A staging file of ``path``'s name stands beside it (written, fsynced)."""
    return any(p.name.startswith(f".{path.name}.") and p.name.endswith(".partial") for p in path.parent.iterdir())


def _edit_at_the_commits_look(monkeypatch, path):
    """The edit lands after the staging file's fsync and before the look the
    commit takes of the name (a look of the name while no staging file stands
    is the first look's, and is let by)."""
    real = safe_fs._name_stat_posix
    done = []

    def look(pfd, name):
        if name == path.name and not done and _staged_beside(path):
            done.append(name)
            path.write_bytes(EDIT)
        return real(pfd, name)

    monkeypatch.setattr(safe_fs, "_name_stat_posix", look)
    return done


@pytest.mark.asyncio
async def test_a_whole_write_lands_and_answers_its_stat(road):
    snap = {REL: _sha(B)}
    road.snaps.append(snap)
    path = road.put(REL, B)
    assert await road.push(_write(expect={"hashes": [_sha(B)]}, transfer=W1)) == ["ok"]
    st = os.lstat(path)
    assert path.read_bytes() == P and road.acks[-1]["size"] == st.st_size
    assert road.acks[-1]["mtime_ns"] == st.st_mtime_ns and snap == {REL: _sha(P)}
    assert road.names() == ["notes.md"]


@pytest.mark.asyncio
async def test_an_edit_after_the_fsync_and_before_the_rename_is_refused(road, monkeypatch):
    path = road.put(REL, B)
    seen = _edit_at_the_commits_look(monkeypatch, path)
    assert await road.push(_write(expect={"hashes": [_sha(B)]}, transfer=W1)) == ["stale"]
    assert seen and path.read_bytes() == EDIT and road.acks[-1]["hash"] == _sha(EDIT)
    assert road.names() == ["notes.md"]


@pytest.mark.asyncio
async def test_an_edit_before_the_fsync_is_refused(road, monkeypatch):
    path = road.put(REL, B)
    real = os.fsync
    edits = []

    def fsync(fd):
        if not edits:
            edits.append(fd)
            path.write_bytes(EDIT)
        return real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    assert await road.push(_write(expect={"hashes": [_sha(B)]}, transfer=W1)) == ["stale"]
    assert edits and path.read_bytes() == EDIT and road.names() == ["notes.md"]


@pytest.mark.asyncio
async def test_an_edit_after_the_rename_stands(road, monkeypatch):
    path = road.put(REL, B)
    assert await road.push(_write(expect={"hashes": [_sha(B)]}, transfer=W1)) == ["ok"]
    path.write_bytes(EDIT)
    assert path.read_bytes() == EDIT


@pytest.mark.asyncio
async def test_a_chunked_push_over_an_edit_is_refused_at_its_first_chunk(road):
    path = road.put(REL, EDIT)
    frames = _chunks(expect={"hashes": [_sha(B)]}, transfer=W1)
    assert await road.push(*frames) == ["stale", "error", "error"]
    assert path.read_bytes() == EDIT and road.names() == ["notes.md"]
    assert road.acks[0]["hash"] == _sha(EDIT)


@pytest.mark.asyncio
async def test_an_edit_between_chunk_0_and_the_last_is_refused(road):
    path = road.put(REL, B)
    frames = _chunks(expect={"hashes": [_sha(B)]}, transfer=W1)
    assert await road.push(frames[0]) == ["ok"]
    path.write_bytes(EDIT)
    assert await road.push(*frames[1:]) == ["ok", "stale"]
    assert path.read_bytes() == EDIT and road.names() == ["notes.md"]


@pytest.mark.asyncio
async def test_an_edit_after_the_last_fsync_is_refused(road, monkeypatch):
    path = road.put(REL, B)
    frames = _chunks(expect={"hashes": [_sha(B)]}, transfer=W1)
    assert await road.push(*frames[:-1]) == ["ok", "ok"]
    seen = _edit_at_the_commits_look(monkeypatch, path)
    assert await road.push(frames[-1]) == ["stale"]
    assert seen and path.read_bytes() == EDIT and road.names() == ["notes.md"]


@pytest.mark.asyncio
async def test_a_chunked_push_lands_whole_and_answers_its_stat(road):
    snap = {REL: _sha(B)}
    road.snaps.append(snap)
    path = road.put(REL, B)
    assert await road.push(*_chunks(expect={"hashes": [_sha(B)]}, transfer=W1)) == ["ok", "ok", "ok"]
    assert path.read_bytes() == P and road.names() == ["notes.md"] and snap == {REL: _sha(P)}
    assert [("size" in a) for a in road.acks] == [False, False, True] and road.pushes.transfers() == []


@pytest.mark.asyncio
async def test_two_transfers_of_one_path_never_mix(road):
    """The second transfer's first chunk ends the first one: its later chunks
    find no transfer, and the second lands whole. Two transfers of two paths
    at once each land whole."""
    path = road.put(REL, B)
    one, two = _chunks(b"1" * 24, transfer=W1), _chunks(b"2" * 24, transfer=W2)
    assert await road.push(one[0], two[0], one[1], two[1], one[2], two[2]) == [
        "ok", "ok", "error", "ok", "error", "ok"]
    assert path.read_bytes() == b"2" * 24 and road.names() == ["notes.md"]
    a, b = _chunks(b"a" * 24, "workspace/a.md", transfer=W1), _chunks(b"b" * 24, "workspace/b.md", transfer=W2)
    assert await road.push(a[0], b[0], a[1], b[1], a[2], b[2]) == ["ok"] * 6
    assert (road.root / "workspace/a.md").read_bytes() == b"a" * 24
    assert (road.root / "workspace/b.md").read_bytes() == b"b" * 24


@pytest.mark.parametrize("kind", ["lands", "refused at chunk 0", "cut", "host whole", "host chunked"])
@pytest.mark.asyncio
async def test_a_persons_own_partial_is_never_opened_renamed_or_removed(road, tmp_path, kind):
    own_bytes = b"a download of my own"
    if kind.startswith("host"):
        desk = tmp_path / "Desktop"
        desk.mkdir()
        target, own = desk / "film.mkv", desk / "film.mkv.partial"
        own.write_bytes(own_bytes)
        host = {"path": str(target), "path_kind": "satellite_host"}
        frames = [_write(**host, transfer=W1)] if kind == "host whole" else [
            {**f, **host} for f in _chunks(transfer=W1)]
        assert set(await road.push(*frames)) == {"ok"} and target.read_bytes() == P
        assert own.read_bytes() == own_bytes and sorted(p.name for p in desk.iterdir()) == [
            "film.mkv", "film.mkv.partial"]
        return
    own = road.put("workspace/notes.md.partial", own_bytes)
    path = road.put(REL, EDIT if kind == "refused at chunk 0" else B)
    frames = _chunks(expect={"hashes": [_sha(B)]}, transfer=W1)
    if kind == "cut":
        frames = frames[:2]
    answers = await road.push(*frames)
    assert answers == {"lands": ["ok"] * 3, "refused at chunk 0": ["stale", "error", "error"],
                       "cut": ["ok", "ok"]}[kind]
    assert own.read_bytes() == own_bytes
    left = set(road.names()) - {"notes.md", "notes.md.partial"}
    assert left == ({f".notes.md.{W1}.partial"} if kind == "cut" else set())
    assert path.read_bytes() == {"lands": P, "refused at chunk 0": EDIT, "cut": B}[kind]


@pytest.mark.asyncio
async def test_a_chunk_out_of_order_or_of_an_unknown_transfer_is_refused(road):
    path = road.put(REL, B)
    frames = _chunks(b"3" * 32, transfer=W1)
    assert await road.push(frames[0], frames[2]) == ["ok", "error"]
    assert "came where 1 was due" in road.acks[-1]["error"] and road.names() == ["notes.md"]
    assert await road.push(frames[1]) == ["error"]
    assert "no transfer in progress" in road.acks[-1]["error"]
    again = _chunks(b"3" * 32, transfer=W2)
    assert await road.push(again[0], again[1], again[1]) == ["ok", "ok", "error"]
    assert path.read_bytes() == B and road.names() == ["notes.md"]


@pytest.mark.asyncio
async def test_a_last_chunk_that_is_not_its_hash_leaves_nothing_staged(road):
    path = road.put(REL, B)
    frames = _chunks(b"4" * 24, transfer=W1)
    frames[-1]["hash"] = _sha(b"other bytes")
    assert await road.push(*frames) == ["ok", "ok", "error"]
    assert path.read_bytes() == B and road.names() == ["notes.md"]


@pytest.mark.asyncio
async def test_a_push_sent_again_from_its_start_removes_the_stopped_ones_staging(road):
    road.put(REL, B)
    stopped = _chunks(transfer=W1)
    assert await road.push(*stopped[:2]) == ["ok", "ok"]
    assert road.names() == [f".notes.md.{W1}.partial", "notes.md"]
    again = _chunks(transfer=W2)
    assert await road.push(again[0]) == ["ok"]
    assert road.names() == [f".notes.md.{W2}.partial", "notes.md"]
    assert await road.push(*again[1:]) == ["ok", "ok"] and road.names() == ["notes.md"]


@pytest.mark.asyncio
async def test_a_cut_push_with_no_word_leaves_a_file_the_sweep_takes(road):
    """An older platform sends no ``transfer``: the worker mints one at chunk 0,
    and the staging file a cut leaves is of the sweep's shape."""
    road.put(REL, B)
    frames = _chunks()
    assert await road.push(*frames[:2]) == ["ok", "ok"]
    staged = [n for n in road.names() if n != "notes.md"]
    assert len(staged) == 1 and safe_fs._TEMP_SHAPE.fullmatch(staged[0])
    aged = time.time() - 2 * 86400
    os.utime(road.root / "workspace" / staged[0], (aged, aged))
    assert pf.sweep_staging(road.agents) == 1 and road.names() == ["notes.md"]


@pytest.mark.asyncio
async def test_a_push_with_no_word_lands_whole(road):
    path = road.put(REL, B)
    assert await road.push(*_chunks()) == ["ok"] * 3 and path.read_bytes() == P
    assert road.names() == ["notes.md"] and road.pushes._minted == {}


@pytest.mark.asyncio
async def test_a_whole_writes_staging_takes_its_transfer_word(road, monkeypatch):
    road.put(REL, B)
    names = []
    real = safe_fs.atomic_write_beneath

    def spy(*a, **kw):
        names.append(kw.get("word"))
        return real(*a, **kw)

    monkeypatch.setattr(safe_fs, "atomic_write_beneath", spy)
    assert await road.push(_write(transfer=W1), _write(b"x")) == ["ok", "ok"]
    assert names == [W1, None]


@pytest.mark.asyncio
async def test_a_transfer_idle_for_an_hour_is_forgotten_with_its_staging(road):
    road.put(REL, B)
    assert await road.push(*_chunks(transfer=W1)[:2]) == ["ok", "ok"]
    (tr,) = road.pushes.transfers()
    tr.seen -= pf.TRANSFER_IDLE_S + 1
    road.pushes._idle_checked -= 61
    assert await road.push(_write(b"other", "workspace/other.md")) == ["ok"]
    await _until(lambda: not road.pushes.transfers() and not road.pushes.writer.workers)
    assert road.names() == ["notes.md", "other.md"]


def test_the_sweep_takes_the_programs_own_shape_after_a_day_alone(road):
    aged = time.time() - 2 * 86400

    def put(rel, *, old=True):
        path = road.put(rel, b"x")
        if old:
            os.utime(path, (aged, aged))
        return rel

    gone = [put(f"workspace/.notes.md.{W1}.partial"), put(f"knowledge/deep/.a b.md.{W2}.partial")]
    kept = [put(f"workspace/.notes.md.{W2}.partial", old=False), put("workspace/notes.md.partial"),
            put("workspace/.notes.md.0123456789a.partial"), put("workspace/.notes.md.0123456789AB.partial"),
            put(f"workspace/node_modules/.x.{W1}.partial"), put(f"workspace/.hidden/.x.{W1}.partial"),
            put("workspace/notes.md")]
    assert pf.sweep_staging(road.agents) == 2
    assert not any((road.root / rel).exists() for rel in gone)
    assert all((road.root / rel).exists() for rel in kept)


# -- a delete: its answers, its two stats, the shape lock -------------------------------------


def _delete(rel=REL, **fields):
    return {"type": "file_push", "agent_slug": AGENT, "path": rel, "action": "delete", "command_id": "d",
            "path_kind": "agent_tree", **fields}


@pytest.mark.parametrize("stands", ["the base", "nothing", "a folder gone", "a link", "a folder", "an edit"])
@pytest.mark.asyncio
async def test_what_a_delete_answers(road, tmp_path, stands):
    rel = "workspace/gone/notes.md" if stands == "a folder gone" else REL
    snap = {rel: _sha(B)}
    road.snaps.append(snap)
    target = tmp_path / "target.md"
    target.write_bytes(B)
    if stands == "the base":
        road.put(REL, B)
    elif stands == "an edit":
        road.put(REL, EDIT)
    elif stands == "a link":
        (road.root / REL).symlink_to(target)
    elif stands == "a folder":
        (road.root / REL).mkdir()
    status = await road.push(_delete(rel, expect={"hashes": [_sha(B)]}))
    ack = road.acks[-1]
    if stands == "an edit":
        assert status == ["stale"] and ack["hash"] == _sha(EDIT) and ack["size"] == len(EDIT)
        assert (road.root / REL).read_bytes() == EDIT and snap == {REL: _sha(B)}
        return
    assert status == ["ok"] and ack["removed"] is (stands == "the base") and "size" not in ack
    assert target.read_bytes() == B and snap == {}
    assert (road.root / REL).is_symlink() is (stands == "a link")
    assert (road.root / REL).is_dir() is (stands == "a folder")
    if stands == "a folder gone":
        road.put(rel, B)
        assert (road.root / rel).read_bytes() == B


@pytest.mark.asyncio
async def test_an_older_platforms_delete_removes_by_name(road):
    """No ``expect``: a rolled-back platform's doors decided before they sent."""
    road.put(REL, EDIT, age=0)
    assert await road.push(_delete()) == ["ok"] and road.acks[-1]["removed"] is True
    assert not (road.root / REL).exists()


@pytest.mark.asyncio
async def test_an_append_while_a_delete_hashes_is_never_removed(road, monkeypatch):
    """Held between the hash and the second look: the file the delete would
    remove is not the one it hashed."""
    path = road.put(REL, B)
    real = file_sync.hash_for_gate

    def hash_then_append(*a, **kw):
        out = real(*a, **kw)
        with open(path, "ab") as fh:
            fh.write(b" and more")
        return out

    monkeypatch.setattr(file_sync, "hash_for_gate", hash_then_append)
    assert await road.push(_delete(expect={"hashes": [_sha(B)]})) == ["stale"]
    assert path.read_bytes() == B + b" and more" and road.acks[-1]["size"] == len(B) + 9
    assert "hash" not in road.acks[-1]


@pytest.mark.asyncio
async def test_an_append_after_the_unlink_leaves_the_new_file(road, monkeypatch):
    path = road.put(REL, B)
    real = safe_fs.unlink_beneath

    def unlink_then_write(*a, **kw):
        out = real(*a, **kw)
        path.write_bytes(EDIT)
        return out

    monkeypatch.setattr(safe_fs, "unlink_beneath", unlink_then_write)
    assert await road.push(_delete(expect={"hashes": [_sha(B)]})) == ["ok"]
    assert road.acks[-1]["removed"] is True and path.read_bytes() == EDIT


@pytest.mark.asyncio
async def test_a_delete_removes_the_folders_it_empties_but_the_scopes(road):
    road.put("workspace/a/b/c.md", B)
    assert await road.push(_delete("workspace/a/b/c.md")) == ["ok"]
    assert not (road.root / "workspace/a").exists() and (road.root / "workspace").is_dir()


class _SpyLock:
    """A lock that says when somebody waits for it."""

    def __init__(self):
        self._lock = threading.Lock()
        self.waiting = threading.Event()

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            self.waiting.set()
            self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()


@pytest.mark.asyncio
async def test_a_prune_never_takes_the_folder_a_write_is_making(road, monkeypatch):
    """The write has made its folders and not yet its staging file, the delete
    of the folder's other file prunes the now empty folders: the prune waits
    for the staging file, and both land."""
    road.put("workspace/a/b/old.md", B)
    spy = _SpyLock()
    road.pushes._shapes[road.pushes.agent_place(AGENT, REL).root_real] = spy
    made, go = threading.Event(), threading.Event()
    real = safe_fs._parent_posix

    def parents(fd, parts, *, mkdirs=False):
        out = real(fd, parts, mkdirs=mkdirs)
        if mkdirs and parts == ["workspace", "a", "b"] and not made.is_set():
            made.set()
            assert go.wait(30)
        return out

    monkeypatch.setattr(safe_fs, "_parent_posix", parents)
    write = road.pushes.submit(_write(rel="workspace/a/b/new.md", transfer=W1),
                               road.pushes.agent_place(AGENT, "workspace/a/b/new.md"), answer=road._answer)
    assert await asyncio.to_thread(made.wait, 30)
    delete = road.pushes.submit(_delete("workspace/a/b/old.md"),
                                road.pushes.agent_place(AGENT, "workspace/a/b/old.md"), answer=road._answer)
    await _until(lambda: spy.waiting.is_set() or delete.done())
    go.set()
    assert (await write).status == "ok" and (await delete).status == "ok"
    assert (road.root / "workspace/a/b/new.md").read_bytes() == P


# -- a folding folder: a name stored under another spelling ----------------------------------


class _FoldingDisk:
    """The agent folder as a folding file system answers it: a path finds the
    entry stored under any case of it, part by part. A rename of a stored
    entry to another case of its own name changes the stored case. The test
    names its folder; the writer's calls are mapped before the real ones."""

    def __init__(self, monkeypatch, top: os.PathLike):
        self.top = os.fspath(top)
        for name in ("lstat_beneath", "open_regular_for_read", "unlink_beneath", "atomic_write_beneath"):
            monkeypatch.setattr(safe_fs, name, self._mapped(getattr(safe_fs, name)))
        real_rename, real_commit = safe_fs.rename_beneath, safe_fs.commit_partial
        monkeypatch.setattr(safe_fs, "rename_beneath",
                            lambda root, src, dst, **kw: real_rename(root, self.stored(src), dst, **kw))
        monkeypatch.setattr(safe_fs, "commit_partial",
                            lambda root, src, dst, **kw: real_commit(root, src, self.stored(dst), **kw))
        monkeypatch.setattr(safe_fs, "exact_name", self._exact)

    def stored(self, rel: str) -> str:
        at, out = self.top, []
        for part in rel.split("/"):
            names = os.listdir(at) if os.path.isdir(at) else []
            part = part if part in names else next((n for n in names if n.casefold() == part.casefold()), part)
            out.append(part)
            at = os.path.join(at, part)
        return "/".join(out)

    def _mapped(self, real):
        def call(root, rel, *a, **kw):
            return real(root, self.stored(rel), *a, **kw)
        return call

    def _exact(self, root, rel):
        stored = self.stored(rel)
        return stored.rsplit("/", 1)[-1] if os.path.lexists(os.path.join(self.top, stored)) else None


UPPER = "workspace/Notes.md"


@pytest.mark.asyncio
async def test_a_write_over_a_copy_under_another_spelling_not_expected_is_stale_with_its_name(
        road, monkeypatch):
    """A twin: another file of the platform stored under the other case."""
    snap = {UPPER: _sha(EDIT)}
    road.snaps.append(snap)
    road.put(UPPER, EDIT)
    _FoldingDisk(monkeypatch, road.root)
    assert await road.push(_write(expect={"hashes": [_sha(B)]}, transfer=W1)) == ["stale"]
    ack = road.acks[-1]
    assert (ack["name"], ack["hash"]) == (UPPER, _sha(EDIT)) and road.names() == ["Notes.md"]
    assert (road.root / UPPER).read_bytes() == EDIT and snap == {UPPER: _sha(EDIT)}
    frames = _chunks(expect={"hashes": [_sha(B)]}, transfer=W2)
    assert await road.push(*frames) == ["stale", "error", "error"] and road.acks[0]["name"] == UPPER
    assert road.names() == ["Notes.md"]


@pytest.mark.parametrize("chunked", [False, True], ids=["whole", "chunked"])
@pytest.mark.asyncio
async def test_a_rename_by_case_then_a_save_lands_under_the_new_spelling(road, monkeypatch, chunked):
    """The platform renamed the file by case and sends its save: the copy is
    this file under its older spelling. It is renamed to the frame's spelling
    first and replaced second, and the baseline's entry moves to the new name."""
    snap = {UPPER: _sha(B)}
    road.snaps.append(snap)
    road.put(UPPER, B)
    _FoldingDisk(monkeypatch, road.root)
    frames = (_chunks(expect={"hashes": [_sha(B)]}, transfer=W1) if chunked
              else [_write(expect={"hashes": [_sha(B)]}, transfer=W1)])
    assert set(await road.push(*frames)) == {"ok"}
    assert road.names() == ["notes.md"] and (road.root / REL).read_bytes() == P
    assert snap == {REL: _sha(P)}
    assert await road.push(_write(b"the second save", expect={"hashes": [_sha(P)]}, transfer=W2)) == ["ok"]
    assert road.names() == ["notes.md"] and snap == {REL: _sha(b"the second save")}


@pytest.mark.asyncio
async def test_a_refusal_after_the_rename_by_case_moves_the_baseline_entry_still(road, monkeypatch):
    snap = {UPPER: _sha(B)}
    road.snaps.append(snap)
    path = road.put(UPPER, B)
    _FoldingDisk(monkeypatch, road.root)
    _edit_at_the_commits_look(monkeypatch, path.with_name("notes.md"))
    assert await road.push(_write(expect={"hashes": [_sha(B)]}, transfer=W1)) == ["stale"]
    assert road.names() == ["notes.md"] and (road.root / REL).read_bytes() == EDIT
    assert snap == {REL: _sha(B)}


@pytest.mark.parametrize("held", ["expected", "another copy", "no hashes"])
@pytest.mark.asyncio
async def test_a_delete_of_a_name_stored_under_another_spelling_is_judged_by_content(road, monkeypatch, held):
    """The platform deletes ``notes.md``; the folding folder holds ``Notes.md``.
    The platform sends no delete while it holds a twin, so a copy the frame
    expects is this file under its older spelling: it goes, with its baseline
    entry. Another copy is ``stale`` with its name. With no ``hashes`` (an older
    platform) it is not this file, and it stays."""
    snap = {UPPER: _sha(B if held != "another copy" else EDIT)}
    road.snaps.append(snap)
    road.put(UPPER, B if held != "another copy" else EDIT)
    _FoldingDisk(monkeypatch, road.root)
    expect = {"size": 1, "mtime_ns": 1} if held == "no hashes" else {"hashes": [_sha(B)]}
    if held == "expected":
        assert await road.push(_delete(expect=expect)) == ["ok"]
        assert road.acks[-1]["removed"] is True and road.names() == [] and snap == {}
    elif held == "another copy":
        assert await road.push(_delete(expect=expect)) == ["stale"]
        assert (road.acks[-1]["name"], road.acks[-1]["hash"]) == (UPPER, _sha(EDIT))
        assert (road.root / UPPER).read_bytes() == EDIT and snap == {UPPER: _sha(EDIT)}
    else:
        assert await road.push(_delete(expect=expect)) == ["ok"]
        assert road.acks[-1]["removed"] is False and (road.root / UPPER).read_bytes() == B
        assert snap == {UPPER: _sha(B)}
