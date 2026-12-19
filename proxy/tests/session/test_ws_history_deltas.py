"""A watched task chat's history as deltas (ws/dashboard_chat_resume.py).

A client that declared ``history_deltas`` and asks for one gets the rows
above the floors of the last history this connection sent for the chat,
the sibling runs included; a resume without the flag, a chat with no base,
or an older client is sent the full history, sorted by id. The pure parts:
``_cut_rows`` (a live pump's cutoff withholds its tail and pins the floor),
``_encode_history`` (the frame text with the rows spliced in) and the store
query behind the delta.
"""

import json

import pytest

import ws.dashboard  # noqa: F401  (assembles the mixins first)
from storage import database as task_store
from tests.fixtures.ws_dashboard_harness import (
    FakeExecutionLayer,
    dashboard_connection,
    drain_startup,
    make_test_agent,
    run_ws_scenario,
    session_cookie,
    stub_dashboard_seams,
)
from tests.tasks._run_rows import set_status
from ws import dashboard_chat_resume as resume


async def _until(ws, ftype: str, *, limit: int = 12) -> dict:
    seen = []
    for _ in range(limit):
        frame = await ws.next_frame()
        if frame.get("type") == ftype:
            return frame
        seen.append(frame.get("type"))
    raise AssertionError(f"no {ftype!r} frame; saw {seen}")


def _task_chat(slug: str, run_id: str, session_id: str = "") -> str:
    cid = f"task-{run_id}"
    task_store.create_run(run_id, "t1", slug, "manual", None, "do it")
    task_store.update_run(run_id, chat_id=cid, **({"session_id": session_id} if session_id else {}))
    task_store.create_chat(cid, "user-admin", slug, "auto", model="test-model",
                           execution_path="claude-code-cli", source_type="task")
    return cid


