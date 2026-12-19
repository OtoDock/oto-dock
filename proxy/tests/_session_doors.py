"""Sessions in every place one can be, for the tests of the doors that ask about them.

A door is a function that asks whether a session is live, who holds a chat, or
how a session ends. Its answer is read here against a REAL remote layer
(``RemoteExecutionLayer``, the holder of every session of a process engine)
over a stand-in for the machines' links, so the door's own lookup runs::

    from tests import _session_doors as doors

    world = doors.install(monkeypatch)
    world.put("sid-1", doors.GRACE)
    conn = doors.socket(world, chat_id="chat-1", session_id="sid-1")

``Links`` stands for the connection manager: which machine answers, which
session a reconnect grace holds, and what was sent. ``DirectHolder`` stands for
the one engine whose sessions the proxy holds itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from types import SimpleNamespace
from typing import Any

from core.session.session_state import forget_session as _forget_session

#: Where a session can be, as a door finds it.
NOBODY = "nobody"      # no layer holds the id
RUNS = "runs"          # its machine answers and its process runs
ENDED = "ended"        # its machine answers and said the process is gone
GRACE = "grace"        # its machine dropped a moment ago, the grace holds it
AWAY = "away"          # its machine is gone and nothing holds it but the record
DIRECT = "direct"      # the proxy holds it (Direct LLM)
PLACES = (NOBODY, RUNS, ENDED, GRACE, AWAY, DIRECT)

MACHINE = "machine-a1"
COMPUTE = "compute-c1"
AGENT = "doors-agent"
OWNER = "user-admin"


class Links:
    """The connection manager's slice the remote layer and the doors ask."""

    def __init__(self) -> None:
        self.linked: set[str] = {MACHINE}
        self.graced: set[str] = set()         # session ids a reconnect grace holds
        self.pty_graced: set[str] = set()     # machine ids whose terminals are held
        self.computes: set[str] = set()
        self.frames: list[tuple[str, dict]] = []
        self.ack: asyncio.Event | None = None  # when set, a command's answer waits for it
        self.queues_removed: list[str] = []
        self.queues: dict[str, asyncio.Queue] = {}
        self.debited: list[str] = []
        self.graces_dropped: list[str] = []
        from core.remote import satellite_link
        self.links = satellite_link.MachineLinks(None)  # type: ignore[arg-type]

    def set_line_listener(self, _fn) -> None: ...

    def is_connected(self, machine_id: str) -> bool:
        return machine_id in self.linked

    def is_session_in_grace(self, _machine_id: str, session_id: str) -> bool:
        return session_id in self.graced

    def is_pty_in_grace(self, machine_id: str) -> bool:
        return machine_id in self.pty_graced

    def is_session_stream_attached(self, _machine_id: str, _session_id: str) -> bool:
        return True

    def machine_dropped_recently(self, machine_id: str) -> bool:
        return machine_id not in self.linked

    def is_compute(self, machine_id: str) -> bool:
        # The connection knows a machine's kind only while it is linked.
        return machine_id in self.computes and machine_id in self.linked

    def compute_machine_ids(self) -> frozenset[str]:
        return frozenset(self.computes & self.linked)

    def owns_copy(self, _machine_id: str) -> bool:
        return False

    def shares_folders(self, _machine_id: str) -> bool:
        return True

    def tunnel_port(self, _machine_id: str) -> int:
        return 0

    def satellite_os(self, _machine_id: str) -> str:
        return "linux"

    def satellite_name(self, machine_id: str) -> str:
        return machine_id

    def exit_state(self, _machine_id: str) -> tuple[int, bool]:
        return 0, False

    def exit_report(self, _machine_id: str) -> dict:
        return {}

    def create_session_queue(self, _machine_id: str, session_id: str, _path: str, **_kw) -> asyncio.Queue:
        self.queues[session_id] = asyncio.Queue()
        return self.queues[session_id]

    def session_queue(self, _machine_id: str, session_id: str) -> asyncio.Queue | None:
        return self.queues.get(session_id)

    def take_held_lines(self, _machine_id: str, _session_id: str) -> list:
        return []

    async def send_command(self, machine_id: str, frame: dict, timeout: float = 30.0) -> dict:
        if machine_id not in self.linked:
            raise RuntimeError(f"Satellite {machine_id} is not connected")
        self.frames.append((machine_id, dict(frame)))
        if self.ack is not None:
            await self.ack.wait()
        return {"status": "ok"}

    async def send_fire_and_forget(self, machine_id: str, frame: dict) -> None:
        self.frames.append((machine_id, dict(frame)))

    def remove_session_queue(self, _machine_id: str, session_id: str) -> None:
        self.queues.pop(session_id, None)
        self.queues_removed.append(session_id)

    def debit_reported_session(self, machine_id: str) -> None:
        self.debited.append(machine_id)

    def drop_grace_session(self, _machine_id: str, session_id: str) -> None:
        self.graces_dropped.append(session_id)

    def closes(self) -> list[str]:
        """The sessions a close frame was sent for, in order."""
        return [f["session_id"] for _m, f in self.frames if f.get("type") == "close_session"]


