"""A command the platform may send twice runs once (``transport/run_once.py``).

The platform holds a start, a message, a terminal's open and a steer at a
drop and sends the same frame, with the same id, when this process signs in
again. The program runs each id once and answers a repeat with its first
answer, first on its lane; while the first still runs it answers nothing.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from satellite.sessions import alive_report
from satellite.transport import run_once, ws_client


def test_an_id_runs_once_and_its_answer_is_kept():
    seen = run_once.RunOnce()
    assert seen.first("send_message", "c-1") is True
    assert seen.first("send_message", "c-1") is False
    assert seen.answer("c-1") is None
    seen.note({"type": "ack", "command_id": "c-1", "status": "ok"})
    assert seen.answer("c-1") == {"type": "ack", "command_id": "c-1", "status": "ok"}
    seen.note({"type": "ack", "command_id": "c-1", "status": "error"})
    assert seen.answer("c-1")["status"] == "ok"


@pytest.mark.parametrize("kind", sorted(run_once.KINDS))
def test_each_kind_the_platform_sends_again_runs_once(kind):
    seen = run_once.RunOnce()
    assert seen.first(kind, "c-1") and not seen.first(kind, "c-1")


def test_another_kind_or_a_frame_with_no_id_runs_each_time():
    seen = run_once.RunOnce()
    assert all(seen.first("file_stat", "c-1") for _ in range(3))
    assert all(seen.first("send_message", cid) for cid in (None, "", 7))
    seen.note({"type": "ack", "command_id": "c-1", "status": "ok"})
    assert seen.answer("c-1") is None


def test_an_id_is_remembered_for_its_time_and_up_to_its_number(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(run_once.time, "monotonic", lambda: now[0])
    seen = run_once.RunOnce(keep_s=10.0, most=3)
    for cid in ("a", "b", "c", "d"):
        assert seen.first("send_message", cid)
    assert seen.first("send_message", "a") is True       # the oldest went past the number
    assert seen.first("send_message", "d") is False
    now[0] += 11.0
    assert seen.first("send_message", "d") is True       # past its time


def _client(sm) -> ws_client.SatelliteWSClient:
    c = ws_client.SatelliteWSClient(SimpleNamespace(machine_id="m-1", machine_secret="s"), sm)
    c._authenticated = True
    return c


class _Commands:
    """The session manager's handlers of the four kinds: each run noted, its
    answer through the client after ``gate``."""

    def __init__(self):
        self.ran: list[str] = []
        self.gate = asyncio.Event()
        self.gate.set()

    async def _run(self, msg, client):
        self.ran.append(msg["command_id"])
        await self.gate.wait()
        await client.enqueue_send({"type": "ack", "command_id": msg["command_id"], "status": "ok"})

    start_session = send_message = pty_open = steer_turn = _run


async def _settle():
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(run_once.KINDS))
async def test_a_command_sent_again_is_answered_again_not_run(kind):
    sm = _Commands()
    c = _client(sm)
    frame = {"type": kind, "command_id": "c-1", "session_id": "s-1"}
    await c._dispatch_frame(kind, dict(frame))
    await _settle()
    await c._dispatch_frame(kind, dict(frame))
    await _settle()
    assert sm.ran == ["c-1"]
    queued = [c._send_queue.get_nowait() for _ in range(c._send_queue.qsize())]
    assert [(f["type"], f["command_id"]) for f in queued] == [("ack", "c-1"), ("ack", "c-1")]


@pytest.mark.asyncio
async def test_a_command_sent_again_while_it_runs_is_answered_once_at_its_end():
    sm = _Commands()
    sm.gate.clear()
    c = _client(sm)
    frame = {"type": "send_message", "command_id": "c-1", "session_id": "s-1"}
    await c._dispatch_frame("send_message", dict(frame))
    await _settle()
    await c._dispatch_frame("send_message", dict(frame))
    await _settle()
    assert sm.ran == ["c-1"] and c._send_queue.empty()
    sm.gate.set()
    await _settle()
    assert [f["command_id"] for f in [c._send_queue.get_nowait()]] == ["c-1"] and c._send_queue.empty()


class _AuthWS:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def recv(self) -> str:
        return json.dumps({"type": "auth_result", "status": "rejected", "reason": "invalid_credentials"})


class _Detects:
    pty_sessions: dict = {}
    sessions: dict = {}

    def detect_capabilities(self) -> dict:
        return {"os": "linux"}


@pytest.mark.asyncio
async def test_the_sign_in_says_the_program_runs_an_id_once_with_its_process_id():
    c = _client(_Detects())
    c._ws = _AuthWS()
    with pytest.raises(ConnectionError, match="Auth rejected"):
        await c._authenticate()
    caps = c._ws.sent[0]["capabilities"]
    assert caps["runs_once"] == alive_report._BOOT and 0 < len(caps["runs_once"]) <= 64


@pytest.mark.asyncio
async def test_a_platform_that_sends_nothing_again_meets_the_program_as_before():
    """A platform that never sends a command again (one of 2.0): every
    command it sends, each with its own id, runs once and is answered once,
    and a frame of another kind is not remembered."""
    sm = _Commands()
    c = _client(sm)
    for n, kind in enumerate(sorted(run_once.KINDS)):
        await c._dispatch_frame(kind, {"type": kind, "command_id": f"c-{n}", "session_id": "s-1"})
    await _settle()
    assert sm.ran == [f"c-{n}" for n in range(len(run_once.KINDS))]
    assert c._send_queue.qsize() == len(run_once.KINDS)
