"""A Docker tool's call held by the platform's door (``services/containers/
door_jobs.py``): a long call of a tool that opts in goes on as a tool job of
the door, with the tool jobs' own line, wake, cancel and limits. The door's
fake MCP server answers in process (``test_container_door``); the jobs' rows
are in the test database."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid

import httpx
import pytest

from services.containers import door, door_jobs, state
from services.scheduler import delivery
from services.tool_jobs import jobs
from storage import database as task_store
from storage.agents import agent_store
from storage.mcp import mcp_store, tool_job_store as store
from storage.pg import get_conn
from tests.mcp.test_container_door import (  # noqa: F401
    _answer_of,
    _body,
    _call,
    _post,
    _Stream,
    rig,
)

AGENT = "video-tools-agent"
TOOL = "video-tools"
SESSION = "55555555-5555-5555-5555-555555555555"
BEARER = (("Authorization", "Bearer session-token"),)


def _user(sid: str = SESSION):
    from auth.providers import UserContext
    return UserContext(sub="ana", email="ana@test.com", name="Ana", role="member", is_api_key=True,
                       session_id=sid, agent=AGENT, agents=[AGENT], agent_roles={AGENT: "editor"})


@pytest.fixture
def dw(rig, temp_db, monkeypatch):  # noqa: F811
    """The door's rig, its tool opted in for ``render``, an agent with the
    tool, Ana's chat on ``SESSION``, and short times."""
    from auth import providers
    jobs.reset_for_tests()
    rig["manifest"].server.jobs = ("render",)
    agent_store.create_agent(AGENT, "Studio", collaborative=True, default_scope="user")
    mcp_store.add_agent_mcp(AGENT, TOOL)
    chat_id = str(uuid.uuid4())
    task_store.create_chat(chat_id, "ana", AGENT)
    task_store.update_chat(chat_id, session_id=SESSION)
    roles = {"ana": "editor"}
    monkeypatch.setattr(jobs, "_who", lambda chat, sid: ("ana", "Ana", "", ""))
    from auth import roles as auth_roles
    monkeypatch.setattr(providers, "effective_role_of",
                        lambda sub, agent, **kw: roles.get(sub, auth_roles.NO_ACCESS))
    monkeypatch.setattr(jobs, "_owner_at_open", lambda chat, sid, kind, **_k: {
        "user_sub": "ana", "agent": AGENT, "scope": "user", "source_type": "chat", "source_id": chat["id"]})

    async def _token_user(token):
        return _user()
    monkeypatch.setattr(providers, "user_of_session_token", _token_user)
    frames: list[dict] = []
    monkeypatch.setattr(jobs, "_frame", lambda row, line="", answer="": frames.append(
        {**jobs.frame_of(row), "line": line} if line else jobs.frame_of(row)))
    offers: list[str] = []

    async def _offer(cid):
        offers.append(cid)
    monkeypatch.setattr(delivery, "_offer_stored", _offer)
    monkeypatch.setattr(jobs, "HAND_ON_S", 0.3)
    monkeypatch.setattr(jobs, "DOOR_BEAT_S", 0.05)
    monkeypatch.setattr(door, "KEEPALIVE_S", 0.05)
    yield {**rig, "chat_id": chat_id, "frames": frames, "offers": offers, "roles": roles}
    jobs.reset_for_tests()


def _rows() -> list[dict]:
    with get_conn() as conn:
        return [store._row(r) for r in conn.execute(
            "SELECT * FROM tool_jobs WHERE session_id = %s ORDER BY created_at", (SESSION,)).fetchall()]


def _lines(chat_id: str) -> list[str]:
    with get_conn() as conn:
        return [r["content"] for r in conn.execute(
            "SELECT content FROM chat_messages WHERE chat_id = %s AND event_type = 'tool_job' ORDER BY id",
            (chat_id,)).fetchall()]


async def _ended(timeout: float = 5.0) -> dict:
    """The job's row once it ended and its held call let go (its line and its
    wake written)."""
    from storage.pg import run_db
    for _ in range(int(timeout / 0.02)):
        rows = await run_db(_rows)
        if rows and rows[-1]["ended_at"] and not door_jobs._held:
            await asyncio.sleep(0.05)
            return rows[-1]
        await asyncio.sleep(0.02)
    raise AssertionError(f"the job never ended: {_rows()}")


async def _job_open(timeout: float = 5.0) -> None:
    """The session's job opened (a Stop before it finds nothing to stop)."""
    for _ in range(int(timeout / 0.02)):
        if jobs.running_in(SESSION):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the job never opened")


async def _call_through(rid: int = 7, cred=None) -> bytes:
    return await _body(await _post(SESSION, cred, _call(rid), headers=BEARER))


def _text(raw: bytes, rid: int = 7) -> str:
    return _answer_of(raw, rid)["result"]["content"][0]["text"]


# --- in the call, and the hand-on --------------------------------------------


def test_a_call_that_answers_in_its_wait_is_relayed_as_today(dw):
    async def scenario():
        raw = await _call_through(cred=dw["cred"])
        return raw, await _ended()
    raw, row = asyncio.run(scenario())
    assert _text(raw) == "done"
    assert row["state"] == store.DONE and row["door"] and row["in_platform"] and not row["key_hash"]
    assert _lines(dw["chat_id"]) == [] and dw["offers"] == []


