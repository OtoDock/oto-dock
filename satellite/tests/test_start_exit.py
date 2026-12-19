"""A start and this machine's credential exit: a start that names the exit
is refused before anything runs while the exit takes no connection, and a
start of an id whose close still runs opens its door after that close, so
the old close never drops it. The stand-in session and engine are
``TestACloseInFlightHoldsTheNextStart``'s."""

import asyncio

import pytest

from satellite.config import SatelliteConfig
from satellite.sessions.session_manager import SessionManager
from satellite.tests.test_session_manager import (
    TestACloseInFlightHoldsTheNextStart as _Held,
    _CapturingWS,
)


@pytest.fixture
def sat_config(tmp_path):
    return SatelliteConfig(
        machine_id="test-machine",
        machine_secret="test-secret",
        platform_url="ws://localhost:8400/v1/satellite",
        agents_dir=tmp_path / "agents",
        mcps_dir=tmp_path / "mcps",
    )


class TestTheExitAtAStart:
    SID = _Held.SID
    _Session = _Held._Session
    _engine = _Held._engine

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["headless", "terminal"])
    async def test_the_exit_door_a_start_opened_behind_its_close_stands(self, sat_config, monkeypatch, kind):
        """A chat recycled under its id (a shared chat whose sender changed):
        the old close drops the door by the id, and the new start, which
        waits for that close, opens its own after it. The new door stands."""
        from types import SimpleNamespace

        from satellite.sessions import credential_exit as cx
        monkeypatch.setattr(cx, "_state", cx._State())
        monkeypatch.setattr(cx, "_ensure_authority", lambda: None)
        cx._state.relay = SimpleNamespace(port=1)

        async def answers():
            return True
        monkeypatch.setattr(cx, "answering", answers)

        class _Doored(self._Session):
            def __init__(self, sid, agent_dir, config, sat_config, ws=None, rows=24, cols=80):
                super().__init__(sid, agent_dir, config, sat_config, ws, rows, cols)
                self.sid, self.config = sid, config

            async def start(self):
                await super().start()
                cx.start(self.sid, self.config)

            async def close(self):
                await super().close()
                cx.stop(self.sid)
        monkeypatch.setattr(self, "_Session", _Doored)
        self._engine(monkeypatch)
        sm = SessionManager(sat_config)
        old = _Doored(self.SID, sat_config.agents_dir / "pa", {"exit": {"secret": "old", "token_hash": "h"}},
                      sat_config)
        await old.start()
        ws = _CapturingWS()
        new = {"session_id": self.SID, "command_id": "c", "agent_slug": "pa", "execution_path": "claude-code-cli",
               "config": {"exit": {"secret": "new", "token_hash": "h"}}}
        if kind == "terminal":
            sm.pty_sessions[self.SID] = old
            closing = asyncio.create_task(sm.pty_close({"session_id": self.SID}))
            await asyncio.sleep(0)
            await sm.pty_open(new, ws)
        else:
            sm.sessions[self.SID] = old
            closing = asyncio.create_task(sm.close_session({"session_id": self.SID, "command_id": "x"},
                                                           _CapturingWS()))
            await asyncio.sleep(0)
            await sm.start_session(new, ws)
        await closing
        assert cx._state.doors[self.SID].secret == "new"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["headless", "terminal"])
    async def test_a_start_naming_a_silent_exit_is_refused_before_anything_runs(
            self, sat_config, monkeypatch, kind):
        from satellite.sessions import credential_exit as cx
        made: list[str] = []

        class _Counted(self._Session):
            async def start(self):
                made.append("start")
        monkeypatch.setattr(self, "_Session", _Counted)
        self._engine(monkeypatch)

        async def silent():
            return False
        monkeypatch.setattr(cx, "answering", silent)
        sm = SessionManager(sat_config)
        ws = _CapturingWS()
        msg = {"session_id": self.SID, "command_id": "c", "agent_slug": "pa", "execution_path": "claude-code-cli",
               "config": {"exit": {"secret": "s", "token_hash": "h"}}}
        await (sm.pty_open(msg, ws) if kind == "terminal" else sm.start_session(msg, ws))
        assert ws.sent[-1]["status"] == "error" and ws.sent[-1]["reason"] == "exit_silent"
        assert made == [] and self.SID not in sm.sessions and self.SID not in sm.pty_sessions
