"""The one answer every door of new work asks (``core/work_gate``), and the
doors that ask it: every read of the drain's hold is a door, and each is
classified here, read by read, as one that asks or one that is exempt with its
reason. A new read fails until it is classified.

Run: cd proxy && venv/bin/pytest tests/core/test_work_gate.py -v
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from core import work_gate
from storage.files import disk_floor

PROXY = Path(__file__).resolve().parents[2]

ASKS = "asks"
WAKE = "exempt: work under way (a wake, a delivery, a continue, a reopen, a recovery)"
PHONE = "exempt: a phone call and the voice mode go on (question 3)"
STATE = "exempt: it reads the drain's state alone"
MOVE = "exempt: a chat's move or reload"
APPS = "exempt: an app's handlers run no engine"
QUEUE = "exempt: the queue itself; a queued message asks at its time (_sender_refusal)"
STEER = "exempt: a steer into work under way"
WORDS = "exempt: the words of a warmup that failed, after the door asked"

#: (file, function, the n-th read in it) -> its class. "asks" reads need a
#: call of ``work_gate.refusal`` (or of a helper below) before them.
READS: dict[tuple[str, str, int], str] = {
    ("api/apps/app_actions.py", "route_app_press", 1): ASKS,
    ("api/meetings/meetings.py", "_refuse_while_updating", 1): ASKS,
    ("api/public/key_turns.py", "send", 1): ASKS,
    ("api/public/key_turns.py", "send", 2): ASKS,
    ("api/remote/remote_machines.py", "list_machines", 1): STATE,
    ("core/events/chat_steer.py", "hand_over", 1): STEER,
    ("core/events/input_queue.py", "ChatInputQueue.add", 1): QUEUE,
    ("core/events/input_queue.py", "frozen", 1): QUEUE,
    ("core/remote/satellite_admin_alerts.py",
     "SatelliteAdminAlertsMixin._evaluate_admin_machine_alerts", 1): STATE,
    ("core/session/session_delivery.py", "deliver_prompt", 1): WAKE,
    ("core/session/session_delivery.py", "deliver_prompt", 2): WAKE,
    ("core/session/session_delivery.py", "deliver_prompt", 3): WAKE,
    ("services/apps/app_handlers.py", "schedule_drain", 1): APPS,
    ("services/apps/app_handlers.py", "drain", 1): APPS,
    ("services/apps/app_handlers.py", "drain_due", 1): APPS,
    ("services/infra/health_parts.py", "ready", 1): STATE,
    ("services/remote/chat_move.py", "request_move", 1): MOVE,
    ("services/remote/chat_move.py", "_wait_and_move", 1): MOVE,
    ("services/remote/chat_move.py", "_wait_and_move", 2): MOVE,
    ("services/remote/chat_reload.py", "_wait_and_reload", 1): MOVE,
    ("services/scheduler/continue_pass.py", "run_pending", 1): WAKE,
    ("services/scheduler/continue_pass.py", "_take", 1): WAKE,
    ("services/scheduler/continue_pass.py", "_act", 1): WAKE,
    ("services/scheduler/delivery.py", "retry_stored_wakes", 1): WAKE,
    ("services/scheduler/run_end.py", "_send_overdue", 1): WAKE,
    ("services/scheduler/run_recovery.py", "_start_held", 1): WAKE,
    ("services/scheduler/runner.py", "_execute_task", 1): WAKE,
    ("services/scheduler/runner.py", "_execute_task", 2): ASKS,
    ("services/scheduler/task_run.py", "TaskRun._leave_if_held", 1): WAKE,
    ("services/scheduler/wake_session.py", "_deliver_via_persistent", 1): WAKE,
    ("services/scheduler/wake_session.py", "_deliver_via_oneshot", 1): WAKE,
    ("startup_drain.py", "notice_frame", 1): STATE,
    ("startup_drain.py", "_on_start_ended", 1): STATE,
    ("ws/artifact_interactions.py", "press_refusal", 1): ASKS,
    ("ws/dashboard.py", "DashboardConnection._on_client_text", 1): STATE,
    ("ws/dashboard.py", "DashboardConnection._server_info_frame", 1): STATE,
    ("ws/dashboard_chat_send.py", "ChatSendMixin._handle_chat", 1): ASKS,
    ("ws/dashboard_chat_send.py", "ChatSendMixin._handle_artifact_interaction", 1): ASKS,
    ("ws/dashboard_chat_support.py", "ChatSupportMixin._implement_plan_held", 1): ASKS,
    ("ws/dashboard_dispatch.py", "ClientMessageDispatcher._on_artifact_interaction", 1): ASKS,
    ("ws/dashboard_warmup.py", "WarmupController._handle_warmup", 1): ASKS,
    ("ws/dashboard_warmup.py", "WarmupController._handle_warmup", 2): ASKS,
    ("ws/dashboard_warmup.py", "WarmupController._handle_warmup", 3): WORDS,
    ("ws/duplex.py", "ws_duplex_handler", 1): PHONE,
    ("ws/phone.py", "_PhoneCall.on_warmup", 1): PHONE,
    ("ws/phone_attach.py", "begin", 1): PHONE,
}

#: A door that asks through a helper of its own file: (file, function) -> helper.
HELPERS = {("services/scheduler/runner.py", "_execute_task"): "_limit_refusal"}

#: Doors of new work that read no drain: each must ask itself.
NAMED = [
    ("ws/dashboard_chat_send.py", "ChatSendMixin._sender_refusal"),
    ("services/meetings/meeting_orchestrator.py", "start_meeting"),
]


def _drain_names(tree: ast.Module) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "core":
            names |= {a.asname or a.name for a in node.names if a.name == "drain"}
    return names


def _functions(tree: ast.Module):
    """Every function with its dotted name, the innermost one owning a call."""
    def walk(node, stack):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield ".".join([*stack, child.name]), child
                yield from walk(child, [*stack, child.name])
            elif isinstance(child, ast.ClassDef):
                yield from walk(child, [*stack, child.name])
            else:
                yield from walk(child, stack)
    yield from walk(tree, [])


def _own_calls(fn: ast.AST):
    """The calls of ``fn`` itself, not of a function nested in it."""
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def _is_call(call: ast.Call, owner: str | None, attr: str) -> bool:
    f = call.func
    if owner is None:
        return isinstance(f, ast.Name) and f.id == attr
    return isinstance(f, ast.Attribute) and f.attr == attr and isinstance(f.value, ast.Name) and f.value.id == owner


def _scan() -> tuple[dict[tuple[str, str, int], int], dict[tuple[str, str], ast.AST]]:
    reads: dict[tuple[str, str, int], int] = {}
    functions: dict[tuple[str, str], ast.AST] = {}
    for path in sorted(PROXY.rglob("*.py")):
        rel = path.relative_to(PROXY).as_posix()
        if rel.split("/")[0] in {"tests", "venv"}:
            continue
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        names = _drain_names(tree)
        for qual, fn in _functions(tree):
            functions[(rel, qual)] = fn
            lines = sorted(c.lineno for c in _own_calls(fn)
                           if any(_is_call(c, n, "holding") for n in names))
            for n, line in enumerate(lines, 1):
                reads[(rel, qual, n)] = line
    return reads, functions


def _asks_before(fn: ast.AST, line: int, helper: str | None) -> bool:
    return any(c.lineno < line and (_is_call(c, "work_gate", "refusal")
                                    or (helper is not None and _is_call(c, None, helper)))
               for c in _own_calls(fn))


def _asks(fn: ast.AST) -> bool:
    return any(_is_call(c, "work_gate", "refusal") for c in _own_calls(fn))


def test_every_drain_door_is_classified():
    reads, functions = _scan()
    assert set(reads) - set(READS) == set(), "a read of the drain nobody classified (READS above)"
    assert set(READS) - set(reads) == set(), "a classified read that is gone: take it out of READS"
    unasked = [key for key, cls in READS.items() if cls == ASKS
               and not _asks_before(functions[key[:2]], reads[key], HELPERS.get(key[:2]))]
    assert unasked == [], "a door of new work that does not ask work_gate.refusal before the drain"
    for (rel, _door), helper in HELPERS.items():
        assert _asks(functions[(rel, helper)]), f"{rel} {helper} no longer asks work_gate.refusal"
    for key in NAMED:
        assert _asks(functions[key]), f"{key} no longer asks work_gate.refusal"


@pytest.fixture
def full_disk(monkeypatch):
    monkeypatch.setattr(disk_floor, "full", lambda now=None: True)


def test_a_full_disk_refuses_new_work_with_the_sentence(full_disk):
    assert work_gate.refusal("ops") == work_gate.DISK_FULL
    assert work_gate.DISK_FULL == "The server's disk is almost full, so new work cannot start now."


def test_a_wake_passes_a_full_disk(full_disk):
    assert work_gate.refusal("ops", wake=True) is None


def test_room_on_the_disk_refuses_nothing():
    assert work_gate.refusal("ops") is None


def test_a_queued_message_meets_the_door_at_its_time(full_disk):
    """A message that waited in a chat's queue is new work when its time
    comes: the sender's refusal says so and it goes back to its queue."""
    import asyncio
    from types import SimpleNamespace

    import ws.dashboard  # noqa: F401  (resolves the dashboard↔dashboard_chat cycle)
    from ws.dashboard_chat_send import ChatSendMixin
    conn = SimpleNamespace(agent_name="ops")
    assert asyncio.run(ChatSendMixin._sender_refusal(conn, "chat-1", {"agent": "ops"})) == work_gate.DISK_FULL