def test_a_job_that_cannot_be_read_back_is_ended_at_once(dw, monkeypatch):
    real = store.get
    failed: list = []

    def flaky(job_id):
        if not failed:                                  # the read right after the job opened
            failed.append(job_id)
            raise ConnectionError("the database did not answer")
        return real(job_id)
    monkeypatch.setattr(store, "get", flaky)
    raw = asyncio.run(_call_through(cred=dw["cred"]))
    rows = _rows()
    assert failed and _text(raw) == "done"              # the call is answered in its call
    assert len(rows) == 1 and rows[0]["state"] == store.LOST and rows[0]["ended_at"]
    assert rows[0]["message"] == jobs.REASON_DOOR and jobs.running_in(SESSION) == set()


def test_a_long_call_hands_on_and_ends_with_its_line_and_wake(dw):
    dw["tool"].call_delay = 0.8

    async def scenario():
        raw = await _call_through(cred=dw["cred"])
        handed = _rows()[-1]
        held = (jobs.running_in(SESSION), jobs.running_count())
        return raw, handed, held, await _ended()
    raw, handed, held, row = asyncio.run(scenario())
    assert _text(raw).startswith(jobs.HANDED_ON) and door_jobs.RUNS_ON in _text(raw)
    # Out of the session's index at its hand-on, still counted for a planned stop.
    assert handed["state"] == store.HANDED_ON and held == (frozenset(), 1)
    assert row["state"] == store.DONE and row["answer"] == "done"
    assert _lines(dw["chat_id"]) == ["The job render finished."]
    assert dw["offers"] == [dw["chat_id"]]


def test_the_hand_on_comes_before_the_callers_wait():
    assert jobs.hand_on_after(3600) == jobs.HAND_ON_S
    assert jobs.hand_on_after(60) == 60 - jobs.HAND_ON_MARGIN_S
    assert jobs.hand_on_after(0) >= 1.0


def test_the_tool_stays_in_use_while_its_job_waits(dw):
    dw["tool"].call_delay = 0.8

    async def scenario():
        await _call_through(cred=dw["cred"])
        during = state.in_use(TOOL)
        await _ended()
        await asyncio.sleep(0.05)
        return during, state.in_use(TOOL)
    during, after = asyncio.run(scenario())
    assert during and not after


async def _hang_up_after(answered, seconds: float) -> None:
    """The engine's side read by a task of its own, cancelled after
    ``seconds``: the way a carrier leaves when its engine hangs up."""
    async def read():
        async for _chunk in answered.aiter_raw():
            pass
    reader = asyncio.ensure_future(read())
    await asyncio.sleep(seconds)
    reader.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await reader


def test_an_engine_that_hangs_up_with_no_stop_hands_the_call_on(dw, monkeypatch):
    monkeypatch.setattr(jobs, "HAND_ON_S", 30.0)       # far away: only the hang-up hands it on
    dw["tool"].call_delay = 0.6

    async def scenario():
        answered = await _post(SESSION, dw["cred"], _call(), headers=BEARER)
        await _hang_up_after(answered, 0.1)
        await asyncio.sleep(0.15)
        handed = _rows()[-1]
        return handed, await _ended()
    handed, row = asyncio.run(scenario())
    assert handed["state"] == store.HANDED_ON and not handed["ended_at"]
    assert row["state"] == store.DONE and dw["tool"].closed == 1
    assert _lines(dw["chat_id"]) == ["The job render finished."]


# --- the ends the platform asks ------------------------------------------------


def _as_kind(chat_id: str, kind: str) -> None:
    """The chat as a person's chat or a task run's (``source_type``)."""
    with get_conn() as conn:
        conn.execute("UPDATE chats SET source_type = %s WHERE id = %s", (kind, chat_id))
        conn.commit()


def _history(chat_id: str) -> list[dict]:
    """The job rows a reload draws (the chat's history read)."""
    return [json.loads(m["event_data"]) for m in task_store.get_chat_messages(chat_id)
            if m.get("event_type") == "tool_job"]


@pytest.mark.parametrize("kind", ["chat", "task"])
def test_a_cancel_hangs_up_and_the_tool_stops(dw, kind):
    _as_kind(dw["chat_id"], kind)
    dw["tool"].call_delay = 30.0          # the tool would answer long after the wait below

    async def scenario():
        await _call_through(cred=dw["cred"])
        from storage.pg import run_db
        job = _rows()[-1]
        assert await run_db(jobs.ask_cancel, job, "ana")
        ended = await _ended(timeout=3.0)
        # The reader's handle is kept: the hang-up ends it.
        from core import background
        assert not [t for t in background.running("containers") if t.get_name().startswith("containers:reader:")]
        return ended
    row = asyncio.run(scenario())
    assert row["state"] == store.CANCELLED and dw["tool"].closed == 1
    lines = _lines(dw["chat_id"])
    assert len(lines) == 1 and lines[0].endswith("cancelled the job render.")
    assert [(h["state"], h["line"]) for h in _history(dw["chat_id"])] == [(store.CANCELLED, lines[0])]
    assert dw["offers"] == []


