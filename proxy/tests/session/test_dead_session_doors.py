"""What each door does with a chat's dead session: resumed, or left for a fresh one.

A door asks the probe, drops the dead session's record, gives its slot and its
seat back, clears its badges, starts, and writes the chat's row
(``core/session/dead_session.py``). Written down per door and per answer of the
probe: the steps in their order, what the start was given, and the row
afterwards. A session that came back during the probe is taken, never started
beside.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.execution_layer import MachineReach, ResumeVerdict
from core.session import resume_probe, session_manager, session_state
from tests import _session_doors as doors
from tests.fixtures.wake_defaults import WAKE

DEAD, THREAD = "11111111-2222-3333-4444-555555555555", "thread-of-the-dead"
RESUMABLE, FRESH, UNKNOWN = ResumeVerdict.RESUMABLE, ResumeVerdict.FRESH, ResumeVerdict.UNKNOWN


class Layer:
    """A layer that answers the probe as told and writes down what it is asked."""

    def __init__(self, s: Scene):
        self.s, self.lock, self.alive = s, asyncio.Lock(), False
        self.capabilities = SimpleNamespace(behaviour=SimpleNamespace(rebuilds_history_from_db=False))

    async def can_resume_session(self, sid, *, agent_name="", username="", external_home=""):
        self.s.log.append("probe")
        self.s.probed()
        return self.s.verdict

    def resume_machine_reach(self, sid, *, agent_name="", username=""):
        return self.s.reach

    def forget_resume_probe(self, sid, *, agent_name="", username=""):
        self.s.log.append("probe forgotten")

    async def prepare_resume(self, sid):
        self.s.log.append("record dropped" if sid == DEAD else f"record of {sid} dropped")

    async def is_session_alive(self, sid):
        return self.alive

    async def is_session_process_dead(self, sid):
        return not self.alive

    async def start_session(self, sid, cfg):
        self.s.started(sid, resume=cfg.resume, handle=getattr(cfg, "resume_handle", ""))

    async def close_session(self, sid):
        self.s.log.append(f"closed {self.s.name(sid)}")

    def capabilities_for(self, _sid):
        return self.capabilities

    def session_lock(self, _sid):
        return self.lock


class Scene:
    def __init__(self, monkeypatch, verdict: ResumeVerdict, reach: MachineReach = MachineReach.AWAY,
                 *, owner: str = doors.OWNER, chat_id: str = ""):
        from core import concurrency
        from services.engines import subscription_pool
        from storage import database as task_store
        from ws import resume_wait
        self.mp, self.verdict, self.reach = monkeypatch, verdict, reach
        self.log: list[str] = []
        self.ids: dict[str, str] = {DEAD: "the dead id"}
        self.layer = Layer(self)
        self.probed = self.starts = self.builds = lambda: None
        self.fails, self.echo, self.writes_thread, self.words = False, "", "", WAKE
        self.row = doors.chat_row(chat_id, session_id=DEAD, codex_thread_id=THREAD, context_used=1234,
                                  user_sub=owner)
        self.cid = self.row["id"]
        task_store.add_chat_message(self.cid, "user", "the words before", author_sub=doors.OWNER)
        task_store.add_chat_message(self.cid, "assistant", "the answer before")
        monkeypatch.setattr(resume_probe, "_LOCAL_RETRY_S", 0)
        monkeypatch.setattr(resume_wait, "watch", lambda *a, **k: self.log.append("the answer watched for"))
        monkeypatch.setattr(concurrency, "release_chat_slot",
                            lambda sid, *a, **k: self.log.append(f"slot of {self.name(sid)} back"))
        monkeypatch.setattr(subscription_pool, "release_subscription",
                            lambda sid: self.log.append(f"seat of {self.name(sid)} back"))
        # What a session gathered goes as one: its badges are the part a person sees.
        monkeypatch.setattr(session_state, "forget_gathered",
                            lambda sid: self.log.append(f"badges of {self.name(sid)} cleared"))
        # The layer holds the dead id again once it came back.
        monkeypatch.setattr(session_manager, "find_layer_for_session",
                            lambda sid: self.layer if sid == DEAD and self.layer.alive else None)

    def name(self, sid: str) -> str:
        """The dead id by its name, any other as the fresh one."""
        return self.ids.get(sid) or "the fresh id"

    def read(self) -> dict:
        from storage import database as task_store
        return task_store.get_chat(self.cid) or {}

    def started(self, sid: str, *, resume: bool, handle: str) -> None:
        row = self.read()
        at = [] if row["session_id"] == DEAD and not row["pending_history_seed"] else ["row written before"]
        thread = ["its thread handed over"] if handle == THREAD else []
        self.log.append("; ".join([f"{'resume' if resume else 'start'} {self.name(sid)}", *thread, *at]))
        self.starts()
        if self.fails:
            raise RuntimeError("start failed")
        if self.writes_thread:
            from storage import database as task_store
            task_store.update_chat(self.cid, codex_thread_id=self.writes_thread)

    @staticmethod
    def told(prompt: str) -> str:
        return ", told what was said before" if "the words before" in prompt else ""

    def after(self) -> dict:
        row = self.read()
        return {"session": self.name(row["session_id"]) if row["session_id"] else "",
                "thread": row["codex_thread_id"] or "", "seed": row["pending_history_seed"] or "",
                "context": row["context_used"]}

    def socket(self, user_sub: str = doors.OWNER):
        conn = doors.socket(chat_id=self.cid, session_id=DEAD, layer=self.layer, user_sub=user_sub)

        async def _create(sid, agent, mode, *, resume, resume_handle="", **kw):
            self.started(sid, resume=resume, handle=resume_handle or "")
            return SimpleNamespace(session_id=sid, layer=self.layer)
        conn._create_or_resume_session = _create
        return conn

    def config(self, **fields):
        return SimpleNamespace(**{
            "resume": False, "resume_handle": "", "execution_target": "local", "execution_path": "claude-code-cli", "model": "",
            "security_context": SimpleNamespace(placement=None, mount_username="", role="manager"),
            "mcp_config_path": "", "extra_env": {}, "chat_id": "", "user_sub": "", "interactive": False,
            **fields})

    def seat_given_back(self, sid, _cfg) -> None:
        self.log.append("the build's seat back" if sid == DEAD else "the build's seat of the fresh id back")


# -- the doors ----------------------------------------------------------------------------------

async def warm_up(s: Scene):
    """The warm-up's background tail on an existing chat."""
    from ws import dashboard_warmup_tail as tail
    conn = s.socket()
    w = tail._TailArgs(
        wcid=s.cid, w_agent=doors.AGENT, w_layer=s.layer, w_pinned="local", w_thread=THREAD, w_role="manager",
        w_target_model="m", w_exec_mode="-p", w_theme="", msg={}, permission_mode="ask", chat_model="m",
        effective_exec_path="claude-code-cli", old_session_id=DEAD, pw_task=None, heartbeat_stop=asyncio.Event(),
        hb_task=asyncio.create_task(asyncio.sleep(0)))
    run = s.run = tail._TailRun()
    await conn._tail_resume_or_fresh(w, run)
    return conn, w, run


