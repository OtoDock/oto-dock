"""Which of a chat's terminals each door finds.

A socket holds a session's id and a chat's. Its terminal can be registered
under that id, under another (a revival started it again), under both, or the
id can name one that is ending or another chat's. Written down per door: the
terminal it found, and for the doors that ask who may drive it, whose answer
they took. The chat is asked first and answers with its newest alive one
(``find_live_for_chat``), and a guard refuses when either refuses.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
from types import SimpleNamespace

import pytest

from core.session import interactive_session
from tests import _session_doors as doors

OLD, NEW, ELSEWHERE = "sid-old", "sid-new", "chat-elsewhere"
THEIRS = "someone-else"

#: What is registered: under the socket's own id, and under another.
SETUPS = ("nothing", "old", "old ended", "new", "old ended, new", "old and new",
          "another chat's", "another chat's, new")


class Scene:
    def __init__(self, monkeypatch, setup: str, *, old_by: str = doors.OWNER, new_by: str = doors.OWNER):
        self.mp, self.world = monkeypatch, doors.install(monkeypatch)
        self.row = doors.chat_row(session_id=OLD)
        self.cid = self.row["id"]
        self.terms: dict[str, doors.Terminal] = {}
        if setup.startswith(("old", "another")):
            t = self._add("old", OLD, ELSEWHERE if setup.startswith("another") else self.cid, old_by)
            t.alive = not setup.startswith("old ended")
        if setup.endswith("new"):
            self._add("new", NEW, self.cid, new_by).created_at += 5

    def _add(self, name, sid, cid, by) -> doors.Terminal:
        t = self.terms[name] = doors.Terminal(cid, sid, user_sub=by)
        self.mp.setitem(interactive_session._sessions, sid, t)
        return t

    def socket(self, **kw):
        return doors.socket(self.world, **{"chat_id": self.cid, "session_id": OLD, **kw})

    def name(self, sid) -> str:
        return {OLD: "old", NEW: "new"}.get(sid, "")

    def got(self) -> str:
        """The terminal something reached."""
        return " ".join(n for n, t in self.terms.items() if t.got or t.closed)


def _run(coro):
    async def scenario():
        with contextlib.suppress(doors.Reached):
            return await coro
        return None
    return asyncio.run(scenario())


# -- the doors that find a terminal ----------------------------------------------------------------

async def a_prompt(s: Scene):
    """A prompt the platform delivers to the chat."""
    from core.session import session_delivery
    await session_delivery.deliver_prompt(
        s.cid, "hi", source="test", session_id=OLD, agent=doors.AGENT, role="manager")
    return s.got()


async def a_prompt_with_no_chat(s: Scene):
    """The same, of a caller that knows the session alone."""
    from core.session import session_delivery
    from storage import database as task_store
    s.mp.setattr(task_store, "get_chat_by_session", lambda sid: None)
    await session_delivery.deliver_prompt(
        "", "hi", source="test", session_id=OLD, agent=doors.AGENT, role="manager")
    return s.got()


async def the_one_shot(s: Scene):
    """Whether a one-shot resume may run beside what is there."""
    from core.session import session_delivery
    return "refused" if session_delivery._oneshot_blocked(OLD, s.cid) else ""


async def a_wake(s: Scene):
    """Whether a wake gives way to what is there."""
    from services.scheduler import delivery
    return "refused" if delivery._wake_superseded(OLD, s.cid) else ""


async def a_send(s: Scene):
    """A composer's message on a chat whose headless session is gone."""
    conn = s.socket()

    async def _type(term, *_a, **_kw):
        term.got.append("typed")
    conn._type_into_terminal = _type
    await conn._deliver_chat_to_live_interactive({"text": "hi"})
    return s.got()


async def a_visit(s: Scene):
    """A resume's re-attach. Its answer is the session the page is told."""
    conn = s.socket(session_id=None)
    await conn._resume_session(s.row, OLD)
    return s.name(conn.session_id)


