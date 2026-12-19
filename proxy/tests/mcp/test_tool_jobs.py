"""A tool's own job (services/tool_jobs/jobs.py, api/mcp/tool_jobs.py): where
a job opens and for whom, what its pass reaches, how it ends and who is told,
who may cancel it, and what ends it across a Stop, a close, a boot and the
sweep."""

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth.providers import UserContext, get_current_user
from services.scheduler import delivery
from services.tool_jobs import jobs
from storage import database as task_store
from storage.agents import agent_store
from storage.chat import db_chat_wakes
from storage.mcp import mcp_store, tool_job_store as store
from storage.pg import get_conn

AGENT = "studio"
MCP = "video-gen-mcp"
SESSION = "44444444-4444-4444-4444-444444444444"


def _session_user(sid: str = SESSION, agent: str = AGENT, sub: str = "ana") -> UserContext:
    return UserContext(sub=sub, email="ana@test.com", name="Ana", role="member", is_api_key=True,
                       session_id=sid, agent=agent, agents=[agent], agent_roles={agent: "editor"})


@pytest.fixture
def world(temp_db, monkeypatch):
    """An agent with the video tool, a chat whose session is ``SESSION``, and
    the session's person Ana; the wake's offer and the frames recorded."""
    jobs.reset_for_tests()
    agent_store.create_agent(AGENT, "Studio", collaborative=True, default_scope="user")
    mcp_store.add_agent_mcp(AGENT, MCP)
    chat_id = str(uuid.uuid4())
    task_store.create_chat(chat_id, "ana", AGENT)
    task_store.update_chat(chat_id, session_id=SESSION)
    monkeypatch.setattr(jobs, "_who", lambda chat, sid: ("ana", "Ana", "", ""))
    from auth import providers
    monkeypatch.setattr(providers, "effective_role_of", lambda sub, agent, **kw: "editor")
    monkeypatch.setattr(jobs, "_owner_at_open", lambda chat, sid, kind, **_k: {
        "user_sub": "ana", "agent": AGENT, "scope": "user", "source_type": "chat", "source_id": chat["id"]})
    frames: list[dict] = []
    monkeypatch.setattr(jobs, "_frame", lambda row, line="", answer="": frames.append(
        {**jobs.frame_of(row), "line": line, "answer": answer} if line else jobs.frame_of(row)))
    offers: list[str] = []

    async def _offer(chat_id: str) -> None:
        offers.append(chat_id)
    monkeypatch.setattr(delivery, "_offer_stored", _offer)

    from api.mcp import tool_jobs as api
    app = FastAPI()
    app.include_router(api.router)
    app.state.user = _session_user()

    async def _current_user():
        return app.state.user
    app.dependency_overrides[get_current_user] = _current_user
    client = TestClient(app)
    yield type("World", (), {"client": client, "app": app, "chat_id": chat_id, "frames": frames,
                             "offers": offers})
    jobs.reset_for_tests()


def _open(w, **body) -> dict:
    payload = {"mcp": MCP, "tool": "generate_video", "title": "Seedance 2.5 clip, 10 seconds",
               "arguments": {"prompt": "a harbour at dawn", "duration_seconds": 10}}
    payload.update(body)
    r = w.client.post(f"/v1/agents/{AGENT}/tool-jobs", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def _post(w, job: dict, step: str, body: dict | None = None, key: str | None = None):
    return w.client.post(f"/v1/agents/{AGENT}/tool-jobs/{job['job']}/{step}", json=body or {},
                         headers={"X-Tool-Job-Key": job["key"] if key is None else key})


def _stored_wakes(chat_id: str) -> list[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT pending_delegate_wake FROM chats WHERE id = %s", (chat_id,)).fetchone()
    return db_chat_wakes.wake_records(row["pending_delegate_wake"] or "")


def _lines(chat_id: str) -> list[dict]:
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT content, event_type, event_data FROM chat_messages WHERE chat_id = %s AND event_type = 'tool_job' "
            "ORDER BY id", (chat_id,)).fetchall()]


# ---------------------------------------------------------------------------
# Where a job opens, and for whom
# ---------------------------------------------------------------------------

def test_a_job_opens_for_a_chats_session_with_the_platforms_record(world):
    from services.mcp.mcp_session_config import tool_wait_s
    out = _open(world)
    # The tool's declared limit when its manifest is loaded, else the engines' least.
    assert out["job"] and out["key"] and out["wait_s"] == tool_wait_s(MCP) > 0
    row = store.get(out["job"])
    assert row["chat_id"] == world.chat_id and row["session_id"] == SESSION
    assert row["person"] == "ana" and row["owner"]["user_sub"] == "ana"
    assert row["key_hash"] != out["key"] and out["key"] not in str(row)
    assert jobs.running_in(SESSION) == {out["job"]}
    assert world.frames == []           # a job shows from its first beat


@pytest.mark.parametrize("why", ["phone", "meeting", "app", "external", "no chat", "another agent's chat",
                                 "no tool", "too many", "large arguments"])
def test_no_job_opens_where_nobody_can_take_its_result(world, monkeypatch, why):
    from core.session import session_state
    body: dict = {}
    if why in ("phone", "meeting", "app"):
        monkeypatch.setattr(session_state, "get_session_client_type", lambda sid: why)
    elif why == "external":
        u = _session_user()
        u.external_claim = "phone:+30"
        monkeypatch.setattr(type(u), "is_external", property(lambda self: True))
        world.app.state.user = u
    elif why == "no chat":
        world.app.state.user = _session_user(sid=str(uuid.uuid4()))
    elif why == "another agent's chat":
        with get_conn() as conn:
            conn.execute("UPDATE chats SET agent = 'another' WHERE id = %s", (world.chat_id,))
            conn.commit()
    elif why == "no tool":
        mcp_store.remove_agent_mcp(AGENT, MCP)
    elif why == "too many":
        for _ in range(jobs.MAX_RUNNING_PER_SESSION):
            assert _open(world)["job"]
    else:
        body = {"arguments": {"prompt": "x" * (store.ARGUMENTS_MAX + 10)}}
    out = _open(world, **body)
    assert out["job"] == "" and "key" not in out and out["wait_s"] > 0


# ---------------------------------------------------------------------------
# The job's pass
# ---------------------------------------------------------------------------

def test_a_job_pass_reaches_its_own_job_alone(world):
    job = _open(world)
    other = _open(world)
    assert _post(world, job, "beat", {"fraction": 0.1}, key=other["key"]).status_code == 404
    assert _post(world, job, "beat", {"fraction": 0.1}, key="").status_code == 404
    world.app.state.user = _session_user(sid=str(uuid.uuid4()))
    assert _post(world, job, "beat", {"fraction": 0.1}).status_code == 404
    world.app.state.user = _session_user()
    assert _post(world, job, "beat", {"fraction": 0.1}).json() == {"go": True, "why": ""}