def _send_socket(s: Scene, user_sub: str = doors.OWNER):
    from services.remote import compute_bootstrap
    s.mp.setattr(session_manager, "no_compute_for", lambda *a, **k: False)
    s.mp.setattr(compute_bootstrap, "chat_waits", lambda chat, person=None: False)
    return s.socket(user_sub)


async def send(s: Scene):
    """A send's turn on a session that died."""
    await _send_socket(s)._resume_dead_session_for_chat(DEAD, s.cid, s.layer, adopt=True)


async def headless(s: Scene, user_sub: str = doors.OWNER):
    """The voice conversation's, and a heal with no socket."""
    from core import concurrency
    from ws import headless_resume as hr

    async def _build(*, resume, **_kw):
        return s.config(resume=resume)

    async def _slot(sid, **_kw):
        s.log.append(f"slot of {s.name(sid)} asked")
        return concurrency.Admission(True, "", "")
    s.mp.setattr(hr, "build_agent_config", _build)
    s.mp.setattr(hr, "get_execution_layer", lambda *a, **k: s.layer)
    s.mp.setattr(hr, "release_config_seat", s.seat_given_back)
    s.mp.setattr(hr, "_resolve_session_interactive", lambda *a, **k: False)
    s.mp.setattr(concurrency, "acquire_chat_slot", _slot)
    await hr.resume_dead_session_headless(s.cid, DEAD, s.layer, user_sub=user_sub)


async def wake(s: Scene):
    """A wake's one turn on a chat whose session ended."""
    from core import concurrency
    from core.config import config_builder
    from core.session import session_manager
    from services.remote import remote_status
    from services.scheduler import delivery, lanes, wake_session

    async def _reserve(sid, **_kw):
        s.log.append(f"slot of {s.name(sid)} asked")
        return "reserved"

    async def _build(sid, *_a, fresh=False, **_kw):
        return s.config(resume=not fresh)

    async def _role(*_a, **_kw):
        return "manager"

    async def _echo(_layer, sid, _cid, _agent, prompt, **_kw):
        s.log.append(f"turn on {s.name(sid)}{s.told(prompt)}")
        return s.echo
    s.mp.setattr(concurrency, "reserve_background", _reserve)
    s.mp.setattr(session_manager, "get_execution_layer", lambda *a, **k: s.layer)
    s.mp.setattr(remote_status, "resolve_execution_target", lambda *a, **k: ("local", None))
    s.mp.setattr(remote_status, "compute_row_for", lambda *a, **k: None)
    s.mp.setattr(wake_session, "_release_wake_slot",
                 lambda sid, _cid: s.log.append(f"slot of {s.name(sid)} back"))
    s.mp.setattr(wake_session, "_role_after_wait", _role)
    s.mp.setattr(wake_session, "_wake_built_config", _build)
    s.mp.setattr(config_builder, "release_config_seat", s.seat_given_back)
    s.mp.setattr(lanes, "_run_echo_turn_pumped", _echo)
    s.mp.setattr(wake_session, "_run_echo_turn_pumped", _echo)
    return await delivery._deliver_via_oneshot(
        DEAD, doors.AGENT, "wake", user_sub=None, role="manager", chat_id=s.cid, **s.words)


async def call(s: Scene):
    """A phone call's turn on an engine that ended."""
    from core import concurrency
    from core.config import config_builder
    from ws import phone

    async def _build(**_kw):
        s.builds()
        return s.config()

    async def _rehome(sid, **_kw):
        s.log.append(f"slot of {s.name(sid)} moved")
        return True
    p = phone._PhoneCall.__new__(phone._PhoneCall)
    p.session_id, p.layer, p.model_name, p.chat_id = DEAD, s.layer, doors.AGENT, s.cid
    p.route_identity = p.call_type = p.phone_context_override = p.trigger_payload = None
    p.call_tools = p.transfer_targets = None
    p.slot_box = "local"
    s.mp.setattr(phone, "build_phone_agent_config", _build)
    s.mp.setattr(phone, "_external_home_for", lambda *a: "")
    s.mp.setattr(phone, "_home_of", lambda *a: "")
    s.mp.setattr(p, "_layer_for", lambda *a: s.layer, raising=False)
    s.mp.setattr(p, "_slot_terms", lambda cfg, target: {"target": "local"}, raising=False)
    s.mp.setattr(config_builder, "release_config_seat", s.seat_given_back)
    s.mp.setattr(concurrency, "rehome_slot", _rehome)
    s.log.append(f"turn{s.told(await p._heal_dead_process('the new words'))}")


