"""Regression tests for RemoteExecutionLayer.can_resume_session.

Bug being guarded against: clicking Stop on a remote CLI session set
``info.cli_dead = True``, the dashboard's auto-resume path then called
``prepare_resume`` (popping ``_sessions[session_id]``) BEFORE
``can_resume_session``. The old naive ``can_resume_session`` simply
returned ``True`` when ``info`` existed in the dict — and ``False`` when
it didn't. After ``prepare_resume`` popped the entry, ``can_resume_session``
always returned False, the dashboard fell through to the
fresh-session branch, and the user's chat memory was silently wiped.

Two-part fix being tested here:
1. Order in ``ws/dashboard.py``: ``can_resume_session`` is now called
   BEFORE ``prepare_resume`` so the in-memory info is still available
   for the fast path.
2. ``can_resume_session`` no longer trusts in-memory state alone — it
   RPCs the satellite's ``check_session_resumable`` handler to actually
   read the JSONL on disk. Also has a fallback path via
   ``resolve_execution_target`` for when ``_sessions`` is empty (idle
   reap / proxy restart) so the bug can't sneak in through any other
   call site.

Since 1.9.0 the answer is a ``ResumeVerdict``: a machine away, a probe
unanswered or a read the machine could not finish is UNKNOWN (the fresh
branch is irreversible, and the 2026-10-10 stall lost a chat to a timeout
read as "no"); the probe sent stays outstanding across the helper's rounds.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psycopg
import pytest

from core.execution_layer import MachineReach, ResumeVerdict
from core.layers.cli import remote as cli_remote
from core.layers.cli.settle import SettleController
from core.layers.cli.translator import ClaudeCLIEventTranslator
from core.remote.remote_execution import RemoteExecutionLayer, RemoteSessionInfo


@pytest.fixture(autouse=True)
def _nothing_has_their_ids(monkeypatch):
    """The ids these tests take back: nothing here has them, their contexts are there."""
    from core.remote import remote_resume
    monkeypatch.setattr(remote_resume, "may_take_back", lambda sid: True)

def _make_info(
    session_id: str = "sess-1",
    machine_id: str = "m-1",
    execution_path: str = "claude-code-cli",
) -> RemoteSessionInfo:
    translator = ClaudeCLIEventTranslator(session_id)
    settle = SettleController(session_id, 0, translator)
    info = RemoteSessionInfo(
        session_id=session_id,
        machine_id=machine_id,
        agent_name="agent-1",
        execution_path=execution_path,
        event_queue=asyncio.Queue(),
    )
    info.cli_translator = translator
    info.cli_settle = settle
    return info


class _FakeCM:
    """The connection manager's probe surface: ``begin_command`` hands back
    an ack future the adapter waits on; ``answer`` resolves it at once,
    ``None`` leaves it pending (a silent machine)."""

    def __init__(self, *, connected: bool = True, answer: dict | None = None):
        self.connected = connected
        self.answer = answer
        self.conn = object()
        self.sent: list[dict] = []
        self.futures: list[asyncio.Future] = []
        self.forgotten: list[str] = []
        self.dropped_recently = False

    def is_connected(self, machine_id: str) -> bool:
        return self.connected

    def owns_copy(self, machine_id: str) -> bool:
        return False

    def get_connection(self, machine_id: str):
        return self.conn if self.connected else None

    async def begin_command(self, machine_id: str, msg: dict):
        if not self.connected:
            raise RuntimeError("not connected")
        self.sent.append({"machine": machine_id, **msg})
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        if self.answer is not None:
            fut.set_result(dict(self.answer))
        self.futures.append(fut)
        return f"cid-{len(self.sent)}", fut

    def forget_command(self, command_id: str) -> None:
        self.forgotten.append(command_id)

    def machine_dropped_recently(self, machine_id: str) -> bool:
        return self.dropped_recently


def _make_layer(cm: _FakeCM | None = None) -> RemoteExecutionLayer:
    layer = RemoteExecutionLayer.__new__(RemoteExecutionLayer)
    layer._cm = cm if cm is not None else _FakeCM(answer={"resumable": True})
    layer._sessions = {}
    layer._spawning = set()
    return layer


@pytest.fixture(autouse=True)
def _no_outstanding_probes(monkeypatch):
    from core.remote import remote_resume
    cli_remote._probes.clear()
    remote_resume._resume_targets.clear()
    monkeypatch.setattr(cli_remote, "_PROBE_WAIT_S", 0.05)
    yield
    cli_remote._probes.clear()
    remote_resume._resume_targets.clear()


@pytest.mark.asyncio
async def test_can_resume_session_rpcs_satellite_when_info_present():
    """Fast path: info is in _sessions → use its machine_id, RPC the satellite."""
    layer = _make_layer()
    info = _make_info()
    layer._sessions[info.session_id] = info

    result = await layer.can_resume_session(
        info.session_id, agent_name="agent-1", username="alice",
    )

    assert result is ResumeVerdict.RESUMABLE
    assert len(layer._cm.sent) == 1
    payload = layer._cm.sent[0]
    assert payload["machine"] == "m-1"
    assert payload["type"] == "check_session_resumable"
    assert payload["session_id"] == "sess-1"
    assert payload["agent_slug"] == "agent-1"
    assert payload["username"] == "alice"


@pytest.mark.asyncio
async def test_can_resume_session_is_fresh_when_satellite_says_no():
    """``resumable: false`` is the one definite no: the fresh-session branch."""
    layer = _make_layer(_FakeCM(answer={"resumable": False, "reason": "missing"}))
    info = _make_info()
    layer._sessions[info.session_id] = info

    result = await layer.can_resume_session(
        info.session_id, agent_name="agent-1", username="alice",
    )
    assert result is ResumeVerdict.FRESH


@pytest.mark.asyncio
async def test_can_resume_session_falls_back_to_target_resolution():
    """Slow path: _sessions empty (e.g. after prepare_resume or idle reap)
    → derive machine_id from resolve_execution_target. The post-abort
    auto-resume path in ws/dashboard.py reaches this branch when the
    reorder + cache races; the idle-reap path always hits it because the
    reaper already popped _sessions.
    """
    layer = _make_layer()  # _sessions is empty

    with patch("storage.database.get_user_sub_by_username", return_value="user-sub-X"), \
         patch("services.remote.remote_status.resolve_execution_target",
               return_value=("m-2", None)):
        result = await layer.can_resume_session(
            "sess-missing", agent_name="agent-1", username="alice",
        )

    assert result is ResumeVerdict.RESUMABLE
    assert layer._cm.sent[0]["machine"] == "m-2"  # used the resolved target, not _sessions


@pytest.mark.asyncio
async def test_a_local_target_is_answered_by_the_engines_own_layer():
    """If the target resolves to 'local', the session's files are the
    platform's own, whichever host ran it: the engine's local layer reads
    them, and no machine is asked."""
    layer = _make_layer()
    asked: list[tuple] = []

    class _Local:
        async def can_resume_session(self, sid, *, agent_name="", username="", external_home=""):
            asked.append((sid, agent_name, username))
            return ResumeVerdict.RESUMABLE
    with patch("storage.database.get_user_sub_by_username", return_value=None), \
         patch("services.remote.remote_status.resolve_execution_target",
               return_value=("local", None)), \
         patch("core.session.session_manager.get_layer_by_path", return_value=_Local()):
        result = await layer.can_resume_session(
            "sess-x", agent_name="agent-1", username="",
        )
    assert result is ResumeVerdict.RESUMABLE
    assert asked == [("sess-x", "agent-1", "")]
    assert layer._cm.sent == []
    # Its machine reads as the platform's, and no probe is kept for it.
    assert layer.resume_machine_reach("sess-x", agent_name="agent-1") is MachineReach.LOCAL
    assert layer.resume_probe_future("sess-x", agent_name="agent-1") is None


@pytest.mark.asyncio
async def test_a_local_pin_is_never_resolved_again_through_the_agents_target(tmp_path, monkeypatch):
    """A chat pinned ``local`` whose closed session left no record: its files
    are the platform's and the builder resumes it there (a pin is never
    re-resolved), so the engine's own local check answers even when the
    agent's current target is a machine, and no machine is asked."""
    import config as app_config
    from core.session import session_state
    agents = tmp_path / "agents"
    projects = agents / "agent-1" / "users" / "alice" / ".claude" / "projects" / "-users-alice"
    projects.mkdir(parents=True)
    (projects / "sess-c.jsonl").write_text('{"type":"user","message":{"role":"user","content":"hello"}}\n')
    monkeypatch.setattr(app_config, "AGENTS_DIR", agents)
    monkeypatch.setattr(session_state, "placed_on", lambda sid, chat_id="": None)
    cm = _FakeCM(answer={"resumable": False})
    cm.is_compute = lambda mid: False
    layer = _make_layer(cm)
    chat = {"id": "chat-c", "agent": "agent-1", "execution_path": "claude-code-cli",
            "execution_target": "local", "codex_thread_id": ""}
    with patch("storage.database.get_chat_by_session", return_value=chat), \
         patch("storage.database.get_user_sub_by_username", return_value="sub-a"), \
         patch("services.remote.remote_status.resolve_execution_target",
               return_value=("m-1", None)):
        verdict = await layer.can_resume_session("sess-c", agent_name="agent-1", username="alice")
    assert cm.sent == [], [m["machine"] for m in cm.sent]
    assert verdict is ResumeVerdict.RESUMABLE
    assert layer.resume_machine_reach("sess-c", agent_name="agent-1") is MachineReach.LOCAL


