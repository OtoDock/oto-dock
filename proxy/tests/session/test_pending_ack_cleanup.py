"""Tests for pending-ack cleanup on satellite deregister."""

import asyncio

import pytest


@pytest.mark.asyncio
async def test_a_drop_fails_every_wait_but_the_four_kinds():
    """When a satellite disconnects, its waits fail at once instead of timing
    out, but a start, a message, a terminal's open and a steer to a program
    that runs a command id once: those wait for its return. Another
    machine's waits are left alone."""
    from unittest.mock import AsyncMock, patch

    from core.remote.satellite_connection import SatelliteConnectionManager

    class _WS:
        async def send_text(self, text):
            pass

        async def close(self, code=1000, reason=""):
            pass

    cm = SatelliteConnectionManager()
    with patch("storage.remote_store.update_machine_status"), \
         patch("storage.remote_store.update_machine_capabilities"), \
         patch("storage.remote_store.get_remote_machine", return_value=None), \
         patch("services.engines.token_fanout.machine_signed_in", new=AsyncMock()):
        await cm.register("machine-a", _WS(), {"runs_once": "boot-a"})
        await cm.register("machine-b", _WS(), {})
        waits = {kind: asyncio.create_task(cm.send_command("machine-a", {"type": kind}, timeout=30))
                 for kind in ("start_session", "send_message", "pty_open", "steer_turn", "codex_steer",
                              "file_stat", "close_session")}
        other = asyncio.create_task(cm.send_command("machine-b", {"type": "send_message"}, timeout=30))
        await asyncio.sleep(0.05)

        await cm.deregister("machine-a")
        await asyncio.sleep(0)

        for kind in ("file_stat", "close_session"):
            with pytest.raises(RuntimeError, match="disconnected"):
                await waits[kind]
        assert not any(waits[kind].done()
                       for kind in ("start_session", "send_message", "pty_open", "steer_turn", "codex_steer"))
        assert not other.done()
        for task in [*waits.values(), other]:
            task.cancel()
        await asyncio.gather(*waits.values(), other, return_exceptions=True)
        for timer in cm._grace_timers.values():
            timer.cancel()


@pytest.mark.asyncio
async def test_deregister_no_machine_is_noop():
    """Deregistering an unknown machine doesn't raise or break state."""
    from core.remote.satellite_connection import SatelliteConnectionManager
    cm = SatelliteConnectionManager()
    await cm.deregister("never-seen")
    assert "never-seen" not in cm._connections