class TestDeltas:
    def test_a_delta_carries_the_rows_above_the_floor_then_a_plain_resume_is_full(
            self, temp_db, monkeypatch):
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        cid = _task_chat(slug, "run-d1")
        r1 = task_store.add_chat_message(cid, "user", "first", author_sub="user-admin")
        r2 = task_store.add_chat_message(cid, "assistant", "one")

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "client_info", "platform": "web", "history_deltas": True})
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                full = await _until(ws, "chat_history")
                assert [m["id"] for m in full["messages"]] == [r1, r2]
                r3 = task_store.add_chat_message(cid, "assistant", "two")
                ws.client_send({"type": "resume_chat", "chat_id": cid, "delta": True})
                delta = await _until(ws, "chat_history_delta")
                assert delta["chat_id"] == cid and delta["since_id"] == r2
                assert [m["id"] for m in delta["messages"]] == [r3]
                assert delta["mode"] == "auto" and "has_more" in delta and delta["restore"] is not None
                # Nothing new: an empty delta, the floor unchanged.
                ws.client_send({"type": "resume_chat", "chat_id": cid, "delta": True})
                again = await _until(ws, "chat_history_delta")
                assert again["messages"] == [] and again["since_id"] == r3
                # A resume without the flag is the full history (a navigation).
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                full2 = await _until(ws, "chat_history")
                assert [m["id"] for m in full2["messages"]] == [r1, r2, r3]
                ws.client_send({"type": "close"})
        run_ws_scenario(scenario)

    def test_an_older_client_and_a_chat_with_no_base_get_the_full_history(
            self, temp_db, monkeypatch):
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        a = _task_chat(slug, "run-d2a")
        b = _task_chat(slug, "run-d2b")
        task_store.add_chat_message(a, "user", "a1", author_sub="user-admin")
        task_store.add_chat_message(b, "user", "b1", author_sub="user-admin")

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                # No capability declared: a delta request is a full history.
                ws.client_send({"type": "resume_chat", "chat_id": a})
                await _until(ws, "chat_history")
                ws.client_send({"type": "resume_chat", "chat_id": a, "delta": True})
                assert (await _until(ws, "chat_history"))["chat_id"] == a
                ws.client_send({"type": "client_info", "platform": "web", "history_deltas": True})
                ws.client_send({"type": "resume_chat", "chat_id": a})
                await _until(ws, "chat_history")
                # Another chat has no base on this connection: full.
                ws.client_send({"type": "resume_chat", "chat_id": b, "delta": True})
                frame = await _until(ws, "chat_history")
                assert frame["chat_id"] == b
                ws.client_send({"type": "close"})
        run_ws_scenario(scenario)

    def test_sibling_runs_ride_the_history_in_id_order_and_the_delta(self, temp_db, monkeypatch):
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        a = _task_chat(slug, "run-d3a", session_id="sess-d3")
        b = _task_chat(slug, "run-d3b", session_id="sess-d3")
        r1 = task_store.add_chat_message(a, "user", "a1", author_sub="user-admin")
        r2 = task_store.add_chat_message(b, "user", "b1", author_sub="user-admin")
        r3 = task_store.add_chat_message(a, "assistant", "a2")

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "client_info", "platform": "web", "history_deltas": True})
                ws.client_send({"type": "resume_chat", "chat_id": a})
                full = await _until(ws, "chat_history")
                assert [m["id"] for m in full["messages"]] == [r1, r2, r3]
                # The cost word covers the sibling runs the view carries.
                assert full["restore"]["cost"] == {"billed": True, "fees": 0}
                fee = json.dumps({"type": "mcp_cost", "cost_usd": 0.2, "cost_billed": True})
                r4 = task_store.add_chat_message(b, "event", "", event_type="mcp_cost", event_data=fee)
                r5 = task_store.add_chat_message(a, "user", "a3", author_sub="user-admin")
                ws.client_send({"type": "resume_chat", "chat_id": a, "delta": True})
                delta = await _until(ws, "chat_history_delta")
                assert [m["id"] for m in delta["messages"]] == [r4, r5]
                assert delta["since_id"] == min(r2, r3)
                assert delta["restore"]["cost"] == {"billed": True, "fees": 0.2}
                ws.client_send({"type": "resume_chat", "chat_id": a})
                assert (await _until(ws, "chat_history"))["restore"]["cost"]["fees"] == 0.2
                ws.client_send({"type": "close"})
        run_ws_scenario(scenario)


    @pytest.mark.parametrize("seen_by_read", [False, True], ids=["missed", "seen"])
    @pytest.mark.parametrize("as_delta", [False, True], ids=["full", "delta"])
    def test_a_sibling_save_during_the_history_read_is_in_the_frame_or_the_snapshot(
            self, temp_db, monkeypatch, as_delta, seen_by_read):
        """g8: a live sibling run's save that lands while the resume reads the
        rows (before or after the SELECT ran, the cut not yet taken) shows in
        the history frame or in the attach's live_state, once."""
        import asyncio
        import threading

        from core.events import stream_pump
        from core.events.common_events import TEXT, CommonEvent
        from core.session import session_kind
        from tests.session.test_pump_attach_races import _seed_live

        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        a = _task_chat(slug, "run-g8a", session_id="sess-g8")
        b = _task_chat(slug, "run-g8b", session_id="sess-g8")
        task_store.add_chat_message(a, "user", "a1", author_sub="user-admin")
        b1 = task_store.add_chat_message(b, "user", "b1", author_sub="user-admin")
        armed, read_ran, release = threading.Event(), threading.Event(), threading.Event()

        def _hold_after(real, names_b):
            def held(*args, **kwargs):
                hold = armed.is_set() and names_b(args) and not release.is_set()
                if hold and seen_by_read:
                    read_ran.set()
                    release.wait(5)
                rows = real(*args, **kwargs)
                if hold and not seen_by_read:
                    read_ran.set()
                    release.wait(5)
                return rows
            return held
        monkeypatch.setattr(task_store, "get_chat_messages", _hold_after(
            task_store.get_chat_messages, lambda args: args[0] == b))
        monkeypatch.setattr(task_store, "get_chat_messages_since", _hold_after(
            task_store.get_chat_messages_since, lambda args: b in args[0]))

        async def scenario():
            pump = stream_pump.ChatStreamPump(
                chat_id=b, session_id="sess-g8",
                producer=asyncio.get_running_loop().create_task(asyncio.sleep(3600)),
                event_queue=asyncio.Queue(), perm_queue=None,
                source_type=session_kind.TASK.source_type,
            )
            try:
                async with dashboard_connection(session_cookie()) as ws:
                    await drain_startup(ws)
                    live = _seed_live(b, "sess-g8")
                    pump._db_msg_cutoff_id = b1
                    stream_pump._active_pumps[b] = pump
                    if as_delta:
                        ws.client_send({"type": "client_info", "platform": "web",
                                        "history_deltas": True})
                        ws.client_send({"type": "resume_chat", "chat_id": a})
                        await _until(ws, "chat_history")
                        await _until(ws, "live_state", limit=20)
                    await pump._process_event(CommonEvent(TEXT, {"content": "landed mid-read"}))
                    assert live["live_blocks"]
                    armed.set()
                    ws.client_send({"type": "resume_chat", "chat_id": a, "delta": as_delta})
                    assert await asyncio.to_thread(read_ran.wait, 5)
                    pump._flush_pending_text()
                    await pump._save_turn_blocks()
                    await asyncio.sleep(0)  # the save's done-callback runs
                    assert not live["live_blocks"]  # persisted and trimmed
                    release.set()
                    history = await _until(
                        ws, "chat_history_delta" if as_delta else "chat_history", limit=20)
                    snapshot = await _until(ws, "live_state", limit=20)
                    in_history = [m for m in history["messages"]
                                  if m.get("content") == "landed mid-read"]
                    in_live = [blk for blk in snapshot.get("live_blocks", [])
                               if blk.get("content") == "landed mid-read"]
                    assert len(in_history) + len(in_live) == 1, (in_history, in_live)
                    ws.client_send({"type": "close"})
            finally:
                release.set()
                stream_pump._active_pumps.pop(b, None)
                stream_pump._chat_streaming_state.pop(b, None)
                pump.producer.cancel()
        run_ws_scenario(scenario)