@pytest.mark.asyncio
async def test_a_compute_chat_resumes_after_its_session_was_closed(tmp_path, monkeypatch):
    """A compute session's close pops its record and its security index
    entry; the chat's pin is ``local`` and its transcript sits in the shared
    folder. The next turn's resume check must find that transcript through
    the engine's own local check, not answer FRESH from the resolver."""
    import config as app_config
    from core.remote import remote_resume
    from core.session import session_state
    agents = tmp_path / "agents"
    projects = agents / "agent-1" / "users" / "alice" / ".claude" / "projects" / "-users-alice"
    projects.mkdir(parents=True)
    (projects / "sess-compute.jsonl").write_text(
        '{"type":"user","message":{"role":"user","content":"hello"}}\n')
    monkeypatch.setattr(app_config, "AGENTS_DIR", agents)
    monkeypatch.setattr(session_state, "placed_on", lambda sid, chat_id="": None)
    layer = _make_layer()  # no record: the close popped it
    layer._cm.is_compute = lambda mid: False
    chat = {"id": "chat-c", "agent": "agent-1", "execution_path": "claude-code-cli",
            "execution_target": "local", "codex_thread_id": ""}
    with patch("storage.database.get_chat_by_session", return_value=chat), \
         patch("storage.database.get_user_sub_by_username", return_value="sub-a"), \
         patch("services.remote.remote_status.resolve_execution_target",
               return_value=("local", None)):
        result = await layer.can_resume_session("sess-compute", agent_name="agent-1", username="alice")
    assert result is ResumeVerdict.RESUMABLE
    assert layer._cm.sent == []
    # With no transcript the same path answers FRESH, from the same reader.
    (projects / "sess-compute.jsonl").unlink()
    remote_resume._resume_targets.clear()
    with patch("storage.database.get_chat_by_session", return_value=chat), \
         patch("storage.database.get_user_sub_by_username", return_value="sub-a"), \
         patch("services.remote.remote_status.resolve_execution_target",
               return_value=("local", None)):
        assert await layer.can_resume_session(
            "sess-compute", agent_name="agent-1", username="alice") is ResumeVerdict.FRESH