async def participant(s: Scene):
    """A meeting's participant at its turn."""
    from core import concurrency
    from core.config import config_builder
    from services.meetings import meeting_sessions

    async def _build(*_a, **_kw):
        s.builds()
        return s.config()

    async def _rehome(sid, **_kw):
        s.log.append(f"slot of {s.name(sid)} moved")
        return True
    s.mp.setattr(meeting_sessions, "build_meeting_agent_config", _build)
    s.mp.setattr(meeting_sessions, "get_execution_layer", lambda *a, **k: s.layer)
    s.mp.setattr(meeting_sessions, "_save_sessions", lambda: None)
    s.mp.setattr(config_builder, "release_config_seat", s.seat_given_back)
    s.mp.setattr(concurrency, "rehome_slot", _rehome)
    s.mp.setitem(meeting_sessions._meeting_session_layers, DEAD, s.layer)
    try:
        await meeting_sessions._restart_participant({"id": "m"}, doors.AGENT, DEAD, s.layer)
    finally:
        meeting_sessions._sessions.pop(DEAD, None)


DOORS = {f.__name__: f for f in (warm_up, send, headless, wake, call, participant)}


def _go(door: str, s: Scene) -> str:
    """The door's end: what it raised, by its name and words, or nothing."""
    async def scenario():
        s.layer.lock = asyncio.Lock()
        try:
            await DOORS[door](s)
        except Exception as e:  # noqa: BLE001  # the end of the door is what the test reads
            return f"{type(e).__name__}: {e}"[:60]
        return ""
    return asyncio.run(scenario())


_DEAD_ROW = {"session": "the dead id", "thread": THREAD, "seed": "", "context": 1234}
_LEFT_BEHIND = ["badges of the dead id cleared", "seat of the dead id back", "slot of the dead id back"]

#: The steps of each door whose probe found the conversation, after the probe.
RESUMED = {
    "warm_up": ["record dropped", "resume the dead id; its thread handed over"],
    "send": ["record dropped", "resume the dead id"],
    "headless": ["record dropped", "slot of the dead id asked", "resume the dead id"],
    "wake": ["slot of the dead id asked", "record dropped", "resume the dead id", "turn on the dead id"],
    "call": ["record dropped", "resume the dead id", "turn"],
    "participant": ["record dropped", "resume the dead id", "slot of the dead id moved"],
}
#: The same where nothing is left to resume. A call and a participant keep
#: their id, their seat and their slot. A wake starts first: it retires the
#: dead session under the chat's claim.
STARTED = {
    "warm_up": ["record dropped", *_LEFT_BEHIND, "start the fresh id"],
    "send": ["record dropped", *_LEFT_BEHIND, "start the fresh id"],
    "headless": ["record dropped", *_LEFT_BEHIND, "slot of the fresh id asked", "start the fresh id"],
    "wake": ["slot of the fresh id asked", "start the fresh id", "record dropped", *_LEFT_BEHIND,
             "turn on the fresh id, told what was said before"],
    "call": ["record dropped", "badges of the dead id cleared", "start the dead id",
             "turn, told what was said before"],
    "participant": ["record dropped", "badges of the dead id cleared", "start the dead id",
                    "slot of the dead id moved"],
}
#: The row after a fresh start. Only a wake's empties the context's count and
#: consumes its seed in the same turn.
_FRESH_ROW = {"session": "the fresh id", "thread": "", "seed": "resume_failed", "context": 1234}
STARTED_ROW = {
    **dict.fromkeys(("warm_up", "send", "headless"), _FRESH_ROW),
    "wake": {"session": "the fresh id", "thread": "", "seed": "", "context": 0},
    **dict.fromkeys(("call", "participant"), _DEAD_ROW),
}
#: A door's end where the probe gave no answer, by where the machine stands:
#: gone past its grace, connected and silent, or this server's own disk.
REFUSED = {
    "warm_up": ("ResumeUndecided: The machine of", "ResumeUndecided: The machine of",
                "ResumeUndecided: The session files of"),
    "send": ("TurnDeferred", "TurnDeferred", "ResumeUndecided: The session files of"),
    "headless": ("RuntimeError: session_machine_busy",) * 3,
    "wake": ("",) * 3,
    "call": ("RuntimeError: session_machine_busy",) * 3,
    "participant": ("RuntimeError: The participant's machine did not answer.",) * 3,
}


@pytest.mark.parametrize("door", DOORS)
def test_a_session_whose_conversation_is_there_is_resumed(monkeypatch, door):
    s = Scene(monkeypatch, RESUMABLE)
    assert _go(door, s) == ""
    assert s.log == ["probe", *RESUMED[door]]
    assert s.after() == _DEAD_ROW


@pytest.mark.parametrize("door", DOORS)
def test_a_session_with_nothing_left_is_replaced(monkeypatch, door):
    s = Scene(monkeypatch, FRESH)
    assert _go(door, s) == ""
    assert s.log == ["probe", *STARTED[door]]
    assert s.after() == STARTED_ROW[door]


@pytest.mark.parametrize("reach", [MachineReach.AWAY, MachineReach.CONNECTED, MachineReach.LOCAL])
@pytest.mark.parametrize("door", DOORS)
def test_a_door_that_got_no_answer_changes_nothing(monkeypatch, door, reach):
    """One more question for this server's own disk, the probe forgotten for a
    machine: but a send's, which a connected machine may still answer."""
    s = Scene(monkeypatch, UNKNOWN, reach)
    _no_budget(monkeypatch)
    i = [MachineReach.AWAY, MachineReach.CONNECTED, MachineReach.LOCAL].index(reach)
    end = _go(door, s)
    assert end.startswith(REFUSED[door][i]) and bool(end) is bool(REFUSED[door][i])
    watched = door == "send" and reach is MachineReach.CONNECTED
    asked = "probe" if reach is MachineReach.LOCAL else (
        "the answer watched for" if watched else "probe forgotten")
    # A participant's config is built before the probe, so its seat goes back.
    assert s.log == ["probe", asked, *(["the build's seat back"] if door == "participant" else [])]
    assert s.after() == _DEAD_ROW