def test_a_job_ends_when_its_person_loses_the_agent(world, monkeypatch):
    from auth import providers, roles
    job = _open(world)
    _post(world, job, "hand-on")
    monkeypatch.setattr(providers, "effective_role_of", lambda sub, agent, **kw: roles.NO_ACCESS)
    assert _post(world, job, "beat", {"fraction": 0.5}).json() == {
        "go": False, "why": "ended", "say": "The platform ended this job. Its person no longer has the agent."}
    assert store.get(job["job"])["asked"] == store.ASK_NO_PERSON
    # Its tool obeys and ends it "cancelled": the line reads the cause, nothing is counted.
    _post(world, job, "finish", {"outcome": "cancelled", "answer": ""})
    row = store.get(job["job"])
    assert row["state"] == store.LOST and not row["fee_counted"]
    assert _lines(world.chat_id)[0]["content"].endswith("stopped without an answer. Its person no longer has the agent.")


def test_a_job_ends_when_its_agent_loses_the_tool(world):
    job = _open(world)
    mcp_store.remove_agent_mcp(AGENT, MCP)
    assert _post(world, job, "beat").json() == {
        "go": False, "why": "ended", "say": "The platform ended this job. The agent no longer has this tool."}
    assert store.get(job["job"])["asked"] == store.ASK_NO_TOOL


# ---------------------------------------------------------------------------
# The end, its line and its wake
# ---------------------------------------------------------------------------

def test_a_handed_on_job_ends_with_its_line_then_one_wake(world):
    job = _open(world)
    assert _post(world, job, "hand-on").json()["go"] is True
    for _ in range(2):
        assert _post(world, job, "finish", {"outcome": "done", "answer": "Saved to: clip.mp4"}).status_code == 200
    lines = _lines(world.chat_id)
    assert [x["content"] for x in lines] == ["The job Seedance 2.5 clip, 10 seconds finished."]
    wakes = _stored_wakes(world.chat_id)
    assert len(wakes) == 1 and "Saved to: clip.mp4" in wakes[0]["prompt"]
    assert world.offers == [world.chat_id]
    assert jobs.running_in(SESSION) == frozenset()
    # An open chat gets the line on the end's frame, once its row is written;
    # the row holds the event with its type, which history rebuilds.
    assert [(f["line"], f["answer"]) for f in world.frames if f.get("line")] == [
        (lines[0]["content"], "Saved to: clip.mp4")]
    stored = json.loads(lines[0]["event_data"])
    assert stored["type"] == "tool_job" and stored["line"] == lines[0]["content"] and stored["state"] == "done"


def test_a_jobs_wake_keeps_the_cap_of_its_session(world, monkeypatch):
    from auth import providers
    monkeypatch.setattr(providers, "work_cap", lambda u, agent: "member")
    job = _open(world)
    _post(world, job, "hand-on")
    _post(world, job, "finish", {"outcome": "done", "answer": "ok"})
    assert _stored_wakes(world.chat_id)[0].get("cap") == "member"


def test_a_jobs_end_writes_its_line_even_when_its_wake_fails(world, monkeypatch):
    async def _fails(*a, **kw):
        raise RuntimeError("the wake store is down")
    monkeypatch.setattr(delivery, "store_job_result", _fails)
    job = _open(world)
    _post(world, job, "hand-on")
    _post(world, job, "finish", {"outcome": "failed", "answer": "fal refused the prompt"})
    assert [x["content"] for x in _lines(world.chat_id)] == ["The job Seedance 2.5 clip, 10 seconds failed."]
    assert store.get(job["job"])["state"] == store.FAILED


def test_a_call_that_answered_with_its_result_tells_the_chat_nothing_more(world):
    job = _open(world)
    _post(world, job, "finish", {"outcome": "done", "answer": "Saved", "answered_in_call": True})
    assert _lines(world.chat_id) == [] and _stored_wakes(world.chat_id) == []


# ---------------------------------------------------------------------------
# The cancel
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sub,role,opens,code", [
    ("ana", "member", True, 0),            # the job's person
    ("nikos", "manager", True, 0),         # a manager who may open the chat
    ("nikos", "manager", False, 404),      # a manager who cannot open the chat
    ("admin", "admin", True, 0),
    ("maria", "member", True, 403),        # a member who sees the chat
    ("vera", "viewer", True, 403),
])
def test_a_job_is_cancelled_by_those_who_may_open_its_chat_and_stop_its_reply(world, monkeypatch, sub, role,
                                                                                opens, code):
    from core.session import visibility
    job = store.get(_open(world)["job"])
    chat = task_store.get_chat(world.chat_id)
    monkeypatch.setattr(visibility, "can_access_chat", lambda u, c, **kw: opens)
    monkeypatch.setattr(visibility, "role_on", lambda u, agent: role)
    u = UserContext(sub=sub, email="", name=sub, role="member")
    status, sentence = jobs.cancel_refusal(job, chat, u)
    assert status == code
    if code == 403:
        assert sentence == "Only Ana or a manager of this agent can cancel this job."


def test_a_cancelled_job_writes_its_line_and_leaves_a_note(world, monkeypatch):
    from core.session import visibility
    job = _open(world)
    _post(world, job, "hand-on")
    monkeypatch.setattr(visibility, "can_access_chat", lambda u, c, **kw: True)
    monkeypatch.setattr(visibility, "role_on", lambda u, agent: "manager")
    world.app.state.user = UserContext(sub="nikos", email="", name="Nikos", role="member")
    monkeypatch.setattr(jobs, "_name_of", lambda sub, agent: "Nikos")
    assert world.client.post(f"/v1/tool-jobs/{job['job']}/cancel").status_code == 200
    world.app.state.user = _session_user()
    assert _post(world, job, "beat").json() == {
        "go": False, "why": "cancel", "say": "Nikos cancelled this job. Do not make it again."}
    _post(world, job, "finish", {"outcome": "cancelled", "answer": ""})
    assert [x["content"] for x in _lines(world.chat_id)] == [
        "Nikos cancelled the job Seedance 2.5 clip, 10 seconds."]
    # A tool that asks again after the end is told who ended it.
    assert _post(world, job, "beat").json() == {
        "go": False, "why": "ended", "say": "Nikos cancelled this job. Do not make it again."}
    wakes = _stored_wakes(world.chat_id)
    assert len(wakes) == 1 and wakes[0]["kind"] == db_chat_wakes.WAKE_NOTE and world.offers == []


# ---------------------------------------------------------------------------
# What the platform ends
# ---------------------------------------------------------------------------

def test_a_reply_stop_asks_the_sessions_open_jobs_to_stop(world):
    job = _open(world)
    jobs.stop_session(SESSION)
    stopped = {"go": False, "why": "stop", "say": "This job was stopped with the reply."}
    assert _post(world, job, "hand-on").json() == stopped
    assert _post(world, job, "beat").json() == stopped


def _as_kind(chat_id: str, kind: str) -> None:
    """The chat as a person's chat or a task run's (``source_type``)."""
    with get_conn() as conn:
        conn.execute("UPDATE chats SET source_type = %s WHERE id = %s", (kind, chat_id))
        conn.commit()


