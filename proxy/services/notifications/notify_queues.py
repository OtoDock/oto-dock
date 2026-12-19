"""The two queues of one dashboard connection: the bounded notify queue (what a full
queue sheds first, what it never sheds, which frames replace their elder) and the
live-app queue, with the guarded put every sender uses."""

import asyncio
import collections
import logging
import time

from ws import wire_events as wire

logger = logging.getLogger("otodock.notifications")


# Frames a live queue holds before it starts evicting: a burst beyond this
# is a page nobody can follow.
LIVE_QUEUE_MAX = 256


NOTIFY_QUEUE_MAX = 1024


# What a full notify queue sheds, least valuable first. A frame of these
# kinds is superseded by the next of its key, a reconnect's snapshot or the
# next poll of the list it refreshes.
_NOTIFY_EVICT_ORDER = (
    wire.CHAT_STATUS, wire.CHAT_READ,
    wire.INSTALL_PROGRESS, wire.INSTALL_HEARTBEAT, wire.TRANSFER_PROGRESS,
    wire.CHAT_MOVE_PROGRESS, wire.WARMUP_HEARTBEAT, wire.SATELLITE_UPDATE_SYNC,
    wire.FILE_UPDATED, wire.CHAT_ROWS, wire.GOAL_UPDATE,
)


# Never evicted: the internal kinds carry turns and prompts, a notification
# is the inbox's alert, the end-of-turn ping has no second channel, and a
# terminal lifecycle frame is replayed only by a reconnect.
_NOTIFY_KEEP = frozenset({
    wire.NOTIFY_SERVER_KICK, wire.NOTIFY_BG_NUDGE, wire.NOTIFY_BG_COMMAND_NUDGE,
    wire.NOTIFY_LIVENESS_CLEAR, wire.NOTIFY_CHAT_UI_FRAME, wire.NOTIFY_TASK_RESULT_PROMPT,
    wire.NOTIFY_CONTINUATION_PROMPT, wire.NOTIFY_LOCATION_REQUEST,
    wire.NOTIFICATION, wire.NOTIFICATION_SILENT, wire.NOTIFICATION_COUNT, wire.SHARE_INBOX,
    wire.TURN_COMPLETE, wire.BG_AGENT_DONE,
    wire.INSTALL_DONE, wire.INSTALL_FAILED, wire.MCP_INSTALL_FAILED,
    wire.TRANSFER_DONE, wire.TRANSFER_STATE, wire.TRANSFER_MACHINE_STATE,
    wire.SATELLITE_UPDATED, wire.SATELLITE_UPDATE_FAILED, wire.CHAT_MOVED,
})


# The broadcast copies the drain discards (the acting socket holds its own
# copy, ws/dashboard_server_events._DIRECT_COPY_ONLY): never queued.
_NOTIFY_REFUSED = frozenset({wire.TITLE_UPDATED, wire.ENGINE_SWITCHED})


_NOTIFY_STATUS = frozenset({wire.CHAT_STATUS, wire.CHAT_READ})


_NOTIFY_DROP_LOG_S = 60.0


def _notify_coalesce_key(frame: dict) -> tuple | None:
    """The key under which a queued frame is replaced by a newer one of the
    same kind, or None for a frame that is never coalesced."""
    t = frame.get("type")
    if t in _NOTIFY_STATUS or t in (wire.WARMUP_HEARTBEAT, wire.CHAT_ROWS,
                                    wire.CHAT_MOVE_PROGRESS):
        return (t, frame.get("chat_id"))
    if t in (wire.INSTALL_PROGRESS, wire.INSTALL_HEARTBEAT):
        return (t, frame.get("machine_id"), frame.get("agent"))
    if t == wire.TRANSFER_PROGRESS:
        return (t, frame.get("transfer_id") or frame.get("id"))
    if t == wire.SATELLITE_UPDATE_SYNC:
        return (t,)
    if t == wire.MACHINE_LINK:
        return (t, frame.get("machine_id"))
    return None


