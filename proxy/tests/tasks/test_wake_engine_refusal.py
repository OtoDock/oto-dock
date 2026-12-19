"""A wake whose turn the engine refused at its usage limit, or whose sign-in
the AI provider refused (``services/scheduler/delivery.py``): the rung that
ran the turn hands back that the engine refused it before it answered
anything, and why, the wake is not taken up (its record goes back to the store with one try more and the time
of the refusal), no door but its person's own turn offers it again for five
minutes nor after its third try, and the chat's person is told once, across
a restart too."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from core.events import stored_wakes, stream_pump, turn_ending
from core.events.turn_cards import turn_ended_block
from services.scheduler import delivery, run_end
from storage import database as task_store
from storage.automation import db_tasks, run_status
from storage.chat import db_chat_wakes
from storage.pg import get_conn
from ws import wire_events as wire

AGENT, CALLER = "pa", "boss"
BOSS_CHAT, BOSS_SID = "c-boss", "s-boss"
STAMP = "2026-11-26T10:00:00+00:00"


@pytest.fixture(autouse=True)
def _clean():
    yield
    delivery._offered_at.clear()
    stored_wakes._stored_wake_chats.discard(BOSS_CHAT)
    run_end._senders.clear()


@pytest.fixture
def engine(monkeypatch):
    """Every wake's turn runs to its end on a headless rung, whose answer
    says whether the engine refused it (``state["out"]``). The pump's end
    replays the chat's noted wakes as the pump runs it, once before the
    rung answers and once after; ``noted`` records whether the chat was
    noted right after the outcome's hook. With ``other_card`` another
    turn's limit card lands in the chat while the wake runs."""
    from core.session import chat_rebuild
    from core.session.session_delivery import DeliveryOutcome
    from services.notifications import notification_manager
    state: dict = {"out": True, "why": turn_ending.LIMIT, "turns": [], "told": [], "noted": [],
                   "other_card": False, "bodies": []}

    async def _rebuild(chat_id, text, **kw):
        state["turns"].append(text)
        if state["other_card"]:
            task_store.add_chat_message(
                chat_id, "event", "", event_type=wire.SYSTEM,
                event_data=json.dumps(turn_ended_block(turn_ending.TurnEnding(reason=turn_ending.LIMIT))))
        if not state["out"]:
            task_store.add_chat_message(chat_id, "assistant", "taken up")
        outcome = DeliveryOutcome("persistent", response="", chat_id=chat_id,
                                  session_id=kw.get("session_id") or "", tried=True,
                                  refusal=state["why"] if state["out"] else "",
                                  unanswered=state.get("unanswered", False),
                                  stopped=state.get("stopped", False))
        stream_pump.replay_noted_wakes(chat_id)
        await kw["on_outcome"](outcome)
        state["noted"].append(chat_id in stored_wakes._stored_wake_chats)
        stream_pump.replay_noted_wakes(chat_id)
        return outcome

    async def _told(title, body, **kw):
        state["told"].append((title, kw.get("target"), kw.get("chat_id")))
        state["bodies"].append(body)
    monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
    monkeypatch.setattr(notification_manager, "fire_notification", _told)
    return state


def _delegation(task_id: str = "dyn-e1") -> str:
    task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
    task_store.update_chat(BOSS_CHAT, session_id=BOSS_SID)
    task_store.create_dynamic_task(
        task_id, AGENT, "lane", "do it", "cli", "cron", "0 3 1 1 *", None, None, 3600, "user-admin",
        on_complete_agent=CALLER, on_complete_prompt="report: {{output}}",
        on_complete_chat_id=BOSS_CHAT, on_complete_session_id=BOSS_SID, scope="agent")
    return task_id


def _owed(task_id: str, run_id: str, words: str) -> str:
    task_store.create_run(run_id, task_id, AGENT, "delegate", None, "do it", task_type="delegate")
    db_tasks.end_run(run_id, run_status.COMPLETED, owes_report=True,
                     shape=run_end.shape_of(run_status.COMPLETED, words), completed_at=STAMP)
    return run_id


async def _settled() -> None:
    """The delivery's and the pump ends' own tasks of this loop to their end
    (each ``asyncio.run`` of a test is a loop of its own, and a task an
    earlier one left registered is not this loop's to await)."""
    from core import background
    loop = asyncio.get_running_loop()
    for _ in range(5):
        tasks = [*background.running("delivery"), *background.running("run_end"),
                 *background.running(stream_pump.REPLAY_OWNER)]
        await asyncio.gather(*(t for t in tasks if t.get_loop() is loop), return_exceptions=True)
        await asyncio.sleep(0.01)


async def _sent(run_id: str) -> None:
    await run_end.send(run_id)
    await _settled()


async def _offered(**kw) -> int:
    woken = await delivery.redeliver_pending_wakes(**kw)
    await _settled()
    return woken


