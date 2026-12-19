"""User sends: the chat turn itself, stop-and-send, delivery into a live
interactive session, artifact interactions, app actions and read receipts.

``ChatSendMixin`` is one of the mixins ``ws/dashboard_chat.py`` assembles into
``ChatController``; methods run with the connection's full attribute state
and reach the other mixins through ``self``. Nothing here is standalone.
"""

import asyncio
import dataclasses
import functools
import json
import logging
from typing import TYPE_CHECKING, Any, cast

import config
from core import drain, work_gate
from core.config import spender
from core.events import chat_steer, chat_writer, input_queue
from core.events.common_events import TurnInput
from core.events.stream_pump import _active_pumps, shelve_undelivered
from core.permission_modes import ASK_MODE
from core.session import (
    chat_rebuild,
    interactive_session,
    visibility as _vis,
    warmup_registry,
)
from core.session.session_manager import (
    live_session,
    reconnecting,
    release_unheld,
    wait_reconnect,
)
from services.notifications import notification_manager
from storage import database as task_store
from storage.pg import run_db
from ws import dashboard_bind, dashboard_turn_lock, wire_events as wire

# ws/dashboard.py assembles the connection from the mixins at its end, so
# its helpers are imported inside the functions that call them: this
# module imports first too (tests/core/test_import_layers.py).
from ws.dashboard_cancelled import cancelled_context
from ws.dashboard_chat_text import (
    _REVIVAL_WAIT_S,
    HEAL_ANSWERED,
    HEAL_READY,
    HEAL_RECONNECTING,
    HEAL_REFUSED,
    HEAL_WORKING,
    LIVE_TERMINAL_REFUSED,
    RECONNECTING_NOT_SENT,
    TurnDeferred,
)
from ws.dashboard_pty import TerminalTypingMixin

if TYPE_CHECKING:
    from core.execution_layer import ExecutionLayer
    from ws.artifact_interactions import PressRefused
    from ws.dashboard_host import DashboardHost as _Host
else:
    _Host = object

logger = logging.getLogger("otodock")

#: The sender's own gates whose cause is the sender's own account.
USAGE_LIMIT_REACHED = "the sender's usage limit is reached"
SUBSCRIPTION_CAP_REACHED = "the sender's subscription cap is reached"


def _own_cause(sentence: str, own: bool) -> str:
    """A cause of the sender's own account: the chat's to read only when the
    sender owns the chat (``input_queue.ChatCause``)."""
    return input_queue.ChatCause(sentence) if own else sentence


def _terminal_chat_away(chat: dict) -> bool:
    """A terminal chat whose computer is away now: its queued messages wait
    for the terminal. Synchronous: the DB executor."""
    from core import execution_mode
    from services.remote import away_day
    return (execution_mode.is_interactive(chat_override=chat.get("execution_mode") or None)
            and away_day.chat_away(chat) is not None)