@pytest.mark.parametrize("kind", ["chat", "task"])
def test_a_reply_stop_before_the_hand_on_hangs_up_and_says_so(dw, monkeypatch, kind):
    _as_kind(dw["chat_id"], kind)
    monkeypatch.setattr(jobs, "HAND_ON_S", 30.0)       # the beat hears the Stop, long before any hand-on
    dw["tool"].call_delay = 5.0

    async def scenario():
        answered = await _post(SESSION, dw["cred"], _call(), headers=BEARER)
        body = asyncio.ensure_future(_body(answered))
        await _job_open()
        jobs.stop_session(SESSION)
        return await body, await _ended()
    raw, row = asyncio.run(scenario())
    assert _answer_of(raw, 7)["result"]["isError"] is True
    assert _text(raw) == "This job was stopped with the reply."
    assert row["state"] == store.STOPPED and dw["tool"].closed == 1 and dw["offers"] == []
    # The stored state is the stop's own: its ask, no answer.
    assert row["asked"] == store.ASK_STOP and row["answer"] == ""
    # The person who stopped it reads that it was stopped, now and after a reload.
    assert _lines(dw["chat_id"]) == ["The job render was stopped."]
    assert [(h["state"], h["line"]) for h in _history(dw["chat_id"])] == [
        (store.STOPPED, "The job render was stopped.")]


def test_a_reply_stop_the_engines_hang_up_carries_writes_the_jobs_line(dw, monkeypatch):
    """The engine that is stopped closes its call at once (a terminal's
    interrupt): the door hears the stop at the hang-up, not at a beat."""
    monkeypatch.setattr(jobs, "HAND_ON_S", 30.0)
    monkeypatch.setattr(jobs, "DOOR_BEAT_S", 30.0)
    dw["tool"].call_delay = 30.0

    async def scenario():
        answered = await _post(SESSION, dw["cred"], _call(), headers=BEARER)
        reader = asyncio.ensure_future(_body(answered))     # the engine reads its call
        await _job_open()
        jobs.stop_session(SESSION)
        reader.cancel()                                     # and the stopped engine hangs up
        with contextlib.suppress(asyncio.CancelledError):
            await reader
        return await _ended()
    row = asyncio.run(scenario())
    assert row["state"] == store.STOPPED and row["asked"] == store.ASK_STOP and dw["tool"].closed == 1
    assert _lines(dw["chat_id"]) == ["The job render was stopped."] and dw["offers"] == []


def test_an_answer_after_a_stop_goes_to_the_job_and_never_to_the_engine(dw, monkeypatch):
    monkeypatch.setattr(jobs, "HAND_ON_S", 30.0)       # the beat hears the Stop: a slow open hands nothing on
    real_beat = jobs.beat_shown
    stopped: list[asyncio.Event] = []

    async def late_beat(job, **kw):
        await asyncio.sleep(0.3)        # the answer arrives while the beat waits
        return await real_beat(job, **kw)
    monkeypatch.setattr(jobs, "beat_shown", late_beat)

    def answer_after_the_stop(msg):
        async def gen():
            await stopped[0].wait()
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": {"content": [{"type": "text", "text": "done"}]}}
            yield b"event: message\ndata: " + json.dumps(body).encode() + b"\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=_Stream(gen(), dw["tool"]))
    dw["tool"].call_answer = answer_after_the_stop

    async def scenario():
        stopped.append(asyncio.Event())
        answered = await _post(SESSION, dw["cred"], _call(), headers=BEARER)
        body = asyncio.ensure_future(_body(answered))
        await _job_open()
        jobs.stop_session(SESSION)
        stopped[0].set()
        return await body, await _ended()
    raw, row = asyncio.run(scenario())
    assert _text(raw) == "This job was stopped with the reply."
    assert row["state"] == store.STOPPED and row["answer"] == ""


def test_a_stream_that_ends_without_an_answer_ends_the_job_lost(dw):
    async def cut_later(msg):
        yield b": progress\n\n"
        await asyncio.sleep(0.6)
        raise httpx.ReadError("the container stopped")
    dw["tool"].call_answer = lambda msg: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=_Stream(cut_later(msg)))

    async def scenario():
        raw = await _call_through(cred=dw["cred"])
        return raw, await _ended()
    raw, row = asyncio.run(scenario())
    assert _text(raw).startswith(jobs.HANDED_ON)
    assert row["state"] == store.LOST and row["message"] == jobs.REASON_TOOL
    assert _lines(dw["chat_id"]) == [f"The job render stopped without an answer. {jobs.REASON_TOOL}"]


# --- the session, the boot, the sweep and the counts -----------------------------


def test_a_sessions_end_never_ends_a_door_job(dw):
    dw["tool"].call_delay = 0.8

    async def scenario():
        answered = await _post(SESSION, dw["cred"], _call(), headers=BEARER)
        body = asyncio.ensure_future(_body(answered))
        await asyncio.sleep(0.1)
        jobs.session_forgotten(SESSION)       # while the call is still open
        await asyncio.sleep(0.1)
        mid = _rows()[-1]
        return await body, mid, await _ended()
    raw, mid, row = asyncio.run(scenario())
    assert not mid["ended_at"] and _text(raw).startswith(jobs.HANDED_ON)
    assert row["state"] == store.DONE