class NotifyQueue(asyncio.Queue):
    """The per-connection notify queue, bounded.

    Drained between the viewed chat's turns (a streaming socket runs only
    the turn-free frames mid-turn and holds the rest), so a long turn beside a
    chatty broadcast source could grow it without limit. Three rules keep
    it small before anything is lost: a status, read-receipt, progress,
    heartbeat or chat-rows frame replaces the queued one of its key (in
    place, so order holds); the two broadcast copies the drain discards are refused; and
    past ``NOTIFY_QUEUE_MAX`` the oldest frame of the least valuable kind
    present is evicted (``_NOTIFY_EVICT_ORDER``), never one of
    ``_NOTIFY_KEEP``. When only kept frames wait, a new evictable frame is
    dropped and a new kept frame is queued past the bound. ``put`` never
    blocks. An evicted status frame marks the queue ``stale``: the
    connection's drain then purges the queued status frames and sends a
    fresh ``chat_status_snapshot`` so the client's dots converge.
    """

    # asyncio.Queue's own state, which this subclass reorders in place
    # (typeshed declares none of it).
    _queue: collections.deque[dict]
    _getters: collections.deque[asyncio.Future]

    def __init__(self, bound: int = NOTIFY_QUEUE_MAX) -> None:
        super().__init__()
        self.bound = bound
        self.stale = False
        self.dropped = 0
        self._dropped_since_log = 0
        self._logged_at = 0.0

    def put_nowait(self, item: dict) -> None:
        kind = item.get("type") if isinstance(item, dict) else None
        if kind in _NOTIFY_REFUSED:
            return
        key = _notify_coalesce_key(item) if kind else None
        if key is not None:
            for i, queued in enumerate(self._queue):
                if _notify_coalesce_key(queued) == key:
                    self._queue[i] = item
                    return
        if self.qsize() >= self.bound and kind not in _NOTIFY_KEEP:
            victim = self._victim()
            if victim is None:
                self._drop(item)
                return
            evicted = self._queue[victim]
            del self._queue[victim]
            self._drop(evicted)
        super().put_nowait(item)

    async def put(self, item: dict) -> None:
        self.put_nowait(item)

    def _victim(self) -> int | None:
        for kind in _NOTIFY_EVICT_ORDER:
            for i, queued in enumerate(self._queue):
                if queued.get("type") == kind:
                    return i
        for i, queued in enumerate(self._queue):
            if queued.get("type") not in _NOTIFY_KEEP:
                return i
        return None

    def _drop(self, frame: dict) -> None:
        self.dropped += 1
        self._dropped_since_log += 1
        if frame.get("type") in _NOTIFY_STATUS:
            self.stale = True
        now = time.monotonic()
        if now - self._logged_at >= _NOTIFY_DROP_LOG_S:
            logger.warning(
                "notify queue full (%d): dropped %d frame(s) in the last minute, the newest a %s",
                self.bound, self._dropped_since_log, frame.get("type"),
            )
            self._logged_at = now
            self._dropped_since_log = 0

    def purge_status(self) -> int:
        """Drop every queued status frame (a snapshot replaces them) and
        clear ``stale``. Returns how many went."""
        kept = [f for f in self._queue if f.get("type") not in _NOTIFY_STATUS]
        gone = len(self._queue) - len(kept)
        self._queue.clear()
        self._queue.extend(kept)
        self.stale = False
        return gone

    def unget(self, items: list[dict]) -> None:
        """``items`` back at the FRONT, in their order: a stream loop read
        them during a turn and may not run them there (a server turn, the
        viewed chat's own status). Past the bound they stay (each was
        counted when it was first queued; an evictable one at the front is
        the next victim of its kind), and a getter waiting on an empty
        queue is woken."""
        for item in reversed(items):
            self._queue.appendleft(item)
        if items:
            self._wakeup_next(self._getters)  # type: ignore[attr-defined]  # typeshed omits asyncio.Queue's private _wakeup_next


class LiveQueue:
    """The per-connection queue for live-app frames. A state frame for an
    app replaces the one still waiting for that app (the higher rev wins,
    so state occupies one slot per app), an open frame is never evicted,
    and a full queue drops its oldest push first: a burst of pushes nobody
    could follow yields to the frames that still matter. ``put`` is
    synchronous and never blocks the writer; ``get`` parks one reader."""

    def __init__(self, maxsize: int = LIVE_QUEUE_MAX) -> None:
        self._items: collections.deque[dict] = collections.deque()
        self._maxsize = maxsize
        self._waiter: asyncio.Future | None = None

    def __len__(self) -> int:
        return len(self._items)

    def put(self, frame: dict) -> bool:
        ftype = frame.get("type")
        if ftype == wire.APP_STATE:
            app_id = frame.get("app_id")
            for i, item in enumerate(self._items):
                if item.get("type") == wire.APP_STATE and item.get("app_id") == app_id:
                    if int(frame.get("rev") or 0) >= int(item.get("rev") or 0):
                        self._items[i] = frame
                    self._wake()
                    return True
        if ftype == wire.CATALOG and frame.get("snapshot") is not None:
            # A catalog snapshot supersedes whatever waits for the same feed:
            # the queued snapshot and every delta before it.
            key = (frame.get("agent"), frame.get("feed"))
            kept = [item for item in self._items
                    if not (item.get("type") == wire.CATALOG
                            and (item.get("agent"), item.get("feed")) == key)]
            self._items = collections.deque(kept)
        if len(self._items) >= self._maxsize:
            # Evict in order of what matters least: the oldest push, then the
            # oldest catalog delta, then the oldest of anything but an open
            # (an open frame is never the victim); refuse when only opens wait.
            victim = None
            for kind in (wire.APP_PUSH, wire.CATALOG):
                victim = next(
                    (i for i, item in enumerate(self._items) if item.get("type") == kind),
                    None,
                )
                if victim is not None:
                    break
            if victim is None:
                victim = next(
                    (i for i, item in enumerate(self._items) if item.get("type") != wire.OPEN_APP),
                    None,
                )
            if victim is None:
                return False
            if ftype == wire.APP_PUSH and self._items[victim].get("type") != wire.APP_PUSH:
                return False
            del self._items[victim]
        self._items.append(frame)
        self._wake()
        return True

    def get_nowait(self) -> dict | None:
        return self._items.popleft() if self._items else None

    async def get(self) -> dict:
        while not self._items:
            self._waiter = asyncio.get_running_loop().create_future()
            try:
                await self._waiter
            finally:
                self._waiter = None
        return self._items.popleft()

    def _wake(self) -> None:
        waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)


async def _safe_put(queue: asyncio.Queue, message: dict) -> bool:
    """Try ``queue.put(...)`` and swallow + log any exception. Returns True on success."""
    try:
        await queue.put(message)
        return True
    except RuntimeError as e:
        logger.debug("WS queue put failed: %s", e)
        return False