def test_a_plan_is_not_implemented_on_a_full_disk(full_disk):
    """Refused before the chat's session is closed: nothing is lost, and the
    plan waits."""
    import asyncio
    from types import SimpleNamespace

    import ws.dashboard  # noqa: F401  (resolves the dashboard↔dashboard_chat cycle)
    from ws.dashboard_chat_support import ChatSupportMixin
    said: list[str] = []

    async def may(*_a, **_k):
        return ""

    async def refuse(message, *_a, plan_path="", **_k):
        said.append((message, plan_path))
    conn = SimpleNamespace(agent_name="ops", chat_id="chat-1", _deny_task_continue=may, _refuse_input=refuse)
    asyncio.run(ChatSupportMixin._implement_plan_held(conn, "plan.md", "ask"))
    assert said == [(work_gate.DISK_FULL, "plan.md")], "the page offers the plan again and says why"


@pytest.fixture
def paused(monkeypatch):
    """``ops`` paused on a hosted install's plan; the flag is the test's to turn off."""
    import config
    from storage.agents import agent_store
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    with agent_store._paused_lock:
        agent_store.store_paused({"ops"})
    yield config
    with agent_store._paused_lock:
        agent_store.store_paused(())


def test_a_pause_is_asked_first_and_refuses_a_wake_too(paused, full_disk):
    """The pause's own sentence, before the disk's, for new work and for a
    wake alike: a wake is new work for a pause."""
    from auth import license
    assert work_gate.refusal("ops") == license.AGENT_PAUSED
    assert work_gate.refusal("ops", wake=True) == license.AGENT_PAUSED
    assert work_gate.refusal("other") == work_gate.DISK_FULL
    assert work_gate.refusal("other", wake=True) is None


def test_the_last_step_of_work_under_way_passes_a_pause(paused):
    """A check's judge and a call's wrap-up, as the runner asks for them."""
    assert work_gate.refusal("ops", wake=True, last_step=True) is None
    assert work_gate.refusal("ops", last_step=True) is None


def test_a_pause_a_row_carries_refuses_nothing_on_a_self_hosted_install(paused, monkeypatch):
    """An install moved from the cloud, its paused set not yet cleared: no
    answer of the gate changes, whatever the door passes."""
    monkeypatch.setattr(paused, "OTODOCK_CLOUD", False)
    for wake in (False, True):
        for last_step in (False, True):
            assert work_gate.refusal("ops", wake=wake, last_step=last_step) is None
