"""One machine's socket: its connection state (``SatelliteConnection``), the two send lanes
(control frames, bulk file bytes) and the writer that drains them, the byte room and the bulk
credit that pace them, and the drop of a reader that falls behind."""

import asyncio
import contextlib
import itertools
import json
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from fastapi import WebSocket

from core.background import spawn
from core.remote.satellite_admin_alerts import SatelliteAdminAlertsMixin
from core.remote.satellite_file_transfer import SatelliteFileTransferMixin
from core.remote.satellite_grace import SatelliteGraceMixin

logger = logging.getLogger("otodock.satellite")


# What a connection may hold for its writer: this many frames, and
# ``config.SAT_SEND_QUEUE_MAX_BYTES`` of their strings. A machine whose queue
# stays above either for ``_SLOW_READER_GRACE_S``, or passes four times
# either at any moment, reads too slowly: it is dropped (``_drop_slow_reader``)
# and catches up at its reconnect. No frame is dropped while it is kept. A
# burst a healthy machine drains (a scrub's deletes) trips nothing.
_SEND_QUEUE_SIZE = 10_000


_SLOW_READER_GRACE_S = 10.0


_SLOW_READER_HARD_FACTOR = 4


_FRAME_OVERHEAD_BYTES = 64

# Each connection's place among every connection of the process: a later link
# has a larger number.
_links = itertools.count(1)


# A producer that can wait (a tunneled response's chunks) waits while the
# connection holds this much: the upstream is read as fast as the machine
# takes it.
ROOM_BYTES = 8 * 1024 * 1024


