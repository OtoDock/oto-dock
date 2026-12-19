"""WebSocket phone endpoint — persistent connection for the phone server.

Uses the ExecutionLayer abstraction — same code for CLI and Direct LLM agents.
Routes through ChatStreamPump for DB persistence, cost tracking, and usage metering.

Registered by app.py as @app.websocket("/ws/phone").

A call session carries client_type / source_type "phone" (the discriminator
that drives MCP filtering — see proxy/adapters/phone.py).
"""

import asyncio
import contextlib
import functools
import json
import logging
import time
import uuid
from pathlib import Path
from typing import cast

from fastapi import Query, WebSocket, WebSocketDisconnect
from websockets.exceptions import ConnectionClosed

import config
from adapters.phone import INBOUND, OUTBOUND, is_outbound
from core import background
from core.config.phone_config_builder import (
    build_phone_agent_config,
    resolve_phone_execution_target,
)
from core.events import chat_steer, common_events as _ce, input_queue, turn_ending
from core.events.common_events import (
    ERROR,
    PRODUCER_DONE,
    CommonEvent,
)
from core.events.stream_pump import ChatStreamPump, _active_pumps
from core.execution_layer import AgentConfig, ExecutionLayer
from core.sandbox.sandbox import own_engine_home
from core.session import dead_session, external_identity, session_closing, session_kind
from core.session.resume_probe import RESUME_PROBE_BUDGET_INLINE_S, ResumeUndecided
from core.session.session_manager import (
    get_execution_layer,
    live_session,
    reconnecting,
    wait_reconnect,
)
from core.session.visibility import PHONE_CHAT_OWNER, is_phone_chat_owner
from services.phone import call_chats, call_control
from services.phone.phone_identity import (
    IDENTITY_MODE_AGENT,
    IDENTITY_MODE_SHARED,
    IDENTITY_MODE_USER,
    RouteIdentity,
    loggable_identity,
    pop_call_identity,  # noqa: F401 — re-exported for the handler + tests
    remember_call_identity,
    resolve_route_identity,
)
from storage import database as task_store
from storage.agents.schema import DEFAULT_EXECUTION_PATH
from storage.automation import trigger_store
from storage.phone import phone_route_store
from ws import chat_phase, phone_attach, wire_events as wire

logger = logging.getLogger("otodock")

# Another turn starter bringing the call's chat a turn (a stored wake's
# replay): how long a caller's turn waits for it.
_CLAIM_WAIT_S = 5.0


def _call_chat_owner(identity: RouteIdentity | None, agent: str) -> str:
    """Who owns a call's chat: a route tied to a person makes the call that
    person's own chat (their history on the agent, the shared one on a
    Shared-only agent); every other call is a conversation of the agent's
    Conversations tab (the ``phone`` owner)."""
    if identity is not None and identity.mode == IDENTITY_MODE_USER and identity.user:
        from core.session.visibility import chat_history_owner
        return chat_history_owner(agent, identity.user.get("sub") or "")
    return PHONE_CHAT_OWNER


def _conversation_line(identity: RouteIdentity | None) -> str:
    """The line a conversation of the Conversations tab came on."""
    from storage.chat import conversation_store
    mode = identity.mode if identity is not None else IDENTITY_MODE_SHARED
    if mode == IDENTITY_MODE_AGENT:
        return conversation_store.LINE_AGENT
    if mode == IDENTITY_MODE_SHARED:
        return conversation_store.LINE_SHARED
    return conversation_store.LINE_CALLER


def _create_call_chat(chat_id: str, agent: str, identity: RouteIdentity | None, *,
                      execution_path: str, session_id: str, identity_id: str,
                      call_type: str) -> dict:
    """The call's chat row, linked to its session and its outside person, the
    compute machine that holds the session recorded on it as every door that
    binds a chat to a session records it (``record_chat_place``), and the
    conversation's record when the call is the agent's conversation. One store
    job (a worker thread)."""
    from core.permission_modes import UNATTENDED_MODE
    from core.session.chat_rebuild import new_chat_mode
    from storage.chat import conversation_store
    owner = _call_chat_owner(identity, agent)
    # The call's own session runs unattended from its config. A person's chat
    # is theirs after the call, so it is stored as a new chat of theirs.
    mode = (UNATTENDED_MODE if owner == PHONE_CHAT_OWNER
            else new_chat_mode(agent, owner, identity.user_role if identity else ""))
    row = task_store.create_chat(
        chat_id, owner, agent, mode,
        model=config.get_cli_model(agent),
        execution_path=execution_path,
        source_type=session_kind.PHONE.source_type,
    )
    task_store.update_chat(chat_id, session_id=session_id, external_identity_id=identity_id)
    from core.session.session_manager import record_chat_place
    record_chat_place(chat_id, session_id)
    if owner == PHONE_CHAT_OWNER:
        conversation_store.create(
            chat_id, agent, line=_conversation_line(identity),
            direction=OUTBOUND if is_outbound(call_type) else INBOUND, identity_id=identity_id)
    return row


def _validated_reuse_sid(existing_sid, agent_name: str) -> str:
    """A pre-warmed session id the daemon asks to reuse is honoured ONLY when
    it is a UUID that names a phone-owned chat of THIS agent — the daemon
    holds the master key, but it must not be able to attach a call to an
    arbitrary live session (a dashboard chat, another agent's call, a
    person's own call)."""
    if not existing_sid:
        return ""
    try:
        sid = str(uuid.UUID(str(existing_sid)))
    except ValueError:
        logger.warning("WS warmup: ignoring non-UUID session_id in reuse request")
        return ""
    chat = task_store.get_chat_by_session(sid)
    if (not chat or session_kind.of_chat(chat) is not session_kind.PHONE or chat.get("agent") != agent_name
            or not is_phone_chat_owner(chat.get("user_sub"))):
        logger.warning(
            "WS warmup: ignoring reuse of session %s — not a phone chat of agent %s",
            sid[:8], agent_name,
        )
        return ""
    # A conversation whose wrap-up began is over: no call speaks into it again.
    from storage.chat import conversation_store
    record = conversation_store.get(chat.get("id") or "")
    if record is not None and record.get("wrapup"):
        logger.warning("WS warmup: ignoring reuse of session %s — its call has ended", sid[:8])
        return ""
    return sid


def _touch_identity(identity: RouteIdentity | None, agent_name: str) -> str:
    """The row of the outside person this call is with (a durable id and a
    tree), touched at warmup: its id for the chat row, "" for a user's
    call, a withheld id or a line that keeps no callers."""
    ext = identity.external if identity is not None else None
    if ext is None or ext.ephemeral or not ext.has_tree or not ext.id:
        return ""
    from storage.identity import external_identity_store
    return external_identity_store.touch(agent_name, ext.channel, ext.id, ext.slug, verified=ext.verified)


def _external_home_for(identity: RouteIdentity | None, agent_name: str) -> str:
    """Host path of the call's durable caller tree ("" when the identity
    has none; a scratch home is the built context's, ``_home_of``)."""
    if identity is None or identity.external is None or not identity.external.has_tree:
        return ""
    home = external_identity.external_home(config.get_agent_dir(agent_name), identity.external)
    return str(home) if home is not None else ""


def _home_of(session_id: str | None, fallback: str = "") -> str:
    """The home of a session's registered context (the durable tree, or
    the scratch one the builder made), else ``fallback``."""
    from core.session.session_state import get_session_security
    ctx = get_session_security(session_id) if session_id else None
    return external_identity.external_home_of(ctx) or fallback