@pytest.mark.asyncio
async def test_a_sessions_own_record_outranks_its_local_pin_only_for_a_connected_compute_machine(monkeypatch):
    """The session's place is read before the chat's pin, but it moves the
    question only to a connected compute machine (its files are the
    platform's own, which it reads); a record naming a paired machine
    leaves the pin to decide, as before."""
    from core.session import session_state
    chat = {"id": "chat-c", "agent": "agent-1", "execution_path": "claude-code-cli",
            "execution_target": "local", "codex_thread_id": ""}
    for on, compute, expected in (("c-1", True, "c-1"), ("m-9", False, "")):
        layer = _make_layer()
        layer._cm.is_compute = lambda mid, _c=compute: _c
        monkeypatch.setattr(session_state, "placed_on", lambda sid, chat_id="", _on=on: _on)
        with patch("storage.database.get_chat_by_session", return_value=chat), \
             patch("storage.database.get_user_sub_by_username", return_value=None), \
             patch("services.remote.remote_status.resolve_execution_target",
                   return_value=("local", None)):
            target = await asyncio.to_thread(layer._resume_target, "sess-r", "agent-1", "alice")
        assert target[0] == expected, (on, compute)


@pytest.mark.asyncio
@pytest.mark.parametrize("row, beside, expected", [
    ({}, True, "fresh"),                                   # a person's chat follows the rule
    ({}, False, "c-2"),                                    # no tool of a local address: asked there
    ({"parent_chat_id": "chat-0"}, True, "c-2"),           # a lane resumes by id: asked there
    ({"id": "task-r1", "source_type": "task"}, True, "c-2"),  # a run's chat too
])
async def test_a_chat_on_another_host_starts_fresh_beside_the_platform_under_the_rule(
        monkeypatch, row, beside, expected):
    """A chat whose record lives on a compute machine on another host is
    asked there while it is connected, unless a tool of its agent reaches a
    local address: its next session is built beside the platform, where the
    record is not, so the answer is FRESH (the history carries the chat
    on). Delegated or task work stays there and is asked there."""
    from core.session import session_state
    from services.remote import remote_status
    monkeypatch.setattr(session_state, "placed_on", lambda sid, chat_id="": None)
    asked: list = []

    def _beside(agent, machines=None):
        asked.append((agent, tuple(machines or ())))
        return beside
    monkeypatch.setattr(remote_status, "keeps_beside", _beside)
    chat = {"id": "chat-c", "agent": "agent-1", "execution_path": "claude-code-cli",
            "execution_target": "local", "codex_thread_id": "", "session_id": "sess-o",
            "compute_machine": "c-2", **row}
    layer = _make_layer()
    layer._cm.is_compute = lambda mid: mid == "c-2"
    layer._cm.owns_copy = lambda mid: mid == "c-2"
    with patch("storage.database.get_chat_by_session", return_value=chat):
        target = await asyncio.to_thread(layer._resume_target, "sess-o", "agent-1", "alice")
    if expected == "fresh":
        assert target is ResumeVerdict.FRESH
    else:
        assert target[0] == expected
    assert asked == [("agent-1", ("c-2",))]


@pytest.mark.asyncio
async def test_a_live_record_on_another_host_follows_the_rule_and_a_store_error_decides_nothing(monkeypatch):
    import psycopg

    from services.remote import remote_status
    layer = _make_layer()
    layer._cm.owns_copy = lambda mid: mid == "c-2"
    info = _make_info(session_id="sess-l", machine_id="c-2")
    layer._sessions[info.session_id] = info
    chat = {"id": "chat-l", "agent": "agent-1", "session_id": "sess-l", "compute_machine": "c-2"}
    monkeypatch.setattr(remote_status, "keeps_beside", lambda agent, machines=None: True)
    with patch("storage.database.get_chat_by_session", return_value=chat):
        assert await asyncio.to_thread(layer._resume_target, "sess-l", "", "") is ResumeVerdict.FRESH

    def _down(agent, machines=None):
        raise psycopg.OperationalError("down")
    monkeypatch.setattr(remote_status, "keeps_beside", _down)
    assert await asyncio.to_thread(layer._resume_target, "sess-l", "", "") is ResumeVerdict.UNKNOWN
    # A machine that works on the platform's folder is not asked about the rule.
    layer._cm.owns_copy = lambda mid: False
    assert (await asyncio.to_thread(layer._resume_target, "sess-l", "", ""))[0] == "c-2"


@pytest.mark.asyncio
async def test_can_resume_session_is_unknown_when_satellite_offline():
    """is_connected=False → no RPC and UNKNOWN: the machine may be back in a
    moment, and a fresh session now would orphan its transcript for good."""
    layer = _make_layer(_FakeCM(connected=False))
    info = _make_info()
    layer._sessions[info.session_id] = info

    result = await layer.can_resume_session(
        info.session_id, agent_name="agent-1", username="alice",
    )
    assert result is ResumeVerdict.UNKNOWN
    assert layer._cm.sent == []


