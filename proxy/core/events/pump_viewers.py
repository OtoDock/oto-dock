"""What a pump's attached consumers get: attach and detach (a dashboard viewer's queue is
bounded), the frames forwarded to every queue, and the live state's text and thinking the
handlers keep for a viewer that reconnects. The delta window, the delivery and its cap stay
in ``stream_pump`` beside the constants and the clock its goldens patch there."""

import asyncio
import contextlib
from typing import cast

from core.events.common_events import THINKING
from core.events.pump_event_handlers import PumpEventHandlers
from ws import wire_events as wire


class _ViewerQueue(asyncio.Queue):
    """One subscriber's queue. Only ``bounded`` ones (dashboard viewers) are
    cut at ``_VIEWER_QUEUE_MAX``; phone and duplex keep every frame (their
    consumers speak the text)."""

    def __init__(self, bounded: bool) -> None:
        super().__init__()
        self.bounded = bounded
        self.overflowed = False


class PumpViewersMixin(PumpEventHandlers):
    """Attach, detach and forward to a pump's consumers; the live text and thinking they see."""

    @property
    def has_viewers(self) -> bool:
        """Whether any consumer (a dashboard viewer, a phone or duplex
        stream) is attached to the pump now."""
        return bool(self._ws_queues)

    def attach(self, *, bounded: bool = False) -> asyncio.Queue:
        """Attach a WS consumer. Returns queue to read pump events from.

        Fan-out: every attached consumer gets every frame. A second viewer
        (another device/tab of the same user, or a teammate on a shared chat)
        must never displace the first — the old single-slot steal made the
        viewers' 3s `_task_pump_poll` fight over the stream, wholesale-reloading
        the chat on every takeover (the "chat refreshes mid-generation" bug).

        The pending delta goes to the existing viewers BEFORE the new queue
        joins: the newcomer's live_state snapshot already holds its text.
        ``bounded`` (dashboard viewers) caps the queue (``_ViewerQueue``). A
        pump that already ended answers ``pump_ended`` at once.
        """
        self._flush_deltas()
        q = _ViewerQueue(bounded)
        if self._ended:
            q.put_nowait({"pump_type": wire.PUMP_ENDED})
        self._ws_queues.append(q)
        return q

    def detach(self, q: asyncio.Queue):
        """Detach ONE WS consumer's queue. Pump continues independently.

        ``q`` is the queue the caller received from :meth:`attach` — removing
        it never touches other viewers' queues, so a stale detach (an old
        socket's close path racing a new viewer) is inherently harmless.
        """
        with contextlib.suppress(ValueError):
            self._ws_queues.remove(cast("_ViewerQueue", q))

    async def _forward(self, item: dict):
        """Forward event to every attached WS subscriber."""
        self._flush_deltas()
        self._deliver(item)

    async def _forward_event(self, event_type: str, payload: dict):
        """Forward a CommonEvent as the frame the catalogue names for it
        (``wire.WIRE_OF_EVENT``), the payload spread in."""
        await self._forward({"pump_type": wire.PUMP_WS_EVENT,
                             "event": {"type": wire.WIRE_OF_EVENT[event_type], **payload}})

    def push_ws_event(self, event: dict) -> bool:
        """External push (scheduler / session_state): fan a ready-made ws_event
        to every attached subscriber. Returns whether anyone received it."""
        if not self._ws_queues:
            return False
        self._flush_deltas()
        self._deliver({"pump_type": wire.PUMP_WS_EVENT, "event": event})
        return True

    def _live_append_text(self, live: dict, text: str, note: bool | None = None):
        """Append text to the last text block in live_blocks when it is of the
        same kind (a progress note or not; ``None``: either), or create a new
        one (also instead of one a checkpoint in flight will trim)."""
        blocks = live["live_blocks"]
        last = blocks[-1] if blocks else None
        if (last is not None and last.get("type") == wire.LIVE_TEXT and id(last) not in self._checkpoint_trims
                and (note is None or bool(last.get("note")) == note)):
            last["content"] += text
        else:
            blocks.append({"type": wire.TEXT, "content": text, **({"note": True} if note else {})})

    async def _clear_orphan_thinking(self, live: dict | None):
        """Real output started while a progress-only thinking was still live.

        Defensive for CLI shapes that send `thinking_tokens` pings without the
        empty thinking block's phase=end (the confirmed Opus 4.7+/4.8 shape
        DOES send start+end, so this is normally a no-op — real flows clear at
        phase=end first, and `_thinking_text` is only non-empty when content
        actually streamed, which always ends with its own phase=end)."""
        if live and live.get("thinking_active") and not self._thinking_text:
            live["thinking_active"] = False
            live["thinking_tokens"] = 0
            await self._forward_event(THINKING, {"phase": "end", "text": ""})