def _ephemeral_home_of(session_id: str | None, fallback: str = "") -> str:
    """The home to prune at the session's end: a withheld number's tree or
    a scratch home, never a durable one."""
    home = _home_of(session_id, fallback)
    return home if external_identity.is_ephemeral_home(home) else ""


# ---------------------------------------------------------------------------
# Pump event → phone WS JSON translator
# ---------------------------------------------------------------------------

def _pump_item_to_phone_ws(item: dict, turn_id: int) -> dict | None:
    """Translate a pump queue item to a phone WebSocket JSON message.

    Every turn-scoped frame carries ``turn`` (echoed from the chat message)
    so the phone client can drop frames from turns it abandoned or aborted —
    without this, a barged-in turn's tail would bleed into the next turn's
    stream. Returns None for events the phone server doesn't need
    (thinking, metadata, permissions, plan, todo, etc.).
    """
    pump_type = item.get("pump_type")

    if pump_type == wire.PUMP_WS_EVENT:
        event = item.get("event", {})
        etype = event.get("type", "")

        if etype == wire.TEXT:
            content = event.get("content", "")
            if content:
                return {"type": wire.TEXT, "turn": turn_id, "data": {"content": content}}

        elif etype in (_ce.TOOL_USE, wire.TOOL_START):
            # The pump emits the wire's tool_start (its TOOL_USE handler);
            # the raw CommonEvent word is kept for any raw-event pusher —
            # the dual matching is frozen. Matching only the raw word
            # silently dropped EVERY tool_start — the phone
            # pipeline never got the early pre-tool TTS flush and callers
            # sat through silent tool runs before hearing the pre-tool
            # sentence (10 s of dead air, the pre-tool text played only
            # with the final).
            return {"type": wire.TOOL_START, "turn": turn_id, "data": {
                "name": event.get("name", ""),
                "tool_use_id": event.get("tool_id", ""),
            }}

        elif etype in (wire.TOOL_RESULT, wire.TOOL_END):
            # tool_result = the hook path's content-carrying frame (live);
            # tool_end = the pump's TOOL_RESULT close frame. Both mark the
            # boundary; downstream repeats are no-ops on an empty buffer.
            return {"type": wire.TOOL_END, "turn": turn_id, "data": {
                "tool_use_id": event.get("tool_id", ""),
                "result_preview": event.get("result_preview", ""),
            }}

        elif etype == wire.PHONE_SESSION:
            return {"type": wire.PHONE_SESSION, "turn": turn_id, "data": {
                "session_id": event.get("session_id", ""),
            }}

        # Skip: thinking, metadata, subagent, delegate, plan, todo, etc.
        return None

    elif pump_type in (wire.PUMP_ALL_DONE, wire.PUMP_ENDED):
        return {"type": wire.DONE, "turn": turn_id, "data": {}}

    elif pump_type == wire.PUMP_ERROR:
        data = {"message": item.get("message", "Unknown error")}
        if item.get("say"):
            # What the caller hears for this ending (``TurnEnding.spoken``):
            # a phone service that knows the field says it, an older one
            # ignores it and says its own apology.
            data["say"] = item["say"]
        return {"type": wire.ERROR, "turn": turn_id, "data": data}

    return None


# ---------------------------------------------------------------------------
# Trigger payload resolver
# ---------------------------------------------------------------------------

async def _resolve_trigger_payload(
    *,
    agent_name: str,
    phone_route_id: str,
    audiosocket_uuid: str,
    caller_phone: str,
    caller_did: str,
    dial_event: dict,
) -> dict | None:
    """Look up the route + trigger for a phone call and assemble a payload.

    Returns ``None`` if the route can't be found, has no ``trigger_slug``,
    or the trigger row no longer exists. Any failure here degrades to "no
    enrichment" (the agent answers the call with its base prompt) — never
    blocks the warmup. The agent name in the row is verified to match the
    warmup's agent so a stale-but-valid route bound to a different agent
    can't leak context.

    Route lookup uses ``phone_route_id`` (the authoritative DB key, sent by
    the phone server for both inbound and outbound calls — see
    ``phone/proxy/llm_factory.py``).
    """
    if not phone_route_id:
        return None
    route = await asyncio.to_thread(phone_route_store.get_route, phone_route_id)
    if not route or not route.get("trigger_slug"):
        return None
    # Cross-agent safety net — warmup agent must match route agent.
    if route.get("agent") != agent_name:
        logger.warning(
            "Phone route %s bound to agent=%s but warmup requested agent=%s "
            "— skipping trigger enrichment",
            route.get("id"), route.get("agent"), agent_name,
        )
        return None
    trigger = await asyncio.to_thread(
        trigger_store.get_trigger_by_slug,
        scope="agent", owner=agent_name, slug=route["trigger_slug"],
    )
    if not trigger:
        # Trigger was deleted after the route was bound. Logged, not fatal.
        logger.warning(
            "Phone route %s references trigger slug=%r that no longer exists "
            "for agent=%s — skipping enrichment",
            route.get("id"), route["trigger_slug"], agent_name,
        )
        return None
    return {
        # ``source`` is the trigger-payload session-type token.
        "source": "phone",
        "route": route.get("name") or route["trigger_slug"],
        "phone": caller_phone,
        "did": caller_did or audiosocket_uuid,
        "email": "",
        "body": dial_event,
    }


# ---------------------------------------------------------------------------
# Phone WebSocket handler
# ---------------------------------------------------------------------------