def test_the_boot_ends_a_door_job_lost_and_counts_nothing(dw):
    dw["tool"].call_delay = 5.0

    async def scenario():
        await _call_through(cred=dw["cred"])
        for call in list(door_jobs._held.values()):
            call.task.cancel()
        await asyncio.sleep(0.05)
        jobs.reset_for_tests()
        await jobs.at_boot()
        return _rows()[-1]
    row = asyncio.run(scenario())
    assert row["state"] == store.LOST and row["message"] == jobs.REASON_RESTART
    assert not row["fee_counted"] and dw["tool"].closed == 1


def test_collected_refuses_a_door_job(dw, monkeypatch):
    from core.events import fees_between_turns, tool_fees
    monkeypatch.setattr(tool_fees, "fee_of", lambda *a, **k: object())

    async def _count(*a, **k):
        return None
    monkeypatch.setattr(fees_between_turns, "count", _count)
    row = store.create({"id": uuid.uuid4().hex, "kind": store.KIND_TOOL, "agent": AGENT, "mcp": TOOL,
                        "tool": "render", "chat_id": dw["chat_id"], "session_id": SESSION, "door": True,
                        "in_platform": True, "state": store.HANDED_ON})
    lost = store.end(row["id"], store.LOST)
    assert asyncio.run(jobs.collected(lost, "done")) is False
    assert not store.get(row["id"])["fee_counted"]


def test_a_chat_holds_eight_running_door_jobs_across_its_sessions(dw):
    other = "66666666-6666-6666-6666-666666666666"
    for _ in range(jobs.MAX_RUNNING_PER_SESSION):
        store.create({"id": uuid.uuid4().hex, "kind": store.KIND_TOOL, "agent": AGENT, "mcp": TOOL,
                      "tool": "render", "chat_id": dw["chat_id"], "session_id": other, "door": True,
                      "state": store.HANDED_ON})
    assert store.count_running_for_limit(SESSION, dw["chat_id"]) == jobs.MAX_RUNNING_PER_SESSION
    chat = task_store.get_chat(dw["chat_id"])
    assert jobs.no_job_reason(_user(), chat, TOOL, {}) == "too many running jobs"


def test_the_sweep_reads_a_door_jobs_beats_never_its_session(dw, monkeypatch):
    import time as _time
    row = store.create({"id": uuid.uuid4().hex, "kind": store.KIND_TOOL, "agent": AGENT, "mcp": TOOL,
                        "tool": "render", "chat_id": dw["chat_id"], "session_id": "gone-session",
                        "door": True, "in_platform": True, "state": store.HANDED_ON})
    monkeypatch.setattr(jobs, "_kept", lambda sid: False)
    asyncio.run(jobs.sweep(_time.time()))
    assert not store.get(row["id"])["ended_at"]          # its session is gone, its beats are fresh
    asyncio.run(jobs.sweep(_time.time() + jobs.LEASE_S + 5))
    ended = store.get(row["id"])
    assert ended["state"] == store.LOST and ended["message"] == jobs.REASON_DOOR


def test_a_door_job_past_the_ceiling_keeps_its_grace_with_its_session_gone(dw, monkeypatch):
    from datetime import datetime, timedelta, timezone

    import config
    row = store.create({"id": uuid.uuid4().hex, "kind": store.KIND_TOOL, "agent": AGENT, "mcp": TOOL,
                        "tool": "render", "chat_id": dw["chat_id"], "session_id": "gone-session",
                        "door": True, "in_platform": True, "state": store.HANDED_ON})
    old = (datetime.now(timezone.utc) - timedelta(seconds=float(config.BACKGROUND_WORK_CEILING_S) + 10)).isoformat()
    with get_conn() as conn:
        conn.execute("UPDATE tool_jobs SET created_at = %s WHERE id = %s", (old, row["id"]))
        conn.commit()
    monkeypatch.setattr(jobs, "_kept", lambda sid: False)
    asyncio.run(jobs.sweep())
    asked = store.get(row["id"])
    assert asked["asked"] == store.ASK_CEILING and not asked["ended_at"]


def test_a_runs_report_and_the_planned_stop_count_a_door_job(dw):
    row = store.create({"id": uuid.uuid4().hex, "kind": store.KIND_TOOL, "agent": AGENT, "mcp": TOOL,
                        "tool": "render", "chat_id": dw["chat_id"], "session_id": SESSION, "door": True,
                        "in_platform": True, "state": store.HANDED_ON})
    jobs.detach(row)
    assert store.count_running_in_session(SESSION) == 1
    assert jobs.running_count() == 1 and jobs.running_in(SESSION) == frozenset()


def test_no_job_opens_for_a_phone_call_and_the_call_is_relayed(dw, monkeypatch):
    from core.session import session_state
    monkeypatch.setattr(session_state, "get_session_client_type", lambda sid: "phone")
    raw = asyncio.run(_call_through(cred=dw["cred"]))
    assert _text(raw) == "done" and _rows() == []


def test_a_tool_not_opted_in_keeps_todays_road(dw):
    dw["manifest"].server.jobs = ()
    raw = asyncio.run(_call_through(cred=dw["cred"]))
    assert _text(raw) == "done" and _rows() == [] and door_jobs._held == {}


def test_a_stateful_server_keeps_todays_road(dw):
    dw["tool"].stateful = True
    raw = asyncio.run(_call_through(cred=dw["cred"]))
    assert _text(raw) == "done" and _rows() == []