@pytest.mark.parametrize("kind", ["chat", "task"])
@pytest.mark.parametrize("how", ["stop before the hand-on", "cancel after it"])
def test_a_stop_and_a_cancel_each_write_one_line_the_reload_draws(world, monkeypatch, kind, how):
    _as_kind(world.chat_id, kind)
    monkeypatch.setattr(jobs, "_name_of", lambda sub, agent: "Nikos")
    job = _open(world)
    if how == "stop before the hand-on":
        jobs.stop_session(SESSION)
        assert _post(world, job, "hand-on").json()["go"] is False
        _post(world, job, "finish", {"outcome": "stopped", "answer": ""})
        state, ask, line = store.STOPPED, store.ASK_STOP, "The job Seedance 2.5 clip, 10 seconds was stopped."
    else:
        _post(world, job, "hand-on")
        store.ask(job["job"], store.ASK_CANCEL, "nikos")
        _post(world, job, "finish", {"outcome": "cancelled", "answer": ""})
        state, ask, line = store.CANCELLED, store.ASK_CANCEL, "Nikos cancelled the job Seedance 2.5 clip, 10 seconds."
    row = store.get(job["job"])
    assert (row["state"], row["asked"], row["answer"]) == (state, ask, "")
    assert [x["content"] for x in _lines(world.chat_id)] == [line]
    drawn = [json.loads(m["event_data"]) for m in task_store.get_chat_messages(world.chat_id)
             if m.get("event_type") == "tool_job"]
    assert [(d["state"], d["line"]) for d in drawn] == [(state, line)]
    # The agent reads it with the next message; nobody is woken.
    wakes = _stored_wakes(world.chat_id)
    assert len(wakes) == 1 and wakes[0]["kind"] == db_chat_wakes.WAKE_NOTE and world.offers == []


def test_a_stop_marked_before_its_ask_is_written_still_writes_its_line(world):
    """The end can land before the Stop's ask reaches the row (a Stop just
    before a beat): the ask ``finish`` read tells the chat."""
    job = _open(world)
    jobs._stop_marked.add(job["job"])       # marked at the Stop; its row's ask not yet written
    _post(world, job, "finish", {"outcome": "stopped", "answer": ""})
    row = store.get(job["job"])
    assert row["state"] == store.STOPPED and row["asked"] == ""
    assert [x["content"] for x in _lines(world.chat_id)] == ["The job Seedance 2.5 clip, 10 seconds was stopped."]


def test_a_reply_stop_leaves_a_job_already_handed_on(world):
    job = _open(world)
    _post(world, job, "hand-on")
    jobs.stop_session(SESSION)
    assert _post(world, job, "beat").json() == {"go": True, "why": ""}


@pytest.mark.parametrize("asked,by_the_job", [
    (store.ASK_CANCEL, False),     # a cancel the work never heard: the call's own answer counts it
    (store.ASK_CEILING, False),    # an ask of the platform's own, the same
    (store.ASK_STOP, True),        # a Stop cuts the call's answer: the job counts it
])
def test_a_call_that_answered_in_its_call_after_a_late_ask_is_counted_once(world, counted, asked, by_the_job):
    job = _open(world)
    store.ask(job["job"], asked, "nikos")
    _post(world, job, "finish", {"outcome": "done", "answer": "Saved to: clip.mp4", "answered_in_call": True,
                                 "made": True})
    assert len(counted) == (1 if by_the_job else 0)


@pytest.mark.asyncio
async def test_a_closed_session_ends_its_jobs_at_once(world):
    import asyncio
    import time

    from core.session import session_state
    from tests._timing import bound
    job = _open(world)
    await session_state.forget_closed(SESSION)
    assert jobs.running_in(SESSION) == frozenset()
    # The end is a spawned task: its row first, then its line.
    deadline = time.monotonic() + bound(10)
    while not (store.get(job["job"])["ended_at"] and _lines(world.chat_id)):
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    row = store.get(job["job"])
    assert row["state"] == store.LOST
    assert "stopped without an answer" in _lines(world.chat_id)[0]["content"]


@pytest.mark.asyncio
async def test_a_chat_being_deleted_hears_nothing_from_its_job(world, monkeypatch):
    from core.events import input_queue
    job = _open(world)
    _post(world, job, "hand-on")
    monkeypatch.setattr(input_queue, "deleting", lambda chat_id: chat_id == world.chat_id)
    assert await jobs.end(store.get(job["job"]), store.LOST, reason=jobs.REASON_PROGRAM)
    assert _lines(world.chat_id) == [] and _stored_wakes(world.chat_id) == []


@pytest.mark.asyncio
async def test_a_direct_llm_job_and_a_press_job_end_lost_at_the_boot(world, monkeypatch):
    from services.infra import platform_marks
    monkeypatch.setattr(jobs, "_in_platform", lambda sid: True)
    direct = _open(world)["job"]
    monkeypatch.setattr(jobs, "_in_platform", lambda sid: False)
    machine = _open(world)["job"]
    press = store.create({"id": uuid.uuid4().hex, "kind": store.KIND_PRESS, "agent": AGENT, "mcp": MCP,
                          "tool": "generate_video", "app_id": "app-1"})["id"]
    monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot(stamped=True, clean_stop=True,
                                                                     down_since=datetime.now(timezone.utc)))
    await jobs.at_boot()
    assert store.get(direct)["state"] == store.LOST and store.get(press)["state"] == store.LOST
    assert store.get(machine)["state"] == store.CALLING
    assert jobs.running_in(SESSION) == {machine}
    assert world.offers == []    # stored for the boot's own redelivery


@pytest.mark.asyncio
async def test_a_job_after_a_restore_ends_lost_and_wakes_nobody(world, monkeypatch):
    from services.infra import platform_marks
    job = _open(world)
    _post(world, job, "hand-on")
    monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot(stamped=True, restored=True))
    await jobs.at_boot()
    assert store.get(job["job"])["state"] == store.LOST
    assert len(_lines(world.chat_id)) == 1 and _stored_wakes(world.chat_id) == []


@pytest.mark.asyncio
async def test_the_sweep_ends_a_job_whose_session_is_neither_live_nor_kept(world, monkeypatch):
    from core.session import session_state
    from core.session.state import liveness
    job = _open(world)
    monkeypatch.setattr(liveness, "session_is_live", lambda sid: False)
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: object())
    await jobs.sweep()
    assert store.get(job["job"])["state"] == store.CALLING     # kept: a computer that signs in late
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: None)
    await jobs.sweep()
    assert store.get(job["job"])["state"] == store.LOST


@pytest.mark.asyncio
async def test_a_removed_jobs_session_is_let_go_at_the_sweep(world, monkeypatch):
    """Its chat was deleted under it. A job that opens while the sweep reads
    the store keeps its entry."""
    from core.session.state import liveness
    gone = _open(world)
    monkeypatch.setattr(liveness, "session_is_live", lambda sid: True)
    assert jobs.running_in(SESSION) == {gone["job"]}
    store.remove_for_chat(world.chat_id)
    read = store.running

    def _racing_open() -> list[dict]:
        jobs._index_add("another-session", "opened-meanwhile")
        return read()
    monkeypatch.setattr(store, "running", _racing_open)
    await jobs.sweep()
    assert jobs.running_in(SESSION) == frozenset()
    assert jobs.running_in("another-session") == {"opened-meanwhile"}


