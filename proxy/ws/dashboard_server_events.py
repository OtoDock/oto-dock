"""Server-initiated work delivered via the notify queue: notification forwards,
the server-kicked first turn, and bg-nudge / task-result review turns on their
originating chats.

ServerNotificationController is a mixin of ``DashboardConnection`` (ws/dashboard.py) — methods run
with the connection's full attribute state; nothing here is standalone.
Behavior is pinned by tests/session/test_ws_dashboard_*.
"""

import functools
import json
import logging
from typing import TYPE_CHECKING

import config
from core import work_gate
from core.events import chat_writer, input_queue
from core.events.common_events import photos_not_attached
from core.session import visibility as _vis
from core.session.session_manager import alive_holder
from storage import database as task_store
from storage.automation import run_status
from ws import chat_phase, wire_events as wire
from ws.dashboard_chat_text import TurnDeferred

if TYPE_CHECKING:
    from ws.dashboard_host import DashboardHost as _Host
else:
    _Host = object

if TYPE_CHECKING:  # the annotation below is a string; nothing runs at import
    from core.execution_layer import ExecutionLayer

logger = logging.getLogger("otodock")

# Frames whose per-user broadcast duplicates a direct send to the acting
# socket (``dashboard_chat_send`` / ``dashboard_dispatch``): dropped here as
# they always were — the golden masters pin one copy — until the broadcast
# names its origin connection.
_DIRECT_COPY_ONLY = frozenset({wire.TITLE_UPDATED, wire.ENGINE_SWITCHED})


# What a delegate result carries beyond its base keys: the worker's typed
# ending, a failed run's check verdict, the files the worker attached (both
# lists together, as the ladder writes them, an empty one included), the
# background work still running and a report-less end's flag. Every
# rebuild of the event from a notify item copies them through here, so no
# rung drops a key another keeps.
_RESULT_ENDING_KEYS = ("reason", "resets_at")
_RESULT_LIST_KEYS = ("files", "files_skipped")


def result_event_from_notify(notification: dict) -> dict:
    """The ``delegate_result`` event (the row's data and the frame without
    its ``type``) a ``task_result_prompt`` notify item carries: the base
    keys, the typed ending when the item has a reason, and every other extra
    present on it. The row and the frame themselves are the send's
    transaction's, never a socket's."""
    event = {
        "task_id": notification.get("task_id", ""),
        "task_name": notification.get("task_name", ""),
        "agent": notification.get("delegate_agent", ""),
        "output_text": notification.get("output_text", ""),
        "status": notification.get("status", run_status.COMPLETED),
    }
    if notification.get("reason"):
        event.update({k: notification[k] for k in _RESULT_ENDING_KEYS if k in notification})
    if notification.get("verdict"):
        event["verdict"] = notification["verdict"]
    if notification.get("worker_chat_id"):
        event["worker_chat_id"] = notification["worker_chat_id"]
    event.update({k: notification[k] for k in _RESULT_LIST_KEYS if k in notification})
    if notification.get("background_pending"):
        event["background_pending"] = notification["background_pending"]
    if notification.get("report_missing"):
        event["report_missing"] = True
    if notification.get("run_id"):
        event["run_id"] = notification["run_id"]
    return event