def _stored() -> list[dict]:
    return task_store.wake_records((task_store.get_chat(BOSS_CHAT) or {}).get("pending_delegate_wake") or "")


def _tries() -> list[int]:
    return [int(r.get("tries") or 0) for r in _stored()]


def _five_minutes_on() -> None:
    """The stored records' refusals, unanswered ends and stores six minutes
    back."""
    back = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat()
    marks = (db_chat_wakes.REFUSED, db_chat_wakes.UNANSWERED)
    records = [{**r, "since": back, **{m: back for m in marks if r.get(m)}} for r in _stored()]
    with get_conn() as conn:
        conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s",
                     (json.dumps(records), BOSS_CHAT))
        conn.commit()


def test_two_results_refused_in_a_row_are_each_offered_once_and_told_once(engine):
    """The second result's turn ends with the first one stored: its pump's
    end offers nothing, since a refused put-back notes no chat."""
    tid = _delegation()
    first = _owed(tid, "run-e1", "the first answer")
    asyncio.run(_sent(first))
    second = _owed(tid, "run-e2", "the second answer")
    asyncio.run(_sent(second))
    assert engine["turns"] == ["report: the first answer", "report: the second answer"]
    assert engine["noted"] == [False, False]
    assert sorted(r["run_id"] for r in _stored()) == sorted([first, second])
    assert _tries() == [1, 1] and all(r.get(db_chat_wakes.REFUSED) for r in _stored())
    assert engine["told"] == [(delivery.REFUSED_TITLE, "user-admin", BOSS_CHAT)]


def test_the_retrys_offer_runs_one_turn_and_counts_one_try_and_three_end_the_offers(engine):
    tid = _delegation()
    asyncio.run(_sent(_owed(tid, "run-e1", "the answer")))
    assert len(engine["turns"]) == 1 and _tries() == [1]
    # Five minutes after the refusal the retry offers it once.
    asyncio.run(delivery.retry_stored_wakes())
    assert len(engine["turns"]) == 1
    _five_minutes_on()
    asyncio.run(delivery.retry_stored_wakes())
    asyncio.run(_settled())
    assert len(engine["turns"]) == 2 and _tries() == [2]
    _five_minutes_on()
    delivery._offered_at.clear()
    assert asyncio.run(_offered(chats=[task_store.get_chat(BOSS_CHAT)], counts_tries=True)) == 0
    assert len(engine["turns"]) == 3 and _tries() == [3]
    # Its third try spent: it waits for its person's next message.
    _five_minutes_on()
    delivery._offered_at.clear()
    asyncio.run(delivery.retry_stored_wakes())
    assert asyncio.run(_offered()) == 0
    assert len(engine["turns"]) == 3 and delivery.held_after_refusal(_stored()[0])
    assert len(engine["told"]) == 1


def test_a_machines_return_right_after_a_refusal_offers_nothing(engine, monkeypatch):
    from tests._away_rig import machine, machines_there
    there = machines_there(monkeypatch)
    mid = machine(seen_hours=0)
    there.add(mid)
    tid = _delegation()
    task_store.update_chat(BOSS_CHAT, execution_target=mid)
    asyncio.run(_sent(_owed(tid, "run-e1", "the answer")))
    assert asyncio.run(_offered(machine_id=mid)) == 0
    assert asyncio.run(_offered()) == 0

    async def _a_pump_end() -> None:
        stream_pump.note_stored_wake(BOSS_CHAT)
        stream_pump.replay_noted_wakes(BOSS_CHAT)
        await _settled()
    asyncio.run(_a_pump_end())
    assert len(engine["turns"]) == 1 and _tries() == [1]
    _five_minutes_on()
    asyncio.run(_offered(machine_id=mid))
    assert len(engine["turns"]) == 2 and _tries() == [2]


def test_a_limit_card_of_another_turn_leaves_the_wake_that_ran_well_taken_up(engine):
    engine["out"], engine["other_card"] = False, True
    asyncio.run(_sent(_owed(_delegation(), "run-e1", "the answer")))
    assert len(engine["turns"]) == 1
    assert _stored() == [] and engine["told"] == []


def test_its_person_is_told_once_across_a_restart(engine):
    asyncio.run(_sent(_owed(_delegation(), "run-e1", "the answer")))
    assert len(engine["told"]) == 1
    # A restart: what this process held in memory is gone, the store stays.
    delivery._offered_at.clear()
    stored_wakes._stored_wake_chats.discard(BOSS_CHAT)
    run_end._senders.clear()
    _five_minutes_on()
    assert asyncio.run(_offered()) == 0
    assert len(engine["turns"]) == 2 and _tries() == [2]
    assert len(engine["told"]) == 1


def test_the_notice_names_the_agent_as_the_dashboard_does(engine):
    from storage.agents import agent_store
    agent_store.create_agent(CALLER, "Head of Ops", collaborative=True, default_scope="user")
    asyncio.run(_sent(_owed(_delegation(), "run-e1", "the answer")))
    (body,) = engine["bodies"]
    assert body.startswith("Head of Ops could not take up a result in a chat")