@pytest.mark.asyncio
async def test_a_job_ends_at_its_ceiling(world, monkeypatch):
    import time

    from core.session.state import liveness
    job = _open(world)
    monkeypatch.setattr(liveness, "session_is_live", lambda sid: True)
    await jobs.sweep(now=time.time() + 3 * 3600)
    row = store.get(job["job"])
    assert row["state"] == store.LOST and row["message"] == jobs.REASON_CEILING


def test_a_running_job_keeps_its_session_from_every_close(world):
    """The one answer, ``holds_session``, read by the remote reaper, the
    evictor, a terminal's reaper and the closes at a turn's end."""
    import time

    from core.remote import remote_reaper
    from core.session import background_leash, interactive_registry
    assert not background_leash.holds_session(SESSION)
    job = _open(world)
    assert background_leash.holds_session(SESSION)
    assert remote_reaper._idle_session_has_pending_work(SESSION, time.monotonic(), 900.0)
    terminal = type("T", (), {"session_id": SESSION, "question_parked": False, "idle_seconds": 1200.0,
                              "token_expires_at": 0.0, "turn_open": False, "_background_reported": False})()
    assert interactive_registry.reap_spare_reason(terminal, 900.0) == "background-pending"
    assert background_leash.background_pending_count(SESSION) == 0
    _post(world, job, "finish", {"outcome": "done", "answer": "ok", "answered_in_call": True})
    assert not background_leash.holds_session(SESSION)


def test_a_running_job_is_its_persons_work_in_the_chat(world, monkeypatch):
    """The rule: while Ana's job runs, the others wait with today's sentence
    and a manager is warned, as for a background command."""
    from core.session import session_manager, turn_holder
    chat = {"id": world.chat_id, "session_id": SESSION, "agent": AGENT}
    layer = type("L", (), {"session_idle_seconds": lambda self, sid: 5.0})()
    monkeypatch.setattr(session_manager, "live_session",
                        lambda sid: type("H", (), {"layer": layer})())
    assert turn_holder.background_work(chat) is None
    job = _open(world)
    now = turn_holder.background_work(chat)
    assert now is not None and job["job"] in now.token[2]
    h = turn_holder.Holder("ana", "Ana")
    assert turn_holder.work_refusal(h, "maria", "member") == (
        "Ana is working in this chat. Please wait until the agent has finished.")
    assert turn_holder.work_refusal(h, "nikos", "manager") == ""
    assert turn_holder.work_warning(h) == "Ana is working in this chat. Send your message again to stop that work and go on."


def test_a_sessions_pass_reaches_its_own_agents_job_routes_alone():
    from auth.external_endpoints import is_session_endpoint_allowed as allowed
    assert allowed("POST", "/v1/agents/studio/tool-jobs", "studio")
    for step in ("beat", "hand-on", "finish", "collected"):
        assert allowed("POST", f"/v1/agents/studio/tool-jobs/abc123/{step}", "studio")
    assert not allowed("POST", "/v1/agents/studio/tool-jobs", "other")
    assert not allowed("POST", "/v1/agents/studio/tool-jobs/abc123/collected", "other")
    assert not allowed("GET", "/v1/agents/studio/tool-jobs", "studio")
    assert not allowed("POST", "/v1/tool-jobs/abc123/cancel", "studio")


# ---------------------------------------------------------------------------
# The count
# ---------------------------------------------------------------------------

@pytest.fixture
def counted(world, monkeypatch):
    """The job's tool priced 0.5 a call (a hand-on answer has no price), and
    every count the between-turns writer is handed."""
    from core.events import fees_between_turns, tool_fees
    out: list[tuple[str, float, dict]] = []

    def _fee(name, args, answer):
        if name != f"mcp__{MCP}__generate_video" or answer.startswith(jobs.HANDED_ON):
            return None
        return tool_fees.Fee(amount=0.5, provider="video-gen", model="seedance-2.5", tool="generate_video", mcp=MCP)
    monkeypatch.setattr(tool_fees, "fee_of", _fee)

    async def _count(chat_id, fee, owner):
        out.append((chat_id, fee.amount, owner))
    monkeypatch.setattr(fees_between_turns, "count", _count)
    return out


def test_a_job_is_counted_once_on_the_owner_written_at_its_open(world, counted, monkeypatch):
    job = _open(world)
    _post(world, job, "hand-on")
    # The worker continued for another round: an owner read now would be another.
    monkeypatch.setattr(jobs, "_owner_at_open", lambda chat, sid, kind, **_k: {"user_sub": "maria"})
    for _ in range(2):
        _post(world, job, "finish", {"outcome": "done", "answer": "Saved to: clip.mp4"})
    assert [(c, a, o["user_sub"]) for c, a, o in counted] == [(world.chat_id, 0.5, "ana")]
    assert store.get(job["job"])["fee_counted"] is True


def test_a_call_that_answered_with_its_result_is_not_counted_again_by_its_job(world, counted):
    job = _open(world)
    _post(world, job, "finish", {"outcome": "done", "answer": "Saved to: clip.mp4", "answered_in_call": True})
    assert counted == []    # the pump counts the call's own answer


def test_a_finish_after_a_stop_is_counted_by_the_job_whatever_the_tool_says(world, counted):
    """Its work was made (the tool says so): the job counts it, though the
    tool says the call answered."""
    job = _open(world)
    jobs.stop_session(SESSION)
    _post(world, job, "finish", {"outcome": "stopped", "answer": "Saved to: clip.mp4", "answered_in_call": True,
                                 "made": True})
    assert [a for _c, a, _o in counted] == [0.5]


@pytest.mark.parametrize("outcome,asked", [
    ("stopped", "stop"),      # a reply's Stop before the vendor was asked
    ("cancelled", "cancel"),  # a cancel the vendor took in time
])
def test_a_stopped_or_cancelled_job_whose_work_was_not_made_books_nothing(world, counted, monkeypatch, outcome,
                                                                         asked):
    job = _open(world)
    _post(world, job, "hand-on")
    store.ask(job["job"], asked, "nikos")
    _post(world, job, "finish", {"outcome": outcome, "answer": "fal may still make this clip.", "made": False})
    row = store.get(job["job"])
    assert counted == [] and not row["fee_counted"] and row["state"] == outcome


def test_a_stopped_job_whose_clip_is_fetched_later_books_once(world, counted):
    job = _open(world)
    _post(world, job, "hand-on")
    store.ask(job["job"], store.ASK_CANCEL, "nikos")
    _post(world, job, "finish", {"outcome": "cancelled", "answer": "", "made": False})
    url = f"/v1/agents/{AGENT}/tool-jobs/{job['job']}/collected"
    assert world.client.post(url, json={"answer": "Saved to: clip.mp4"}).json() == {"counted": True}
    assert world.client.post(url, json={"answer": "Saved to: clip.mp4"}).json() == {"counted": False}
    assert [a for _c, a, _o in counted] == [0.5]


