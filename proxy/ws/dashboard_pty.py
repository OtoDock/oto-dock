"""Interactive (PTY) viewer attach/detach: mirrors a live TUI session to this
socket and forwards its prompts/artifacts/exit.

PtyViewerController is a mixin of ``DashboardConnection`` (ws/dashboard.py) — methods run
with the connection's full attribute state; nothing here is standalone.
Behavior is pinned by tests/session/test_ws_dashboard_*.
"""

import asyncio
import base64
import json
import logging
import time
from collections import deque
from typing import TYPE_CHECKING

import config
from auth import roles
from core.background import spawn
from core.events import chat_writer
from core.events.artifact_events import artifact_event_from_perm_item, for_viewer
from core.events.common_events import TurnInput, photos_not_attached
from core.events.stream_pump import _active_pumps
from core.session import chat_rebuild, interactive_session, visibility as _vis
from services.notifications import notification_manager
from storage import database as task_store
from storage.pg import run_db
from ws import dashboard_bind, wire_events as wire
from ws.dashboard_chat_text import LIVE_TERMINAL_REFUSED, LIVE_TERMINAL_TYPED

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ws.dashboard_host import DashboardHost as _Host
else:
    _Host = object

logger = logging.getLogger("otodock")

# Minimum gap between two ``read_only`` explanations to one socket. A refused
# keystroke must SAY why (a silently dead terminal is the worse failure), but a
# user leaning on a key would otherwise flood the socket with one frame per
# byte.
_READ_ONLY_NOTICE_GAP_S = 2.0
# What a viewer's outbox may hold while its socket is paused (a reader slower
# than the terminal): past it the backlog is dropped and the scrollback is
# replayed once the reader catches up, the same re-render a satellite blip
# gets. Larger than the PTY's scrollback ring, so a reader that keeps up
# never sees a replay.
_PTY_OUTBOX_MAX_BYTES = 1024 * 1024

_OUT_DATA = "data"
_OUT_STATUS = "status"
_OUT_REPLAY = "replay"


class _PtyOutbox:
    """One viewer's PTY stream, bounded and in one order: output chunks, the
    transport's statuses and screen replays share one queue and one drain
    task, so no output lands ahead of a replay that should precede it and a
    status never overtakes a replay queued before it.

    The enqueuers are synchronous: the session's output path calls ``push``
    in the same loop step the scrollback ring recorded the chunk, so a
    replay's snapshot, taken when the drain reaches it, holds every chunk
    queued so far. A replay therefore drops the output queued around it
    (it is all in the snapshot) and a chunk pushed while a replay waits is
    not queued. A held outbox (an attach still sending its first replay)
    queues and drains nothing until ``release``. Past the byte limit the
    queued output is dropped and the screen replayed, then ``reconnected``
    re-syncs the viewer's size."""

    def __init__(self, send, replay, send_status, *,
                 limit: int = _PTY_OUTBOX_MAX_BYTES, held: bool = False) -> None:
        self._send = send
        self._replay = replay
        self._send_status = send_status
        self._limit = limit
        self._items: deque[tuple[str, bytes | str]] = deque()
        self._bytes = 0
        self._held = held
        self._cancelled = False
        # A replay is queued and not yet sent: kept as a flag, since push
        # reads it for every chunk in the session's output path.
        self._replay_queued = False
        self.replays = 0
        self.task: asyncio.Task | None = None

    @property
    def replay_pending(self) -> bool:
        return self._replay_queued

    def push(self, data: bytes) -> None:
        if self._cancelled or self.replay_pending:
            return
        if self._bytes + len(data) > self._limit:
            self.request_replay()
            return
        self._items.append((_OUT_DATA, data))
        self._bytes += len(data)
        self._start()

    def push_status(self, state: str) -> None:
        if self._cancelled:
            return
        self._items.append((_OUT_STATUS, state))
        self._start()

    def request_replay(self) -> None:
        """A reset replay of the screen, then ``reconnected``."""
        if self._cancelled:
            return
        self._drop_queued_output()
        if not self._replay_queued:
            self._replay_queued = True
            self._items.append((_OUT_REPLAY, b""))
            self._items.append((_OUT_STATUS, "reconnected"))
        self._start()

    def release(self) -> None:
        if self._cancelled:
            return
        self._held = False
        self._start()

    def cancel(self) -> None:
        self._cancelled = True
        if self.task is not None and not self.task.done():
            self.task.cancel()
        self._items.clear()
        self._bytes = 0
        self._replay_queued = False

    def _drop_queued_output(self) -> None:
        self._items = deque(item for item in self._items if item[0] != _OUT_DATA)
        self._bytes = 0

    def _start(self) -> None:
        if self._held or self._cancelled or not self._items:
            return
        if self.task is None or self.task.done():
            self.task = asyncio.get_running_loop().create_task(self._drain())

    async def _drain(self) -> None:
        while self._items and not self._cancelled:
            kind, payload = self._items.popleft()
            if kind == _OUT_DATA:
                self._bytes -= len(payload)
                await self._send(payload)
            elif kind == _OUT_STATUS:
                await self._send_status(payload)
            else:
                self._replay_queued = False
                self._drop_queued_output()
                self.replays += 1
                await self._replay()