async def a_warm_up(s: Scene):
    from core.session import session_manager
    from ws import dashboard_warmup
    s.mp.setattr(session_manager, "no_compute_for", lambda *a, **k: False)
    s.mp.setattr(dashboard_warmup, "layer_for_chat", lambda *a, **k: s.world.layer)
    s.mp.setattr("config.get_cli_model", lambda *a, **k: "m")
    conn = s.socket(session_id=None)
    p = dashboard_warmup._WarmupPlan(
        agent=doors.AGENT, msg={}, requested_model="", requested_exec_mode="", requested_theme="",
        warmup_role="manager", effective_exec_path="claude-code-cli", permission_mode="ask", cid=s.cid, pw_task=None)
    await conn._warm_existing_chat(p)
    return s.name(conn.session_id)


async def a_start(s: Scene):
    """The start under the chat's id: what it takes instead of starting."""
    from ws import dashboard_warmup_spawn as spawn
    conn = s.socket()
    s.mp.setattr(spawn, "build_agent_config", doors.areached)
    s.mp.setattr(spawn, "get_execution_layer", lambda *a, **k: s.world.layer)
    s.mp.setattr(spawn, "acting_role_of", lambda *a, **k: "manager")
    res = await conn._create_or_resume_session(OLD, doors.AGENT, "ask", resume=True, chat_id=s.cid)
    return s.name(res.session_id)


async def a_heal(s: Scene):
    """The spoken turn's start: whether a live terminal stops it."""
    from ws import headless_resume as hr
    s.mp.setattr(hr, "coerce_chat_mode", doors.areached)
    try:
        await hr.resume_dead_session_headless(s.cid, OLD, s.world.layer, user_sub=doors.OWNER)
    except hr.ResumeUnavailable as e:
        return "refused" if str(e) == "live_interactive_session" else str(e)
    return ""


async def attach(s: Scene):
    conn = s.socket()

    async def _attach(term):
        term.got.append("attach")
    conn._attach_pty_viewer = _attach
    await conn._on_pty_attach({"chat_id": s.cid})
    return s.got()


async def keys(s: Scene):
    await s.socket()._on_pty_input({"data": base64.b64encode(b"x").decode()})
    return s.got()


async def composer_keys(s: Scene):
    """A whole message typed from the composer."""
    await s.socket()._on_pty_input({"data": base64.b64encode(b"x").decode(), "composer": True})
    return s.got()


async def resize(s: Scene):
    await s.socket()._on_pty_resize({"rows": 10, "cols": 20})
    return s.got()


async def attachments(s: Scene):
    conn = s.socket()

    async def _judge(term):
        term.got.append("judged")
        return False
    conn._may_drive_terminal = _judge
    await conn._on_pty_attachments({"text": "hi"})
    return s.got()


async def stop(s: Scene):
    """Stop, between turns. With no terminal found the headless engine is asked."""
    conn = s.socket()
    headless = []

    async def _abort(sid):
        headless.append(sid)
        raise doors.Reached
    s.world.layer.abort = _abort
    with contextlib.suppress(doors.Reached):
        await conn._on_abort({})
    return "the engine" if headless else s.got()


async def a_queued_message(s: Scene):
    conn = s.socket(chat_id=None, session_id=None)
    from core.events.input_queue import QueuedInput, TurnInput

    async def _may(*_a, **_kw):
        return ""

    async def _type(term, *_a, **_kw):
        term.got.append("typed")
        raise doors.Reached
    conn._revalidate_session, conn._viewer_context = (lambda: True), (lambda: None)
    conn._deny_task_continue = conn._sender_refusal = _may
    conn._type_into_terminal, conn._resolve_layer_for_chat_async = _type, doors.areached
    s.mp.setattr("core.session.visibility.can_access_chat", lambda *a, **k: True)
    with contextlib.suppress(doors.Reached):
        await conn._deliver_queued(s.cid, [QueuedInput(
            queue_id="q1", chat_id=s.cid, author_sub=doors.OWNER, item=TurnInput("hi", chat_id=s.cid))])
    return s.got()


