"""WebSocket dashboard endpoint — the persistent connection behind the dashboard UI.

Registered by app.py as @app.websocket("/ws/dashboard").

One WebSocket = one ``DashboardConnection`` instance: the connection's shared
state (socket, user, viewed session/chat ids, queues, ``_send``) lives as
attributes, and the handlers (warmup, chat turns, resume, permission
responses, PTY viewers, server notifications, ...) are its methods. The
socket allows exactly one reader, so ``run()`` remains the single dispatch
coroutine, multiplexing client messages / server notifications / the pump
poll. Behavior is pinned by the characterization suites
(``tests/session/test_ws_dashboard_*``): frame sequences must not change
without an explicit, justified assertion update. The closure-free helpers
live in ``dashboard_photos``, ``dashboard_chat_state``,
``dashboard_session_rules`` and ``dashboard_socket_life``; this module
re-exports them (several are imported from this path).
"""

import asyncio
import collections
import contextlib
import json
import logging
import time
import uuid

from fastapi import WebSocket, WebSocketDisconnect

from auth import roles
from auth.providers import (
    acting_role_of,
    auth_gate,
    session_cookie_current,
    session_cookie_name,
    validate_session_jwt,
)
from core import placement
from core.background import CANCEL, FINISH, spawn
from core.events.input_queue import _connections_by_user, arm_for_author
from services.notifications import notification_manager
from storage import database as task_store
from storage.automation import notification_store
from ws import dashboard_bind, wire_events as wire
from ws.dashboard_chat_state import (  # noqa: F401
    _CHAT_PAGE,
    STALE_TURN_SECS,
    _build_chat_restore,
    chat_process_alive,
    task_run_active,
    task_run_active_async,
)
from ws.dashboard_photos import (  # noqa: F401
    _save_base64_image,
)
from ws.dashboard_session_rules import (  # noqa: F401
    NotTheirsToStart,
    _model_allowed_for_path,
    _resolve_session_interactive,
    _resume_username_for_chat,
    _rewarm_chat_allowed,
    _role_and_layer,
    _SpawnResult,
)
from ws.dashboard_socket_life import (  # noqa: F401
    WS_CLOSE_GATE,
    WS_CLOSE_ORIGIN,
    WS_CLOSE_SESSION,
    _dashboard_origin_ok,
    _extract_server_kicks,
    _warn_refused_origin,
    register_offboarding,
    revalidate_user,
)
from ws.socket_gone import GONE, GONE_WHILE_OPENING, closed_socket_error

# A dashboard socket outlives a single request; re-validate its session +
# re-read the user's role/agents at most this often, on client activity and
# on the connection's own tick, so a change of standing takes effect within
# the window on an idle socket too.
_AUTHZ_REVALIDATE_S = 60


from core import drain
from core.events.common_events import TurnInput
from core.events.stream_pump import (
    _active_pumps,
)
from core.execution_layer import ExecutionLayer
from core.remote import install_registry
from core.session import session_kind, visibility as _vis, warmup_registry
from core.session.session_manager import layer_for_chat
from core.session.session_state import (
    _dashboard_notify_queues,
)

logger = logging.getLogger("otodock")


async def ws_dashboard_handler(websocket: WebSocket):
    """Persistent WebSocket for dashboard chat interface.

    Auth: the Origin rule (``_dashboard_origin_ok``), then the JWT from the
    session cookie, validated here before anything is accepted or allocated;
    a session held by the forced password change or 2FA enrolment is closed
    with 4403. Everything after auth lives on ``DashboardConnection``: one
    instance == one socket == one invocation.
    """
    if not _dashboard_origin_ok(websocket):
        _warn_refused_origin(websocket)
        await websocket.close(code=WS_CLOSE_ORIGIN, reason="Origin not allowed")
        return

    session_cookie = websocket.cookies.get(session_cookie_name())
    if not session_cookie:
        await websocket.close(code=WS_CLOSE_SESSION, reason="No session cookie")
        return

    payload = validate_session_jwt(session_cookie)
    if not payload:
        await websocket.close(code=WS_CLOSE_SESSION, reason="Invalid or expired session")
        return

    user_sub = payload["sub"]
    # Connect-path store reads run off the loop (run_db): after a stall or a
    # proxy restart EVERY dashboard reconnects at once, and a synchronous
    # read here per socket would serialize the storm on the loop thread.
    from storage.pg import run_db

    def _connect_job():
        row = task_store.get_user(user_sub)
        return row, auth_gate(row)

    user, gate = await run_db(_connect_job)
    if not user:
        await websocket.close(code=WS_CLOSE_SESSION, reason="User not found")
        return
    if not session_cookie_current(user, payload):
        await websocket.close(code=WS_CLOSE_SESSION, reason="Invalid or expired session")
        return
    if gate:
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_GATE, reason=gate)
        return

    conn = DashboardConnection(websocket, user_sub=user_sub, user=user)
    await conn.run()


# The controller mixins import helpers back from this module, so they are
# imported AFTER those helpers are defined (safe intra-unit cycle).
from ws.dashboard_chat import ChatController
from ws.dashboard_dispatch import ClientMessageDispatcher
from ws.dashboard_prompts import PromptController
from ws.dashboard_pty import PtyViewerController
from ws.dashboard_server_events import (
    ServerNotificationController,
)
from ws.dashboard_warmup import WarmupController