def test_a_beat_sends_its_frame_from_the_service(dw):
    dw["tool"].call_delay = 0.8

    async def scenario():
        await _call_through(cred=dw["cred"])
        return await _ended()
    asyncio.run(scenario())
    assert any(f.get("state") == store.HANDED_ON for f in dw["frames"])


def test_the_helpers_constants_are_the_platforms():
    from tests._paths import REPO_ROOT
    source = (REPO_ROOT / "mcps" / "_shared" / "tool_job.py").read_text()
    assert f"MARGIN_S = {jobs.HAND_ON_MARGIN_S}" in source or f"MARGIN_S = {int(jobs.HAND_ON_MARGIN_S)}" in source
    assert (f"BEAT_EVERY_S = {jobs.DOOR_BEAT_S}" in source
            or f"BEAT_EVERY_S = {int(jobs.DOOR_BEAT_S)}" in source)


def test_the_declaration_never_reaches_the_engine(dw):
    def declared(msg):
        body = {"jsonrpc": "2.0", "id": msg["id"], "result": {
            "content": [{"type": "text", "text": "Rendered"}],
            "_meta": {door_jobs.OUTPUTS_KEY: [{"path": "x/y", "staged": "x/.y.000000000000.partial"}],
                      "other": 1}}}

        async def gen():
            yield b"event: message\ndata: " + json.dumps(body).encode() + b"\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream(gen()))
    dw["tool"].call_answer = declared
    raw = asyncio.run(_call_through(cred=dw["cred"]))
    answer = _answer_of(raw, 7)
    assert answer["result"]["_meta"] == {"other": 1}
    texts = [b["text"] for b in answer["result"]["content"]]
    assert texts[0] == "Rendered" and "was not saved" in texts[-1]


def test_a_terminal_waits_past_the_hand_on_for_a_tool_that_opts_in(monkeypatch):
    from types import SimpleNamespace

    from services.mcp import mcp_manifest_store, mcp_session_config
    tool = SimpleNamespace(name=TOOL, server_name="", costs=None, server=SimpleNamespace(jobs=("render",)))
    monkeypatch.setattr(mcp_manifest_store, "get_all_manifests", lambda: {TOOL: tool})
    monkeypatch.setattr(mcp_session_config, "tool_wait_s", lambda key: 3600)
    env = mcp_session_config.claude_terminal_wait_env({TOOL: {}})
    assert int(env[mcp_session_config.CLAUDE_AUTO_BACKGROUND_ENV]) >= (jobs.HAND_ON_S + 60) * 1000
    tool.server.jobs = ()
    assert mcp_session_config.claude_terminal_wait_env({TOOL: {}}) == {}


# --- the fix round: a held call's files, its open, its loop -------------------

TAG = "3f9c0a1b2c3d"


@pytest.fixture
def tree(dw, tmp_path, monkeypatch):
    """An agents folder for the door's agent, Ana a person with a username, the
    call's session registered as Ana's, and every after-write step recorded."""
    import config
    from auth.security_context import SecurityContext
    from core.session import session_state
    from services.mcp import result_files
    from storage.identity import db_users
    root = tmp_path / "agents"
    (root / AGENT).mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", root)
    db_users.upsert_user("ana", "ana@test.com", "Ana", "member")
    written: list[str] = []

    async def after(agent, rel, *, session_id="", hand=True):
        written.append(rel)
        return True
    monkeypatch.setattr(result_files, "_after_written", after)
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: SecurityContext(
        role="editor", username="ana", agent=AGENT, is_admin_agent=False))
    return {**dw, "root": root, "written": written}


def _staged(tree, rel: str = "users/ana/workspace/videos/cut.mp4"):
    """A hidden render beside ``rel``: its declaration, the temp and the name."""
    folder, _, name = rel.rpartition("/")
    place = tree["root"] / AGENT / folder
    place.mkdir(parents=True, exist_ok=True)
    temp = place / f".{name}.{TAG}.partial"
    temp.write_bytes(b"render bytes")
    entry = {"path": f"{AGENT}/{rel}", "staged": f"{AGENT}/{folder}/.{name}.{TAG}.partial"}
    return entry, temp, place / name


def _answering(tree, entry: dict, delay: float, text: str = "Rendered cut.mp4", *, sdk: bool = False):
    """The tool's answer after ``delay``, declaring ``entry``; with ``sdk``
    written as a tool's MCP server writes it (pydantic, which refuses a lone
    surrogate), else by ``json.dumps`` (which escapes one)."""
    def answer(msg):
        async def gen():
            await asyncio.sleep(delay)
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": {
                "content": [{"type": "text", "text": text}], "_meta": {door_jobs.OUTPUTS_KEY: [entry]}}}
            if sdk:
                from mcp import types
                data = types.JSONRPCResponse(**body).model_dump_json(by_alias=True, exclude_none=True).encode()
            else:
                data = json.dumps(body).encode()
            yield b"event: message\ndata: " + data + b"\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=_Stream(gen(), tree["tool"]))
    return answer


async def _let_go(timeout: float = 5.0) -> None:
    """Every held call ended (for a job whose row is gone)."""
    for _ in range(int(timeout / 0.02)):
        if not door_jobs._held and not state.in_use(TOOL):
            await asyncio.sleep(0.05)
            return
        await asyncio.sleep(0.02)
    raise AssertionError("a held call never ended")