@pytest.mark.asyncio
async def test_an_ended_job_is_counted_once_when_its_work_is_collected(world, counted):
    job = _open(world)
    _post(world, job, "hand-on")
    running = _open(world)
    await jobs.end(store.get(job["job"]), store.LOST, reason=jobs.REASON_PROGRAM)
    assert counted == []    # nothing made was said
    # Another session of the agent, for the job's person, with no key.
    world.app.state.user = _session_user(sid="55555555-5555-5555-5555-555555555555")
    url = f"/v1/agents/{AGENT}/tool-jobs/{{}}/collected"
    assert world.client.post(url.format(running["job"]), json={"answer": "Saved to: a.mp4"}).json() == {
        "counted": False}
    assert world.client.post(url.format(job["job"]), json={"answer": "Saved to: clip.mp4"}).json() == {"counted": True}
    assert world.client.post(url.format(job["job"]), json={"answer": "Saved to: clip.mp4"}).json() == {
        "counted": False}
    assert [a for _c, a, _o in counted] == [0.5]
    world.app.state.user = _session_user(sid="55555555-5555-5555-5555-555555555555", sub="maria")
    assert world.client.post(url.format(job["job"]), json={"answer": "Saved to: clip.mp4"}).status_code == 404


# ---------------------------------------------------------------------------
# An end the platform makes: the computer away, the boot, the ceiling
# ---------------------------------------------------------------------------

def _aged(job_id: str, *, opened_ago: float, heard_ago: float = 0.0, machine: str = "") -> None:
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        conn.execute("UPDATE tool_jobs SET created_at = %s, last_seen = %s, machine_id = %s WHERE id = %s",
                     ((now - timedelta(seconds=opened_ago)).isoformat(),
                      (now - timedelta(seconds=heard_ago)).isoformat(), machine, job_id))
        conn.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["lease", "backstop"])
async def test_a_job_whose_computer_went_away_says_so_at_every_door(world, monkeypatch, door):
    from core.session import session_state
    from core.session.state import liveness
    from services.remote import away_day
    job = _open(world)
    _post(world, job, "hand-on")
    _aged(job["job"], opened_ago=600, heard_ago=400, machine="laptop-1")
    monkeypatch.setattr(away_day, "away", lambda machine_id: object() if machine_id == "laptop-1" else None)
    # The lease: a session held for its computer stays live. The backstop: neither live nor kept.
    monkeypatch.setattr(liveness, "session_is_live", lambda sid: door == "lease")
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: object() if door == "lease" else None)
    await jobs.sweep()
    row = store.get(job["job"])
    assert row["state"] == store.LOST and row["message"] == jobs.REASON_AWAY
    assert _lines(world.chat_id)[0]["content"].endswith(jobs.REASON_AWAY)


@pytest.mark.asyncio
async def test_a_finish_after_the_platform_ended_the_job_counts_its_made_work_once(world, counted):
    job = _open(world)
    _post(world, job, "hand-on")
    await jobs.end(store.get(job["job"]), store.LOST, reason=jobs.REASON_AWAY)
    assert counted == []
    made = {"outcome": "done", "answer": "Saved to: clip.mp4", "made": True}
    # "late": the tool's own end was not the job's, so its record of the work stays for a fetch.
    assert _post(world, job, "finish", made).json() == {"ok": True, "late": True, "counted": True}
    assert _post(world, job, "finish", made).json() == {"ok": True, "late": True, "counted": False}
    assert [a for _c, a, _o in counted] == [0.5]
    other = _open(world)
    _post(world, other, "hand-on")
    await jobs.end(store.get(other["job"]), store.LOST, reason=jobs.REASON_AWAY)
    nothing = {"outcome": "stopped", "answer": "", "made": False}
    assert _post(world, other, "finish", nothing).json() == {"ok": True, "late": True, "counted": False}


@pytest.mark.asyncio
async def test_the_boot_starts_each_jobs_lease_again(world, monkeypatch):
    """A platform away a few minutes: the job's session comes back before
    its tool's first beat, and the first sweep ends nothing."""
    from core.session.state import liveness
    from services.infra import platform_marks
    job = _open(world)
    _post(world, job, "hand-on")
    _aged(job["job"], opened_ago=900, heard_ago=400)
    monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot())
    monkeypatch.setattr(liveness, "session_is_live", lambda sid: True)
    await jobs.at_boot()
    await jobs.sweep()
    assert store.get(job["job"])["state"] == store.HANDED_ON


@pytest.mark.asyncio
async def test_a_job_past_its_ceiling_ends_whatever_its_tool_says(world, monkeypatch):
    import config
    from core.session.state import liveness
    job = _open(world)
    _post(world, job, "hand-on")
    ceiling = float(config.BACKGROUND_WORK_CEILING_S)
    monkeypatch.setattr(liveness, "session_is_live", lambda sid: True)
    _aged(job["job"], opened_ago=ceiling + 10, heard_ago=0)       # past it, its tool still beating
    await jobs.sweep()
    row = store.get(job["job"])
    assert row["asked"] == store.ASK_CEILING and not row["ended_at"]
    _aged(job["job"], opened_ago=ceiling + jobs.CEILING_GRACE_S + 10, heard_ago=0)
    await jobs.sweep()
    row = store.get(job["job"])
    assert row["state"] == store.LOST and row["message"] == jobs.REASON_CEILING
    assert jobs.running_in(SESSION) == frozenset()


@pytest.mark.asyncio
async def test_a_tool_that_obeys_its_ceiling_ends_its_job_with_the_ceilings_reason(world, monkeypatch):
    import config
    from core.session.state import liveness
    job = _open(world)
    _post(world, job, "hand-on")
    monkeypatch.setattr(liveness, "session_is_live", lambda sid: True)
    _aged(job["job"], opened_ago=float(config.BACKGROUND_WORK_CEILING_S) + 10, heard_ago=0)
    await jobs.sweep()
    assert _post(world, job, "beat").json() == {
        "go": False, "why": "ended", "say": "The platform ended this job. The two hour time limit expired."}
    _post(world, job, "finish", {"outcome": "cancelled", "answer": ""})
    row = store.get(job["job"])
    assert row["state"] == store.LOST and row["message"] == jobs.REASON_CEILING
    assert _lines(world.chat_id)[0]["content"].endswith(jobs.REASON_CEILING)


# ---------------------------------------------------------------------------
# Every close a running job keeps its session from
# ---------------------------------------------------------------------------

def test_a_keys_turn_does_not_leave_a_session_that_holds_a_job(world, monkeypatch):
    """A person's own message after a key's turn recycles the session only
    when nothing it started runs: a job it started keeps it."""
    from types import SimpleNamespace

    from core.session import key_rows
    from ws.dashboard_chat_send import ChatSendMixin
    monkeypatch.setattr(key_rows, "marked", lambda sid: True)
    conn = SimpleNamespace(session_id=SESSION, chat_id=world.chat_id)
    assert ChatSendMixin._a_key_left_the_session(conn) is True
    _open(world)
    assert ChatSendMixin._a_key_left_the_session(conn) is False