def _no_budget(monkeypatch) -> None:
    from core import execution_layer
    from ws import dashboard_warmup, dashboard_warmup_spawn, headless_resume, phone
    assert execution_layer.RECONNECT_WAIT_S == resume_probe.RESUME_PROBE_BUDGET_INLINE_S
    for module in (resume_probe, dashboard_warmup_spawn, headless_resume, phone):
        monkeypatch.setattr(module, "RESUME_PROBE_BUDGET_INLINE_S", 0.0)
    monkeypatch.setattr(dashboard_warmup, "RESUME_PROBE_BUDGET_WARMUP_S", 0.0)
    monkeypatch.setattr("services.scheduler.wake_session.RESUME_PROBE_BUDGET_BACKGROUND_S", 0.0)


#: How long each door asks, and whether its question outlives the budget.
BUDGETS = {
    "warm_up": (resume_probe.RESUME_PROBE_BUDGET_WARMUP_S, False),
    "send": (resume_probe.RESUME_PROBE_BUDGET_INLINE_S, True),
    "headless": (resume_probe.RESUME_PROBE_BUDGET_INLINE_S, False),
    "wake": (resume_probe.RESUME_PROBE_BUDGET_BACKGROUND_S, False),
    "call": (resume_probe.RESUME_PROBE_BUDGET_INLINE_S, False),
    "participant": (resume_probe.RESUME_PROBE_BUDGET_INLINE_S, False),
}


@pytest.mark.parametrize("door", DOORS)
def test_how_long_a_door_asks(monkeypatch, door):
    s = Scene(monkeypatch, RESUMABLE)
    budget, kept = BUDGETS[door]
    asked = []

    async def _settle(_layer, sid, *, budget_s, keep_probe=False, **_kw):
        asked.append((sid, budget_s, keep_probe))
        return RESUMABLE
    monkeypatch.setattr(resume_probe, "settle_resume", _settle)
    _go(door, s)
    assert asked == [(DEAD, budget, kept)]


# -- a start that fails ---------------------------------------------------------------------------

#: What a start that failed leaves beside the steps before it. The warm-up's
#: and the send's own start gives its slot and seat back itself.
_GIVEN_BACK = {
    "headless": ["slot of {id} back", "the build's seat{of} back"],
    "wake": ["the build's seat{of} back", "slot of {id} back"],
    "call": ["the build's seat back"],
    "participant": ["the build's seat back"],
}


@pytest.mark.parametrize("verdict", [RESUMABLE, FRESH])
@pytest.mark.parametrize("door", DOORS)
def test_a_start_that_fails_leaves_the_chats_row_as_it_was(monkeypatch, door, verdict):
    """The dead session's record, slot and seat are gone by then, and nobody
    runs it. A wake's fresh start comes first, so a failed one touched nothing."""
    s = Scene(monkeypatch, verdict)
    s.fails = True
    assert _go(door, s) == "RuntimeError: start failed"
    steps = (RESUMED if verdict is RESUMABLE else STARTED)[door]
    until = next(i for i, x in enumerate(steps) if x.startswith(("resume ", "start "))) + 1
    fresh = steps[until - 1].startswith("start the fresh id")
    back = [x.format(id="the fresh id" if fresh else "the dead id", of=" of the fresh id" if fresh else "")
            for x in _GIVEN_BACK.get(door, [])]
    assert s.log == ["probe", *steps[:until], *back]
    assert s.after() == _DEAD_ROW


@pytest.mark.parametrize("door", DOORS)
def test_the_thread_a_fresh_start_wrote(monkeypatch, door):
    """It stays: the dead thread alone is dropped."""
    s = Scene(monkeypatch, FRESH)
    s.writes_thread = "thread-new"
    assert _go(door, s) == ""
    assert s.after()["thread"] == "thread-new"


# -- a session that came back while the door asked ---------------------------------------------------

@pytest.mark.parametrize("verdict", [RESUMABLE, FRESH])
@pytest.mark.parametrize("door", DOORS)
def test_a_session_that_came_back_during_the_probe_is_taken(monkeypatch, door, verdict):
    """Nothing is dropped and nothing is started beside it."""
    s = Scene(monkeypatch, verdict)

    def _back():
        s.layer.alive = True
    s.probed = _back
    # The voice heal has its caller look again, and judge whose it is by then.
    assert _go(door, s) == (f"SessionCameBack: {DEAD}" if door == "headless" else "")
    # A call's turn runs on its own session. What a participant built goes back.
    # A wake rides the session that came back.
    then = {"call": ["turn"], "participant": ["the build's seat back"],
            "wake": ["turn on the dead id"]}.get(door, [])
    assert s.log == ["probe", *then] and s.after() == _DEAD_ROW


@pytest.mark.parametrize("how", ["its process", "its terminal", "a terminal its start was declined for"])
def test_a_warm_up_of_a_session_that_came_back_attaches_to_it(monkeypatch, how):
    """The page is told that session. A Stop that landed meanwhile stops
    nothing of it: this warm-up started nothing (a start declined at its
    insert for a terminal of the id undid itself)."""
    from core.session import dead_session, interactive_session, warmup_registry
    s = Scene(monkeypatch, RESUMABLE)
    stopped = []

    def _back():
        if how == "its process":
            s.layer.alive = True
        else:
            monkeypatch.setitem(interactive_session._sessions, DEAD, doors.Terminal(s.cid, DEAD))
    if how == "a terminal its start was declined for":
        def _declined():
            _back()
            raise dead_session.SessionHeld(DEAD)
        s.starts = _declined
    else:
        s.probed = _back

    async def _abort(sid):
        stopped.append(sid)
    s.layer.abort = _abort

    async def scenario():
        s.layer.lock = asyncio.Lock()
        conn, w, run = await warm_up(s)
        assert run.came_back and run.res.session_id == DEAD and run.res.layer is s.layer
        assert run.res.interactive is (how != "its process") and run.res.execution_target == "local"
        conn._warmup_abort_chat, conn._warmup_chat_id = s.cid, s.cid
        await conn._tail_abort_check(w, run)
        assert run.aborted
    asyncio.run(scenario())
    assert s.log[0] == "probe" and stopped == [] and warmup_registry.get(s.cid) is None
    assert [step.split(";")[0] for step in s.log[1:]] == (
        ["record dropped", "resume the dead id"] if how == "a terminal its start was declined for" else [])