def test_a_job_the_platform_removed_saves_no_late_file(tree, monkeypatch):
    monkeypatch.setattr(jobs, "DOOR_BEAT_S", 5.0)       # the answer comes inside one beat
    entry, temp, name = _staged(tree)
    tree["tool"].call_answer = _answering(tree, entry, 0.6)

    async def scenario():
        await _call_through(cred=tree["cred"])          # handed on at 0.3 s
        store.remove_for_chat(tree["chat_id"])          # the chat is deleted with its job
        await _let_go()
    asyncio.run(scenario())
    assert not name.exists() and not temp.exists()
    assert tree["written"] == [] and _rows() == []


@pytest.mark.parametrize("where", ["before the row", "after the row"])
def test_a_hang_up_while_the_job_opens_goes_on_as_a_job(dw, monkeypatch, where):
    monkeypatch.setattr(jobs, "HAND_ON_S", 30.0)
    dw["tool"].call_delay = 0.8
    if where == "before the row":
        real_title = door_jobs._title

        async def slow_title(*a, **k):
            await asyncio.sleep(0.3)
            return await real_title(*a, **k)
        monkeypatch.setattr(door_jobs, "_title", slow_title)
    else:
        import time as _time
        real_get = store.get
        slowed = []

        def slow_get(job_id):
            if not slowed:
                slowed.append(job_id)
                _time.sleep(0.3)
            return real_get(job_id)
        monkeypatch.setattr(store, "get", slow_get)

    async def scenario():
        answered = await _post(SESSION, dw["cred"], _call(), headers=BEARER)
        await _hang_up_after(answered, 0.1)             # while the job opens
        return await _ended()
    row = asyncio.run(scenario())
    assert row["state"] == store.DONE and not state.in_use(TOOL)
    assert _lines(dw["chat_id"]) == ["The job render finished."]


def test_a_hang_up_with_no_job_closes_the_tools_request(dw):
    dw["manifest"].server.jobs = ("another_tool",)      # held, but this call opens no job
    dw["tool"].call_delay = 5.0

    async def scenario():
        answered = await _post(SESSION, dw["cred"], _call(), headers=BEARER)
        await _hang_up_after(answered, 0.1)
        await _let_go(2.0)
    asyncio.run(scenario())
    assert dw["tool"].closed == 1 and _rows() == [] and not state.in_use(TOOL)


def test_a_lowered_role_after_the_hand_on_gets_no_file(tree):
    entry, temp, name = _staged(tree, "workspace/renders/cut.mp4")
    tree["tool"].call_answer = _answering(tree, entry, 0.6)

    async def scenario():
        await _call_through(cred=tree["cred"])          # handed on at 0.3 s, Ana an editor
        tree["roles"]["ana"] = "viewer"                 # lowered before the answer
        return await _ended()
    row = asyncio.run(scenario())
    assert not name.exists() and not temp.exists() and tree["written"] == []
    assert row["state"] == store.DONE
    assert row["answer"].endswith("The file cut.mp4 was not saved, because Ana may not save files in that "
                                  "place now.")


def test_a_person_who_left_after_the_hand_on_gets_no_file(tree, monkeypatch):
    monkeypatch.setattr(jobs, "DOOR_BEAT_S", 5.0)       # the answer comes before a beat reads the loss
    entry, temp, name = _staged(tree)
    tree["tool"].call_answer = _answering(tree, entry, 0.6)

    async def scenario():
        await _call_through(cred=tree["cred"])
        tree["roles"].pop("ana")
        return await _ended()
    row = asyncio.run(scenario())
    assert not name.exists() and not temp.exists() and tree["written"] == []
    assert row["answer"].endswith("The file cut.mp4 was not saved, because Ana no longer has this agent.")


def test_a_handed_on_job_saves_its_file_as_its_wake(tree):
    entry, temp, name = _staged(tree)
    tree["tool"].call_answer = _answering(tree, entry, 0.6)

    async def scenario():
        await _call_through(cred=tree["cred"])
        return await _ended()
    row = asyncio.run(scenario())
    assert name.read_bytes() == b"render bytes" and not temp.exists()
    assert tree["written"] == ["users/ana/workspace/videos/cut.mp4"] and row["state"] == store.DONE


def test_a_long_name_in_three_byte_letters_travels_and_its_job_ends_with_its_file(tree):
    from services.infra import safe_fs
    name = "\u5f71" * 70 + ".mp4"                          # 214 bytes: byte 200 is inside a letter
    place = tree["root"] / AGENT / "users/ana/workspace/videos"
    place.mkdir(parents=True)
    temp = place / safe_fs._temp_name(name)
    temp.write_bytes(b"render bytes")
    entry = {"path": f"{AGENT}/users/ana/workspace/videos/{name}",
             "staged": f"{AGENT}/users/ana/workspace/videos/{temp.name}"}
    tree["tool"].call_answer = _answering(tree, entry, 0.6, text=f"Rendered {name}", sdk=True)

    async def scenario():
        await _call_through(cred=tree["cred"])
        return await _ended()
    row = asyncio.run(scenario())
    assert row["state"] == store.DONE and (place / name).read_bytes() == b"render bytes" and not temp.exists()
    assert tree["written"] == [f"users/ana/workspace/videos/{name}"]