_EVERY_CLOSE = [
    ("core/remote/remote_reaper.py", "_idle_session_has_pending_work", "holds_session"),
    ("core/concurrency_scan.py", "consider", "holds_session"),
    ("core/layers/direct/session.py", "_reap_idle_direct_pass", "holds_session"),
    ("core/session/interactive_registry.py", "reap_spare_reason", "holds_session"),
    ("core/session/chat_rebuild.py", "_wake_place", "holds_session"),
    ("services/scheduler/wake_session.py", "_spawn_wake_session", "holds_session"),
    ("api/public/key_turns.py", "_session_ready", "holds_session"),
    ("api/public/key_turns.py", "_give_back_the_device", "holds_session"),
    ("ws/dashboard_chat_send.py", "_a_key_left_the_session", "holds_session"),
    ("startup_drain.py", "_background", "tool_jobs.running_count"),
    ("services/scheduler/task_run.py", "_stamp_end", "tool_job_store.count_running_in_session"),
]


@pytest.mark.parametrize("path,function,reads", _EVERY_CLOSE)
def test_every_close_and_count_reads_the_running_jobs(path, function, reads):
    """The behaviour of two closes is tested above; each of the others reads
    the one answer too, so a close that falls back to the background count
    alone (a job's session closed under it) fails here."""
    import ast

    from tests._paths import REPO_ROOT
    source = (REPO_ROOT / "proxy" / path).read_text()
    found = [n for n in ast.walk(ast.parse(source))
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == function]
    assert len(found) == 1, f"{path}: {function} is not there once"
    assert reads in ast.get_source_segment(source, found[0]), f"{path}: {function} does not read {reads}"


# ---------------------------------------------------------------------------
# The rules' names, held
# ---------------------------------------------------------------------------

def test_a_reply_stop_reaches_the_sessions_job_through_its_one_note(world):
    from core.session import chat_rebuild
    job = _open(world)
    chat_rebuild.note_stopped(world.chat_id, SESSION, by="platform")
    assert _post(world, job, "hand-on").json()["why"] == "stop"


@pytest.mark.asyncio
async def test_a_reply_stop_leaves_a_handed_on_jobs_row_alone(world):
    import asyncio
    job = _open(world)
    _post(world, job, "hand-on")
    jobs.stop_session(SESSION)
    await asyncio.sleep(0.3)        # the stop's spawned write lands
    assert store.get(job["job"])["asked"] == ""


def test_the_first_ask_stays(world):
    job = _open(world)
    assert store.ask(job["job"], store.ASK_STOP, "ana") is True
    assert store.ask(job["job"], store.ASK_CANCEL, "nikos") is False
    assert store.ask(job["job"], store.ASK_CEILING, "") is False
    assert store.get(job["job"])["asked"] == store.ASK_STOP


@pytest.mark.asyncio
async def test_a_job_of_another_agent_is_never_collected(world, counted):
    job = _open(world)
    _post(world, job, "hand-on")
    await jobs.end(store.get(job["job"]), store.LOST, reason=jobs.REASON_AWAY)
    world.app.state.user = _session_user(sid="66666666-6666-6666-6666-666666666666", agent="another")
    r = world.client.post(f"/v1/agents/another/tool-jobs/{job['job']}/collected", json={"answer": "Saved to: a.mp4"})
    assert r.status_code == 404 and counted == []


def test_a_chats_running_jobs_are_read_by_those_who_may_open_it(world, monkeypatch):
    from core.session import visibility
    _post(world, _open(world), "beat")
    world.app.state.user = UserContext(sub="nikos", email="", name="Nikos", role="member")
    monkeypatch.setattr(visibility, "can_access_chat", lambda u, c, **kw: False)
    assert world.client.get(f"/v1/chats/{world.chat_id}/tool-jobs").status_code == 404
    monkeypatch.setattr(visibility, "can_access_chat", lambda u, c, **kw: True)
    assert len(world.client.get(f"/v1/chats/{world.chat_id}/tool-jobs").json()["jobs"]) == 1


def test_a_press_job_is_read_only_while_its_app_may_be_opened(world, monkeypatch):
    from api.apps import apps
    from services.tool_jobs import press
    job_id = press.open_job({"id": "app-1", "agent": AGENT}, {"id": "go", "mcp": MCP, "tool": "generate_video"}, {},
                            presser="nikos", flight="x", owner={})
    world.app.state.user = UserContext(sub="nikos", email="", name="Nikos", role="member")
    monkeypatch.setattr(apps, "_visible_row", lambda app_id, u: {"id": "app-1"})
    assert world.client.get(f"/v1/apps/app-1/jobs/{job_id}").json() == {"status": "running", "job": job_id}
    monkeypatch.setattr(apps, "_visible_row", lambda app_id, u: None)
    assert world.client.get(f"/v1/apps/app-1/jobs/{job_id}").status_code == 404
    jobs._press_running.discard(job_id)


@pytest.mark.asyncio
async def test_the_lease_leaves_a_job_whose_session_is_only_kept(world, monkeypatch):
    """A computer that has not signed in again since a restart: its session
    is kept, not live, and its job waits for it."""
    from core.session import session_state
    from core.session.state import liveness
    job = _open(world)
    _post(world, job, "hand-on")
    _aged(job["job"], opened_ago=900, heard_ago=600)
    monkeypatch.setattr(liveness, "session_is_live", lambda sid: False)
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: object())
    await jobs.sweep()
    assert store.get(job["job"])["state"] == store.HANDED_ON


@pytest.mark.asyncio
async def test_a_stopped_job_nobody_asked_tells_the_chat_nothing(world):
    job = _open(world)
    _post(world, job, "hand-on")
    await jobs.end(store.get(job["job"]), store.STOPPED)
    assert _lines(world.chat_id) == [] and _stored_wakes(world.chat_id) == []


@pytest.mark.asyncio
async def test_ended_rows_go_after_a_week_and_a_press_answer_after_ten_minutes(world):
    from datetime import timedelta

    from services.tool_jobs import press
    old, young = _open(world), _open(world)
    for j in (old, young):
        _post(world, j, "hand-on")
        await jobs.end(store.get(j["job"]), store.LOST, reason=jobs.REASON_PROGRAM)
    pressed_old = press.open_job({"id": "app-1", "agent": AGENT}, {"id": "go"}, {}, presser="ana", flight="a", owner={})
    pressed_new = press.open_job({"id": "app-1", "agent": AGENT}, {"id": "go"}, {}, presser="ana", flight="b", owner={})
    for j in (pressed_old, pressed_new):
        press.end_job(j, {"status": "done", "result": "ok"})
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        for job_id, ago in ((old["job"], timedelta(days=8)), (young["job"], timedelta(days=6)),
                            (pressed_old, timedelta(minutes=11)), (pressed_new, timedelta(minutes=9))):
            conn.execute("UPDATE tool_jobs SET ended_at = %s WHERE id = %s", ((now - ago).isoformat(), job_id))
        conn.commit()
    await jobs.sweep()
    left = {job_id for job_id in (old["job"], young["job"], pressed_old, pressed_new) if store.get(job_id)}
    assert left == {young["job"], pressed_new}


