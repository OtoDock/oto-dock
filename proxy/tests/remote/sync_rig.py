"""The platform's sync doors against the program's own file verbs.

``ProgramMachine`` is a ``FakeMachine`` whose agents folder is a real folder and
whose answers to ``file_push``, ``file_stat``, ``file_pull`` and
``request_manifest`` are the paired computer's program itself
(``satellite/sessions/file_channel.py`` over ``satellite/transport/file_sync.py``):
what a test says the machine does, the program does. What leaves the machine
keeps the program's order. Acks and reports share one control queue, kept while
the link is down, and a pull's chunks go behind them on a lane that a drop empties.
What Linux cannot be is played: ``folds`` gives the folder the names of a case
folding filesystem (a stored name stands for every case of it) where the program
reaches its disk (``_FoldingCalls``), and a ``windows`` machine refuses the names
Windows cannot hold as the program there does (``layout.windows_refuses``).
A machine hears a push and a cancel as the program's read loop does: the push
is queued on the writer, and the cancel heard, before the next frame is read.

Two gates order the two sides: ``control_open`` and ``bulk_open`` hold what the
machine says, and ``freeze`` / ``thaw`` (``FakeMachine``) hold what it hears.

``sync_world`` is the platform: the real connection manager, the real remote
layer with its merge, the real stores, an agents folder of the test's own.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest_asyncio

import config
from auth import roles
from core import layout, placement
from core.remote import (
    file_sync,
    machine_push_lane,
    remote_file_cache,
    remote_file_flow,
    remote_workspace_apply,
    remote_workspace_sync,
    satellite_connection as sc,
    satellite_file_transfer,
)
from core.remote.connection.machines import note_clock
from core.remote.remote_execution import RemoteExecutionLayer
from core.remote.sync import keep, landing, names, push, told
from core.session import session_manager, session_state, visibility
from services.notifications import notification_manager
from services.remote import workspace_fanout
from storage.files import (
    file_author_store,
    file_tombstones_store,
    recover_bin_store,
    sync_state_store,
)
from storage.pg import get_conn
from tests.remote import link_fakes as lf

AGENT = "sync-agent"
MACHINE = "m-1"
OTHER = "m-2"
REL = "workspace/notes.md"
# Older than the program's live window, so a blind push is not refused for it.
OLD_S = 600.0
_os_stat = os.stat


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def stat_is_file(st: os.stat_result) -> bool:
    import stat
    return stat.S_ISREG(st.st_mode)


async def until(check, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "the condition never held"
        await asyncio.sleep(0.005)


async def settle(rounds: int = 20) -> None:
    """Every frame already handed over is applied."""
    for _ in range(rounds):
        await asyncio.sleep(0.005)


def _stored(top: str, rel: str, *, last: bool = True) -> str:
    """The name a folding filesystem finds for ``rel`` beneath ``top``: what is
    stored under another case stands for it, part by part (``last`` False: the
    last part as it is given, a rename's new name)."""
    at, out = top, []
    parts = rel.split("/")
    for i, part in enumerate(parts):
        if last or i < len(parts) - 1:
            names = os.listdir(at) if os.path.isdir(at) else []
            part = part if part in names else next((n for n in names if n.casefold() == part.casefold()), part)
        out.append(part)
        at = os.path.join(at, part)
    return "/".join(out)


class _FoldingCalls:
    """The program's disk calls beneath a folding machine's agent folder, as a
    folding filesystem answers them: a path finds the entry stored under any
    case of it. Installed once a world; a folder of no folding machine is
    reached as it is."""

    MAPPED = ("lstat_beneath", "open_regular_for_read", "unlink_beneath", "atomic_write_beneath",
              "open_append_beneath", "mkdirs_beneath", "list_beneath", "rmdir_beneath")

    def __init__(self, monkeypatch) -> None:
        from satellite.host import safe_fs
        self.tops: set[str] = set()
        for name in self.MAPPED:
            monkeypatch.setattr(safe_fs, name, self._mapped(getattr(safe_fs, name)))
        real_rename, real_commit = safe_fs.rename_beneath, safe_fs.commit_partial
        monkeypatch.setattr(safe_fs, "rename_beneath", lambda root, src, dst, **kw: real_rename(
            root, self.map(root, src), self.map(root, dst, last=False), **kw))
        monkeypatch.setattr(safe_fs, "commit_partial", lambda root, src, dst, **kw: real_commit(
            root, self.map(root, src), self.map(root, dst), **kw))
        real_exact = safe_fs.exact_name
        monkeypatch.setattr(safe_fs, "exact_name", lambda root, rel: self._exact(real_exact, root, rel))

    @staticmethod
    def _top(root) -> str:
        if isinstance(root, (str, os.PathLike)):
            return os.path.realpath(os.fspath(root))
        return root.path or os.readlink(f"/proc/self/fd/{root.fd}")

    def map(self, root, rel: str, *, last: bool = True) -> str:
        top = self._top(root)
        return _stored(top, rel, last=last) if top in self.tops else rel

    def _mapped(self, real):
        def call(root, rel, *a, **kw):
            return real(root, self.map(root, rel), *a, **kw)
        return call

    def _exact(self, real, root, rel: str) -> str | None:
        top = self._top(root)
        if top not in self.tops:
            return real(root, rel)
        stored = _stored(top, rel)
        return stored.rsplit("/", 1)[-1] if os.path.lexists(os.path.join(top, stored)) else None


def _program(agents_dir: Path):
    from satellite.sessions.file_channel import FileChannelMixin
    program = FileChannelMixin()
    program.config = SimpleNamespace(agents_dir=agents_dir, mcps_dir=agents_dir.parent / "mcps")
    program.sessions, program.pty_sessions, program._pulls = {}, {}, {}
    return program


class ProgramMachine(lf.FakeMachine):
    def __init__(self, cm, root: Path, machine_id: str = MACHINE, *, os_name: str = "linux",
                 folds: bool = False, agent: str = AGENT) -> None:
        super().__init__(cm, machine_id, capabilities={"os": os_name, "paced_transfers": True})
        self.agent, self.folds = agent, folds
        self.agents_dir = root
        (root / agent / "workspace").mkdir(parents=True, exist_ok=True)
        self.top = os.path.realpath(root / agent)
        self.program = _program(root)
        self.control: deque[dict] = deque()
        self.bulk: deque[dict] = deque()
        self.control_open, self.bulk_open = asyncio.Event(), asyncio.Event()
        self.control_open.set()
        self.bulk_open.set()
        self.sent: list[dict] = []
        self._wake = asyncio.Event()
        self._pump: asyncio.Task | None = None

    # -- the link ---------------------------------------------------------
    async def connect(self, *, offset: float | None = 0.0):
        """Signed in: ``offset`` is the clock its first heartbeat measured,
        None for a link whose first heartbeat has not come yet."""
        conn = await super().connect()
        if offset is not None:
            note_clock(conn, offset)
        if self._pump is None:
            self._pump = asyncio.ensure_future(self._speak())
        self._wake.set()
        return conn

    async def drop(self) -> None:
        self.bulk.clear()
        self.program.cancel_pulls()
        self.program.drop_pushes()
        await super().drop()

    async def stop(self) -> None:
        if self._pump is not None:
            self._pump.cancel()
            await asyncio.gather(self._pump, return_exceptions=True)
        pushes = self.program.__dict__.get("_pushes")
        if pushes is not None:
            pushes.writer.close()

    def writing(self) -> bool:
        """The program's writer holds a frame, queued or in work."""
        pushes = self.program.__dict__.get("_pushes")
        return pushes is not None and bool(pushes.writer.jobs())

    async def _speak(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self.conn is not None:
                if self.control and self.control_open.is_set():
                    msg = self.control.popleft()
                elif self.bulk and self.bulk_open.is_set() and self.control_open.is_set():
                    msg = self.bulk.popleft()
                else:
                    break
                self.sent.append(msg)
                await self.cm.handle_message(self.machine_id, msg)

    def let_out(self) -> None:
        self.control_open.set()
        self.bulk_open.set()
        self._wake.set()

    # -- the program's side of the link (its ``SatelliteWSClient``) ---------
    async def enqueue_send(self, msg: dict) -> None:
        self.control.append(msg)
        self._wake.set()

    async def enqueue_bulk(self, msg: dict) -> bool:
        if self.conn is None:
            return False
        self.bulk.append(msg)
        self._wake.set()
        return True

    def drop_bulk(self, matches) -> int:
        kept = [m for m in self.bulk if not matches(m)]
        dropped = len(self.bulk) - len(kept)
        self.bulk = deque(kept)
        return dropped

    def _answer_soon(self, msg: dict) -> None:
        if not self._heard(msg):
            super()._answer_soon(msg)

    def _heard(self, msg: dict) -> bool:
        """The program's read loop's own step for a frame
        (``SatelliteWSClient._dispatch_frame``): a push is judged and queued on
        the writer, and a cancel heard, before the next frame is read. Only the
        wait for a push's outcome is a task. False for any other frame, whose
        whole answer is a task."""
        kind = msg.get("type")
        if kind == "file_push_cancel":
            self.frames.append(msg)
            self.program.file_push_cancel(msg, self)
            return True
        if kind != "file_push":
            return False
        # A push's path is not mapped for a folding machine: it reaches the
        # disk through the writer's own calls (``_FoldingCalls``).
        self.frames.append(msg)
        if (self.capabilities["os"] == "windows" and msg.get("path_kind", "agent_tree") == "agent_tree"
                and layout.windows_refuses(msg["path"])):
            # The program on Windows refuses the name before any byte.
            if msg.get("command_id"):
                self._track(self.enqueue_send({
                    "type": "ack", "command_id": msg["command_id"], "status": "rejected", "reason": "name",
                    "error": "this computer cannot hold the name"}))
            return True
        self._track(self.program.queue_push(msg, self))
        return True

    async def _answer(self, msg: dict) -> None:
        if self._heard(msg):
            return
        kind = msg.get("type")
        verb = {"file_stat": self.program.file_stat, "file_pull": self.program.file_pull,
                "request_manifest": self.program.request_manifest}.get(kind)
        if verb is None:
            if kind == "file_pull_cancel":
                self.frames.append(msg)
                self.program.file_pull_cancel(msg, self)
                return
            await super()._answer(msg)
            return
        self.frames.append(msg)
        if self.folds and msg.get("path"):
            msg = {**msg, "path": self.stored_name(msg["path"])}
        await verb(msg, self)

    # -- its folder -------------------------------------------------------
    def path(self, rel: str) -> Path:
        return self.agents_dir / self.agent / rel

    def put(self, rel: str, data: bytes, *, age: float = OLD_S) -> Path:
        path = self.path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        at = time.time() - age
        os.utime(path, (at, at))
        return path

    def holds(self, rel: str) -> bytes | None:
        try:
            return self.path(rel).read_bytes()
        except FileNotFoundError:
            return None

    def remove(self, rel: str) -> None:
        self.path(rel).unlink()

    def tree(self) -> dict[str, bytes]:
        root = self.agents_dir / self.agent
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in sorted(root.rglob("*")) if p.is_file()}

    def stored_name(self, rel: str) -> str:
        """The name a folding filesystem finds for ``rel``: what is stored
        under another case stands for it, part by part."""
        return _stored(os.fspath(self.agents_dir / self.agent), rel)

    # -- its sessions -----------------------------------------------------
    def begin(self, sid: str) -> None:
        """A session's start: its baseline is listed."""
        from satellite.transport import file_sync as program_sync
        self.program.sessions[sid] = SimpleNamespace(
            agent_slug=self.agent,
            _file_snapshot=program_sync.snapshot_agent_dir(self.agents_dir / self.agent))

    async def look(self, sid: str) -> list:
        """The end-of-turn scan: what changed since the session's baseline,
        each change claimed only as it is told."""
        from satellite.transport import file_sync as program_sync
        with patch.object(os, "stat", self._stat) if self.folds else contextlib.nullcontext():
            return await asyncio.to_thread(
                program_sync.scan_changes, self.agents_dir / self.agent,
                self.program.sessions[sid]._file_snapshot)

    def _stat(self, path, *a, **kw):
        """``os.stat`` as a folding filesystem answers it, in this machine's folder."""
        root = f"{self.agents_dir / self.agent}/"
        if isinstance(path, (str, os.PathLike)) and os.fspath(path).startswith(root):
            path = root + self.stored_name(os.fspath(path)[len(root):])
        return _os_stat(path, *a, **kw)

    async def tell(self, sid: str, changes: list) -> list[dict]:
        """The scan's reports, as the program sends them: the frames queued."""
        from satellite.transport import file_sync as program_sync
        return await program_sync.report_changes(self, changes, session_id=sid, agent_slug=self.agent)

    async def scan(self, sid: str) -> list[dict]:
        return await self.tell(sid, await self.look(sid))

    def pushes(self, rel: str, *, action: str | None = None) -> list[dict]:
        return [f for f in self.frames if f.get("type") == "file_push" and f.get("path") == rel
                and (action is None or f.get("action") == action)]


class World:
    def __init__(self, cm, layer, agents: Path, tmp: Path, notices: list, refreshed: list,
                 folding: _FoldingCalls) -> None:
        self.cm, self.layer, self.agents, self.tmp = cm, layer, agents, tmp
        self.notices, self.refreshed = notices, refreshed
        self.folding = folding
        self.machines: list[ProgramMachine] = []
        self._held: list[str] = []

    async def machine(self, machine_id: str = MACHINE, *, connect: bool = True,
                      offset: float | None = 0.0, **kw) -> ProgramMachine:
        machine = ProgramMachine(self.cm, self.tmp / machine_id, machine_id, **kw)
        if machine.folds:
            self.folding.tops.add(machine.top)
        self.machines.append(machine)
        if connect:
            await machine.connect(offset=offset)
        return machine

    def hold(self, sid: str, machine_id: str = MACHINE, *, username: str = "alice",
             role: str = "manager", agent: str = AGENT, kind: str = placement.KIND_USER_REMOTE) -> None:
        """A live session of the agent on the machine, as its person."""
        self.layer._sessions[sid] = lf.session(agent, machine_id, session_id=sid)
        session_state._session_security[sid] = lf.security(
            agent, machine_id, username=username, role=role, kind=kind)
        self._held.append(sid)

    def path(self, rel: str) -> Path:
        return self.agents / AGENT / rel

    def write(self, rel: str, data: bytes, *, age: float = 0.0) -> Path:
        """A platform write that takes no lock and marks nothing: a session in
        its sandbox, a person's save before its bookkeeping."""
        path = self.path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if age:
            at = time.time() - age
            os.utime(path, (at, at))
        return path

    async def save(self, rel: str, data: bytes, *, writer: str = "alice") -> None:
        """A person's save in the dashboard, with its bookkeeping and fan-out."""
        from services.infra import file_bookkeeping
        path = self.write(rel, data)
        await file_bookkeeping.push_file_write(AGENT, rel, path, writer=writer)

    async def delete(self, rel: str) -> None:
        """A person's delete in the dashboard."""
        from services.infra import file_bookkeeping
        await file_bookkeeping.delete_platform_file(AGENT, self.agents / AGENT, self.path(rel))

    def holds(self, rel: str) -> bytes | None:
        try:
            return self.path(rel).read_bytes()
        except FileNotFoundError:
            return None

    def tree(self) -> dict[str, bytes]:
        root = self.agents / AGENT
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in sorted(root.rglob("*")) if p.is_file()}

    # -- the stored state ---------------------------------------------------
    def base(self, rel: str, machine_id: str = MACHINE) -> str | None:
        row = sync_state_store.get_one(machine_id, AGENT, rel)
        return row[0] if row else None

    def in_step(self, machine: ProgramMachine, rel: str, data: bytes, *, author: str = "alice",
                age: float = OLD_S) -> None:
        """Both sides hold ``data`` and the base says so."""
        path = self.write(rel, data, age=age)
        machine.put(rel, data, age=age)
        sync_state_store.record_one(machine.machine_id, AGENT, rel, sha(data), path.stat().st_mtime)
        file_author_store.record(AGENT, rel, author)

    def author(self, rel: str) -> str | None:
        return file_author_store.get(AGENT, rel)

    def tombstone(self, rel: str) -> dict | None:
        return file_tombstones_store.get(AGENT, rel)

    def binned(self, rel: str | None = None) -> list[tuple[str, str, bytes | None]]:
        """``(path, reason, bytes)`` of the Recover bin's entries, oldest first."""
        with get_conn() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM recover_bin WHERE agent_slug=%s ORDER BY binned_at", (AGENT,))]
        return [(r["rel_path"], r["reason"], recover_bin_store.read_bytes(r)) for r in rows
                if rel is None or r["rel_path"] == rel]

    def marks(self, rel: str | None = None) -> list[tuple[str, str, bool | None]]:
        """``(path, reason, based)`` of the Recover bin's entries, oldest first:
        whether a kept version that lost had a copy the two sides last held."""
        with get_conn() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT rel_path, reason, based FROM recover_bin WHERE agent_slug=%s ORDER BY binned_at", (AGENT,))]
        return [(r["rel_path"], r["reason"], r["based"]) for r in rows if rel is None or r["rel_path"] == rel]

    # -- the merge ----------------------------------------------------------
    async def merge(self, machine: ProgramMachine | None = None, *, username: str | None = None,
                    role: str = "manager", session_username: str = "alice", shared: bool = False) -> bool:
        """A merge of the pair. ``username``: the owner of a person's own
        machine, None for an admin's shared one, the session's person on a
        compute machine with its own copy (``shared``)."""
        done = await self.layer._initial_workspace_sync(
            machine.machine_id if machine else MACHINE, AGENT, target_username=username,
            target_role=role, session_username=session_username, shared_by_many=shared)
        deferred = list(self.layer._deferred_sync_tasks)
        await asyncio.gather(*deferred, return_exceptions=True)
        return done

    async def quiet(self) -> None:
        """No frame waits anywhere: the lanes, the machines' queues, the appliers."""
        for _ in range(3):
            await machine_push_lane.drain(60.0)
            await until(lambda: not any(
                m.conn is not None and (m.control or m.bulk) for m in self.machines))
            await until(lambda: not any(m.writing() for m in self.machines))
            await until(lambda: not satellite_file_transfer._IN_FLIGHT)
            await self.told()
            await settle()

    async def told(self) -> None:
        """The notices the bin owes and a teller has already been started for are out."""
        await asyncio.gather(*[t for t in told._tellers.values() if not t.done()], return_exceptions=True)

    async def close(self) -> None:
        await self.told()
        for machine in self.machines:
            machine.let_out()
            if machine.conn is not None:
                await machine.drop()
            await machine.stop()
        await settle(2)