def test_a_wake_taken_up_tells_the_next_refusal_anew(engine):
    tid = _delegation()
    asyncio.run(_sent(_owed(tid, "run-e1", "the answer")))
    engine["out"] = False
    _five_minutes_on()
    assert asyncio.run(_offered(chats=[task_store.get_chat(BOSS_CHAT)])) == 1
    assert _stored() == [] and "report: the answer" in engine["turns"][-1]
    engine["out"] = True
    asyncio.run(_sent(_owed(tid, "run-e2", "a later answer")))
    assert len(engine["told"]) == 2


def test_a_sign_in_read_from_the_words_leaves_the_flag_unset():
    """A refused sign-in read from an engine's words alone keeps the wake and
    changes nothing else: the flag stays unset, so the turn's card stays the
    plain error's and the pool repairs no account's sign-in on it (both
    read the flag: ``TurnEnding.line``, ``pool_tokens.repair_sign_in_soon``'s
    two doors)."""
    words = turn_ending.TurnEnding(reason=turn_ending.ERROR, detail="Invalid API key · Please run /login")
    flagged = turn_ending.TurnEnding(reason=turn_ending.ERROR, detail=words.detail, sign_in=True)
    assert turn_ending.refuses_sign_in(words) and turn_ending.refuses_sign_in(flagged)
    assert not words.sign_in and not turn_ending.from_dict(words.as_dict()).sign_in
    assert "sign-in was refused" not in words.line() and "sign-in was refused" in flagged.line()


def test_a_sign_in_refusal_tells_its_person_once_in_the_sign_in_words(engine):
    from storage.agents import agent_store
    agent_store.create_agent(CALLER, "Head of Ops", collaborative=True, default_scope="user")
    engine["why"] = turn_ending.REFUSED_SIGN_IN
    tid = _delegation()
    asyncio.run(_sent(_owed(tid, "run-e1", "the answer")))
    (body,) = engine["bodies"]
    assert body == ("Head of Ops could not read a result in a chat. The AI provider refused the sign-in "
                    "of the account that chat uses. The result is kept. Sign in again in AI Engines, or "
                    "ask your admin if the account is shared. Your next message in that chat takes the "
                    "result up.")
    assert _tries() == [1]
    # A second refusal of another kind while the first waits: told once per chat.
    engine["why"] = turn_ending.LIMIT
    asyncio.run(_sent(_owed(tid, "run-e2", "a later answer")))
    assert len(engine["told"]) == 1


class _LimitLayer:
    """A session whose turn says ``words`` (none for nothing), then ends at
    the account's usage limit (``limit``), or on an error whose sign-in the
    provider refused (``sign_in``: the engine's flag, or its words alone),
    or with its result when neither is set."""

    def __init__(self, words: tuple[str, ...], limit: bool, sign_in: str = "", stop: str = ""):
        self.words, self.limit, self.sign_in, self.stop = words, limit, sign_in, stop
        self._locks: dict = {}

    def session_lock(self, sid):
        return self._locks.setdefault(sid, asyncio.Lock())

    async def send_message(self, sid, prompt, settle_after_result=None):
        from core.events.common_events import DONE, ERROR, TEXT, CommonEvent
        from core.execution_layer import prompt_handed
        if not prompt_handed():                 # a real layer's mark, right before its frame
            return
        for word in self.words:
            yield CommonEvent(type=TEXT, data={"content": word})
        if self.stop:
            # The turn is stopped by a person's Stop, or by a stop no person
            # pressed on it (an access change).
            from services.agents import offboarding_sessions
            pump = stream_pump._active_pumps[_RUNG_CHAT]
            if self.stop == "person":
                _a_persons_stop(pump)
            else:
                offboarding_sessions.stop_turn(pump, queue_reason="revoked")
            await asyncio.sleep(0)
        if self.limit:
            ending = turn_ending.TurnEnding(reason=turn_ending.LIMIT, detail="You've hit your limit")
            yield CommonEvent(type=ERROR, data={"message": ending.detail, "ending": ending.as_dict()})
        elif self.sign_in:
            ending = turn_ending.TurnEnding(reason=turn_ending.ERROR, detail="Not logged in · Please run /login",
                                            sign_in=self.sign_in == "flag")
            yield CommonEvent(type=ERROR, data={"message": ending.detail, "ending": ending.as_dict()})
        else:
            yield CommonEvent(type=DONE, data={})

    def remote_stream_severed(self, sid):
        return False

    def session_idle_seconds(self, sid):
        return 0.0

    async def probe_session_process_dead(self, sid):
        return False

    async def wait_for_bg_subagents(self, sid, timeout=120.0):
        return

    async def drain_bg_commands(self, sid, *, budget=2.0):
        return False

    async def is_session_alive(self, sid):
        return True

    async def prepare_resume(self, sid):
        return


