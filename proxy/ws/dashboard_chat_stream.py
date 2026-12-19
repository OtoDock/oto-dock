"""The producer/pump plumbing: starting a stream, streaming through the pump
(the pump-item kinds ``wire.PUMP_*``), entering the pump loop, task pumps
and the background monitors.

``ChatStreamMixin`` is one of the mixins ``ws/dashboard_chat.py`` assembles into
``ChatController``; methods run with the connection's full attribute state
and reach the other mixins through ``self``. Nothing here is standalone.
"""

import asyncio
import functools
import json
import logging
import time
from typing import TYPE_CHECKING, Any, cast

from fastapi import WebSocketDisconnect

from core import placement
from core.background import spawn
from core.events import artifact_events, chat_writer, input_queue
from core.events.common_events import (
    ARTIFACT_TURN,
    ERROR,
    PRODUCER_DONE,
    CommonEvent,
    TurnInput,
)
from core.events.pump_rows import read_scope
from core.events.stream_pump import (
    PUMP_RESYNC,
    ChatStreamPump,
    _active_pumps,
)
from core.execution_layer import ExecutionLayer, watching_prompt
from core.session import chat_rebuild, session_kind, visibility as _vis
from core.session.history_seed import consume_pending_seed
from core.session.session_manager import reconnecting, wait_reconnect
from core.session.session_state import (
    _chat_streaming_state,
    get_permission_queue,
)
from services.notifications.notification_manager import _notify_coalesce_key
from storage import database as task_store
from storage.pg import run_db
from ws import chat_phase, dashboard_bind, dashboard_turn_lock, wire_events as wire
from ws.dashboard_chat_resume import ChatTurnTailMixin
from ws.dashboard_chat_text import (
    HEAL_READY,
    HEAL_RECONNECTING,
    HEAL_REFUSED,
    TurnDeferred,
    _queued_outgoing,
)
from ws.dashboard_dispatch import StreamCtx
from ws.dashboard_session_rules import NotTheirsToStart

if TYPE_CHECKING:
    from ws.dashboard_host import DashboardHost as _Host
else:
    _Host = object

logger = logging.getLogger("otodock")

# Pump items a viewer sends per wake before it yields to its next wait.
_VIEWER_DRAIN_MAX = 256

# How long a task chat's or a meeting's viewer waits between two looks for
# the next pump (the notify queue is read meanwhile).
_PUMP_POLL_S = 2.0

# The notify-queue frames a streaming turn lets through at once: each starts
# no turn and moves no turn state of the viewed chat (the page shows a toast,
# a badge, a refetch, a machine's or an install's progress, a machine that
# came or went, or pings for another chat).
_TURN_FREE_FRAMES = frozenset({
    wire.NOTIFICATION, wire.NOTIFICATION_SILENT, wire.NOTIFICATION_COUNT,
    wire.SHARE_INBOX, wire.TURN_COMPLETE, wire.FILE_UPDATED, wire.DOCUMENT_REFUSED,
    wire.INSTALL_STARTED, wire.INSTALL_MCP_PLAN, wire.INSTALL_PROGRESS,
    wire.INSTALL_HEARTBEAT, wire.INSTALL_VERIFYING, wire.INSTALL_DONE, wire.INSTALL_FAILED,
    wire.TRANSFER_STARTED, wire.TRANSFER_MACHINE_STATE, wire.TRANSFER_PROGRESS,
    wire.TRANSFER_DONE, wire.TRANSFER_STATE,
    wire.SATELLITE_UPDATING, wire.SATELLITE_UPDATED, wire.SATELLITE_UPDATE_FAILED,
    wire.SATELLITE_UPDATE_SYNC, wire.MACHINE_LINK,
})

# The chat frames a streaming turn lets through: a notice about the files of
# the message the turn sends, written as the turn starts and drawn at the top
# of the reply it belongs to.
_TURN_FREE_NOTICES = frozenset({wire.SUBTYPE_FILES_LATE, wire.SUBTYPE_SOUND_AS_FILE})


def _hold(held: list[dict], item: dict) -> None:
    """``item`` joins the items held for the turn's end the way the notify
    queue takes it: a status, read-receipt, progress or heartbeat frame
    replaces the held one of its key in place, so a long turn keeps one
    frame per key instead of every one it read."""
    key = _notify_coalesce_key(item) if isinstance(item, dict) else None
    if key is not None:
        for i, old in enumerate(held):
            if _notify_coalesce_key(old) == key:
                held[i] = item
                return
    held.append(item)