class _AnyoneManages(dict):
    """Every person a test names may open the agent, as one of its managers."""

    def get(self, sub, default=None):
        return roles.MANAGER if sub else default


def forget_what_a_restart_forgets() -> None:
    """The process' memory of the sync: lanes, marks, records, settled pairs. The
    names told are read back from their files, as a start reads them."""
    machine_push_lane.reset()
    remote_file_flow._platform_ahead.clear()
    remote_file_flow._pull_stat_records.clear()
    remote_file_cache._merged_agents.clear()
    remote_file_cache._merge_left.clear()
    remote_file_cache._unlanded.clear()
    push._lists.clear()
    push._waits_answered.clear()
    push._waits_owed.clear()
    told._told_names.clear()
    told.load_told()
    names._answers.clear()
    names._holders.clear()
    recover_bin_store._promised.clear()
    remote_workspace_apply._capture_failed.clear()
    told._untold_lost.clear()
    landing._landed.clear()
    landing._removed.clear()
    remote_workspace_sync._lost_read.clear()
    keep._changing.clear()
    told._soon.clear()
    told._tellers.clear()
    told._locks.clear()


def _forget_everything() -> None:
    told._told_files.clear()
    forget_what_a_restart_forgets()
    workspace_fanout._idle_identities.clear()
    satellite_file_transfer.LAST_FILE_CHANGED.clear()
    satellite_file_transfer._IN_FLIGHT.clear()
    remote_workspace_sync._reconnect_walks.clear()
    remote_workspace_sync._reconnect_completed_at.clear()
    remote_workspace_sync._idle_sync_inflight.clear()
    # A lock one test contended binds to that test's loop.
    remote_file_flow._global_path_locks.clear()
    remote_file_flow._fanout_locks.clear()
    remote_file_flow._pair_locks.clear()
    file_sync.HASHES.entries.clear()