@pytest.mark.asyncio
async def test_can_resume_session_is_unknown_when_the_send_fails():
    layer = _make_layer(_FakeCM())
    info = _make_info()
    layer._sessions[info.session_id] = info

    async def _refused(machine_id, msg):
        raise RuntimeError("Satellite m-1 not connected")

    layer._cm.begin_command = _refused
    result = await layer.can_resume_session(
        info.session_id, agent_name="agent-1", username="alice",
    )
    assert result is ResumeVerdict.UNKNOWN


@pytest.mark.asyncio
async def test_an_unanswered_probe_is_unknown_and_stays_out():
    """A machine connected but silent: UNKNOWN after the wait, and the probe
    stays outstanding, so the helper's next round sends no second frame
    (a slow machine is not asked to read the same transcript five times).
    The answer, when it comes, is read by the next call."""
    cm = _FakeCM(answer=None)
    layer = _make_layer(cm)
    info = _make_info()
    layer._sessions[info.session_id] = info

    assert await layer.can_resume_session(info.session_id, agent_name="agent-1") is ResumeVerdict.UNKNOWN
    assert await layer.can_resume_session(info.session_id, agent_name="agent-1") is ResumeVerdict.UNKNOWN
    assert len(cm.sent) == 1
    assert ("m-1", "sess-1") in cli_remote._probes

    cm.futures[0].set_result({"resumable": True})
    assert await layer.can_resume_session(info.session_id, agent_name="agent-1") is ResumeVerdict.RESUMABLE
    assert len(cm.sent) == 1
    assert ("m-1", "sess-1") not in cli_remote._probes


@pytest.mark.asyncio
async def test_the_kept_probe_is_handed_to_a_watcher_and_forgotten_on_request():
    """A deferred turn's watcher gets the outstanding probe's future through
    the layer (the target the probe resolved, read again from no store);
    ``forget_resume_probe`` drops it and the connection manager's wait. A
    probe of a connection that was replaced is nobody's."""
    cm = _FakeCM(answer=None)
    layer = _make_layer(cm)
    info = _make_info()
    layer._sessions[info.session_id] = info
    assert layer.resume_probe_future(info.session_id, agent_name="agent-1") is None
    assert await layer.can_resume_session(info.session_id, agent_name="agent-1") is ResumeVerdict.UNKNOWN
    future = layer.resume_probe_future(info.session_id, agent_name="agent-1")
    assert future is cm.futures[0] and not future.done()
    layer.forget_resume_probe(info.session_id, agent_name="agent-1")
    assert cm.forgotten == ["cid-1"]
    assert ("m-1", "sess-1") not in cli_remote._probes
    assert layer.resume_probe_future(info.session_id, agent_name="agent-1") is None
    # Outstanding again, then the machine reconnects: the old probe is not
    # handed out (a new connection sends a new one).
    assert await layer.can_resume_session(info.session_id, agent_name="agent-1") is ResumeVerdict.UNKNOWN
    cm.conn = object()
    assert layer.resume_probe_future(info.session_id, agent_name="agent-1") is None


@pytest.mark.asyncio
async def test_a_frame_that_never_left_waits_for_no_ack():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from core.remote.satellite_connection import SatelliteConnectionManager
    mgr = SatelliteConnectionManager()
    mgr._connections["m1"] = SimpleNamespace(enqueue_send=AsyncMock(side_effect=RuntimeError("closed")))
    with pytest.raises(RuntimeError):
        await mgr.begin_command("m1", {"type": "x"})
    assert mgr._pending_acks == {}


@pytest.mark.asyncio
async def test_a_reconnect_sends_a_new_probe_and_forgets_the_old():
    cm = _FakeCM(answer=None)
    layer = _make_layer(cm)
    info = _make_info()
    layer._sessions[info.session_id] = info
    assert await layer.can_resume_session(info.session_id, agent_name="agent-1") is ResumeVerdict.UNKNOWN

    cm.conn = object()   # the machine reconnected
    cm.answer = {"resumable": False, "reason": "missing"}
    assert await layer.can_resume_session(info.session_id, agent_name="agent-1") is ResumeVerdict.FRESH
    assert len(cm.sent) == 2
    assert cm.forgotten == ["cid-1"]


@pytest.mark.asyncio
async def test_a_dropped_machine_fails_the_probe_into_unknown():
    """``deregister`` fails every pending ack: the wait ends UNKNOWN and the
    next call sends anew (on the new connection)."""
    cm = _FakeCM(answer=None)
    layer = _make_layer(cm)
    info = _make_info()
    layer._sessions[info.session_id] = info
    task = asyncio.ensure_future(layer.can_resume_session(info.session_id, agent_name="agent-1"))
    await asyncio.sleep(0)
    cm.futures[0].set_exception(RuntimeError("Satellite m-1 disconnected"))
    assert await task is ResumeVerdict.UNKNOWN
    assert ("m-1", "sess-1") not in cli_remote._probes


@pytest.mark.asyncio
async def test_a_read_the_machine_could_not_finish_is_unknown():
    layer = _make_layer(_FakeCM(answer={"status": "error", "error": "OSError: Cannot allocate memory"}))
    info = _make_info()
    layer._sessions[info.session_id] = info
    assert await layer.can_resume_session(info.session_id, agent_name="agent-1") is ResumeVerdict.UNKNOWN