class ServerNotificationController(_Host):
    """Server-initiated work delivered via the notify queue: notification
    forwards, the server-kicked first turn, and bg-nudge / task-result
    review turns on their originating chats."""

    # The connection state this mixin assigns, declared where it assigns it:
    # the type checker reads an attribute a mixin assigns from the mixin
    # first. Annotations only (strings), no class attributes.
    _warmup_abort_chat: "str | None"
    _warmup_chat_id: "str | None"

    def _shows_chat(self, chat_id: str | None) -> bool:
        """Whether ``chat_id`` is the chat this socket shows: the one answer
        every frame of a chat sent outside a pump's stream and every server
        turn's viewed check read. A socket on no chat (the page's new-chat
        view, ``dashboard_bind.off_chat``) shows none."""
        return bool(chat_id) and chat_id == self.chat_id

    async def _item_chat(self, notification: dict) -> tuple[str, str | None]:
        """The chat and session a server item belongs to: the item's own
        chat, else the chat of its session. Never the chat this socket shows
        by default: an item that names neither is no chat's here (logged
        and dropped by the caller). The session falls back to the socket's
        only when the item's chat is the one it shows."""
        cid = notification.get("chat_id") or ""
        sid = notification.get("session_id") or None
        if not cid and sid:
            from storage.pg import run_db
            row = await run_db(task_store.get_chat_by_session, sid)
            cid = (row or {}).get("id") or ""
        if not cid:
            logger.warning("WS dashboard: notify item type=%r names no chat: dropped",
                           notification.get("type"))
        elif not sid and self._shows_chat(cid):
            sid = self.session_id
        return cid, sid

    async def _handle_server_notification(self, notification: dict):
        """Process a server-initiated item from the notify queue.

        A catalogued FRAME (``ws.wire_events.FRAMES``) is forwarded to the
        socket verbatim — notifications, file updates, the satellite update
        and install lifecycles, the transfer lifecycle, the end-of-turn
        alert, the chat status and read receipts, the post-turn goal, the
        interactive rows — after the three
        items that need a hand: ``chat_status`` (a stale streaming frame is
        dropped), ``bg_agent_done`` (narrowed to its key) and the
        ``location_request`` envelope (unwrapped). An internal kind
        (``NOTIFY_*``) runs its server turn or clears its badges; anything
        else is logged and dropped.
        """
        ntype = notification.get("type", "")

        if ntype == wire.CHAT_STATUS:
            # Per-chat live-dot signal (pump turn start/end, broadcast to every
            # connection of the chat owner) — forward so the sidebar dot
            # lights/clears for chats generating in the background. The notify
            # queue is only drained BETWEEN the viewed chat's turns, so a
            # turn-START "streaming" can sit queued for a whole turn and land
            # right after `done` — where the frontend's auto-attach reads it as
            # a fresh turn and pointlessly re-resumes the chat (a full-history
            # reload flash at every turn end). Drop a "streaming" whose chat no
            # longer has a live turn; its matching "ready" is right behind.
            if notification.get("status") == chat_phase.STREAMING:
                from core.events.stream_pump import _active_pumps
                from core.session import interactive_session
                cid = notification.get("chat_id") or ""
                pump = _active_pumps.get(cid)
                if pump is None or pump.is_done:
                    isess = interactive_session.find_live_for_chat(cid)
                    if isess is None or not isess.turn_open:
                        return
            await self._send(notification)
            return

        if ntype == wire.BG_AGENT_DONE:
            # Individual subagent completed — forward to frontend so it clears
            # that one widget by tool_use_id (order-independent, no FIFO).
            await self._send({"type": wire.BG_AGENT_DONE,
                         "tool_use_id": notification.get("tool_use_id", "")})
            return

        if ntype == wire.NOTIFY_LOCATION_REQUEST:
            # Forward location request to dashboard (fallback when no pump active)
            await self._send(notification.get("data", notification))
            return

        if ntype in _DIRECT_COPY_ONLY:
            # The acting socket already received this frame directly; the
            # broadcast copy meant for the user's OTHER tabs stays undelivered
            # until the broadcast carries its origin connection (a known
            # defect).
            return

        if ntype in wire.FRAMES:
            # Every other catalogued frame rides verbatim: the notification
            # toast or silent inbox bump, a shared file's change, the
            # satellite update and MCP-install lifecycles (into the machine
            # and install stores), the transfer lifecycle, the end-of-turn
            # ping, the read receipt, the post-turn goal, the interactive
            # history rows.
            await self._send(notification)
            return

        if ntype == wire.NOTIFY_SERVER_KICK:
            # The backgrounded warmup spawn (_spawn_tail) finished
            # and enqueued the server-owned FIRST turn. It runs here, in the main
            # loop (single socket reader). If the user is still on the warmed chat
            # we drive the full turn inline via _handle_chat (attachments,
            # cancelled-context, queued-message drain, streams to the socket); if
            # they navigated away during the spawn we run it HEADLESS on the warmed
            # chat so it lands there with no contamination of the viewed chat.
            kick_cid = notification.get("chat_id", "")
            kick_sid = notification.get("session_id")
            kick_text = notification.get("text", "")
            kick_images = notification.get("images", [])
            kick_files = notification.get("files", [])
            if not kick_cid or not (kick_text or kick_images or kick_files):
                return
            # The kick is taken: this socket's own warmup owes the chat
            # nothing more (a Stop on it from here is a joined page's).
            if self._warmup_chat_id == kick_cid:
                self._warmup_chat_id = None
            # Abort-during-spawn race: the spawn finished and enqueued this kick
            # before the user's abort arrived (so _spawn_tail didn't catch it).
            # Kill the session and skip the turn — the client already got `aborted`.
            if self._warmup_abort_chat == kick_cid:
                self._warmup_abort_chat = None
                # No first turn: what a teammate sent while the chat got
                # ready goes out on its own (the session is aborted below;
                # the delivery warms another).
                input_queue.first_turn_not_run(kick_cid)
                _k_layer = self.layer if self._shows_chat(kick_cid) else await self._resolve_layer_for_chat_async(kick_cid)
                if _k_layer and kick_sid:
                    try:
                        await _k_layer.abort(kick_sid)
                    except Exception:  # noqa: BLE001  # an abort during teardown: the chat is being released anyway
                        logger.warning("server-kick abort teardown failed for chat=%s", kick_cid)
                return
            logger.info(
                "WS dashboard: server kick drained for chat=%s "
                "(viewed=%s)", kick_cid[:8], self._shows_chat(kick_cid)
            )
            if self._shows_chat(kick_cid):
                await self._handle_chat({
                    "text": kick_text,
                    "images": kick_images,
                    "files": kick_files,
                    "chat_id": kick_cid,
                    "_server_kick": True,
                    "_focus_line": notification.get("focus_line", ""),
                    "_photos_dropped": notification.get("_photos_dropped", 0),
                })
                input_queue.first_turn_not_run(kick_cid)
            else:
                await self._run_kick_headless(kick_cid, kick_sid, kick_text, kick_images, kick_files)
            return

        # Server turns (bg_nudge / task_result_prompt) run on their ORIGINATING
        # chat — carried in the notification — NOT the chat this socket is
        # currently viewing (the old contamination bug: they read the connection
        # attributes, so a nudge for chat A landed in chat B after a switch).
        # `_run_server_turn` routes to the right chat's pump (headless if the
        # socket isn't viewing it; the pump persists to the DB regardless). They
        # still fire only BETWEEN the viewed chat's turns — `notify_queue` is
        # drained solely by the main WS loop's `asyncio.wait`, which is reached
        # only between turns (during a turn, control is inside `_enter_pump_loop`).
        # So `streaming` is always False here; no explicit concurrency gate needed.
        if ntype == wire.NOTIFY_BG_NUDGE:
            count = notification["count"]
            # Originating chat/session from the notification (set by the bg
            # monitor, stream_pump.py), never the viewed chat.
            nudge_chat_id, nudge_sid = await self._item_chat(notification)
            if not nudge_chat_id:
                return
            # Composed by the SAME function as the monitor's direct paths —
            # the payload carries the finished-job labels so the model can
            # tell which agent completed.
            from core.events.pump_bg_monitors import compose_agent_nudge
            labels = notification.get("labels") or []
            nudge = compose_agent_nudge(count, labels)
            # Save the system event on the ORIGINATING chat.
            task_store.add_chat_message(nudge_chat_id, "event", "",
                    event_type=wire.PERSISTED_BG_NUDGE,
                    event_data=json.dumps({"count": count, "labels": labels}))
            # Clear the bg-agent status bar — only if this socket is viewing the
            # originating chat (else it would clear the WRONG chat's badges; a
            # reattach reconstructs the state from live_state/chat_history).
            if self._shows_chat(nudge_chat_id):
                await self._send({"type": wire.BG_AGENTS_COMPLETE, "count": count,
                                  "chat_id": nudge_chat_id})
            # Drive the review turn on the originating chat (headless if unviewed).
            nudge_layer = self.layer if self._shows_chat(nudge_chat_id) else await self._resolve_layer_for_chat_async(nudge_chat_id)
            await self._run_server_turn_or_keep(
                nudge,
                target_session_id=nudge_sid,
                target_chat_id=nudge_chat_id,
                target_layer=nudge_layer,
                cause=wire.CAUSE_BG_REVIEW,
            )

        elif ntype == wire.NOTIFY_BG_COMMAND_NUDGE:
            # Background bash command(s) finished post-turn (the bg-command
            # monitor in stream_pump.py). Drives the review turn AND clears the
            # badges — mirror of bg_nudge with command wording.
            count = notification["count"]
            nudge_chat_id, nudge_sid = await self._item_chat(notification)
            if not nudge_chat_id:
                return
            from core.events.pump_bg_monitors import compose_command_nudge
            labels = notification.get("labels") or []
            still_running = int(notification.get("still_running") or 0)
            nudge = compose_command_nudge(count, labels, still_running=still_running)
            task_store.add_chat_message(nudge_chat_id, "event", "",
                    event_type=wire.PERSISTED_BG_COMMAND_NUDGE,
                    event_data=json.dumps({"count": count, "labels": labels}))
            # Clear the bg-command badges on the viewed socket. The per-command
            # bg_command_done can't deliver post-turn (the turn's pump is gone —
            # app.py _push_to_pump needs an active pump), so this notify-queue
            # path is the reliable clear, exactly like bg_nudge → bg_agents_complete.
            # A review while other commands run on says how many: the page
            # keeps their badges (the finished ones went with their own
            # bg_command_done).
            if self._shows_chat(nudge_chat_id):
                await self._send({"type": wire.BG_COMMANDS_COMPLETE, "count": count, "chat_id": nudge_chat_id,
                                  **({"still_running": still_running} if still_running else {})})
            nudge_layer = self.layer if self._shows_chat(nudge_chat_id) else await self._resolve_layer_for_chat_async(nudge_chat_id)
            await self._run_server_turn_or_keep(
                nudge,
                target_session_id=nudge_sid,
                target_chat_id=nudge_chat_id,
                target_layer=nudge_layer,
                cause=wire.CAUSE_BG_REVIEW,
            )

        elif ntype == wire.NOTIFY_LIVENESS_CLEAR:
            # A session died with liveness still showing (its own lifecycle
            # events can no longer clear the badges — clear_session_liveness
            # broadcast this). Emit the cohort-clear frames if this socket is
            # viewing the affected chat. No server turn, no persistence: the
            # session is dead, and a DB reload already renders history blocks
            # inactive — only the live view needs the clears.
            dead_chat = notification.get("chat_id", "")
            if self._shows_chat(dead_chat):
                await self._send({"type": wire.BG_AGENTS_COMPLETE, "count": 0, "chat_id": dead_chat})
                await self._send({"type": wire.BG_COMMANDS_COMPLETE, "count": 0, "chat_id": dead_chat})
                await self._send({"type": wire.FG_AGENTS_COMPLETE, "chat_id": dead_chat})
                logger.info(
                    "WS dashboard: cleared liveness badges for chat=%s "
                    "(session death: %s)",
                    dead_chat[:8], notification.get('reason') or '-'
                )

        elif ntype == wire.NOTIFY_CHAT_UI_FRAME:
            # A chat-scoped UI frame broadcast independent of any delivery
            # path (session_state.broadcast_chat_frame) — e.g. the terminal
            # delegate_result badge frame when the wake landed on a rung with
            # no socket (pty/persistent/one-shot/none). Forward verbatim to
            # the viewer of that chat; no persistence (the ladder already
            # persisted the event row), no server turn.
            ui_chat = notification.get("chat_id") or ""
            if self._shows_chat(ui_chat):
                frame = notification.get("frame")
                if isinstance(frame, dict) and frame:
                    # Named for its chat, whatever the broadcaster left out.
                    await self._send({**frame, "chat_id": ui_chat})

        elif ntype == wire.NOTIFY_TASK_RESULT_PROMPT:
            result_prompt = notification["result_prompt"]
            # Delegating chat/session from the notification (the ladder names
            # them), never the viewed chat.
            res_chat_id, res_sid = await self._item_chat(notification)
            if not res_chat_id:
                return
            # The result's row and its card are the send's transaction's
            # (``delivery._do_deliver``): this handler writes no row and
            # sends no frame, it runs the turn the result wakes.
            # Drive the synthesis turn on the delegating chat (headless if unviewed).
            res_layer = self.layer if self._shows_chat(res_chat_id) else await self._resolve_layer_for_chat_async(res_chat_id)
            if await self._kept_for_its_person(notification, res_chat_id, res_sid, result_prompt):
                return
            try:
                turn_pump = await self._run_server_turn(
                    result_prompt,
                    target_session_id=res_sid,
                    target_chat_id=res_chat_id,
                    target_layer=res_layer,
                    cause=wire.CAUSE_DELEGATE_RESULT,
                    wake_person=self._named_wake_person(notification),
                    wake_by=str(notification.get("wake_by") or ""),
                    carried=[notification["record"]] if notification.get("record") else None,
                )
            except TurnDeferred:
                turn_pump = None
            if turn_pump is None and result_prompt:
                # No turn ran (dead target that couldn't warm, layer gone, its
                # machine still reconnecting): the event row is only a
                # bubble. The result's record goes back as it was (``_keep``),
                # so the next warmup/turn on the chat replays it (the
                # _start_new_stream chokepoint claims pending wakes).
                stored = await self._keep(notification, res_chat_id, res_sid, result_prompt)
                logger.warning(
                    "WS dashboard: delegate-result turn could not start for "
                    "chat=%s — wake "
                    "%s",
                    res_chat_id[:8], 'stored for replay' if stored else 'NOT stored'
                )

        elif ntype == wire.NOTIFY_CONTINUATION_PROMPT:
            # A scheduled self-continuation woke this session's chat (scheduler
            # _fire_continuation). Mirror of task_result_prompt without the
            # delegate frames: persist the wake event on the ORIGINATING chat,
            # then drive the wake turn there (headless if unviewed).
            wake_chat_id, wake_sid = await self._item_chat(notification)
            if not wake_chat_id:
                return
            wake_prompt = notification.get("prompt", "")
            if wake_chat_id:
                task_store.add_chat_message(wake_chat_id, "event", "",
                    event_type=wire.PERSISTED_SCHEDULE_WAKE,
                    event_data=json.dumps({
                        "prompt": wake_prompt,
                        "task_id": notification.get("task_id", ""),
                    }))
                # The card: to this socket ahead of the wake turn it starts
                # below, and to every other viewer of the chat (a second
                # tab, another person) through their queues, as the rungs
                # with no socket send it.
                from core.session.session_state import broadcast_chat_frame
                wake_frame = {
                    "type": wire.SCHEDULE_WAKE, "chat_id": wake_chat_id,
                    "prompt": wake_prompt, "task_id": notification.get("task_id", ""),
                }
                if self._shows_chat(wake_chat_id):
                    await self._send(wake_frame)
                broadcast_chat_frame(wake_chat_id, wake_frame,
                                     skip=getattr(self, "notify_queue", None))
            wake_layer = self.layer if self._shows_chat(wake_chat_id) else await self._resolve_layer_for_chat_async(wake_chat_id)
            if await self._kept_for_its_person(notification, wake_chat_id, wake_sid, wake_prompt):
                return
            await self._run_server_turn_or_keep(
                wake_prompt,
                notification=notification,
                target_session_id=wake_sid,
                target_chat_id=wake_chat_id,
                target_layer=wake_layer,
                cause=wire.CAUSE_WAKE,
            )

        else:
            logger.warning("WS dashboard: unknown notify item type=%r dropped", ntype)

    async def _run_server_turn(self,
        prompt: str, *, target_session_id: str | None, target_chat_id: str,
        target_layer: "ExecutionLayer | None", cause: str, images: list[dict] | None = None,
        files: list[dict] | None = None, force_headless: bool = False, typed: bool = False, wake_person: str | None = None,
        wake_by: str = "", carried: list[dict] | None = None,
    ) -> object | None:
        """Run a server-initiated turn (bg nudge / delegate result / server-kick)
        on its ORIGINATING chat, regardless of what this socket is viewing.

        The pump persists to the DB headless, so the result always lands in
        ``target_chat_id``. We stream to THIS socket only when it is viewing the
        target — preserving the single-socket-reader invariant (we run in the
        main-loop context here, never a background task). A turn on a non-viewed
        chat runs autonomously; we arm its bg monitor on completion. A dead,
        non-viewed target is WARMED headless inside _start_new_stream so
        the review/synthesis runs now; only a warm FAILURE returns None, leaving
        the persisted marker for when the chat is reopened.

        ``images`` (Direct LLM vision blocks) is forwarded for the first
        server-kicked turn that carried chat-attached photos, ``files`` (the
        person's own files) for the same turn. ``force_headless``
        runs the turn headless even when the target IS the viewed chat — used
        when the WS is gone (no socket to stream to, no main loop to attach).
        ``cause`` (``wire.SERVER_TURN_CAUSES``) rides ``server_turn_start``:
        the viewer draws a review's nudge line only for its own turn.
        ``wake_person`` and ``wake_by``: the person the prompt's delivery
        names and its creator, ``carried`` the stored record it came from
        (``_start_new_stream``)."""
        is_viewed = self._shows_chat(target_chat_id) and not force_headless
        # The chat's claim covers this starter too: a send, a drain or a
        # queued delivery holding the chat for the turn it is starting, or a
        # pump driving it, means this prompt is the caller's to keep (a
        # stored wake, a parked result), never a second pump on the chat.
        q = input_queue.get(target_chat_id)
        claim = q.try_claim(wake_person, wake_by)
        if claim is None:
            logger.info("WS dashboard: server turn on chat=%s not started, "
                        "another starter holds the chat", target_chat_id[:8])
            return None
        try:
            pump = await self._start_new_stream(
                prompt,
                target_session_id=target_session_id,
                target_chat_id=target_chat_id,
                target_layer=target_layer,
                images=images,
                files=files,
                typed=typed,
                wake_person=wake_person,
                wake_by=wake_by,
                carried=carried,
            )
        finally:
            q.release(claim)
        if not pump:
            # Warm FAILED (a dead non-viewed target that couldn't resume), or a
            # genuine failure on the viewed chat → reset the viewed UI. Returns
            # None so the caller can store a durable wake — the persisted event
            # row alone is just a bubble, NOT a replayable prompt.
            if is_viewed:
                await self._send({"type": wire.DONE, "chat_id": self.chat_id or ""})
            return None
        if is_viewed:
            # A server-initiated turn (bg-nudge review / delegate-result synthesis)
            # has no user-send to flip the frontend's `streaming` state, so without
            # this it streams text but shows no generating timer and leaves Send
            # un-toggled (the turn can't be stopped). Tell the viewed socket a turn
            # is now active; the existing `done`/`aborted` events clear it.
            await self._send({"type": wire.SERVER_TURN_START, "chat_id": target_chat_id,
                              "cause": cause})
            # Viewed chat — stream to this socket (arms _ensure_bg_monitor at end).
            await self._enter_pump_loop()
        else:
            # Headless turn on a non-viewed chat — runs to the DB on its own;
            # the pump broadcasts its own chat_status start/end, and
            # _start_new_stream already armed its bg-monitor watcher.
            pass
        return pump

    @staticmethod
    def _named_wake_person(notification: dict | None) -> str | None:
        """The person a server prompt's delivery names (``wake_person``: ""
        nobody), None when it names none."""
        named = (notification or {}).get("wake_person")
        return named if isinstance(named, str) else None

    async def _wake_for(self, notification: dict, chat_id: str, sid: str | None) -> dict:
        """Whom a server prompt that did not run is kept for, as
        ``store_chat_wake`` takes it (``person``, ``by``, ``role``): what its
        delivery names (``wake_person``, ``wake_by``, ``wake_role``), else the
        identity of the session its turn would have run on (``_turn_person``),
        never merely this socket's person."""
        named = self._named_wake_person(notification)
        if named is not None:
            return {"person": named, "by": str(notification.get("wake_by") or ""),
                    "role": str(notification.get("wake_role") or "")}
        _inputs, identity, _take = await self._turn_person(chat_id, sid or "")
        from core.session.session_state import built_role
        return {"person": identity or "", "by": "",
                "role": "" if identity else built_role(sid or "")}

    async def _keep(self, notification: dict, chat_id: str, sid: str | None, prompt: str,
                    kept: dict | None = None) -> bool:
        """Keep a server prompt that did not run here: the stored record it
        was claimed from (a delegate result's) goes back as it was
        (``put_back``: its run, ``since`` and tries kept); any other is
        stored for whom ``_wake_for`` names (``kept``, when read already)."""
        from storage.pg import run_db
        record = notification.get("record")
        if isinstance(record, dict):
            return bool(await run_db(task_store.put_back, chat_id, [record]))
        from core.events.stream_pump import store_chat_wake
        kept = kept if kept is not None else await self._wake_for(notification, chat_id, sid)
        return bool(await run_db(functools.partial(store_chat_wake, chat_id, prompt, **kept)))

    async def _kept_item_for(self, item: dict) -> dict:
        """``_wake_for`` a notify item this socket never ran."""
        return await self._wake_for(item, item.get("chat_id") or "", item.get("session_id"))

    async def _kept_for_its_person(self, notification: dict, chat_id: str, sid: str | None,
                                   prompt: str) -> bool:
        """A wake for another person than this socket's, on a judged chat
        (``visibility.judged``), runs here only on a live session whose
        identity carries it (``chat_rebuild.carries_wake``): else it is kept
        for its person with its creator and role (``store_chat_wake``,
        replayed for them) and nothing is warmed here. True when kept."""
        person = self._named_wake_person(notification)
        if person is None or person == (self.user_sub or "") or not prompt:
            return False
        chat = await self._judged_chat_row(chat_id)
        if chat is None:
            return False
        from core.session import chat_rebuild
        from storage.pg import run_db
        kept = await self._wake_for(notification, chat_id, sid)
        holder = await alive_holder(sid or "")
        if (sid and holder is not None and not await holder.is_session_process_dead(sid)
                and await run_db(chat_rebuild.carries_wake_on, sid, person, kept["by"], chat_id)):
            return False
        await self._keep(notification, chat_id, sid, prompt, kept)
        logger.info("WS dashboard: a wake for another person on chat=%s kept for them",
                    chat_id[:8])
        return True

    async def _run_server_turn_or_keep(self, prompt: str, *, notification: dict | None = None,
                                       **target) -> None:
        """``_run_server_turn`` for a platform prompt (a check-back, a job
        review, a continuation): when the chat's machine is still
        reconnecting, or another starter holds the chat, the prompt is kept as
        the chat's stored wake for its person (``_wake_for``: the one its
        delivery names), which the reconnect or the chat's next turn start
        replays."""
        try:
            pump = await self._run_server_turn(
                prompt, wake_person=self._named_wake_person(notification),
                wake_by=str((notification or {}).get("wake_by") or ""), **target)
        except TurnDeferred:
            pump = None
        if pump is not None:
            return
        chat_id = target.get("target_chat_id") or ""
        if not chat_id or not prompt:
            return
        from core.events.stream_pump import store_chat_wake
        from storage.pg import run_db
        kept = await self._wake_for(notification or {}, chat_id, target.get("target_session_id") or "")
        stored = await run_db(functools.partial(store_chat_wake, chat_id, prompt, **kept))
        logger.info("WS dashboard: server turn on chat=%s did not start — "
                    "wake %s",
                    chat_id[:8], 'stored for the next start' if stored else 'NOT stored')

    async def _run_kick_headless(self,
        wcid: str, sid: str | None, text: str,
        images: list[dict], files: list[dict], *, force_headless: bool = False,
    ) -> None:
        """Run a backgrounded warmup's first turn HEADLESS on its own chat when
        the user navigated away during the spawn (or the WS is gone, via
        force_headless). Resolves the TARGET chat's agent context (not the
        viewed attributes) so attachments save to the right workspace, then
        drives the turn into wcid's pump + DB. The prompt was already persisted
        at send-time (_persist_first_prompt)."""
        try:
            await self._run_kick_headless_turn(wcid, sid, text, images, files,
                                               force_headless=force_headless)
        finally:
            input_queue.first_turn_not_run(wcid)

    async def _run_kick_headless_turn(self,
        wcid: str, sid: str | None, text: str,
        images: list[dict], files: list[dict], *, force_headless: bool,
    ) -> None:
        from storage.pg import run_db
        rec = await run_db(task_store.get_chat, wcid)
        if not rec:
            return
        k_agent = rec.get("agent") or ""
        # The kick the viewed chat's door answers the same way: a pause
        # refuses it, and the card under its row keeps the pause's sentence.
        if refused := work_gate.refusal(k_agent, wake=True):
            from core.events.common_events import TurnInput
            from core.events.stream_pump import shelve_undelivered
            shelve_undelivered(wcid, [TurnInput(text, image_meta=list(images or []), files=list(files or []))],
                               why=refused)
            logger.info("WS dashboard: headless server kick for chat=%s refused: %s", wcid[:8], refused)
            return
        k_layer = await self._resolve_layer_for_chat_async(wcid)
        if not k_layer:
            logger.warning(
                "WS dashboard: headless server-kick for chat %s could not "
                "resolve a layer (chat gone or pinned remote offline) — deferring", wcid
            )
            return
        k_is_agent_scoped = _vis.is_shared_only(k_agent)
        k_agent_dir = config.get_agent_dir(k_agent)
        k_username = self.user.get("username") or ""
        # Per session (sid may still be None here: the placement default,
        # False, is right — an inline-images engine is never remote).
        k_is_direct = bool(k_layer.capabilities_for(sid or "").behaviour.attach_images_inline)
        from ws.dashboard_chat_support import AttachmentsRefused
        try:
            cli_text, attached_images, _meta, _vfiles = await self._process_attachments(
                text, images, files,
                agent=k_agent, agent_dir=k_agent_dir,
                is_agent_scoped=k_is_agent_scoped, username=k_username,
                is_direct_llm=k_is_direct,
            )
        except AttachmentsRefused as e:
            await self._send_error(str(e))
            return
        if not (text or _meta or _vfiles):
            # No text, and none of its photos and files reached the agent:
            # the warm-up wrote no row, and nothing is sent.
            logger.info("WS dashboard: headless server kick for chat=%s has nothing "
                        "that reached the agent; not run", wcid[:8])
            return
        if dropped := photos_not_attached(images, _meta):
            # The person's row is written (at the warm-up): the notice
            # follows it before any reply.
            await chat_writer.submit(wcid, functools.partial(
                task_store.add_chat_message, wcid, "event", "", event_type=wire.SYSTEM,
                event_data=json.dumps(wire.photos_not_attached_block(dropped)),
            ), label="photos_not_attached")
        try:
            pump = await self._run_server_turn(
                cli_text,
                target_session_id=sid,
                target_chat_id=wcid,
                target_layer=k_layer,
                cause=wire.CAUSE_KICK,
                images=attached_images or None,
                files=_vfiles or None,
                force_headless=force_headless,
                typed=True,
            )
        except TurnDeferred:
            pump = None
        if pump is None:
            # The prompt's row is written and nobody views the chat, so the
            # live line would reach no one: the undelivered card stays under
            # the row for the person's return (nothing sends it later; the
            # queue holds typed input only while a socket queued it).
            from core.events.common_events import TurnInput
            from core.events.stream_pump import shelve_undelivered
            shelve_undelivered(wcid, [TurnInput(text, image_meta=list(_meta or []),
                                                 files=list(_vfiles or []))])
            logger.info("WS dashboard: headless server kick for chat=%s not run "
                        "(its machine is reconnecting, or the chat is held); the card is written",
                        wcid[:8])
