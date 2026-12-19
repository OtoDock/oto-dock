"""What the manager knows of each connected machine: its tunnel and its exit, its kind (compute,
own copy, own tools, the machine that builds them), its name, capacity and clock offset, the
sessions it reported, its memory report, and what its satellite supports (terminals, homes,
start context, between-turns streaming, its OS, engines, version and CLI versions)."""

import asyncio
import logging
import re
import time

import psycopg

from core import placement
from core.background import spawn
from core.remote import machine_memory, tunnel_state
from core.remote.connection.machine_socket import (
    SatelliteConnection,
    SatelliteWriterMixin,
)

logger = logging.getLogger("otodock.satellite")


# Terminal message persisted when the grace window lapses without a reconnect
# — a visible marker beats a silent truncation that looks
# like a clean finish.

_ENGINES_MAX = 16          # a bounded list of short ids — the field is satellite-supplied
# The x.y.z of a CLI's reported version: what ``--version`` printed may carry
# the program's name before it ("codex-cli 0.177.4").
_CLI_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")


def clock_measure(sent_at: object) -> float | None:
    """``proxy_utc − satellite_utc`` (seconds) for an ISO time the machine
    stamped, read now; None for one that does not parse (a naive time is
    UTC). Epoch mtimes are timezone-immune, so this measures wall-clock skew
    alone."""
    if not isinstance(sent_at, str) or not sent_at or len(sent_at) > 64:
        return None
    from datetime import datetime, timezone
    try:
        stamped = datetime.fromisoformat(sent_at)
    except ValueError:
        return None
    if stamped.tzinfo is None:
        stamped = stamped.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamped).total_seconds()


def note_clock(conn: SatelliteConnection, offset: float) -> None:
    """One measure of a connection's clock: its offset is the smallest of
    its last measures, since a measure's wait on its way reads as skew, and
    what waits for the clock (``clock_known``) goes on."""
    conn.clock_measures.append(offset)
    conn.clock_offset = min(conn.clock_measures)
    conn.clock_known.set()


_ENGINE_ID_MAX_LEN = 64


def _note_memory(conn: SatelliteConnection, memory: object, guard: object = None) -> None:
    """Keep a machine's memory report (whole numbers, its cap and known flags,
    nothing else), when it came, and its guard's state. A compute machine
    sends one since 0.5.173, a Linux machine whose guard runs since 0.5.177; a
    report that says it read nothing is not kept."""
    if guard is True or guard == "stalled":
        conn.memory_guard = guard
    if not isinstance(memory, dict) or memory.get("known") is False:
        return
    kept = {k: int(memory[k]) for k in ("total_bytes", "available_bytes", "swap_free_bytes")
            if isinstance(memory.get(k), int) and not isinstance(memory.get(k), bool) and memory[k] >= 0}
    if "total_bytes" not in kept or "available_bytes" not in kept:
        return
    kept["capped"] = memory.get("capped") is True
    conn.memory = kept
    conn.memory_at = time.monotonic()
    if not getattr(conn, "compute", False):
        from core import concurrency
        concurrency.machine_report(conn.machine_id)