@pytest.mark.parametrize("rides", [True, False])
def test_a_turn_whose_start_was_declined_runs_on_the_terminal_of_the_id(monkeypatch, rides):
    """A terminal of the id registered while the turn's own start ran, which
    undid itself: the turn runs on that terminal when it may ride it, and is
    asked to wait when it may not."""
    from core.session import dead_session, interactive_session
    s = Scene(monkeypatch, RESUMABLE)

    def _declined():
        monkeypatch.setitem(interactive_session._sessions, DEAD, doors.Terminal(s.cid, DEAD))
        raise dead_session.SessionHeld(DEAD)
    s.starts = _declined
    conn = _send_socket(s)

    async def _may_ride(_sid, _cid):
        return rides
    conn._may_ride = _may_ride
    go = conn._resume_dead_session_for_chat(DEAD, s.cid, s.layer, adopt=True)
    if not rides:
        with pytest.raises(RuntimeError, match="Someone else is using this chat right now"):
            asyncio.run(go)
        return
    res = asyncio.run(go)
    assert res.session_id == DEAD and conn.session_id == DEAD and s.read()["session_id"] == DEAD


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("verdict", [RESUMABLE, FRESH])
@pytest.mark.parametrize("door", ["call", "participant"])
def test_a_session_that_keeps_its_id_has_its_start_in_flight(monkeypatch, door, verdict, fails):
    """From its record's end to its start: a close of the id that hangs
    leaves its seat and its slot."""
    from core.session import session_closing
    s = Scene(monkeypatch, verdict)
    s.fails, seen = fails, []
    s.starts = lambda: seen.append((session_closing.any_start(DEAD), session_closing.free(DEAD)))
    _go(door, s)
    assert seen == [(True, False)] and not session_closing.any_start(DEAD)


@pytest.mark.parametrize("door", ["call", "participant"])
def test_the_build_of_a_session_that_keeps_its_id_is_inside_its_start(monkeypatch, door):
    """What a build writes by the id is the start's: a close of the id that
    still runs is waited for first, and one that begins leaves it."""
    from core.session import session_closing
    s = Scene(monkeypatch, RESUMABLE)
    seen = []
    s.builds = lambda: seen.append((session_closing.any_start(DEAD), session_closing.close_runs(DEAD)))
    _go(door, s)
    assert seen == [(True, False)] and not session_closing.any_start(DEAD)


def test_a_turn_of_another_person_never_starts_a_persons_own_chat(monkeypatch):
    """An admin may open a colleague's own chat. A turn of theirs that would
    start its dead session is answered at every door, and the session is
    never built as them under the colleague's chat."""
    from api.public import key_turns
    from auth.providers import UserContext
    from storage import database as task_store
    from ws import dashboard_warmup, headless_resume as hr
    colleague = "user-colleague-admin"
    task_store.upsert_user(colleague, "colleague@test.com", "Colleague", "admin")
    s = Scene(monkeypatch, RESUMABLE)
    rows: dict[str, str] = {}

    async def cold_send():
        conn = doors.socket(chat_id=None, session_id=None, layer=s.layer, user_sub=colleague)
        plan = dashboard_warmup._WarmupPlan(
            agent=doors.AGENT, msg={"text": "hi"}, requested_model="", requested_exec_mode="", requested_theme="",
            warmup_role="admin", effective_exec_path="claude-code-cli", permission_mode="ask", cid=s.cid,
            pw_task=None)
        kept = await conn._warm_existing_chat(plan) is None and conn.chat_id != s.cid
        return "a chat of their own" if kept else "the colleague's chat"
    rows["the page's cold send"] = asyncio.run(cold_send())
    for door, viewed in (("a queued message", True), ("a server turn", False)):
        conn = _send_socket(s, colleague)
        got = asyncio.run(conn._warm_dead_target(DEAD, s.cid, s.layer, is_viewed=viewed))
        said = [f["message"] for f in conn.sent if f["type"] == "error"]
        rows[door] = "refused" if got is None and said == ([str(_not_theirs())] if viewed else []) else "started"
    try:
        asyncio.run(headless(s, colleague))
        rows["the voice heal"] = "started"
    except hr.ResumeUnavailable as e:
        rows["the voice heal"] = f"refused: {e}"
    admin = UserContext(sub=colleague, email="", name="", role="admin", agents=[doors.AGENT],
                        agent_roles={doors.AGENT: "admin"})
    rows["a key's turn"] = "reaches it" if key_turns.reachable_chat(admin, s.row) else "reaches nothing"
    rows["implement plan"], rows["the switch to a terminal"] = _presses(s, colleague)
    # The two presses' session may still run: their words hold in both states.
    refused = "refused: Only the person whose chat it is can do this."
    assert rows == {"the page's cold send": "a chat of their own", "a queued message": "refused",
                    "a server turn": "refused", "the voice heal": "refused: not_the_chats_person",
                    "a key's turn": "reaches nothing", "implement plan": refused,
                    "the switch to a terminal": refused}
    assert s.log == [] and s.read()["session_id"] == DEAD and not s.read()["execution_mode"]


def _presses(s: Scene, user_sub: str, as_who=None) -> tuple[str, str]:
    """Implement plan and the switch between a terminal and a headless chat:
    each closes the chat's session and starts its next one. ``as_who`` sets
    the socket's person up. A refused switch puts the stored pick back."""
    from storage import database as task_store
    from ws import dashboard_restart

    async def _chat(cid, **_kw):
        return task_store.get_chat(cid)

    async def _rewarm(*_a, **_kw):
        s.log.append("re-warmed")
    s.mp.setattr(dashboard_restart, "history_and_rewarm", _rewarm)
    said = []
    for press in ("implement", "switch"):
        conn = s.socket(user_sub)
        if as_who is not None:
            as_who(conn)
        conn._open_chat_by_id = _chat
        if press == "implement":
            asyncio.run(conn._implement_plan_held("plan.md", "auto"))
        else:
            asyncio.run(conn._handle_switch_execution_mode({"execution_mode": "interactive", "chat_id": s.cid}))
        errors = [f["message"] for f in conn.sent if f["type"] == "error"]
        if errors and press == "switch":
            assert {"type": "execution_mode_changed", "chat_id": s.cid,
                    "execution_mode": s.read().get("execution_mode") or ""} in conn.sent
        said.append(f"refused: {errors[0]}" if errors else "went on")
    return said[0], said[1]