FIND = {f.__name__: f for f in (
    a_prompt, a_prompt_with_no_chat, the_one_shot, a_wake, a_send, a_visit, a_warm_up, a_start, a_heal, attach, keys,
    composer_keys, resize, attachments, stop, a_queued_message)}


# -- the doors that ask who may drive it -----------------------------------------------------------

async def a_card(s: Scene):
    """An answer to a permission card."""
    return await s.socket()._may_resolve_permission("req-unknown")


async def _answer(s: Scene, handler: str, msg: dict):
    from ws import dashboard_prompts
    conn, through = s.socket(), []

    async def _may(_rid):
        through.append(True)
        raise doors.Reached
    conn._may_resolve_permission = _may
    conn._forget_pending = lambda rid: None
    s.mp.setattr(dashboard_prompts, "prompt_answered", lambda rid: False)
    with contextlib.suppress(doors.Reached):
        await getattr(conn, handler)(msg)
    return bool(through)


async def a_card_in_a_terminal(s: Scene):
    """An answer while a machine's own terminal controls the session."""
    for t in s.terms.values():
        t.otodock_attached, t.user_sub = t.user_sub == THEIRS, doors.OWNER
    return await _answer(s, "_on_permission_response", {"request_id": "r", "approved": True})


async def a_plan_in_a_terminal(s: Scene):
    for t in s.terms.values():
        t.otodock_attached, t.user_sub = t.user_sub == THEIRS, doors.OWNER
    return await _answer(s, "_on_plan_review_response", {"request_id": "r", "action": "reject"})


async def a_mode(s: Scene):
    from core.session import session_state
    from ws import dashboard_restart
    s.mp.setattr(dashboard_restart, "_restart_in_mode", doors.areached)
    session_state.set_session_mode(OLD, "ask")
    conn = s.socket()

    async def _none(*_a, **_kw):
        return False
    conn._run_keeps_its_mode = conn._mode_pick_for_another = _none
    try:
        await conn._handle_mode_change({"mode": "plan", "chat_id": s.cid})
    except doors.Reached:
        return True
    return session_state.get_session_mode(OLD) == "plan"


async def a_stop(s: Scene):
    """An interrupt of a terminal's turn. ``None``: the engine was asked instead."""
    got = await stop(s)
    return None if got == "the engine" else bool(got)


async def a_take_over(s: Scene):
    from auth import providers
    s.mp.setattr(providers, "acting_role_of", lambda *a, **k: "manager")
    await s.socket()._handle_pty_takeover({"chat_id": s.cid})
    return s.got() or False


async def own_account(s: Scene):
    """The session let go because its sender's own account reached its cap."""
    from services.engines import subscription_pool
    from storage.billing import subscription_store
    conn, recycled = s.socket(), []

    async def _recycle(_why):
        recycled.append(True)
    conn._recycle_session = _recycle
    s.mp.setattr(subscription_pool, "get_session_subscription", lambda sid: "sub-1")
    s.mp.setattr(subscription_store, "get_subscription",
                 lambda sid: {"auth_type": "oauth", "owner_sub": doors.OWNER})
    await conn._recycle_if_on_own_oauth()
    return bool(recycled)


async def a_shared_chat(s: Scene):
    """A send on a shared chat whose session acts for another person."""
    s.world.put(OLD, doors.RUNS)
    conn, recycled = s.socket(), []

    async def _recycle(_why):
        recycled.append(True)

    async def _row(_cid):
        return s.row

    async def _facts():
        return object()
    conn._recycle_session, conn._shared_chat_row, conn._viewed_serving_facts = _recycle, _row, _facts
    conn._session_serves_sender = lambda *a: False
    conn._a_key_left_the_session = lambda: False
    await conn._heal_viewed_session({"text": "hi"})
    return bool(recycled)


