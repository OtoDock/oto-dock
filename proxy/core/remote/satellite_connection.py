"""Satellite connection manager — tracks connected satellite daemons.

Each satellite maintains a persistent WebSocket connection to the proxy.
The SatelliteConnectionManager routes commands to the correct satellite
and manages per-session event queues for RemoteExecutionLayer consumption.
"""

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from fastapi import WebSocket

from auth import roles
from core import placement
from core.background import CANCEL, FINISH, spawn
from core.remote import satellite_link, tunnel_state
from core.remote.connection.commands import HeldCommand
from core.remote.connection.frames import (  # noqa: F401
    ENGINE_GONE_REASONS,
    TURN_END_REASONS,
    SatelliteFramesMixin,
    _ManifestJoin,
    turn_end_of,
)
from core.remote.connection.machine_socket import (  # noqa: F401
    ROOM_BYTES,
    CreditFailed,
    SatelliteConnection,
    _BulkCredit,
    _frame_cost,
    _iso_now,
    _XferToken,
)
from core.remote.connection.machines import (
    _note_memory,
    note_clock,
)

logger = logging.getLogger("otodock.satellite")

#: The word a compute machine beside the platform claims for a tools folder
#: of its own (``compute_tools``).
_TOOLS_OWN = "own"


# How long an admin-paired satellite must be CONTINUOUSLY unreachable
# before we fire the "offline" notification to admins. This grace window
# is the whole anti-noise mechanism: proxy restarts, satellite
# auto-updates, and brief network blips all reconnect within seconds (the
# satellite's reconnect backoff caps at 60s), so they never cross this
# threshold and never notify. Only a genuine sustained outage — a machine
# that FAILS to reconnect — reaches admins, and exactly once thanks to the
# persisted `offline_alerted` flag. Evaluated every heartbeat-monitor tick
# (30s), so detection lands within grace + ~30s. Because the decision is
# derived from persisted state (`last_seen` + `offline_alerted`) rather
# than in-memory connect/disconnect edges, it is fully restart-safe.
_OFFLINE_ALERT_GRACE_S = 120.0

# WS-drop resilience: when a satellite WS drops, its
# in-flight session event queues are HELD for this many seconds instead of
# being terminated immediately. A reconnect within the window re-adopts them
# (the satellite keeps the CLI/Codex process alive + buffers/replays its
# outbound events), so the turn continues seamlessly. On expiry the held
# sessions are terminated with a visible ⚠-incomplete marker. Keep it BELOW
# the Codex per-turn 300s read timeout (else the producer self-aborts first);
# it is independent of the dashboard reap (session_idle_seconds returns None
# while a session is held → a refresh mid-grace shows "reconnecting", no reap).
_GRACE_WINDOW_S = 90.0

# The heartbeat monitor: how often it looks, and how long a machine may stay
# silent (satellites send a heartbeat every 20 s).
_MONITOR_TICK_S = 15.0
_SILENT_DROP_S = 75.0


# Heartbeat persistence cadence. The heartbeat handler refreshes the in-memory
# ``last_heartbeat`` / ``last_seen_iso`` on EVERY heartbeat (20 s) but hands a
# ``last_seen`` write to the persister at most this often per machine — plus
# immediately on a status TRANSITION (disconnected → online). One COMMIT per
# machine per minute instead of three, and never on the event loop (the 09-03
# stall: a slow disk made every heartbeat's synchronous commit freeze the
# whole proxy). The live badge never reads the DB for a connected machine
# (services/remote/remote_status.py), so the only visible effect is the admin
# list's "last seen" text lagging ≤ this many seconds.
HEARTBEAT_PERSIST_INTERVAL_S = 60.0

# Persist lanes, in flush order. Each lane holds the NEWEST requested value per
# machine; a single flusher task per machine writes them off-loop in this order
# (status before capabilities so a fresh row never shows stale caps with a new
# status). Superseded values are never written.
_PERSIST_LANE_ORDER = ("status", "caps", "paused", "update_result", "pending_update")


def _persist_write(lane: str, machine_id: str, value) -> None:
    """Execute one lane's write. Resolves the store function at CALL time so
    test patches on ``storage.remote_store`` take effect."""
    from storage import remote_store
    if lane == "status":
        status, last_seen = value
        remote_store.update_machine_status(
            machine_id, status, last_seen=last_seen or None,
        )
    elif lane == "caps":
        remote_store.update_machine_capabilities(machine_id, value)
    elif lane == "paused":
        remote_store.set_paused(machine_id, bool(value))
    elif lane == "update_result":
        remote_store.record_update_result(machine_id, **value)
    elif lane == "pending_update":
        remote_store.set_pending_update(machine_id, bool(value))
    else:  # pragma: no cover — programming error
        raise ValueError(f"unknown persist lane {lane!r}")


def _list_admin_subs() -> list[str]:
    """All platform admins. Used as the notify-target for admin-paired
    satellite up/down events."""
    from storage import database as task_store
    return [u["sub"] for u in task_store.list_users() if roles.is_admin(u.get("role"))]