class _PhoneCall:
    """One phone-daemon socket: the call's state and its handlers.

    The former ``ws_phone_handler`` closures are methods; the state their
    ``nonlocal`` lines and late-binding reads carried (the session, the
    chat, the layer, the call parameters a heal rebuilds from, the attach,
    the turn tasks) lives as attributes, read at the same moments. The
    receive loop stays in ``ws_phone_handler``, which hands each frame to
    the ``on_<frame>`` method ``_PHONE_FRAMES`` names and ends the call
    with ``teardown``.
    """

    def __init__(self, websocket: WebSocket):
        self.websocket = websocket
        self.session_id: str | None = None
        self.chat_id: str | None = None
        # The chat this call writes in, its session and its owner, while it
        # holds it (services/phone/call_chats.py), and the earlier ones a
        # second warm-up's new chat did not let go of.
        self.held: tuple[str, str, str] = ("", "", "")
        self.earlier_held: list[tuple[str, str, str]] = []
        self.layer: ExecutionLayer | None = None  # the holder of the call's own session
        # The box the call's slot names (unknown for a reused pre-warm).
        self.slot_box: str | None = None
        self.model_name: str = "personal-assistant"
        self.first_turn = True
        # Set by a talk-over; the NEXT words carry the note of what the caller
        # heard (CLI/Codex can't rewrite their own history).
        self.interrupted_last_turn = False
        # The newest utterance received, from the moment its frame arrives: a
        # talk-over that names it is answered at once. The turns a talk-over
        # cut: each got its ``done``, and nothing more of it is sent.
        self.open_turn: int | None = None
        self.cut_turns: set[int] = set()
        # The call's own running turn (its pump, while the chat's) and the
        # utterances handed over one at a time, in order, off the socket.
        self.pump: ChatStreamPump | None = None
        self.utterances: asyncio.Queue = asyncio.Queue()
        self.utterance_task: asyncio.Task | None = None
        # Utterances that became turns of their own and have not started yet:
        # a later one never steers ahead of them.
        self.turns_waiting = 0
        # The call's words a running turn took, by their queue id: the
        # forward speaks under that turn id from its ``steered`` frame on.
        self.steer_labels: dict[str, int] = {}
        # Call parameters captured at warmup so the dead-process heal of
        # run_turn can rebuild the SAME phone config. trigger_payload stays None
        # for a reused pre-warmed session (its enrichment lives in the resumed
        # history) — a heal-rebuild without it just resolves ${trigger.*} empty.
        self.call_type: str = "inbound"
        self.phone_context_override: str = ""
        # The daemon understands ``call_control`` frames (its warmup says so):
        # the session carries the call tools instead of the markers alone.
        self.call_tools = False
        self.transfer_targets: list[dict] = []
        self.trigger_payload: dict | None = None
        # Who the caller IS on this call (services/phone/phone_identity.py) — the
        # heal rebuilds the same identity; the teardown prunes an ephemeral tree.
        self.route_identity: RouteIdentity | None = None
        self.ephemeral_home: str = ""
        # A call that runs inside the caller's own chat (ws/phone_attach.py):
        # the socket borrows the chat's session instead of warming one.
        self.attach: phone_attach.CallAttach | None = None
        # Why the call could not start, "" for one that did or never tried:
        # a turn sent anyway ends with what the caller hears (``_refuse_start``).
        self.refused = ""

        # Turns stream from tasks so the handler's receive loop stays responsive to
        # "abort" (barge-in) and follow-up "chat" while a turn is in flight.
        # Sends are serialized: two turns can overlap when the client moved on
        # from a turn it abandoned (proxy mode drains it to completion).
        self.send_lock = asyncio.Lock()
        self.turn_producers: dict[int, asyncio.Task] = {}
        self.turn_tasks: set[asyncio.Task] = set()
        # The warmup's config and whether its session started: the failure
        # arm reads them to release what the warmup took.
        self.agent_cfg: AgentConfig | None = None
        self.phone_started = False
        # call_control.bind and unbind compare the sender by identity: one
        # bound sender for the socket's life (a fresh bound method per read
        # would leave a dead binding and fail a second warmup's requests).
        self.send = self._send

    async def _send(self, payload: dict) -> None:
        async with self.send_lock:
            await self.websocket.send_json(payload)

    async def close(self) -> None:
        """The attach's terminal signal to the daemon: its socket closes (the
        handler's receive loop then ends and the teardown runs)."""
        with contextlib.suppress(Exception):
            await self.websocket.close(code=1000)

    async def run_turn(self, turn_id: int, prompt: str, barge_in_chars) -> None:
        """Run one chat turn: producer -> pump -> WS frames stamped with turn_id."""
        producer: asyncio.Task | None = None
        t_sent = time.monotonic()   # sent→first_text: the engine leg, proxy-side
        # on_chat starts a turn only on a warmed call (session, layer, chat).
        queue = input_queue.get(cast("str", self.chat_id))
        claim = None
        waiting = True
        try:
            # The chat's turn starters take turns: the call waits a moment
            # for another one bringing the chat a turn, and supersedes the
            # pump the chat has: its own previous turn's (abandoned, still
            # draining), or a turn the platform drove into this live session
            # (a delegate-result wake, a background nudge; the dashboard
            # never starts one on a call's chat). That turn still completes
            # under the session lock before the caller's runs and keeps
            # writing its rows; superseded, it leaves the turn-end stamp and
            # the ready broadcast to the pump that owns the chat now. A
            # caller's turn is never refused for a wake.
            claim = await input_queue.claim_when_free(
                cast("str", self.chat_id), timeout=_CLAIM_WAIT_S, supersede=True)
            if claim is None:
                await self.send({"type": wire.ERROR, "turn": turn_id, "data": {
                    "message": "The chat is busy with another turn; say it again in a moment."}})
                return
            # The user row and the first title land on the chat's writer
            # lane, off the loop, before the turn runs (its rows follow them).
            from core.events import chat_writer
            row_id = await chat_writer.submit(
                cast("str", self.chat_id),
                functools.partial(task_store.add_chat_message, cast("str", self.chat_id), "user", prompt),
                label="phone_user_row",
            )
            if self.first_turn:
                title = prompt[:50].strip()
                if len(prompt) > 50:
                    title += "..."
                await chat_writer.submit(
                    cast("str", self.chat_id), functools.partial(task_store.update_chat, cast("str", self.chat_id), title=title),
                    label="phone_title",
                )
                self.first_turn = False

            try:
                prompt = await self._heal_dead_process(prompt, row_id)
            except Exception as e:
                from core import placement as _placement
                refused = isinstance(e, _placement.PlacementRefused)
                if not (refused or not self.phone_started):
                    raise   # a call that ran and stumbles: the turn's own error below
                # The call's engine cannot be started: it never ran (the
                # warm-up's start failed and this turn tried again), or no
                # place can take it now. The caller hears the one sentence;
                # the reason is the phone service's log line.
                if refused:
                    logger.info("phone turn %s: the call's session was not started: %s", turn_id, e)
                else:
                    logger.exception("phone turn %s: the call's session did not start: %s", turn_id, e)
                await self.send({"type": wire.ERROR, "turn": turn_id,
                                 "data": {"message": str(e), "say": turn_ending.SPOKEN_REFUSED}})
                return

            # Interruption note for layers that can't rewrite their own
            # history (an engine that rebuilds it from the DB gets the precise
            # annotation via the barge_in_chars kwarg instead). The DB row
            # above keeps the RAW spoken words; only the dispatch carries it.
            dispatch_prompt = prompt
            _rebuilds = bool(getattr(
                getattr(getattr(self.layer, "capabilities", None), "behaviour", None),
                "rebuilds_history_from_db", False))
            note = chat_steer.heard_note(barge_in_chars, self.interrupted_last_turn)
            if note and not _rebuilds:
                dispatch_prompt = note + "\n\n" + prompt
            self.interrupted_last_turn = False

            event_queue: asyncio.Queue = asyncio.Queue()
            local_session_id = cast("str", self.session_id)

            async def _produce():
                try:
                    async with self.layer.session_lock(local_session_id):
                        # The call tools name the turn whose engine turn
                        # runs: the daemon refuses an action from a turn
                        # the caller already interrupted.
                        call_control.set_turn(local_session_id, turn_id)
                        try:
                            async for event in self.layer.send_message(
                                local_session_id, dispatch_prompt,
                                barge_in_chars=barge_in_chars,
                                inject_time=True,
                            ):
                                await event_queue.put(event)
                        finally:
                            call_control.set_turn(local_session_id, None)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.exception("Phone producer error: %s", e)
                    await event_queue.put(CommonEvent(ERROR, {"message": str(e)}))
                finally:
                    event_queue.put_nowait(CommonEvent(PRODUCER_DONE, {}))

            producer = asyncio.create_task(_produce())
            self.turn_producers[turn_id] = producer

            # Create pump for this turn
            pump = ChatStreamPump(
                chat_id=cast("str", self.chat_id),
                session_id=local_session_id,
                producer=producer,
                event_queue=event_queue,
                perm_queue=None,  # phone uses auto mode — no permission prompts
                scope="agent",
                source_type=session_kind.PHONE.source_type,
            )
            _active_pumps[cast("str", self.chat_id)] = pump
            self.pump = pump
            queue.release(claim)
            claim = None
            self.turns_waiting -= 1
            waiting = False
            pump.start()

            # Attach as phone subscriber and stream events
            ws_queue = pump.attach()

            first_text_logged = False
            label = turn_id
            while True:
                item = await ws_queue.get()
                event = item.get("event") or {}
                if item.get("pump_type") == wire.PUMP_WS_EVENT and event.get("type") == wire.STEERED:
                    # The caller's words this turn took: it answers them
                    # under their turn id from here on, and the call tools
                    # name that turn.
                    new = self.steer_labels.pop(str(event.get("queue_id") or ""), None)
                    if new is not None:
                        label = new
                        call_control.set_turn(local_session_id, new)
                    continue

                phone_msg = _pump_item_to_phone_ws(item, label)
                if phone_msg and label in self.cut_turns:
                    phone_msg = None
                if phone_msg:
                    if (not first_text_logged
                            and phone_msg.get("type") == wire.TEXT):
                        first_text_logged = True
                        logger.info(
                            "phone turn %s: sent→first_text "
                            "%.0fms",
                            turn_id, (time.monotonic() - t_sent) * 1000
                        )
                    await self.send(phone_msg)

                # Exit subscriber loop when pump is done
                pt = item.get("pump_type", "")
                if pt in wire.PUMP_TERMINAL:
                    break

        except (WebSocketDisconnect, ConnectionClosed):
            # Socket died mid-stream — stop generating into the void; the
            # main receive loop tears the connection down.
            if producer and not producer.done():
                producer.cancel()
        except Exception as e:
            logger.exception("WS chat error: %s", e)
            with contextlib.suppress(Exception):
                await self.send({"type": wire.ERROR, "turn": turn_id,
                                 "data": {"message": str(e)}})
        finally:
            queue.release(claim)
            if waiting:
                self.turns_waiting -= 1
            self.turn_producers.pop(turn_id, None)

    def _layer_for(self, cfg, target: str) -> ExecutionLayer:
        """The layer a built call runs on: the remote one for the compute
        placement its config carries (the builder decided it, once), else the
        layer of ``target``. Never picked before the build: a layer chosen
        from the target alone is the proxy's own for every call of the
        platform's place."""
        from core import placement as _placement
        built = _placement.compute_of(getattr(getattr(cfg, "security_context", None), "placement", None))
        return get_execution_layer(self.model_name, execution_target=target, placement_built=built)

    def _slot_terms(self, cfg, target: str | None) -> dict:
        """What a call's slot is asked for, at its warm-up and at a heal: a
        unit of the box its session lands on, of its own kind (never evicted
        and outside the per-person cap); a user-mode route's call is owned by
        its tied user for the count, and a Direct-LLM call reserves for its
        stdio MCPs."""
        from core import placement as _placement
        built = _placement.compute_of(getattr(getattr(cfg, "security_context", None), "placement", None))
        identity = self.route_identity
        return {
            "kind": "phone",
            "target": _placement.admission_target(target, built),
            "execution_path": cfg.execution_path,
            "user_sub": ((identity.user or {}).get("sub") or None) if identity is not None else None,
            "mcp_config_path": cfg.mcp_config_path or "",
        }

    async def _heal_dead_process(self, prompt: str, row_id: int = 0) -> str:
        """Respawn a dead engine process under the same session id before the
        turn runs; returns the prompt, re-seeded with the transcript digest
        when the history could not be resumed. ``row_id`` is this turn's own
        row, which an engine that rebuilds from the rows leaves out."""
        # Dead-process heal (the dashboard turn chokepoint's twin, cf.
        # ws/headless_resume.py): a hard abort (soft-interrupt watchdog
        # escalation) or a satellite-side death between turns leaves the
        # CLI dead while the call keeps sending turns. Respawn under the
        # SAME session id with the phone's own config shape (phone
        # prompt + call-scoped MCP set — never the chat-row/dashboard
        # rebuild), resuming the on-disk history when it survives. Fail
        # toward ALIVE on probe uncertainty. A session whose machine is in
        # its reconnect grace is waited for first, as a chat's turn is, and
        # one still away reads reconnecting, not dead: its turn fails at
        # the link and nothing is rebuilt in its place. Direct LLM has no
        # process of its own: it reads dead when its tools on a compute
        # machine were lost.
        # Probe + respawn hold the session lock so overlapping turns
        # (abandoned-turn drain) can't double-heal; the producer takes
        # the same lock again afterwards, sequentially — never nested.
        # Called from run_turn: the call is warmed.
        sid = cast("str", self.session_id)
        async with cast("ExecutionLayer", self.layer).session_lock(sid):
            try:
                if reconnecting(sid):
                    await wait_reconnect(sid)
                proc_dead = (
                    not reconnecting(sid)
                    and (await cast("ExecutionLayer", self.layer).is_session_process_dead(sid)
                         or not await cast("ExecutionLayer", self.layer).is_session_alive(sid))
                )
            except Exception:  # noqa: BLE001  # a failed liveness probe reads as a live process
                proc_dead = False
            if proc_dead:
                logger.info(
                    "WS phone: session %s process dead — "
                    "respawning in place", self.session_id
                )
                # A caller is on the line: the probe waits the inline
                # budget, and a machine that did not answer ends the heal
                # with nothing mutated (the call's cannot-continue path).
                # The call keeps its id, its seat and its slot: its start is
                # in flight from here on, so a close of that id that hangs
                # takes neither.
                try:
                    settled = await dead_session.settle_dead(
                        cast("ExecutionLayer", self.layer), sid, agent=self.model_name, username="",
                        external_home=_home_of(sid, _external_home_for(self.route_identity, self.model_name)),
                        budget_s=RESUME_PROBE_BUDGET_INLINE_S,
                    )
                except ResumeUndecided:
                    raise RuntimeError("session_machine_busy") from None
                retired = await dead_session.retire(settled, keep_id=True)
                if retired.alive:
                    return prompt   # the call's own session came back: its turn runs on it
                can_resume = retired.resume
                try:
                    heal_cfg = await build_phone_agent_config(
                        agent_name=self.model_name,
                        call_type=self.call_type,
                        phone_context_override=self.phone_context_override,
                        trigger_payload=self.trigger_payload,
                        route_identity=self.route_identity,
                        session_id=sid,
                        call_tools=self.call_tools,
                        transfer_targets=self.transfer_targets,
                    )
                    heal_cfg.resume = can_resume
                    rebuilds = (not can_resume and cast("ExecutionLayer", self.layer)
                                .capabilities_for(sid).behaviour.rebuilds_history_from_db)
                    if rebuilds:
                        # This engine holds the call in memory only: it comes back
                        # from the chat's rows, less this turn's own.
                        heal_cfg.chat_id = self.chat_id or ""
                        if row_id:
                            heal_cfg.extra_env["_RESUME_SKIP_ROW"] = str(row_id)
                    terms = self._slot_terms(heal_cfg, heal_cfg.execution_target)
                    try:
                        # Where the rebuilt config says: the compute machine came
                        # or went since the warm-up, and the session follows it.
                        heal_layer = self._layer_for(heal_cfg, heal_cfg.execution_target)
                        await heal_layer.start_session(sid, heal_cfg)
                    except Exception:
                        # The build's seat (and the dead session's stale
                        # binding under this id) would otherwise stay counted.
                        from core.config.config_builder import release_config_seat
                        release_config_seat(sid, heal_cfg)
                        raise
                finally:
                    session_closing.end(retired.start)
                moved = heal_layer is not self.layer or terms["target"] != self.slot_box
                self.layer = heal_layer
                if rebuilds or moved:
                    # The reaper may have released the slot, and the session
                    # may have landed on another box than it names: asked now
                    # that the session's own record is the rebuilt one. A
                    # refusal leaves the live call as it was reserved, it
                    # never ends it.
                    from core.concurrency import rehome_slot
                    if await rehome_slot(cast("str", self.session_id), **terms):
                        self.slot_box = terms["target"]
                if not can_resume and not rebuilds:
                    # History unrecoverable — seed the fresh session with
                    # the DB-transcript digest so the call keeps context.
                    from core.session.history_seed import (
                        consume_pending_seed,
                    )
                    task_store.update_chat(
                        cast("str", self.chat_id), pending_history_seed="resume_failed")
                    prompt, _seed_notice = consume_pending_seed(
                        cast("str", self.chat_id), prompt)
        return prompt

    def _hold_chat(self, row: dict) -> None:
        """The call writes in its chat from now on: nobody else does until it
        ends (``visibility.drive_refusal``). A second chat on the same socket
        (a second warm-up that could not take the first session back) keeps
        the first held: every hold is let go in the teardown, after the close
        of every session the socket started."""
        held = (self.chat_id or "", self.session_id or "", (row or {}).get("user_sub") or "")
        if self.held[0] and self.held[:2] != held[:2]:
            self.earlier_held.append(self.held)
        self.held = held
        call_chats.hold(held[0], held[1])

    def _own_sessions(self) -> list[str]:
        """Every session this socket started, the current one first."""
        sids = [self.session_id or "", *(h[1] for h in (self.held, *self.earlier_held))]
        return list(dict.fromkeys(s for s in sids if s))

    async def _close_own_sessions(self, sids: list[str]) -> None:
        """The close of every session this socket started: the current one on
        its own layer, an earlier one on the layer that holds it."""
        for sid in sids:
            live = live_session(sid) if sid != self.session_id else None
            layer = self.layer if sid == self.session_id else (live.layer if live else None)
            if layer is None:
                continue
            try:
                await layer.close_session(sid)
                logger.info("WS session cleaned up: %s", sid)
            except Exception as e:  # noqa: BLE001  # the call's session cleanup at the socket's end
                logger.error("WS session cleanup failed: %s", e)

    def _release_chats(self) -> None:
        """The call ended and its sessions are closed: a person's own chat is
        theirs again. Its pages hear the chat's ready status, on which a page
        that shows the call's lock asks for the chat again and opens."""
        holds = [h for h in (*self.earlier_held, self.held) if h[0]]
        self.held, self.earlier_held = ("", "", ""), []
        for chat_id, session_id, owner in holds:
            call_chats.release(chat_id, session_id)
            if owner and not is_phone_chat_owner(owner):
                from services.notifications import notification_manager
                notification_manager.broadcast_chat_status(owner, chat_id, chat_phase.READY, self.model_name)

    async def on_warmup(self, msg: dict) -> None:
        """The daemon's warmup: an attach grant, a pre-warmed session reused,
        or a fresh session built, started and answered with ``warmup_ready``
        (the failure answered with an error, the slot and the seat released)."""
        t_warm = time.monotonic()
        self.model_name = msg.get("model", "")
        if not self.model_name:
            await self.send({"type": wire.ERROR, "data": {"message": "Agent name required in warmup 'model' field"}})
            return
        from core import drain
        self.refused = ""
        if drain.holding():
            # No call starts while the platform holds new work for an update.
            await self._refuse_start(drain.refusal("OtoDock is updating. Call again in a few minutes."))
            return
        llm_mode = msg.get("llm_mode", "proxy")  # echoed back for phone server compat
        if msg.get("attach_grant"):
            await self._warmup_attach(msg, llm_mode)
            return
        self.call_type = msg.get("call_type", "inbound")
        self.phone_context_override = msg.get("phone_context_override", "")
        existing_sid = msg.get("session_id")  # pre-warmed session to reuse
        # An older daemon never sends the flag and keeps the markers.
        self.call_tools = bool(msg.get("call_control", False))

        # Phone server sends these so the framework can
        # resolve the route → trigger linkage and build the
        # ${trigger.*} payload. Missing fields = no enrichment,
        # ${trigger.*} tokens resolve empty, requires-gated blocks skip.
        #
        # ``phone_route_id`` is the authoritative route lookup key —
        # works for both inbound and outbound. ``audiosocket_uuid``
        # is retained for the ``"did"`` field on the enrichment
        # payload (used when ``caller_did`` is missing).
        audiosocket_uuid = msg.get("audiosocket_uuid", "")
        phone_route_id = msg.get("phone_route_id", "")
        caller_phone = msg.get("caller_phone") or msg.get("caller_id", "")
        caller_did = msg.get("caller_did", "")
        dial_event = msg.get("dial_event") or {}
        # The daemon's PIN gate ran before this warmup; the resolver
        # honours the flag only on routes that actually have a PIN.
        pin_verified = bool(msg.get("pin_verified", False))

        self.agent_cfg = None
        self.phone_started = False
        try:
            route, reuse_sid, fresh_sid, phone_target = await self._warmup_prepare(
                msg, phone_route_id, existing_sid, caller_phone, pin_verified,
            )
            if await self._warmup_reuse(reuse_sid, t_warm, llm_mode):
                return
            await self._warmup_fresh(
                route, reuse_sid, fresh_sid, phone_target, phone_route_id,
                audiosocket_uuid, caller_phone, caller_did, dial_event,
                pin_verified, t_warm, llm_mode,
            )
        except Exception as e:
            from core import placement as _placement
            if isinstance(e, _placement.NoComputeMachine):
                logger.info("WS warmup refused: no compute machine serves the call")
            else:
                logger.exception("WS warmup failed: %s", e)
            await self._warmup_failed(e)

    async def _warmup_attach(self, msg: dict, llm_mode: str) -> None:
        """An attach grant: the call borrows the chat's session (ws/phone_attach.py)."""
        # An in-session call: the chat's session, no build, no
        # slot. A second warmup on the same socket (the live
        # pipeline adopting the pre-warm client) is answered again.
        if self.attach is None or self.attach.ended:
            result = await phone_attach.begin(msg, self.send, self.close)
            if isinstance(result, str):
                await self._refuse_start(result)
                return
            self.attach = result
            self.session_id, self.chat_id = self.attach.session_id, self.attach.chat_id
        await self.send({
            "type": wire.WARMUP_READY,
            "data": {"session_id": self.attach.session_id, "llm_mode": llm_mode},
        })

    async def _warmup_prepare(
        self, msg: dict, phone_route_id: str, existing_sid: str | None,
        caller_phone: str, pin_verified: bool,
    ) -> tuple[dict | None, str, str, str]:
        """The route, the transfer targets, the reuse id, the identity and
        the target; returns the route, the reuse and fresh ids and the target
        the paths after it read. The layer is the holder of a reused session,
        else the one the fresh session's own config names."""
        # Identity FIRST (services/phone/phone_identity.py): the
        # route decides who the caller is, which decides the role,
        # the target and the layer. A reuse request is honoured
        # only for a phone chat of this agent; an ephemeral caller
        # tree is keyed by the session id, so the id is settled
        # before the identity resolves.
        route = (
            await asyncio.to_thread(phone_route_store.get_route, phone_route_id)
            if phone_route_id else None
        )
        # The prompt lists the route's targets only on a line that
        # can hand the caller over (the daemon's warmup says: Twilio
        # always, an AMI line once its event listener covers the
        # server). An older daemon never says: today's shape.
        can_transfer = bool(msg.get("transfer", True))
        self.transfer_targets = [
            t for t in ((route or {}).get("transfer_targets") or [])
            if isinstance(t, dict)
        ] if can_transfer else []
        # A second warm-up naming the session this socket's call writes with
        # (an outbound call's live pipeline after its pre-warm) is the same
        # call: its session is taken back, never a second one built.
        reuse_sid = (self.held[1] if existing_sid and existing_sid == self.held[1]
                     else await asyncio.to_thread(_validated_reuse_sid, existing_sid, self.model_name))
        fresh_sid = str(uuid.uuid4())
        self.route_identity = await asyncio.to_thread(
            resolve_route_identity, route, agent=self.model_name,
            caller_phone=caller_phone, session_id=reuse_sid or fresh_sid,
            pin_verified=pin_verified,
        )
        if self.route_identity.mode == "user":
            _target_role = self.route_identity.user_role
            _target_sub = (self.route_identity.user or {}).get("sub")
        else:
            _target_role, _target_sub = self.route_identity.role, None
        # Resolve the target up front (shared helper → same result
        # as build_phone_agent_config): the slot and the layer read it
        # beside the placement the build carries.
        phone_target = await asyncio.to_thread(
            resolve_phone_execution_target, self.model_name,
            role=_target_role, user_sub=_target_sub,
        )
        return route, reuse_sid, fresh_sid, phone_target

    async def _warmup_reuse(self, reuse_sid: str, t_warm: float, llm_mode: str) -> bool:
        """The pre-warmed session the daemon named, when it is still alive: True
        when the warmup was answered on it (the fresh path never runs after it)."""
        # Reuse pre-warmed session if provided and still alive: asked of
        # the layer that holds it, wherever its warm-up placed it
        # (_warmup_prepare set the identity before this runs).
        live = live_session(reuse_sid) if reuse_sid else None
        if live is not None and await live.layer.is_session_alive(reuse_sid):
            self.layer = live.layer
            self.session_id = reuse_sid
            self.ephemeral_home = _ephemeral_home_of(
                reuse_sid, _external_home_for(self.route_identity, self.model_name))
            remember_call_identity(self.session_id, cast("RouteIdentity", self.route_identity).label)
            _ident_id = await asyncio.to_thread(_touch_identity, self.route_identity, self.model_name)
            # Recover this session's chat_id — the reused connection
            # needs it for chat turns (this branch runs on a NEW ws
            # connection after a daemon reconnect, so chat_id is
            # otherwise unset). Fall back to a fresh chat row if the
            # link is somehow missing so the call still proceeds.
            prior = await asyncio.to_thread(
                task_store.get_chat_by_session, self.session_id,
            )
            if prior:
                self.chat_id = prior["id"]
                self._hold_chat(prior)
                self.first_turn = False
            else:
                # Link missing (shouldn't happen now that warmup
                # persists it) — rebuild a chat row so the call
                # still proceeds. Resolve execution_path the same
                # way the fresh-session path below does.
                _cfg = await build_phone_agent_config(
                    agent_name=self.model_name, call_type=self.call_type,
                    phone_context_override=self.phone_context_override,
                    trigger_payload=None,
                    route_identity=self.route_identity, session_id=self.session_id,
                    call_tools=self.call_tools, transfer_targets=self.transfer_targets,
                )
                # Built only to read execution_path: the seat the
                # build acquired goes straight back (keep_binding:
                # the id is the live pre-warmed session's).
                from core.config.config_builder import release_config_seat
                release_config_seat(self.session_id, _cfg, keep_binding=True)
                self.chat_id = str(uuid.uuid4())
                self.first_turn = True
                _row = await asyncio.to_thread(
                    _create_call_chat, self.chat_id, self.model_name, self.route_identity,
                    execution_path=_cfg.execution_path or DEFAULT_EXECUTION_PATH,
                    session_id=self.session_id, identity_id=_ident_id, call_type=self.call_type)
                self._hold_chat(_row)
                from services.apps import catalog as _catalog
                _catalog.announce_new_chat(_row)
            logger.info(
                "WS warmup: reusing pre-warmed session=%s, "
                "chat=%s, identity=%s "
                "(%.0fms)",
                self.session_id, self.chat_id,
                loggable_identity(cast("RouteIdentity", self.route_identity).label),
                (time.monotonic() - t_warm) * 1000
            )
            if self.call_tools:
                # The call moved to this socket: its tools too.
                call_control.bind(self.session_id, self.send,
                                  ask_back=is_outbound(self.call_type))
            await self.send({
                "type": wire.WARMUP_READY,
                "data": {"session_id": self.session_id, "llm_mode": llm_mode},
            })
            return True
        return False

    async def _warmup_fresh(
        self, route: dict | None, reuse_sid: str, fresh_sid: str, phone_target: str,
        phone_route_id: str, audiosocket_uuid: str, caller_phone: str, caller_did: str,
        dial_event: dict, pin_verified: bool, t_warm: float, llm_mode: str,
    ) -> None:
        """A fresh session: the identity settled on its id, the trigger payload,
        the build, the slot, the tools bound, the start, the chat row and its
        link, ``warmup_ready``."""
        if reuse_sid:
            # The pre-warmed session is gone: a fresh session, and
            # (for an ephemeral caller) a tree keyed by ITS id.
            self.route_identity = await asyncio.to_thread(
                resolve_route_identity, route, agent=self.model_name,
                caller_phone=caller_phone, session_id=fresh_sid,
                pin_verified=pin_verified,
            )

        # Resolve route → trigger → payload. Best-effort: any
        # miss (no route_id/UUID, no route, no trigger_slug, no
        # trigger row) leaves trigger_payload=None and the call
        # proceeds without enrichment.
        self.trigger_payload = await _resolve_trigger_payload(
            agent_name=self.model_name,
            phone_route_id=phone_route_id,
            audiosocket_uuid=audiosocket_uuid,
            caller_phone=caller_phone,
            caller_did=caller_did,
            dial_event=dial_event,
        )

        self.session_id = fresh_sid
        self.chat_id = str(uuid.uuid4())
        self.first_turn = True

        # _warmup_prepare set the identity before this runs.
        self.agent_cfg = await build_phone_agent_config(
            agent_name=self.model_name,
            call_type=self.call_type,
            phone_context_override=self.phone_context_override,
            trigger_payload=self.trigger_payload,
            route_identity=self.route_identity,
            session_id=self.session_id,
            call_tools=self.call_tools,
            transfer_targets=self.transfer_targets,
        )
        # The layer of the session this config builds, read off the config:
        # a compute machine's for a placement there, the target's otherwise.
        layer = self._layer_for(self.agent_cfg, phone_target)
        self.ephemeral_home = _ephemeral_home_of(
            None, external_identity.external_home_of(getattr(self.agent_cfg, "security_context", None))
            or _external_home_for(self.route_identity, self.model_name)
            # The agent's own line: its scratch engine home (the config dir's).
            or own_engine_home(getattr(self.agent_cfg, "security_context", None),
                               getattr(self.agent_cfg, "sandbox_host_claude_dir", "")))

        # Check concurrency limit before spawning session. Phone can
        # run on a remote satellite (phone_target) — pass it so a
        # remote call doesn't consume a local-G slot (its satellite
        # enforces).
        from core.concurrency import acquire_chat_slot
        from core.config.config_builder import release_config_seat
        terms = self._slot_terms(self.agent_cfg, phone_target)
        adm = await acquire_chat_slot(self.session_id, **terms)
        if not adm:
            release_config_seat(self.session_id, self.agent_cfg)
            await self._refuse_start(adm.user_message)
            return

        if self.call_tools:
            # Bound before the engine starts: a tool call can
            # come as soon as the first turn runs.
            call_control.bind(self.session_id, self.send,
                              ask_back=is_outbound(self.call_type))
        self.slot_box = terms["target"]
        self.layer = layer
        await layer.start_session(self.session_id, self.agent_cfg)
        self.phone_started = True
        remember_call_identity(self.session_id, cast("RouteIdentity", self.route_identity).label)
        _ident_id = await asyncio.to_thread(_touch_identity, self.route_identity, self.model_name)
        # A read-only call is activity too (the retention sweep
        # keys on the tree's newest mtime).
        _home = _external_home_for(self.route_identity, self.model_name)
        if _home:
            await asyncio.to_thread(external_identity.touch_home, _home)

        # Create chat row for persistence: the phone kind, the ``phone``
        # owner for the agent's conversations, a person's own for a route
        # tied to them; linked session→chat so a later reconnect that reuses
        # this pre-warmed session can recover its chat_id (the reuse branch
        # above resolves session_id but not chat_id — without this the
        # reconnected connection's chat turns 404 with "No session — send
        # warmup first").
        execution_path = self.agent_cfg.execution_path or DEFAULT_EXECUTION_PATH
        _row = await asyncio.to_thread(
            _create_call_chat, self.chat_id, self.model_name, self.route_identity,
            execution_path=execution_path, session_id=self.session_id,
            identity_id=_ident_id, call_type=self.call_type)
        self._hold_chat(_row)
        from services.apps import catalog as _catalog
        _catalog.announce_new_chat(_row)

        logger.info(
            "WS warmup: session=%s, chat=%s, "
            "agent=%s, identity=%s "
            "(mode=%s"
            "%s), "
            "trigger=%s "
            "(%.0fms)",
            self.session_id, self.chat_id, self.model_name,
            loggable_identity(cast("RouteIdentity", self.route_identity).label),
            cast("RouteIdentity", self.route_identity).mode,
            ', fallback: ' + cast("RouteIdentity", self.route_identity).fallback_reason if cast("RouteIdentity", self.route_identity).fallback_reason else '',
            'yes' if self.trigger_payload else 'no', (time.monotonic() - t_warm) * 1000
        )

        await self.send({
            "type": wire.WARMUP_READY,
            "data": {"session_id": self.session_id, "llm_mode": llm_mode},
        })

    async def _warmup_failed(self, e: Exception) -> None:
        """The warmup's except arm after its log line: the slot, the binding and
        the seat the try took go back; the daemon hears the failure."""
        from core.concurrency import release_chat_slot
        from core.config.config_builder import release_config_seat
        release_chat_slot(cast("str", self.session_id))  # no id yet: nothing to release
        if self.session_id:
            call_control.unbind(self.session_id, self.send)
        if self.agent_cfg is not None and not self.phone_started:
            # Built, then the spawn failed before binding (the build
            # runs after the id is set).
            release_config_seat(cast("str", self.session_id), self.agent_cfg)
        from core import placement as _placement
        # A refused place is a sentence for a person (no compute machine
        # connected, a machine the caller may not use): sent as it is.
        await self._refuse_start(str(e) if isinstance(e, _placement.PlacementRefused) else f"Warmup failed: {e}")

    async def _refuse_start(self, reason: str | None) -> None:
        """The call did not start. The phone service gets the platform's
        ``reason`` (it logs it) and, in ``say``, the one sentence the caller
        hears for any of them. The reason is kept: a turn the service sends
        anyway ends with the same sentence (``on_chat``)."""
        self.refused = reason or "The call could not start."
        await self.send({"type": wire.ERROR,
                         "data": {"message": self.refused, "say": turn_ending.SPOKEN_REFUSED}})

    async def on_chat(self, msg: dict) -> None:
        """A caller's utterance, handed over in order off the socket: into
        the call's running turn when its engine takes it, else a turn of its
        own as a task (an attach hands it to the chat's call)."""
        prompt = msg.get("prompt", "")
        if not prompt:
            await self.send({
                "type": wire.ERROR,
                "data": {"message": "Empty prompt"},
            })
            return

        if self.attach is not None:
            await phone_attach.utterance(self.attach, msg)
            return
        if not self.session_id or not self.layer or not self.chat_id:
            # A frame of the turn itself: the phone service reads a turn's
            # frames only, so an answer with no turn would leave the caller
            # in silence. After a refused start it carries what the caller
            # hears; the reason is for the service's log.
            data = {"message": self.refused or "No session — send warmup first"}
            if self.refused:
                data["say"] = turn_ending.SPOKEN_REFUSED
            await self.send({"type": wire.ERROR, "turn": int(msg.get("turn") or 0), "data": data})
            return

        # The open turn from the frame's arrival (a talk-over that names it
        # is answered at once), and the words handed over one at a time, off
        # the socket: a steer can wait on a paired computer.
        self.open_turn = int(msg.get("turn") or 0)
        self.utterances.put_nowait(msg)
        if self.utterance_task is None or self.utterance_task.done():
            self.utterance_task = background.spawn(self._run_utterances(), name="utterances",
                                                   owner="phone-turns", at_stop=background.CANCEL)
            self.turn_tasks.add(self.utterance_task)
            self.utterance_task.add_done_callback(self.turn_tasks.discard)

    async def _run_utterances(self) -> None:
        while not self.utterances.empty():
            msg = self.utterances.get_nowait()
            try:
                await self._hand_over(msg)
            except Exception as e:  # the caller hears the turn's error, never silence
                logger.exception("WS phone: an utterance's hand-over failed")
                await self.send({"type": wire.ERROR, "turn": int(msg.get("turn") or 0),
                                 "data": {"message": str(e) or "The words were not handed over."}})

    def _acts_for(self) -> str:
        """The person the call acts for ("" the agent or an outside caller)."""
        identity = self.route_identity
        if identity is not None and identity.mode == IDENTITY_MODE_USER and identity.user:
            return str(identity.user.get("sub") or "")
        return ""

    async def _hand_over(self, msg: dict) -> None:
        """One utterance of the call: when the call acts for a person, the one
        door reads that person again; the person's words go into the call's
        own running turn when its engine takes them, after any earlier
        utterance of the call; otherwise, and for a note the phone service
        wrote, a turn of its own, as before."""
        turn_id = int(msg.get("turn") or 0)
        prompt = msg.get("prompt", "")
        barge_in_chars = msg.get("barge_in_chars")
        chat_id = cast("str", self.chat_id)
        pump = self.pump
        note = bool(msg.get("system") or msg.get("resume"))
        hand = chat_steer.Hand(sub=self._acts_for(), spoken=True, call=pump or self, layer=self.layer)
        refusal = await chat_steer.door(chat_id, hand) if hand.sub and not note else None
        if refusal is not None:
            # The person the line acts for may no longer open the chat: these
            # words reach nothing, and the caller hears it.
            if turn_id not in self.cut_turns:
                await self.send({"type": wire.ERROR, "turn": turn_id,
                                 "data": {"message": refusal.sentence, "say": refusal.say}})
            return
        own = pump is not None and not pump.is_done and _active_pumps.get(chat_id) is pump and not note
        if pump is not None and own and turn_id not in self.cut_turns:
            from core.events.common_events import TurnInput
            heard = chat_steer.heard_note(barge_in_chars, self.interrupted_last_turn)
            item = TurnInput(prompt, cli_text=(heard + "\n\n" + prompt) if heard else prompt, spoken=True)
            try:
                steered = await chat_steer.steer_into(pump, hand, item, behind=lambda: self.turns_waiting > 0,
                                                      lane=False)
            except Exception:  # noqa: BLE001  # a steer that failed leaves the words a turn of their own
                logger.warning("WS phone: the steer of turn %s failed", turn_id, exc_info=True)
                steered = False
            if steered:
                self.interrupted_last_turn = False
                qi = input_queue.QueuedInput(queue_id=input_queue.mint_queue_id(), chat_id=chat_id,
                                             author_sub="", item=item)
                self.steer_labels[qi.queue_id] = turn_id
                if not pump.record_steer(qi):
                    # The turn ended as it took the words (their row is
                    # written late): nothing more of it comes to speak, so
                    # their turn ends here.
                    self.steer_labels.pop(qi.queue_id, None)
                    await input_queue.record_steer_late(chat_id, qi, pump)
                    if turn_id not in self.cut_turns:
                        await self.send({"type": wire.DONE, "turn": turn_id, "data": {}})
                return
        self.turns_waiting += 1
        t = background.spawn(self.run_turn(turn_id, prompt, barge_in_chars), name="turn",
                             owner="phone-turns", at_stop=background.CANCEL)
        self.turn_tasks.add(t)
        t.add_done_callback(self.turn_tasks.discard)

    async def on_abort(self, msg: dict) -> None:
        """A talk-over: the caller spoke over the agent's voice, which the
        phone service already stopped. It cuts only the voice: when the frame
        names the open turn, that turn gets its ``done`` at once and nothing
        more of it is sent, and the words that follow carry the note of what
        was heard. No engine abort and no producer cancel: the agent goes on."""
        if self.attach is not None:
            await phone_attach.abort(self.attach, msg)
            return
        turn_id = msg.get("turn")
        if turn_id is None or turn_id != self.open_turn or turn_id in self.cut_turns:
            logger.info("WS abort: turn %s is not the open turn", turn_id)
            return
        self.cut_turns.add(cast("int", turn_id))
        self.interrupted_last_turn = True
        logger.info("WS talk-over: turn %s cut (session=%s)", turn_id, self.session_id)
        await self.send({"type": wire.DONE, "turn": turn_id, "data": {}})

    async def on_call_control_result(self, msg: dict) -> None:
        """The daemon's answer to a call-control request."""
        # The daemon's verdict on a call tool (services/phone/call_control.py).
        data = msg.get("data") or {}
        if self.session_id and not call_control.resolve(
                self.session_id, str(data.get("request_id") or ""), data):
            logger.info("WS call control: unmatched result on session=%s", self.session_id)

    async def teardown(self) -> None:
        """The socket's end: the turns stopped and awaited, the attach ended or
        the tools unbound, every session it started closed, then its chats let
        go and the slots released, an ephemeral caller tree pruned."""
        # Stop in-flight turns before tearing the session down, and wait for
        # them — close_session must not race a producer mid-send_message.
        for producer in list(self.turn_producers.values()):
            if not producer.done():
                producer.cancel()
        for t in list(self.turn_tasks):
            if not t.done():
                t.cancel()
        if self.turn_tasks:
            await asyncio.gather(*self.turn_tasks, return_exceptions=True)
        if self.attach is not None:
            # The chat keeps its session; the call's pump finishes its notes.
            phone_attach.end(self.attach)
        elif self.session_id:
            for sid in self._own_sessions():
                call_control.unbind(sid, self.send)
        # Cleanup session on disconnect: the call's own sessions, never the
        # chat's an attach borrowed. A warm-up that failed before it had a
        # layer still gives back its slot and its caller's scratch tree.
        if self.session_id and self.attach is None:
            own = self._own_sessions()
            try:
                await self._close_own_sessions(own)
            finally:
                # After the closes, so nobody writes into a call's session.
                self._release_chats()
            from core.concurrency import release_chat_slot
            for sid in own:
                release_chat_slot(sid)
            # A caller with no durable identity leaves nothing behind.
            if self.ephemeral_home:
                pruned = await asyncio.to_thread(external_identity.prune_ephemeral, Path(self.ephemeral_home))
                if pruned:
                    logger.info("WS session %s: ephemeral caller tree pruned", self.session_id[:8])
        if self.chat_id and self.attach is None and self.session_id:
            # The wrap-up after the conversation reads the call's rows, so
            # it starts once they are written; it needs neither the session
            # nor the caller's scratch tree.
            background.spawn(_wrap_up(self.chat_id), name=self.chat_id[:8], owner="phone",
                             at_stop=background.FINISH)