def _mirror_replay(sess) -> bytes:
    """The scrollback a viewer's reset replay carries, by the attach path's
    rule: the machine's ring holds no terminal query (stripped at feed), and
    it loses its clipboard writes (a replayed copy would overwrite the
    viewer's clipboard)."""
    from core.terminal_queries import strip_clipboard_writes
    return strip_clipboard_writes(sess.pty.scrollback())



class PtyViewerController(_Host):
    """Interactive (PTY) viewer attach/detach: mirrors a live TUI session to
    this socket and forwards its prompts/artifacts/exit."""

    # The connection state this mixin assigns, declared where it assigns it:
    # the type checker reads an attribute a mixin assigns from the mixin
    # first. Annotations only (strings), no class attributes.
    _pty_listener: "Callable[[bytes], Awaitable[None] | None] | None"
    _pty_outbox: "_PtyOutbox | None"
    _pty_viewer_sid: "str | None"

    def _stopped_terminal(self):
        """The terminal a Stop interrupts with no turn attached: the one this
        page shows while it is this chat's and runs, else the chat's live one
        (a revival runs under another id). None while a headless turn runs on
        the chat: that is what is stopped."""
        isess = interactive_session.get(self.session_id) if self.session_id else None
        if isess is not None and isess.alive and isess.chat_id == self.chat_id:
            return isess
        pump = _active_pumps.get(self.chat_id or "")
        if pump is not None and not pump.is_done:
            return None
        return interactive_session.find_live_for_chat(self.chat_id or "")

    async def _may_drive_here(self) -> bool:
        """``_may_drive_terminal`` of every terminal a guard asks on the viewed
        chat: the chat's live one and the one this page shows, ending or not.
        A refusal is already answered."""
        for sess in interactive_session.terminals_to_ask(self.chat_id, self.session_id):
            if not await self._may_drive_terminal(sess):
                return False
        return True

    def _machine_terminal_controls(self) -> bool:
        """A machine's own ``otodock`` terminal controls a terminal a guard of
        the viewed chat asks: its person answers in it."""
        return any(t.otodock_attached
                   for t in interactive_session.terminals_to_ask(self.chat_id, self.session_id))

    async def _send_pty_read_only(self, sess) -> None:
        """Tell this socket its input was refused: the session belongs to
        another user (Shared-only agents put several users on one chat).

        Carries the controller's username so the terminal can name them and
        offer the take-over. Rate-limited per connection."""
        now = time.monotonic()
        last = getattr(self, "_read_only_notice_at", 0.0)
        if now - last < _READ_ONLY_NOTICE_GAP_S:
            return
        self._read_only_notice_at = now
        await self._send({
            "type": wire.PTY_STATUS, "chat_id": sess.chat_id,
            "session_id": sess.session_id, "state": "read_only",
            "controller": sess.username or "",
        })

    async def _handle_pty_takeover(self, msg: dict) -> None:
        """Explicit hand-over of a live interactive session to THIS user.

        A PTY carries live TUI state, so it never changes hands implicitly the
        way a ``-p`` session does — the read-only viewer asks for it. Closing is
        the whole mechanism: the terminal already treats a dead session by
        falling back to the DB view and re-warming with ``--resume`` on the next
        send, and that re-warm binds this user's identity and subscription. A
        take-over that merely re-labelled the controller would leave the running
        process holding the previous user's JWT, role and account.
        """
        sess = interactive_session.get(self.session_id) if self.session_id else None
        if sess is None or not sess.alive or sess.chat_id != msg.get("chat_id"):
            return
        if sess.may_drive(self.user_sub):
            return  # already the controller — nothing to take
        # Closing a colleague's session is driving the chat: a chat that runs
        # as the agent takes the editor tier (the drive gate; the re-warm the
        # take-over leads to is refused below that tier anyway).
        if await self._deny_task_continue(sess.chat_id):
            return
        # A viewer may watch a shared terminal but never drive one. The
        # PER-AGENT role is what governs (a platform member can be an editor on
        # one agent and a viewer on another), read live so a just-revoked role
        # takes effect immediately.
        from auth.providers import acting_role_of
        from storage.pg import run_db
        if not roles.can_write_workspace(await run_db(
            acting_role_of, self.user_sub, sess.agent_name, fallback_user=self.user,
        )):
            await self._send_error("Viewers cannot take over a terminal session.")
            return
        logger.info(
            "WS dashboard: PTY take-over chat=%s session=%s from=%s to=%s",
            sess.chat_id, sess.session_id[:8], sess.username or "?",
            self.user.get("username") or "?",
        )
        # The terminal this page shows, by its id: which of a chat's terminals
        # a take-over ends is the one it was asked of.
        await chat_rebuild.close_chat_session(
            {"session_id": sess.session_id}, reason="taken_over", require_idle=False, lock=False,
            terminals_only=True, terminal_by_id=True)

    async def _attach_pty_viewer(self, sess) -> None:
        """Mirror an interactive session's PTY to this socket: stream output as
        base64 ``pty_output`` frames (replaying the scrollback first), forward the
        session's permission queue (drained by the drainer) as ``pty_permission``
        frames, and announce exit. One viewer per socket — re-attach detaches the
        prior. The controller takes the session's single-slot prompt, close
        and status callbacks; a read-only mirror registers only an output
        listener and its own close notice. on_perm_event is single-slot;
        single-viewer for now, multi-viewer is a future extension."""
        self._detach_pty_viewer()
        vsid = sess.session_id
        vcid = sess.chat_id

        # The viewing device is the end-of-turn ping target: record it as this
        # chat's turn origin so the interactive turn-complete notification
        # (interactive_session._fire_turn_notification) routes the ephemeral ping
        # here / to FCM, exactly like the -p send path does. Raw PTY keystrokes
        # never set this otherwise, so without it fire_ephemeral falls to the
        # legacy rule and an actively-connected user gets no ping.
        #
        # Only the CONTROLLER's device claims the origin: on a Shared-only agent
        # a read-only viewer attaching would otherwise re-point the controller's
        # own turn-complete ping at themselves.
        can_drive = sess.may_drive(self.user_sub)
        if vcid and can_drive:
            notification_manager.set_chat_turn_origin(self.user_sub, vcid, self.notify_connection_id)

        async def _send_output(data: bytes) -> None:
            await self._send({
                "type": wire.PTY_OUTPUT, "chat_id": vcid, "session_id": vsid,
                "data": base64.b64encode(data).decode("ascii"),
            })

        async def _replay_screen() -> None:
            # A clean re-render (a reset with the scrollback): the reader
            # fell a full outbox behind, or the remote transport came back
            # (the inline TUI's relative-cursor repaints leave the mirror
            # mis-aligned across a blip). The outbox sends "reconnected"
            # after it, which re-syncs the viewer's size.
            if sess.pty is None:
                return
            await self._send({
                "type": wire.PTY_OUTPUT, "chat_id": vcid, "session_id": vsid,
                "data": base64.b64encode(_mirror_replay(sess)).decode("ascii"),
                "replay": True, "reset": True,
            })

        async def _send_status(state: str) -> None:
            await self._send({
                "type": wire.PTY_STATUS, "chat_id": vcid, "session_id": vsid,
                "state": state,
            })

        # Held until the attach's own replay is out: output arriving while
        # "attached" and the replay are sent waits behind them.
        outbox = _PtyOutbox(_send_output, _replay_screen, _send_status, held=True)

        def _on_pty_output(data: bytes) -> None:
            # Synchronous: the chunk joins the outbox in the loop step the
            # ring recorded it, which the outbox's replays rely on.
            outbox.push(data)

        async def _on_pty_perm(item: dict) -> None:
            # The drainer forwards the session's permission queue here (there is
            # no pump). Blocking prompts surface as ``pty_permission`` (so the
            # agent never hangs); display/file-tools artifacts surface as
            # ``pty_artifact`` (floating windows) carrying
            # the same event the -p pump would emit (shared mapper, no drift).
            et = item.get("event_type", "")
            if et == wire.ITEM_PERMISSION_PROMPT:
                frame = {
                    "type": wire.PTY_PERMISSION, "kind": "permission",
                    "chat_id": vcid, "session_id": vsid,
                    "request_id": item.get("request_id"),
                    "tool_name": item.get("tool_name", ""),
                    "tool_input": item.get("tool_input", {}),
                }
                if item.get("meeting_agent"):
                    frame["meeting_agent"] = item["meeting_agent"]
                await self._send(frame)
            elif et in interactive_session.CARD_ITEMS:
                # A card over the terminal: a floating window like an
                # artifact's, its row already persisted by the drainer.
                card = interactive_session.CARD_ITEMS[et](item)
                if item.get("db_message_id") is not None:
                    card["db_message_id"] = item["db_message_id"]
                await self._send({
                    "type": wire.PTY_ARTIFACT, "chat_id": vcid,
                    "session_id": vsid, "event": card,
                })
            elif et in (wire.ITEM_PLAN_REVIEW, wire.ITEM_QUESTION):
                # Neither reaches a human-driven interactive session any
                # more: the hook lets AskUserQuestion run natively and
                # defers ExitPlanMode to the CLI's own plan dialog
                # (2026-09-10). Kept for the queue's other producers.
                await self._send({
                    "type": wire.PTY_PERMISSION, "kind": et,
                    "chat_id": vcid, "session_id": vsid,
                    "request_id": item.get("request_id"),
                    "tool_name": item.get("tool_name", ""),
                    "tool_input": item.get("tool_input", {}),
                    "plan": item.get("plan", ""),
                    "filename": item.get("filename", ""),
                })
            else:
                # Display/file-tools artifact (images/charts/url/file/media/
                # document_preview) → a PiP floating window. Unlike the pump,
                # there is no turn boundary, so document_preview is forwarded on
                # arrival (the dashboard dedups in-place by file_id).
                event = artifact_event_from_perm_item(item)
                if event is not None:
                    # A push queued before a takeover can reach the next
                    # controller: its token goes only to its own person.
                    event = for_viewer(event, self.user_sub)
                    # The drainer's persisted row id (final artifacts only) —
                    # the client's stable key for replay-on-open dedupe and
                    # X-dismiss memory (useArtifactWindows).
                    if item.get("db_message_id") is not None:
                        event["db_message_id"] = item["db_message_id"]
                    await self._send({
                        "type": wire.PTY_ARTIFACT, "chat_id": vcid,
                        "session_id": vsid, "event": event,
                    })

        async def _on_pty_close(_s, reason: str) -> None:
            await self._send({
                "type": wire.PTY_EXIT, "chat_id": vcid, "session_id": vsid,
                "reason": reason,
                # Non-zero on an abnormal child death (reason "exited") — the
                # terminal renders it so an instant CLI crash is never a
                # silent blank screen.
                "code": getattr(_s, "exit_code", None),
            })

        async def _evict_this_viewer(reason: str = "superseded") -> None:
            # Another viewer took over this live session — tell THIS socket so it
            # stops mirroring (else both render the one PTY at different sizes and
            # garble each other). ``reason`` distinguishes the take-over source:
            # "superseded" = another dashboard tab/device ("opened on another
            # device"); "superseded_otodock" = a local `otodock` terminal took over
            # (dual-control — "opened in a local terminal"). Either way a reload
            # re-claims it (evicting the other). Clears this connection's viewer
            # attributes, and drops what its outbox still held: a queued replay
            # and "reconnected" would make this tab answer with its own size.
            self._pty_viewer_sid = None
            self._pty_listener = None
            outbox.cancel()
            if getattr(self, "_pty_outbox", None) is outbox:
                self._pty_outbox = None
            await self._send({
                "type": wire.PTY_EXIT, "chat_id": vcid, "session_id": vsid,
                "reason": reason,
            })

        def _on_pty_status(state: str) -> None:
            # The remote PTY transport is reconnecting/reconnected (a
            # satellite WS blip). reconnecting → banner + input pause.
            # reconnected → a clean re-render first (the reset replay), then
            # the status. Both ride the outbox in order with the output: the
            # replay's snapshot covers the gap output queued around it, and
            # what arrives after the snapshot follows it.
            if state == "reconnected" and sess.pty is not None:
                outbox.request_replay()
            else:
                outbox.push_status(state)

        # Register the listener BEFORE replaying scrollback so no bytes are lost
        # in the gap: the returned snapshot plus what the held outbox queues
        # from then on is the whole stream, in order.
        # The CONTROLLER's socket is the viewer: its evict callback makes the
        # attach single-viewer (a new attach kicks the prior), and it takes
        # the session's prompt, close and status slots. A socket that may
        # not drive the session mirrors its output only: it evicts nobody,
        # and the controller keeps its prompts (delivered once, they must
        # reach the one who may answer them), its exit notice and its
        # transport status.
        if can_drive:
            sess.on_perm_event = _on_pty_perm
            sess.on_close = _on_pty_close
            sess.on_status = _on_pty_status
            scrollback = sess.add_output_listener(_on_pty_output, on_evict=_evict_this_viewer)
        else:
            scrollback = sess.add_output_listener(_on_pty_output, on_close=_on_pty_close)
        self._pty_viewer_sid = vsid
        self._pty_listener = _on_pty_output
        self._pty_outbox = outbox
        try:
            # The session's baked TUI theme — the viewer renders its xterm with THIS
            # theme (a dark-seeded TUI in a light xterm paints white-on-white).
            await self._send({
                "type": wire.PTY_STATUS, "chat_id": vcid, "session_id": vsid,
                "state": "attached", "tui_theme": sess.tui_theme,
            })
            if not can_drive:
                # Mirroring someone else's session: watch freely, drive nothing
                # until an explicit take-over. Announced right after "attached" so
                # the banner is up before the scrollback replay draws.
                self._read_only_notice_at = 0.0
                await self._send_pty_read_only(sess)
            if scrollback:
                await self._send({
                    "type": wire.PTY_OUTPUT, "chat_id": vcid, "session_id": vsid,
                    "data": base64.b64encode(scrollback).decode("ascii"),
                    "replay": True,
                })
            # If the satellite is mid-reconnect right now, tell the freshly-attached
            # viewer so it shows the reconnecting banner — after
            # the scrollback replay so the banner sits over the current screen.
            from core.remote.satellite_connection import get_connection_manager
            if get_connection_manager().is_pty_in_grace(sess.target):
                await self._send({
                    "type": wire.PTY_STATUS, "chat_id": vcid, "session_id": vsid,
                    "state": "reconnecting",
                })
        finally:
            outbox.release()
        # dual-control: this dashboard viewer is CLAIMING a session a local
        # `otodock` terminal currently controls → take it over. Modeled
        # as a mini-reconnect: show the "reconnecting" banner + pause input (the
        # server gate already drops dashboard input while otodock_attached), kick
        # the otodock terminal (it keeps the PTY + any in-flight turn alive), and
        # flip control only when the satellite CONFIRMS the detach (or a short
        # fallback timer fires if it's unreachable) — so the two never drive the one
        # PTY at once. The confirm path (detach_local_session) fires "reconnected"
        # → a clean re-render at the dashboard's size. A read-only mirror
        # claims nothing.
        if can_drive and sess.otodock_attached:
            from core.remote.satellite_connection import get_connection_manager
            from core.session import otodock_session as _otodock
            sess.notify_status("reconnecting")
            _kick_reason = "taken over by the dashboard — run `otodock --resume` to return"
            spawn(get_connection_manager().send_local_detach(
                    sess.target, vsid, reason=_kick_reason,
                ), name="send_local_detach", owner="dashboard_pty")
            if sess._otodock_kick_timer is None:
                sess._otodock_kick_timer = asyncio.get_running_loop().call_later(
                    2.0, _otodock.detach_local_session, vsid,
                )
        logger.info("WS dashboard: attached PTY viewer chat=%s session=%s", vcid, vsid[:8])

    def _detach_pty_viewer(self) -> None:
        if self._pty_viewer_sid and self._pty_listener is not None:
            sess = interactive_session.get(self._pty_viewer_sid)
            if sess is not None:
                sess.remove_output_listener(self._pty_listener)
        outbox = getattr(self, "_pty_outbox", None)
        if outbox is not None:
            outbox.cancel()
        self._pty_outbox = None
        self._pty_viewer_sid = None
        self._pty_listener = None