_RUNG_CHAT = "c-rung"


@pytest.mark.parametrize("words, limit, sign_in, pool, refusal", [
    ((), True, "", False, turn_ending.LIMIT),
    (("half an answer",), True, "", False, ""),
    (("the answer",), False, "", False, ""),
    ((), True, "", True, ""),
    ((), False, "flag", False, turn_ending.REFUSED_SIGN_IN),
    ((), False, "words", False, turn_ending.REFUSED_SIGN_IN),
    (("half an answer",), False, "flag", False, ""),
    ((), False, "", False, ""),
], ids=["refused-at-once", "answered-then-limited", "answered", "the-pool-takes-the-turn-on",
        "sign-in-refused-by-the-flag", "sign-in-refused-in-words-alone", "answered-then-sign-in-refused",
        "ended-before-any-answer"])
def test_the_rung_hands_back_whether_the_engine_refused_its_turn_before_it_answered(
        temp_db, monkeypatch, words, limit, sign_in, pool, refusal):
    from core.events.stream_pump import notification_manager as pump_notes
    from core.session import session_delivery
    from services.engines import subscription_pool
    from services.scheduler import lanes
    task_store.create_chat("c-rung", "user-admin", AGENT)

    async def _quiet(*a, **k):
        return None
    monkeypatch.setattr(pump_notes, "fire_ephemeral", _quiet)
    if pool:
        # Another account of the pool takes the limited turn on.
        async def _takes_it_on(*a, **k):
            return True
        monkeypatch.setattr(subscription_pool, "follow_ending", _takes_it_on)
    from services.engines import pool_tokens
    repaired: list[str] = []
    monkeypatch.setattr(pool_tokens, "repair_sign_in_soon", repaired.append)
    layer = _LimitLayer(words, limit, sign_in)

    async def _rung(session_id, agent, text, **kw):
        return await lanes._run_echo_turn_pumped(layer, session_id, "c-rung", agent, text)

    outcome = asyncio.run(session_delivery.deliver_prompt(
        "c-rung", "a result", source="delegate_result", session_id="s-rung", agent=AGENT,
        role="manager", persistent_fn=_rung, allow_pty=False, allow_ws=False))
    assert outcome.path == "persistent" and outcome.refusal == refusal
    # A turn that went out and ended before any answer, unrefused, is handed
    # back as such: its results go back as a second copy.
    assert outcome.unanswered is (not words and not refusal and not pool)
    # The pool's repair reads the engine's own flag alone: a refusal read
    # from the words never sets it.
    assert bool(repaired) is (sign_in == "flag")
    assert outcome.stopped is False


@pytest.mark.parametrize("words, stop", [((), "person"), (("half an answer",), "person"), ((), "platform")],
                         ids=["before-any-answer", "after-an-answer", "a stop no person pressed"])
def test_the_rung_hands_back_that_a_person_stopped_its_turn(temp_db, monkeypatch, words, stop):
    """A person's Stop on the turn a rung ran is handed back with it
    (``DeliveryOutcome.stopped``), so a wake whose turn it ended before any
    answer waits for a message in its chat. A stop no person pressed on it is
    not."""
    from core.events.stream_pump import notification_manager as pump_notes
    from core.session import session_delivery
    from services.scheduler import lanes
    task_store.create_chat(_RUNG_CHAT, "user-admin", AGENT)

    async def _quiet(*a, **k):
        return None
    monkeypatch.setattr(pump_notes, "fire_ephemeral", _quiet)
    layer = _LimitLayer(words, False, stop=stop)

    async def _rung(session_id, agent, text, **kw):
        return await lanes._run_echo_turn_pumped(layer, session_id, _RUNG_CHAT, agent, text)

    outcome = asyncio.run(session_delivery.deliver_prompt(
        _RUNG_CHAT, "a result", source="delegate_result", session_id="s-rung", agent=AGENT,
        role="manager", persistent_fn=_rung, allow_pty=False, allow_ws=False))
    assert outcome.stopped is (stop == "person") and outcome.unanswered is (not words)


def _a_persons_stop(pump) -> None:
    """A person's Stop of the turn, as the Stop's handler marks it and stops
    it on its hard path (``ws/dashboard_dispatch._on_abort``)."""
    from core.session import chat_rebuild
    from services.agents import offboarding_sessions
    chat_rebuild.mark_stopped(pump, by=chat_rebuild.STOP_BY_PERSON)
    offboarding_sessions.stop_turn(pump, drop_queued=False, by=chat_rebuild.STOP_BY_PERSON)


