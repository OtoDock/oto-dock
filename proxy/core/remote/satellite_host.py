"""What the satellite connection manager's mixins read off ``self``.

``SatelliteConnectionManager`` (``satellite_connection.py``) is assembled
from the grace, admin-alert and file-transfer mixins and, over them, the
``connection/`` ones, which share the manager's state and call its helpers through ``self``. A type checker sees
each mixin alone, so each names this Protocol as its base for the type
checker only (``if TYPE_CHECKING``); at run time the base is ``object``, so
nothing about the class changes.

A new attribute the manager sets, or a manager helper a mixin calls, is
declared here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from core.remote.connection.commands import HeldCommand
    from core.remote.connection.frames import _ManifestJoin
    from core.remote.satellite_connection import SatelliteConnection
    from core.remote.satellite_file_transfer import _FileChangedLane, _PullStream
    from core.remote.satellite_grace import HeldLines
    from core.remote.satellite_link import MachineLinks


class SatelliteManagerHost(Protocol):
    _abort_acked_events: dict[tuple[str, str], asyncio.Event]
    _again: dict[str, HeldCommand]
    _connections: dict[str, SatelliteConnection]
    _fc_global_sem: asyncio.Semaphore
    _fc_lanes: dict[str, _FileChangedLane]
    _grace_sessions: dict[str, dict[str, tuple[asyncio.Queue[Any], str]]]
    _grace_timers: dict[str, asyncio.Task[Any]]
    _grace_turn_seqs: dict[str, dict[str, tuple[str, int]]]
    _held_lines: dict[str, HeldLines]
    _install_locks: dict[str, asyncio.Lock]
    _install_progress_cbs: dict[str, Callable[[dict], Any]]
    _kept_frames: dict[str, list[dict]]
    _last_drop_at: dict[str, float]
    _line_listener: Callable[[str], None] | None
    _links: MachineLinks
    _manifest_pages: dict[str, _ManifestJoin]
    _pending_acks: dict[str, tuple[str, asyncio.Future[Any], SatelliteConnection | None]]
    _pending_pulls: dict[str, _PullStream]
    _pty_grace_timers: dict[str, asyncio.Task[Any]]
    _step_output_cbs: dict[str, Callable[[str], Any]]
    _update_acks: dict[str, asyncio.Future]

    async def send_command(
        self,
        machine_id: str,
        msg: dict,
        *,
        timeout: float = 30.0,
        command_id: str | None = None,
    ) -> dict: ...
    async def send_fire_and_forget(self, machine_id: str, msg: dict) -> None: ...
    def get_clock_offset(self, machine_id: str) -> float | None: ...
    def _dropped_within_window(self, machine_id: str) -> bool: ...
    def _window_end(self, since: float) -> float: ...
    def fail_held_commands(self, machine_id: str) -> int: ...
    async def clock_known(self, machine_id: str, bound: float) -> bool: ...
    async def deregister(self, machine_id: str, expected: SatelliteConnection | None = None) -> None: ...
    def _request_persist(self, machine_id: str, lane: str, value) -> None: ...
    def _maybe_persist_heartbeat(self, conn) -> None: ...