async def a_switch(s: Scene):
    """The switch between the terminal and the chat view."""
    from ws import dashboard_restart

    async def _none(*_a, **_kw):
        return None
    s.mp.setattr(dashboard_restart, "history_and_rewarm", _none)
    conn = s.socket()

    async def _chat(_cid, **_kw):
        return s.row
    conn._open_chat_by_id = _chat
    await conn._handle_switch_execution_mode({"execution_mode": "-p", "chat_id": s.cid})
    return "pty_status" not in doors.types(conn) and not any(
        f.get("state") == "read_only" for f in conn.sent)


async def a_plan(s: Scene):
    """Implement plan."""
    from core.session import chat_rebuild
    s.mp.setattr(chat_rebuild, "close_chat_session", doors.areached)
    try:
        await s.socket()._implement_plan_held("plan.md", "ask")
    except doors.Reached:
        return True
    return False


ASK = {f.__name__: f for f in (
    a_card, a_card_in_a_terminal, a_plan_in_a_terminal, a_mode, a_stop, a_take_over, own_account, a_shared_chat,
    a_switch, a_plan)}


# -- what each door finds -----------------------------------------------------------------------------
#
# In the order of SETUPS: nothing, old, old ended, new, "old ended, new",
# "old and new", "another chat's", "another chat's, new". "-" is nothing.

_ID_ALONE = "- old - - - old old old"           # the registered id, alive, of any chat
_REGISTERED = "- old old - old old old old"     # the registered id, ended or another chat's too

FOUND = {
    # Delivery. A prompt asks the chat alone. With no chat it has the id alone.
    "a_prompt": "- old - new new new - new",
    "a_prompt_with_no_chat": _ID_ALONE,
    "a_queued_message": "- old - new new new - new",
    "a_send": "- old - new new new - new",
    # Both: what is asked is whether anything would be written beside.
    "the_one_shot": "- refused - refused refused refused refused refused",
    "a_wake": "- refused - refused refused refused refused refused",
    # A visit and a warm-up attach to the chat's, under whatever id it runs.
    "a_visit": "- old - new new new - new",
    "a_warm_up": "- old - new new new - new",
    # A start asks the id alone, on purpose: what must not be written twice
    # is the id's own transcript.
    "a_start": _ID_ALONE,
    "a_heal": _ID_ALONE.replace("old", "refused"),
    "attach": "- old - - - old - -",
    # What this page shows: by its id on purpose, the ended one's too.
    "keys": _REGISTERED,
    "resize": _REGISTERED,
    # A whole message from the composer is no key: what the page shows while
    # it is this chat's and runs, else the chat's, else answered.
    "composer_keys": "- old - new new old - new",
    "attachments": "- old - new new old - new",
    # What the page shows, else the chat's. With none the headless engine.
    "stop": "engine old engine new new old engine new",
}


@pytest.mark.parametrize("door", FIND)
def test_the_terminal_a_door_finds(monkeypatch, door):
    out = []
    for setup in SETUPS:
        with monkeypatch.context() as mp:
            out.append(_run(FIND[door](Scene(mp, setup))) or "-")
    assert " ".join(out) == FOUND[door].replace("engine", "the engine")


# -- whose answer a guard takes --------------------------------------------------------------------------

#: What is registered, who drives the terminal under the socket's id, and who the other.
CASES = {
    "nothing": ("nothing", "", ""),
    "mine": ("old", "mine", ""),
    "theirs": ("old", "theirs", ""),
    "theirs ended": ("old ended", "theirs", ""),
    "the other mine": ("new", "", "mine"),
    "the other theirs": ("new", "", "theirs"),
    "mine ended, the other theirs": ("old ended, new", "mine", "theirs"),
    "theirs ended, the other mine": ("old ended, new", "theirs", "mine"),
    "mine, the other theirs": ("old and new", "mine", "theirs"),
    "theirs, the other mine": ("old and new", "theirs", "mine"),
}