def _stops() -> dict:
    """Every door that stops a page's turn, by who asked."""
    from core.session import chat_rebuild
    from services.agents import offboarding_sessions
    def _access_change(pump):
        offboarding_sessions.stop_turn(pump, queue_reason="revoked")
    return {
        "a person's Stop": _a_persons_stop,
        "a person's engine switch": lambda pump: chat_rebuild.stop_running_turn(
            pump.session_id, by=chat_rebuild.STOP_BY_PERSON),
        "an access change": _access_change,
        "an account that left": lambda pump: offboarding_sessions.stop_turn(pump, queue_reason="stopped"),
        "a session closed by its id": lambda pump: chat_rebuild.stop_running_turn(
            pump.session_id, by=chat_rebuild.STOP_BY_PLATFORM),
        "a person's Stop, then an access change": lambda pump: (_a_persons_stop(pump), _access_change(pump)),
        "an access change, then a person's Stop": lambda pump: (_access_change(pump), _a_persons_stop(pump)),
    }


#: The stops in ``_stops`` a person pressed on that turn: they spend the tries.
_PERSONS = ("a person's Stop", "a person's engine switch", "a person's Stop, then an access change",
            "an access change, then a person's Stop")


def _page_turn(monkeypatch, *, words: tuple[str, ...], ending: turn_ending.TurnEnding | None,
               typed_by: str = "", handed: bool = True, stop=None) -> list[tuple]:
    """A page's turn on BOSS_CHAT that carries the chat's stored records
    (``ChatStreamPump.carried``, as ``_start_new_stream`` sets it), the
    engine saying ``words`` and then ending on ``ending``; ``stop``: a door
    that stops the turn (``_stops``). Returns the notices told."""
    from core.events.common_events import ERROR, PRODUCER_DONE, TEXT, CommonEvent
    from core.events.stream_pump import notification_manager as pump_notes
    from services.notifications import notification_manager
    told: list[tuple] = []

    async def _quiet(*a, **k):
        return None

    async def _told(title, body, **kw):
        told.append((title, body, kw.get("target")))
    monkeypatch.setattr(pump_notes, "fire_ephemeral", _quiet)
    monkeypatch.setattr(notification_manager, "fire_notification", _told)

    async def scenario() -> None:
        eq: asyncio.Queue = asyncio.Queue()
        for word in words:
            eq.put_nowait(CommonEvent(type=TEXT, data={"content": word}))
        if ending is not None:
            eq.put_nowait(CommonEvent(type=ERROR, data={"message": ending.detail, "ending": ending.as_dict()}))
        eq.put_nowait(CommonEvent(type=PRODUCER_DONE, data={}))
        producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        pump = stream_pump.ChatStreamPump(chat_id=BOSS_CHAT, session_id=BOSS_SID, producer=producer,
                                          event_queue=eq, perm_queue=None, chat_owner="user-admin",
                                          chat_agent=CALLER)
        pump.carried = task_store.claim_pending_wake_records(BOSS_CHAT)
        pump.typed_by = typed_by
        if handed:
            assert pump.handed()          # the layer wrote the prompt's frame
        stream_pump._active_pumps[BOSS_CHAT] = pump
        try:
            if stop is not None:
                stopped = stop(pump)
                if asyncio.iscoroutine(stopped):
                    await stopped
            await pump.start()
        finally:
            stream_pump._active_pumps.pop(BOSS_CHAT, None)
            stream_pump._chat_streaming_state.pop(BOSS_CHAT, None)
            producer.cancel()
        await _settled()
    asyncio.run(scenario())
    return told


_REFUSALS = {
    "limit": turn_ending.TurnEnding(reason=turn_ending.LIMIT, detail="You've hit your limit"),
    "sign-in": turn_ending.TurnEnding(reason=turn_ending.ERROR, detail="Invalid API key", sign_in=True),
}


@pytest.mark.parametrize("why", sorted(_REFUSALS))
@pytest.mark.parametrize("words", [(), ("half an answer",)], ids=["at-once", "answered-first"])
def test_a_page_turn_the_engine_refused_at_once_puts_back_the_results_it_carried(
        temp_db, monkeypatch, why, words):
    task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
    task_store.append_pending_delegate_wake(BOSS_CHAT, "report: the answer", person="user-admin",
                                            role="manager")
    _page_turn(monkeypatch, words=words, ending=_REFUSALS[why], typed_by="user-admin")
    if words:
        # The turn answered first: it took the result up.
        assert _stored() == []
        return
    (back,) = _stored()
    assert back["tries"] == 1 and back.get(db_chat_wakes.REFUSED)
    assert back["person"] == "user-admin" and back["prompt"].endswith("report: the answer")


@pytest.mark.parametrize("typed_by, told", [("", 1), ("user-admin", 0)], ids=["nobody-typed", "typed"])
def test_a_result_the_page_ran_for_nobody_and_the_engine_refused_tells_once(
        temp_db, monkeypatch, typed_by, told):
    task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
    task_store.append_pending_delegate_wake(BOSS_CHAT, "report: the answer", person="user-admin",
                                            role="manager")
    notices = _page_turn(monkeypatch, words=(), ending=_REFUSALS["limit"], typed_by=typed_by)
    assert len(notices) == told and len(_stored()) == 1