class ChatSendMixin(TerminalTypingMixin):
    """User sends: the chat turn itself, stop-and-send, delivery into a live"""

    # The connection state this mixin assigns, declared where it assigns it:
    # the type checker reads an attribute a mixin assigns from the mixin
    # first. Annotations only (strings), no class attributes.
    agent_name: "str"
    chat_id: "str | None"
    layer: "ExecutionLayer | None"
    session_id: "str | None"

    async def _pool_cap_gate(self) -> str:
        """The sender's own-pool subscription cap on this chat's engine
        (``services.billing.pool_caps``). Returns ``blocked`` (a
        ``limit_reached`` went out, the turn stops), ``continue`` (a hit
        under ``continue`` with a key to continue on: the turn runs and the
        session is moved off its OAuth account) or ``ok``; a warning and a
        continued hit both send ``limit_warning`` with the ``pool`` reading."""
        from core.session.session_manager import resolve_execution_path
        from services.billing import pool_caps
        from services.engines import subscription_pool
        row = await run_db(task_store.get_chat, self.chat_id) if self.chat_id else None
        layer_path = await run_db(
            resolve_execution_path, self.agent_name, (row or {}).get("execution_path", ""))
        cap = await run_db(pool_caps.evaluate, "user", self.user_sub, layer_path)
        if cap.allowed:
            if cap.warning:
                await self._send({"type": wire.LIMIT_WARNING, "pool": cap.to_public()})
            return "ok"
        if cap.on_reached == "continue" and await run_db(
            subscription_pool.cap_continue_available, layer_path, self.user_sub,
        ):
            await self._send({"type": wire.LIMIT_WARNING, "pool": cap.to_public()})
            return "continue"
        await self._send({"type": wire.LIMIT_REACHED, "pool": cap.to_public()})
        return "blocked"

    async def _recycle_session(self, why: str) -> None:
        """Close the chat's live session and re-warm it synchronously, so the
        turn about to run binds a fresh acquisition. close_session releases
        the slot and the subscription; the JSONL stays, so the re-warm
        resumes the conversation (one respawn and its prompt cache)."""
        logger.info(
            "WS dashboard _handle_chat: %s — recycling session "
            "%s for chat=%s", why, self.session_id, self.chat_id
        )
        try:
            await chat_rebuild.close_chat_session(
                {"id": self.chat_id or "", "session_id": self.session_id}, reason="recycle", require_idle=False,
                lock=False, headless_only=True, drop_away=True)
        except Exception:  # noqa: BLE001  # closing a session that is being replaced or released
            logger.warning(
                "session recycle: close_session failed for %s", self.session_id,
                exc_info=True,
            )
        self.session_id = None
        await self._handle_warmup({
            "agent": self.agent_name,
            "chat_id": self.chat_id,
            "permission_mode": ASK_MODE,
        }, background=False)

    async def _recycle_if_on_own_oauth(self) -> None:
        """Under a pool cap's ``continue``: a warm session still bound to one
        of the sender's own OAuth accounts is recycled so the re-warm takes
        a key (the pool excludes the OAuth accounts at spawn). Never
        mid-turn (a queued turn rides its session) and never an interactive
        terminal (a PTY holds live TUI state)."""
        from services.engines import subscription_pool
        from storage.billing import subscription_store
        pump = _active_pumps.get(cast("str", self.chat_id))
        if pump and not pump.is_done:
            return
        if interactive_session.terminals_to_ask(self.chat_id, self.session_id):
            return
        bound = await run_db(subscription_pool.get_session_subscription, self.session_id)
        row = await run_db(subscription_store.get_subscription, bound) if bound else None
        if not row or row.get("auth_type") != "oauth" or row.get("owner_sub") != self.user_sub:
            return
        await self._recycle_session("pool cap reached, session on an own OAuth account")

    async def _waits_for_compute(self) -> bool:
        """The viewed chat's session ended and the install's own compute
        machine, the only place it can start again, restarted a moment ago:
        the send waits in the chat's queue as it does for a machine that
        reconnects, and goes out at the machine's sign-in. Nothing of the
        session is touched."""
        from services.remote import compute_bootstrap
        chat = await run_db(task_store.get_chat, self.chat_id) if self.chat_id else None
        if not await run_db(functools.partial(compute_bootstrap.chat_waits, chat, person=self.user_sub or "")):
            return False
        logger.info("WS dashboard _handle_chat: chat=%s waits for the compute machine, "
                    "which restarted a moment ago", self.chat_id)
        return True

    def _a_key_left_the_session(self) -> bool:
        """The live session carries a key's mark, and nothing of it runs any
        more: no turn on the chat, no background work or tool job it started.
        No await."""
        from core.session import background_leash, key_rows
        sid = self.session_id or ""
        if not key_rows.marked(sid):
            return False
        pump = _active_pumps.get(self.chat_id or "")
        return not (pump and not pump.is_done) and not background_leash.holds_session(sid)

    async def _heal_viewed_session(self, msg: dict) -> str:
        """The viewed chat's session, ready for a turn: warmed when there is
        none, re-warmed when it died (a live interactive revival takes the
        send instead), recycled when a Shared-only chat changed sender or a
        key's turn left it with nothing running, given
        the mode or model picked while it was away. ``HEAL_ANSWERED`` when the
        send was typed into a live terminal, ``HEAL_REFUSED`` when a
        teammate's live terminal refused it read-only (the caller stops
        either way); ``HEAL_RECONNECTING`` when its
        machine is still reconnecting after the wait, or when the session
        ended and the install's own compute machine restarted a moment ago
        (nothing was touched, the send waits); else ``HEAL_READY``. ``msg`` is the composer frame a
        live terminal would take."""
        from ws.dashboard import _role_and_layer
        # Auto-warmup if we have agent but no session. background=False: this
        # turn needs the session synchronously (the caller reads session_id
        # right after), so wait for the spawn rather than backgrounding it.
        # A reconnect already waited out (that warmup's reuse branch, or the
        # warmup whose inline kick this send is) is not waited for again.
        warmed_here = bool(msg.get("_reconnect_waited"))
        if not self.session_id and self.agent_name and self.chat_id:
            if await self._waits_for_compute():
                return HEAL_RECONNECTING
            warmed_here = True
            await self._handle_warmup({
                "agent": self.agent_name,
                "chat_id": self.chat_id,
                "permission_mode": ASK_MODE,
            }, background=False)

        # Auto-warmup if session died (idle reap, process crash, etc.)
        if self.session_id and self.agent_name and self.chat_id:
            alive = self.layer and await self.layer.is_session_alive(self.session_id)
            if not alive:
                # The headless liveness check above never sees PTY sessions
                # (they live in interactive_session, not the layer's registry):
                # a live interactive revival must take this send, or the warmup
                # below spawns a headless TWIN on the same session id whose
                # stale sibling's eventual teardown wipes the survivor's
                # permission/secret state.
                live = await self._deliver_chat_to_live_interactive(msg)
                if live:
                    return HEAL_REFUSED if live == LIVE_TERMINAL_REFUSED else HEAL_ANSWERED
                # Single-flight: a warmup already in flight for this chat (the
                # chat-open revival racing this send) owns the respawn — await
                # it bounded, then re-check BOTH registries. Only a still-dead
                # session with none in flight synthesizes a warmup below.
                inflight = warmup_registry.get(self.chat_id)
                if inflight is not None:
                    logger.info(
                        "WS dashboard _handle_chat: warmup in flight for "
                        "chat=%s — awaiting it instead of re-warming", self.chat_id
                    )
                    try:
                        await asyncio.wait_for(
                            inflight.completed.wait(), timeout=_REVIVAL_WAIT_S)
                    except asyncio.TimeoutError:
                        logger.warning(
                            "WS dashboard _handle_chat: in-flight warmup for "
                            "chat=%s still running after "
                            "%.0fs — falling back to auto-warm",
                            self.chat_id, _REVIVAL_WAIT_S
                        )
                    live = await self._deliver_chat_to_live_interactive(msg)
                    if live:
                        return HEAL_REFUSED if live == LIVE_TERMINAL_REFUSED else HEAL_ANSWERED
                    # The finished warmup may have bound a NEW session id to the
                    # chat row — adopt it (+ its layer) before re-checking.
                    _cur = await run_db(task_store.get_chat, self.chat_id) or {}
                    _cur_sid = _cur.get("session_id") or ""
                    if _cur_sid and _cur_sid != self.session_id:
                        self.session_id = _cur_sid
                        _, self.layer = await run_db(
                            _role_and_layer, self.user_sub, self.agent_name, _cur,
                            fallback_user=self.user,
                        )
                    alive = self.layer and await self.layer.is_session_alive(self.session_id)
            if not alive and self.layer:
                # A machine in its reconnect grace is coming back: the dead
                # path below would drop the live session.
                if not (warmed_here and reconnecting(self.session_id)):
                    alive = await wait_reconnect(self.session_id)
                if not alive and reconnecting(self.session_id):
                    logger.info("WS dashboard _handle_chat: session %s "
                                "is still reconnecting, chat=%s — the send waits",
                                self.session_id, self.chat_id)
                    return HEAL_RECONNECTING
            if not alive and await self._waits_for_compute():
                return HEAL_RECONNECTING
            if not alive:
                logger.info(
                    "WS dashboard _handle_chat: session %s "
                    "dead/reaped, auto-warming for chat=%s",
                    self.session_id, self.chat_id
                )
                # The warm-up asks about the row's session and retires it. An
                # id of this socket's own that the chat left goes here.
                stale, self.session_id = self.session_id, None
                row = await run_db(task_store.get_chat, self.chat_id) or {}
                if stale != row.get("session_id"):
                    release_unheld(stale)
                await self._handle_warmup({
                    "agent": self.agent_name,
                    "chat_id": self.chat_id,
                    "permission_mode": ASK_MODE,
                }, background=False)
                # A chat that runs in a terminal has one now, which takes it.
                live = await self._deliver_chat_to_live_interactive(msg)
                if live:
                    return HEAL_REFUSED if live == LIVE_TERMINAL_REFUSED else HEAL_ANSWERED
            else:
                # Read before the check below, which has no await to its close.
                # The mark comes with a key's turn's start, so a turn it marks
                # after this read still runs at the check.
                from core.session import key_rows
                row = (await run_db(task_store.get_chat, self.chat_id) if key_rows.marked(self.session_id)
                       else None)
                if self._a_key_left_the_session():
                    # A key's turn ran on this session and the work it started
                    # has ended: the person's own turn gets a session of its
                    # own, with their device grant and their own browser. A
                    # person who may not start the chat again closes nothing.
                    if said := self._not_theirs_to_start(row):
                        await self._refuse_input(said, str(msg.get("queue_id") or ""))
                        return HEAL_REFUSED
                    await self._recycle_session("a key's turn left this session idle")
        return await self._judge_the_healed_session(str(msg.get("queue_id") or ""))

    async def _judge_the_healed_session(self, queue_id: str = "") -> str:
        """The check of a shared chat, once, on the session the heal ends on,
        whichever branch brought it: a warm-up may hand back one that runs.

        The live session holds the subscription and the identity (JWT,
        ``OTO_*`` env, role) of whoever warmed it. When the conversation
        changes hands between turns it is recycled, so this turn spends its
        sender's account and acts as them. Both are compared, and what cannot
        be proven recycles: a skipped one would act as the previous sender. A
        message that lands while a turn streams keeps that turn's session.

        Never a terminal: a PTY holds live TUI state, and this is reachable
        without the other person typing anything (an artifact's backchannel,
        an app action). One of theirs refuses, and is taken over deliberately."""
        if not (self.session_id and self.agent_name and self.chat_id):
            return HEAL_READY
        shared_row = await self._shared_chat_row(self.chat_id)
        if shared_row is None:
            return HEAL_READY
        # Asked at the send's start too: a session that came back since may run
        # another person's work.
        said = await dashboard_turn_lock.work_line(self, self.chat_id, told=True)
        if said:
            await self._refuse_input(said, queue_id)
            return HEAL_WORKING
        # The facts first: a store read takes a hop, and a pump started during
        # it (another socket's send, a queue drain, a delegate nudge) must not
        # meet a stale "no turn runs" and be closed. Everything the recycle
        # decides on is read after this line.
        facts = await self._viewed_serving_facts()
        if not self.session_id or facts is None:
            return HEAL_READY
        refuses = interactive_session.terminal_refuses(self.chat_id, self.session_id, self.user_sub)
        if refuses is not None:
            await self._send_pty_read_only(refuses)
            return HEAL_REFUSED
        pump = _active_pumps.get(self.chat_id)
        turn_in_flight = bool(pump and not pump.is_done)
        if not turn_in_flight and not self._session_serves_sender(self.session_id, facts, shared_row):
            # A person who may not start the chat again closes nothing.
            if said := self._not_theirs_to_start(shared_row):
                await self._refuse_input(said, queue_id)
                return HEAL_REFUSED
            await self._recycle_session(
                "shared-only chat changed sender, binding the new "
                "sender's subscription and identity")
        return HEAL_READY

    async def _send_reconnecting_line(self, cid: str) -> None:
        await self._send({"type": wire.SYSTEM, "subtype": wire.SUBTYPE_MACHINE_RECONNECTING,
                          "message": await self._reconnecting_text(cid), "chat_id": cid})

    async def _reconnecting_text(self, cid: str) -> str:
        """The reconnecting line, or the update sentence for a chat whose
        machine its version keeps out: such a machine never comes back."""
        from services.remote import machine_away
        row = await run_db(task_store.get_chat, cid) if cid else None
        return await run_db(machine_away.sentence_for_chat, row, RECONNECTING_NOT_SENT)

    async def _send_deferred_line(self, cid: str, deferred: TurnDeferred | None) -> None:
        """The not-sent line of a turn put off by ``deferred`` (the
        reconnecting one when the caller has no exception in hand)."""
        if deferred is None:
            await self._send_reconnecting_line(cid)
            return
        text = deferred.not_sent_text if deferred.unanswered else await self._reconnecting_text(cid)
        await self._send({"type": wire.SYSTEM, "subtype": deferred.subtype, "message": text, "chat_id": cid})

    async def _queue_until_reconnect(self, msg: dict, q) -> None:
        """A send whose chat's machine is still reconnecting waits in the
        chat's queue, its chip saying why, and goes out at the reconnect (the
        reconnect pass arms the queue). The ``queued`` frame reaches this
        socket before ``done``: the client turns its optimistic bubble into
        the chip only while its send is pending. A turn whose row is already
        written (a server kick, an interaction) cannot wait there: it gets
        the not-sent line instead."""
        cid = self.chat_id or ""
        if q is None:
            await self._send_reconnecting_line(cid)
        else:
            item = await self._prepare_turn_input(msg.get("text", ""), msg.get("images", []),
                                                  msg.get("files", []))
            if item is not None:
                queue_id = str(msg.get("queue_id") or "")
                if queue_id in q.accepted:
                    q.accepted.remove(queue_id)   # taken at the claim, never by a turn
                await self._queue_for_next_turn(cid, item, queue_id or None,
                                                waiting=input_queue.WAITING_RECONNECT)
                await self._drain_live_queue()
        await self._send({"type": wire.DONE, "chat_id": cid})

    async def _serving_facts(self, sid: str) -> spender.ServingFacts:
        """What ``spender.session_serves`` compares for this connection's
        person and ``sid``, read by its one reader (``spender.serving_facts``)."""
        return await run_db(spender.serving_facts, sid, self.user_sub or "")

    async def _viewed_serving_facts(self) -> spender.ServingFacts | None:
        """The facts of the session this connection holds once the read is
        done: a warmup may re-home the connection during the read's hop, and
        the old session's facts say nothing of the new one."""
        while True:
            sid = self.session_id
            facts = await self._serving_facts(sid) if sid else None
            if sid == self.session_id:
                return facts

    async def _shared_chat_row(self, chat_id: str) -> dict | None:
        """The chat's row when a session of it may act for someone else
        (``visibility.hands_over``: another sender, or a wake with nobody
        behind it after the agent left the mode), else None: the send checks
        whom it serves."""
        chat = (await run_db(task_store.get_chat, chat_id) if chat_id else None) or {"id": chat_id}
        judged = {**chat, "agent": chat.get("agent") or self.agent_name}
        return chat if await run_db(_vis.hands_over, judged) else None

    async def _judged_chat_row(self, chat_id: str) -> dict | None:
        """The chat's row when its running session takes only what its own
        person sends (``visibility.judged``), else None."""
        chat = (await run_db(task_store.get_chat, chat_id) if chat_id else None) or {"id": chat_id}
        judged = {**chat, "agent": chat.get("agent") or self.agent_name}
        return chat if await run_db(_vis.judged, judged) else None

    async def _serves_me(self, pump) -> bool:
        """Whether the turn running on ``pump`` acts for this connection's
        person: always on a chat that is not judged; on one that is, both the
        pump's session and the one this connection holds serve them."""
        chat = await self._judged_chat_row(getattr(pump, "chat_id", "") or "")
        if chat is None:
            return True
        sids = {getattr(pump, "session_id", "") or "", self.session_id or ""} - {""}
        hand = chat_steer.Hand(sub=self.user_sub or "")
        for sid in sids:
            if not await chat_steer.serves(sid, chat, hand):
                return False
        # With no session to ask, nothing proves the turn is theirs.
        return bool(sids)

    async def _acts_for_another(self, sid: str) -> bool:
        """Whether the live session ``sid`` of this connection's chat acts for
        someone other than this connection's person, an admin included: their
        card answers, mode and model picks and compactions do not reach it.
        False on a chat that is not judged (``visibility.judged``)."""
        if not sid:
            return False
        from core.session import session_state
        if session_state.get_session_security(sid) is None:
            # Closed, or not yet started: no turn runs on it, so it holds no
            # card and no conversation to compact. A session that starts takes
            # its mode from the chat's row, which anyone on the chat may set.
            return False
        chat = await self._judged_chat_row(self.chat_id or "")
        if chat is None:
            return False
        return not self._session_serves_sender(sid, await self._serving_facts(sid), chat)

    @staticmethod
    def _served_name(sid: str) -> str:
        """How a sentence names the person a live session acts for, "" for a
        session that acts for nobody or one whose identity is unknown."""
        from core.session import session_state
        warmed = session_state.get_session_security(sid)
        if warmed is None:
            return ""
        return warmed.display_name or warmed.username or ""

    def _session_serves_sender(self, sid: str, facts: spender.ServingFacts, chat: dict) -> bool:
        """Whether a warm session of ``chat`` acts for this connection's
        person (``spender.session_serves`` on ``facts``). Fails closed: a
        needless recycle costs one respawn, a skipped one acts as another."""
        return spender.session_serves(sid, chat, self.user_sub or "", facts)

    async def _sender_refusal(self, cid: str, chat: dict | None = None) -> str:
        """Why this person may not start a turn on ``cid`` now, by the gates
        an idle send meets before its turn: the chat's agent paused on a
        hosted install's plan, their platform-auth budget and their own
        pool's cap on the chat's engine, and the platform's own refusal of new
        work (a full disk). "" when they may (a gate that fails to answer
        never holds a turn, as at send time).

        The one place that decides what a returned message's card may say
        (``input_queue.ChatCause``, for a viewer's drain and the queue's
        delivery alike): the pause's, the disk's and the work line name the
        agent, the server and the chat. A cause of the sender's own account
        is on the card only in a chat the sender owns; in a chat others open
        the card names no cause, and the sender reads it at their next send
        (``limit_reached``)."""
        if refused := work_gate.refusal(((chat or {}).get("agent")) or self.agent_name or ""):
            return input_queue.ChatCause(refused)
        row = chat or await run_db(task_store.get_chat, cid) or {}
        own = (row.get("user_sub") or "") == (self.user_sub or "")
        try:
            from services.billing import usage_service
            limit = await asyncio.to_thread(usage_service.check_user_limit,
                                            self.user_sub, self.user_role)
            if not limit["allowed"]:
                return _own_cause(USAGE_LIMIT_REACHED, own)
        except Exception:  # noqa: BLE001  # a failed usage-limit check never blocks the message
            pass
        try:
            from core.session.session_manager import resolve_execution_path
            from services.billing import pool_caps
            from services.engines import subscription_pool
            layer_path = await run_db(resolve_execution_path, row.get("agent") or self.agent_name,
                                      row.get("execution_path", ""))
            cap = await run_db(pool_caps.evaluate, "user", self.user_sub, layer_path)
            if not cap.allowed and not (cap.on_reached == "continue" and await run_db(
                    subscription_pool.cap_continue_available, layer_path, self.user_sub)):
                return _own_cause(SUBSCRIPTION_CAP_REACHED, own)
        except Exception:  # noqa: BLE001  # a failed subscription-cap check lets the turn proceed
            logger.debug("pool cap gate failed for a queued turn", exc_info=True)
        # Nor over another person's work, which only a person who may stop it ends.
        return input_queue.ChatCause(await dashboard_turn_lock.work_line(self, cid, told=True))

    async def _prepared_prompt(self, cid: str, cli_text: str, *, new_text: str,
                               layer, session_id: str, framed: bool = False) -> tuple[str, dict | None]:
        """The engine prompt of a queued batch whose rows are not written
        yet, prepared as ``_handle_chat``'s send job prepares an idle send's:
        the cancelled turn's context after a hard abort or a lost process
        (none when the batch repeats it), and on a Shared-only chat the note
        that names the sender when the last message was someone else's. One
        lane job. Also returns the abort flags it consumed (None when there
        were none): a turn that then fails to start puts them back
        (``_restore_abort_flags``). ``layer`` and ``session_id`` name the
        session that takes the turn: an engine that takes photos inline gets
        the cut message's photos counted, not named by path. ``framed``: the
        turn carries app presses or page events too, their rows written."""
        sender = self.user_sub
        inline_photos = bool(layer and session_id and layer.capabilities_for(
            session_id).behaviour.attach_images_inline)

        def _job() -> dict:
            out: dict[str, Any] = {"prev_author": "", "cancelled": "", "consumed": None}
            rec = task_store.get_chat(cid)
            if not rec:
                return out
            if _vis.is_shared_only(rec.get("agent") or ""):
                out["prev_author"] = task_store.get_last_user_message_author(cid)
            if rec.get("last_turn_aborted") and not rec.get("pending_history_seed"):
                graceful = bool(rec.get("last_abort_graceful"))
                task_store.update_chat(cid, last_turn_aborted=False, last_abort_graceful=False)
                out["consumed"] = {"last_turn_aborted": True, "last_abort_graceful": graceful}
                if not graceful:
                    out["cancelled"] = cancelled_context(cid, new_text=new_text, framed=framed,
                                                         inline_photos=inline_photos)
            return out

        prep = await chat_writer.submit(cid, _job, label="queued_prompt")
        if prep["cancelled"]:
            cli_text = prep["cancelled"] + "\n\n" + cli_text
        if prep["prev_author"] and prep["prev_author"] != sender:
            name = self.user.get("name") or self.user.get("username") or "another teammate"
            cli_text = (f"[Shared chat: this message is from {name}; earlier user "
                        f"messages may be from other teammates.]\n\n" + cli_text)
        return cli_text, prep["consumed"]

    @staticmethod
    def _restore_abort_flags(cid: str, consumed: dict | None) -> None:
        """The abort flags ``_prepared_prompt`` consumed, back on the chat
        for the turn that will carry the batch (this one did not start)."""
        if consumed:
            chat_writer.submit(cid, functools.partial(task_store.update_chat, cid, **consumed),
                               label="abort_flags_restore")

    @staticmethod
    async def _push_batch_attachments(agent: str, batch: TurnInput, session_id: str) -> None:
        """The batch's photos and files, pushed before its turn to the
        chat's own machine when it lacks them: one uploaded while that
        machine was away never reached it, and the reconnect takes the
        session back without the reconcile a session start runs. A session
        the remote layer does not hold now (local, or remote but untracked)
        pushes nothing: its next start reconciles the files. The fan-out's
        isolation check still decides whether the machine may hold each."""
        rels = [m.get("path") or "" for m in batch.image_meta] + [
            f.get("path") or "" for f in batch.files]
        if not any(rels):
            return
        from core.remote import remote_file_flow
        machine = remote_file_flow.remote_machine_id(session_id)
        if not machine:
            return
        from services.remote import workspace_fanout
        agent_dir = config.get_agent_dir(agent)
        for rel in filter(None, rels):
            try:
                size = (agent_dir / rel).stat().st_size
                held = await remote_file_flow.stat_probe(session_id, rel)
                if held and held.get("exists") and held.get("size") == size:
                    continue  # an upload path is written once
                await workspace_fanout.fan_out_write(
                    agent, rel, agent_dir / rel, include_idle=True,
                    transfer_kind="upload", only_machine_id=machine)
            except Exception:  # noqa: BLE001  # one attachment's re-push: the turn runs without it
                logger.warning("queued turn: attachment %s not pushed again", rel, exc_info=True)

    async def _deliver_queued(self, chat_id: str, taken: list) -> tuple[str, str]:
        """Messages this person queued in ``chat_id``, out as the chat's
        next turn with no socket driving it (``core/events/input_queue.
        deliver``, the chat's claim held by the caller): this connection
        object stands for the person, live or closed, so the turn takes the
        sender's own gates. Its sign-in re-read from the cookie it came with
        (a sign out everywhere, an expiry or a held gate refuses), the chat's open and drive rules, the budget and the pool
        cap, then the turn headless (``_start_new_stream`` with the
        producer that drains the chat queue), on a session that serves this
        person (a Shared-only session warmed by someone else is closed and
        re-warmed as them). A live terminal takes the batch only when it is
        the person's own (typed in); a teammate's makes it wait. Returns
        ``(DELIVERY_SENT, "")``, ``(DELIVERY_GATED, why)`` (the items go back
        with the card, which carries ``why`` only where ``_sender_refusal``
        marks it the chat's to read) or ``(DELIVERY_DEFERRED, why)`` (they
        wait for the next pump end or touch), from ``input_queue``."""
        if self._closed_by_revalidation:
            return input_queue.DELIVERY_GATED, "the sender's session was closed"
        if not await asyncio.to_thread(self._revalidate_session):
            return input_queue.DELIVERY_GATED, "the sender's sign-in ended"
        self._note_connection_agents()
        if self._held_gate:
            return input_queue.DELIVERY_GATED, "the sender must change their password or enrol two-factor first"
        chat = await run_db(task_store.get_chat, chat_id)
        if not chat:
            return input_queue.DELIVERY_GATED, "the chat is gone"
        from core.session.visibility import can_access_chat
        if not await run_db(can_access_chat, self._viewer_context(), chat):
            return input_queue.DELIVERY_GATED, "the sender may no longer open the chat"
        refusal = await self._deny_task_continue(chat_id, chat, quiet=True)
        if refusal:
            return input_queue.DELIVERY_GATED, refusal
        refusal = await self._sender_refusal(chat_id, chat)
        if refusal:
            return input_queue.DELIVERY_GATED, refusal
        live_term = interactive_session.find_live_for_chat(chat_id)
        if live_term is not None:
            if not live_term.may_drive(self.user_sub):
                # It waits for the teammate's terminal to close (the close arms
                # the queue); its chip says so.
                for qi in taken:
                    qi.waiting = input_queue.WAITING_TERMINAL
                return input_queue.DELIVERY_DEFERRED, "a teammate's live terminal drives the chat"
            if live_term.waits_for_machine:
                # Its computer is away or has just come back: the terminal's
                # return look arms the queue once its lines were read.
                for qi in taken:
                    qi.waiting = input_queue.WAITING_RECONNECT
                return input_queue.DELIVERY_DEFERRED, "the terminal's computer is away"
            # The person's own terminal (the one their interactive warmup
            # opened): the batch is typed into it, as their send to it is,
            # and its one row stands for the queued ones. Its photos and
            # files go to the terminal's computer first: one sent while that
            # computer was away never reached it.
            batch = TurnInput.combine([qi.item for qi in taken])
            await self._push_batch_attachments(chat.get("agent") or "", batch, live_term.session_id)
            await self._type_into_terminal(live_term, chat_id, batch.text, batch.cli_text,
                                           batch.event_meta, dropped=batch.photos_dropped)
            q = await input_queue.loaded(chat_id)
            await q.drop_job(taken)
            input_queue.fan_out(chat_id, {"type": wire.QUEUE_SENT,
                                          "queue_ids": [qi.queue_id for qi in taken],
                                          "message_ids": [], "text": batch.text,
                                          **batch.frame_fields()},
                                authors=(self.user_sub,))
            input_queue.tell_photos(chat_id, taken, joined=True)
            return input_queue.DELIVERY_SENT, ""
        if live_term is None and await run_db(_terminal_chat_away, chat):
            # A terminal chat whose computer is away (after a restart the
            # platform holds no terminal until the computer reports): the
            # message waits for the terminal, never a session elsewhere.
            for qi in taken:
                qi.waiting = input_queue.WAITING_RECONNECT
            return input_queue.DELIVERY_DEFERRED, "the terminal's computer is away"
        layer = await self._resolve_layer_for_chat_async(chat_id)
        sid = chat.get("session_id") or ""
        if layer is None or not sid:
            return input_queue.DELIVERY_DEFERRED, "the chat has no session to resume"
        shared_only = await run_db(_vis.hands_over, chat)
        waited = False
        runs = shared_only and await layer.is_session_alive(sid)
        if shared_only and not runs:
            # The sender check reads the live session: a machine in its
            # reconnect grace is waited for here, once, ahead of it.
            runs = await wait_reconnect(sid)
            waited = True
        # The facts first, then the session again, the turn's check and the
        # close with no await between them: a pump started during a hop here
        # runs on this session, and its machine may have dropped in it.
        facts = await self._serving_facts(sid) if shared_only else None
        held = live_session(sid) if facts is not None else None
        if (held is not None and facts is not None and (runs or not held.linked)
                and not self._session_serves_sender(sid, facts, chat)):
            running = _active_pumps.get(chat_id)
            if running is not None and not running.is_done:
                return input_queue.DELIVERY_DEFERRED, "a turn started on the chat"
            if not held.linked:
                # Its machine is away: what it runs is kept, and the message
                # never rides it when the machine is back.
                for qi in taken:
                    qi.waiting = input_queue.WAITING_RECONNECT
                return input_queue.DELIVERY_DEFERRED, "the machine of another sender's session is away"
            # A person who may not start the chat again closes nothing.
            if said := self._not_theirs_to_start(chat):
                return input_queue.DELIVERY_GATED, said
            logger.info("queued turn: the session of chat=%s serves another "
                        "sender, closed so the turn re-warms as its author", chat_id[:8])
            await chat_rebuild.close_chat_session(
                {"id": chat_id, "session_id": sid}, reason="queued turn", require_idle=False, lock=False,
                headless_only=True, drop_away=True)
        batch = TurnInput.combine([qi.item for qi in taken])
        await self._push_batch_attachments(chat.get("agent") or "", batch, sid)
        prompt, consumed = await self._prepared_prompt(chat_id, batch.cli_text,
                                                       new_text=batch.text, layer=layer,
                                                       session_id=sid)
        rows_first = asyncio.get_running_loop().create_future()
        try:
            pump = await self._start_new_stream(
                prompt, target_session_id=sid, target_chat_id=chat_id, target_layer=layer,
                images=batch.images or None, files=batch.files or None, headless=True, rows_first=rows_first,
                reconnect_waited=waited, typed=True,
            )
        except TurnDeferred as deferred:
            self._restore_abort_flags(chat_id, consumed)
            for qi in taken:
                qi.waiting = deferred.waiting
            return input_queue.DELIVERY_DEFERRED, deferred.why
        if pump is None:
            self._restore_abort_flags(chat_id, consumed)
            return input_queue.DELIVERY_DEFERRED, "the turn could not start"
        logger.info("WS dashboard: %s queued message(s) out as the next turn, "
                    "chat=%s, headless as %s",
                    len(taken), chat_id[:8], (self.user_sub or '-')[:8])
        self._announce_sent(chat_id, taken, rows_first, pump)
        return input_queue.DELIVERY_SENT, ""

    async def _handle_chat(self, msg: dict):

        from ws.dashboard import _role_and_layer
        text = msg.get("text", "")
        images = msg.get("images", [])  # [{data: "data:image/...;base64,...", name: "photo.jpg"}, ...]
        files = msg.get("files", [])    # [{path: "users/{username}/workspace/...", name: "report.pdf"}, ...]
        msg_chat_id = msg.get("chat_id", "")
        # Server-kicked first turn: the prompt was already persisted
        # + titled in _do_warmup at send-time, so skip the re-persist here and
        # just run the turn. Set by _handle_warmup when warmup carried the prompt.
        server_kick = bool(msg.get("_server_kick"))
        # Artifact-backchannel turn: text is the framed interaction and the
        # distinct artifact_interaction row was already persisted by
        # _handle_artifact_interaction — never a "user" row, never a title.
        artifact_framed = bool(msg.get("_artifact_framed"))

        if not text and not images and not files:
            await self._send_error("Empty message")
            return
        if input_queue.deleting(msg_chat_id or self.chat_id or ""):
            await self._send_error("This chat was deleted.")
            await self._send({"type": wire.DONE, "chat_id": msg_chat_id or self.chat_id or ""})
            return

        # Route the end-of-turn alert to the device that sent this prompt (the
        # server-kicked first turn already recorded it at _persist_first_prompt).
        if not server_kick:
            notification_manager.set_chat_turn_origin(
                self.user_sub, msg_chat_id or self.chat_id or "", self.notify_connection_id,
            )

        # A bound socket runs the turn on its bound chat, so a frame naming
        # another chat is refused: the gates below judge the chat that runs,
        # and a message meant for one chat never lands in another.
        if self.chat_id and self.agent_name and msg_chat_id and msg_chat_id != self.chat_id:
            await self._send_error("This message is for a chat this connection "
                                   "is not on. Reopen the chat and send it again.")
            await self._send({"type": wire.DONE, "chat_id": msg_chat_id})
            return

        # Task continue-gate (security boundary): a turn must never be driven
        # on a task this user can't continue — agent-scoped → editor+,
        # user-scoped → creator/admin. Checks the chat being driven (the
        # message's chat_id, or the WS's current chat_id on the normal path).
        if refusal := await self._deny_task_continue(msg_chat_id or self.chat_id, quiet=True):
            judged = msg_chat_id or self.chat_id or ""
            if queue_id := str(msg.get("queue_id") or ""):
                # Named, the refusal is a card on the chat and the text goes
                # back to the composer: a bare error shows only inside an open
                # reply, and a `done` would repaint the chat from its rows.
                await self._refuse_input(refusal, queue_id, ends_on=judged)
            else:
                await self._send_error(refusal)
                await self._send({"type": wire.DONE, "chat_id": judged})
            return
        # Nobody else sends while another person's turn runs on a shared chat
        # (a first turn's kick and a press hold the chat for their own person).
        judged_cid = msg_chat_id or self.chat_id
        if await (dashboard_turn_lock.send_refusal(self, judged_cid) if artifact_framed else
                  dashboard_turn_lock.refuse_send(self, judged_cid, str(msg.get("queue_id") or ""))):
            return

        # Self-heal: if WS state is missing (post-reconnect race where `chat`
        # arrives before `resume_chat`, or `resume_chat` was never sent — common
        # on Android after a screen off/on cycle if the visibility handler missed
        # the dead-WS health check), restore agent_name/chat_id/layer from the
        # DB using the chat_id the client sent. Without this, the auto-warmup
        # below is skipped and the user sees "No session — send warmup first".
        if msg_chat_id and (not self.chat_id or not self.agent_name):
            chat = await run_db(task_store.get_chat, msg_chat_id)
            if chat:
                # The rule resume_chat binds by (the chat's owner decides,
                # never the agent's current mode). Imported here: the agents
                # API package imports this module's assembly.
                from core.session.visibility import can_access_chat
                allowed = await run_db(can_access_chat, self._viewer_context(), chat)
                if allowed:
                    # In-flight warmup re-attach: if a warmup is still running
                    # for this chat (fresh-satellite MCP install in progress),
                    # attach our WS as a listener + replay history so the UI
                    # catches up. The eventual warmup_ready reaches us via the
                    # registry, and this message waits in the chat's queue
                    # behind the warmup's first turn.
                    inflight = warmup_registry.get(msg_chat_id)
                    if inflight is not None:
                        await warmup_registry.attach_listener(msg_chat_id, self._send)
                        self._attached_warmups.add(msg_chat_id)
                        for past_ev in list(inflight.event_history):
                            await self._send(past_ev)
                        # Install progress arrives via the per-user broadcaster
                        # (+ connect-time replay), not a per-chat attach.
                        logger.info(
                            "WS dashboard _handle_chat: attached to in-flight "
                            "warmup chat=%s, replayed "
                            "%s events",
                            msg_chat_id, len(inflight.event_history)
                        )
                        # The message itself waits in the chat's queue (below).

                    dashboard_bind.bind(self, msg_chat_id, chat["agent"], keep_session=msg_chat_id == self.chat_id)
                    # Pinned target for resume affinity — the recovered layer
                    # drives liveness/resume checks for this chat's session
                    # (see _do_warmup). Role + layer in ONE executor job.
                    _, self.layer = await run_db(
                        _role_and_layer, self.user_sub, self.agent_name, chat,
                        fallback_user=self.user,
                    )
                    # If a pump is already running for this chat (orphaned task,
                    # meeting, or a turn from a now-dead WS), attach to it
                    # explicitly: re-acquire the concurrency slot, set session_id,
                    # send warmup_ready. The pump's existing live_state replay on
                    # next event keeps the UI in sync. Falls through to normal
                    # auto-warmup if no pump is active.
                    pump = _active_pumps.get(cast("str", self.chat_id))
                    if pump and not pump.is_done:
                        if not await dashboard_bind.adopt_live_session(
                                self, chat, pump.session_id, pump=pump):
                            return
                        logger.info(
                            "WS dashboard _handle_chat: recovered state from msg.chat_id, "
                            "attached to active pump session=%s, chat=%s, "
                            "agent=%s",
                            self.session_id, self.chat_id, self.agent_name
                        )
                    else:
                        logger.info(
                            "WS dashboard _handle_chat: recovered state from msg.chat_id "
                            "(no warmup/resume seen on this WS), chat=%s, agent=%s",
                            self.chat_id, self.agent_name
                        )

        # New work does not start while the platform refuses it (a pause, a
        # full disk), a message that would wait behind a first turn included.
        # The server's own kick is the message its warmup admitted a moment
        # before: work under way for the disk, as its headless twin is, and
        # new work for a pause, whose sentence the card under its row keeps.
        if refused := work_gate.refusal(self.agent_name or "", wake=server_kick):
            judged = msg_chat_id or self.chat_id or ""
            if server_kick:
                written = shelve_undelivered(judged, [TurnInput(text, image_meta=list(images or []),
                                                                files=list(files or []))], why=refused)
                if written is not None:
                    await written
                await self._send({"type": wire.DONE, "chat_id": judged})
            elif queue_id := str(msg.get("queue_id") or ""):
                await self._refuse_input(refused, queue_id, ends_on=judged)
            else:
                await self._send_error(refused)
                await self._send({"type": wire.DONE, "chat_id": judged})
            return

        # A chat still getting ready (its warmup, or its first turn enqueued
        # and not started): the message waits in the chat's queue behind that
        # first turn, whose producer drains it next. A send the page marked
        # ``queue_only`` came from its own "Getting ready" (the first turn's
        # ``done`` ends that); any other page (a second tab) sent it as a turn
        # of its own, so ``done`` frees its composer and the chip shows it.
        if (not server_kick and not artifact_framed and self.chat_id
                and input_queue.getting_ready(self.chat_id)):
            queue_only = bool(msg.get("queue_only"))
            queue_id = str(msg.get("queue_id") or "") if queue_only else ""
            item = await self._prepare_turn_input(text, images, files, queue_id=queue_id)
            if item is not None:
                await self._queue_for_next_turn(self.chat_id, item, msg.get("queue_id"),
                                                name_refusal=queue_only)
            if not queue_only:
                await self._send({"type": wire.DONE, "chat_id": self.chat_id})
            return

        # The chat's turn starters take turns: with a pump driving the chat,
        # or another starter bringing one up (a queued message's delivery, a
        # teammate's send), a person's message waits in the chat's queue and
        # this socket attaches to the turn that runs. A re-send of a message
        # a turn already took is answered once.
        q = None
        if not server_kick and not artifact_framed and self.chat_id:
            q = await input_queue.loaded(self.chat_id)
            queue_id = str(msg.get("queue_id") or "")
            if queue_id and queue_id in q.accepted:
                await self._send({"type": wire.DONE, "chat_id": self.chat_id})
                return
        claim = None
        if q is not None:
            # While the platform holds new work (``core.drain``) no turn
            # starts: the message waits in the queue, its chip says why.
            claim = None if drain.holding() else q.try_claim(self.user_sub or "")
            if claim is None:
                item = await self._prepare_turn_input(text, images, files)
                if item is None:
                    await self._send({"type": wire.DONE, "chat_id": self.chat_id})
                    return
                # A queue is loaded only for a socket on a chat (above).
                await self._queue_for_next_turn(
                    cast("str", self.chat_id), item, queue_id,
                    waiting=input_queue.WAITING_RECONNECT if reconnecting(self.session_id or "") else "")
                if await self._enter_pump_loop() is None:
                    # No turn ran on this socket (the other starter deferred,
                    # or the chat is a call's): the message waits in the
                    # chat's queue under its chip and the composer is free.
                    # The chip goes first: at ``done`` the page forgets which
                    # bubble it drew for this send, and the chip takes it.
                    await self._drain_live_queue()
                    await self._send({"type": wire.DONE, "chat_id": self.chat_id})
                return
            if queue_id:
                q.accepted.append(queue_id)
        try:
            await self._handle_claimed_chat(msg, q, claim)
        finally:
            if q is not None:
                q.release(claim)

    async def _handle_claimed_chat(self, msg: dict, q, claim: object | None) -> None:
        """The body of an idle send once the chat is this socket's to start
        (``q``: the chat's queue, its claim held; None for a server kick or
        an artifact-framed turn). The claim is released as soon as the pump
        is registered, before the socket streams the turn."""
        text = msg.get("text", "")
        images = msg.get("images", [])
        files = msg.get("files", [])
        server_kick = bool(msg.get("_server_kick"))
        artifact_framed = bool(msg.get("_artifact_framed"))

        # ── Usage limit check ──
        # A dashboard chat always runs on the SENDER's subscription — Shared-only
        # agents included (only the mount + chat history are agent-scope there;
        # credentials follow the interacting user) — so gate on the sender's
        # platform-auth budget. The AGENT budget gates the platform-paid sources
        # (tasks / triggers / meetings / phone) at their own launch sites.
        try:
            from services.billing import usage_service
            limit_status = await asyncio.to_thread(
                usage_service.check_user_limit, self.user_sub, self.user_role
            )
            if not limit_status["allowed"]:
                await self._send({"type": wire.LIMIT_REACHED, **limit_status["periods"]})
                return
            if limit_status["warning"]:
                await self._send({"type": wire.LIMIT_WARNING, **limit_status["periods"]})
        except Exception:  # noqa: BLE001  # a failed usage-limit check never blocks the message
            pass  # Don't block messages if limit check fails

        # ── Subscription pool cap (the sender's own accounts on this chat's
        # engine): same shape as the dollar gate above. A hit under
        # ``continue`` lets the turn through on a key and recycles a warm
        # session off its OAuth account further down.
        cap_verdict = "ok"
        try:
            cap_verdict = await self._pool_cap_gate()
        except Exception:  # noqa: BLE001  # a failed subscription-cap check lets the turn proceed
            logger.debug("pool cap gate failed, turn proceeds", exc_info=True)
        if cap_verdict == "blocked":
            return

        heal = await self._heal_viewed_session(msg)
        if heal == HEAL_RECONNECTING:
            await self._queue_until_reconnect(msg, q)
            return
        if heal != HEAL_READY:
            return

        if cap_verdict == "continue" and self.session_id:
            await self._recycle_if_on_own_oauth()

        if not self.session_id:
            await self._send_error("The chat's session has not started yet. Open the chat again.")
            return

        # The turn's input — the same derivation a busy send takes in the
        # dispatcher's steer/queue branch (`_prepare_turn_input`).
        turn_input = await self._prepare_turn_input(text, images, files)
        if turn_input is not None and not (
                turn_input.text or turn_input.image_meta or turn_input.files):
            # No text, and none of its photos and files reached the agent:
            # nothing is sent and no row is written (a first message wrote
            # none either).
            await self._refuse_input(wire.NOTHING_REACHED_THE_AGENT)
            turn_input = None
        if turn_input is None:
            # The refusal went out as an error frame; the client armed its
            # streaming state on the send, so end the turn it never got.
            await self._send({"type": wire.DONE, "chat_id": self.chat_id or ""})
            return
        is_agent_scoped = _vis.is_shared_only(self.agent_name)
        # Photos of this message that did not reach the agent: the notice row
        # follows the person's row (a kick's too, which the warm-up wrote,
        # with its own drops told there); the page hears about both.
        dropped = turn_input.photos_dropped
        told = dropped + (int(msg.get("_photos_dropped") or 0) if server_kick else 0)
        inline_photos = bool(self.session_id and self.layer and self.layer.capabilities_for(
            self.session_id).behaviour.attach_images_inline)
        # The messages this person queued in the chat go first, as one turn
        # with this one (their rows land ahead of its row).
        taken = q.take(self.user_sub or "") if q is not None else []
        engine_input = TurnInput.combine([qi.item for qi in taken] + [turn_input]) \
            if taken else turn_input
        cli_text, attached_images = engine_input.cli_text, engine_input.images

        # Save original user text to DB (without image/file paths injection)
        event_meta = turn_input.event_meta
        event_data = json.dumps(event_meta) if event_meta else ""

        # ONE chat-lane job for the send-time row work, ordered against the
        # pump's rows and against any other sender of the same chat:
        #   * Shared-only: the previous author, read BEFORE this message
        #     persists (afterwards the sender IS the last author) — drives
        #     the speaker-transition note injected below.
        #   * The user row.
        #   * The stable deterministic title at first-message time — ONE
        #     conditional write, so a rename that already landed wins. No
        #     LLM, no post-turn rename churn.
        #   * The cancelled-turn context: a hard abort (killpg / stream
        #     cancel) loses the partial turn engine-side, so it is read back
        #     from our DB and prepended; a GRACEFUL abort kept it in the
        #     engine's own history — injecting would duplicate it. Skipped
        #     while a history seed is pending (the digest injected at
        #     _start_new_stream already contains the aborted turn).
        # A ready session has its chat (the warmup minted both).
        _cid = cast("str", self.chat_id)
        _sender = self.user_sub
        _persist_row = not server_kick and not artifact_framed
        _read_prev_author = is_agent_scoped and bool(_cid) and not server_kick
        _title = self._deterministic_title(text) if (_cid and not artifact_framed) else ""

        _focus_conn = getattr(self, "notify_connection_id", "") or None
        _focus_user = self.user_sub
        # A server kick is the warmup's own first prompt: the line was
        # captured at send time (the overlay closes on send and the kick runs
        # seconds later), so the kick carries it instead of a live read.
        _focus_captured = msg.get("_focus_line") if server_kick else None

        _taken_rows = input_queue.accepted_rows(taken)
        if taken:
            q.accepted.extend(qi.queue_id for qi in taken)

        def _send_job() -> dict:
            out = {"prev_author": "", "title_set": False, "rec": None, "cancelled": "",
                   "focus": "", "taken_ids": [], "consumed": None}
            # The app on THIS sender's screen, if any.
            # Best effort: a focus failure must never hold a send.
            if _focus_captured is not None:
                out["focus"] = str(_focus_captured or "")
            elif _focus_conn:
                try:
                    from services.apps.focus_context import focus_line
                    out["focus"] = focus_line(_focus_user, connection_id=_focus_conn,
                                              agent=self.agent_name or None)
                except Exception:  # noqa: BLE001  # the focus line is optional, a failure must never hold the send
                    logger.debug("focus line unavailable for chat %s", _cid, exc_info=True)
            if _read_prev_author:
                out["prev_author"] = task_store.get_last_user_message_author(_cid)
            if _taken_rows:
                out["taken_ids"] = task_store.accept_chat_inputs(_cid, _taken_rows)
            if _persist_row:
                task_store.add_chat_message(_cid, "user", text, event_data=event_data,
                                            author_sub=_sender)
            if dropped:
                task_store.add_chat_message(
                    _cid, "event", "", event_type=wire.SYSTEM,
                    event_data=json.dumps(wire.photos_not_attached_block(dropped)))
            if not _cid:
                return out
            rec = task_store.get_chat(_cid)
            out["rec"] = rec
            if rec and _title and task_store.set_chat_title_if_unset(_cid, _title):
                out["title_set"] = True
            if rec and rec.get("last_turn_aborted") and not rec.get("pending_history_seed"):
                graceful_abort = bool(rec.get("last_abort_graceful"))
                task_store.update_chat(_cid, last_turn_aborted=False,
                                       last_abort_graceful=False)
                out["consumed"] = {"last_turn_aborted": True,
                                   "last_abort_graceful": graceful_abort}
                if not graceful_abort:
                    # A press writes no person's row: the newest is the cut message.
                    out["cancelled"] = cancelled_context(
                        _cid, new_rows=(0 if artifact_framed else 1) + len(_taken_rows),
                        framed=artifact_framed, inline_photos=inline_photos)
            return out

        # A turn the engine ran by itself since the last one, unread, is
        # recorded above this message, as it happened.
        if self.layer is not None:
            await self.layer.record_waiting_turns(self.session_id)
        sent = await chat_writer.submit(_cid, _send_job, label="chat_send")
        prev_author = sent["prev_author"]
        chat_rec = sent["rec"]
        if told:
            await self._send({**wire.photos_not_attached_block(told), "chat_id": _cid})
        if taken:
            queued_batch = TurnInput.combine([qi.item for qi in taken])
            input_queue.fan_out(_cid, {"type": wire.QUEUE_SENT,
                                       "queue_ids": [qi.queue_id for qi in taken],
                                       "message_ids": sent["taken_ids"],
                                       "text": queued_batch.text,
                                       **queued_batch.frame_fields()},
                                authors=(self.user_sub,))
            input_queue.tell_photos(_cid, taken)
        if sent["title_set"]:
            # BOTH sends, deliberately: the broadcast reaches every other
            # viewer's sidebar + Active-now widget now, but the SENDING
            # socket's notify queue drains only between turns — the direct
            # send is what titles the sending tab for the whole first
            # turn. The client's title_updated patch is idempotent.
            await self._send({"type": wire.TITLE_UPDATED, "chat_id": self.chat_id, "title": _title})
            try:
                notification_manager.broadcast_chat_title(
                    (chat_rec or {}).get("user_sub") or "", cast("str", self.chat_id), _title,
                    agent=(chat_rec or {}).get("agent") or "",
                )
            except Exception:  # noqa: BLE001  # the title broadcast is best effort, the turn goes on
                logger.debug("first-message title broadcast failed for %s",
                             self.chat_id, exc_info=True)
        if sent["cancelled"]:
            cli_text = sent["cancelled"] + "\n\n" + cli_text
            logger.info("WS dashboard: injected cancelled turn context (%s chars) for chat=%s", len(sent['cancelled']), self.chat_id)
        # Prompt-side only, like the notes around it: the stored row is the
        # raw text.
        if sent.get("focus"):
            cli_text = sent["focus"] + "\n\n" + cli_text

        # Speaker-transition note (Shared-only): the resumed transcript may
        # carry other teammates' turns, and the warmup's identity line names
        # only the current sender — tell the agent who THIS message is from so
        # it doesn't attribute the earlier conversation to them. Prompt-side
        # only: the stored message row stays the raw text (author_sub carries
        # the attribution).
        if prev_author and prev_author != self.user_sub:
            _display = self.user.get("name") or self.user.get("username") or "another teammate"
            cli_text = (
                f"[Shared chat: this message is from {_display}; earlier user "
                f"messages may be from other teammates.]\n\n" + cli_text
            )

        # Create pump and enter streaming loop. The user turn targets the viewed
        # chat (the connection attributes) — the common, behaviour-preserving path.
        try:
            pump = await self._start_new_stream(
                cli_text,
                target_session_id=self.session_id,
                target_chat_id=cast("str", self.chat_id),
                target_layer=self.layer,
                images=attached_images or None,
                files=engine_input.files or None,
                typed=True,
            )
        except TurnDeferred as deferred:
            # The machine dropped between the heal and the start, or did not
            # answer the resume probe: the person is told to send them again.
            self._keep_unsent(_cid, sent["consumed"], taken, turn_input, artifact_framed)
            if q is not None:
                q.release(claim)
            dashboard_turn_lock.release_framed(msg)
            await self._send_deferred_line(self.chat_id or "", deferred)
            await self._send({"type": wire.DONE, "chat_id": self.chat_id or ""})
            return
        except Exception:
            self._keep_unsent(_cid, sent["consumed"], taken, turn_input, artifact_framed)
            raise
        if q is not None:
            q.release(claim)
        dashboard_turn_lock.release_framed(msg)
        if pump:
            input_queue.end_items(taken, input_queue.TAKEN, pump)
            await self._enter_pump_loop()
            # Ephemeral "turn done" is now fired from pump cleanup (covers WS death case).
            # What the chat's queue holds goes out from the loop's way out
            # (_drain_input_queue) or the pump's end (input_queue).
        else:
            # No turn came up (a dead session, an error): reset the page's
            # streaming state.
            self._keep_unsent(_cid, sent["consumed"], taken, turn_input, artifact_framed)
            await self._send({"type": wire.DONE, "chat_id": self.chat_id or ""})

    async def _handle_artifact_interaction(self, msg: dict):
        """Between-turns entry for a display_ui backchannel send (the
        in-stream twin lives in `_stream_via_pump`). Validates provenance +
        caps (ws/artifact_interactions.py — the browser-side consent chip is
        a UX guard, THIS is the boundary), then delivers AskUserQuestion-
        style: its own framed turn when idle, queued to the boundary while a
        turn streams. Acks `{type:"artifact_ack", token, status[, reason]}`.
        """
        from core.events import artifact_events
        from ws import artifact_interactions as _ai
        token = str(msg.get("token") or "")

        async def ack(status: str, reason: str = ""):
            frame: dict = {"type": wire.ARTIFACT_ACK, "token": token, "status": status}
            if reason:
                frame["reason"] = reason
            await self._send(frame)

        chat_id = str(msg.get("chat_id") or "")
        if not chat_id or chat_id != (self.chat_id or ""):
            return await ack("denied", "not the viewed chat")
        interaction, err = _ai.validate_interaction(
            chat_id, token, str(msg.get("title") or ""), msg.get("payload"),
        )
        if interaction is None:
            return await ack("denied", err)
        # Meeting turn flow is managed — no page-event injection mid-meeting.
        if await run_db(task_store.get_active_meeting_for_chat, chat_id):
            return await ack("unavailable", "meeting in progress")
        if refused := work_gate.refusal(self.agent_name or ""):
            return await ack("unavailable", refused)
        if drain.holding():
            return await ack("unavailable", wire.REASON_UPDATING)
        if refusal := await self._deny_task_continue(chat_id):
            return await ack("denied", refusal)
        if not _ai.check_rate(chat_id, token):
            return await ack("denied", "rate limited")

        if self.streaming:
            # A turn is live but this connection isn't in its pump loop (the
            # in-loop case routes to the twin). Queue for the boundary.
            pump = _active_pumps.get(chat_id)
            if pump is not None:
                queued = pump.queue_artifact(interaction)
            elif len(self.artifact_queue) < artifact_events.QUEUE_CAP:
                self.artifact_queue.append(interaction)
                queued = True
            else:
                queued = False
            return await ack("queued" if queued else "denied",
                             "" if queued else "queue full")

        # Idle: the chat held for this person's turn, persist the distinct row
        # (awaited — the framed turn below skips its own user row BECAUSE this
        # one exists), then run the framed turn through the normal chat path
        # (auto-warmup, limits, cancelled-context — with the _artifact_framed
        # downgrades). Ack BEFORE the turn so the artifact's button state
        # settles while the agent works.
        held, why = await dashboard_turn_lock.claim_for_press(self, chat_id)
        if held is None:
            return await ack("unavailable", why)
        row = functools.partial(task_store.add_chat_message, chat_id, "event", "",
                                event_type=wire.ARTIFACT_INTERACTION,
                                event_data=artifact_events.event_row_json(interaction))
        await self._run_framed(ack, _ai.frame_text([interaction]), chat_id, held, row, "artifact_row")

    async def _press_refused(self, chat_id: str, msg: dict) -> tuple[dict | None, "PressRefused | None"]:
        """A press into the viewed chat ``chat_id``, asked of the press's
        reader (``artifact_interactions.press_refusal``) as the route asks
        it: the interaction it would deliver, or the refusal. Both press
        doors ask it. The person is this socket's, with their role on the
        chat's agent read now, as the drive gate reads it; a refusal that
        lasts (the chat's place, a run that is gone, the drive rule) is also
        sent as an error, as the drive gate sends it."""
        from auth.providers import acting_role_of
        from ws import artifact_interactions as _ai
        sub, fallback, socket_agent = self.user_sub or "", self.user, self.agent_name or ""

        def _read() -> tuple[dict, str]:
            row = task_store.get_chat(chat_id) or {}
            chat = {**row, "id": chat_id, "agent": row.get("agent") or socket_agent}
            return chat, acting_role_of(sub, chat["agent"], fallback_user=fallback)

        chat, role = await run_db(_read)
        viewer = self._viewer_context()
        viewer = dataclasses.replace(viewer, agent_roles={**viewer.agent_roles, chat["agent"]: role})
        interaction, refused = await _ai.press_refusal(
            viewer, chat, str(msg.get("app_id") or ""), str(msg.get("action_id") or ""), msg.get("args"))
        if refused is not None and refused.lasts:
            await self._send_error(refused.reason)
        return interaction, refused

    async def _handle_app_action(self, msg: dict):
        """Between-turns entry for a pinned app send_prompt action (the
        in-stream twin lives in `_stream_via_pump`; fire_task actions execute
        via REST in api/apps and never reach the WS). Same delivery contract
        as `_handle_artifact_interaction` — the approved prompt TEMPLATE is
        the one authority upgrade; everything else keeps the backchannel
        downgrades. Acks `{type:"app_action_ack", app_id, action_id, status
        [, reason]}`."""
        from core.events import artifact_events
        from ws import artifact_interactions as _ai
        app_id = str(msg.get("app_id") or "")
        action_id = str(msg.get("action_id") or "")

        async def ack(status: str, reason: str = ""):
            frame: dict = {"type": wire.APP_ACTION_ACK, "app_id": app_id,
                           "action_id": action_id, "status": status}
            if reason:
                frame["reason"] = reason
            await self._send(frame)

        chat_id = str(msg.get("chat_id") or "")
        if not chat_id or chat_id != (self.chat_id or ""):
            return await ack("denied", "not the viewed chat")
        if input_queue.deleting(chat_id):
            return await ack("denied", _ai.CHAT_DELETED)
        interaction, refused = await self._press_refused(chat_id, msg)
        if refused is not None:
            return await ack(refused.status, refused.reason)
        assert interaction is not None
        if not _ai.check_app_press(chat_id, self.user_sub or "", app_id):
            return await ack("denied", "rate limited")

        # A chat whose FIRST content is an app action (front-page button →
        # fresh chat) never gets the send-time title (the framed turn skips
        # it by design) — name it from the action itself, matching the chip:
        # "Infra Dashboard — Refresh data". One conditional write on the
        # chat's lane (a title that already landed wins). The LLM title
        # upgrade may still improve it after the first completed turn.
        _title = self._deterministic_title(
            f"{interaction['title'] or interaction['slug']} — "
            f"{interaction['label'] or interaction['action_id']}"
        )
        if await chat_writer.submit(
            chat_id, functools.partial(task_store.set_chat_title_if_unset, chat_id, _title),
            label="app_title",
        ):
            await self._send({"type": wire.TITLE_UPDATED, "chat_id": chat_id,
                              "title": _title})

        if self.streaming:
            pump = _active_pumps.get(chat_id)
            if pump is not None:
                queued = pump.queue_artifact(interaction)
            elif len(self.artifact_queue) < artifact_events.QUEUE_CAP:
                self.artifact_queue.append(interaction)
                queued = True
            else:
                queued = False
            return await ack("queued" if queued else "denied",
                             "" if queued else "queue full")

        held, why = await dashboard_turn_lock.claim_for_press(self, chat_id)
        if held is None:
            return await ack("unavailable", why)
        row = functools.partial(task_store.add_chat_message, chat_id, "event", "",
                                event_type=wire.APP_ACTION, event_data=artifact_events.event_row_json(interaction))
        await self._run_framed(ack, _ai.frame_text([interaction]), chat_id, held, row, "app_action_row")

    async def _run_framed(self, ack, text: str, chat_id: str, held: tuple, row, label: str) -> None:
        """A press's framed turn, the chat's claim ``held`` for it: its ``row``
        written, acked, run, the claim given back once its turn registered, or
        on any failure before."""
        msg = {"text": text, "chat_id": chat_id, "_artifact_framed": True, "_framed_claim": held}
        try:
            await chat_writer.submit(chat_id, row, label=label)
            await ack("sent")
            await self._handle_chat(msg)
        finally:
            dashboard_turn_lock.release_framed(msg)

    async def _handle_chat_read(self, msg: dict):
        """Mark a chat read for this viewer (sent by the client when the chat is
        open + focused). Upserts the per-(chat, owner-identity) marker driving
        the sidebar unread dot — shared-only chats key on the synthetic
        ``agent::`` owner, so ANY user's open clears it for everyone — then fans
        the clear out live so other tabs/users drop the dot without a refetch.
        Best-effort: bad ids / no access are silent no-ops."""
        cid = msg.get("chat_id") or ""
        if not cid:
            return
        _uid, _viewer = self.user_sub, self._viewer_context()
        # Imported here: the agents API package imports this module's assembly.
        from core.session.visibility import can_access_chat

        def _read_job() -> tuple[str, str] | None:
            # Access gate (the resume gate's rule) + the read mark in ONE
            # executor job.
            chat = task_store.get_chat(cid)
            if not chat or not can_access_chat(_viewer, chat):
                return None
            owner = chat.get("user_sub", "")
            chat_agent = chat.get("agent", "")
            task_store.mark_chat_read(cid, _vis.chat_history_owner(chat_agent, _uid))
            return owner, chat_agent

        res = await run_db(_read_job)
        if res is None:
            return
        owner, chat_agent = res
        notification_manager.broadcast_chat_read(owner, cid, agent=chat_agent)