def _row(i: int, chat: str, role: str = "assistant") -> dict:
    return {"id": i, "chat_id": chat, "role": role, "content": f"m{i}"}


def test_cut_rows_withholds_a_live_tail_keeps_user_rows_and_pins_the_floor():
    rows = [_row(1, "a", "user"), _row(2, "a"), _row(3, "a"), _row(4, "a", "user"), _row(5, "b")]
    kept, floors = resume._cut_rows(rows, {"a": 2}, {"a": 0, "b": 0})
    assert [r["id"] for r in kept] == [1, 2, 4, 5]
    # The user row above the cut neither is withheld nor raises the floor:
    # the next delta re-sends it with rows 3 and up, deduped by the client.
    assert floors == {"a": 2, "b": 5}
    # A cutoff of None (the start job pending) withholds nothing.
    kept, floors = resume._cut_rows(rows, {"a": None}, {"a": 1, "b": 0})
    assert len(kept) == 5 and floors == {"a": 4, "b": 5}
    # A floor only rises: a chat with no row keeps the floor it had.
    _, floors = resume._cut_rows([], {}, {"a": 7})
    assert floors == {"a": 7}


def test_encode_history_splices_the_rows_into_the_frame():
    frame = {"type": "chat_history", "chat_id": "c", "restore": {"todos": []}, "process_alive": False}
    rows = [_row(1, "c", "user"), {"id": 2, "chat_id": "c", "role": "assistant", "content": "é ☃"}]
    text = resume._encode_history(frame, rows)
    assert json.loads(text) == {**frame, "messages": rows}
    assert "\\u" not in text  # ensure_ascii off, as the socket's own encoder
    assert json.loads(resume._encode_history(frame, [])) == {**frame, "messages": []}


def test_get_chat_messages_since_applies_each_chats_floor(temp_db):
    slug = make_test_agent()
    task_store.create_chat("since-a", "user-admin", slug)
    task_store.create_chat("since-b", "user-admin", slug)
    a1 = task_store.add_chat_message("since-a", "user", "a1")
    b1 = task_store.add_chat_message("since-b", "user", "b1")
    a2 = task_store.add_chat_message("since-a", "assistant", "a2")
    b2 = task_store.add_chat_message("since-b", "assistant", "b2")
    rows = task_store.get_chat_messages_since({"since-a": a1, "since-b": b1})
    assert [r["id"] for r in rows] == [a2, b2]
    # b's own floor keeps b1 out even though a's lower floor lets the query see it.
    rows = task_store.get_chat_messages_since({"since-a": 0, "since-b": b1})
    assert [r["id"] for r in rows] == [a1, a2, b2]
    assert task_store.get_chat_messages_since({}) == []