def test_a_tools_wait_is_its_declared_limit_else_the_engines_least(monkeypatch):
    from types import SimpleNamespace

    from services.mcp import mcp_manifest_store, mcp_session_config
    monkeypatch.setattr(mcp_manifest_store, "get_manifest_by_config_key", lambda name: SimpleNamespace(
        server=SimpleNamespace(tool_timeout_sec=600)) if name == "slow" else None)
    assert mcp_session_config.tool_wait_s("slow") == 600
    assert mcp_session_config.tool_wait_s("plain") == 60



# ---------------------------------------------------------------------------
# A job's work named for later: a draft's record (row 30)
# ---------------------------------------------------------------------------

@pytest.fixture
def video_costs(monkeypatch):
    """The video tool's own price rules, as its manifest names them."""
    from types import SimpleNamespace

    from services.mcp import mcp_registry
    from tests._paths import CUSTOM_MCPS
    block = mcp_registry._parse_costs_block(
        json.loads((CUSTOM_MCPS / MCP / "manifest.json").read_text())["costs"], MCP)
    real = mcp_registry.get_all_manifests
    monkeypatch.setattr(mcp_registry, "get_all_manifests", lambda: {**real(), MCP: SimpleNamespace(costs=block)})


def _drafted(world, ref: str = "d-1", keep_until: str = "") -> dict:
    keep_until = keep_until or (datetime.now(timezone.utc) + timedelta(days=14)).date().isoformat()
    job = _open(world, arguments={"prompt": "a harbour at dawn", "model": "seedance-2.5", "duration_seconds": 10,
                                  "draft": True, "reference_seconds": 4})
    r = _post(world, job, "finish", {"outcome": "done", "answer": f"Draft id {ref}.", "answered_in_call": True,
                                     "made": True, "ref": ref, "keep_until": keep_until})
    assert r.status_code == 200, r.text
    return job


def test_a_drafts_record_is_read_by_its_agent_and_person_alone(world, video_costs):
    """It answers the arguments the tool's price reads, never the person's
    words."""
    _drafted(world)
    url = f"/v1/agents/{AGENT}/tool-jobs/kept/d-1?mcp={MCP}"
    got = world.client.get(url)
    assert got.status_code == 200
    assert got.json() == {"tool": "generate_video", "ref": "d-1", "keep_until": got.json()["keep_until"],
                          "arguments": {"model": "seedance-2.5", "duration_seconds": 10, "draft": True,
                                        "reference_seconds": 4}}
    assert world.client.get(f"/v1/agents/{AGENT}/tool-jobs/kept/d-2?mcp={MCP}").status_code == 404
    assert world.client.get(f"/v1/agents/{AGENT}/tool-jobs/kept/d-1?mcp=other-mcp").status_code == 404
    world.app.state.user = _session_user(sid="55555555-5555-5555-5555-555555555555", sub="nikos")
    assert world.client.get(url).status_code == 404
    world.app.state.user = _session_user(sid="55555555-5555-5555-5555-555555555555", agent="other")
    assert world.client.get(f"/v1/agents/other/tool-jobs/kept/d-1?mcp={MCP}").status_code == 404


@pytest.mark.asyncio
async def test_a_drafts_row_lives_until_it_can_no_longer_be_finished(world):
    job = _drafted(world)
    ended = datetime.fromisoformat(store.get(job["job"])["ended_at"])
    await jobs.sweep(now=(ended + timedelta(days=8)).timestamp())
    assert store.get(job["job"]) is not None          # past the week, inside its fourteen days
    await jobs.sweep(now=(ended + timedelta(days=16)).timestamp())
    assert store.get(job["job"]) is None


@pytest.mark.parametrize("body", [{"ref": "d 1;drop"}, {"keep_until": "2027-13-40"}, {"keep_until": "2099-01-01"}])
def test_a_kept_name_or_day_out_of_shape_is_refused(world, body):
    job = _open(world)
    r = _post(world, job, "finish", {"outcome": "done", "answer": "ok", "made": True, "ref": "d-1",
                                     "keep_until": (datetime.now(timezone.utc) + timedelta(days=14)).date().isoformat(),
                                     **body})
    assert r.status_code == 422


def test_the_first_job_that_names_a_draft_keeps_its_record(world, video_costs):
    """A program with the session's pass can open a job of its own and claim a
    draft's name for it: the record stays the one the draft's own call wrote."""
    _drafted(world)
    other = _open(world, arguments={"model": "seedance-2.5", "duration_seconds": 4, "draft": True})
    _post(world, other, "finish", {"outcome": "done", "answer": "", "made": True, "ref": "d-1",
                                   "keep_until": (datetime.now(timezone.utc) + timedelta(days=14)).date().isoformat()})
    got = world.client.get(f"/v1/agents/{AGENT}/tool-jobs/kept/d-1?mcp={MCP}").json()
    assert got["arguments"]["duration_seconds"] == 10


# ---------------------------------------------------------------------------
# The central rule on the platform's side: the provider's word, the settled end
# ---------------------------------------------------------------------------

SAVED_ANSWER = "Generated a 10s video. Saved to: /w/generated-assets/video_1.mp4."
FAL_NOTE = "fal may still make this clip. Collect it with fetch_video and the id req-1."


def _stopped(world, ask: str = "stop") -> dict:
    job = _open(world)
    _post(world, job, "hand-on")
    store.ask(job["job"], ask, "nikos" if ask == "cancel" else "")
    return job


def _settle_end(world, job, settled: str, **body) -> None:
    payload = {"outcome": "stopped", "answer": SAVED_ANSWER if settled == "saved" else "", "made": settled != "none",
               "settled": settled, "noun": "video", "saved_in": "generated-assets" if settled == "saved" else ""}
    payload.update(body)
    assert _post(world, job, "finish", payload).status_code == 200


def test_the_count_is_kept_when_the_look_begins(world, counted):
    job = _stopped(world)
    assert _post(world, job, "beat", {"made": True}).status_code == 200
    row = store.get(job["job"])
    assert [a for _c, a, _o in counted] == [0.5] and row["made"] and row["fee_counted"] and not row["ended_at"]


def test_a_count_from_the_providers_word_is_never_counted_again(world, counted):
    """Every later door meets the one count: the job's own end, a late end,
    a fetch's collect and a second word."""
    job = _stopped(world)
    _post(world, job, "beat", {"made": True})
    _post(world, job, "beat", {"made": True})
    _settle_end(world, job, "saved")
    _post(world, job, "finish", {"outcome": "stopped", "answer": SAVED_ANSWER, "made": True})
    url = f"/v1/agents/{AGENT}/tool-jobs/{job['job']}/collected"
    assert world.client.post(url, json={"answer": SAVED_ANSWER}).json() == {"counted": False}
    assert [a for _c, a, _o in counted] == [0.5]


@pytest.mark.asyncio
@pytest.mark.parametrize("ended,counts", [
    ("done in its call", []),           # the reply priced the call
    ("lost", [0.5]),                    # ended uncounted: the word counts it once, as a late end does
])
async def test_a_word_on_an_ended_job_follows_the_late_ends_rule(world, counted, ended, counts):
    job = _open(world)
    if ended == "done in its call":
        _post(world, job, "finish", {"outcome": "done", "answer": SAVED_ANSWER, "answered_in_call": True})
    else:
        _post(world, job, "hand-on")
        await jobs.end(store.get(job["job"]), store.LOST, reason=jobs.REASON_AWAY)
    _post(world, job, "beat", {"made": True})
    _post(world, job, "beat", {"made": True})
    assert [a for _c, a, _o in counted] == counts