def test_a_person_who_may_not_use_the_agent_never_starts_its_shared_chat(monkeypatch):
    """Not an admin, and no role on the Shared-only agent: refused at every
    door, in words that never say whose chat it is, and nothing is closed. A
    plan's start meets the drive gate's floor first. (The voice heal is
    reached through the voice door's own gate alone.)"""
    from core.session import visibility
    from storage import database as task_store
    stranger = "user-no-role"
    task_store.upsert_user(stranger, "norole@test.com", "No Role", "member")
    s = Scene(monkeypatch, RESUMABLE, owner=visibility.shared_chat_owner(doors.AGENT))

    def _as_stranger(conn):
        conn.user_role, conn.user = "member", {**conn.user, "role": "member"}
        conn.user_agents, conn.agent_roles = [], {}
    rows: dict[str, str] = {}
    for door, viewed in (("a queued message", True), ("a server turn", False)):
        conn = _send_socket(s, stranger)
        _as_stranger(conn)
        got = asyncio.run(conn._warm_dead_target(DEAD, s.cid, s.layer, is_viewed=viewed))
        said = [f["message"] for f in conn.sent if f["type"] == "error"]
        rows[door] = "refused" if got is None else "started"
        if viewed:
            rows[door] += f": {said[0]}" if said else ": silent"
    rows["implement plan"], rows["the switch to a terminal"] = _presses(s, stranger, _as_stranger)
    assert rows == {"a queued message": "refused: This chat's session has ended, and you may not start it again.",
                    "a server turn": "refused",
                    "implement plan": "refused: You have no access to this agent. An admin can add you.",
                    "the switch to a terminal": "refused: You may not do this in this chat."}
    assert s.log == [] and s.read()["session_id"] == DEAD


def test_a_task_runs_chat_is_started_by_whoever_may_continue_the_run(monkeypatch):
    """The rule's second clause, at a plan's start and at the switch: the run's
    own gate vetted the person first, and the chat's id says it is a run's."""
    from core.session import visibility
    s = Scene(monkeypatch, RESUMABLE, owner=visibility.task_chat_owner(doors.AGENT), chat_id="task-run-k4")

    async def _vetted(*_a, **_kw):
        return False

    def _may_continue(conn):
        conn._deny_task_continue = _vetted
    said = _presses(s, "user-editor", _may_continue)
    assert all(not row.startswith("refused") for row in said), said


def test_a_phone_calls_chat_is_nobodys_to_start_from_the_page():
    """Its words never name a person: no person owns it."""
    from core.session import visibility
    from ws.dashboard_session_rules import NotTheirsToStart, not_theirs_to_change
    chat = {"id": "c-call", "user_sub": visibility.PHONE_CHAT_OWNER}
    assert str(NotTheirsToStart(chat)) == "This chat's session has ended, and you may not start it again."
    assert not_theirs_to_change(chat) == "You may not do this in this chat."
    assert not visibility.is_shared_chat_owner(chat["user_sub"])


@pytest.mark.parametrize("door", ["the page's cold send", "a queued message", "a server turn", "the voice heal"])
def test_whoever_may_use_the_agent_starts_its_shared_chat_again(monkeypatch, door):
    """A Shared-only agent's chat is everyone's who may use the agent, a
    platform admin with no assignment there included, at every door."""
    from core.session import visibility
    from storage import database as task_store
    from ws.dashboard_session_rules import NotTheirsToStart
    unassigned = "user-unassigned-admin"
    task_store.upsert_user(unassigned, "unassigned@test.com", "Unassigned", "admin")
    s = Scene(monkeypatch, RESUMABLE, owner=visibility.shared_chat_owner(doors.AGENT))
    if door == "the voice heal":
        asyncio.run(headless(s, unassigned))
    elif door == "the page's cold send":
        from ws import dashboard_warmup
        _send_socket(s)                                 # its stand-ins of a compute machine
        conn = doors.socket(chat_id=None, session_id=None, layer=s.layer, user_sub=unassigned)
        conn.user_agents, conn.agent_roles = [], {}
        plan = dashboard_warmup._WarmupPlan(
            agent=doors.AGENT, msg={"text": "hi"}, requested_model="", requested_exec_mode="", requested_theme="",
            warmup_role="admin", effective_exec_path="claude-code-cli", permission_mode="ask", cid=s.cid,
            pw_task=None)
        asyncio.run(conn._warm_existing_chat(plan))
        assert conn.chat_id == s.cid        # the shared chat, never a new one of their own
        return
    else:
        conn = _send_socket(s, unassigned)
        conn.user_agents, conn.agent_roles = [], {}      # its own assignments alone: none
        assert asyncio.run(conn._warm_dead_target(DEAD, s.cid, s.layer, is_viewed=door == "a queued message"))
        assert not [f for f in conn.sent if f["type"] == "error"]
    assert any(step.startswith("resume the dead id") for step in s.log), s.log
    # Refused there, nobody is told that the chat is a person's own.
    assert str(NotTheirsToStart(s.read())) == "This chat's session has ended, and you may not start it again."


def _not_theirs():
    from ws.dashboard_session_rules import NotTheirsToStart
    return NotTheirsToStart()