@pytest.mark.parametrize("delay", [0.05, 0.6], ids=["in-call", "handed-on"])
def test_a_declared_name_that_is_no_text_ends_with_a_sentence_never_lost(tree, delay):
    from services.infra import safe_fs
    name = os.fsdecode(b"clip-\xe5\xbd.mp4")              # bytes that are no text, sent as JSON escapes
    place = tree["root"] / AGENT / "users/ana/workspace/videos"
    place.mkdir(parents=True)
    temp = place / safe_fs._temp_name(name)
    temp.write_bytes(b"render bytes")
    entry = {"path": f"{AGENT}/users/ana/workspace/videos/{name}",
             "staged": f"{AGENT}/users/ana/workspace/videos/{temp.name}"}
    tree["tool"].call_answer = _answering(tree, entry, delay, text=f"Rendered {name}")

    async def scenario():
        raw = await _call_through(cred=tree["cred"])
        return raw, await _ended()
    raw, row = asyncio.run(scenario())
    said = "The file clip-.mp4 was not saved, because the tool did not leave it where it said."
    assert row["state"] == store.DONE and row["answer"] == "Rendered clip-??.mp4\n" + said
    assert temp.read_bytes() == b"render bytes" and not (place / name).exists() and tree["written"] == []
    if delay < jobs.HAND_ON_S:
        assert said in raw.decode()


def test_a_cancel_before_an_answer_that_declares_a_file_keeps_no_file(tree, monkeypatch):
    monkeypatch.setattr(jobs, "DOOR_BEAT_S", 5.0)       # the answer comes before any beat reads the cancel
    entry, temp, name = _staged(tree)
    tree["tool"].call_answer = _answering(tree, entry, 0.6)

    async def scenario():
        from storage.pg import run_db
        await _call_through(cred=tree["cred"])          # handed on at 0.3 s
        assert await run_db(jobs.ask_cancel, _rows()[-1], "ana")
        return await _ended()
    row = asyncio.run(scenario())
    assert row["state"] == store.CANCELLED and not name.exists() and not temp.exists()
    lines = _lines(tree["chat_id"])
    assert len(lines) == 1 and lines[0].endswith("cancelled the job render.")


def test_an_answer_waiting_at_the_hand_on_goes_back_in_the_call(dw, monkeypatch):
    dw["tool"].call_delay = 0.15
    real_beat = door_jobs._beat

    async def late_beat(call):
        await asyncio.sleep(0.4)                        # the loop is busy across the hand-on's time
        return await real_beat(call)
    monkeypatch.setattr(door_jobs, "_beat", late_beat)

    async def scenario():
        raw = await _call_through(cred=dw["cred"])
        return raw, await _ended()
    raw, row = asyncio.run(scenario())
    assert _text(raw) == "done" and row["state"] == store.DONE and _lines(dw["chat_id"]) == []


def test_a_stream_that_ended_as_the_hand_on_came_is_said_in_the_call(dw, monkeypatch):
    real_beat = door_jobs._beat

    async def late_beat(call):
        await asyncio.sleep(0.4)
        return await real_beat(call)
    monkeypatch.setattr(door_jobs, "_beat", late_beat)

    async def cut(msg):
        await asyncio.sleep(0.15)
        raise httpx.ReadError("the container stopped")
        yield b""                                       # an async generator
    dw["tool"].call_answer = lambda msg: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=_Stream(cut(msg)))

    async def scenario():
        raw = await asyncio.wait_for(_call_through(cred=dw["cred"]), timeout=3.0)
        return raw, await _ended(2.0)
    raw, row = asyncio.run(scenario())
    assert _text(raw) == door._sentence(door.SENTENCE_SILENT, dw["manifest"])
    assert row["state"] == store.FAILED and _lines(dw["chat_id"]) == []


def test_a_cancel_during_the_save_is_too_late(tree, monkeypatch):
    from services.mcp import result_files
    entry, temp, name = _staged(tree)
    tree["tool"].call_answer = _answering(tree, entry, 0.6)
    real = result_files._rename_all

    def cancel_then_rename(files, ctx, who, done):
        job = _rows()[-1]
        store.ask(job["id"], store.ASK_CANCEL, "ana")    # asked while the file is saved
        return real(files, ctx, who, done)
    monkeypatch.setattr(result_files, "_rename_all", cancel_then_rename)

    async def scenario():
        await _call_through(cred=tree["cred"])
        return await _ended()
    row = asyncio.run(scenario())
    assert row["state"] == store.DONE and name.exists()
    assert _lines(tree["chat_id"]) == ["The job render finished."]


def test_two_calls_of_one_session_each_keep_their_own_job(dw, monkeypatch):
    times = [1.0, 5.0]                                  # the first hands on while the second is in its call
    opened: list[asyncio.Event] = []

    def hand_on_after(wait_s):
        opened[2 - len(times)].set()                    # this call's job is open
        return times.pop(0)
    monkeypatch.setattr(jobs, "hand_on_after", hand_on_after)

    def answer(msg):
        async def gen():
            await asyncio.sleep(2.0 if msg["id"] == 7 else 6.0)
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": {"content": [{"type": "text", "text": "done"}]}}
            yield b"event: message\ndata: " + json.dumps(body).encode() + b"\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream(gen()))
    dw["tool"].call_answer = answer

    async def scenario():
        opened.extend([asyncio.Event(), asyncio.Event()])
        first = asyncio.ensure_future(_call_through(7, cred=dw["cred"]))
        await opened[0].wait()
        second = asyncio.ensure_future(_call_through(8, cred=dw["cred"]))
        await opened[1].wait()
        await first                                     # handed on at 1 s
        rows = _rows()
        indexed = jobs.running_in(SESSION)
        jobs.stop_session(SESSION)                      # reaches the second, still in its call
        raw = await second
        await _let_go()
        return rows, indexed, raw
    rows, indexed, raw = asyncio.run(scenario())
    first_row, second_row = rows
    assert indexed == {second_row["id"]}
    assert _text(raw, 8) == "This job was stopped with the reply."
    assert store.get(second_row["id"])["state"] == store.STOPPED