class DirectHolder:
    """The engine that holds its sessions in the proxy: who it holds, and
    whether each still answers."""

    def __init__(self) -> None:
        self.held: dict[str, bool] = {}
        self.closed: list[str] = []

    def install(self, monkeypatch) -> None:
        from core.session import session_manager
        layer = session_manager.holding_engines()["direct-llm"]
        self.layer = layer

        async def _alive(sid):
            return self.held.get(sid, False)

        async def _dead(sid):
            return sid in self.held and not self.held[sid]

        async def _close(sid):
            self.closed.append(sid)
            self.held.pop(sid, None)

        monkeypatch.setattr(layer, "owns_session", lambda sid: sid in self.held)
        monkeypatch.setattr(layer, "local_session_ids", lambda: list(self.held))
        monkeypatch.setattr(layer, "is_session_alive", _alive)
        monkeypatch.setattr(layer, "is_session_process_dead", _dead)
        monkeypatch.setattr(layer, "close_session", _close)


class World:
    """The holders of sessions and what the doors did to them."""

    def __init__(self, layer, links: Links, direct: DirectHolder, slots) -> None:
        self.layer, self.links, self.direct, self.slots = layer, links, direct, slots
        self.waits: list[str] = []       # the sessions a door waited to reconnect
        self.back: bool = False          # what a reconnect wait finds
        self.prepared: list[str] = []    # the sessions a door dropped the record of

    def put(self, session_id: str, place: str, *, machine: str = MACHINE,
            path: str = "claude-code-cli", incarnation: str = ""):
        """The session ``session_id`` in ``place``. The record, when a machine's layer holds one."""
        from core.remote.remote_session_info import RemoteSessionInfo
        if place == NOBODY:
            return None
        if place == DIRECT:
            self.direct.held[session_id] = True
            return None
        info = RemoteSessionInfo(
            session_id=session_id, machine_id=machine, agent_name=AGENT,
            execution_path=path, event_queue=asyncio.Queue(), incarnation=incarnation)
        self.layer._sessions[session_id] = info
        if place == ENDED:
            info.cli_dead = True
        if place in (GRACE, AWAY):
            self.links.linked.discard(machine)
        if place == GRACE:
            self.links.graced.add(session_id)
        return info

    def holds(self, session_id: str) -> bool:
        return session_id in self.layer._sessions or session_id in self.direct.held


class Terminal:
    """A live terminal that records how it was closed and what reached it."""

    def __init__(self, chat_id: str, session_id: str, *, user_sub: str = OWNER, target: str = "m-door"):
        self.chat_id, self.session_id, self.user_sub = chat_id, session_id, user_sub
        self.username, self.agent_name = "someone", AGENT
        self.execution_path = "claude-code-cli"
        self.alive, self.created_at, self.target = True, time.time(), target
        self.turn_open = self._turn_open = self.question_parked = self.submit_settling = False
        self._background_reported = self.otodock_attached = self.closing = self.has_viewer = False
        self._prompt_queue: list = [{"text": "queued"}]
        self.idle_seconds, self.token_expires_at = 0.0, time.time() + 86400
        self.limit_mark, self.holds_unsent_text = None, False
        self.waits_for_machine = False
        self.closed = ""
        self.got: list[str] = []    # what reached it: "prompt", "keys", "resize", "attach", "interrupt", "typed"

    async def close(self, *, reason="closed"):
        from core.session import interactive_session
        self.alive = False
        interactive_session._sessions.pop(self.session_id, None)
        # The word, and whether a queued server prompt was still there.
        self.closed = reason + ("" if self._prompt_queue else " (prompts dropped)")

    def may_drive(self, sub):
        return sub == self.user_sub

    def queue_prompt(self, *_a, **_kw):
        if self.alive:
            self.got.append("prompt")
        return self.alive

    def deliver_dashboard_input(self, _data, *, composer=False, sender_sub=""):
        if not self.may_drive(sender_sub):
            return False
        self.got.append("keys")
        return True

    def resize(self, _rows, _cols):
        self.got.append("resize")

    def interrupt_turn(self):
        self.got.append("interrupt")