#: The chat's live terminal, or the one under the id, ended or not: either refuses.
_EITHER = {"theirs", "theirs ended", "the other theirs", "mine ended, the other theirs",
           "theirs ended, the other mine", "mine, the other theirs", "theirs, the other mine"}
#: The chat's live terminal decides, the newest.
_BY_CHAT = {"theirs", "the other theirs", "mine ended, the other theirs", "mine, the other theirs"}

REFUSED = {
    "a_card": _EITHER, "a_card_in_a_terminal": _EITHER, "a_plan_in_a_terminal": _EITHER,
    "a_shared_chat": _EITHER,
    # A pick on a live terminal starts it again in the mode: the chat's terminal answers first.
    "a_mode": _BY_CHAT | {"theirs ended"},
    "a_switch": _BY_CHAT, "a_plan": _BY_CHAT,
    # Any terminal there keeps the session: whose it is is not asked.
    "own_account": set(CASES) - {"nothing"},
}


@pytest.mark.parametrize("door", REFUSED)
def test_whose_answer_a_guard_takes(monkeypatch, door):
    refused = set()
    for case, (setup, old, new) in CASES.items():
        with monkeypatch.context() as mp:
            s = Scene(mp, setup, old_by=THEIRS if old == "theirs" else doors.OWNER,
                      new_by=THEIRS if new == "theirs" else doors.OWNER)
            if not _run(ASK[door](s)):
                refused.add(case)
    assert refused == REFUSED[door]


@pytest.mark.parametrize(("door", "answers"), [
    # A Stop interrupts the chat's terminal, and any of them that is another
    # person's refuses it. With none that runs the engine is asked.
    ("a_stop", {"mine": True, "the other mine": True, **dict.fromkeys(
        ["theirs", "the other theirs", "mine ended, the other theirs", "theirs ended, the other mine",
         "mine, the other theirs", "theirs, the other mine"], False)}),
    # A take-over closes the one under the id, when another person drives it.
    ("a_take_over", {"theirs": "old", "theirs, the other mine": "old"}),
])
def test_a_stop_and_a_take_over(monkeypatch, door, answers):
    usual = {"a_stop": None, "a_take_over": False}[door]
    for case, (setup, old, new) in CASES.items():
        with monkeypatch.context() as mp:
            s = Scene(mp, setup, old_by=THEIRS if old == "theirs" else doors.OWNER,
                      new_by=THEIRS if new == "theirs" else doors.OWNER)
            assert _run(ASK[door](s)) == answers.get(case, usual), case


@pytest.mark.parametrize("setup", ["new", "another chat's, new"])
def test_a_stop_while_a_headless_turn_runs_on_the_chat(monkeypatch, setup):
    """The turn is what is stopped, whatever terminal the chat has beside it."""
    from core.events import stream_pump
    s = Scene(monkeypatch, setup)
    monkeypatch.setitem(stream_pump._active_pumps, s.cid, SimpleNamespace(
        is_done=False, stopped=False, session_id=OLD, source_type="dashboard", wake_person="", chat_id=s.cid))
    assert s.socket()._stopped_terminal() is None


# -- the lookup ---------------------------------------------------------------------------------------------

def test_the_lookup_by_chat(monkeypatch):
    """The newest alive, of one machine when asked. A chat with no name has none."""
    s = Scene(monkeypatch, "old and new")
    find = interactive_session.find_live_for_chat
    assert find(s.cid) is s.terms["new"] and find(s.cid, target="m-door") is s.terms["new"]
    assert find(s.cid, target=doors.MACHINE) is None and find("") is None
    s.terms["old"].target = doors.MACHINE
    assert find(s.cid, target=doors.MACHINE) is s.terms["old"]
    s.terms["new"].alive = False
    assert find(s.cid) is s.terms["old"] and find(s.cid, target="m-door") is None
    assert interactive_session.get(NEW) is s.terms["new"]      # ended, and still registered