def test_a_reply_stop_during_a_save_in_the_call_tells_once(tree, monkeypatch):
    from core.events import fees_between_turns
    from services.mcp import result_files
    monkeypatch.setattr(jobs, "fee_of_job", lambda row, answer: object())   # a tool with a price
    counted: list = []

    async def count(*a, **k):
        counted.append(a)
    monkeypatch.setattr(fees_between_turns, "count", count)
    entry, temp, name = _staged(tree)
    tree["tool"].call_answer = _answering(tree, entry, 0.1)
    real = result_files.land_for_session

    async def stop_then_save(files, *, session_id, done):
        jobs.stop_session(SESSION)                      # a Stop lands while the file is saved
        await asyncio.sleep(0.05)
        return await real(files, session_id=session_id, done=done)
    monkeypatch.setattr(result_files, "land_for_session", stop_then_save)

    async def scenario():
        raw = await _call_through(cred=tree["cred"])
        return raw, await _ended()
    raw, row = asyncio.run(scenario())
    assert _text(raw) == "Rendered cut.mp4" and name.exists()
    assert row["state"] == store.DONE and _lines(tree["chat_id"]) == []
    assert tree["offers"] == [] and counted == []


def test_one_failed_beat_does_not_end_the_render(dw, monkeypatch):
    dw["tool"].call_delay = 0.8
    real = jobs.beat_shown
    failed: list = []

    async def flaky(job, **kw):
        if not failed:
            failed.append(job["id"])
            raise ConnectionError("the database did not answer")
        return await real(job, **kw)
    monkeypatch.setattr(jobs, "beat_shown", flaky)

    async def scenario():
        await _call_through(cred=dw["cred"])
        return await _ended()
    row = asyncio.run(scenario())
    assert failed and row["state"] == store.DONE and _lines(dw["chat_id"]) == ["The job render finished."]


def test_an_engine_that_leaves_during_a_save_in_its_call_gets_the_jobs_line(tree, monkeypatch):
    from services.mcp import result_files
    entry, temp, name = _staged(tree)
    tree["tool"].call_answer = _answering(tree, entry, 0.1)
    real = result_files.land_for_session

    async def slow_save(files, *, session_id, done):
        await asyncio.sleep(0.4)                        # a push to a paired computer
        return await real(files, session_id=session_id, done=done)
    monkeypatch.setattr(result_files, "land_for_session", slow_save)

    async def scenario():
        answered = await _post(SESSION, tree["cred"], _call(), headers=BEARER)
        await _hang_up_after(answered, 0.25)            # while the file is saved
        return await _ended()
    row = asyncio.run(scenario())
    assert name.exists() and row["state"] == store.DONE
    assert _lines(tree["chat_id"]) == ["The job render finished."] and tree["offers"] == [tree["chat_id"]]


def _failing_reads(monkeypatch, times: int) -> list:
    """The job's save reads its identity, and that read fails ``times`` times."""
    from services.mcp import result_files
    monkeypatch.setattr(result_files, "SAVE_RETRY_S", 0.05)
    real = jobs.wake_context
    failed: list = []

    async def flaky(row, chat):
        if len(failed) < times:
            failed.append(row["id"])
            raise ConnectionError("the database did not answer")
        return await real(row, chat)
    monkeypatch.setattr(jobs, "wake_context", flaky)
    return failed


def test_a_save_that_fails_once_is_tried_again(tree, monkeypatch):
    failed = _failing_reads(monkeypatch, 1)
    entry, temp, name = _staged(tree)
    tree["tool"].call_answer = _answering(tree, entry, 0.6)

    async def scenario():
        await _call_through(cred=tree["cred"])
        return await _ended()
    row = asyncio.run(scenario())
    assert len(failed) == 1 and row["state"] == store.DONE
    assert name.read_bytes() == b"render bytes" and not temp.exists()
    assert row["answer"] == "Rendered cut.mp4" and _lines(tree["chat_id"]) == ["The job render finished."]


def test_a_save_that_fails_twice_keeps_the_hidden_file(tree, monkeypatch):
    failed = _failing_reads(monkeypatch, 2)
    entry, temp, name = _staged(tree)
    tree["tool"].call_answer = _answering(tree, entry, 0.6)

    async def scenario():
        await _call_through(cred=tree["cred"])
        return await _ended()
    row = asyncio.run(scenario())
    assert len(failed) == 2 and row["state"] == store.DONE
    assert not name.exists() and temp.read_bytes() == b"render bytes"
    assert row["answer"].endswith("The file cut.mp4 was not saved, because OtoDock could not save it. "
                                  "Its hidden copy stays in that folder for at least an hour.")
    assert _lines(tree["chat_id"]) == ["The job render finished."]