@pytest_asyncio.fixture
async def sync_world(temp_db, monkeypatch, tmp_path):
    agents = tmp_path / "agents"
    (agents / AGENT / "workspace").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    monkeypatch.setattr(config, "RECOVER_BIN_DIR", tmp_path / "bin")
    monkeypatch.setattr(config, "PLATFORM_DATA_DIR", tmp_path / "platform")
    monkeypatch.setattr(session_state, "_session_security", {})
    cm = sc.SatelliteConnectionManager()
    monkeypatch.setattr(sc, "_connection_manager", cm)
    monkeypatch.setattr(sc, "_persist_write", lambda *a, **k: None)
    monkeypatch.setattr(cm, "_kick_reconnect_steps", lambda machine_id: None)
    monkeypatch.setattr(visibility, "is_shared_only", lambda slug: False)
    layer = RemoteExecutionLayer(cm)
    layer.resolve_machine_sync_identity = AsyncMock(return_value=(None, "manager"))
    monkeypatch.setattr(session_manager, "_remote_layer", layer)
    notices: list[dict] = []
    refreshed: list[str] = []

    async def _fire(**kw):
        notices.append(kw)
        return []

    async def _updated(agent, rel, **kw):
        refreshed.append(rel)

    monkeypatch.setattr(notification_manager, "fire_notification", _fire)
    monkeypatch.setattr(told, "TELL_SOON_S", 0.0)
    monkeypatch.setattr(told, "_members", lambda agent: _AnyoneManages())
    monkeypatch.setattr(notification_manager, "broadcast_file_updated", _updated)
    _forget_everything()
    world = World(cm, layer, agents, tmp_path, notices, refreshed, _FoldingCalls(monkeypatch))
    yield world
    await world.close()
    _forget_everything()