class TerminalTypingMixin(_Host):
    """A person's whole message typed into a live terminal: a ``chat`` frame
    for a chat whose terminal runs, and the one owner that types a message
    into a terminal with its row. The send's mixin (``ws/dashboard_chat_send.py``)
    takes it as its base."""

    async def _deliver_chat_to_live_interactive(self, msg: dict) -> str:
        """Deliver a composer ``chat`` frame to a LIVE interactive session on
        the viewed chat, if one exists. ``LIVE_TERMINAL_TYPED`` when the send
        was handled (typed into the PTY, held by its question-parked queue, or
        answered with an error), ``LIVE_TERMINAL_REFUSED`` when the terminal is
        a teammate's this person may not drive, "" when no live terminal is
        there; a truthy answer means the caller must NOT warm. Delivery mirrors the server-side
        first-prompt submit in ``_spawn_tail`` (persist the raw row, stamp the
        time prelude, note the stamped text so the tailer's duplicate-skip
        matches the journaled user line by its typed key)."""
        cid = self.chat_id or ""
        isess = interactive_session.find_live_for_chat(cid)
        if isess is None:
            return ""
        if not isess.may_drive(self.user_sub):
            await self._send_pty_read_only(isess)
            return LIVE_TERMINAL_REFUSED

        text = msg.get("text", "")
        if msg.get("_server_kick") or msg.get("_artifact_framed"):
            if isess.waits_for_machine:
                # Its row is written already, so it cannot wait in the chat's
                # queue: the line the headless road says, nothing typed.
                await self._send_reconnecting_line(cid)
                return LIVE_TERMINAL_TYPED
        elif await self._queue_for_returning_terminal(
                isess, text, msg.get("images") or [], msg.get("files") or []):
            return LIVE_TERMINAL_TYPED
        cli_text = text
        image_meta: list = []
        valid_files: list = []
        if msg.get("images") or msg.get("files"):
            # Same pipeline as the pty_attachments frame: save + push the
            # attachments, build the prompt with sandbox-virtual paths. A
            # refusal (a viewer's photo into a Shared-only chat) is handled
            # here: the error frame answers the send, nothing is typed.
            from ws.dashboard_chat_support import AttachmentsRefused
            try:
                cli_text, _imgs, image_meta, valid_files = await self._process_attachments(
                    text, msg.get("images", []), msg.get("files", []),
                    agent=self.agent_name, agent_dir=config.get_agent_dir(self.agent_name),
                    is_agent_scoped=_vis.is_shared_only(self.agent_name),
                    username=self.user.get("username") or "",
                    is_direct_llm=False,
                )
            except AttachmentsRefused as e:
                await self._send_error(str(e))
                return LIVE_TERMINAL_TYPED

        # The client sent ``chat`` because it believed the session dead: told
        # it is interactive, it attaches the terminal. A refusal is said and
        # handled here: "" would make the caller warm a twin.
        chat_rec = await run_db(task_store.get_chat, cid) or {}
        if not await dashboard_bind.adopt_live_session(
                self, chat_rec, isess.session_id, terminal=isess,
                on_refused=dashboard_bind.TERMINAL_WITHOUT_ROOM):
            return LIVE_TERMINAL_TYPED

        # A _server_kick's prompt was persisted at _do_warmup send-time; an
        # artifact-framed turn's distinct row was persisted by its handler.
        event_meta = TurnInput(text="", image_meta=image_meta, files=valid_files).event_meta
        # A drained batch's lost photos ride the frame (a kick's have their row).
        told = photos_not_attached(msg.get("images") or [], image_meta)
        carried = 0 if msg.get("_server_kick") else int(msg.get("_photos_dropped") or 0)
        await self._type_into_terminal(
            isess, cid, text, cli_text, event_meta,
            row=not msg.get("_server_kick") and not msg.get("_artifact_framed"),
            typed=not msg.get("_artifact_framed"), dropped=told + carried)
        if told:
            await self._send({**wire.photos_not_attached_block(told), "chat_id": cid})
        logger.info(
            "WS dashboard _handle_chat: delivered composer send to live "
            "interactive session=%s, chat=%s",
            isess.session_id[:8], cid[:8]
        )
        return LIVE_TERMINAL_TYPED

    async def _queue_for_returning_terminal(self, isess, text: str, images: list[dict],
                                            files: list[dict]) -> bool:
        """A whole message from the input box for a live terminal whose
        computer is away or has just come back (``waits_for_machine``): it
        waits in the chat's queue as any message that waits for its computer
        waits (``WAITING_RECONNECT``, its chip), with its photos and files,
        and goes out at the terminal's return look, asked of its person then
        (the queue's delivery). Every road that types a person's message into
        a terminal asks this before it writes a row. True when the message
        was queued or answered: the caller types nothing."""
        if not isess.waits_for_machine or not isess.chat_id or not (text.strip() or images or files):
            return False
        from core.events import input_queue
        item = await self._prepare_turn_input(text, images, files)
        if item is not None:
            await self._queue_for_next_turn(isess.chat_id, item, waiting=input_queue.WAITING_RECONNECT)
        return True

    async def _type_into_terminal(self, isess, chat_id: str, text: str, cli_text: str,
                                  event_meta: dict, *, row: bool = True,
                                  typed: bool = True, dropped: int = 0) -> None:
        """A composer message typed into the live terminal ``isess`` on
        ``chat_id``: its row (the raw text, unless the caller wrote it) and its
        ``dropped`` photos' notice row (the caller tells the person), the time
        and focus preludes on what the terminal gets, behind them the chat's
        notes when the message is a person's (``typed``; an app interaction is
        not), the stamped bytes noted so the tailer's duplicate-skip matches
        the journaled user line byte for byte, then a bracketed paste and CR."""
        sub, notice = self.user_sub, json.dumps(wire.photos_not_attached_block(dropped))

        def _rows_job() -> None:
            if row:
                task_store.add_chat_message(chat_id, "user", text, author_sub=sub,
                                            event_data=json.dumps(event_meta) if event_meta else "")
            if dropped:
                task_store.add_chat_message(chat_id, "event", "", event_type=wire.SYSTEM,
                                            event_data=notice)

        if row or dropped:
            # Awaited: the row must exist before note_sent_prompt below, or
            # the tailer's duplicate-skip and the row race.
            await chat_writer.submit(chat_id, _rows_job, label="live_send")
        # The focus line is a second prelude after the time stamp on the
        # interactive rail; the tailer keeps both and the prelude matchers
        # strip both.
        focus = ""
        try:
            from services.apps.focus_context import focus_line
            focus = await run_db(
                focus_line, self.user_sub,
                connection_id=getattr(self, "notify_connection_id", "") or None,
                agent=self.agent_name or None,
            )
        except Exception:  # noqa: BLE001  # the focus line is optional, a failure must never hold the send
            logger.debug("focus line unavailable for chat %s", chat_id, exc_info=True)
        if typed:
            cli_text = await self._with_pending_notes(chat_id, cli_text)
        stamped = self._interactive_prelude(cli_text, session_id=isess.session_id,
                                            focus_line=focus)
        from core.session.transcript_tool_events import note_sent_prompt
        note_sent_prompt(chat_id, stamped)
        # Bracketed paste + CR (the composer's own framing): the question-
        # parked hold in deliver_dashboard_input strips exactly this shape.
        isess.deliver_dashboard_input(
            ("\x1b[200~" + stamped + "\x1b[201~\r").encode("utf-8"),
            composer=True, sender_sub=self.user_sub,
        )