@pytest.mark.asyncio
async def test_a_restart_during_the_look_counts_the_job_once(world, counted):
    """The provider's word is kept on the row: an end the boot writes, with
    no word of its tool's, still counts it."""
    job = _open(world)
    _post(world, job, "hand-on")
    with get_conn() as conn:
        conn.execute("UPDATE tool_jobs SET in_platform = TRUE WHERE id = %s", (job["job"],))
        conn.commit()
    store.mark_made(job["job"])                 # the word arrived, its count did not
    await jobs.at_boot()
    assert store.get(job["job"])["state"] == store.LOST and [a for _c, a, _o in counted] == [0.5]


@pytest.mark.parametrize("ask,settled,noun,saved_in,line", [
    ("stop", "saved", "video", "generated-assets",
     "The job Seedance 2.5 clip, 10 seconds was stopped. The video was already created, so it is counted. "
     "It is saved in generated-assets."),
    ("stop", "saved", "picture", "2026",
     "The job Seedance 2.5 clip, 10 seconds was stopped. The picture was already created, so it is counted. "
     "It is saved."),
    ("stop", "counted", "video", "",
     "The job Seedance 2.5 clip, 10 seconds was stopped. The request was already sent to the provider, "
     "so it is counted. No video was saved."),
    ("stop", "counted", "<b>video</b>", "",
     "The job Seedance 2.5 clip, 10 seconds was stopped. The request was already sent to the provider, "
     "so it is counted. No work was saved."),
    ("cancel", "saved", "video", "generated-assets",
     "Nikos cancelled the job Seedance 2.5 clip, 10 seconds. The video was already created, so it is counted. "
     "It is saved in generated-assets."),
])
def test_the_line_names_the_tools_noun_and_its_folder(world, monkeypatch, ask, settled, noun, saved_in, line):
    monkeypatch.setattr(jobs, "_name_of", lambda sub, agent: "Nikos")
    job = _stopped(world, ask)
    _settle_end(world, job, settled, noun=noun, saved_in=saved_in,
                outcome="cancelled" if ask == "cancel" else "stopped")
    assert [x["content"] for x in _lines(world.chat_id)] == [line]


def test_a_settled_job_never_ends_done_and_wakes_nobody(world, counted):
    job = _stopped(world)
    _settle_end(world, job, "saved", outcome="done")
    row = store.get(job["job"])
    wakes = _stored_wakes(world.chat_id)
    assert row["state"] == store.STOPPED and world.offers == []
    assert len(wakes) == 1 and wakes[0]["kind"] == db_chat_wakes.WAKE_NOTE
    assert "The video was already created, so it is counted." in wakes[0]["prompt"]
    assert "Saved to: /w/generated-assets/video_1.mp4." in wakes[0]["prompt"]


def test_a_job_the_platform_asked_to_end_wakes_its_agent_with_the_reason(world, counted):
    """Its tool settled it after the platform's own ask (the time limit): it
    is ended, not stopped by a person, so the agent is woken with the reason,
    and the line never says "without an answer" beside a saved file."""
    job = _open(world)
    _post(world, job, "hand-on")
    store.ask(job["job"], store.ASK_CEILING, "")
    _settle_end(world, job, "saved")
    said = "The video was already created, so it is counted. It is saved in generated-assets."
    assert [x["content"] for x in _lines(world.chat_id)] == [
        f"The job Seedance 2.5 clip, 10 seconds was ended. {jobs.REASON_CEILING} {said}"]
    (wake,) = _stored_wakes(world.chat_id)
    assert wake.get("kind") != db_chat_wakes.WAKE_NOTE and jobs.REASON_CEILING in wake["prompt"]
    assert said in wake["prompt"] and "without an answer" not in wake["prompt"]


def test_a_job_the_engines_own_cancel_stopped_still_writes_its_line(world, counted):
    """No stop or cancel on its row: the call itself was cut, and its tool
    settled the work all the same."""
    job = _open(world)
    _post(world, job, "hand-on")
    _settle_end(world, job, "counted")
    assert [x["content"] for x in _lines(world.chat_id)] == [
        "The job Seedance 2.5 clip, 10 seconds was stopped. The request was already sent to the provider, "
        "so it is counted. No video was saved."]


def test_with_nothing_saved_the_note_and_the_line_carry_the_tools_own_note(world, counted):
    job = _stopped(world)
    _post(world, job, "beat", {"note": FAL_NOTE})
    _settle_end(world, job, "counted")
    (line,) = _lines(world.chat_id)
    assert json.loads(line["event_data"])["answer"] == FAL_NOTE
    assert FAL_NOTE in _stored_wakes(world.chat_id)[0]["prompt"]


def test_a_settled_job_its_provider_never_started_writes_the_stops_line_alone(world, counted):
    job = _stopped(world)
    _settle_end(world, job, "none")
    assert [x["content"] for x in _lines(world.chat_id)] == [
        "The job Seedance 2.5 clip, 10 seconds was stopped."] and counted == []


def test_a_job_shows_on_the_badge_from_its_first_beat(world):
    job = _open(world)
    assert world.frames == [] and world.client.get(f"/v1/chats/{world.chat_id}/tool-jobs").json()["jobs"] == []
    _post(world, job, "beat")
    assert [f["state"] for f in world.frames] == [store.CALLING]
    assert len(world.client.get(f"/v1/chats/{world.chat_id}/tool-jobs").json()["jobs"]) == 1


def test_a_job_asked_to_stop_leaves_the_badge_at_the_ask(world, monkeypatch):
    from core.session import visibility
    job = _open(world)
    _post(world, job, "hand-on")
    monkeypatch.setattr(visibility, "can_access_chat", lambda u, c, **kw: True)
    monkeypatch.setattr(visibility, "role_on", lambda u, agent: "manager")
    world.app.state.user = UserContext(sub="nikos", email="", name="Nikos", role="member")
    assert world.client.post(f"/v1/tool-jobs/{job['job']}/cancel").status_code == 200
    assert world.frames[-1]["state"] == jobs.STOPPING
    assert world.client.get(f"/v1/chats/{world.chat_id}/tool-jobs").json()["jobs"] == []


def test_the_line_and_the_wake_carry_the_answer_as_the_row_keeps_it(world):
    job = _open(world)
    _post(world, job, "hand-on")
    long = "Saved to: clip.mp4. " + "x" * (store.ANSWER_MAX + 5000)
    _post(world, job, "finish", {"outcome": "done", "answer": long})
    (line,) = _lines(world.chat_id)
    assert len(json.loads(line["event_data"])["answer"]) == store.ANSWER_MAX
    (wake,) = _stored_wakes(world.chat_id)
    assert long[:store.ANSWER_MAX] in wake["prompt"] and long[:store.ANSWER_MAX + 1] not in wake["prompt"]