def test_a_result_kept_after_a_refusal_says_it_may_be_a_second_copy(engine):
    asyncio.run(_sent(_owed(_delegation(), "run-e1", "the answer")))
    for _ in range(2):
        _five_minutes_on()
        asyncio.run(_offered())
    (back,) = _stored()
    assert back["tries"] == 3
    # The engine kept each refused turn in its own history: the agent is told
    # the result may be a second copy, once, however often it was refused.
    assert back["prompt"].count(delivery.SECOND_COPY) == 1
    assert back["prompt"].startswith(delivery.SECOND_COPY) and back["prompt"].endswith("report: the answer")
    # The line says what to do with a copy: a mail is not sent twice.
    assert delivery.SECOND_COPY == ("This result may already be above in this conversation. If it is, "
                                    "this is a second copy: do not act on it again.")


class _Pty:
    def __init__(self):
        self.closed, self.written = False, []

    def resize(self, rows, cols):
        pass

    def write(self, data):
        self.written.append(data)

    def scrollback(self):
        return b""

    def close(self, signal_child=True):
        self.closed = True


def _held_for_good() -> None:
    """The stored records refused three times: held for good, for the person's own message."""
    records = [{**r, "tries": 3, db_chat_wakes.REFUSED: STAMP} for r in _stored()]
    with get_conn() as conn:
        conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s",
                     (json.dumps(records), BOSS_CHAT))
        conn.commit()


@pytest.mark.parametrize("went_in", [True, False], ids=["the-line-went-in", "the-terminal-took-nothing"])
def test_a_line_typed_into_a_terminal_takes_up_a_result_held_for_good(temp_db, monkeypatch, went_in):
    from core import background
    from core.session import interactive_session
    task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
    task_store.append_pending_delegate_wake(BOSS_CHAT, "report: the answer", person="user-admin",
                                            role="manager")
    _held_for_good()
    queued: list[tuple] = []

    async def scenario() -> None:
        s = interactive_session.InteractiveSession(
            target="m-stand-in",
            session_id=BOSS_SID, chat_id=BOSS_CHAT, agent_name=CALLER, user_sub="user-admin",
            role="manager", username="boss")
        s.pty, s._ready = _Pty(), True
        monkeypatch.setattr(s, "queue_prompt", lambda text, source, **kw: queued.append(
            (text, source, kw.get("steer"))) or {"text": text})
        if not went_in:
            # A terminal attached through ``otodock`` keeps the line: nothing went in.
            monkeypatch.setattr(s, "write_input", lambda data: False)
        assert s.deliver_dashboard_input(b"go on\r", composer=True, sender_sub="user-admin")
        for _ in range(3):
            await asyncio.gather(*background.running("interactive_session"), return_exceptions=True)
            await asyncio.sleep(0.01)
    asyncio.run(scenario())
    if went_in:
        assert queued == [("report: the answer", "delegate_result_replay", True)] and _stored() == []
    else:
        assert queued == [] and _tries() == [3]


class _AwayTerminal:
    """The chat's live terminal, its computer away (``waits_for_machine``)."""

    def __init__(self, away: bool):
        self.chat_id, self.session_id, self.payer = BOSS_CHAT, BOSS_SID, None
        self.waits_for_machine, self.alive, self.queued = away, True, []

    def queue_prompt(self, text, source, **kw):
        self.queued.append(text)
        return {"text": text}


def test_a_stored_wake_stays_stored_while_its_terminals_computer_is_away(temp_db, monkeypatch):
    from core.session import interactive_session, session_delivery
    task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
    task_store.append_pending_delegate_wake(BOSS_CHAT, "report: the answer", person="user-admin",
                                            role="manager")
    away = _AwayTerminal(True)
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda chat_id, **kw: away)
    # The ladder types nothing into it: its caller stores the wake.
    outcome = asyncio.run(session_delivery.deliver_prompt(
        BOSS_CHAT, "a result", source="delegate_result", session_id=BOSS_SID, agent=CALLER,
        role="manager", allow_ws=False))
    assert outcome.path == "none" and away.queued == []
    # The hand-off of the stored wakes gives it none, and the record stays.
    assert asyncio.run(delivery.hand_stored_wakes_to(away)) == 0 and len(_stored()) == 1
    back = _AwayTerminal(False)
    assert asyncio.run(delivery.hand_stored_wakes_to(back)) == 1
    assert back.queued == ["report: the answer"] and _stored() == []



@pytest.mark.parametrize("handed, words", [(False, ()), (True, ("an answer",)), (True, ())],
                         ids=["never-sent", "sent", "sent-ended-before-any-answer"])