@pytest.mark.parametrize("again", [False, True])
def test_a_spoken_turn_on_a_session_that_came_back_looks_again(monkeypatch, again):
    """From its first line, once: it closes one that is not the speaker's."""
    from ws import duplex_attach
    looked = []

    async def _heal(_bridge, _st):
        looked.append(True)
        if len(looked) == 1 or again:
            raise dead_session.SessionCameBack(DEAD)
    from core.session import dead_session
    monkeypatch.setattr(duplex_attach, "_heal_session", _heal)

    async def scenario():
        try:
            await duplex_attach._ensure_live_session(SimpleNamespace(), SimpleNamespace())
        except dead_session.SessionCameBack:
            return "failed"
        return "runs"
    assert asyncio.run(scenario()) == ("failed" if again else "runs") and looked == [True, True]


@pytest.mark.parametrize("adopt", [True, False])
@pytest.mark.parametrize(("judged", "serves", "taken"), [(False, False, True), (True, True, True), (True, False, False)])
def test_a_turn_on_a_session_that_came_back_acting_for_whom(monkeypatch, judged, serves, taken, adopt):
    """The turn runs on it, unless the chat is judged and it acts for another
    person: then it is closed and the turn starts its own."""
    from core.session import chat_rebuild
    s = Scene(monkeypatch, RESUMABLE)
    closed = []

    def _back():
        s.layer.alive = True
    s.probed = _back

    async def _close(chat, **kw):
        closed.append((chat["session_id"], kw["require_idle"], kw["headless_only"], kw["drop_away"]))
        s.layer.alive, s.probed = False, lambda: None
        return True
    monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)

    async def scenario():
        s.layer.lock = asyncio.Lock()
        conn = _send_socket(s)
        conn.session_id = None

        async def _row(_cid):
            return s.row if judged else None

        async def _facts(_sid):
            return object()
        conn._judged_chat_row, conn._serving_facts = _row, _facts
        conn._session_serves_sender = lambda *a: serves
        res = await conn._resume_dead_session_for_chat(DEAD, s.cid, s.layer, adopt=adopt)
        assert res.session_id == DEAD
        assert conn.session_id == (DEAD if adopt and taken else None)
    asyncio.run(scenario())
    assert closed == ([] if taken else [(DEAD, True, True, True)])
    assert s.log == (["probe"] if taken else ["probe", "probe", *RESUMED["send"]])


@pytest.mark.parametrize("how", ["a turn runs on it", "it came back again"])
def test_a_turn_never_cuts_the_one_that_runs_for_another_person(monkeypatch, how):
    from core.session import chat_rebuild
    s = Scene(monkeypatch, RESUMABLE)

    def _back():
        s.layer.alive = True
    s.probed = _back

    async def _close(_chat, **_kw):
        if how == "a turn runs on it":
            raise chat_rebuild.ChatBusy(s.cid)
        s.layer.alive = False
        return True
    monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)

    async def scenario():
        s.layer.lock = asyncio.Lock()
        conn = _send_socket(s)

        async def _row(_cid):
            return s.row

        async def _facts(_sid):
            return object()
        conn._judged_chat_row, conn._serving_facts = _row, _facts
        conn._session_serves_sender = lambda *a: False
        with pytest.raises(RuntimeError, match="Someone else is using this chat"):
            await conn._resume_dead_session_for_chat(DEAD, s.cid, s.layer, adopt=True)
    asyncio.run(scenario())
    assert s.after() == _DEAD_ROW and not [x for x in s.log if x.startswith(("resume", "start", "record"))]


def test_a_history_claimed_for_a_start_is_given_back_when_there_is_none(monkeypatch):
    """A terminal's warm-up claims the chat's history before it starts."""
    from ws import dashboard_warmup_tail as tail
    s = Scene(monkeypatch, FRESH)
    restored = []

    async def _restore(cid, reason, **_kw):
        restored.append((cid, reason))
    monkeypatch.setattr(tail, "_restore_seed", _restore)

    def _claimed():
        s.layer.alive = True
        s.run.seed_digest, s.run.seed_notice, s.run.seed_reason_claimed = "said before", "a notice", "moved"
    s.run = None

    async def scenario():
        s.layer.lock = asyncio.Lock()
        real = tail._TailRun
        s.probed = _claimed
        monkeypatch.setattr(tail, "_TailRun", lambda: setattr(s, "run", real()) or s.run)
        await warm_up(s)
    asyncio.run(scenario())
    assert restored == [(s.cid, "moved")]
    assert (s.run.seed_digest, s.run.seed_notice, s.run.seed_reason_claimed) == ("", "", "")


# -- a one-shot wake still writing the conversation's file ---------------------------------------------

@pytest.mark.parametrize(("door", "waits"), [
    ("warm_up", 120), ("headless", 120), ("send", 0), ("call", 0), ("participant", 0), ("wake", 0)])
def test_which_door_waits_for_a_one_shot_wake(monkeypatch, door, waits):
    """The two that wait go on past their cap. The others have no chat of
    their own to look at, hold the turn it runs, or are that wake."""
    from core.session import session_delivery
    s = Scene(monkeypatch, RESUMABLE)
    running = asyncio.Event()
    monkeypatch.setattr(session_delivery, "oneshot_inflight", lambda cid: running if cid == s.cid else None)
    asked = []
    real = asyncio.wait_for

    async def _wait_for(aw, timeout=None):
        if timeout == 120:
            asked.append((timeout, list(s.log)))
            aw.close()
            raise asyncio.TimeoutError
        return await real(aw, timeout)
    monkeypatch.setattr(asyncio, "wait_for", _wait_for)
    assert _go(door, s) == ""
    assert asked == ([(waits, [])] if waits else [])
    assert s.log == ["probe", *RESUMED[door]]


@pytest.mark.parametrize("door", ["warm_up", "headless"])
def test_a_one_shot_wake_that_ends_lets_the_door_ask(monkeypatch, door):
    from core.session import session_delivery
    s = Scene(monkeypatch, RESUMABLE)

    async def scenario():
        s.layer.lock = asyncio.Lock()
        running, asked = asyncio.Event(), asyncio.Event()

        def _inflight(_cid):
            asked.set()
            return running
        monkeypatch.setattr(session_delivery, "oneshot_inflight", _inflight)
        task = asyncio.create_task(DOORS[door](s))
        await asked.wait()
        for _ in range(20):
            await asyncio.sleep(0)
        assert s.log == []
        running.set()
        await task
    asyncio.run(scenario())
    assert s.log == ["probe", *RESUMED[door]]