class TestRunningBackground:
    """A history rebuilt from rows reads every stored spawn as finished: the
    frame names the background work of the chat that still runs, so a reload,
    a reconnect or a history the server re-sends keeps its badges."""

    def test_the_history_names_what_still_runs_and_only_then(self, temp_db, monkeypatch):
        from core.events import bg_command_state
        from core.session import session_state
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        cid = "chat-running-1"
        task_store.create_chat(cid, "user-admin", slug, "auto", model="test-model",
                               execution_path="claude-code-cli")
        task_store.add_chat_message(cid, "user", "go", author_sub="user-admin")
        reg = session_state.get_subagent_registry("s-running-1")
        reg.chat_id = cid
        reg.register_spawn("a1", "tuA1", label='"long reader" [a1]', description="long reader",
                           background=True)
        bgreg = bg_command_state.get_bg_command_registry("s-running-1")
        bgreg.chat_id = cid
        bgreg.register_spawn("b1", "tuB1", label="b1 — sleep", description="wait")

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                frame = await _until(ws, "chat_history")
                assert frame["running"] == {
                    "agents": [{"id": "tuA1", "description": "long reader"}],
                    "commands": [{"id": "tuB1", "description": "wait"}],
                    "delegates": [],
                }
                # A delta resume carries the list too.
                ws.client_send({"type": "client_info", "platform": "web", "history_deltas": True})
                ws.client_send({"type": "resume_chat", "chat_id": cid, "delta": True})
                delta = await _until(ws, "chat_history_delta")
                assert [a["id"] for a in delta["running"]["agents"]] == ["tuA1"]
                reg.mark_done("a1")
                bgreg.mark_done("b1")
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                assert "running" not in await _until(ws, "chat_history")
                ws.client_send({"type": "close"})
        try:
            run_ws_scenario(scenario)
        finally:
            session_state._subagent_registries.pop("s-running-1", None)
            bg_command_state._bg_command_registries.pop("s-running-1", None)

    def test_the_history_names_the_delegations_still_working_for_the_chat(self, temp_db, monkeypatch):
        # A delegation whose spawn row is older than the page: the task store
        # names it while its run is live, a terminal's caller included, and
        # not once the run ends.
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        cid = "chat-running-2"
        task_store.create_chat(cid, "user-admin", slug, "auto", model="test-model",
                               execution_path="claude-code-cli")
        task_store.add_chat_message(cid, "user", "go", author_sub="user-admin")
        task_store.create_dynamic_task(
            "dyn-lane1", slug, "long lane", "p", "cli", "delegate", None, None, None, 3600,
            "user-admin", on_complete_chat_id=cid)
        task_store.create_run("run-lane1", "dyn-lane1", slug, "manual", None, "p",
                              task_type="delegate", scope="user", created_by="user-admin")

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                frame = await _until(ws, "chat_history")
                assert frame["running"] == {
                    "agents": [], "commands": [],
                    "delegates": [{"id": "dyn-lane1", "description": "long lane", "agent": slug}],
                }
                set_status("run-lane1", status="completed")
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                assert "running" not in await _until(ws, "chat_history")
                ws.client_send({"type": "close"})
        run_ws_scenario(scenario)

    def test_the_warmup_history_names_them_too(self, temp_db, monkeypatch):
        # A chat's session starting up answers a resume with its own history
        # frame: an existing chat warms up too (a cold send, a lane's result
        # waking its caller, a move, the re-warm after the terminal switch),
        # and a reload then must not lose the badges of the other lanes.
        from core.session import warmup_registry
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        cid = "chat-running-3"
        task_store.create_chat(cid, "user-admin", slug, "auto", model="test-model",
                               execution_path="claude-code-cli")
        task_store.add_chat_message(cid, "user", "go", author_sub="user-admin")
        task_store.create_dynamic_task(
            "dyn-lane3", slug, "second lane", "p", "cli", "delegate", None, None, None, 3600,
            "user-admin", on_complete_chat_id=cid)
        task_store.create_run("run-lane3", "dyn-lane3", slug, "manual", None, "p",
                              task_type="delegate", scope="user", created_by="user-admin")
        monkeypatch.setitem(warmup_registry._inflight, cid,
                            warmup_registry.InflightWarmup(chat_id=cid, user_sub="user-admin", agent=slug))

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                frame = await _until(ws, "chat_history")
                assert frame["process_alive"] is True  # the warm-up's own frame
                assert frame["running"]["delegates"] == [
                    {"id": "dyn-lane3", "description": "second lane", "agent": slug}]
                ws.client_send({"type": "close"})
        run_ws_scenario(scenario)