def test_a_page_turn_keeps_its_results_only_once_its_turn_answered(temp_db, monkeypatch, handed, words):
    """A page's turn that ends before its layer wrote the prompt's frame
    (stopped, its session gone) puts back what it carried, as it was, and
    counts no try. One whose frame went out and that ended before it
    answered anything puts it back as a second copy, the engine may hold it,
    and counts one try as a refusal does. A turn that answered took its
    results up."""
    task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
    task_store.append_pending_delegate_wake(BOSS_CHAT, "report: the answer", person="user-admin",
                                            role="manager")
    _page_turn(monkeypatch, words=words, ending=None, handed=handed)
    if words:
        assert _stored() == []
        return
    (back,) = _stored()
    said = delivery.SECOND_COPY + "\n\n" if handed else ""
    assert back["prompt"] == said + "report: the answer"
    assert not back.get(db_chat_wakes.REFUSED)
    assert (back.get("tries"), bool(back.get(db_chat_wakes.UNANSWERED))) == ((1, True) if handed else (None, False))


@pytest.mark.parametrize("road", ["its send", "the sweep"])
def test_a_result_whose_turn_went_out_and_ended_before_it_answered_goes_back_as_a_second_copy(engine, road):
    """The ladder's turn went out and ended before it answered anything (a
    turn lost or stopped, a frame the computer did not answer): the wake goes
    back with the second copy's line and one try counted, as a refusal's,
    and nobody is told."""
    engine["out"], engine["unanswered"] = False, True
    if road == "its send":
        asyncio.run(_sent(_owed(_delegation(), "run-u1", "the answer")))
    else:
        _delegation()
        task_store.append_pending_delegate_wake(BOSS_CHAT, "report: the answer", person="user-admin",
                                                role="manager", run_id="run-u2")
        asyncio.run(_offered())
    (back,) = _stored()
    assert back["prompt"] == delivery.SECOND_COPY + "\n\nreport: the answer"
    assert back.get("tries") == 1 and back.get(db_chat_wakes.UNANSWERED)
    assert not back.get(db_chat_wakes.REFUSED) and engine["told"] == []


def test_a_wake_whose_turn_keeps_ending_before_it_answers_ends_at_its_third_try(engine):
    """The reader's probe A: a wake whose every turn goes out and ends
    before it answers anything (a full context, an engine that exits at
    once, a provider that is down) counts one try each time, so the
    five-minute retry ends at three, and then only a message in its chat
    offers it. Nobody is told."""
    engine["out"], engine["unanswered"] = False, True
    asyncio.run(_sent(_owed(_delegation(), "run-u1", "the answer")))
    assert len(engine["turns"]) == 1 and _tries() == [1]
    # For five minutes no door but a message in its chat offers it.
    assert delivery.held_after_refusal(_stored()[0]) and asyncio.run(_offered()) == 0
    for _ in range(8):
        _five_minutes_on()
        delivery._offered_at.clear()
        asyncio.run(delivery.retry_stored_wakes())
        asyncio.run(_settled())
    assert len(engine["turns"]) == 3 and _tries() == [3]
    assert delivery.held_after_refusal(_stored()[0]) and engine["told"] == []


@pytest.mark.parametrize("road", ["the page", "its send", "the sweep"])
def test_after_a_persons_stop_only_a_message_in_its_chat_offers_the_wake(engine, monkeypatch, road):
    """The reader's probe B: a person presses Stop on a turn that carried a
    result before the agent said anything. The result goes back as a second
    copy, and the platform never starts that turn again by itself: the
    retry, a restart's catch-up and a computer's return pass it by. The
    person's next message in that chat takes it up."""
    if road == "the page":
        task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
        task_store.update_chat(BOSS_CHAT, session_id=BOSS_SID)
        task_store.append_pending_delegate_wake(BOSS_CHAT, "report: the answer", person="user-admin",
                                                role="manager")
        _page_turn(monkeypatch, words=(), ending=turn_ending.TurnEnding(reason=turn_ending.STOPPED),
                   typed_by="user-admin", handed=True, stop=_a_persons_stop)
    else:
        engine["out"], engine["unanswered"], engine["stopped"] = False, True, True
        if road == "its send":
            asyncio.run(_sent(_owed(_delegation(), "run-u1", "the answer")))
        else:
            _delegation()
            task_store.append_pending_delegate_wake(BOSS_CHAT, "report: the answer", person="user-admin",
                                                    role="manager", run_id="run-u2")
            asyncio.run(_offered())
            assert len(engine["turns"]) == 1
    (back,) = _stored()
    assert back["prompt"].startswith(delivery.SECOND_COPY) and delivery.held_after_refusal(back)
    _five_minutes_on()
    due = task_store.list_chats_with_due_wakes(delivery._retry_before(), delivery.WAKE_RETRY_TRIES)
    assert BOSS_CHAT not in [c["id"] for c in due]
    delivery._offered_at.clear()
    turns = len(engine["turns"])
    assert asyncio.run(_offered()) == 0 and len(engine["turns"]) == turns
    from core.session import chat_rebuild
    every = lambda record: True
    assert delivery.claim_for_turn(BOSS_CHAT, notes=False, take=chat_rebuild.turn_taker(every, False)) == []
    taken = delivery.claim_for_turn(BOSS_CHAT, notes=True, take=chat_rebuild.turn_taker(every, True))
    assert [r["prompt"] for r in taken] == [back["prompt"]]