def install(monkeypatch, *, slots_admit: bool = True) -> World:
    """A real remote layer over ``Links``, the holder of every session the
    test puts there, with the admission ledger recorded."""
    from core import concurrency
    from core.remote import satellite_connection
    from core.remote.remote_execution import RemoteExecutionLayer
    from core.session import session_manager
    links, direct = Links(), DirectHolder()
    layer = RemoteExecutionLayer(links)  # type: ignore[arg-type]
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: links)
    monkeypatch.setattr(session_manager, "_remote_layer", layer)
    monkeypatch.setattr(session_manager, "_get_remote_layer", lambda: layer)
    direct.install(monkeypatch)
    slots = SimpleNamespace(asked=[], released=[], admit=slots_admit)

    async def _acquire(sid, **kw):
        slots.asked.append((sid, kw))
        return concurrency.Admission(slots.admit, "" if slots.admit else "host_memory",
                                     "" if slots.admit else "No room.")

    monkeypatch.setattr(concurrency, "acquire_chat_slot", _acquire)
    monkeypatch.setattr(concurrency, "release_chat_slot", slots.released.append)
    world = World(layer, links, direct, slots)

    async def _wait(session_id, *, timeout=10.0):
        # A door's wait on the grace, with no time in it: back or not.
        world.waits.append(session_id)
        if not layer.is_session_grace_held(session_id):
            return False
        if world.back:
            world.links.graced.discard(session_id)
            info = layer._sessions[session_id]
            world.links.linked.add(info.machine_id)
        return world.back

    real_prepare = layer.prepare_resume

    async def _prepare(session_id):
        world.prepared.append(session_id)
        await real_prepare(session_id)

    monkeypatch.setattr(layer, "wait_session_reconnect", _wait)
    monkeypatch.setattr(layer, "prepare_resume", _prepare)
    return world


def chat_row(chat_id: str = "", *, session_id: str = "", agent: str = AGENT, user_sub: str = OWNER,
             path: str = "claude-code-cli", target: str = "local", mode: str = "ask", **fields) -> dict:
    """A stored chat and its row."""
    from storage import database as task_store
    cid = chat_id or str(uuid.uuid4())
    task_store.create_chat(cid, user_sub, agent, mode, model="test-model", execution_path=path)
    task_store.update_chat(cid, execution_target=target, **({"session_id": session_id} if session_id else {}),
                           **fields)
    return task_store.get_chat(cid) or {}


def socket(world: World | None = None, *, chat_id: str | None = "", session_id: str | None = "",
           agent: str = AGENT, user_sub: str = OWNER, role: str = "admin", layer: Any = None):
    """A dashboard connection with no socket under it: its handlers run against
    the test database, its frames and its warm-ups are recorded (``sent``,
    ``warmups``), and its terminal viewer's detach is counted."""
    from services.notifications.notification_manager import LiveQueue, NotifyQueue
    from ws.dashboard import DashboardConnection
    conn = DashboardConnection.__new__(DashboardConnection)
    conn.user_sub, conn.user_role = user_sub, role
    conn.user = {"role": role, "username": "admin" if user_sub == OWNER else "viewer",
                 "name": "A Person", "email": "a@test.com"}
    conn.user_agents, conn.agent_roles = [agent], {agent: "manager"}
    conn.chat_id, conn.agent_name = chat_id, agent
    conn.session_id = session_id
    conn.layer = layer if layer is not None else (world.layer if world is not None else None)
    conn.streaming = False
    conn.implement_queue, conn.artifact_queue, conn.pending_control_requests = [], [], []
    conn.implementing_plan = conn.chat_plan_filename = ""
    conn.deferred_mode = conn.deferred_model = conn.deferred_for = ""
    conn.promised_pump_chat = conn._resume_live = conn._resume_cards = conn.told_of_work = None
    conn._pre_warmed_sid = conn._pre_warmed_agent = None
    conn._pre_warmed_exec_path = conn._pre_warmed_model = conn._pre_warmed_role = conn._pre_warmed_place = ""
    conn._pre_warmed_at = 0.0
    conn._pre_warmup_task = conn._warmup_task = None
    conn._warmup_chat_id = conn._warmup_abort_chat = None
    conn._warmup_in_flight, conn._ws_gone, conn._view_only = False, False, False
    conn._closed_by_revalidation = conn._held_gate = False
    conn._attached_warmups = set()
    conn.session_execution_target, conn.session_fallback_reason = "local", None
    conn._history_deltas, conn._history_floors = False, None
    conn._pty_viewer_sid = conn._pty_listener = conn._pty_outbox = None
    conn.notify_connection_id = "conn-test"
    conn.notify_queue, conn.live_queue = NotifyQueue(), LiveQueue()
    conn.sent, conn.warmups, conn.detached = [], [], 0

    async def _send(frame):
        conn.sent.append(frame)

    async def _send_error(text):
        conn.sent.append({"type": "error", "message": text})

    async def _handle_warmup(msg, *, background=True):
        conn.warmups.append({**msg, "background": background})

    def _detach():
        conn.detached += 1

    conn._send, conn._send_error = _send, _send_error
    conn._handle_warmup, conn._detach_pty_viewer = _handle_warmup, _detach
    return conn


class Reached(Exception):
    """A stand-in's way to stop a handler at the step under test."""


def reached(*_a, **_kw):
    raise Reached


async def areached(*_a, **_kw):
    raise Reached


def types(conn) -> list[str]:
    return [f.get("type", "") for f in conn.sent]


def frame(conn, kind: str) -> dict:
    """The one frame of ``kind`` this connection was sent."""
    found = [f for f in conn.sent if f.get("type") == kind]
    assert len(found) == 1, f"{kind}: {[f.get('type') for f in conn.sent]}"
    return found[0]


async def forget(*session_ids: str) -> None:
    """Drop what a test registered under these ids."""
    for sid in session_ids:
        with contextlib.suppress(Exception):
            await _forget_session(sid)