def _frame_cost(obj, depth: int = 0) -> int:
    """The bytes a frame's strings hold, at any depth (a ``sync_mcps``
    frame's tarballs sit three levels down)."""
    if isinstance(obj, str):
        return len(obj)
    if depth >= 8:
        return 0
    if isinstance(obj, dict):
        return sum(_frame_cost(v, depth + 1) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return sum(_frame_cost(v, depth + 1) for v in obj)
    return 0


# The bulk credit's measurement: a connection is slow when its credit has been
# busy for this long and the acks of that window carried less than
# _SLOW_ACK_BYTES of file bytes (push_file then sends smaller chunks).
_RATE_WINDOW_S = 2.0


_SLOW_ACK_BYTES = 2 * 1024 * 1024


class CreditFailed(RuntimeError):
    """The connection's bulk credit is gone: the connection was replaced or
    dropped, and nothing may be sent on it any more."""


class _BulkCredit:
    """The file bytes of bulk frames handed to one connection and not yet
    answered by the satellite, bounded by ``cap``.

    The protocol's own ping and pong queue behind every byte already handed
    to the transport (uvloop, the kernel, a reverse proxy, the router), so
    without a bound a large transfer on a slow uplink holds a pong past its
    30 s deadline and the keepalive closes a healthy socket. With the credit
    no more than ``cap`` of file bytes (a third more on the wire) sits ahead
    of a pong. A frame goes alone when nothing is in flight, so a frame
    above the cap is never stuck.

    Admission is first come, first served: a frame waits behind every
    earlier waiter, a release wakes the head only, and a cancelled waiter
    leaves its place to the next, so no push starves another. Every frame's
    bytes come back exactly once, by the done callback of its ack future
    (``push_file``)."""

    def __init__(self, cap: int | None = None):
        if cap is None:
            import config
            cap = int(getattr(config, "BULK_CREDIT_BYTES", 1024 * 1024))
        self.cap = max(1, cap)
        self.inflight = 0
        self.slow = False
        self._tickets: deque[tuple[int, asyncio.Future]] = deque()
        self._failed: CreditFailed | None = None
        self._acked: deque[tuple[float, int]] = deque()
        self._busy_since: float | None = None

    def _fits(self, n: int) -> bool:
        return self.inflight == 0 or self.inflight + n <= self.cap

    def _grant(self, n: int) -> None:
        if self.inflight == 0:
            self._busy_since = time.monotonic()
        self.inflight += n

    def try_take(self, n: int) -> bool:
        """Take ``n`` bytes at once when nobody waits and they fit. Raises
        ``CreditFailed`` once the connection is gone."""
        if self._failed is not None:
            raise self._failed
        if not self._tickets and self._fits(n):
            self._grant(n)
            return True
        return False

    def reserve(self, n: int) -> "asyncio.Future | None":
        """Take ``n`` bytes at once (None), or queue a ticket now and return
        the future its grant resolves. Raises ``CreditFailed`` once the
        connection is gone. A caller that stops waiting hands the future to
        ``abandon``."""
        if self.try_take(n):
            return None
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._tickets.append((n, fut))
        return fut

    def abandon(self, n: int, fut: asyncio.Future) -> None:
        """The holder of ``reserve``'s future stopped waiting: a grant comes
        back, a waiting ticket leaves its place to the next."""
        if fut.done() and not fut.cancelled() and fut.exception() is None:
            self.release(n, acked=False)
            return
        if not fut.done():
            fut.cancel()
        with contextlib.suppress(ValueError):
            self._tickets.remove((n, fut))
        if self._failed is None:
            self._wake()

    async def take(self, n: int) -> None:
        """Wait until ``n`` bytes may go. Raises ``CreditFailed`` once the
        connection is gone."""
        fut = self.reserve(n)
        if fut is None:
            return
        try:
            await asyncio.shield(fut)
        except BaseException:
            self.abandon(n, fut)
            raise

    def _wake(self) -> None:
        while self._tickets:
            n, fut = self._tickets[0]
            if fut.done():
                self._tickets.popleft()
                continue
            if not self._fits(n):
                return
            self._tickets.popleft()
            self._grant(n)
            fut.set_result(None)

    def release(self, n: int, *, acked: bool) -> None:
        """Return ``n`` bytes. ``acked``: the satellite applied them (they
        count towards the rate)."""
        self.inflight = max(0, self.inflight - n)
        now = time.monotonic()
        if acked:
            self._acked.append((now, n))
            self._measure(now)
        if self.inflight == 0:
            self._busy_since = None
        if self._failed is None:
            self._wake()

    def _measure(self, now: float) -> None:
        while self._acked and now - self._acked[0][0] > _RATE_WINDOW_S:
            self._acked.popleft()
        if self._busy_since is not None and now - self._busy_since >= _RATE_WINDOW_S:
            self.slow = sum(n for _, n in self._acked) < _SLOW_ACK_BYTES

    def is_slow(self) -> bool:
        """The last measurement: the link moved less than _SLOW_ACK_BYTES
        per _RATE_WINDOW_S while busy (kept until the next one)."""
        self._measure(time.monotonic())
        return self.slow

    def fail_all(self, why: str = "connection closed") -> None:
        """The connection is gone: every waiter and every later ``take``
        raises."""
        self._failed = CreditFailed(why)
        while self._tickets:
            _n, fut = self._tickets.popleft()
            if not fut.done():
                fut.set_exception(self._failed)


class _XferToken:
    """Rides a bulk frame on the lane: the writer drops the frame unsent
    once its push cancelled it."""
    __slots__ = ("cancelled",)

    def __init__(self) -> None:
        self.cancelled = False


#: How many of a connection's last clock measures its offset is the smallest
#: of: a heartbeat is stamped when the machine makes it and read after its wait
#: on the machine's lane, and that wait reads as skew (about ten minutes of
#: heartbeats).
CLOCK_MEASURES = 30


@dataclass
class SatelliteConnection:
    """Per-machine connection state."""
    machine_id: str
    ws: WebSocket
    connected_at: float = field(default_factory=time.monotonic)
    # Its place among the process' links (``_links``): what went out on an
    # earlier one can no longer land.
    link: int = field(default_factory=lambda: next(_links))
    last_heartbeat: float = field(default_factory=time.monotonic)
    # Signed clock offset (proxy_utc − satellite_utc, seconds): the smallest of
    # the connection's last ``CLOCK_MEASURES`` measures (``machines.note_clock``),
    # each from a heartbeat's UTC ``timestamp``. Used by the file-sync merge to
    # adjust the satellite's epoch mtimes into the proxy clock before ordering a
    # divergence. None until the first measure → the merge treats divergences
    # as un-orderable (platform-wins). See ``core/remote/sync/merge.py``.
    clock_offset: float | None = None
    clock_measures: deque = field(default_factory=lambda: deque(maxlen=CLOCK_MEASURES))
    # Set by the connection's first measure: what waits for the clock waits here.
    clock_known: asyncio.Event = field(default_factory=asyncio.Event)
    # The platform sent this machine its own outgoing proxy at the sign-in
    # (``mcp_egress.exit_upstream_block``): its exit reaches the world through
    # it, known before the machine's first heartbeat says so.
    exit_upstream_sent: bool = False
    capabilities: dict = field(default_factory=dict)
    # Reported SATELLITE_VERSION from the auth message.
    satellite_version: str = ""
    # Wall-clock ISO of the last contact (auth or heartbeat). The DB's
    # ``last_seen`` is a COALESCED copy of this (HEARTBEAT_PERSIST_INTERVAL_S);
    # deregister / the heartbeat monitor persist the exact value on the way
    # down so the admin offline-alert downtime clock starts at the true last
    # contact.
    last_seen_iso: str = ""
    # Last status handed to the persister for this connection ("" = none yet)
    # + when the last ``last_seen`` write was requested (monotonic). Drive the
    # heartbeat coalescing in ``_maybe_persist_heartbeat``.
    persisted_status: str = ""
    last_seen_persisted_at: float = 0.0
    # Cached ``remote_machines`` columns read off-loop at register (and
    # refreshed by the admin endpoint via ``note_max_sessions``) so the
    # capacity pre-check and the admin stats never touch the DB on the loop.
    # ``max_sessions`` None = no admin override (fail-open, as before).
    max_sessions: int | None = None
    name: str = ""
    # Idle-sync: latest cheap STAT fingerprint per agent slug reported on the
    # heartbeat (`agent_fingerprints`), and the fingerprint as of the last COMPLETED
    # idle merge (`synced_fingerprints`). The periodic sweep runs the merge for a
    # connected-IDLE (machine, agent) only when latest != synced. `synced` seeds =
    # the first reported value (NO merge — initial catch-up is reconnect-sync /
    # session-start's job), so a proxy restart never triggers a merge burst.
    agent_fingerprints: dict[str, str] = field(default_factory=dict)
    synced_fingerprints: dict[str, str] = field(default_factory=dict)
    # Per-satellite budget telemetry from the heartbeat. ``load`` =
    # {"cpu_pct","mem_pct"} of the satellite host; ``reported_sessions`` = its live
    # session count (headless + interactive PTY + native-CLI/otodock). This is the
    # AUTHORITATIVE source for the admin per-satellite display + the soft capacity
    # pre-check — the proxy's own session_queues are blind to interactive/native-CLI.
    # The sign-in's own count (0.5.171) holds until the first heartbeat;
    # ``sessions_reported`` is False while neither gave one (the admin display
    # reads that as not known, never as 0).
    load: dict = field(default_factory=dict)
    reported_sessions: int = 0
    sessions_reported: bool = False
    # A compute machine's memory (0.5.173: at its sign-in and in every
    # heartbeat) and when it came (monotonic): the admission gates read it
    # for the sessions it runs (``core/concurrency``).
    memory: dict = field(default_factory=dict)
    memory_at: float = 0.0
    # The machine's memory guard (0.5.177): True while it runs, "stalled",
    # or None when the machine says nothing (an older satellite, a Mac).
    memory_guard: object = None
    # Per-session event queues: session_id -> asyncio.Queue
    session_queues: dict[str, asyncio.Queue] = field(default_factory=dict)
    # Each session's last numbered turn event on this link: (command id, _seq).
    turn_seqs: dict[str, tuple[str, int]] = field(default_factory=dict)
    # Track execution_path per session for event translation
    session_execution_paths: dict[str, str] = field(default_factory=dict)
    # Outbound send lanes — the writer task is the ONLY coroutine that touches
    # ws.send_text(). Multiple producers enqueue concurrently without racing on
    # the wire (WS frames are not coroutine-atomic). TWO lanes: ``send_queue``
    # carries CONTROL frames (commands, acks, pong, deletes, tunnel responses)
    # and ``bulk_queue`` carries file_push DATA chunks. The writer always drains
    # control first and re-checks it between every bulk frame, so a large
    # multi-chunk file push delays a command ack by at most one chunk. The
    # protocol's ping and pong bypass both lanes and queue behind every byte
    # already handed to the transport: ``bulk_credit`` bounds those bytes.
    # ``send_wakeup`` is set by enqueue_send to wake the writer
    # when either lane gains an item (lets it serve two lanes without cancelling
    # a blocking Queue.get()).
    send_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    bulk_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    send_wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    writer_task: asyncio.Task | None = None
    # What both lanes hold for the writer, counted at the enqueue and given
    # back when the writer takes a frame; when the count last went over the
    # bound (monotonic, None under it); the manager's hook for a reader
    # judged too slow, called once; and ``room``, set while the connection
    # holds less than ``ROOM_BYTES`` (a producer that can wait waits on it).
    queued_frames: int = 0
    queued_bytes: int = 0
    _costs: tuple[deque, deque] = field(default_factory=lambda: (deque(), deque()))
    over_since: float | None = None
    on_slow_reader: "Callable[[SatelliteConnection, str], None] | None" = None
    slow_dropped: bool = False
    room: asyncio.Event = field(default_factory=asyncio.Event)
    # The file bytes in flight on this connection (push_file) and the time
    # of its latest inbound transfer frame (an ack of a bulk frame or any
    # file_content, monotonic): a transfer waiting behind another one on a
    # moving link is not stalled.
    bulk_credit: _BulkCredit = field(default_factory=_BulkCredit)
    last_transfer_at: float = 0.0
    last_frame_at: float = 0.0
    # The machine's local link (the loopback tunnel its sessions call the
    # platform through), as the satellite reports it at auth and in each
    # heartbeat (``core/remote/tunnel_state.py``). ``tunnel_down_since`` is
    # monotonic.
    tunnel_ok: bool = True
    tunnel_rebinds: int = 0
    tunnel_error: str = ""
    tunnel_down_since: float | None = None
    # The platform's own machine (``remote_machines.pairing_scope`` compute),
    # set at its sign-in: one beside the platform shares its folder, so no
    # file flow and no fan-out ever names it, and the tunnel serves it the
    # gateway. ``own_copy``: a compute machine on another host, which works on
    # its own copy of the folders (``placement.compute_own_copy``).
    # ``own_tools``: one beside the platform that claimed a tools folder of
    # its own (``compute_tools: own``): it builds the community tools there.
    compute: bool = False
    own_copy: bool = False
    own_tools: bool = False
    compute_address: str = ""

    def __post_init__(self) -> None:
        self.room.set()

    async def enqueue_send(self, msg: dict, *, bulk: bool = False) -> None:
        """Queue a message for the writer task.

        ``bulk=True`` routes the message to the BULK lane (file_push data
        chunks) instead of the CONTROL lane; the writer always drains control
        first, so a large transfer can never delay command acks. Safe to call
        from any coroutine. Returns immediately — the actual ws.send happens
        inside `_writer_loop`.
        """
        self.enqueue_send_nowait(msg, bulk=bulk)

    def enqueue_send_nowait(self, msg: dict, *, bulk: bool = False) -> None:
        """``enqueue_send`` for a caller that cannot await (a cleanup path).
        Nothing is queued for a connection already dropped as a slow reader."""
        if self.slow_dropped:
            return
        queue = self.bulk_queue if bulk else self.send_queue
        cost = _FRAME_OVERHEAD_BYTES + _frame_cost(msg)
        queue.put_nowait(msg)
        self._costs[bulk].append(cost)
        self.queued_frames += 1
        self.queued_bytes += cost
        if self.queued_bytes >= ROOM_BYTES:
            self.room.clear()
        self._judge()
        # Wake the writer whichever lane received the item.
        self.send_wakeup.set()

    def _judge(self) -> None:
        import config
        max_bytes = int(getattr(config, "SAT_SEND_QUEUE_MAX_BYTES", 64 * 1024 * 1024))
        if self.queued_bytes <= max_bytes and self.queued_frames <= _SEND_QUEUE_SIZE:
            self.over_since = None
            return
        now = time.monotonic()
        if self.over_since is None:
            self.over_since = now
        hard = (self.queued_bytes > _SLOW_READER_HARD_FACTOR * max_bytes
                or self.queued_frames > _SLOW_READER_HARD_FACTOR * _SEND_QUEUE_SIZE)
        if hard or now - self.over_since >= _SLOW_READER_GRACE_S:
            self._slow_reader(
                f"{self.queued_frames} frame(s), {self.queued_bytes // 1024} KiB waiting"
                + ("" if hard else f" for {now - self.over_since:.0f} s"))

    def _slow_reader(self, why: str) -> None:
        if self.slow_dropped:
            return
        self.slow_dropped = True
        self.room.set()
        if self.on_slow_reader is not None:
            self.on_slow_reader(self, why)

    def frame_taken(self, bulk: bool) -> int:
        """The writer took a frame off a lane: its bytes come back. Returns
        the cost (a requeue after a failed send hands it to ``frame_back``)."""
        costs = self._costs[bulk]
        cost = costs.popleft() if costs else 0
        self.queued_frames = max(0, self.queued_frames - 1)
        self.queued_bytes = max(0, self.queued_bytes - cost)
        if self.queued_bytes < ROOM_BYTES:
            self.room.set()
        if self.over_since is not None:
            self._judge()
        return cost

    def frame_back(self, bulk: bool, msg: dict, cost: int) -> None:
        """A frame whose send failed goes back to its lane, counted again."""
        (self.bulk_queue if bulk else self.send_queue).put_nowait(msg)
        self._costs[bulk].append(cost)
        self.queued_frames += 1
        self.queued_bytes += cost


def _iso_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


class SatelliteWriterMixin(SatelliteFileTransferMixin, SatelliteGraceMixin, SatelliteAdminAlertsMixin):
    """The writer that drains a connection's two lanes, and the drop of a slow or broken reader."""

    async def _writer_loop(self, conn: SatelliteConnection) -> None:
        """Single coroutine that owns conn.ws.send_text() for one connection.

        Multiple producers (send_command, file_push, fire-and-forget, HTTP
        tunnel frames) all enqueue via conn.enqueue_send(). This task dequeues
        and writes serially so concurrent producers never interleave WS frames.

        TWO lanes, drained CONTROL-FIRST: a control frame is sent whenever one
        is ready, and the lane is re-checked between every bulk (file_push)
        frame — so a large multi-chunk transfer on the bulk lane can delay a
        command ack by at most one chunk, never the whole file. A bulk frame
        whose push was abandoned (its ``_xfer`` token cancelled) is dropped
        unsent. When both lanes are empty the writer clears + re-checks
        ``send_wakeup`` (closing the lost-wakeup window) then awaits it, so it
        never busy-waits and never cancels a blocking Queue.get().

        On send failure: re-queue the message to its own lane (slight
        reordering accepted over losing it) then trigger deregister so callers
        wake up immediately instead of waiting for the heartbeat monitor. A
        frame that cannot be encoded is not a send failure: it is dropped and
        its waiter failed (``_drop_unencodable``), the machine kept.
        """
        try:
            while True:
                # Control-first selection: prefer a ready control frame, else
                # take a single bulk frame, else sleep until a producer signals.
                lane = conn.send_queue
                try:
                    msg = lane.get_nowait()
                except asyncio.QueueEmpty:
                    lane = conn.bulk_queue
                    try:
                        msg = lane.get_nowait()
                    except asyncio.QueueEmpty:
                        conn.send_wakeup.clear()
                        # Re-check after clear: a producer that enqueued between
                        # the get_nowait misses above and the clear is caught
                        # here; one that enqueues after the clear re-sets the
                        # event we await below. No lost wakeup, no busy-wait.
                        if not (conn.send_queue.empty() and conn.bulk_queue.empty()):
                            continue
                        await conn.send_wakeup.wait()
                        continue
                cost = conn.frame_taken(lane is conn.bulk_queue)
                if not isinstance(msg, dict):
                    continue
                token = msg.pop("_xfer", None)
                if token is not None and token.cancelled:
                    continue
                try:
                    text = json.dumps(msg)
                except (TypeError, ValueError) as e:
                    # A frame that cannot be encoded is this frame's fault,
                    # never the socket's: drop it, keep the machine.
                    self._drop_unencodable(conn, msg, e)
                    continue
                try:
                    await conn.ws.send_text(text)
                except Exception as e:  # noqa: BLE001  # the writer loop's send: a raise would end the writer silently
                    logger.warning(
                        "Satellite %s writer send failed: %s; requeueing %s",
                        conn.machine_id[:8], e,
                        msg.get("type"),
                    )
                    conn.frame_back(lane is conn.bulk_queue, msg, cost)
                    # Fire-and-forget deregister: don't await ourselves.
                    # Identity-guarded — a send failure on a connection that
                    # a duplicate reconnect already replaced must not tear
                    # down the fresh one.
                    spawn(self.deregister(conn.machine_id, expected=conn),
                          name="deregister", owner="satellite_connection")
                    return
        except asyncio.CancelledError:
            return

    def _drop_unencodable(self, conn: SatelliteConnection, msg: dict, error: Exception) -> None:
        """Log a frame the writer could not encode and fail its waiter at once
        (a command's ack by ``command_id``, a file pull by ``request_id``)
        instead of leaving it to its timeout. A frame with no waiter here (a
        tunnel frame) is only logged; an online update push's ack (keyed by
        machine) is left to its timeout, the push being strings only."""
        kind = msg.get("type") or "frame"
        logger.error("Satellite %s: dropped a %s frame that could not be encoded: %s",
                     conn.machine_id[:8], kind, error)
        why = f"Satellite {conn.machine_id[:8]}: the {kind} request could not be encoded"
        entry = self._pending_acks.get(str(msg.get("command_id") or ""))
        if entry is not None and not entry[1].done():
            entry[1].set_exception(RuntimeError(why))
        st = self._pending_pulls.pop(str(msg.get("request_id") or ""), None)
        if st is not None:
            self._cleanup_pull_stream(st)
            if not st.future.done():
                st.future.set_exception(RuntimeError(why))

    def _on_slow_reader(self, conn: SatelliteConnection, why: str) -> None:
        spawn(self._drop_slow_reader(conn, why), name="drop_slow_reader",
              owner="satellite_connection")

    async def _drop_slow_reader(self, conn: SatelliteConnection, why: str) -> None:
        """A machine that reads slower than its queue fills is dropped, never
        buffered without end: its acks fail now, its sessions are held in
        the reconnect window, and what it missed is made up at its return
        (the names its lane owes it, its credentials, its sessions' frames).
        A socket that still drains sees close code 4008. One that is paused
        is cut without it."""
        logger.warning(
            "Satellite %s reads too slowly (%s); dropping it, it reconnects and catches up",
            conn.machine_id[:8], why,
        )
        await self.deregister(conn.machine_id, expected=conn)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(conn.ws.close(code=4008, reason="slow reader"), 5.0)