@pytest.mark.asyncio
async def test_a_store_error_reading_the_chat_is_unknown():
    """A DB blip must not empty the resume handle into a digest."""
    layer = _make_layer()

    def _boom(sid):
        raise psycopg.OperationalError("connection lost")

    with patch("storage.database.get_chat_by_session", _boom):
        result = await layer.can_resume_session("sess-gone", agent_name="agent-1", username="alice")
    assert result is ResumeVerdict.UNKNOWN
    assert layer._cm.sent == []


@pytest.mark.asyncio
async def test_an_offline_target_is_unknown():
    layer = _make_layer()
    with patch("storage.database.get_user_sub_by_username", return_value=None), \
         patch("services.remote.remote_status.resolve_execution_target",
               return_value=("__offline__:m-9", None)):
        result = await layer.can_resume_session("sess-x", agent_name="agent-1", username="")
    assert result is ResumeVerdict.UNKNOWN
    assert layer._cm.sent == []


@pytest.mark.asyncio
async def test_can_resume_session_codex_uses_thread_id_no_rpc():
    """Codex execution path: resume keys on codex_thread_id (the Codex CLI
    itself reads .codex/sessions/<thread>.jsonl at spawn time). No RPC."""
    layer = _make_layer()
    info = _make_info(execution_path="codex-cli")
    info.resume_handle = "thr-123"
    layer._sessions[info.session_id] = info

    result = await layer.can_resume_session(
        info.session_id, agent_name="agent-1", username="alice",
    )
    assert result is ResumeVerdict.RESUMABLE
    assert layer._cm.sent == []


@pytest.mark.asyncio
async def test_can_resume_session_codex_without_thread_id_is_fresh():
    """Codex with no thread_id captured yet → not resumable."""
    layer = _make_layer()
    info = _make_info(execution_path="codex-cli")
    info.resume_handle = ""
    layer._sessions[info.session_id] = info

    result = await layer.can_resume_session(info.session_id)
    assert result is ResumeVerdict.FRESH
    assert layer._cm.sent == []


def test_a_verdict_is_never_a_bool():
    """A call site that still reads the answer as a bool fails at its first
    run instead of resuming fresh on a slow machine."""
    for verdict in ResumeVerdict:
        with pytest.raises(TypeError):
            bool(verdict)


class TestResumeMachineReach:
    def test_connected(self):
        layer = _make_layer(_FakeCM())
        info = _make_info()
        layer._sessions[info.session_id] = info
        assert layer.resume_machine_reach(info.session_id) is MachineReach.CONNECTED

    def test_dropped_a_moment_ago_is_worth_a_wait(self):
        cm = _FakeCM(connected=False)
        cm.dropped_recently = True
        layer = _make_layer(cm)
        info = _make_info()
        layer._sessions[info.session_id] = info
        assert layer.resume_machine_reach(info.session_id) is MachineReach.AWAY_RECENT

    def test_away_past_the_grace(self):
        layer = _make_layer(_FakeCM(connected=False))
        info = _make_info()
        layer._sessions[info.session_id] = info
        assert layer.resume_machine_reach(info.session_id) is MachineReach.AWAY

    def test_a_local_target_is_the_platforms(self):
        layer = _make_layer()
        with patch("storage.database.get_user_sub_by_username", return_value=None), \
             patch("services.remote.remote_status.resolve_execution_target",
                   return_value=("local", None)):
            assert layer.resume_machine_reach("sess-x", agent_name="agent-1") is MachineReach.LOCAL

    def test_a_store_error_reads_as_away(self):
        layer = _make_layer()

        def _boom(sid):
            raise psycopg.OperationalError("connection lost")

        with patch("storage.database.get_chat_by_session", _boom):
            assert layer.resume_machine_reach("sess-x", agent_name="agent-1") is MachineReach.AWAY


# --- _resume_username_for_chat (ws/dashboard_session_rules.py) ---------------
#
# The username handed to can_resume_session decides WHICH .claude/ dir the
# check probes (users/<u>/ vs the shared workspace/). A Shared-only agent's
# human chats mount the agent scope — the JSONL lives under workspace/.claude —
# so passing the viewer's username made the check probe a dir that doesn't
# exist and refuse EVERY resume: each re-warm (satellite restart, proxy
# restart, idle reap) silently rotated the chat to a fresh, context-less
# session. Task chats had the same bug fixed earlier via resolve_task_identity;
# these tests pin down all four identity branches.


def test_resume_username_regular_chat_per_user_agent(monkeypatch):
    """Per-user agent: the viewer's dir holds the session file."""
    import ws.dashboard as dashboard
    monkeypatch.setattr(dashboard._vis, "is_shared_only", lambda name: False)
    assert dashboard._resume_username_for_chat("chat-1", "agent-1", "alice") == "alice"


def test_resume_username_regular_chat_shared_only_agent(monkeypatch):
    """Shared-only agent: human chats mount the agent scope → ''."""
    import ws.dashboard as dashboard
    monkeypatch.setattr(
        dashboard._vis, "is_shared_only", lambda name: name == "shared-bot",
    )
    assert dashboard._resume_username_for_chat("chat-1", "shared-bot", "alice") == ""


def test_resume_username_task_chat_agent_scope(monkeypatch):
    """Agent-scope task: the run's identity (no user dir) wins over the viewer."""
    import ws.dashboard as dashboard
    from ws import dashboard_session_rules
    monkeypatch.setattr(
        dashboard.task_store, "get_run",
        lambda run_id: {"scope": "agent", "created_by": "sub-1"},
    )
    monkeypatch.setattr(
        dashboard_session_rules, "resolve_task_identity",
        lambda agent, scope, created_by, **kw: SimpleNamespace(username=""),
    )
    assert dashboard._resume_username_for_chat("task-r1", "agent-1", "alice") == ""