async def _notify_admins_machine_state_change(
    machine_id: str, *, online: bool,
) -> None:
    """Fire a notification to every platform admin when an admin-paired
    satellite or a compute machine changes connection state. No-op for
    user-paired machines (their owner already sees the soft-fallback banner).

    `online=True` fires the back-online notice; `online=False` fires the
    just-went-offline notice. Skips silently when the machine row is
    missing or is a person's own.
    """
    from services.notifications import notification_manager
    from storage import remote_store
    from storage.pg import run_db

    machine = await run_db(remote_store.get_remote_machine, machine_id)
    compute = placement.machine_is_compute(machine)
    if not (compute or placement.machine_is_admin_paired(machine)):
        return

    machine_name = machine.get("name") or placement.log_id(machine_id)
    admin_subs = await run_db(_list_admin_subs)
    if not admin_subs:
        return

    if compute and online:
        title = f"Compute machine online: {machine_name}"
        body = f"The compute machine '{machine_name}' is connected again. Chats, tasks, calls and apps run on it."
        severity = "info"
    elif compute:
        title = f"Compute machine offline: {machine_name}"
        body = (
            f"The compute machine '{machine_name}' is not connected. Chats, tasks, calls "
            f"and apps wait or are refused until it is back. Its log says why."
        )
        severity = "warning"
    elif online:
        title = f"Remote machine online: {machine_name}"
        body = f"The platform remote machine '{machine_name}' has reconnected."
        severity = "info"
    else:
        title = f"Remote machine offline: {machine_name}"
        body = (
            f"The platform remote machine '{machine_name}' has gone offline. "
            f"Agents pinned to this machine will not run until it reconnects."
        )
        severity = "warning"

    for sub in admin_subs:
        try:
            await notification_manager.fire_notification(
                title=title, body=body, severity=severity,
                scope="user", target=sub,
                source="satellite", source_id=machine_id,
            )
        except Exception:
            logger.exception(
                "Failed to fire admin satellite-state notification to %s",
                sub[:16],
            )


from core.remote.satellite_file_transfer import (
    _FileChangedLane,
    _PullStream,
    evict_file_changed_stamps,
)
from core.remote.satellite_grace import HeldLines