# -- the wake's own rules ---------------------------------------------------------------------------------

def _busy(s: Scene, how: str):
    """The chat taken by another starter: its claim, or a pump no claim is held for."""
    from core.events import input_queue, stream_pump
    if how == "pump":
        s.mp.setitem(stream_pump._active_pumps, s.cid, SimpleNamespace(is_done=False))
        return lambda: None
    q = input_queue.get(s.cid)
    claim = q.try_claim()
    assert claim is not None
    return lambda: q.release(claim)


@pytest.mark.parametrize("busy", ["claim", "pump"])
@pytest.mark.parametrize("when", ["before", "while it starts"])
def test_a_wake_gives_way_to_a_chat_that_is_taken(monkeypatch, busy, when):
    """Seen before its start, nothing starts. Seen at its claim, its fresh
    session is closed. The chat and the dead session are untouched."""
    s = Scene(monkeypatch, FRESH)

    async def scenario():
        s.layer.lock = asyncio.Lock()
        done = []
        if when == "before":
            done.append(_busy(s, busy))
        else:
            s.starts = lambda: done.append(_busy(s, busy))
        try:
            return await wake(s)
        finally:
            done[0]()
    assert asyncio.run(scenario()) is None
    assert s.log == ["probe", "slot of the fresh id asked", *(
        ["the build's seat of the fresh id back", "slot of the fresh id back"] if when == "before"
        else ["start the fresh id", "closed the fresh id"])]
    assert s.after() == _DEAD_ROW


@pytest.mark.parametrize("wrote", ["", "thread-new"])
def test_a_wake_whose_turn_did_not_run_puts_the_chat_back(monkeypatch, wrote):
    """Every field it wrote, its thread and its count too. What was retired
    stays retired: the next start of that id binds its own."""
    s = Scene(monkeypatch, FRESH)
    s.echo, s.writes_thread = None, wrote
    assert _go("wake", s) == ""
    assert s.log == ["probe", *STARTED["wake"], "closed the fresh id"]
    assert s.after() == _DEAD_ROW


def test_a_wake_whose_turn_did_not_run_leaves_a_chat_that_went_on(monkeypatch):
    from storage import database as task_store
    s = Scene(monkeypatch, FRESH)
    s.echo = None
    real = s.told

    def _told(prompt):
        task_store.update_chat(s.cid, session_id="another-session", context_used=7)
        return real(prompt)
    s.told = _told
    s.ids["another-session"] = "another session"
    assert _go("wake", s) == ""
    assert s.after() == {"session": "another session", "thread": "", "seed": "", "context": 7}


@pytest.mark.parametrize("when", ["during the probe", "before its record goes"])
@pytest.mark.parametrize("verdict", [RESUMABLE, FRESH])
@pytest.mark.parametrize(("rule", "goes"), [("", True), ("judged", False), ("capped", False), ("a key's", False)])
def test_a_wake_for_a_session_that_came_back(monkeypatch, when, verdict, rule, goes):
    """It goes to the session once. Where whom that one acts for was judged
    before, it is kept, and a key's message is not sent. A fresh session
    started meanwhile is closed, and the chat is as it was."""
    from core.session import visibility
    from services.scheduler import delivery
    s = Scene(monkeypatch, verdict)
    asked, real = [], s.mp.setattr

    async def _live(sid, agent, prompt, **kw):
        asked.append((sid, prompt, kw["chat_id"]))
        return "answered"

    def _back():
        s.layer.alive = True
    monkeypatch.setattr(delivery, "_deliver_via_persistent", _live)
    monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _live)
    if rule == "judged":
        monkeypatch.setattr(visibility, "judged", lambda chat: True)
    if when == "during the probe":
        s.probed = _back
    elif verdict is FRESH:
        s.starts = _back
    else:
        async def _build(sid, *_a, fresh=False, **_kw):
            _back()
            return s.config(resume=True)

        def _setattr(target, name, value, **kw):
            real(target, name, _build if name == "_wake_built_config" else value, **kw)
        s.mp = SimpleNamespace(setattr=_setattr, setitem=monkeypatch.setitem)
    words = {**WAKE, "driven_by": "api_key"} if rule == "a key's" else WAKE
    cap = {"cap": "editor"} if rule == "capped" else {}

    async def scenario():
        s.layer.lock = asyncio.Lock()
        s.words = {**words, **cap}
        return await wake(s)
    assert asyncio.run(scenario()) == ("answered" if goes else None)
    assert asked == ([(DEAD, "wake", s.cid)] if goes else [])
    assert s.after() == _DEAD_ROW
    assert "record dropped" not in s.log and not [x for x in s.log if "of the dead id back" in x and "seat" in x]
    if when != "during the probe" and verdict is FRESH:
        assert "closed the fresh id" in s.log


@pytest.mark.parametrize(("fields", "why"), [
    ({"execution_target": doors.MACHINE}, "a machine's no can be a probe that failed"),
    ({"session_id": "another-session"}, "the chat went on to another session"),
])
def test_a_wake_never_starts_fresh_there(monkeypatch, fields, why):
    from storage import database as task_store
    s = Scene(monkeypatch, FRESH)
    task_store.update_chat(s.cid, **fields)
    target = fields.get("execution_target", "local")

    async def scenario():
        s.layer.lock = asyncio.Lock()
        monkeypatch.setattr("services.scheduler.wake_session._chat_pin", lambda *a, **k: target)
        return await wake(s)
    assert asyncio.run(scenario()) is None, why
    assert s.log == ["probe"]


def test_a_wake_of_a_session_with_no_chat_never_starts_fresh(monkeypatch):
    s = Scene(monkeypatch, FRESH)
    s.cid, kept = "", s.cid
    assert _go("wake", s) == ""
    assert s.log == ["probe"]
    s.cid = kept
    assert s.after() == _DEAD_ROW