class SatelliteMachinesMixin(SatelliteWriterMixin):
    """What the manager knows of each connected machine and what its satellite supports."""

    async def _refresh_machine_cache(self, machine_id: str, conn: SatelliteConnection) -> None:
        """Read the admin ``max_sessions`` override + machine name off-loop
        and cache them on the connection (only while it is still the live
        one). Fail-open on any error: the caches stay None/"" and the
        capacity pre-check falls back to the satellite's own recommendation
        exactly as before."""
        from storage import remote_store
        from storage.pg import run_db
        try:
            m = await run_db(remote_store.get_remote_machine, machine_id)
        except psycopg.Error:
            logger.debug("machine cache refresh failed for %s", placement.log_id(machine_id), exc_info=True)
            return
        if not m or self._connections.get(machine_id) is not conn:
            return
        raw = m.get("max_sessions")
        try:
            conn.max_sessions = int(raw) if raw else None
        except (TypeError, ValueError):
            conn.max_sessions = None
        conn.name = m.get("name") or ""
        link = self._links.get(machine_id)
        link.max_sessions, link.name = conn.max_sessions, conn.name

    def note_max_sessions(self, machine_id: str, value: int | None) -> None:
        """Admin endpoint hook: refresh the cached override for a connected
        machine. Loop-thread only (callers on a worker thread use
        ``loop.call_soon_threadsafe``)."""
        conn = self._connections.get(machine_id)
        if conn is not None:
            conn.max_sessions = int(value) if value else None
            self._links.get(machine_id).max_sessions = conn.max_sessions

    def get_clock_offset(self, machine_id: str) -> float | None:
        """Signed clock offset (proxy_utc − satellite_utc, seconds) for a machine,
        or None if no heartbeat has measured it yet. Fed to the file-sync merge."""
        conn = self._connections.get(machine_id)
        return conn.clock_offset if conn is not None else None

    async def clock_known(self, machine_id: str, bound: float) -> bool:
        """Whether the machine's connection has measured its clock, waited for
        at most ``bound`` seconds: True once it has, False past the bound or
        with the machine not connected. The connection is read again after
        each wake, since a machine can sign in again meanwhile."""
        deadline = time.monotonic() + bound
        while True:
            conn = self._connections.get(machine_id)
            if conn is None:
                return False
            if conn.clock_known.is_set():
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            try:
                await asyncio.wait_for(conn.clock_known.wait(), timeout=min(left, 1.0))
            except asyncio.TimeoutError:
                continue

    def tunnel_ok(self, machine_id: str) -> bool:
        """False while the machine reports its local link down; True for a
        machine not connected."""
        conn = self._connections.get(machine_id)
        return True if conn is None else bool(getattr(conn, "tunnel_ok", True))

    def tunnel_port(self, machine_id: str) -> int:
        """The port the machine's local link listens on now (0 when not
        connected or never reported): the next sessions' ``PROXY_URL``."""
        conn = self._connections.get(machine_id)
        if conn is None:
            return 0
        return tunnel_state.valid_port((conn.capabilities or {}).get("local_tunnel_port"))

    def exit_state(self, machine_id: str) -> tuple[int, bool]:
        """The machine's credential exit as its live connection reports it:
        the listener's port and whether it answers (``(0, False)`` when not
        connected or never reported). The one input of
        ``mcp_session_config.exit_machine_refusal`` for a connected machine."""
        conn = self._connections.get(machine_id)
        if conn is None:
            return 0, False
        caps = conn.capabilities or {}
        port = tunnel_state.valid_port(caps.get("exit_port"))
        return port, bool(port and caps.get("exit_ok") is True)

    def exit_report(self, machine_id: str) -> dict:
        """What the machine's live connection says beside its exit's port and
        answer: why it does not answer (``exit_why``, "" while it does) and
        whether it reaches the world through an outgoing proxy
        (``exit_upstream``: the machine's own report, or the platform's own
        egress names sent at its sign-in, ``conn.exit_upstream_sent``).
        Empty when not connected."""
        conn = self._connections.get(machine_id)
        if conn is None:
            return {}
        caps = conn.capabilities or {}
        return {"why": str(caps.get("exit_why") or ""),
                "upstream": caps.get("exit_upstream") is True or bool(getattr(conn, "exit_upstream_sent", False))}

    def _retire_moved_port_sessions(self, machine_id: str) -> None:
        """Close the idle sessions on a machine started on a local link port it
        no longer serves (the remote layer's eviction path: each resumes at its
        next message). Loop-side and cheap: a scan of the remote sessions."""
        from core.session.session_manager import _get_remote_layer
        layer = _get_remote_layer()
        if layer.moved_port_idle_sessions(machine_id):
            spawn(layer.retire_moved_port_sessions(machine_id),
                  name="retire_moved_port_sessions", owner="satellite_connection")

    def is_connected(self, machine_id: str) -> bool:
        """A socket to send on: the transport's question. Whether the
        machine is there for a person or for routing is
        ``remote_status.machine_state`` (``is_reachable``)."""
        return machine_id in self._connections

    def is_compute(self, machine_id: str) -> bool:
        """Whether the connected machine is a compute machine (set at its
        sign-in from its row); False for a machine that is not connected."""
        conn = self._connections.get(machine_id)
        return bool(conn is not None and conn.compute)

    def compute_machine_ids(self) -> frozenset[str]:
        """The connected compute machines. Over a copy of the table: the
        balancer reads it from a worker thread while the loop registers and
        drops connections."""
        return frozenset(mid for mid, c in list(self._connections.items()) if c.compute)

    def shares_folders(self, machine_id: str) -> bool:
        """Whether the connected machine is a compute machine that works on
        the platform's own folders (one beside the platform): nothing syncs
        to it and nothing it reports changed is applied."""
        conn = self._connections.get(machine_id)
        return bool(conn is not None and conn.compute and not conn.own_copy)

    def compute_address(self, machine_id: str) -> str:
        """The address a connected compute machine on another server signed
        in from, ``""`` for one beside the platform (``placement.compute_own_copy``
        reads it)."""
        conn = self._connections.get(machine_id)
        return conn.compute_address if conn is not None else ""

    def owns_copy(self, machine_id: str) -> bool:
        """Whether the connected machine is a compute machine on another host,
        with its own copy of the folders (``placement.compute_own_copy``)."""
        conn = self._connections.get(machine_id)
        return bool(conn is not None and conn.compute and conn.own_copy)

    def takes_tools(self, machine_id: str) -> bool:
        """Whether the platform installs tools on the connected machine: a
        paired computer, a compute machine on another host, and one beside
        the platform that claimed a tools folder of its own. One that shares
        the platform's folders and claims none is sent no tool."""
        conn = self._connections.get(machine_id)
        return bool(conn is not None and (not conn.compute or conn.own_copy or conn.own_tools))

    def builds_own_tools(self, machine_id: str) -> bool:
        """Whether the connected machine is the compute machine beside the
        platform that keeps the community tools in a folder of its own: the
        platform sends it those tools alone, never a file."""
        conn = self._connections.get(machine_id)
        return bool(conn is not None and conn.compute and conn.own_tools)

    def building_machine(self) -> str:
        """The connected compute machine an install's build runs on: the one
        beside the platform that builds its own tools, else one on another
        host (an install with no machine of its own), ``""`` when none is
        connected. Over a copy of the table (``compute_machine_ids``)."""
        conns = list(self._connections.items())
        for machine_id, conn in conns:
            if conn.compute and conn.own_tools:
                return machine_id
        return next((machine_id for machine_id, conn in conns if conn.compute and conn.own_copy), "")

    def debit_reported_session(self, machine_id: str) -> None:
        """Optimistically decrement the cached heartbeat session count after
        the proxy closes a session on this machine — the capacity pre-check
        would otherwise read the STALE count until the next heartbeat and
        (a) refuse a spawn whose room eviction just reclaimed, or (b) keep
        evicting past the needed headroom. Approximate by design: the next
        heartbeat overwrites with the satellite's true count."""
        conn = self._connections.get(machine_id)
        if conn is not None and conn.reported_sessions > 0:
            conn.reported_sessions -= 1

    def machine_at_capacity(self, machine_id: str) -> bool:
        """Soft pre-check: True when the satellite reports it's at/over its
        effective session ceiling — the admin override (remote_machines.max_sessions)
        if set, else the satellite's own reported recommendation. Fail-OPEN on
        unknown (no connection / no cap / no count); the satellite's hard reject in
        session_manager is the real backstop, so a stale or zero count never blocks."""
        conn = self._connections.get(machine_id)
        if not conn:
            return False
        # Admin override from the per-connection cache (filled off-loop at
        # register, refreshed by note_max_sessions) — never a DB read here.
        # Without one, a machine that reports its memory starts by memory
        # (``core/concurrency_paired``): the count limits only one that does not.
        cap = getattr(conn, "max_sessions", None)
        if cap is None and conn.memory:
            return False
        if cap is None:
            rec = (conn.capabilities or {}).get("recommended_max_sessions")
            cap = int(rec) if rec else None
        if not cap:
            return False
        return conn.reported_sessions >= cap

    def concurrency_stats(self) -> list[dict]:
        """Per-satellite live session counts + load for the admin dashboard.
        Sourced from the heartbeat (authoritative — includes interactive +
        native-CLI/otodock sessions), NOT proxy-side session_queues (which are
        blind to those). Consumed by core.concurrency.get_stats()['satellites']."""
        out: list[dict] = []
        for mid, conn in list(self._connections.items()):
            caps = conn.capabilities or {}
            rec = caps.get("recommended_max_sessions")
            # Cached at register (off-loop); no DB read on the loop.
            db_max = getattr(conn, "max_sessions", None)
            by_memory = bool(conn.memory) and not db_max
            out.append({
                "machine_id": mid,
                "name": getattr(conn, "name", "") or mid[:8],
                "online": True,
                "active_sessions": conn.reported_sessions if conn.sessions_reported else None,
                "max_sessions": int(db_max) if db_max else (int(rec) if rec and not by_memory else None),
                "cpu_pct": (conn.load or {}).get("cpu_pct", 0.0),
                "mem_pct": (conn.load or {}).get("mem_pct", 0.0),
                **machine_memory.stats_fields(conn),
            })
        return out

    def is_session_stream_attached(self, machine_id: str, session_id: str) -> bool:
        """Whether the session's event queue is reachable — attached to the
        current connection OR held in the reconnect-grace area (a WS
        drop that may still reconnect). Grace-held counts as attached so the
        dashboard reap treats it as 'reconnecting', not a severed zombie. False
        here means the stream is genuinely severed (grace expired or never
        held) — used to reap a wedged pump on resume."""
        conn = self._connections.get(machine_id)
        if conn and session_id in conn.session_queues:
            return True
        return self.is_session_in_grace(machine_id, session_id)

    def get_connected_machines(self) -> list[str]:
        return list(self._connections.keys())

    def satellite_supports_pty(self, machine_id: str) -> bool:
        """True if the connected satellite advertises the interactive-PTY
        capability — it handles ``pty_open``/``pty_input``/``pty_resize``/
        ``pty_close`` and streams ``pty_output``. When False (a Windows
        machine without pywinpty), remote interactive falls back to headless
        ``-p`` instead of hanging on a ``pty_open`` the satellite never
        answers."""
        conn = self._connections.get(machine_id)
        return bool(conn and conn.capabilities.get("interactive_pty"))

    def satellite_session_home_dirs(self, machine_id: str) -> frozenset[str]:
        """The engine folders where the connected satellite makes a session a
        home of its own when the start asks (``placement.home_dirs`` of its
        report): an older one runs every session of a scope from its shared
        folder."""
        conn = self._connections.get(machine_id)
        return placement.home_dirs(conn.capabilities) if conn else frozenset()

    def satellite_os(self, machine_id: str) -> str:
        """The connected satellite's OS as it reports in capabilities
        (``platform.system().lower()`` → ``"windows"`` / ``"linux"`` / ``"darwin"``),
        or ``""`` if unknown/offline. Used to scope OS-specific interactive-PTY
        workarounds (e.g. the Windows-ConPTY cold-submit backstop)."""
        conn = self._connections.get(machine_id)
        return str(conn.capabilities.get("os", "")) if conn else ""

    def satellite_engines(self, machine_id: str) -> frozenset[str]:
        """The engine ids (``execution_path`` values) the connected satellite's
        CODE can dispatch — its advertised ``engines`` capability, empty when
        the field is missing or malformed. Binary presence is a different fact
        (``installed_clis`` / ``cli_status``): the pin reconcile may install a
        pinned binary after auth, so a spawn is never gated on it. Empty for a
        machine that is not connected."""
        conn = self._connections.get(machine_id)
        raw = conn.capabilities.get("engines") if conn else None
        if not isinstance(raw, list):
            return frozenset()
        return frozenset(
            e for e in raw[:_ENGINES_MAX]
            if isinstance(e, str) and 0 < len(e) <= _ENGINE_ID_MAX_LEN
        )

    def reported_cli_version(self, machine_id: str, binary: str) -> str:
        """The version of the CLI ``binary`` (an engine's ``runtime.binary``)
        the connected satellite's pin reconcile last reported
        (``cli_status``), its ``x.y.z`` alone: ``"codex-cli 0.177.4"`` reads
        ``"0.177.4"``. ``""`` when the machine is not connected, the reconcile
        has not reported yet, or the report holds no version."""
        conn = self._connections.get(machine_id)
        clis = conn.capabilities.get("cli_status") if conn else None
        entry = clis.get(binary) if isinstance(clis, dict) else None
        raw = entry.get("version") if isinstance(entry, dict) else None
        found = _CLI_VERSION_RE.search(raw) if isinstance(raw, str) else None
        return found.group(1) if found else ""

    def expect_update_ack(self, machine_id: str) -> asyncio.Future:
        """The future an online update push waits on: resolved with the
        target version when the satellite says it read the push."""
        fut = asyncio.get_running_loop().create_future()
        old = self._update_acks.get(machine_id)
        if old is not None and not old.done():
            old.cancel()
        self._update_acks[machine_id] = fut
        return fut

    def satellite_version(self, machine_id: str) -> str:
        """The connected satellite's reported SATELLITE_VERSION, or ``""`` when
        it is offline or never reported one (user-facing messages)."""
        conn = self._connections.get(machine_id)
        return str(getattr(conn, "satellite_version", "") or "") if conn else ""

    def satellite_name(self, machine_id: str) -> str:
        """The connected satellite's display name, falling back to the short
        machine id (user-facing messages)."""
        conn = self._connections.get(machine_id)
        name = str(getattr(conn, "name", "") or "") if conn else ""
        return name or placement.log_id(machine_id)

    def satellite_restores_holds(self, machine_id: str) -> bool:
        """True for the satellite that decides a ``windows-hash-hold``: a
        Windows one, which hashes every file and lists what it cannot read."""
        from core import host_os
        row = host_os.of(self.satellite_os(machine_id))
        return row is not None and row.name == host_os.WINDOWS