class SatelliteConnectionManager(SatelliteFramesMixin):
    """Singleton that manages all satellite WebSocket connections.

    Provides:
    - Connection registration/deregistration
    - Command sending with ack/nack futures
    - Per-session event queue routing
    - Heartbeat monitoring
    """

    def __init__(self):
        self._connections: dict[str, SatelliteConnection] = {}  # machine_id -> conn
        # command_id -> (machine_id, future, connection the frame went out on)
        # so deregister rejects every pending ack of a machine and a
        # replacement those of the replaced connection, instead of letting
        # them wait out their timeout.
        self._pending_acks: dict[str, tuple[str, asyncio.Future, SatelliteConnection | None]] = {}
        # machine_id -> the wait for its ``update_received`` after an online
        # "Update now" push (api/remote/remote_machines.py).
        self._update_acks: dict[str, asyncio.Future] = {}
        # The pages of a paged manifest reply, by command id, until the last
        # frame resolves the wait (cleared with the ack on every other end).
        self._manifest_pages: dict[str, _ManifestJoin] = {}
        # request_id -> _PullStream for streaming file pulls. Kept separate
        # from _pending_acks (which is push acks): file_content chunks are
        # written straight to a .partial on disk and the future resolves on
        # the final chunk. Rejected + cleaned up on deregister.
        self._pending_pulls: dict[str, _PullStream] = {}
        # file_changed appliers: one bounded lane per machine inside one
        # global bound (SatelliteFileTransferMixin._dispatch_file_changed).
        import config as _cfg
        self._fc_lanes: dict[str, _FileChangedLane] = {}
        self._fc_global_sem = asyncio.Semaphore(_cfg.SAT_FILE_CHANGED_CONCURRENCY_GLOBAL)
        # Per-machine lock for MCP install/sync orchestration. Concurrent
        # warmups on the same machine serialize so they don't race on
        # in-flight installs. Acquired by sync_mcps_for_session; not held
        # during routine session work.
        self._install_locks: dict[str, asyncio.Lock] = {}
        # Per-(machine, agent) workspace-sync lock so two concurrent warmups of
        # the same machine+agent don't double-apply / race the merge base. The
        # per-FILE serialization (vs live write-backs) is the separate global path
        # lock in remote_file_flow, taken per file inside the sync.
        self._sync_locks: dict[tuple[str, str], asyncio.Lock] = {}
        # When each machine's connection last went away (monotonic), cleared
        # at its next register: a resume probe waits for a machine that
        # dropped within the grace window and refuses at once for one away
        # longer (``machine_dropped_recently``).
        self._last_drop_at: dict[str, float] = {}
        # A person's Stop or answer for a machine away for a moment, kept for
        # its return (``connection/commands._keep_for_return``).
        self._kept_frames: dict[str, list[dict]] = {}
        # A start, a message, a terminal's open or a steer to a program that
        # runs a command id once, while its wait runs: sent again at the
        # machine's return (``connection/commands._send_held_again``).
        self._again: dict[str, HeldCommand] = {}
        # Each held session's last numbered turn event (``turn_seqs``).
        self._grace_turn_seqs: dict[str, dict[str, tuple[str, int]]] = {}
        self._held_lines: dict[str, HeldLines] = {}
        # Per-command install progress callbacks. mcp_sync registers one
        # before issuing sync_mcps and removes it after the ack arrives.
        self._install_progress_cbs: dict[str, Callable[[dict], Any]] = {}
        # Per-command step output callbacks: app_steps
        # registers one around its step_run send_command so the script's
        # lines reach the app log as they arrive.
        self._step_output_cbs: dict[str, Callable[[str], Any]] = {}
        # Per-machine reconnect-grace holding area. On a WS
        # drop we move the connection's in-flight session_queues here
        # (machine_id -> {session_id -> (queue, execution_path)}) + start a
        # grace timer, instead of terminating them; register() re-adopts them
        # on reconnect. See deregister / register / _expire_grace.
        self._grace_sessions: dict[str, dict[str, tuple[asyncio.Queue, str]]] = {}
        self._grace_timers: dict[str, asyncio.Task] = {}
        # Interactive PTYs survive a WS blip the same way. On a
        # drop we hold the machine's RemotePtyProcess handles (kept in place in
        # core.remote.remote_pty's registry — NOT moved) + start a per-machine timer
        # here, instead of killing them; the satellite's post-auth `pty_alive`
        # reconciles them on reconnect. See deregister / _reconcile_ptys /
        # _expire_pty_grace.
        self._pty_grace_timers: dict[str, asyncio.Task] = {}
        # Abort-ack events keyed by (machine_id, session_id). Armed (cleared)
        # by the layer before it sends an abort; set when the satellite replies
        # with `session_aborted`. The auto-resume path awaits this (with a
        # timeout) so it doesn't race the still-dying CLI subprocess.
        self._abort_acked_events: dict[tuple[str, str], asyncio.Event] = {}
        # Run-recovery hook: async fn(machine_id, sessions) fed by the
        # satellite's post-auth `sessions_alive` report (Mode C re-adopt).
        # Registered at startup by core.remote.run_recovery.
        self._sessions_alive_callback = None
        # A machine connected or left: fn(machine_id), on the loop with no
        # await, so it only schedules its work. Set at startup by ws.satellite
        # (the pages' frame).
        self._link_callback: Callable[[str], None] | None = None
        # A session's line reached its queue: fn(session_id), on the loop with
        # no await. Set by the remote layer (its one reader between turns).
        self._line_listener: Callable[[str], None] | None = None
        # Per-machine link state: the reconnect steps' windows, the machine
        # row's cache and the alive report of each sign-in. There is no lock
        # around register / deregister / the grace expiries: each of their
        # sections runs with no await, so it is atomic on the loop.
        self._links = satellite_link.MachineLinks(self)
        # Off-loop persistence of per-machine DB state (status/last_seen,
        # capabilities, paused, update result). ``_persist_pending`` holds the
        # NEWEST requested value per machine per lane and is touched only from
        # the loop thread; ``_persist_tasks`` holds at most ONE flusher task per
        # machine, which drains the lanes in order on the dedicated DB executor
        # (storage.pg.run_db). Newest-wins gives ordering (a fast reconnect's
        # ``online`` can never be overtaken by the preceding ``disconnected``)
        # and coalescing (a burst of heartbeats is one write). See
        # ``_request_persist`` / ``_persist_flusher``.
        self._persist_pending: dict[str, dict[str, object]] = {}
        self._persist_tasks: dict[str, asyncio.Task] = {}
        self._persist_warned_at: dict[tuple[str, str], float] = {}

    def set_sessions_alive_callback(self, cb) -> None:
        """Register the run-recovery handler for `sessions_alive` reports."""
        self._sessions_alive_callback = cb

    def set_line_listener(self, cb: Callable[[str], None] | None) -> None:
        """Register what hears a session's line reach its queue."""
        self._line_listener = cb

    def set_link_callback(self, cb: Callable[[str], None] | None) -> None:
        """Register what hears a machine's connect and leave."""
        self._link_callback = cb

    def _link_changed(self, machine_id: str) -> None:
        cb = self._link_callback
        if cb is None:
            return
        try:
            cb(machine_id)
        except Exception:  # a listener's fault must not undo a connect or a drop
            logger.exception("Satellite %s: link callback failed", placement.log_id(machine_id))

    # --- Off-loop persistence (status / caps / paused / update_result / pending_update) ---

    def persist_lane(self, machine_id: str, lane: str, value) -> None:
        """Public entry for other modules (the auth handshake in
        ``ws/satellite.py``): queue a newest-wins off-loop write."""
        self._request_persist(machine_id, lane, value)

    def _request_persist(self, machine_id: str, lane: str, value) -> None:
        """Record the newest desired ``value`` for ``lane`` and make sure a
        flusher is running for this machine. Loop-thread only; returns at
        once — the DB write happens on the DB executor."""
        if lane not in _PERSIST_LANE_ORDER:
            raise ValueError(f"unknown persist lane {lane!r}")
        self._persist_pending.setdefault(machine_id, {})[lane] = value
        task = self._persist_tasks.get(machine_id)
        if task is None or task.done():
            self._persist_tasks[machine_id] = asyncio.create_task(
                self._persist_flusher(machine_id),
                name=f"sat-persist-{placement.log_id(machine_id)}",
            )

    async def _persist_flusher(self, machine_id: str) -> None:
        """Drain this machine's pending lanes until none are left. A failed
        write keeps its value pending (a NEWER value requested meanwhile
        wins) and is retried by the next request — the heartbeat cadence
        guarantees one within HEARTBEAT_PERSIST_INTERVAL_S — never by a tight
        loop against a sick database. Loop-closed / cancellation are silent
        (shutdown, tests)."""
        from storage.pg import run_db
        try:
            while True:
                pending = self._persist_pending.pop(machine_id, None)
                if not pending:
                    return
                failed: dict[str, object] = {}
                for lane in _PERSIST_LANE_ORDER:
                    if lane not in pending:
                        continue
                    value = pending[lane]
                    try:
                        await run_db(_persist_write, lane, machine_id, value)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:  # noqa: BLE001  # the persist flusher's per-lane write: one lane must not drop the rest
                        self._warn_persist_failure(machine_id, lane, e)
                        failed[lane] = value
                if failed:
                    # Re-park the failed values under anything newer that
                    # arrived during the write; do NOT loop on them.
                    fresh = self._persist_pending.get(machine_id)
                    if fresh is None:
                        self._persist_pending[machine_id] = failed
                        return
                    for lane, value in failed.items():
                        fresh.setdefault(lane, value)
                    return
        except asyncio.CancelledError:
            return
        except RuntimeError:
            # Event loop closed underneath us (process exit / test teardown).
            return
        finally:
            if self._persist_tasks.get(machine_id) is asyncio.current_task():
                self._persist_tasks.pop(machine_id, None)

    def _warn_persist_failure(self, machine_id: str, lane: str, err: Exception) -> None:
        now = time.monotonic()
        key = (machine_id, lane)
        if now - self._persist_warned_at.get(key, 0.0) < 60.0:
            return
        self._persist_warned_at[key] = now
        logger.warning(
            "Satellite %s: persisting %s failed (%s: %s); will retry on the "
            "next request", placement.log_id(machine_id), lane, type(err).__name__, err,
        )

    async def drain_persists(self, timeout: float = 5.0) -> bool:
        """Await every in-flight flusher (tests, shutdown). True when all
        landed within ``timeout``; False if some are still running (a stalled
        DB) — the caller decides whether to wait longer."""
        tasks = [t for t in self._persist_tasks.values() if not t.done()]
        if not tasks:
            return True
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        return not pending

    def _persist_status(self, conn, status: str, last_seen: str | None) -> None:
        """Hand a status (+ optional last_seen) write to the persister and
        record what we asked for on the connection. ``conn`` may be a bare
        test stand-in — attribute access is defensive."""
        machine_id = getattr(conn, "machine_id", None)
        if not machine_id:
            return
        try:
            conn.persisted_status = status
            if last_seen:
                conn.last_seen_persisted_at = time.monotonic()
        except AttributeError:  # pragma: no cover — frozen stand-ins
            pass
        self._request_persist(machine_id, "status", (status, last_seen))

    def _maybe_persist_heartbeat(self, conn) -> None:
        """Coalesced heartbeat persistence: write ``online`` + ``last_seen``
        on a status transition or when the last write is older than
        HEARTBEAT_PERSIST_INTERVAL_S; otherwise the in-memory refresh is all
        that happens."""
        from storage import remote_store
        now = time.monotonic()
        transition = getattr(conn, "persisted_status", "") != remote_store.STATUS_ONLINE
        stale = (
            now - float(getattr(conn, "last_seen_persisted_at", 0.0) or 0.0)
            >= HEARTBEAT_PERSIST_INTERVAL_S
        )
        if transition or stale:
            self._persist_status(conn, remote_store.STATUS_ONLINE,
                                 getattr(conn, "last_seen_iso", "") or None)


    def get_sync_lock(self, machine_id: str, agent_slug: str) -> asyncio.Lock:
        """Return the per-(machine, agent) workspace-sync lock (lazily created).
        Single-threaded event loop → the get-or-create is race-free (no await)."""
        key = (machine_id, agent_slug)
        lock = self._sync_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._sync_locks[key] = lock
        return lock


    @property
    def links(self) -> satellite_link.MachineLinks:
        """Every machine's link state (``satellite_link``)."""
        return self._links

    def get_connection(self, machine_id: str) -> "SatelliteConnection | None":
        """The live connection object for a machine, or None. Used by the
        idle-sync sweep to read per-agent stat-fingerprints + advance the synced
        baseline on the connection."""
        return self._connections.get(machine_id)

    # --- Connection lifecycle ---

    async def register(
        self, machine_id: str, ws: WebSocket, capabilities: dict,
        satellite_version: str = "", *, report_id: str = "", compute: bool = False,
        name: str = "", compute_address: str = "", clock_offset: float | None = None,
    ) -> SatelliteConnection:
        """Register a new satellite connection. Closes old connection if duplicate.

        The swap (the old entry replaced, its sessions and the ones held in
        the reconnect window carried over, its waiters failed) runs with no
        await: it is atomic on the loop, with ``deregister`` and the grace
        expiries, and no machine waits on another's registration. The old
        socket is closed after it. ``report_id`` names this sign-in's alive
        report (``satellite_link``); ``compute`` the machine's kind and
        ``name`` the row's name, known before the sign-in's steps read them.
        ``clock_offset``: the computer's clock as its sign-in measured it."""
        old = self._connections.get(machine_id)
        conn = SatelliteConnection(
            machine_id=machine_id,
            ws=ws,
            capabilities=capabilities,
            satellite_version=satellite_version,
        )
        conn.compute = compute
        if clock_offset is not None:
            note_clock(conn, clock_offset)
        conn.compute_address = compute_address if compute else ""
        conn.own_copy = bool(conn.compute_address)
        conn.own_tools = bool(compute and not conn.own_copy
                              and (capabilities or {}).get("compute_tools") == _TOOLS_OWN)
        _note_memory(conn, (capabilities or {}).get("memory"), (capabilities or {}).get("memory_guard"))
        _signed_in_with = (capabilities or {}).get("active_sessions")
        if isinstance(_signed_in_with, int):
            conn.reported_sessions, conn.sessions_reported = _signed_in_with, True
        tunnel_state.seed(conn, capabilities)
        conn.on_slow_reader = self._on_slow_reader
        link = self._links.get(machine_id)
        # The machine row's cache carries over until its refresh lands.
        conn.max_sessions, conn.name = link.max_sessions, name or link.name
        if old:
            logger.warning(
                "Satellite %s: duplicate connection, closing old (silent for %.0f s)",
                placement.log_id(machine_id), time.monotonic() - last_contact(old),
            )
            # Duplicate-connection replacement: carry the old connection's
            # in-flight session queues straight onto the new one (the
            # grace area below only covers a clean drop→reconnect, where
            # deregister ran first). The SAME queue objects move over, so
            # producers' `info.event_queue` references stay valid and the
            # satellite's buffered events replay into them.
            conn.session_queues.update(old.session_queues)
            conn.turn_seqs.update(old.turn_seqs)
            conn.session_execution_paths.update(old.session_execution_paths)
            # What waits on the old socket can never be answered.
            self._reject_connection_waiters(old, f"Satellite {placement.log_id(machine_id)} replaced by a new connection")
            self._links.end_connection(machine_id, old)
            # The machine closed its relayed tools when that link went, and
            # the old handler's deregister is a no-op once the entry is replaced.
            from core.remote import tool_relay
            tool_relay.machine_dropped(machine_id)
        self._connections[machine_id] = conn
        # A person's Stop or answer that waited for the machine goes first.
        self.take_kept_for_return(machine_id, conn)
        self._reset_file_changed_lane(machine_id)
        self.start_held_lines(machine_id)

        # Re-adopt any sessions held from a recent drop
        # of THIS machine so their in-flight turns continue on the new
        # connection. The SAME queue objects are restored → the producers'
        # `info.event_queue` references stay valid; the satellite replays
        # its buffered events into them automatically (no resume request
        # needed). Whichever of this, deregister and _expire_grace pops
        # `_grace_sessions` first wins: none of them awaits in between.
        held = self._grace_sessions.pop(machine_id, None)
        held_seqs = self._grace_turn_seqs.pop(machine_id, {})
        self._last_drop_at.pop(machine_id, None)
        prior_timer = self._grace_timers.pop(machine_id, None)
        if prior_timer is not None and not prior_timer.done():
            prior_timer.cancel()
        if held:
            from core.session.session_manager import _get_remote_layer
            layer = _get_remote_layer()
            for _sid, (_q, _path) in held.items():
                conn.session_queues[_sid] = _q
                if _path:
                    conn.session_execution_paths[_sid] = _path
                if _sid in held_seqs:
                    conn.turn_seqs[_sid] = held_seqs[_sid]
                layer.took_back(_sid)
            logger.info(
                "Satellite %s: re-adopted %d in-flight session(s) on "
                "reconnect (grace)", placement.log_id(machine_id), len(held),
            )
        self._links.begin_report(machine_id, conn, report_id)

        # Start the writer task BEFORE updating DB status so any send
        # triggered during the rest of register() has the consumer running.
        # Auth has already succeeded by the time we get here (handler runs
        # auth then calls register), so the writer can safely begin sending.
        conn.writer_task = spawn(
            self._writer_loop(conn),
            name=f"writer-{placement.log_id(machine_id)}", owner="satellite-writer", at_stop=CANCEL,
        )
        # The sign-in a renewal could not push while the machine was away:
        # started here, ahead of everything this sign-in sends, so it is the
        # first command the new connection carries. Every sign-in asks, no
        # window: a machine that missed nothing costs one lookup.
        spawn(self._send_held_again(machine_id, conn), name="sign_in_catch_up", owner="satellite_connection", at_stop=FINISH)

        if old:
            # The old socket's tunnel streams can never be answered: the
            # satellite failed its side of them when that socket went, and
            # a reply would reach the new connection under a stream id it
            # no longer knows. Until the sweep they would count against
            # the machine's stream cap (deregister, which cancels them on
            # a drop, is a no-op once the entry is replaced).
            try:
                from core.remote.satellite_http_tunnel import get_dispatcher
                await get_dispatcher().cancel_machine_streams(self, machine_id)
            except Exception:
                logger.exception("tunnel stream cleanup failed for %s", placement.log_id(machine_id))
            # Stop the old writer now — its handler's deregister is a
            # no-op once we replace the dict entry (identity guard), so
            # nobody else will cancel it.
            old_writer = getattr(old, "writer_task", None)
            if old_writer is not None and not old_writer.done():
                old_writer.cancel()
            with contextlib.suppress(Exception):
                await old.ws.close(code=4002, reason="Replaced by new connection")

        # Mark online + refresh last_seen — OFF the loop, through the
        # per-machine persister (newest-wins, so a stale ``disconnected`` from
        # the connection this one replaces can never land after it). Admin
        # offline/online notifications are deliberately NOT fired from this
        # connect edge — they're owned by the sustained-state evaluator
        # (_evaluate_admin_machine_alerts), which clears any outstanding
        # `offline_alerted` flag and fires the "back online" notice on its
        # next tick. Keeping it out of the hot connect path is what makes a
        # reconnect after a proxy restart / auto-update / blip silent.
        from storage import remote_store
        conn.last_seen_iso = _iso_now()
        self._persist_status(conn, remote_store.STATUS_ONLINE, conn.last_seen_iso)
        # Bounded persist — same rule as the cli_status handler: an
        # authenticated-but-compromised satellite must not park arbitrary
        # payloads in the capabilities column (it is parsed and returned to
        # admin/owner dashboards verbatim). The caps lane is shared with the
        # cli_status re-report so the two writes can never land out of order.
        try:
            caps_size = len(json.dumps(capabilities))
        except (TypeError, ValueError):
            caps_size = -1
        if 0 <= caps_size <= 64 * 1024:
            self._request_persist(machine_id, "caps", dict(capabilities))
        else:
            logger.warning(
                "Satellite %s sent an oversized/unserializable capabilities "
                "payload (%s bytes) — not persisted", placement.log_id(machine_id), caps_size,
            )
        logger.info(
            "Satellite %s connected (capabilities: %s)",
            placement.log_id(machine_id), list(capabilities.get("installed_clis", [])),
        )
        self._kick_reconnect_steps(machine_id)
        # What the machine was owed while it was away goes out now.
        from core.remote import machine_push_lane
        machine_push_lane.machine_connected(machine_id)
        self._link_changed(machine_id)
        return conn


    def _kick_reconnect_steps(self, machine_id: str) -> None:
        """The steps a sign-in asks for beside its alive report. Each runs at
        most once per window per machine (``satellite_link.STEP_WINDOW_S``),
        at the window's end when a machine signs in again inside it, and
        only while the machine is connected then: one that reconnects every
        second costs its sign-in and its report, nothing more."""

        def _still(step):
            def start() -> None:
                if machine_id in self._connections:
                    step()
            return start

        def _machine_row() -> None:
            # The admin max_sessions override + name, off the loop (the
            # values of the last connection stand until it lands).
            spawn(self._refresh_machine_cache(machine_id, self._connections[machine_id]),
                  name="refresh_machine_cache", owner="satellite_connection", at_stop=FINISH)

        # What the machine lacks of its tools is installed ahead of its next
        # chat (``tools_ahead.after_signin``: spread over a minute, a few
        # machines at a time; its sync verifies the machine's tools first).
        async def _kick_ahead():
            from services.remote import tools_ahead
            await tools_ahead.after_signin(machine_id)

        # Catch up every agent on this machine to the platform NOW — applying
        # deletes (tombstones) + drift that landed while it was offline, without
        # waiting for a session warmup. Best-effort, background, per-(machine,
        # agent)-locked against any concurrent warmup. The walk coalesces and
        # keeps a window of its own (``remote_workspace_sync``).
        async def _kick_workspace_sync():
            try:
                from core.session.session_manager import _get_remote_layer
                layer = _get_remote_layer()
                if layer is not None:
                    await layer.sync_all_agents_on_reconnect(machine_id)
            except Exception:  # noqa: BLE001  # reconnect catch-up spans db, disk and satellite: a reconnect retries
                logger.debug(
                    "reconnect workspace sync kick failed for %s", placement.log_id(machine_id),
                )

        self._links.kick(machine_id, "machine_row", _still(_machine_row))
        if self.is_compute(machine_id):
            # A compute machine beside the platform reads the platform's
            # folders itself: no workspace catch-up goes to it (it would
            # refuse it). It gets its tools ahead when it keeps a tools folder
            # of its own, as one on another host does, whose copy is synced
            # only with a session's identity, at that session's start.
            if self.takes_tools(machine_id):
                self._links.kick(machine_id, "verify", _still(
                    lambda: spawn(_kick_ahead(), name="kick_ahead", owner="satellite_connection", at_stop=FINISH)))
            return
        self._links.kick(machine_id, "verify", _still(
            lambda: spawn(_kick_ahead(), name="kick_ahead", owner="satellite_connection", at_stop=FINISH)))
        spawn(_kick_workspace_sync(), name="kick_workspace_sync", owner="satellite_connection", at_stop=FINISH)


    async def deregister(
        self, machine_id: str, expected: "SatelliteConnection | None" = None,
    ) -> None:
        """Remove a satellite connection and clean up session queues.

        ``expected`` is the connection the CALLER owns (its ws handler /
        writer). When the registry already holds a DIFFERENT connection for
        this machine — a duplicate reconnect replaced us while our socket was
        still draining — the deregister is a stale no-op: popping the entry
        here would unregister the LIVE connection and mark the machine
        offline while the satellite still holds its (healthy) new socket.
        That exact race took the whole fleet "down" on the proxy after a
        simultaneous reconnect storm. ``None`` keeps the unconditional pop
        for callers that operate on "whatever is current" (tests, admin
        forced-drop paths).
        """
        # Everything up to the writer's cancel runs with no await (atomic on
        # the loop with register and the grace expiries).
        current = self._connections.get(machine_id)
        if expected is not None and current is not expected:
            logger.info(
                "Satellite %s: stale deregister ignored (connection "
                "already replaced)", placement.log_id(machine_id),
            )
            return
        conn = self._connections.pop(machine_id, None)
        if conn is not None:
            self._last_drop_at[machine_id] = time.monotonic()
            self._links.end_connection(machine_id, conn)
            held = self._held_lines.pop(machine_id, None)
            if held is not None:
                held.end()
            room = getattr(conn, "room", None)
            if room is not None:
                room.set()     # a producer waiting for room sees the connection gone
            from core.remote import machine_push_lane, tool_relay
            machine_push_lane.machine_dropped(machine_id)
            tool_relay.machine_dropped(machine_id)
            self._link_changed(machine_id)
        # Interactive remote PTYs: the satellite keeps the
        # PTY + its child process alive across a WS drop, so do NOT kill them
        # here. Hold them in a reconnect-grace window + a timer; the
        # satellite's post-auth `pty_alive` reconciles them on reconnect
        # (re-adopt / exit-if-died / close-orphan), and `_expire_pty_grace`
        # tears them down only if the window lapses. Tell any viewer it's
        # reconnecting so the terminal shows a banner + pauses input.
        from core.remote import remote_pty
        if remote_pty.has_machine_ptys(machine_id):
            for _sid in remote_pty.machine_pty_session_ids(machine_id):
                self._notify_pty_status(_sid, "reconnecting")
            prior_pty = self._pty_grace_timers.pop(machine_id, None)
            if prior_pty is not None and not prior_pty.done():
                prior_pty.cancel()
            self._pty_grace_timers[machine_id] = spawn(
                self._expire_pty_grace(machine_id),
                name=f"pty-grace-{placement.log_id(machine_id)}", owner="satellite-grace", at_stop=CANCEL,
            )
            logger.info(
                "Satellite %s: holding interactive PTY(s) in reconnect "
                "grace (%.0fs)", placement.log_id(machine_id), _GRACE_WINDOW_S,
            )
        if conn is not None and conn.session_queues:
            # Do NOT terminate in-flight sessions on a WS
            # drop. The satellite keeps the CLI/Codex process alive and
            # buffers its outbound events (`ws_client._send_queue` persists
            # across reconnects → it replays them on reconnect), so the turn
            # can resume losslessly. Hold the in-flight session queues in a
            # per-machine grace area + start a grace timer; register()
            # re-adopts them on reconnect, _expire_grace() terminates them
            # (with a ⚠ marker) if the window passes. Done INSIDE the lock
            # so a racing register() / _expire_grace() sees a consistent
            # grace state. The SAME queue objects are held → the producers'
            # `info.event_queue` references stay valid on re-adoption.
            self._grace_sessions[machine_id] = {
                sid: (q, conn.session_execution_paths.get(sid, ""))
                for sid, q in conn.session_queues.items()
            }
            # A held session's last numbered event goes with its queue, so
            # the log line compares across the return (``_note_turn_seq``).
            self._grace_turn_seqs[machine_id] = {
                sid: conn.turn_seqs[sid] for sid in conn.session_queues if sid in conn.turn_seqs
            }
            prior = self._grace_timers.pop(machine_id, None)
            if prior is not None and not prior.done():
                prior.cancel()
            self._grace_timers[machine_id] = spawn(
                self._expire_grace(machine_id),
                name=f"grace-{placement.log_id(machine_id)}", owner="satellite-grace", at_stop=CANCEL,
            )
            logger.info(
                "Satellite %s: holding %d in-flight session(s) in "
                "reconnect grace (%.0fs)",
                placement.log_id(machine_id), len(conn.session_queues), _GRACE_WINDOW_S,
            )

        if conn is not None:
            # Every wait of this machine fails now rather than at its timeout
            # (a sync's tarballs in flight), but a command held for its return
            # (``_hold_or_fail``). Before any await: a register that runs during
            # the cleanup below finds them held.
            why = f"Satellite {placement.log_id(machine_id)} disconnected"
            for cid, entry in list(self._pending_acks.items()):
                if entry[0] == machine_id:
                    self._hold_or_fail(cid, entry, why)
            if self.holds_commands(machine_id) and machine_id not in self._grace_timers:
                self._grace_timers[machine_id] = spawn(
                    self._expire_grace(machine_id),
                    name=f"grace-{placement.log_id(machine_id)}", owner="satellite-grace", at_stop=CANCEL,
                )

        # The machine's file_changed lane restarts with its next connection;
        # its quiet-window stamps go with the connection unless sessions are
        # held in the reconnect grace (the satellite replays their frames).
        self._reset_file_changed_lane(machine_id)
        if machine_id not in self._grace_sessions:
            evict_file_changed_stamps(machine_id)

        if conn:
            # Cancel the writer task first so it stops trying to send.
            # If it's already done (returned due to send failure), this is
            # a harmless no-op. Use getattr so test mocks without a
            # writer_task attribute remain compatible.
            writer_task = getattr(conn, "writer_task", None)
            if writer_task is not None and not writer_task.done():
                writer_task.cancel()

            # Cancel every in-flight tunneled HTTP stream for this machine
            # so subprocess hooks return cleanly instead of hanging until
            # timeout. The satellite-side LocalTunnelServer also self-fails
            # its streams when the WS closes.
            try:
                from core.remote.satellite_http_tunnel import get_dispatcher
                await get_dispatcher().cancel_machine_streams(self, machine_id)
            except Exception:
                logger.exception(
                    "tunnel stream cleanup failed for %s", placement.log_id(machine_id),
                )

            # NOTE: in-flight session queues are NOT terminated here
            # anymore — they were moved to the reconnect-grace area above (still
            # inside the lock). The grace timer terminates them (with a ⚠
            # marker) only if no reconnect arrives within _GRACE_WINDOW_S.

            credit = getattr(conn, "bulk_credit", None)
            if credit is not None:
                credit.fail_all(f"Satellite {placement.log_id(machine_id)} disconnected")

            # Reject + clean up any streaming pulls for this machine so the
            # caller wakes immediately and no .partial is left on disk. A
            # pull that already holds every byte is left to its waiter.
            pulls_to_reject = [
                rid for rid, st in self._pending_pulls.items()
                if st.machine_id == machine_id and not st.future.done()
            ]
            for rid in pulls_to_reject:
                st = self._pending_pulls.pop(rid, None)
                if st is not None:
                    self._cleanup_pull_stream(st)
                    if not st.future.done():
                        st.future.set_exception(
                            RuntimeError(f"Satellite {placement.log_id(machine_id)} disconnected")
                        )

            # Drop the per-machine install lock only if it's not currently
            # held (held lock → a waiter will take it and discover the
            # disconnect on its next send_command).
            lock = self._install_locks.get(machine_id)
            if lock is not None and not lock.locked():
                self._install_locks.pop(machine_id, None)

            # Off-loop, newest-wins; carries the EXACT last contact so the
            # admin offline-alert downtime clock is unaffected by the
            # coalesced heartbeat writes.
            from storage import remote_store
            self._persist_status(
                conn, remote_store.STATUS_DISCONNECTED, getattr(conn, "last_seen_iso", "") or None,
            )
            logger.info("Satellite %s disconnected", placement.log_id(machine_id))
            # No admin notification on this disconnect edge: the
            # sustained-state evaluator (_evaluate_admin_machine_alerts)
            # fires "offline" only once the machine stays unreachable past
            # the grace window, so a transient drop followed by a fast
            # reconnect (restart / auto-update / network blip) never pages
            # admins.


    # --- Connection queries ---


    def machine_memory_report(self, machine_id: str, *, compute: bool = False) -> tuple[dict, float] | None:
        """A connected machine's last memory report and its age in seconds;
        None when it is not connected or sent none, and with ``compute`` when
        it is not a compute machine."""
        conn = self._connections.get(machine_id)
        if conn is None or not conn.memory or (compute and not conn.compute):
            return None
        return conn.memory, time.monotonic() - conn.memory_at

    def _window_end(self, since: float) -> float:
        """When the reconnect window that began at ``since`` ends (monotonic)."""
        return since + _GRACE_WINDOW_S

    def _dropped_within_window(self, machine_id: str) -> bool:
        """The machine dropped less than the reconnect window ago."""
        dropped = self._last_drop_at.get(machine_id)
        return dropped is not None and time.monotonic() < self._window_end(dropped)

    def machine_dropped_recently(self, machine_id: str) -> bool:
        """True while a machine that is not connected may still be coming
        back: it dropped within the reconnect grace, or it holds sessions or
        terminals in it. False for a machine away longer, or never seen."""
        if machine_id in self._grace_timers or machine_id in self._pty_grace_timers:
            return True
        return self._dropped_within_window(machine_id)

    # --- Heartbeat monitor ---

    async def _seed_drops_at_start(self) -> None:
        """A machine that was connected when the platform last lived is waited
        for as one that dropped at this start (``machine_dropped_recently``), so
        a send to it in the window after a restart waits for its sign-in, as
        within one process's life. Connected then: heard from at or after the
        platform's down mark (``platform_marks``: its last sign of life less a
        few minutes, or the start of a planned stop's hold). A paused machine
        is not waited for. A platform down past a day, restored or with no
        marks seeds nothing. A machine that signed in or dropped while the
        store was read keeps what its own link said."""
        from services.infra import platform_marks
        from storage import remote_store
        from storage.pg import run_db
        down_since = platform_marks.boot().down_since
        if down_since is None:
            return
        try:
            machines = await run_db(remote_store.get_all_remote_machines)
        except Exception:  # noqa: BLE001  # a store that does not answer seeds nothing: the window is a courtesy
            logger.warning("the machines seen before the start could not be read", exc_info=True)
            return
        now = time.monotonic()
        for machine in machines:
            machine_id = str(machine.get("id") or "")
            if (not machine_id or machine.get("paused") or machine_id in self._connections
                    or machine_id in self._last_drop_at):
                continue
            age = _seconds_since_iso(machine.get("last_seen"))
            if age is not None and age <= (_now_utc() - down_since).total_seconds():
                self._last_drop_at[machine_id] = now

    async def heartbeat_monitor(self) -> None:
        """Background task: detect stale connections + drive admin alerts.

        At its start the machines connected when the platform last lived are
        waited for as dropped at the start (``_seed_drops_at_start``). Each
        tick (``_MONITOR_TICK_S``):
        - a machine not heard from for ``_SILENT_DROP_S`` (no heartbeat, no
          transfer frame) is dropped: its socket closed, the connection the
          monitor judged deregistered. The server's keepalive closes a
          silent socket's transport sooner but tells the application
          nothing while bytes still wait in it, so this is the bound for a
          stopped machine with frames queued. The ping rules on both sides
          end a silent link in 50 to 70 s and a satellite ends its own link
          when a heartbeat tick is over 60 s late, so no healthy machine is
          silent this long.
        - every other tick: reconcile admin offline/online notifications
          against sustained reachability (``_evaluate_admin_machine_alerts``).
        """
        await self._seed_drops_at_start()
        tick = 0
        while True:
            await asyncio.sleep(_MONITOR_TICK_S)
            tick += 1
            now = time.monotonic()
            stale = [
                (machine_id, conn) for machine_id, conn in list(self._connections.items())
                if now - last_contact(conn) > _SILENT_DROP_S
            ]
            for machine_id, gone in stale:
                logger.warning(
                    "Satellite %s: nothing heard for %.0f s, disconnecting",
                    placement.log_id(machine_id), now - last_contact(gone),
                )
                # Deregistered first, with the connection that was judged: a
                # machine that signed in again meanwhile keeps its new one.
                await self.deregister(machine_id, expected=gone)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        gone.ws.close(code=4003, reason="Heartbeat timeout"), 5.0)

            self._links.prune(set(self._connections), self.machine_dropped_recently)
            self.drop_kept_past_window()
            from core.remote import machine_push_lane
            machine_push_lane.prune(set(self._connections))
            if tick % 2:
                continue
            # Reconcile sustained-outage admin notifications. Isolated in a
            # try/except so a transient DB hiccup can't kill the monitor.
            try:
                await self._evaluate_admin_machine_alerts()
            except Exception:
                logger.exception("admin machine-alert evaluation failed")