def test_every_history_frame_takes_the_running_list_from_one_place():
    # Each function that builds a chat_history or chat_history_delta frame
    # adds the running list through background_frames.running_fields: a
    # sender without it empties the page's badges for the work older than
    # its rows.
    import ast
    from pathlib import Path
    root = Path(resume.__file__).parent.parent
    senders, missing = [], []
    for path in sorted(p for d in ("ws", "core", "services", "api") for p in (root / d).rglob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.AsyncFunctionDef | ast.FunctionDef):
                continue
            names = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
            if not names & {"CHAT_HISTORY", "CHAT_HISTORY_DELTA"} or path.name == "wire_events.py":
                continue
            senders.append(f"{path.name}:{fn.name}")
            calls = {n.func.id for n in ast.walk(fn)
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            if "running_fields" not in calls:
                missing.append(f"{path.name}:{fn.name}")
    assert len(senders) >= 3, senders
    assert missing == [], f"history frames built without running_fields: {missing}"


class _LingeringPump:
    """A pump whose producer finished (a self-wake turn a reload met as it
    ended) or one on a severed stream."""

    def __init__(self, sid: str) -> None:
        import asyncio
        self.session_id = sid
        self.is_done = False
        self.event_queue: asyncio.Queue = asyncio.Queue()
        self.producer = asyncio.get_running_loop().create_future()
        self.producer.set_result(None)
        self._task = None
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True


class _ReapLayer:
    def __init__(self, severed: bool, idle: float = 0.05, dead: bool = False) -> None:
        self.severed, self.idle, self.dead = severed, idle, dead

    def remote_stream_severed(self, sid: str) -> bool:
        return self.severed

    def session_idle_seconds(self, sid: str) -> float:
        return self.idle

    async def probe_session_process_dead(self, sid: str) -> bool:
        return self.dead

    async def prepare_resume(self, sid: str) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("layer_kw, ending", [
    ({"severed": False}, False),                          # a wake turn ending: quiet
    ({"severed": True}, True),                            # a severed stream
    ({"severed": False, "idle": 10**6}, True),            # silent past the hard ceiling
    ({"severed": False, "idle": 300, "dead": True}, True),   # stale, the process dead
    ({"severed": False, "idle": 300, "dead": False}, False),  # stale, the process alive
], ids=["finished", "severed", "hard-stale", "stale-dead", "stale-alive"])
async def test_a_finished_pump_is_reaped_quietly_and_an_unusable_one_ends_lost(
        monkeypatch, layer_kw, ending):
    from types import SimpleNamespace

    from core.events.stream_pump import _active_pumps
    from storage import database as store
    monkeypatch.setattr("core.concurrency.release_chat_slot", lambda sid: None)
    touched: list[dict] = []
    monkeypatch.setattr(store, "update_chat", lambda cid, **kw: touched.append(kw))
    pump = _LingeringPump("s-reap")
    _active_pumps["chat-reap"] = pump
    try:
        host = SimpleNamespace(layer=_ReapLayer(**layer_kw))
        await resume.ChatResumeMixin._reap_wedged_pump(host, "chat-reap", False, {})
        assert pump.aborted
        assert (not pump.event_queue.empty()) is ending
        assert not any("last_turn_aborted" in kw for kw in touched)
    finally:
        _active_pumps.pop("chat-reap", None)