class ChatStreamMixin(ChatTurnTailMixin):
    """The producer/pump plumbing: starting a stream, streaming through the pump,"""

    # The connection state this mixin assigns, declared where it assigns it:
    # the type checker reads an attribute a mixin assigns from the mixin
    # first. Annotations only (strings), no class attributes.
    _resume_cards: "ChatStreamPump | None"
    _resume_live: "dict | None"
    chat_id: "str | None"
    chat_plan_filename: "str"
    implementing_plan: "str"
    promised_pump_chat: "str | None"
    session_id: "str | None"

    # The socket dropped while a turn streamed: the loop's way out starts no
    # turn for it (the chat's queue goes out at the pump's end, as its
    # author, through a delivery that re-reads their standing).
    _socket_gone = False

    async def _warm_dead_target(self, sid: str, target_chat_id: str, target_layer,
                                is_viewed: bool):
        """Re-warm a turn's dead target session: the viewed chat is adopted
        into the connection, a server turn's chat is warmed headless. Returns
        ``(session_id, layer)`` for the turn, or None after a failure the
        person was told about. A resume probe the machine did not answer
        defers the turn (``TurnDeferred``) as a grace-held session does."""
        try:
            if is_viewed:
                logger.info("WS dashboard: session %s process dead, auto-resuming", sid)
                await self._resume_dead_session_for_chat(
                    sid, target_chat_id, target_layer, adopt=True,
                )
                # _create_or_resume_session adopted the (re)created id into the
                # self.session_id: this turn's session, and the page its sink.
                self._register_notify_queue(replaces=sid)
                return self.session_id, target_layer
            logger.info(
                "WS dashboard: server-turn target session %s dead and chat "
                "%s not viewed — warming headless", sid, target_chat_id
            )
            res = await self._resume_dead_session_for_chat(
                sid, target_chat_id, target_layer, adopt=False,
            )
            # Use the freshly-warmed session + layer for this turn ONLY;
            # the viewed attributes were never touched (adopt=False).
            return res.session_id, res.layer
        except TurnDeferred:
            raise
        except (placement.NoComputeMachine, NotTheirsToStart) as e:
            logger.info("WS dashboard: session %s not resumed for chat=%s: %s",
                        sid[:8], target_chat_id, type(e).__name__)
            if is_viewed:
                await self._send_error(str(e))
            return None
        except Exception as e:
            logger.exception("WS dashboard: auto-resume failed: %s", e)
            if is_viewed:
                await self._send_error(f"Session died and auto-resume failed: {e}")
            return None

    @staticmethod
    async def _refresh_turn_token(sid: str) -> None:
        """The turn-start token guard: a turn never goes out on an OAuth token
        that expires within the turn-safety margin (a long turn would die
        asking for a login no platform session can answer). Refreshed and fanned
        out IN PLACE: the live CLI rereads its credential file, no restart. The
        expiry tracks the session's credential FILE
        (``subscription_pool.bind_session``). Fail-soft: a failed refresh
        dispatches anyway, and the CLI's 401-recovery rereads the file."""
        from services.engines.subscription_pool import (
            TURN_MIN_TOKEN_RUNWAY_MS,
            bound_attribution,
            ensure_fresh_and_fan_out,
            get_session_subscription,
            session_token_expiry_ms,
        )
        _exp_ms = session_token_expiry_ms(sid)
        if _exp_ms and time.time() * 1000 > _exp_ms - TURN_MIN_TOKEN_RUNWAY_MS:
            _sub_id = bound_attribution(sid)[0] or await run_db(get_session_subscription, sid)
            if _sub_id:
                logger.info(
                    "WS dashboard: session %s token runway low — "
                    "refresh + fan-out before dispatching the turn", sid
                )
                _fresh = await asyncio.to_thread(
                    ensure_fresh_and_fan_out, _sub_id, TURN_MIN_TOKEN_RUNWAY_MS,
                )
                if not _fresh:
                    logger.warning(
                        "WS dashboard: token refresh failed for session %s — "
                        "dispatching on the aging token (401-recovery backstop)", sid
                    )

    async def _start_new_stream(self,
        prompt: str,
        *,
        target_session_id: str | None,
        target_chat_id: str,
        target_layer: ExecutionLayer | None,
        images: list[dict] | None = None,
        files: list[dict] | None = None,
        headless: bool = False,
        rows_first: asyncio.Future | None = None,
        reconnect_waited: bool = False,
        typed: bool = False,
        wake_person: str | None = None,
        wake_by: str = "",
        carried: list[dict] | None = None,
    ) -> ChatStreamPump | None:
        """Create a producer + pump for a streaming turn on an EXPLICIT target.

        ``typed``: the turn carries a person's message (a send, a drained or
        queued batch); it also takes the chat's notes (``WAKE_NOTE``), which
        wait for exactly such a turn. A server turn leaves them.
        ``carried``: a stored wake's record the prompt came from (a server
        turn's); the pump carries it with the records this turn claims
        (``ChatStreamPump.carried``). ``wake_person`` and ``wake_by``: whom a
        platform prompt is for and who created it; on a judged chat it starts only on a session that carries
        it (``chat_rebuild.carries_wake``), else the caller keeps it.

        The turn executes against ``(target_session_id, target_chat_id,
        target_layer)`` — NOT the connection's *viewed* chat. The pump is keyed
        by ``target_chat_id`` in ``_active_pumps`` and persists to the DB whether
        or not this socket is attached, so a server-initiated turn (the
        server-kick, a bg-agent nudge, a delegate ``task_result``) lands in the
        right chat even when the user is viewing a different one. The single
        socket reader (``_enter_pump_loop``) attaches this socket only when the
        target IS the viewed chat.

        ``is_viewed`` (``target_chat_id == chat_id``) gates everything that is
        legitimately connection-scoped: a turn on the viewed chat warms a dead
        session via ``adopt=True`` (mutating the ``session_id``/``layer``
        attributes) and may adopt the connection's pending interactions, its
        implement message, ``implementing_plan`` and ``chat_plan_filename``.
        A server turn for a non-viewed chat, or a ``headless`` one (a queued
        message delivered as its author by the chat's queue, whatever this
        connection views), warms via ``adopt=False`` (the warmed session is
        used locally for this turn, the viewed attributes are never touched)
        and adopts none of the connection-scoped queues. Every producer
        drains the chat's own queue (``core/events/input_queue.py``) between
        its turns. ``rows_first`` (a queued batch's accept job) holds the
        engine until the batch's rows are written: the pump is registered at
        once, the turn starts once its rows exist.

        ``images`` (Direct LLM only): list of ``{"base64", "media_type"}`` for
        chat-attached photos, forwarded to ``send_message(images=...)`` for the
        initial turn only. CLI/Codex ignore the kwarg via ``**kwargs``.
        ``files``: the message's own attached files (``TurnInput.files``),
        forwarded the same way: the engine's send decides what of them it
        takes beside the path lines (a recording Codex hears).

        ``reconnect_waited``: the caller already waited out the session's
        reconnect grace (``wait_reconnect``), so the chokepoint does
        not wait a second time.
        """

        sid = target_session_id
        if not sid:
            await self._send_error("The chat's session has not started yet. Open the chat again.")
            return None

        # The chat this socket is currently viewing. Connection-scoped state may
        # only be touched when the turn targets it.
        is_viewed = target_chat_id == self.chat_id and not headless
        # On a judged chat the stored wakes follow the session's identity, the
        # drained messages, deferred picks and own items its input person.
        inputs_of, identity, take = await self._turn_person(target_chat_id, sid)
        mine = inputs_of == (self.user_sub or "")

        # Check for dead process — handles abort and idle-timeout cases where the
        # session exists but the process has exited. Target agent / exec_path /
        # pinned target are resolved from the CHAT ROW (not connection attributes),
        # which also removes the old cross-handler ``effective_exec_path``
        # coupling. A dead VIEWED target is auto-resumed into the viewed attributes
        # (adopt=True); a dead NON-viewed target (a server turn whose originating
        # chat was reaped) is warmed via adopt=False and run headless on the
        # returned spawn — never clobbering the viewed chat's session.
        # A session ABSENT from the pool (idle-reaped, proxy restart) counts as
        # dead here too: is_session_process_dead alone reports False for it
        # ("not in pool = absent"), which used to skip the warm branches and
        # fall through to a silent "Session not found" — a server turn's
        # delegate result then never ran (the 18:56 no-resume bug). The layer
        # predicates keep their semantics; this chokepoint is where "absent"
        # and "dead" must both mean "warm it".
        process_dead = target_layer is not None and (
            await target_layer.is_session_process_dead(sid)
            or not await target_layer.is_session_alive(sid)
        )
        if process_dead and not reconnect_waited:
            # A machine in its reconnect grace is coming back, not dead: the
            # resume below would drop the live session's record and state.
            process_dead = not await wait_reconnect(sid)
        if process_dead and reconnecting(sid):
            logger.info("WS dashboard: the turn on session %s waits — its machine "
                        "is still reconnecting", sid[:8])
            raise TurnDeferred(sid)
        if (not process_dead and target_chat_id == self.chat_id and sid == self.session_id
                and mine and (self.deferred_mode or self.deferred_model)):
            # A mode or model picked for this chat while its session was away,
            # applied once the session answered (after the wait above) and
            # before the turn reaches the engine; a new-chat page's pick is
            # not this chat's and stays for the warmup that mints its chat.
            await self._reapply_deferred_after_warmup(target_chat_id)
        elif not process_dead and target_layer is not None:
            # A model picked while a reply ran, on a socket that stopped it or
            # left it: the row has it, the engine takes it now. A mode reaches
            # the engine at the reply's start (``sync_engine_mode``).
            await dashboard_bind.apply_owed_model(target_layer, sid, target_chat_id)
        if target_layer and not process_dead:
            await self._refresh_turn_token(sid)
        if process_dead:
            if take is not None and not typed and not mine:
                # On a judged chat a server turn warms a session only as the
                # person it acts for, which this socket's person may not be:
                # the caller keeps the prompt for its own person.
                logger.info("WS dashboard: a server turn on chat=%s warms no session "
                            "for another person", target_chat_id[:8])
                return None
            warmed = await self._warm_dead_target(sid, target_chat_id, target_layer, is_viewed)
            if warmed is None:
                return None
            sid, target_layer = warmed
            inputs_of, identity, take = await self._turn_person(target_chat_id, sid)
            mine = inputs_of == (self.user_sub or "")

        if not target_layer or not await target_layer.is_session_alive(sid):
            await self._send_error("The chat's session was not found. Open the chat again.")
            return None
        if take is not None and wake_person is not None and not await run_db(
                chat_rebuild.carries_wake_on, sid, wake_person, wake_by, target_chat_id):
            logger.info("WS dashboard: a server turn for another person than the "
                        "session's on chat=%s starts nothing", target_chat_id[:8])
            return None

        # A chat flagged pending_history_seed lost its
        # on-disk session (machine deleted / files aged out) — prepend the
        # DB-history digest to this fresh session's first turn and surface
        # the one-time persisted notice. Single chokepoint: every turn (user
        # send, TaskRunView send, queue drain, server nudge) passes through
        # here, AFTER the alive checks so the flag is never burned on a turn
        # that fails to start. An engine that rebuilds full history from the
        # DB on its own is never seeded.
        if target_chat_id and not target_layer.capabilities_for(sid).behaviour.rebuilds_history_from_db:
            prompt, reseed_notice = await run_db(consume_pending_seed, target_chat_id, prompt)
            if reseed_notice and is_viewed:
                await self._send({
                    "type": wire.SYSTEM, "subtype": wire.SUBTYPE_SESSION_RESEEDED,
                    "message": reseed_notice, "chat_id": target_chat_id,
                })

        perm_queue = get_permission_queue(sid)

        # The chat's own queue (loaded before the producer exists, so its
        # drain never reads the table): the typed messages waiting for this
        # chat's next turn, whoever's socket typed them.
        input_q = await input_queue.loaded(target_chat_id)
        # The pump's own list: spoken utterances, the startup's prompts and,
        # on the VIEWED chat, the implement message the connection holds.
        # The interactions this connection queued against the viewed chat go
        # out after the turn too. A server turn for another chat adopts none.
        if is_viewed and mine:
            msg_queue, art_queue = self._take_connection_items(target_chat_id)
        else:
            msg_queue = []
            art_queue = []
        # System prompt queue: delivered silently (no user bubble).
        # Shared with pump — external code can append during streaming.
        sys_queue: list[str] = []
        # Stop-and-send flags, shared with the pump like the queues above.
        # "fired" debounces to one graceful interrupt per turn boundary;
        # "note" marks that an interrupt actually landed, so the drain
        # prepends the interruption note to the engine prompt. Both reset
        # at each message drain.
        stop_flags: dict = {"fired": False, "note": False}

        # Memory-capture nudge: after N user turns without a memory write
        # that landed, one reminder line rides this turn's outgoing message. The
        # user message was already persisted above — the reminder never
        # renders in the chat UI or DB. Layer-agnostic (CLI/Codex/Direct).
        if is_viewed:
            try:
                from services.memory import memory_nudge
                _nudge_line = memory_nudge.maybe_nudge(sid)
                if _nudge_line:
                    prompt = (
                        f"{prompt}\n\n<system-reminder>{_nudge_line}"
                        "</system-reminder>"
                    )
            except Exception:  # noqa: BLE001  # the memory nudge is optional, the prompt goes out without it
                pass

        # Fallback usage scope — on a Shared-only agent the chat row's owner is
        # synthetic, so "agent" is the bucket when no payer is known. When a USER
        # subscription served the session, _record_usage re-attributes the row to
        # that payer (user scope). Use the target chat's agent (resolve from the
        # row only for a non-viewed server turn; the viewed turn's agent is the
        # connection's agent_name).
        # One row read (off-loop) serves the usage scope AND the pump's
        # turn-start broadcast (owner + agent), so the pump never reads the
        # row on the loop. It runs BEFORE the producer task exists: the pump's
        # first suspension must come before any event is queued, so the
        # viewer attaches into an empty stream (live_state snapshot empty,
        # every event forwarded live) — an await between the producer and
        # pump.start() would let the producer fill the queue first.
        _turn_row = await run_db(task_store.get_chat, target_chat_id) or {}
        scope_agent = self.agent_name if is_viewed else (
            _turn_row.get("agent") or self.agent_name
        )

        event_queue: asyncio.Queue = asyncio.Queue()
        # On a chat whose session may act for someone else each queued
        # message runs as the person who typed it: this producer drains its
        # own person's (none when that person is unknown), the others wait
        # for the delivery at this pump's end.
        hands = await run_db(_vis.hands_over, {**_turn_row, "agent": scope_agent})
        drain_as = (inputs_of if inputs_of is not None else input_queue.NOBODY) if hands else None

        def _queued_waiting() -> bool:
            # Nothing queued starts a turn while new work is held (a stop,
            # an update): it stays in the queue for the resume or the boot.
            return not input_queue.frozen() and any(
                drain_as is None or qi.author_sub == drain_as for qi in input_q.items)

        async def _send_turn(text: str, typed_by: str = "", **kwargs) -> bool:
            """One engine turn onto the pump, typed by ``typed_by`` ("" nobody); True on an ERROR."""
            pump.typed_by, failed = typed_by, False
            # The layer marks the send right before its frame
            # (``execution_layer.prompt_handed``): until then what the pump
            # carries is still the store's to have back.
            with watching_prompt(pump):
                async for event in target_layer.send_message(sid, text, **kwargs):
                    await event_queue.put(event)
                    failed = failed or event.type == ERROR
            return failed

        async def _produce():
            try:
                await read_scope(pump)
                if rows_first is not None:
                    await rows_first
                async with target_layer.session_lock(sid):
                    # Vision blocks for an engine that takes photos inline
                    # (Direct LLM); CLI/Codex ignore the kwarg and read the
                    # paths in the text. The drained batches below pass
                    # theirs the same way.
                    initial_kwargs = {"inject_time": True}
                    if images:
                        initial_kwargs["images"] = images
                    if files:
                        initial_kwargs["files"] = files
                    failed = await _send_turn(prompt, (self.user_sub or "") if typed else "",
                                              **initial_kwargs)
                    # Process queued messages (user + system) after each turn
                    # Flush pending control requests (mode changes, etc.) between turns
                    # while we still hold the session lock. They are the
                    # viewed chat's: another chat's turn never takes them.
                    for _chat, _sid, subtype, kwargs in dashboard_bind.take_requests(self, target_chat_id):
                        try:
                            await target_layer.send_control_request(sid, subtype, **kwargs)
                        except Exception as e:  # noqa: BLE001  # a control request the engine refuses must not end the producer
                            logger.warning("Between-turn control_request %s error: %s", subtype, e)
                    # After a turn that yielded an ERROR the session may be
                    # dead: nothing more is sent into it, and the pump's end
                    # returns or delivers what is queued (a delivery heals
                    # the session first).
                    # A close that waits for this pump's end (a team switch's) takes
                    # the session once the turn ends: nothing more goes into it, and
                    # what waits starts the session the close leaves.
                    while not failed and not input_queue.close_waits(target_chat_id) and (
                            _queued_waiting() or msg_queue or art_queue or sys_queue):
                        taken = input_q.take(drain_as)
                        spoken = [input_queue.QueuedInput(
                            queue_id="", chat_id=target_chat_id,
                            author_sub=pump.wake_person, item=it) for it in msg_queue]
                        msg_queue.clear()
                        if taken or spoken:
                            batch = TurnInput.combine([qi.item for qi in taken + spoken])
                            # The rows land first (one per message, after the
                            # turn before it): the engine gets the batch only
                            # once they are written, and a batch whose rows
                            # were never written waits again.
                            await pump.hand_batch(taken, spoken)
                            # Stop-and-send: the note rides the engine prompt
                            # only — the QUEUE_TURN rows above stay raw. The
                            # engine text carries the batch's attachment
                            # paths; an inline-photo engine gets the blocks.
                            outgoing = _queued_outgoing(stop_flags, batch.cli_text)
                            drain_kwargs = {"inject_time": True, **({"spoken": True} if batch.spoken else {})}
                            if batch.images:
                                drain_kwargs["images"] = batch.images
                            if batch.files:
                                drain_kwargs["files"] = batch.files
                            failed = await _send_turn(outgoing, taken[0].author_sub if taken else "",
                                                      **drain_kwargs)
                        # Artifact interactions drain AFTER user words (lower
                        # authority) as their own framed turn per batch; the
                        # ARTIFACT_TURN handler persists the distinct rows.
                        if art_queue and not failed and not input_queue.close_waits(target_chat_id):
                            from ws import artifact_interactions as _ai
                            batch = list(art_queue)
                            art_queue.clear()
                            framed = _ai.frame_text(batch)
                            await event_queue.put(CommonEvent(
                                type=ARTIFACT_TURN,
                                data={"interactions": batch, "text": framed},
                            ))
                            failed = await _send_turn(framed, inject_time=True)
                        # System prompts: delivered silently (no user row),
                        # each an engine turn from its send.
                        while sys_queue and not failed and not input_queue.close_waits(target_chat_id):
                            failed = await pump.send_system_prompt(_send_turn)
                    # No await between the loop's last check and the close: a
                    # typed message sent after it waits in the chat's queue
                    # for the pump's end, an utterance is refused by the pump.
                    pump.close_queue()
            except Exception as e:  # noqa: BLE001  # the producer turns any failure into an error event for the pump
                await event_queue.put(CommonEvent(type=ERROR, data={"message": str(e)}))
            finally:
                await event_queue.put(CommonEvent(type=PRODUCER_DONE, data={}))

        # Durable delegate-wake replay: results whose delivery failed entirely
        # (dead parent, resume failed) were stored on the chat — inject them
        # ahead of this turn's prompt so the orchestrator finally processes
        # them. A typed turn takes the notes too (a concluded meeting's), and
        # a refused wake. Claimed with no await before the pump carries them,
        # so nothing claimed is held outside it.
        carried = list(carried or [])
        if target_chat_id:
            from services.scheduler import delivery
            pending = await run_db(functools.partial(
                delivery.claim_for_turn, target_chat_id, notes=typed,
                take=chat_rebuild.turn_taker(take or chat_rebuild.cap_taker(sid), typed)))
            pending_wakes = [r["prompt"] for r in pending]
            carried.extend(pending)
            if pending_wakes:
                prompt = "\n\n".join(pending_wakes + [prompt])
                logger.info(
                    "WS dashboard: injected %s pending delegate "
                    "wake(s) into turn for chat=%s",
                    len(pending_wakes), target_chat_id[:8]
                )

        producer = asyncio.create_task(_produce())

        pump = ChatStreamPump(
            chat_id=target_chat_id,
            session_id=sid,
            producer=producer,
            event_queue=event_queue,
            perm_queue=perm_queue,
            implementing_plan=self.implementing_plan if is_viewed else "",
            scope=_vis.SCOPE_AGENT,   # until ``read_scope``
            chat_owner=_turn_row.get("user_sub") or "",
            chat_agent=_turn_row.get("agent") or scope_agent or "",
        )
        pump.message_queue = msg_queue  # share the utterance list with the producer
        pump.system_queue = sys_queue   # share system prompt queue with producer
        pump.system_queue_consumer = True  # this producer drains it each turn
        pump.wake_person = inputs_of or ""  # the person whose input the turn takes
        pump.carried = carried
        pump.identity = identity or ""
        pump.artifact_queue = art_queue  # share artifact-interaction queue too
        pump.queue_closed = False  # this producer drains them until it closes them
        pump.stop_and_send = stop_flags  # ownership marker: this producer drains
        if is_viewed:
            pump._plan_filename = self.chat_plan_filename  # inherit from previous pump
        _active_pumps[target_chat_id] = pump
        # A warmup's first turn is running: the messages sent while it got
        # ready are its producer's to drain.
        input_queue.first_turn_started(target_chat_id)
        pump.start()
        # Watch this turn for background work it leaves behind — the ONE arming
        # site that covers every turn source (user send, queue drain, server
        # kick/nudge), viewed or detached. _arm_bg_monitor_after awaits the pump
        # task, which completes only after the producer's finally ran — i.e.
        # AFTER Codex's turn-end hand-off registered its still-running bg
        # sub-agents (the turn-end hook in _enter_pump_loop could race that
        # registration and see has_pending=False, and a pump whose viewer
        # switched chats mid-turn had no arming site at all → its badges never
        # cleared and the review nudge never fired). Idempotent with the other
        # _ensure_bg_monitor callers via the monitors' per-session guards.
        spawn(self._arm_bg_monitor_after(pump, sid, target_chat_id, target_layer),
              name="arm_bg_monitor_after", owner="dashboard_chat_stream")
        if is_viewed:
            self.implementing_plan = ""  # pump owns it now
        return pump

    async def _stream_via_pump(self, pump: ChatStreamPump) -> dict:
        """Attach to a pump and stream events to the WebSocket.

        Client messages go through the one dispatcher table
        (``wire.INBOUND``, the handlers in ws/dashboard_dispatch.py) with
        the stream in hand. Returns {"detached": bool, "resume_msg": dict|None}.

        Event-driven: the socket, the pump queue and the live-app queue are
        awaited together (``asyncio.wait``), so a frame goes out as soon as
        it is queued, whatever the client does; ready queue items are sent
        in batches of up to ``_VIEWER_DRAIN_MAX``. Never
        ``wait_for(receive_text(), 0)``: a zero timeout cancels the receive
        before it runs and starves client messages (Stop included).
        """

        result = {"detached": False, "resume_msg": None}
        self.streaming = True
        # Attach, then snapshot with NO await in between: every event from
        # here on is either in the snapshot or in the queue, never both. The
        # snapshot is encoded at once: the text is the frozen copy (later
        # deltas keep mutating the live dict) and goes out as it is.
        ws_queue = pump.attach(bounded=True)

        # Viewed-chat tag for every frame this loop emits. Deliberately the
        # connection's current chat, NOT pump.chat_id: multi-turn task chats
        # stream a LATER run's pump into the first run's view (_find_task_pump),
        # and the frontend drops stream frames tagged for a chat it isn't
        # showing (background chats must not render into the wrong view).
        frame_chat_id = self.chat_id or pump.chat_id
        stream = StreamCtx(pump, ws_queue, frame_chat_id)

        live = _chat_streaming_state.get(pump.chat_id)
        # The blocks the resume's cut left to the live state that a save has
        # persisted (and trimmed) since: their rows are above the cut, so
        # they go out here, ahead of the blocks still live.
        held_live, self._resume_live = (self._resume_live or {}).get(pump.chat_id), None
        restored: list = []
        if live is not None and held_live is not None and held_live[0] is pump:
            still = {id(b) for b in live.get("live_blocks") or ()}
            restored = [b for b in held_live[1] if id(b) not in still]
        snapshot: str | None = None
        if live and (restored or live.get("streaming")
                     # ^ an active turn with NO output yet must still be
                     # announced — it restores the timer/stop/streaming state
                     # when the user returns to a chat whose turn hasn't
                     # produced content (long spawn / model still thinking).
                     or live.get("live_blocks") or live.get("thinking_active")
                     or live.get("pending_permission")
                     or live.get("meeting_participants")
                     # bg residuals after a turn ended — agents AND commands
                     # (a Commands-only residual previously failed this gate
                     # and the badge was lost on reconnect):
                     or live.get("active_agents")
                     or live.get("active_commands")):
            frame = {"type": wire.LIVE_STATE, **live, "chat_id": frame_chat_id}
            blocks = restored + list(live.get("live_blocks") or ())
            if blocks:
                frame["live_blocks"] = [self._for_this_viewer(b) for b in blocks]
            snapshot = json.dumps(frame, separators=(",", ":"), ensure_ascii=False)

        # Tell the client the viewed chat is streaming, DIRECTLY on this
        # socket. The pump broadcasts the same chat_status via the per-user
        # notify queue, but that queue is drained only BETWEEN the viewed
        # chat's turns, so for the turn THIS loop is about to stream, the
        # broadcast can never land mid-turn. Without the direct send, the
        # dead-session resend path (abort → send → auto-rewarm → turn) left
        # the slice on warmup_ready's 'ready' for the whole turn: no stop
        # button, no timer, until a refresh rebuilt from live_state. Ordered
        # after warmup_started/warmup_ready (same socket), duplicate-safe
        # (setStreaming is idempotent).
        await self._send({"type": wire.CHAT_STATUS, "chat_id": frame_chat_id, "status": chat_phase.STREAMING,
                          **await dashboard_turn_lock.line_of_pump(pump)})
        if snapshot is not None:
            await self._send_text(snapshot)
            logger.info("WS dashboard: sent live_state after attach for chat=%s", pump.chat_id)
        # A resume's attach: the cards a between-turns ask still waits on
        # go out after the live state, whose paint would drop them.
        if self._resume_cards is pump:
            self._resume_cards = None
            await self._send_engine_prompts(pump)

        recv_task = get_task = live_task = notify_task = None
        # The notify queue's items read during the turn that must wait for
        # its end (a server turn, the viewed chat's own status), in order.
        held: list[dict] = []
        try:
            while True:
                if recv_task is None:
                    recv_task = asyncio.create_task(self._receive_client_text())
                if get_task is None:
                    get_task = asyncio.create_task(ws_queue.get())
                if live_task is None:
                    live_task = asyncio.create_task(self.live_queue.get())
                if notify_task is None:
                    notify_task = asyncio.create_task(self.notify_queue.get())
                done, _ = await asyncio.wait(
                    {recv_task, get_task, live_task, notify_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                # The notify item first: a turn-free frame goes out now, the
                # rest waits in order (so a break below never leaves a read
                # item behind: the settle takes an unprocessed result).
                if notify_task in done:
                    item, notify_task = notify_task.result(), None
                    if self._runs_mid_turn(item, pump.chat_id):
                        await self._handle_server_notification(item)
                    else:
                        _hold(held, item)
                # Live-app frames next: they must reach the screen during
                # the turn.
                if live_task in done:
                    frame, live_task = live_task.result(), None
                    await self._send(frame)
                    await self._drain_live_queue()
                if recv_task in done:
                    task, recv_task = recv_task, None
                    if await self._stream_client_message(task, pump, ws_queue, stream, result):
                        break
                if get_task in done:
                    item, get_task = get_task.result(), None
                    if await self._stream_pump_items(item, ws_queue, frame_chat_id, result):
                        break
        finally:
            self.streaming = False
            pump.detach(ws_queue)
            await self._settle_stream_tasks(recv_task, get_task, live_task, notify_task, held)

        return result

    def _runs_mid_turn(self, item: dict, pump_chat_id: str) -> bool:
        """Whether a notify-queue item read during the viewed chat's turn
        runs now: a frame that starts no turn and carries no turn state for
        this view (a notification, the badge count, the share inbox, another
        chat's end-of-turn alert, a file's change, the install, transfer and
        satellite lifecycles, a machine that came or went), a notice about the
        files of the message the turn sends, or a status, read receipt or warmup heartbeat
        of a chat other than the viewed one and the pump's (the sidebar dots
        and badges of the other chats; the viewed chat's own ``ready`` would
        turn Stop back into Send). Everything else (a server turn, the
        viewed chat's status, the rows) waits for the turn's end."""
        kind = item.get("type") if isinstance(item, dict) else None
        if kind in _TURN_FREE_FRAMES:
            return True
        if kind == wire.NOTIFY_CHAT_UI_FRAME:
            frame = item.get("frame")
            return (isinstance(frame, dict) and frame.get("type") == wire.SYSTEM
                    and frame.get("subtype") in _TURN_FREE_NOTICES)
        if kind in (wire.CHAT_STATUS, wire.CHAT_READ, wire.WARMUP_HEARTBEAT):
            cid = item.get("chat_id") or ""
            return bool(cid) and cid not in (self.chat_id, pump_chat_id)
        return False

    async def _settle_stream_tasks(self, recv_task, get_task, live_task, notify_task=None,
                                   held: list[dict] | None = None) -> None:
        """Leave the viewer loop: cancel every pending task, await them
        together, then keep what completed meanwhile: a client message goes
        back to the connection (the multiplex reads it before the socket), a
        live-app frame is sent, a notify item joins the held ones and the
        held ones go back to the front of the notify queue in their order
        (the between-turns loop runs them next). A pump item is dropped (the
        viewer is gone)."""
        tasks = [t for t in (recv_task, get_task, live_task, notify_task) if t is not None]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if (recv_task is not None and not recv_task.cancelled()
                and recv_task.exception() is None):
            self._client_pushback.append(recv_task.result())
        if (live_task is not None and not live_task.cancelled()
                and live_task.exception() is None):
            await self._send(live_task.result())
        held = held if held is not None else []
        if (notify_task is not None and not notify_task.cancelled()
                and notify_task.exception() is None):
            _hold(held, notify_task.result())
        if held:
            self.notify_queue.unget(held)

    async def _wait_between_pumps(self, seconds: float) -> None:
        """The wait for a task chat's or a meeting's next pump, with the
        notify queue read meanwhile the way the stream loop reads it: a
        turn-free item runs, anything else goes back to the front when the
        wait ends."""
        held: list[dict] = []
        deadline = time.monotonic() + seconds
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                try:
                    item = await asyncio.wait_for(self.notify_queue.get(), remaining)
                except asyncio.TimeoutError:
                    return
                if self._runs_mid_turn(item, self.chat_id or ""):
                    await self._handle_server_notification(item)
                else:
                    _hold(held, item)
        finally:
            if held:
                self.notify_queue.unget(held)

    async def _stream_client_message(self, task, pump, ws_queue, stream, result) -> bool:
        """One client message during streaming; True ends the loop."""
        try:
            raw = task.result()
            client_msg = json.loads(raw)
            if not isinstance(client_msg, dict):
                await self._send_error("Invalid message")
                return False
            client_msg = wire.client_frame(client_msg)
            # The between-turn multiplex's revalidation, here too: a turn
            # can last as long as its viewer keeps it going.
            if not await self._session_still_holds():
                pump.detach(ws_queue)
                result["detached"] = True
                return True
            cm_type = client_msg.get("type", "")
            # The one dispatcher table (ws/wire_events.INBOUND): the
            # policy says what a message does to a streaming turn.
            spec = wire.INBOUND.get(cm_type)
            if spec is None or spec.mid_stream == wire.MID_STREAM_DROP:
                logger.warning(
                    "WS dashboard: unhandled client message type=%r during pump streaming: dropped",
                    cm_type
                )
            elif spec.mid_stream == wire.MID_STREAM_DETACH:
                # Chat-switch intent (resume_chat) or a warmup for a
                # DIFFERENT chat (the user opened a new chat and sent
                # its first message while this one is still
                # generating). Detach (the pump keeps running
                # headless) and hand the message back to the main
                # loop for normal dispatch. Swallowed here, the new
                # chat's first turn would be lost and this chat's
                # frames would keep rendering into the new view.
                logger.info("WS dashboard: %s during pump streaming: detaching", cm_type)
                pump.detach(ws_queue)
                dashboard_bind.leave_requests(self)
                result["detached"] = True
                result["resume_msg"] = client_msg
                return True
            elif spec.mid_stream == wire.MID_STREAM_END:
                pump.detach(ws_queue)
                result["detached"] = True
                return True
            elif not await self._turn_refused(spec, client_msg):
                outcome = await getattr(self, spec.handler)(client_msg, stream=stream)
                if outcome == wire.HANDLED_BREAK:
                    return True
        except (WebSocketDisconnect, RuntimeError):
            logger.info("WS dashboard: WS disconnected during pump streaming")
            self._socket_gone = True
            pump.detach(ws_queue)
            result["detached"] = True
            return True
        except json.JSONDecodeError:
            pass
        return False

    def _for_this_viewer(self, event: dict) -> dict:
        """A pushed document's live frame as this connection gets it: its
        WOPI token only when this socket's person is the one it was minted
        for (``artifact_events.for_viewer``); any other frame as is."""
        if not any(k in event for k in artifact_events.LIVE_ONLY_KEYS):
            return event
        return artifact_events.for_viewer(event, self.user_sub)

    async def _stream_pump_items(self, first: dict, ws_queue, frame_chat_id: str,
                                 result: dict) -> bool:
        """``first`` plus every item already waiting (up to the drain cap),
        each sent in order; True ends the loop (the rest of the batch is
        dropped, as the loop never reads past its end). The send does not
        wait on the socket, so the batch ends with an explicit yield."""
        items = [first]
        for _ in range(_VIEWER_DRAIN_MAX):
            try:
                items.append(ws_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        for item in items:
            if await self._stream_pump_item(item, frame_chat_id, result):
                return True
        await asyncio.sleep(0)
        return False

    async def _stream_pump_item(self, item: dict, frame_chat_id: str, result: dict) -> bool:
        """One pump item to the socket; True ends the loop."""
        pt = item.get("pump_type", "")

        if pt == wire.PUMP_WS_EVENT:
            event = item["event"]
            # Plan mode's entry: the session's mode is already set by the pump
            # (the pre-plan mode is session state: session_state.pre_plan_mode).
            event = self._for_this_viewer(event)
            await self._send({**event, "chat_id": frame_chat_id})

        elif pt == wire.PUMP_PERMISSION_PROMPT:
            perm_data = item["perm_data"]
            event = {"type": wire.PERMISSION_PROMPT,
                     "request_id": perm_data["request_id"],
                     "tool_name": perm_data["tool_name"],
                     "tool_input": perm_data.get("tool_input", {}),
                     "chat_id": frame_chat_id}
            if item.get("meeting_agent"):
                event["meeting_agent"] = item["meeting_agent"]
            await self._send(event)

        elif pt == wire.PUMP_PLAN_REVIEW:
            perm_data = item["perm_data"]
            await self._send({"type": wire.PLAN_REVIEW,
                         "request_id": perm_data["request_id"],
                         "plan": perm_data.get("plan", ""),
                         "tool_input": perm_data.get("tool_input", {}),
                         "filename": item.get("filename", ""),
                         "chat_id": frame_chat_id})

        elif pt == wire.PUMP_QUESTION_PROMPT:
            # Codex request_user_input → the dashboard question card. Unlike
            # Claude's fire-and-forget `question` (answer = a fresh chat turn),
            # this carries a request_id: the held turn resumes only when the
            # FE answers via `question_response`.
            perm_data = item["perm_data"]
            await self._send({"type": wire.QUESTION,
                         "request_id": perm_data["request_id"],
                         "tool_name": perm_data.get("tool_name", ""),
                         "tool_input": perm_data.get("tool_input", {}),
                         "chat_id": frame_chat_id})

        elif pt == wire.PUMP_MODE_RESTORED:
            await self._send({"type": wire.MODE_CHANGED, "mode": item["mode"], "chat_id": frame_chat_id})

        elif pt == wire.PUMP_ARTIFACT_INTERACTION:
            # Drained backchannel interaction: the transcript chip
            # renders at delivery time (the row is already persisted).
            await self._send({
                "type": wire.ARTIFACT_INTERACTION,
                "token": item.get("token", ""),
                "title": item.get("title", ""),
                "payload": item.get("payload"),
                "chat_id": frame_chat_id,
            })

        elif pt == wire.PUMP_APP_ACTION:
            # A drained or steered app note: the item is the frame
            # (``artifact_events.ws_frame``), so a steered note keeps its mark.
            frame = {k: v for k, v in item.items() if k != "pump_type"}
            await self._send({**frame, "type": wire.APP_ACTION, "chat_id": frame_chat_id})

        elif pt == wire.PUMP_IS_DONE:
            pass  # Turn boundary: pump already saved to DB

        elif pt == wire.PUMP_ALL_DONE:
            await self._send({"type": wire.DONE, "chat_id": frame_chat_id})
            return True

        elif pt == wire.PUMP_ERROR:
            # The turn ended on an error: the frame goes out now and the
            # loop keeps reading, so the ``done`` that follows the pump's
            # end (``pump_ended``) reaches the client after the turn's rows
            # landed. "done means persisted" holds for a failed turn too.
            frame = {"type": wire.ERROR, "message": item["message"], "chat_id": frame_chat_id}
            if item.get("reason"):
                frame["reason"] = item["reason"]
                frame["resets_at"] = item.get("resets_at", "")
            await self._send(frame)
            result["errored"] = True

        elif pt == PUMP_RESYNC:
            # This viewer fell a full queue behind: resync it the way a
            # reconnect does (chat_history, then a fresh live_state) through
            # a same-chat resume that never reaps the pump.
            logger.info("WS dashboard: viewer behind on chat=%s: resyncing", frame_chat_id)
            result["detached"] = True
            result["resume_msg"] = {"type": wire.IN_RESUME_CHAT,
                                    "chat_id": frame_chat_id, "_resync": True}
            return True

        elif pt in (wire.PUMP_DETACHED, wire.PUMP_ENDED):
            # Another WS took over, or the pump finished/died. A
            # pump_ended seen HERE means this loop never consumed
            # all_done (the turn ended on an error, or the loop attached
            # after the producer's final flush, a mid-turn re-attach racing
            # the turn's end), so the client never got its `done`: always
            # send it. A loop that did see all_done broke at that branch
            # and never reads pump_ended, so this cannot double-send. After
            # an error the loop leaves the way a done turn does, so the
            # turn-end work on the way out still runs.
            if pt == wire.PUMP_ENDED:
                await self._send({"type": wire.DONE, "chat_id": frame_chat_id})
            result["detached"] = not result.get("errored", False)
            return True

        return False

    async def _enter_pump_loop(self) -> ChatStreamPump | None:
        """If there's an active pump for the current chat, attach and stream.

        Handles chat switching (resume_chat) within the loop. Returns the
        last pump that was streamed, or None if no pump was active.

        For multi-turn task chats: after a turn's pump finishes, re-sends
        chat_history with all turns' messages, waits briefly for the next
        turn's pump, and attaches if one appears. When a pump from a
        different chat_id (new turn) is found, re-sends history first so
        the frontend has the new turn's user message.
        """
        last_pump = None
        task_wait_retries = 0
        last_pump_chat_id: str | None = None
        # Bounded so a pathological promise→die→promise→die interleave can't
        # spin; in practice one re-send converges (the turn is persisted).
        history_resend_budget = 2
        resynced = False
        while True:
            pump = _active_pumps.get(cast("str", self.chat_id))
            # Never attach to an active external session's pump (phone/website/
            # webhook): attach() would steal its stream and kill the live call.
            # These are viewed read-only via chat_history (_handle_resume_chat).
            if pump and pump.source_type in session_kind.EXTERNAL_DRIVEN_SOURCE_TYPES:
                pump = None
            if (not pump or pump.is_done):
                pump = await run_db(self._find_task_pump)
            if not pump or pump.is_done:
                # Wait briefly for next pump: task chats (multi-turn) OR meetings
                is_meeting = bool(await run_db(task_store.get_active_meeting_for_chat, self.chat_id))
                max_retries = 15 if is_meeting else 5  # 30s for meetings, 10s for tasks
                should_poll = (
                    last_pump and task_wait_retries < max_retries and (
                        session_kind.is_task_chat_id(self.chat_id)
                        or is_meeting
                    )
                )
                if should_poll:
                    task_wait_retries += 1
                    await self._wait_between_pumps(_PUMP_POLL_S)
                    continue
                # Resume promised an attach for this chat (its history went out
                # TRUNCATED at the pump's cutoff) but the pump finished in the
                # gap before we got here: the final turn's rows are missing
                # client-side and no live_state/done will ever arrive. Re-send
                # fresh history — the turn is persisted by now (_save_turn_blocks
                # runs before the pump is removed). A new pump may re-promise
                # (we attach next pass); otherwise the next pass breaks clean.
                if (self.chat_id and self.promised_pump_chat == self.chat_id
                        and history_resend_budget > 0):
                    history_resend_budget -= 1
                    self.promised_pump_chat = None
                    logger.info(
                        "WS dashboard: promised pump gone before attach for "
                        "chat=%s — re-sending history", self.chat_id
                    )
                    await self._handle_resume_chat({"chat_id": self.chat_id, "_delta": True})
                    continue
                if resynced:
                    # The turn ended during a resync: what the normal exit
                    # below would have flushed is still pending.
                    await self._flush_pending_control_requests()
                if await self._drain_input_queue():
                    continue
                break

            task_wait_retries = 0
            self.promised_pump_chat = None  # attaching now — promise kept

            # New turn's pump found (different chat_id) — re-send history
            # so the frontend gets the new turn's user message before streaming
            if (pump.chat_id != last_pump_chat_id and last_pump_chat_id is not None
                    and session_kind.is_task_chat_id(self.chat_id)):
                await self._handle_resume_chat({"chat_id": self.chat_id, "_delta": True})

            last_pump_chat_id = pump.chat_id
            last_pump = pump
            try:
                result = await self._stream_via_pump(pump)
            finally:
                # Before a resume can move the viewer: the interactions a
                # closed pump queue held are recorded for the chat they were
                # queued in, also when the viewer loop raised.
                self._take_artifact_leftover(pump, self.chat_id or pump.chat_id)

            if self.chat_id and input_queue.deleting(self.chat_id) and not result.get("resume_msg"):
                # The chat is being deleted under this view: nothing of the
                # loop's way out runs for it (no re-send, no monitor, no
                # drain), what the connection held for it goes, and the
                # socket leaves the chat so no poll names it again.
                self._cancel_artifacts(self.chat_id)
                self.implement_queue[:] = [
                    it for it in self.implement_queue if (it.chat_id or self.chat_id) != self.chat_id]
                dashboard_bind.off_chat(self)
                break

            if result.get("resume_msg"):
                rm = result["resume_msg"]
                resynced = bool(rm.get("_resync"))
                if rm.get("type") == wire.IN_RESUME_CHAT:
                    prev_chat, prev_sid = self.chat_id, self.session_id
                    await self._handle_resume_chat(rm)
                    # Only a SAME-chat resume supersedes the old sid — on a
                    # chat switch the old entry still serves the backgrounded
                    # chat's server kicks.
                    self._register_notify_queue(
                        replaces=prev_sid
                        if rm.get("chat_id") == prev_chat else "",
                    )
                else:
                    # warmup / pre_warmup that escaped the streaming loop —
                    # route through the normal dispatcher (it backgrounds
                    # pre_warmup and runs warmup's full path).
                    await self._dispatch_client_message(rm)
                    if not self.chat_id:
                        break  # leave_chat: the socket shows no chat to attach to
                continue

            # For task chats and meetings: after a turn finishes, re-send
            # the history (the rows this client lacks, when it takes
            # deltas), then loop to wait for the next pump.
            if not result.get("detached") and (
                session_kind.is_task_chat_id(self.chat_id)
                or await run_db(task_store.get_active_meeting_for_chat, self.chat_id)
            ):
                await self._handle_resume_chat({"chat_id": self.chat_id, "_delta": True})
                continue

            # Normal exit (done, abort, close, WS disconnect)
            if not result.get("detached"):
                await self._flush_pending_control_requests()
                if pump._plan_filename:
                    # Carry to the next pump so plan edits keep updating the
                    # SAME plan file across turns (was a dead closure local —
                    # only the resume-from-DB path ever restored it).
                    self.chat_plan_filename = pump._plan_filename
                if pump.implementing_plan and not pump.message_queue:
                    chat_writer.submit(
                        cast("str", self.chat_id),
                        functools.partial(task_store.update_chat_plan_status,
                                          cast("str", self.chat_id), pump.implementing_plan,
                                          "implemented"),
                        label="plan_implemented",
                    )
                    await self._send({"type": wire.PLAN_STATUS,
                                 "filename": pump.implementing_plan,
                                 "status": "implemented"})
                    pump.implementing_plan = ""
            # Background subagents still running after the turn returned → watch
            # for their (deterministic) completion + nudge. Launched even on
            # detach (another tab) — the monitor's own per-session running-guard
            # dedups, so whichever owner gets here first wins and the nudge fires
            # exactly once. Pending count from the SubagentRegistry, not a FIFO.
            self._ensure_bg_monitor()
            if await self._drain_input_queue():
                continue
            break

        return last_pump

    def _take_artifact_leftover(self, pump: ChatStreamPump, chat_id: str) -> None:
        """What ``pump``'s artifact queue held when it closed, onto the
        connection's, recorded for ``chat_id``: ahead of what was queued
        after the close."""
        if self._closed_by_revalidation:
            return
        arts = pump.take_artifact_leftover()
        for it in arts:
            it["chat_id"] = chat_id
        self.artifact_queue[:0] = arts

    def _queue_interaction(self, pump: ChatStreamPump, interaction: dict, chat_id: str) -> bool:
        """An artifact interaction or app action behind the streaming turn:
        on the pump's queue, or once that closed on the connection's, for
        the drain on the loop's way out. False at the cap."""
        if not pump.queue_closed:
            return pump.queue_artifact(interaction)
        from core.events.artifact_events import QUEUE_CAP
        self._take_artifact_leftover(pump, chat_id)
        if sum(it.get("chat_id", chat_id) == chat_id for it in self.artifact_queue) >= QUEUE_CAP:
            return False
        interaction["chat_id"] = chat_id
        self.artifact_queue.append(interaction)
        return True

    def _cancel_artifacts(self, chat_id: str) -> None:
        """Drop the interactions and the implement message the connection
        holds for ``chat_id``."""
        self.artifact_queue[:] = [it for it in self.artifact_queue
                                  if it.get("chat_id", chat_id) != chat_id]
        self.implement_queue[:] = [q for q in self.implement_queue
                                   if (q.chat_id or chat_id) != chat_id]

    async def _turn_person(self, chat_id: str, sid: str) -> tuple[str | None, str | None, Any]:
        """``(inputs of, identity, take)`` of a turn on ``sid``: this socket's
        person twice and None (the claim keeps only ``cap_taker``'s), except on
        a judged chat: the person its context names, whose input it takes only
        while attended (``runs_for_nobody``), and ``takes_wake``'s."""
        chat = await self._judged_chat_row(chat_id)
        if chat is None:
            return self.user_sub or "", self.user_sub or "", None
        from core.config import spender
        from core.session import session_state
        identity = await run_db(spender.session_person, sid)
        lane = chat.get("origin") == "delegated"
        attended = not session_state.runs_for_nobody(sid, chat_id, lane=lane)
        return ((identity if attended else None), identity,
                chat_rebuild.takes_wake(identity, chat.get("agent") or "", built=session_state.built_role(sid),
                                        built_for=await run_db(chat_rebuild.built_for_now, sid, chat.get("agent") or ""),
                                        lane=lane))

    def _take_connection_items(self, chat_id: str) -> tuple[list[TurnInput], list[dict]]:
        """The implement message and the interactions the connection holds
        for ``chat_id``, taken out in order; the other chats' stay."""
        msgs = [q for q in self.implement_queue if (q.chat_id or chat_id) == chat_id]
        gone = {id(q) for q in msgs}
        self.implement_queue[:] = [q for q in self.implement_queue if id(q) not in gone]
        arts = [it for it in self.artifact_queue if it.get("chat_id", chat_id) == chat_id]
        self.artifact_queue[:] = [it for it in self.artifact_queue
                                  if it.get("chat_id", chat_id) != chat_id]
        return msgs, arts

    async def _drain_input_queue(self) -> bool:
        """The viewed chat's next turn on the loop's way out: the messages
        this person queued in the chat (``input_queue``), the implement
        message and the interactions this connection holds for it, out
        through the dead-session heal a send takes, as one turn. True when a
        turn started, or a pump drives the chat already (the loop attaches
        to it). The chat's claim is held until the pump is registered, so no
        other starter (the headless delivery, a teammate's send) starts a
        second turn. Another person's messages are the delivery's."""
        if self._closed_by_revalidation or self._socket_gone:
            return False
        cid = self.chat_id
        if not (cid and self.agent_name):
            return False
        # A chat getting ready starts nothing here: its first turn takes what
        # waits. A chat being deleted starts nothing ever again. While new
        # work is held (a stop, an update) what waits stays in the queue.
        if (input_queue.deleting(cid) or input_queue.getting_ready(cid)
                or input_queue.frozen()):
            return False
        # The connection's own throttled re-check, as before a client
        # message: a turn this socket starts runs as its person.
        if not await self._session_still_holds():
            return False
        q = await input_queue.loaded(cid)
        live = _active_pumps.get(cid)
        if live is not None and not live.is_done:
            # A pump drives the chat: attach to it (its end drains again). An
            # external one (a phone call) is never attached: the queue waits.
            return live.source_type not in session_kind.EXTERNAL_DRIVEN_SOURCE_TYPES
        if q.claimed:
            # Another starter (the headless delivery) brings the chat's next
            # turn up: this viewer attaches to it. One that let the chat go
            # with no turn (a close's hold) leaves the drain to go on.
            if await self._await_chat_pump(cid):
                return True
            live = _active_pumps.get(cid)
            if q.claimed or (live is not None and not live.is_done):
                return False
        mine = q.of(self.user_sub or "")
        has_items = bool(mine) or any(
            (it.chat_id or cid) == cid for it in self.implement_queue) or any(
            it.get("chat_id", cid) == cid for it in self.artifact_queue)
        if not has_items:
            return False
        claim = q.try_claim(self.user_sub or "")
        if claim is None:
            return False
        released = False
        taken: list = []
        spoken: list = []
        consumed: dict | None = None
        handed = False   # the taken messages went out, were dropped or went back
        try:
            if self._view_only or await self._deny_task_continue(cid, quiet=True):
                # The drive gate at send time: a message queued earlier may go
                # out much later, and its author may no longer drive the chat.
                await input_queue.return_items(cid, q.take(self.user_sub or ""), "drive_refused")
                self._cancel_artifacts(cid)
                return False
            # The sender's own gates (their budget, their pool's cap) before
            # anything is taken: a refusal returns the queue and leaves the
            # connection's implement message and interactions for a later drain.
            refusal = await self._sender_refusal(cid)
            if refusal:
                await input_queue.return_items(cid, q.take(self.user_sub or ""), "drive_refused", why=refusal)
                return False
            taken = q.take(self.user_sub or "")
            spoken, arts = self._take_connection_items(cid)
            batch: TurnInput | None = None
            from ws import artifact_interactions as _ai
            if arts:
                # The interactions' rows and chips first, as the between-turns
                # send persists them before its framed turn (a live terminal
                # taking the turn below persists none). Lane-ordered after the
                # finished turn's rows and before the next pump's.
                rows = [(artifact_events.event_type(it), artifact_events.event_row_json(it)) for it in arts]

                def _rows_job() -> None:
                    for etype, edata in rows:
                        task_store.add_chat_message(cid, "event", "", event_type=etype,
                                                    event_data=edata)

                await chat_writer.submit(cid, _rows_job, label="artifact_batch")
                for it in arts:
                    await self._send(artifact_events.ws_frame(it, cid))
            if taken or spoken:
                batch = TurnInput.combine([qi.item for qi in taken] + spoken)
                logger.info(
                    "WS dashboard: %s queued message(s) out as "
                    "the next turn, chat=%s", len(taken) + len(spoken), cid[:8]
                )
                # The interactions ride the same turn, framed after the
                # messages: their rows stand already, so only the model's
                # text grows (the batch's own rows are the messages').
                cli_text = batch.cli_text
                if arts:
                    cli_text = f"{cli_text}\n\n{_ai.frame_text(arts)}"
                probe: dict[str, Any] = {"text": cli_text, "chat_id": cid}
                if batch.photos_dropped:
                    probe["_photos_dropped"] = batch.photos_dropped
            else:
                probe = {"text": _ai.frame_text(arts), "chat_id": cid, "_artifact_framed": True}
            heal = await self._heal_viewed_session(probe)
            if heal == HEAL_RECONNECTING:
                # The machine is still reconnecting: everything waits, nothing
                # is destroyed (the reconnect pass arms the queue again).
                handed = True
                await self._defer_drain(cid, q, claim, taken, spoken, with_interactions=bool(arts))
                released = True
                return False
            if heal == HEAL_REFUSED:
                # A teammate's live terminal refused this person: nothing was
                # typed, so their messages wait for it to close (marked; the
                # close arms the queue).
                handed = True
                await self._defer_drain(cid, q, claim, taken, spoken, with_interactions=False,
                                        waiting=input_queue.WAITING_TERMINAL)
                released = True
                return False
            if heal != HEAL_READY:
                from core.session import interactive_session
                if batch is not None and interactive_session.find_live_for_chat(cid):
                    # A live terminal took the batch and wrote its row: the
                    # queued rows are done.
                    handed = True
                    await q.drop_job(taken)
                    input_queue.fan_out(cid, {"type": wire.QUEUE_SENT,
                                              "queue_ids": [qi.queue_id for qi in taken],
                                              "message_ids": [], "text": batch.text,
                                              **batch.frame_fields()},
                                        authors=(self.user_sub,))
                    input_queue.tell_photos(cid, taken, joined=True)
                else:
                    q.put_back(taken)
                    self.implement_queue[:0] = spoken
                return False
            if not self.session_id:
                q.put_back(taken)
                self.implement_queue[:0] = spoken
                await self._send_error("The chat's session has not started yet. Open the chat again.")
                await self._send({"type": wire.DONE, "chat_id": cid})
                return False
            prompt, consumed = probe["text"], None
            if batch is not None:
                prompt, consumed = await self._prepared_prompt(
                    cid, probe["text"], new_text=batch.text, layer=self.layer,
                    session_id=self.session_id or "", framed=bool(arts))
            rows_first = asyncio.get_running_loop().create_future() if batch is not None else None
            try:
                pump = await self._start_new_stream(
                    prompt,
                    target_session_id=self.session_id,
                    target_chat_id=cid,
                    target_layer=self.layer,
                    images=(batch.images or None) if batch is not None else None,
                    files=(batch.files or None) if batch is not None else None,
                    rows_first=rows_first,
                    typed=batch is not None,
                )
            except TurnDeferred as deferred:
                self._restore_abort_flags(cid, consumed)
                handed = True
                await self._defer_drain(cid, q, claim, taken, spoken, with_interactions=bool(arts),
                                        waiting=deferred.waiting, deferred=deferred)
                released = True
                return False
            handed = pump is not None
            q.release(claim)
            released = True
            if pump is None:
                self._restore_abort_flags(cid, consumed)
                q.put_back(taken)
                self.implement_queue[:0] = spoken
                handed = True
                await self._send({"type": wire.DONE, "chat_id": cid})
                return False
            if rows_first is not None:
                self._announce_sent(cid, taken + [
                    input_queue.QueuedInput(queue_id="", chat_id=cid,
                                            author_sub=self.user_sub or "", item=it)
                    for it in spoken], rows_first, pump)
            return True
        except BaseException:
            # A heal or a start that raised (a warmup refused because the
            # chat's machine is offline) sent nothing: the taken messages
            # wait again, before the release below arms their delivery, the
            # connection's own items go back too, and the abort flags the
            # prompt consumed return to the chat.
            if not handed:
                q.put_back([qi for qi in taken if qi not in q.items])
                self.implement_queue[:0] = spoken
                self._restore_abort_flags(cid, consumed)
            raise
        finally:
            if not released:
                q.release(claim)

    async def _defer_drain(self, cid: str, q, claim, taken: list, spoken: list, *,
                           with_interactions: bool,
                           waiting: str = input_queue.WAITING_RECONNECT,
                           deferred: TurnDeferred | None = None) -> None:
        """The drain's turn waits (for the chat's machine, or ``waiting``: a
        teammate's terminal to close): the queued messages go back (marked,
        so their chips say why), the connection's spoken items too; the
        interactions' rows are written already, so they get the not-sent line
        instead. The claim goes without re-arming (the reconnect pass, the
        resume watcher or the terminal's close arms the queue). No ``done``,
        as on the drain's other exits without a turn: the page is not
        streaming here, and a ``done`` on an empty bubble makes it refetch,
        which drains again."""
        for qi in taken:
            qi.waiting = waiting
        q.put_back([qi for qi in taken if qi not in q.items])
        self.implement_queue[:0] = spoken
        q.release(claim, rearm=False)
        if taken:
            input_queue.fan_out_snapshot(cid)
        if with_interactions:
            await self._send_deferred_line(cid, deferred)

    async def _await_chat_pump(self, cid: str, timeout: float = 3.0) -> bool:
        """Wait for the pump another starter is bringing up on ``cid``: True
        once it is live (the loop attaches), False when the starter let go
        without one."""
        q = input_queue.get(cid)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            live = _active_pumps.get(cid)
            if live is not None and not live.is_done:
                return live.source_type not in session_kind.EXTERNAL_DRIVEN_SOURCE_TYPES
            if not q.claimed:
                return False
            await asyncio.sleep(0.05)
        return False

    def _announce_sent(self, cid: str, items: list, rows_first: asyncio.Future, pump=None) -> None:
        """The rows of a delivered batch, one per message, submitted now (no
        await since its pump registered, so the lane orders them before
        every row of the turn), then ``queue_sent`` with their ids to the
        chat's audience and the authors, then ``rows_first`` lets the
        engine have the batch. A failed write puts the messages back (their
        queue rows stand) and ends the turn on the error."""
        q = input_queue.get(cid)
        batch = TurnInput.combine([qi.item for qi in items])

        def _landed(fut: asyncio.Future) -> None:
            if fut.cancelled() or fut.exception() is not None:
                q.put_back([qi for qi in items if qi.queue_id])
                if not rows_first.done():
                    rows_first.set_exception(
                        fut.exception() or RuntimeError("the queued rows were not written"))
                return
            input_queue.fan_out(cid, {"type": wire.QUEUE_SENT,
                                      "queue_ids": [qi.queue_id for qi in items if qi.queue_id],
                                      "message_ids": fut.result(), "text": batch.text,
                                      **batch.frame_fields()},
                                authors={qi.author_sub for qi in items})
            input_queue.tell_photos(cid, items)
            if not rows_first.done():
                rows_first.set_result(fut.result())

        q.accept_job(items, pump=pump).add_done_callback(_landed)