@pytest.mark.parametrize("stop", ["a person's Stop", "a person's engine switch", "an access change",
                                  "an account that left", "a session closed by its id",
                                  "a person's Stop, then an access change", "an access change, then a person's Stop"])
def test_a_stop_no_person_pressed_counts_one_try(temp_db, monkeypatch, stop):
    """A turn that carried a result and was stopped before it answered: only
    a Stop a person pressed on that turn spends the result's tries, so only
    a message in that chat offers it again: the page's Stop, or the engine
    switch that stops the turn under a card, through the session's own stop.
    Any other stop (a person whose access changed, an account that left the
    agent, a session closed by its id) counts one try, and the retry offers
    it again five minutes later. A person's Stop, once set on the turn,
    stays, whichever stop comes first."""
    task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
    task_store.update_chat(BOSS_CHAT, session_id=BOSS_SID)
    task_store.append_pending_delegate_wake(BOSS_CHAT, "report: the answer", person="user-admin",
                                            role="manager")
    _page_turn(monkeypatch, words=(), ending=None, handed=True, stop=_stops()[stop])
    (back,) = _stored()
    person = stop in _PERSONS
    assert back["prompt"].startswith(delivery.SECOND_COPY)
    assert back["tries"] == (delivery.WAKE_RETRY_TRIES if person else 1)
    _five_minutes_on()
    due = task_store.list_chats_with_due_wakes(delivery._retry_before(), delivery.WAKE_RETRY_TRIES)
    assert (BOSS_CHAT in [c["id"] for c in due]) is not person


def test_a_pump_whose_records_were_put_back_sends_nothing(temp_db):
    """The stop put back what a pump carried before its prompt went out: its
    layer's mark refuses the send that comes after, so the records are never
    both sent and stored; a session that refused the frame leaves it unsent."""
    from core import execution_layer
    task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
    task_store.append_pending_delegate_wake(BOSS_CHAT, "report: the answer", person="user-admin",
                                            role="manager")

    async def scenario() -> None:
        producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        pump = stream_pump.ChatStreamPump(chat_id=BOSS_CHAT, session_id=BOSS_SID, producer=producer,
                                          event_queue=asyncio.Queue(), perm_queue=None)
        try:
            pump.carried = task_store.claim_pending_wake_records(BOSS_CHAT)
            with execution_layer.watching_prompt(pump):
                assert execution_layer.prompt_handed() and pump.sent
                execution_layer.prompt_refused()          # no session took the frame
                assert not pump.sent
            await pump.give_back_unsent()
            assert len(_stored()) == 1
            with execution_layer.watching_prompt(pump):
                assert not execution_layer.prompt_handed()
            assert not pump.sent
        finally:
            producer.cancel()
    asyncio.run(scenario())


def test_the_stop_puts_back_the_results_of_a_page_turn_not_yet_sent_on_a_chat_the_boot_replays(
        temp_db, monkeypatch):
    """The stop leaves a Claude Code or a Codex chat's pump for the boot's
    replay: a pump whose prompt never reached the computer puts back what it
    carries before the process ends, and one whose prompt went out keeps it
    (the computer runs that turn and the replay brings it)."""
    import logging

    import startup_shutdown
    from services.scheduler import run_recovery
    monkeypatch.setattr(run_recovery, "is_recovery_eligible", lambda chat_id: True)
    task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
    task_store.create_chat("c-sent", "user-admin", CALLER)
    for chat in (BOSS_CHAT, "c-sent"):
        task_store.append_pending_delegate_wake(chat, f"report for {chat}", person="user-admin",
                                                role="manager")

    async def scenario() -> None:
        producers = []
        try:
            for chat, sent in ((BOSS_CHAT, False), ("c-sent", True)):
                producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
                producers.append(producer)
                pump = stream_pump.ChatStreamPump(chat_id=chat, session_id=f"s-{chat}", producer=producer,
                                                  event_queue=asyncio.Queue(), perm_queue=None)
                pump.carried = task_store.claim_pending_wake_records(chat)
                if sent:
                    assert pump.handed()
                stream_pump._active_pumps[chat] = pump
            await startup_shutdown._flush_active_pumps(logging.getLogger("test"))
        finally:
            for chat in (BOSS_CHAT, "c-sent"):
                stream_pump._active_pumps.pop(chat, None)
            for producer in producers:
                producer.cancel()
    asyncio.run(scenario())
    assert [r["prompt"] for r in _stored()] == [f"report for {BOSS_CHAT}"]
    assert task_store.wake_records((task_store.get_chat("c-sent") or {}).get("pending_delegate_wake") or "") == []