class DashboardConnection(
    WarmupController, ChatController, PtyViewerController,
    ServerNotificationController, ClientMessageDispatcher, PromptController,
):
    """One dashboard WebSocket connection: state + handlers.

    The former ``ws_dashboard_handler`` closures are methods; the shared
    connection state they captured (socket, user, viewed session/chat ids,
    queues, ``_send``) lives as attributes. ``run()`` is the single socket
    reader: it accepts, registers the notify queue, then multiplexes client
    messages / server notifications / the pump poll exactly as before.

    The wire — every frame this socket sends and every message it accepts,
    with their payloads — is catalogued once in ``ws/wire_events.py``
    (``FRAMES``, the payload TypedDicts, ``INBOUND``); the dashboard's mirror
    is ``dashboard/src/api/wireEvents.ts``.
    """

    # The gate that holds this person's browser session, found at the
    # periodic revalidation ("" = none): the socket then closes 4403.
    _held_gate = ""
    # The periodic revalidation closed the socket (4001 or 4403): nothing
    # more is read or dispatched on it.
    _closed_by_revalidation = False
    # The viewed chat may be opened but not driven by this user (set at every
    # resume and warmup): no notify-queue registration, no session zone.
    _view_only = False

    @property
    def session_id(self) -> str | None:
        """The session this socket drives: the one it adopted on the chat it
        is on, else none. Every frame that acts on a session reads it here
        (a send, a mode or model pick, a card's answer, Stop, compaction,
        Implement, a terminal's keys), so none reaches the session of a chat
        the socket left, whatever put the socket on another chat."""
        held = self.__dict__.get("_session")
        return held[1] if held and held[0] == self.__dict__.get("chat_id") else None

    @session_id.setter
    def session_id(self, session_id: str | None) -> None:
        self._session = (self.__dict__.get("chat_id"), session_id) if session_id else None

    def __init__(self, websocket: WebSocket, *, user_sub: str, user: dict):
        self.websocket = websocket
        self.user_sub = user_sub
        self.user = user
        # Client messages a loop received but left unprocessed (it ended with
        # them in hand); read before the socket (_receive_client_text).
        self._client_pushback: collections.deque[str] = collections.deque()
        # Set once the revalidation closed the socket: every read of the
        # socket, in either loop, ends as a disconnect from then on.
        self._ended = asyncio.Event()
        # Wakes the ticker early (revalidate_user).
        self._recheck_wake = asyncio.Event()
        self._ticker: asyncio.Task | None = None

    async def run(self) -> None:
        from storage.pg import run_db

        self.agent_roles = await run_db(task_store.get_user_agent_roles, self.user_sub)
        self.user_agents = list(self.agent_roles.keys())
        self.user_role = self.user["role"]
        self._last_authz_check = time.time()

        try:
            await self.websocket.accept()
        except GONE_WHILE_OPENING as e:
            # The page left during the handshake (a reload): nothing is
            # registered yet, so there is nothing to clean up.
            logger.info("WebSocket dashboard: the client left during the handshake (%s)",
                        type(e).__name__)
            return
        logger.info("WebSocket dashboard connection accepted for user=%s", self.user_sub)

        self.chat_id: str | None = None
        self.session_id = None
        self.agent_name: str = ""
        # The plan's implement message a closed pump queue or a dead session
        # left for this connection's next turn on its chat (a typed message
        # waits in the chat's own queue, core/events/input_queue.py).
        self.implement_queue: list[TurnInput] = []
        self.artifact_queue: list[dict] = []  # queued display_ui backchannel interactions
        self.streaming = False
        self.deferred_model: str = ""  # model change before session exists
        self.deferred_mode: str = ""   # mode change before session exists
        # The chat a deferred pick was made for: the chat the frame named,
        # or "" on the new-chat page (the chat the warmup mints). A pick
        # applies only to its own chat's session.
        self.deferred_for: str = ""
        self.implementing_plan: str = ""  # filename of plan being implemented (set on accept, cleared on done)
        self.chat_plan_filename: str = ""  # reused across pumps so edits update same plan
        # Chat for which _handle_resume_chat promised a pump attach ("active pump
        # found … will attach") and therefore sent TRUNCATED history (rows with id past
        # the pump's _db_msg_cutoff_id withheld as in-flight). If the pump finishes in the
        # gap before _enter_pump_loop attaches, the client would keep that
        # truncated view forever (no live_state/done ever arrives) — the loop
        # re-sends fresh history instead. Cleared on attach (promise kept) and at
        # the start of every resume.
        self.promised_pump_chat: str | None = None
        self.told_of_work: object = None  # whose work a send would end, told once (dashboard_turn_lock, chat_steer)
        self._pre_warmed_sid: str | None = None   # session_id of pre-warmed session (no chat yet)
        self._pre_warmed_agent: str | None = None  # agent name of pre-warmed session
        self._pre_warmed_exec_path: str = ""      # execution path of pre-warmed session
        self._pre_warmed_model: str = ""          # model the pre-warmed session was spawned with
        self._pre_warmed_role: str = ""           # per-agent role at pre-warm time — invalidates if user reassigns role
        self._pre_warmed_place: str = ""          # the page's place pick it was made for ("" = the default)
        self._pre_warmed_at: float = 0.0          # monotonic pre-warm time — logged as the reuse delta
        # Background task handle for an in-flight pre_warmup. Kept so resume_chat
        # / warmup / future pre_warmups can interact correctly even though
        # pre_warmup itself runs off the WS dispatcher loop (so a 5–10s remote
        # session start doesn't stall the dashboard's next click).
        self._pre_warmup_task: asyncio.Task | None = None
        # Handle for the BACKGROUNDED session spawn from a
        # warmup-on-send. The slow start_session runs off the WS loop so the
        # connection stays responsive (chat-switch / abort during the spawn).
        # Cancelled on abort-during-spawn (user hit stop). NOT cancelled on WS
        # close — instead `_ws_gone` flips and the spawn finishes + runs its first
        # turn HEADLESS so it still lands in the DB (preserves the
        # refresh-during-spawn durability).
        self._warmup_task: asyncio.Task | None = None
        # The chat the backgrounded spawn brought up, until its kick is taken
        # (or none comes): a Stop on it is this socket's own warmup's (the
        # kick skipped, every author's sends back); on any other chat getting
        # ready this socket is a joined page.
        self._warmup_chat_id: str | None = None
        self._ws_gone: bool = False
        # Abort-during-spawn. Cancelling a half-started CLI/satellite
        # process can't reliably stop it (codex/claude keep running and then answer
        # the server-kicked first turn), so instead we record the chat whose
        # in-flight warmup the user aborted. _spawn_tail (and the _server_kick
        # handler, for the just-finished-spawn race) then kill the spawned session +
        # suppress the first turn. Reset at the start of each _do_warmup.
        self._warmup_abort_chat: str | None = None
        self.layer: ExecutionLayer | None = None   # resolved on warmup, used by producer + handlers
        self.session_execution_target: str = placement.LOCAL    # surfaced in warmup_ready for badge rendering
        # non-None when the target differs from intent, or explains a placement
        # below the owner tier (all-roles-on-admin-remote)
        self.session_fallback_reason: str | None = None
        self._attached_warmups: set[str] = set()  # chat_ids this WS is attached to in warmup_registry
        # Tracks whether _handle_warmup is currently mid-flight. When True, a
        # mode_change / model_change that arrives still goes through the existing
        # "no session yet → set deferred" path; the _handle_warmup finally block
        # then re-applies the deferred value to the freshly-created session if
        # it's alive. Closes the bug where a mode_change consumed after warmup
        # started but before session_id assignment was silently dropped.
        self._warmup_in_flight: bool = False

        # Serialize all sends on this socket. Interactive PTY output fans out as many
        # concurrent tasks (one per output chunk) that each call _send; without this
        # lock those would interleave/clobber websocket.send_json. Sends are fast, so
        # this is cheap and also hardens the existing pump/heartbeat senders.
        self._send_lock = asyncio.Lock()

        # --- Interactive (PTY) viewer attach -------------------------------------
        # A connection views at most ONE interactive session at a time; attaching a
        # new one (or a chat-switch) detaches the prior. The terminal OUTLIVES the
        # WS — detach removes this socket's output listener, it does NOT kill the
        # session (reconnect replays the scrollback ring).
        self._pty_viewer_sid: str | None = None
        self._pty_listener = None  # the bound bytes->WS listener registered on the session
        self._pty_outbox = None    # the viewer's bounded output outbox (dashboard_pty)
        # The task chat's deltas (dashboard_chat_resume): whether this client
        # declared `history_deltas`, and the floors of the last history it got
        # for the viewed chat, (chat id, {chat id: highest row id carried}).
        self._history_deltas = False
        self._history_floors: tuple[str, dict[str, int]] | None = None

        # Pending control requests to send after streaming turn completes
        self.pending_control_requests: list[dashboard_bind.ControlRequest] = []

        # Notification queue for this WS connection — register immediately
        # so notifications can be delivered even before warmup/chat selection.
        # Each WS connection gets its own UUID so the multi-connection routing in
        # notification_manager can track per-tab/device visibility + platform.
        self.notify_queue = notification_manager.NotifyQueue()
        # Live-app frames (push, state, open) have their own queue: it is
        # drained inside a streaming turn too, where the notify queue waits.
        self.live_queue = notification_manager.LiveQueue()
        self.notify_connection_id = str(uuid.uuid4())
        notification_manager.register_user_connection(
            self.user_sub, self.notify_connection_id, self.notify_queue, platform="web",
            live_queue=self.live_queue, agents=self.user_agents,
            every_agent=roles.is_admin(self.user_role),
        )
        try:
            # Send initial unread count so bell badge shows immediately
            _initial_count = await run_db(notification_store.get_unread_count, self.user_sub)
            await self.websocket.send_json({"type": wire.NOTIFICATION_COUNT, "count": _initial_count})

            await self._replay_connect_state()

            # Which build the server serves — LAST of the connect-time frames on
            # purpose: a page that is stale reloads on receipt, i.e. closes this
            # socket, and the frames above have all been sent by then (a close
            # earlier is a disconnect the ``try`` ends like any other). Every
            # deploy restarts the proxy, so every client reconnects and sees
            # this.
            # Registered for a re-check on demand and ticking only from here: the
            # ``finally`` below is what unregisters and cancels them, so a connect
            # phase that raises above leaves neither behind (the send below
            # cannot raise).
            _connections_by_user.setdefault(self.user_sub, set()).add(self)
            arm_for_author(self.user_sub)
            self._ticker = spawn(self._revalidation_ticker(), name="ticker", owner="dashboard-ticker",
                                 at_stop=CANCEL)
            try:
                await self.websocket.send_json(self._server_info_frame())
            except Exception:
                logger.exception("server_info on connect failed")

            ws_closing = False
            while not ws_closing:
                # Multiplex: wait for client message, server notification, or task pump poll
                recv_task = asyncio.create_task(self._receive_client_text())
                notify_task = asyncio.create_task(self.notify_queue.get())
                live_task = asyncio.create_task(self.live_queue.get())

                wait_tasks: set[asyncio.Task] = {recv_task, notify_task, live_task}
                # Periodic poll for a pump that APPEARS on the viewed chat while the
                # socket is idle between turns — so resume mid-turn shows live
                # generation. Covers task/meeting turns AND a regular
                # chat's server-kicked first turn or a bg-nudge review turn that
                # starts after the user reconnected. _task_pump_poll re-attaches a
                # healthy pump and (via _handle_resume_chat) reaps a wedged one.
                poll_task: asyncio.Task | None = None
                if self.chat_id and not self.streaming:
                    poll_task = asyncio.create_task(asyncio.sleep(3))
                    wait_tasks.add(poll_task)

                done, pending = await asyncio.wait(
                    wait_tasks, return_when=asyncio.FIRST_COMPLETED,
                )
                done = await self._collect_late_results(done, pending)

                for t in done:
                    if t is recv_task:
                        verdict = await self._on_client_text(t)
                        if verdict is not None:
                            ws_closing = True
                            if verdict == "now":
                                break
                    elif t is notify_task:
                        notification = t.result()
                        if self.notify_queue.stale:
                            notification = await self._resync_chat_status(notification)
                        if notification is not None:
                            await self._handle_server_notification(notification)
                    elif t is live_task:
                        await self._send(t.result())
                        await self._drain_live_queue()
                    elif t is poll_task:
                        await self._task_pump_poll()

        except GONE:
            logger.info("WebSocket dashboard disconnected: session=%s, chat=%s", self.session_id, self.chat_id)
        except RuntimeError as e:
            # Starlette throws RuntimeError("WebSocket is not connected. Need
            # to call 'accept' first.") when ``receive_text`` (or send_json)
            # runs on a socket whose state already flipped to DISCONNECTED.
            # This happens when the browser closes the WS in the small window
            # between ``websocket.accept()`` returning and the next receive —
            # common during page reload, multi-tab fanout, or our own
            # pre_warmup-then-warmup back-to-back dance. It is semantically
            # the same as ``WebSocketDisconnect`` (the connection is gone;
            # uvloop's closed transport raises one too, ``ws.socket_gone``)
            # and must not crash the handler: an unhandled exception here
            # leaks the satellite-side session that warmup already spawned,
            # which then orphans any subsequent message the user sends on
            # what their browser still thinks is a live socket.
            if closed_socket_error(e):
                logger.info(
                    "WebSocket dashboard disconnected (mid-receive): "
                    "session=%s, chat=%s",
                    self.session_id, self.chat_id
                )
            else:
                logger.exception("WebSocket dashboard error: %s", e)
        except Exception as e:
            logger.exception("WebSocket dashboard error: %s", e)
        finally:
            self._ended.set()
            if self._ticker is not None:
                self._ticker.cancel()
            # What waited for a turn's end is owed to its session.
            dashboard_bind.leave_requests(self)
            conns = _connections_by_user.get(self.user_sub)
            if conns is not None:
                conns.discard(self)
                if not conns:
                    _connections_by_user.pop(self.user_sub, None)
            # Mark the connection gone so a still-running
            # backgrounded warmup spawn (_warmup_task) drives its first turn HEADLESS
            # instead of enqueuing a _server_kick to this (now-dead) notify queue —
            # the spawn + first turn stay durable across a refresh/navigate during
            # the spawn window. We deliberately do NOT cancel _warmup_task here
            # (unlike _pre_warmup_task): it owns a real chat's first turn.
            self._ws_gone = True
            await self._rescue_queued_kicks()
            # A typed message this connection queued stays in its chat's
            # queue, delivered as its author at that chat's next turn; the
            # interactions go (an app's interaction replayed later could act
            # on state that moved on).
            self.artifact_queue.clear()
            self.implement_queue.clear()
            # Cancel any background pre_warmup task so it doesn't keep mutating
            # this WS handler's closure (and writing to _pre_warmed_* slots) after
            # the connection is gone. We await briefly so an in-progress
            # start_session can roll back its concurrency-slot acquisition.
            if self._pre_warmup_task and not self._pre_warmup_task.done():
                self._pre_warmup_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._pre_warmup_task
            # Detach from any in-flight warmups this WS was listening to so the
            # registry stops fanning future events to a closed socket. The
            # warmup itself keeps running and will emit through any other
            # listener attached (e.g. a reconnected WS via resume_chat).
            for _wcid in list(self._attached_warmups):
                await warmup_registry.detach_listener(_wcid, self._send)
            self._attached_warmups.clear()
            # Detach any interactive PTY viewer: removes this socket's output
            # listener only — the terminal keeps running (reconnect replays the
            # scrollback ring; the idle reaper reclaims it if never re-viewed).
            self._detach_pty_viewer()
            # Install events need no per-connection detach: they are delivered via
            # the per-user broadcaster, and notification_manager.unregister_user_connection
            # below removes this connection from that fan-out cleanly.
            self._unregister_notify_queue()
            notification_manager.unregister_user_connection(self.user_sub, self.notify_connection_id)
            await self._close_orphan_prewarm()
            # No release for self.session_id: its process outlives the socket,
            # so its reservation does too. The path that ends the session
            # releases it (layer close, reapers, the reconciler backstop).
            logger.info("WS dashboard cleanup: session=%s, chat=%s", self.session_id, self.chat_id)


    async def _replay_connect_state(self) -> None:
        """The connect-time catch-up, in order: the in-flight MCP installs,
        the workspace transfers, the satellite updates, the chats streaming
        now."""
        from storage.pg import run_db
        # Replay in-flight MCP-install progress this user participates in, so a tab
        # opened (or transparently reconnected) mid-install renders the bar at the
        # current state instead of waiting for the next live event. Live events
        # arrive via the per-user broadcaster (push_install_event); this catches up
        # on what already fired. History is pushed into notify_queue so the drain
        # loop forwards each event like any other install event (idempotent on the
        # frontend if a live event overlaps). Scope to installs this user is a
        # participant of — exactly the broadcaster's recipient set, so a viewer on
        # an admin-shared machine catches up while unrelated users never do.
        try:
            for _inst in install_registry.snapshot_inflight():
                if self.user_sub not in _inst.participants:
                    continue
                for _ev in list(_inst.event_history):
                    try:
                        self.notify_queue.put_nowait(_ev)
                    except asyncio.QueueFull:
                        break
        except Exception:
            logger.exception("install replay-on-connect failed")

        # Workspace transfer progress replay (Feature E): one authoritative
        # ``transfer_state`` snapshot per in-flight/lingering item this user
        # may see — a tab opened mid-transfer renders current progress
        # immediately. Recipient set was resolved at item creation with the
        # same per-user isolation the fan-out itself applies.
        try:
            from core.remote import transfer_registry
            for _t in transfer_registry.snapshot_inflight():
                if self.user_sub not in _t.recipients:
                    continue
                try:
                    self.notify_queue.put_nowait(transfer_registry.snapshot_event(_t))
                except asyncio.QueueFull:
                    break
        except Exception:
            logger.exception("transfer replay-on-connect failed")

        # Reconcile satellite-update banners on (re)connect. `satellite_updating` /
        # `satellite_updated` are transient per-connection broadcasts, so a dashboard
        # briefly disconnected while its satellite restarts (common on a proxy restart:
        # both drop, the satellite reconnects on the new version while the dashboard is
        # still reconnecting) misses the `satellite_updated` → a stale "updating" banner
        # sticks until a page refresh. Send the authoritative in-flight set so the
        # frontend dismisses banners whose update already finished + shows any it missed.
        try:
            from ws import satellite as _satellite_ws
            await self.websocket.send_json({
                "type": wire.SATELLITE_UPDATE_SYNC,
                "inflight": await run_db(
                    _satellite_ws.inflight_pushed_updates_for_user, self.user_sub,
                ),
            })
        except Exception:
            logger.exception("satellite-update reconcile-on-connect failed")

        # Authoritative "these chats are streaming right now" snapshot, so the
        # sidebar live-dots are RE-DERIVABLE instead of purely event-driven: a
        # chat that started or finished while this client was disconnected has
        # no chat_status frame to correct it — the frontend reconciles its
        # per-chat store against this set (clears stale dots, lights missed
        # ones). Pump turns + interactive PTY turns, filtered to what this
        # viewer may see (own chats + shared-only chats of accessible agents).
        try:
            await self.websocket.send_json(await self._chat_status_snapshot_frame())
        except Exception:
            logger.exception("chat-status snapshot on connect failed")


    async def _on_client_text(self, task: asyncio.Task) -> str | None:
        """One client message: decoded, the session re-validated, dispatched.
        Answers None to go on, "close" to end the socket after this round's
        other tasks, "now" to end it before them (the session no longer
        holds)."""
        try:
            raw = task.result()
        except RuntimeError:
            # Starlette raises 'Cannot call "receive" once a
            # disconnect message has been received' when the
            # disconnect landed on a receive task that a previous
            # iteration cancelled/consumed (browser refresh
            # mid-multiplex). Same close as a clean disconnect —
            # without the ERROR traceback noise.
            raise WebSocketDisconnect(code=1006) from None
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            await self._send_error("Invalid JSON")
            return None
        # A client message must be a JSON object — a list/scalar
        # would make the handlers' `.get(...)`/`msg["..."]` raise
        # and tear down the socket. Reject cleanly instead.
        if not isinstance(msg, dict):
            await self._send_error("Invalid message")
            return None
        msg = wire.client_frame(msg)
        # Periodically re-validate the session + refresh role
        # (demotion / a sign-out / expiry) before
        # acting on a client message on this long-lived socket.
        if not await self._session_still_holds():
            return "now"
        try:
            result = await self._dispatch_client_message(msg)
        except RuntimeError as e:
            # `config.resolve_agent_model` raises RuntimeError when
            # no enabled model exists for the agent (fresh install
            # before admin configures a model). Surface as a WS
            # error so the user sees the actionable message instead
            # of a silent WS close.
            said = str(e)
            if isinstance(e, placement.PlacementRefused):
                logger.info("WS dashboard: a start was refused: %s", e)
                if isinstance(e, placement.NoComputeMachine) and drain.holding():
                    # A new chat's start under a hold (the start still waits
                    # for the compute machine, an update or a backup stopped
                    # it): the hold's own line, as every other door says it.
                    said = drain.refusal(wire.PLATFORM_UPDATING)
            else:
                logger.warning("WS dashboard model resolution failed: %s", e)
            await self._send_error(said)
            result = None
        if result == "close" or self._closed_by_revalidation:
            return "close"
        return None


    async def _close_orphan_prewarm(self) -> None:
        """A pre-warmed session nobody claimed closes with the socket, ours
        only while the registry still holds it."""
        # Clean up orphaned pre-warmed session (user left without sending a message)
        if self._pre_warmed_sid:
            orphan_sid = self._pre_warmed_sid
            orphan_exec_path = self._pre_warmed_exec_path
            self._pre_warmed_sid = None
            self._pre_warmed_agent = None
            self._pre_warmed_exec_path = ""
            self._pre_warmed_model = ""
            self._pre_warmed_role = ""
            self._pre_warmed_place = ""
            # Ours to close only while the registry still holds it (another
            # tab may have claimed it; the reaper closes what it took).
            from core.session import prewarm_session_registry as _prewarm
            if await _prewarm.claim(orphan_sid):
                try:
                    from core.session.session_manager import (
                        layer_for_prewarm,
                        release_unheld,
                    )
                    orphan_layer = layer_for_prewarm(orphan_sid, orphan_exec_path)
                    if orphan_layer:
                        await orphan_layer.close_session(orphan_sid)
                    else:
                        release_unheld(orphan_sid)
                    logger.info("WS dashboard: closed orphaned pre-warmed session %s", orphan_sid[:8])
                except Exception:  # noqa: BLE001  # closing an orphaned pre-warmed session nobody will use
                    pass
                from core.concurrency import release_chat_slot
                release_chat_slot(orphan_sid)


    async def _send(self, data: dict):
        try:
            async with self._send_lock:
                await self.websocket.send_json(data)
        except Exception:  # noqa: BLE001  # the ASGI server's send raises by implementation once the socket is gone
            pass

    async def _send_text(self, text: str) -> bool:
        """A frame already encoded (a history, encoded off the loop), under
        the same lock as ``_send``. True when it went out."""
        try:
            async with self._send_lock:
                await self.websocket.send_text(text)
            return True
        except Exception:  # noqa: BLE001  # the ASGI server's send raises by implementation once the socket is gone
            return False

    async def _rescue_queued_kicks(self) -> None:
        """Close-rescue: rescue kicks that were ALREADY enqueued — they waited
        behind the viewed chat's turn (the main loop drains only between
        turns) and would die with this per-connection queue. The caller sets
        ``_ws_gone`` right before, and _spawn_tail's check+enqueue is likewise
        atomic on the loop, so a kick either lands here or sees _ws_gone and
        goes headless in _spawn_tail — no gap. Honors the same
        abort-during-spawn guard as the main-loop drain, and a socket the
        revalidation closed runs none of them (its person no longer holds the
        sign-in or the chat); turns run as fire-and-forget tasks so
        connection cleanup isn't delayed."""
        for _kick in await _extract_server_kicks(self.notify_queue,
                                                 kept_for=self._kept_item_for):
            _kcid = _kick.get("chat_id", "")
            _ksid = _kick.get("session_id")
            if self._warmup_abort_chat == _kcid or self._closed_by_revalidation:
                if self._warmup_abort_chat == _kcid:
                    self._warmup_abort_chat = None
                _k_layer = await self._resolve_layer_for_chat_async(_kcid)
                if _k_layer and _ksid:
                    try:
                        await _k_layer.abort(_ksid)
                    except Exception:  # noqa: BLE001  # an abort during teardown: the chat is being released anyway
                        logger.warning(
                            "close-rescue: abort teardown failed for chat=%s", _kcid[:8]
                        )
                # No first turn: what a teammate sent while it got ready goes
                # out on its own.
                from core.events import input_queue
                input_queue.first_turn_not_run(_kcid)
                continue
            logger.info(
                "close-rescue: WS died with a queued server kick — running "
                "first turn headless for chat=%s", _kcid[:8]
            )
            spawn(self._run_kick_headless(
                _kcid, _ksid, _kick.get("text", ""),
                _kick.get("images", []), _kick.get("files", []),
                force_headless=True,
            ), name="run_kick_headless", owner="dashboard", at_stop=FINISH)

    async def _receive_client_text(self) -> str:
        """The next client message: one a loop handed back first, else the
        socket's next. Once the revalidation ended the connection the read
        raises a disconnect instead, a message already in hand included, so
        either loop unwinds through its own cleanup."""
        if self._ended.is_set():
            raise WebSocketDisconnect(code=1000)
        if self._client_pushback:
            return self._client_pushback.popleft()
        recv = asyncio.create_task(self.websocket.receive_text())
        ended = asyncio.create_task(self._ended.wait())
        try:
            done, _ = await asyncio.wait({recv, ended}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            # The loops cancel a pending read: a message the read already
            # took is handed to the next read, never lost.
            ended.cancel()
            if recv.done() and not recv.cancelled() and recv.exception() is None:
                self._client_pushback.appendleft(recv.result())
            else:
                recv.cancel()
            raise
        ended.cancel()
        if recv in done and not self._ended.is_set():
            return recv.result()
        recv.cancel()
        await asyncio.gather(recv, return_exceptions=True)
        raise WebSocketDisconnect(code=1000)

    async def _revalidation_ticker(self) -> None:
        """The connection's own clock for the throttled revalidation: it runs
        when a minute has passed since the last check whether or not a
        client message arrives, and at once when woken."""
        while not self._ended.is_set():
            wait = max(1.0, self._last_authz_check + _AUTHZ_REVALIDATE_S - time.time())
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._recheck_wake.wait(), timeout=wait)
            self._recheck_wake.clear()
            if self._ended.is_set():
                return
            try:
                await self._session_still_holds()
            except Exception:
                logger.exception("WS dashboard: the revalidation tick failed for user=%s",
                                 self.user_sub)

    @staticmethod
    async def _collect_late_results(done: set, pending: set) -> set:
        """Cancel ``pending`` all at once, await them together, and add the
        ones that completed meanwhile to ``done``: cancelling and awaiting
        one by one lost a result (a client message, a server kick, a live
        frame) that landed while an earlier sibling was being awaited."""
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        late = {t for t in pending if t.done() and not t.cancelled()}
        return set(done) | late

    async def _drain_live_queue(self) -> None:
        """Forward every waiting live-app frame.
        Called between turns by the multiplex and inside a streaming turn
        by the pump loop, so a push reaches the screen while the agent's
        own turn runs."""
        while True:
            frame = self.live_queue.get_nowait()
            if frame is None:
                return
            await self._send(frame)

    @staticmethod
    def _server_info_frame() -> dict:
        import config
        from static_assets import dashboard_build_id

        return {
            "type": wire.SERVER_INFO,
            "build_id": dashboard_build_id(),
            "version": config.PINNED_OTODOCK_VERSION or "",
            # New work is held for an update (``core.drain``): the page says
            # so. The key is there only while it holds.
            **({"updating": True} if drain.holding() else {}),
        }

    async def _pong(self) -> None:
        """The reply to a client ``ping`` — from BOTH the idle dispatcher and
        the chat-stream pump loop, so the build id reaches a page during a
        turn too (a dashboard-only rebuild restarts nothing; the pong is the
        only signal a streaming page gets)."""
        from static_assets import dashboard_build_id

        await self._send({"type": wire.PONG, "build_id": dashboard_build_id()})

    async def _send_error(self, msg: str):
        await self._send({"type": wire.ERROR, "message": msg})

    def _can_access_agent(self, name: str) -> bool:
        return roles.is_admin(self.user_role) or name in self.user_agents

    async def _session_still_holds(self) -> bool:
        """The throttled connection revalidation, run before a client message
        is acted on, between turns and inside a streaming turn alike: once
        ``_AUTHZ_REVALIDATE_S`` has passed since the last check, the cookie,
        the user row and the gate are read again. False when the socket was
        closed for it: 4001 when the session no longer holds (expired, its
        sign-in ended, a sign out everywhere, the user deleted), 4403 with the gate's name when the forced password
        change or 2FA enrolment now holds the person; False from then on
        whatever the throttle says."""
        if self._closed_by_revalidation:
            return False
        now = time.time()
        if now - self._last_authz_check < _AUTHZ_REVALIDATE_S:
            return True
        self._last_authz_check = now
        if not await asyncio.to_thread(self._revalidate_session):
            self._refuse_further_work()
            await self._send_error("Session expired: please sign in again.")
            with contextlib.suppress(Exception):
                await self.websocket.close(code=WS_CLOSE_SESSION,
                                           reason="Invalid or expired session")
            return False
        self._note_connection_agents()
        if self._held_gate:
            self._refuse_further_work()
            with contextlib.suppress(Exception):
                await self.websocket.close(code=WS_CLOSE_GATE, reason=self._held_gate)
            return False
        if self.chat_id and not await self._viewed_chat_still_open():
            self._refuse_further_work(chat_lost=self.chat_id)
            await self._send_error("You no longer have access to this chat.")
            with contextlib.suppress(Exception):
                await self.websocket.close(code=1000, reason="access changed")
            return False
        return True

    async def _viewed_chat_still_open(self) -> bool:
        """The chat this socket views is still one this person may open
        (the resume's own rule, on the roles just re-read). A chat row that
        is gone is left to the paths that delete it."""
        from storage.pg import run_db
        chat = await run_db(task_store.get_chat, self.chat_id)
        if not chat:
            return True
        from core.session.visibility import can_access_chat
        return bool(await run_db(can_access_chat, self._viewer_context(), chat))

    def _refuse_further_work(self, *, chat_lost: str = "") -> None:
        """The socket is closing for its session: the messages this
        connection queued are dropped (in every chat: the chips clear), and
        for a chat the person lost, every message they queued there, so no
        path that drains them later starts a turn for it, and every later
        read of the socket ends as a disconnect. The person's other
        messages wait: their delivery re-reads the sign-in it runs on."""
        self._closed_by_revalidation = True
        self._ended.set()
        self.implement_queue.clear()
        self.artifact_queue.clear()
        from core.events import input_queue
        spawn(input_queue.drop_where(conn_id=self.notify_connection_id), name="drop",
              owner="socket-refusal", at_stop=FINISH)
        if chat_lost:
            spawn(input_queue.drop_where(author_sub=self.user_sub or "", chat_id=chat_lost),
                  name="drop", owner="socket-refusal", at_stop=FINISH)

    def _note_connection_agents(self) -> None:
        """The agents ``_revalidate_session`` just read, given to the
        connection's registry entry on the loop once its worker thread
        returned: a chat's frames reach this connection only on one of them
        (``connections.for_chat``)."""
        notification_manager.set_connection_agents(
            self.user_sub, self.notify_connection_id, self.user_agents,
            roles.is_admin(self.user_role))

    def _revalidate_session(self) -> bool:
        """Re-check the session cookie and refresh cached role/agents.

        Returns False (→ close the socket) when the session is no longer
        valid: cookie expired, invalid or its sign-in ended, user deleted, or
        the cookie predates the person's token epoch (a sign out
        everywhere). ``_held_gate`` names the forced
        password change or 2FA enrolment when one now holds the person (the
        caller closes 4403). Otherwise refreshes
        ``user_role``/``agent_roles``/``user_agents`` from the DB so a mid-
        connection role or roster change is honored by the view/read gates
        instead of the connect-time snapshot. Throttled by the caller.
        """
        cookie = self.websocket.cookies.get(session_cookie_name())
        payload = validate_session_jwt(cookie) if cookie else None
        if not payload or payload.get("sub") != self.user_sub:
            return False
        user = task_store.get_user(self.user_sub)
        if not user or not session_cookie_current(user, payload):
            return False
        self.user = user
        self.user_role = user["role"]
        self.agent_roles = task_store.get_user_agent_roles(self.user_sub)
        self.user_agents = list(self.agent_roles.keys())
        self._held_gate = auth_gate(user)
        return True

    def _register_notify_queue(self, *, replaces: str | None = ""):
        """Register/update the notification queue for the current session_id.

        ``replaces`` names the session id this registration supersedes — a
        re-warm minted a fresh id for the SAME chat. Its entry is dropped
        (identity-guarded to this connection's queue): dead-session keys
        otherwise accumulate and can misroute the server-kick session lookup
        (session_delivery / hooks pick the stale sid as the "active" one).
        Chat-SWITCH re-registers must NOT pass it — the connection's entries
        for its other, backgrounded chats are load-bearing."""
        if (replaces and replaces != self.session_id
                and _dashboard_notify_queues.get(replaces) is self.notify_queue):
            del _dashboard_notify_queues[replaces]
        if self._view_only:
            # A read-only viewer of this chat is never its session's sink
            # (server kicks, location requests land with the driver).
            return
        if self.session_id:
            _dashboard_notify_queues[self.session_id] = self.notify_queue
            logger.info("WS dashboard: registered notify queue for session=%s (dict_id=%s, len=%s)", self.session_id[:8], id(_dashboard_notify_queues), len(_dashboard_notify_queues))

    def _unregister_notify_queue(self):
        """Remove notification queue for all session_ids pointing to our queue."""
        for sid in list(_dashboard_notify_queues.keys()):
            if _dashboard_notify_queues.get(sid) is self.notify_queue:
                del _dashboard_notify_queues[sid]

    def _resolve_layer_for_chat(self, cid: str) -> "ExecutionLayer | None":
        """Build the execution layer for a chat from its STORED row (agent +
        execution_path + pinned execution_target) — never the connection's
        viewed attributes. Used to drive a server turn on a chat this socket
        isn't viewing. Returns None if the chat is gone or its pinned remote is
        offline (get_execution_layer raises) so the caller defers gracefully.

        Synchronous: three store reads (chat row, role, and — for a remote
        target — the machine row + platform settings inside
        ``get_execution_layer``). Async callers on the loop use
        ``_resolve_layer_for_chat_async`` so the reads run on the DB executor."""
        rec = task_store.get_chat(cid) if cid else None
        if not rec:
            return None
        ag = rec.get("agent") or ""
        role = acting_role_of(self.user_sub, ag, fallback_user=self.user)
        try:
            return layer_for_chat(ag, rec, user_sub=self.user_sub, role=role)
        except Exception as e:  # noqa: BLE001  # a chat whose layer cannot be built is skipped, the socket serves on
            logger.warning("WS dashboard: cannot resolve layer for chat %s: %s", cid, e)
            return None

    async def _resolve_layer_for_chat_async(self, cid: str) -> "ExecutionLayer | None":
        """``_resolve_layer_for_chat`` with every store read on the DB
        executor (one job: row + role + layer construction). The layers are
        process-wide singletons and their constructors bind no loop, so
        building one on a worker thread is safe."""
        from storage.pg import run_db
        return await run_db(self._resolve_layer_for_chat, cid)

    async def _chat_status_snapshot_frame(self) -> dict:
        """The ``chat_status_snapshot`` frame: every streaming chat (pump
        turns and interactive turns) this viewer may see, their rows read in
        ONE batched job (a connect storm of N sockets at M streaming chats
        must cost N reads, not N x M)."""
        from core.session.visibility import is_shared_chat_owner as _is_shared_owner
        from services.delegation import lane_status
        from storage.pg import run_db
        cids = lane_status.working_chat_ids()

        rows = await run_db(task_store.get_chats_by_ids, cids) if cids else {}
        live_ids: list[str] = []
        for cid in cids:
            row = rows.get(cid) or {}
            owner = row.get("user_sub") or ""
            agent = row.get("agent") or ""
            # Mirrors chat_status_targets: a chat that runs as the agent
            # reaches its editor tier; a person's own on an agent they hold.
            if (owner == self.user_sub and self._can_access_agent(agent)) or (
                    (_is_shared_owner(owner) or _vis.is_task_chat_owner(owner))
                    and self._can_access_agent(agent) and (roles.is_admin(
                        self.user_role) or roles.can_edit(self.agent_roles.get(agent)))):
                live_ids.append(cid)
        return {"type": wire.CHAT_STATUS_SNAPSHOT, "chat_ids": live_ids}

    async def _resync_chat_status(self, notification: dict | None) -> dict | None:
        """The notify queue dropped a status frame: the queued ones are
        purged (the dequeued one too, when it is one) and a fresh snapshot
        replaces them. Returns the dequeued item when it still needs its
        handler."""
        self.notify_queue.purge_status()
        try:
            await self._send(await self._chat_status_snapshot_frame())
        except Exception:
            logger.exception("chat-status resync failed")
        if notification is not None and notification.get("type") in (
                wire.CHAT_STATUS, wire.CHAT_READ):
            return None
        return notification

    async def _task_pump_poll(self) -> bool:
        """Check if a new pump appeared (meeting pump or task turn).

        Returns True if a pump was found and the pump loop was entered.
        Called periodically from the main message loop when viewing a
        chat with no active streaming.
        """
        if not self.chat_id or self.streaming:
            return False
        pump = _active_pumps.get(self.chat_id)
        if pump and not pump.is_done:
            # Chat has active pump (meeting or task turn) — re-send history
            # (a delta when the client takes one) + attach
            await self._handle_resume_chat({"chat_id": self.chat_id, "_delta": True})
            await self._enter_pump_loop()
            return True
        if not session_kind.is_task_chat_id(self.chat_id):
            return False
        from storage.pg import run_db
        pump = await run_db(self._find_task_pump)
        if pump and not pump.is_done:
            # Related turn has active pump — re-send history + attach
            await self._handle_resume_chat({"chat_id": self.chat_id, "_delta": True})
            await self._enter_pump_loop()
            return True
        return False