def test_the_lookup_of_a_caller_that_asks_for_an_id_too(monkeypatch):
    """The chat's own first. The id's answers with none of the chat's, or
    with no chat, whichever chat it is of, and never one that ended."""
    find = interactive_session.find_live_for_chat
    found = {}
    for setup in SETUPS:
        with monkeypatch.context() as mp:
            s = Scene(mp, setup)
            names = {id(t): n for n, t in s.terms.items()}
            found[setup] = (names.get(id(find(s.cid, or_session=OLD)), "-"),
                            names.get(id(find("", or_session=OLD)), "-"), names.get(id(find("")), "-"))
    assert found == {
        "nothing": ("-", "-", "-"), "old": ("old", "old", "-"), "old ended": ("-", "-", "-"),
        "new": ("new", "-", "-"), "old ended, new": ("new", "-", "-"), "old and new": ("new", "old", "-"),
        "another chat's": ("old", "old", "-"), "another chat's, new": ("new", "old", "-")}


def test_the_terminals_a_guard_asks(monkeypatch):
    asked = {}
    for setup in SETUPS:
        with monkeypatch.context() as mp:
            s = Scene(mp, setup)
            names = {id(t): n for n, t in s.terms.items()}
            asked[setup] = " ".join(names[id(t)] for t in interactive_session.terminals_to_ask(s.cid, OLD))
            assert interactive_session.terminals_to_ask(None, None) == []
    assert asked == {
        "nothing": "", "old": "old", "old ended": "old", "new": "new", "old ended, new": "new old",
        "old and new": "new old", "another chat's": "old", "another chat's, new": "new old"}


@pytest.mark.parametrize("what", ["_on_pty_input", "_on_pty_attachments"])
@pytest.mark.parametrize("setup", ["nothing", "old ended", "old closing", "another chat's"])
def test_a_composers_message_with_no_terminal_is_answered(monkeypatch, what, setup):
    """One that ends takes nothing more: what is queued in it is never delivered."""
    s = Scene(monkeypatch, setup.replace("closing", "").strip() or "old")
    if setup == "old closing":
        s.terms["old"].closing = True
    conn = s.socket()
    _run(getattr(conn, what)({"data": base64.b64encode(b"hi\r").decode(), "composer": True, "text": "hi"}))
    assert doors.types(conn) == ["pty_exit", "error"] and s.got() == ""


def test_a_composers_message_while_its_terminal_ends_goes_to_the_chats_next(monkeypatch):
    s = Scene(monkeypatch, "old and new")
    s.terms["old"].closing = True
    conn = s.socket()
    _run(conn._on_pty_input({"data": base64.b64encode(b"hi\r").decode(), "composer": True}))
    assert s.got() == "new" and conn.sent == []


@pytest.mark.parametrize(("starts", "by", "answer", "got"), [
    ("a terminal", doors.OWNER, "answered", "old"), ("another's terminal", "local:someone-else", "refused", ""),
    ("no terminal", "", "ready", "")])
def test_a_send_whose_warm_up_starts_the_chats_terminal_is_typed_into_it(monkeypatch, starts, by, answer, got):
    """The chat's session had ended: the message goes where the warm-up led,
    and no turn is started beside the terminal."""
    s = Scene(monkeypatch, "nothing")
    conn = s.socket()

    async def _warm(_msg, *, background=True):
        conn.session_id = OLD
        if starts != "no terminal":
            s._add("old", OLD, s.cid, by)

    async def _type(term, *_a, **_kw):
        term.got.append("typed")

    async def _none(*_a, **_kw):
        return None
    conn._handle_warmup, conn._type_into_terminal, conn._waits_for_compute = _warm, _type, _none
    conn._shared_chat_row = _none
    assert _run(conn._heal_viewed_session({"text": "hi"})) == answer
    assert s.got() == got