def test_resume_username_task_chat_user_scope(monkeypatch):
    """User-scope task: the CREATOR's dir, not the viewer's."""
    import ws.dashboard as dashboard
    from ws import dashboard_session_rules
    monkeypatch.setattr(
        dashboard.task_store, "get_run",
        lambda run_id: {"scope": "user", "created_by": "sub-bob"},
    )
    monkeypatch.setattr(
        dashboard_session_rules, "resolve_task_identity",
        lambda agent, scope, created_by, **kw: SimpleNamespace(username="bob"),
    )
    assert dashboard._resume_username_for_chat("task-r1", "agent-1", "alice") == "bob"


# ---------------------------------------------------------------------------
# Resume affinity: the layer used for liveness/resume checks must be resolved
# from the chat's PINNED execution_target, never re-resolved from the agent's
# current default. Regression: an agent retargeted local↔remote between
# sessions made the dashboard consult the wrong machine about the old session
# — a live local session read dead, an on-disk resume was refused, and the
# chat lost its context to a fresh reseeded spawn.
# ---------------------------------------------------------------------------


def test_get_execution_layer_pinned_local_wins_over_remote_agent_default(monkeypatch):
    """Pin 'local' is answered for the platform's place even when the agent's
    default target is remote, and never re-resolved: the layer of the compute
    machine the chat's session was built on, and with no compute placement
    the refusal (the platform runs no session itself), never the agent's
    default machine."""
    from core import placement
    from core.session import session_manager as sm
    from tests._compute import placed
    monkeypatch.setattr(
        sm.agent_store, "get_agent",
        lambda name: {"execution_path": "claude-code-cli"},
    )
    from services.remote import remote_status
    def _boom(*a, **k):
        raise AssertionError("pinned call must not re-resolve the target")
    monkeypatch.setattr(remote_status, "resolve_execution_target", _boom)
    sentinel = MagicMock()
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: sentinel)
    layer = sm.get_execution_layer(
        "agent-1", user_sub="sub-1", execution_target="local", placement_built=placed(),
    )
    assert layer is sentinel
    with pytest.raises(placement.NoComputeMachine) as refused:
        sm.get_execution_layer(
            "agent-1", user_sub="sub-1", execution_target="local",
        )
    assert str(refused.value) == placement.NO_COMPUTE_SENTENCE


def test_get_execution_layer_pinned_remote_wins_over_local_agent_default(monkeypatch):
    """Pin a machine id → remote layer even when the agent now resolves local."""
    from core.session import session_manager as sm
    monkeypatch.setattr(
        sm.agent_store, "get_agent",
        lambda name: {"execution_path": "claude-code-cli"},
    )
    from services.remote import remote_status
    from storage import remote_store
    monkeypatch.setattr(
        remote_status, "resolve_execution_target",
        lambda *a, **k: ("local", ""),
    )
    monkeypatch.setattr(
        remote_store, "get_remote_machine",
        lambda mid: {"pairing_scope": "admin", "registered_by": "sub-a"},
    )
    sentinel = MagicMock()
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: sentinel)
    layer = sm.get_execution_layer(
        "agent-1", user_sub="sub-1", execution_target="m-remote-1",
    )
    assert layer is sentinel


# ---------------------------------------------------------------------------
# Restart fallback must consult the CHAT ROW: a remote CODEX chat resumes by
# thread id and must never be probed through check_session_resumable (a
# .claude JSONL read that always fails for codex). Regression: after a proxy
# restart, every remote codex resume was refused and the chat silently
# reseeded from DB history.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_can_resume_codex_after_restart_uses_chat_row_thread_id():
    layer = _make_layer()  # _sessions empty (proxy restarted)
    with patch("storage.database.get_chat_by_session", return_value={
        "execution_path": "codex-cli",
        "codex_thread_id": "thread-123",
        "execution_target": "m-win",
    }):
        result = await layer.can_resume_session(
            "sess-codex", agent_name="pa", username="alice",
        )
    assert result is ResumeVerdict.RESUMABLE
    assert layer._cm.sent == []  # codex never RPCs the JSONL read


@pytest.mark.asyncio
async def test_can_resume_codex_after_restart_without_thread_id_refuses():
    layer = _make_layer()
    with patch("storage.database.get_chat_by_session", return_value={
        "execution_path": "codex-cli",
        "codex_thread_id": "",
        "execution_target": "m-win",
    }):
        result = await layer.can_resume_session(
            "sess-codex", agent_name="pa", username="alice",
        )
    assert result is ResumeVerdict.FRESH
    assert layer._cm.sent == []


@pytest.mark.asyncio
async def test_can_resume_claude_after_restart_rpcs_the_pinned_machine():
    """A Claude chat row with a pinned machine RPCs THAT machine — not
    whatever the agent's target resolves to today."""
    layer = _make_layer()
    with patch("storage.database.get_chat_by_session", return_value={
        "execution_path": "claude-code-cli",
        "codex_thread_id": "",
        "execution_target": "m-pinned",
    }), patch("services.remote.remote_status.resolve_execution_target",
              side_effect=AssertionError("must not re-resolve when pinned")):
        result = await layer.can_resume_session(
            "sess-claude", agent_name="pa", username="alice",
        )
    assert result is ResumeVerdict.RESUMABLE
    assert layer._cm.sent[0]["machine"] == "m-pinned"