async def _wrap_up(chat_id: str) -> None:
    """The call's rows written, its wrap-up (``services/phone/wrapup.py``):
    nothing for a person's own call."""
    from core.events import chat_writer
    from services.phone import wrapup
    await chat_writer.drain(chat_id, timeout=30)
    await wrapup.after_call(chat_id)


# One method per frame the daemon sends; the close frame and an unknown
# type stay with the receive loop.
_PHONE_FRAMES: dict[str, str] = {
    wire.PHONE_IN_WARMUP: "on_warmup",
    wire.PHONE_IN_CHAT: "on_chat",
    wire.PHONE_IN_ABORT: "on_abort",
    wire.PHONE_IN_CALL_CONTROL_RESULT: "on_call_control_result",
}


async def ws_phone_handler(websocket: WebSocket, key: str = Query(default="")):
    """Persistent WebSocket for phone server communication.

    Protocol (JSON messages):
    Client -> Server:
      {"type": "warmup", "model": "...", "llm_mode": "...", "phone_mode": true}
      {"type": "chat", "prompt": "...", "turn": 3, "barge_in_chars": null}
      {"type": "abort", "turn": 3}
      {"type": "close"}
    Server -> Client (turn-scoped frames echo the chat's "turn"):
      {"type": "warmup_ready", "data": {"session_id": "...", "llm_mode": "..."}}
      {"type": "session", "turn": 3, "data": {"session_id": "..."}}
      {"type": "text", "turn": 3, "data": {"content": "..."}}
      {"type": "tool_start", "turn": 3, "data": {"name": "...", "tool_use_id": "..."}}
      {"type": "tool_end", "turn": 3, "data": {"tool_use_id": "...", "result_preview": "..."}}
      {"type": "done", "turn": 3, "data": {}}
      {"type": "error", "data": {"message": "..."}}   (turn present when turn-scoped)

    Turns run as tasks so the receive loop stays live while streaming:
    "abort" cancels an in-flight turn's producer (barge-in on the Direct
    layer — the direct session pops the un-answered user message so the
    phone server can resend it batched with the caller's new speech), and a
    "chat" that arrives while a previous turn is still draining queues
    behind the layer's per-session lock instead of jamming the socket.
    """
    # Auth: master key via Authorization: Bearer header ONLY — query params
    # are written to access logs, so the legacy ``?key=`` fallback would
    # deposit the master key there (dropped for the first public release;
    # the shipped daemon has sent the header for many versions).
    auth_header = websocket.headers.get("authorization", "")
    bearer = auth_header[7:] if auth_header.lower().startswith("bearer ") else ""
    if key:
        logger.warning("phone WS: ignoring legacy ?key= query auth — use the Authorization header")
    if not config.is_master_key(bearer):
        await websocket.close(code=4001, reason="Invalid API key")
        return

    await websocket.accept()
    logger.info("WebSocket phone connection accepted")

    call = _PhoneCall(websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await call.send({"type": wire.ERROR, "data": {"message": "Invalid JSON"}})
                continue

            msg_type = msg.get("type", "")

            # A frame whose type is not a string (a list) answers "Unknown
            # message type": the table never sees it (an unhashable key would
            # raise on the lookup).
            if isinstance(msg_type, str) and msg_type in _PHONE_FRAMES:
                await getattr(call, _PHONE_FRAMES[msg_type])(msg)
            elif msg_type == wire.PHONE_IN_CLOSE:
                logger.info("WS close requested: session=%s", call.session_id)
                break
            else:
                await call.send({
                    "type": wire.ERROR,
                    "data": {"message": f"Unknown message type: {msg_type}"},
                })

    except (WebSocketDisconnect, ConnectionClosed):
        logger.info("WebSocket disconnected: session=%s", call.session_id)
    except Exception as e:
        logger.exception("WebSocket error: %s", e)
    finally:
        await call.teardown()