def last_contact(conn) -> float:
    """When a connection was last heard from (monotonic): any frame it sent.
    A heartbeat waits its turn on the machine's control lane behind manifest
    pages, inline file changes and tunnel request chunks, so a machine on a slow
    uplink can be sending for minutes with no heartbeat through. A stopped
    process sends nothing at all."""
    return max(conn.last_heartbeat, getattr(conn, "last_transfer_at", 0.0),
               getattr(conn, "last_frame_at", 0.0))


def _now_utc():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _seconds_since_iso(iso: str | None) -> float | None:
    """Seconds elapsed since an ISO-8601 timestamp, or None if unparseable.

    Used by the sustained-outage evaluator to measure how long a machine
    has been out of contact (``now - last_seen``). Tolerates both
    timezone-aware and naive timestamps (naive is treated as UTC, matching
    ``_iso_now``). Negative results (clock skew) are clamped to 0.
    """
    if not iso:
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (datetime.now(timezone.utc) - dt).total_seconds()
    return max(0.0, delta)


# Module-level singleton (first asked for in startup.py's lifespan)
_connection_manager: SatelliteConnectionManager | None = None


def get_connection_manager() -> SatelliteConnectionManager:
    """Return the singleton connection manager."""
    global _connection_manager
    if _connection_manager is None:
        _connection_manager = SatelliteConnectionManager()
    return _connection_manager


# The placement leaf reads a machine's live exit state through this reader
# (it imports nothing of the remote side).
placement.register_live_exit_state(lambda machine_id: get_connection_manager().exit_state(machine_id))
def _live_exit_report(machine_id: str) -> dict:
    """The live connection's exit report; a stand-in manager that knows no
    report answers none, and the row's copy answers then."""
    report = getattr(get_connection_manager(), "exit_report", None)
    return report(machine_id) if report is not None else {}


placement.register_live_exit_report(_live_exit_report)