class _AdoptCM(_FakeCM):
    """The surface ``adopt_session`` reads: a queue per session, a port and
    a fire-and-forget send."""

    def __init__(self):
        super().__init__()
        self.queues: dict[str, asyncio.Queue] = {}
        self.fired: list[dict] = []

    def create_session_queue(self, machine_id, session_id, execution_path, maxsize=0):
        q = self.queues[session_id] = asyncio.Queue(maxsize=maxsize)
        return q

    def is_compute(self, machine_id):
        return False

    def shares_folders(self, machine_id):
        return False

    def tunnel_port(self, machine_id):
        return 18000

    async def send_fire_and_forget(self, machine_id, msg):
        self.fired.append(msg)


@pytest.mark.asyncio
async def test_the_engines_state_is_built_after_the_replays_begin_marker(monkeypatch):
    """The Codex router is the queue's sole consumer: built before the
    marker it would take the marker itself. The adoption reads the marker
    from the raw queue, then builds the engine's state with the turn
    marked active, then streams."""
    from core.events.common_events import DONE, CommonEvent
    from core.remote import remote_resume
    cm = _AdoptCM()
    layer = _make_layer(cm)
    order: list[str] = []
    seen = {}

    class _Adapter:
        def adopt_state(self, info, cm_):
            order.append("adopt_state")
            seen["turn_active"] = info.turn_active
            seen["queue_size"] = info.event_queue.qsize()

        async def stream_turn(self, info, cm_):
            order.append("stream")
            # Its binding is restored by now: no longer on its way to it.
            seen["on_its_way"] = bool(satellite_link._adopting.get("m-1"))
            yield CommonEvent(type=DONE)

    from core.remote import satellite_link
    monkeypatch.setattr(satellite_link, "_adopting", {})
    satellite_link.adoption_begins("m-1", "s-codex")
    monkeypatch.setattr(layer, "_adapter", lambda info: _Adapter())
    monkeypatch.setattr(layer, "_adoptable", lambda sid, path, idle=False: True)
    monkeypatch.setattr(remote_resume, "_record_session_use", lambda *a, **k: None)
    monkeypatch.setattr(layer, "_restore_adopted_credentials", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(layer, "_reprovision_gateway", staticmethod(_noop))

    async def feed():
        q = cm.queues["s-codex"]
        await q.put({"type": "_resume_replay_begin", "truncated": False})
        await q.put({"method": "item/started", "params": {}})
    events = []
    task = asyncio.ensure_future(feed())
    async for ev in layer.adopt_session(
            machine_id="m-1", session_id="s-codex", agent_name="pa", execution_path="codex-cli",
            command_id="cmd-1", resume_handle="thread-3", model="gpt-6.1-sol",
            used_mcps=("memory",), client_type="dashboard"):
        events.append(ev.type)
    await task
    assert order == ["adopt_state", "stream"]
    # The marker was taken, the event waits.
    assert seen == {"turn_active": True, "queue_size": 1, "on_its_way": False}
    info = layer._sessions["s-codex"]
    assert (info.resume_handle, info.model, info.used_mcps) == ("thread-3", "gpt-6.1-sol", {"memory"})
    assert cm.fired == [{"type": "resume_session_stream", "session_id": "s-codex"}]
    assert events[0] == remote_resume.REPLAY_BEGIN and events[-1] == DONE


@pytest.mark.asyncio
async def test_a_turn_taken_back_mid_run_registers_the_kept_background_work_again(monkeypatch):
    """The stop kept a session's running job and left its turn running: the
    take-back of that turn registers the job again before the turn streams,
    as an idle take-back does."""
    from core.events import bg_command_state
    from core.events.common_events import DONE, CommonEvent
    from core.remote import remote_resume
    from core.session import session_state
    cm = _AdoptCM()
    layer = _make_layer(cm)
    seen = {}

    class _Adapter:
        def adopt_state(self, info, cm_):
            return None

        async def stream_turn(self, info, cm_):
            seen["pending"] = bg_command_state.get_bg_command_registry("s-mid").pending_count
            yield CommonEvent(type=DONE)

    from core.remote import satellite_link
    monkeypatch.setattr(satellite_link, "_adopting", {})
    monkeypatch.setattr(layer, "_adapter", lambda info: _Adapter())
    monkeypatch.setattr(layer, "_adoptable", lambda sid, path, idle=False: True)
    monkeypatch.setattr(remote_resume, "_record_session_use", lambda *a, **k: None)
    monkeypatch.setattr(layer, "_restore_adopted_credentials", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(layer, "_reprovision_gateway", staticmethod(_noop))
    monkeypatch.setattr(session_state, "_save_sessions", lambda: None)
    session_state.keep_background("s-mid", [{"task_id": "t-1", "tool_use_id": "tu-1", "label": "npm test",
                                             "chat_id": "c-mid"}])

    async def feed():
        await cm.queues["s-mid"].put({"type": "_resume_replay_begin", "truncated": False})
    task = asyncio.ensure_future(feed())
    try:
        async for _ev in layer.adopt_session(
                machine_id="m-1", session_id="s-mid", agent_name="pa", execution_path="claude-code-cli",
                command_id="cmd-1", client_type="dashboard"):
            pass
        await task
    finally:
        bg_command_state._bg_command_registries.pop("s-mid", None)
        session_state._sessions.pop("s-mid", None)
    assert seen == {"pending": 1}


async def _noop(*a, **k):
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("closing", [False, True])
async def test_an_adoption_asks_after_a_close_and_inserts_with_nothing_between(monkeypatch, closing):
    """Whether its id is taken is asked once a close of the id is over, and
    nothing else runs between that answer and the record's insert."""
    import contextlib

    from core.events.common_events import DONE, CommonEvent
    from core.remote import remote_resume, satellite_link
    from core.session import session_closing
    cm = _AdoptCM()
    layer = _make_layer(cm)
    seen: list[bool] = []

    def _ask(sid):
        asyncio.get_running_loop().call_soon(lambda: seen.append(sid in layer._sessions))
        return True

    class _Adapter:
        def adopt_state(self, info, cm_):
            pass

        async def stream_turn(self, info, cm_):
            yield CommonEvent(type=DONE)
    monkeypatch.setattr(remote_resume, "may_take_back", _ask)
    monkeypatch.setattr(satellite_link, "_adopting", {})
    monkeypatch.setattr(layer, "_adapter", lambda info: _Adapter())
    monkeypatch.setattr(layer, "_adoptable", lambda sid, path, idle=False: True)
    monkeypatch.setattr(remote_resume, "_record_session_use", lambda *a, **k: None)
    monkeypatch.setattr(layer, "_restore_adopted_credentials", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(layer, "_reprovision_gateway", staticmethod(_noop))

    async def adopt():
        return [ev.type async for ev in layer.adopt_session(
            machine_id="m-1", session_id="s-ask", agent_name="pa", execution_path="codex-cli",
            command_id="cmd-1", resume_handle="thread-3", client_type="dashboard")]

    made = cm.create_session_queue

    def _queue(*a, **kw):
        q = made(*a, **kw)
        q.put_nowait({"type": "_resume_replay_begin", "truncated": False})     # the machine's replay
        return q
    monkeypatch.setattr(cm, "create_session_queue", _queue)
    with session_closing.closing("s-ask") if closing else contextlib.nullcontext():
        task = asyncio.create_task(adopt())
        for _ in range(5):
            await asyncio.sleep(0)
        if closing:
            assert seen == [] and "s-ask" not in layer._sessions
    assert (await asyncio.wait_for(task, 5))[-1] == DONE
    assert seen == [True]


def test_the_codex_adapter_registers_a_main_consumer_for_a_replayed_turn_only():
    from core.background import spawn as real_spawn
    from core.layers.codex.remote import CodexRemoteAdapter, CodexRemoteState

    async def run():
        adapter = CodexRemoteAdapter(SimpleNamespace())
        cm = SimpleNamespace()

        def _drop(coro, **k):
            # The control requests are dropped; the router starts as it does.
            if k.get("owner") != "remote":
                return real_spawn(coro, **k)
            coro.close()
            return None
        with patch("core.layers.codex.remote.spawn", _drop), \
                patch("core.layers.codex.remote._server_to_manifest_name", lambda: {}):
            live = _make_info("s-live", execution_path="codex-cli")
            live.turn_active = True
            adapter.adopt_state(live, cm)
            idle = _make_info("s-idle", execution_path="codex-cli")
            adapter.adopt_state(idle, cm)
        try:
            assert isinstance(live.engine_state, CodexRemoteState)
            assert live.engine_state.default_consumer is not None
            assert idle.engine_state.default_consumer is None
        finally:
            for info in (live, idle):
                info.engine_state.router_task.cancel()
    asyncio.run(run())


@pytest.mark.asyncio
async def test_a_replayed_codex_turn_streams_through_the_real_router_to_its_end(monkeypatch):
    """A Codex turn the machine kept across a restart: the real adapter
    builds its state after the replay's begin marker, its router feeds the
    main thread's replayed notifications to the turn, and the turn ends on
    the replayed ``turn/completed`` with the text it carried."""
    from core.events.common_events import DONE, TEXT
    from core.remote import remote_resume
    cm = _AdoptCM()
    layer = _make_layer(cm)
    monkeypatch.setattr(layer, "_adoptable", lambda sid, path, idle=False: True)
    monkeypatch.setattr(remote_resume, "_record_session_use", lambda *a, **k: None)
    monkeypatch.setattr(layer, "_restore_adopted_credentials", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(layer, "_reprovision_gateway", staticmethod(_noop))
    monkeypatch.setattr("core.layers.codex.remote._server_to_manifest_name", lambda: {})

    async def feed():
        q = cm.queues["s-replay"]
        await q.put({"type": "_resume_replay_begin", "truncated": False})
        await q.put({"method": "turn/started", "params": {"threadId": "thread-7", "turn": {"id": "t1"}}})
        await q.put({"method": "item/agentMessage/delta",
                     "params": {"threadId": "thread-7", "itemId": "m1", "delta": "Kept across the restart."}})
        await q.put({"method": "turn/completed",
                     "params": {"threadId": "thread-7", "turn": {"id": "t1", "status": "completed"}}})
    task = asyncio.ensure_future(feed())
    events = []
    try:
        async for ev in layer.adopt_session(
                machine_id="m-1", session_id="s-replay", agent_name="pa", execution_path="codex-cli",
                command_id="cmd-1", resume_handle="thread-7", model="gpt-6.1-sol", client_type="dashboard"):
            events.append(ev)
            if len(events) > 50:
                break
    finally:
        await task
        info = layer._sessions.get("s-replay")
        if info is not None and info.engine_state is not None and info.engine_state.router_task:
            info.engine_state.router_task.cancel()
    types = [ev.type for ev in events]
    assert types[0] == remote_resume.REPLAY_BEGIN and types[-1] == DONE
    text = "".join(ev.data.get("content", "") for ev in events if ev.type == TEXT)
    assert text == "Kept across the restart."
