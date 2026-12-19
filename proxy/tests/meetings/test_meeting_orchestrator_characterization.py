"""Characterization of the meeting orchestrator (``services/meetings/meeting_orchestrator.py``):
who is addressed in which order, which participants share a parallel batch and in which order
they are shown, and the lines a meeting writes beside its turns (system notes, departures, the
host chat's note, the turn rows), never the wording of a participant's prompt. A module split
moves the turn runners, the notes and the pre-pump failure into other modules and these answers
stay the same, so each test records them against a golden file. Every participant runs on one
scripted engine registered in the meeting sessions' layer map, on real meeting, chat and agent
rows. A later change of an answer records the golden again, with its reason in the commit.
"""

import asyncio
import collections
import json
import re
from types import SimpleNamespace

import pytest

from core.events import chat_writer, input_queue
from core.events.common_events import (
    METADATA,
    PRODUCER_DONE,
    QUEUE_TURN,
    SYSTEM,
    TEXT,
    TOOL_INPUT,
    TOOL_RESULT,
    TOOL_USE,
    CommonEvent,
    TurnInput,
)
from core.events.stream_pump import _active_pumps
from services.meetings import meeting_orchestrator as MO, meeting_sessions
from storage import database as task_store
from storage.agents import agent_store
from storage.chat import meeting_status
from storage.chat.db_chats import wake_records
from storage.identity import db_users
from tests.fixtures.characterization.golden_master import check_golden
from tests.fixtures.wake_defaults import bare
from ws import wire_events as wire

_ENDED_AT = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")
AGENTS = (("head", "Head", "#aa3300"), ("alpha", "Alpha", "#0055aa"),
          ("beta", "Beta", "#22aa44"), ("gamma", "Gamma", "#7744aa"), ("delta", "Delta", "#555555"))


# ---------------------------------------------------------------------------
# The scripted engine and the event queue that records what the meeting sends.
# ---------------------------------------------------------------------------

class _After:
    """A step of a turn: wait until ``agent``'s next turn has been shown (its
    turn end or its failure line on the meeting's queue), which orders the
    display of a parallel batch."""

    def __init__(self, agent: str):
        self.agent = agent


class _Engine:
    """Every participant's session: each send takes the agent's next
    scripted turn (events, gates, a side effect, an error) and is logged."""

    def __init__(self, sessions: dict[str, str], script: dict[str, list], log: list):
        self.agent_of = {sid: agent for agent, sid in sessions.items()}
        self.script = {agent: list(turns) for agent, turns in script.items()}
        self.log = log
        self.shown: collections.Counter = collections.Counter()
        self.unscripted: list[str] = []
        self._moved: asyncio.Event | None = None
        self._locks: dict[str, asyncio.Lock] = {}

    def session_lock(self, sid):
        return self._locks.setdefault(sid, asyncio.Lock())

    async def is_session_process_dead(self, sid):
        return False

    async def is_session_alive(self, sid):
        return True

    async def close_session(self, sid):
        self.log.append(["close", self.agent_of.get(sid, sid)])

    def showed(self, agent: str) -> None:
        self.shown[agent] += 1
        if self._moved is not None:
            self._moved.set()
            self._moved = None

    async def _until_shown(self, agent: str, since: int) -> None:
        while self.shown[agent] <= since:
            if self._moved is None:
                self._moved = asyncio.Event()
            await self._moved.wait()

    async def send_message(self, sid, prompt):
        agent = self.agent_of[sid]
        self.log.append(["send", agent])
        turns = self.script.get(agent)
        if not turns:
            self.unscripted.append(agent)
            raise RuntimeError("unscripted turn")
        since = dict(self.shown)
        for step in turns.pop(0):
            if isinstance(step, BaseException):
                raise step
            if isinstance(step, _After):
                await self._until_shown(step.agent, since.get(step.agent, 0))
            elif callable(step):
                step()
            else:
                yield step


def _entry(event: CommonEvent) -> list:
    data = dict(event.data)
    if event.type == SYSTEM:
        return ["system", data.pop("subtype", ""), data]
    if event.type == QUEUE_TURN:
        return ["queue_turn", [[qi.queue_id, qi.author_sub, qi.item.cli_text] for qi in data["inputs"]]]
    if event.type == PRODUCER_DONE:
        return ["producer_done"]
    if event.type == METADATA:
        return ["cost", data]
    agent = data.pop("_meeting_agent", "")
    if event.type == TEXT:
        return ["text", agent, data.get("content")]
    if event.type == TOOL_INPUT:
        return ["tool_input", agent, data.get("name"), data.get("tool_input")]
    return [event.type, agent, data.get("name", data)]


class _Timeline(asyncio.Queue):
    """The meeting's event queue: every event is logged as it is put, and a
    turn's end or failure line releases the turns gated on it."""

    def __init__(self, log: list, engine: _Engine):
        super().__init__()
        self.log, self.engine = log, engine

    async def put(self, item):
        self.log.append(_entry(item))
        if item.type == SYSTEM and item.data.get("subtype") in (
                wire.SUBTYPE_MEETING_TURN_END, wire.SUBTYPE_MEETING_AGENT_FAILED):
            self.engine.showed(item.data.get("agent"))
        await super().put(item)


def _text(content):
    return CommonEvent(type=TEXT, data={"content": content})


def _tool(name, **tool_input):
    """A tool's three events as an engine streams them."""
    return [CommonEvent(type=TOOL_USE, data={"name": name, "tool_id": "toolu_1"}),
            CommonEvent(type=TOOL_INPUT, data={"name": name, "tool_input": tool_input}),
            CommonEvent(type=TOOL_RESULT, data={"name": name, "tool_id": "toolu_1"})]


def _turn(text="", *, to=None, calls=(), first=(), after_call="", cost=0.0, tools=()):
    """One scripted turn: its gates and side effects (``first``), the data
    tools it ran, its text, its ``direct_to`` and meeting calls, the text it
    wrote after them and its running cost."""
    steps = list(first)
    for name in tools:
        steps += _tool(name)
    if text:
        steps.append(_text(text))
    if to is not None:
        steps += _tool("mcp__meetings-mcp__direct_to", agents=list(to))
    for call in calls:
        steps += _tool(f"mcp__meetings-mcp__{call}")
    if after_call:
        steps.append(_text(after_call))
    if cost:
        steps.append(CommonEvent(type=METADATA, data={"cost_usd": cost}))
    return steps


# ---------------------------------------------------------------------------
# A meeting on real rows.
# ---------------------------------------------------------------------------

@pytest.fixture
def office(temp_db):
    """The participants' agents; the seeded viewer holds the viewer role on
    each (a meeting it convenes as the agent is refused)."""
    for slug, name, color in AGENTS:
        agent_store.create_agent(slug, name, color=color)
        db_users.add_user_agent("user-viewer", slug, "viewer", "user-admin")
    yield
    # The chats' queues the rounds read (and a start's claim on no chat).
    for chat_id in [c for c in input_queue._registry if c == "" or c.startswith("chat-mtg-")]:
        input_queue._registry.pop(chat_id, None)


class _Meeting:
    """A meeting row on a host chat, its participants' sessions on the
    scripted engine, and what it left behind."""

    def __init__(self, monkeypatch, mid: str, participants: list[str], script: dict, *,
                 moderator: str = "head", max_turns: int = 30, notes: tuple[str, ...] = ()):
        self.mid, self.chat = mid, f"chat-{mid}"
        task_store.create_chat(self.chat, "user-admin", moderator)
        task_store.create_meeting(mid, "Plan the launch", json.dumps(participants), moderator,
                                  "directed", max_turns, self.chat, None, None, "user", "user-admin")
        task_store.update_meeting(mid, status=meeting_status.ACTIVE)
        self.log: list = []
        self.sessions = {a: f"s-mtg-{a}" for a in participants}
        self.engine = _Engine(self.sessions, script, self.log)
        for sid in self.sessions.values():
            monkeypatch.setitem(meeting_sessions._meeting_session_layers, sid, self.engine)
        self.pump = SimpleNamespace(chat_id=self.chat, system_queue=list(notes))

    def queue(self) -> _Timeline:
        return _Timeline(self.log, self.engine)

    async def produce(self) -> None:
        await MO.meeting_produce(self.mid, self.sessions, self.queue(), self.pump)

    async def rounds(self) -> list:
        """The producer's round loop on its own run, read after each round:
        what was sent, the transcript lines it added, who waits with what."""
        meeting = await asyncio.to_thread(task_store.get_meeting, self.mid)
        run = MO._MeetingRun(self.mid, self.sessions, self.queue(), self.pump, meeting)
        run.pending[run.moderator].append({"type": "start"})
        out = []
        while run.meeting_active and run.total_turns < run.max_turns:
            mark, seen = len(self.log), len(run.transcript)
            over = await run.next_round()
            out.append({
                "sent": self.log[mark:],
                "transcript": [[e["agent"], e["role"], e["content"]] for e in run.transcript[seen:]],
                "waiting": {a: [_waiting(m) for m in msgs] for a, msgs in run.pending.items() if msgs},
                "restating": dict(run.pending_restates),
                "active": list(run.active_participants),
                **({"over": True} if over else {}),
            })
            if over:
                break
        return out

    def left(self) -> dict:
        """The rows the meeting wrote: its turns, its row, the host chat's
        note; and every scripted turn taken."""
        assert not self.engine.unscripted, f"unscripted turns: {self.engine.unscripted}"
        assert not any(self.engine.script.values()), f"turns never taken: {self.engine.script}"
        row = task_store.get_meeting(self.mid)
        chat = task_store.get_chat(self.chat) or {}
        return {
            "turn rows": [[t["round_number"], t["agent"], t["role"], t["content"], json.loads(t["tool_summary"]),
                           t["session_id"], t["cost_usd"]] for t in task_store.get_meeting_turns(self.mid)],
            "meeting row": {"status": row["status"], "active": json.loads(row["active_participants"]),
                            "summary": row.get("summary")},
            "host chat note": [{**r, "prompt": _ENDED_AT.sub("<time>", r["prompt"])}
                               for r in bare(wake_records(chat.get("pending_delegate_wake") or ""))],
        }


def _waiting(message: dict):
    if "type" in message:
        return {k: message[k] for k in ("type", "from") if message.get(k)}
    return [message["role"], message["agent"]]


# ---------------------------------------------------------------------------
# Routing through the producer.
# ---------------------------------------------------------------------------

def test_direct_to_routes_one_turn_at_a_time(office, monkeypatch):
    """Only the agents a turn names speak next (the speaker itself and a
    name outside the meeting are dropped); a participant's end_meeting
    does not end it; the moderator's does, and its words after the call
    are its summary. The cost each turn adds is the running total's step."""
    m = _Meeting(monkeypatch, "mtg-direct", ["head", "alpha", "beta", "gamma"], {
        "head": [_turn("Alpha, where is the launch plan?", to=["alpha"], cost=0.25),
                 _turn("Wrapping up.", calls=("end_meeting",), after_call="We launch Monday.", cost=0.75)],
        "alpha": [_turn("The plan is ready; Gamma owns the date.", to=["gamma", "alpha", "zeta"], cost=0.5)],
        "gamma": [_turn("Monday works.", to=["head"], calls=("end_meeting",))],
    })
    asyncio.run(m.produce())
    check_golden("meeting-orchestrator/direct-to", {"timeline": m.log, **m.left()})


def test_a_turn_with_no_direct_to_reaches_everyone_else(office, monkeypatch):
    """A turn that names nobody queues every other participant; they run
    as one parallel batch, shown in the order they produced events (here
    the reverse of the roster), and none of them queues the others of its
    batch."""
    m = _Meeting(monkeypatch, "mtg-batch", ["head", "alpha", "beta", "gamma"], {
        "head": [_turn("Everyone: one risk each, please."),
                 _turn("Thanks all.", calls=("end_meeting",))],
        "alpha": [_turn("Risk: the venue.", first=[_After("beta")])],
        "beta": [_turn("Risk: the budget.", first=[_After("gamma")])],
        "gamma": [_turn("Risk: the weather.")],
    })
    asyncio.run(m.produce())
    check_golden("meeting-orchestrator/parallel-batch", {"timeline": m.log, **m.left()})


def test_a_proposal_to_conclude_pauses_and_the_moderator_resumes(office, monkeypatch):
    """A proposal stops the batch's routing (a turn shown after it in the
    batch is neither stored nor routed), parks what waited and asks the
    moderator alone; the moderator speaking without ending resumes the row
    and gives the parked work back."""
    def pause():
        task_store.update_meeting("mtg-propose", status=meeting_status.PAUSED)

    m = _Meeting(monkeypatch, "mtg-propose", ["head", "alpha", "beta", "gamma", "delta"], {
        "head": [_turn("Alpha, Beta, Delta: are we done?", to=["alpha", "beta", "delta"]),
                 _turn("Not yet. Alpha, the budget first.", to=["alpha"]),
                 _turn("Done.", calls=("end_meeting",))],
        "alpha": [_turn("I think we are done.", calls=("propose_conclude",), first=[_After("beta"), pause]),
                  _turn("The budget holds.", to=["head"])],
        "beta": [_turn("One open point: Gamma's venue check.", to=["gamma"])],
        "gamma": [_turn("The venue is booked.", to=["head"], first=[_After("alpha")])],
        "delta": [_turn("Agreed.", first=[_After("alpha")])],
    })
    asyncio.run(m.produce())
    check_golden("meeting-orchestrator/propose-conclude", {"timeline": m.log, **m.left()})


def test_failed_turns_take_their_agent_out(office, monkeypatch):
    """A failed participant leaves the meeting (its line, its session
    closed, the row's list); a turn naming it is not routed; with nobody
    left to speak after the moderator the meeting ends on the moderator's
    last turn. A failed moderator ends a meeting with no turns and no note."""
    m = _Meeting(monkeypatch, "mtg-fail", ["head", "alpha", "beta"], {
        "head": [_turn("Alpha and Beta, status?", to=["alpha", "beta"]),
                 _turn("Alpha, retry please.", to=["alpha"])],
        "alpha": [[RuntimeError("the engine stopped")]],
        "beta": [_turn("All green here.", to=["head", "alpha"], first=[_After("alpha")])],
    })
    asyncio.run(m.produce())
    first = {"timeline": m.log, **m.left()}
    m = _Meeting(monkeypatch, "mtg-fail-mod", ["head", "alpha"], {
        "head": [[RuntimeError("the moderator's engine stopped")]],
    })
    asyncio.run(m.produce())
    check_golden("meeting-orchestrator/failed-turns", {
        "a participant fails": first, "the moderator fails": {"timeline": m.log, **m.left()}})


def test_a_participant_leaves_and_one_is_taken_out(office, monkeypatch):
    """leave_meeting takes its caller out at once; an agent the row loses
    meanwhile (a leave through the route) leaves after the round, and the
    work queued for it is dropped."""
    def taken_out():
        task_store.remove_active_participant("mtg-leave", "gamma", meeting_status.LEAVABLE)

    m = _Meeting(monkeypatch, "mtg-leave", ["head", "alpha", "beta", "gamma"], {
        "head": [_turn("Alpha and Beta, anything left?", to=["alpha", "beta"]),
                 _turn("Closing.", calls=("end_meeting",))],
        "alpha": [_turn("Nothing more from me.", calls=("leave_meeting",))],
        "beta": [_turn("Gamma should check the venue.", to=["gamma", "alpha", "head"],
                       first=[_After("alpha"), taken_out])],
    })
    asyncio.run(m.produce())
    check_golden("meeting-orchestrator/departures", {"timeline": m.log, **m.left()})


def test_the_persons_message_and_a_system_note_go_to_the_moderator(office, monkeypatch):
    """A message typed into the host chat and a background note are read
    after the round and queue the moderator alone."""
    m = _Meeting(monkeypatch, "mtg-inbox", ["head", "alpha", "beta"], {
        "head": [_turn("Alpha, the agenda.", to=["alpha"]),
                 _turn("Budget is fine; we close.", calls=("end_meeting",), first=[_After("alpha")])],
        "alpha": [_turn("Agenda: venue, budget.", to=["head"])],
    }, notes=("The background export finished.",))

    async def drive():
        queue = await input_queue.loaded(m.chat)
        await queue.add("q-budget", "user-admin", TurnInput("What about the budget?",
                                                             cli_text="What about the budget?"))
        await m.produce()
        await chat_writer.drain(m.chat, timeout=5)
        return [qi.queue_id for qi in queue.items]

    try:
        still_queued = asyncio.run(drive())
    finally:
        input_queue._registry.pop(m.chat, None)
    check_golden("meeting-orchestrator/inbox", {
        "timeline": m.log, **m.left(), "still queued": still_queued, "notes left": m.pump.system_queue})


def test_the_turn_limit_and_a_stop(office, monkeypatch):
    """A meeting stops at its turn limit and leaves its note with the
    moderator's last turn; a stopped producer (cancelled mid-turn) says so
    and leaves none."""
    m = _Meeting(monkeypatch, "mtg-limit", ["head", "alpha"], {
        "head": [_turn("Alpha, go.", to=["alpha"])],
        "alpha": [_turn("Done on my side.", to=["head"])],
    }, max_turns=2)
    asyncio.run(m.produce())
    limit = {"timeline": m.log, **m.left()}
    thinking = asyncio.Event()
    m = _Meeting(monkeypatch, "mtg-stop", ["head", "alpha"], {
        "head": [_turn("Let me think.", first=[thinking.set, _After("nobody")])],
    })

    async def stop():
        task = asyncio.create_task(m.produce())
        await thinking.wait()
        task.cancel()
        await task

    asyncio.run(stop())
    check_golden("meeting-orchestrator/limit-and-stop", {
        "the turn limit": limit, "a stop": {"timeline": m.log, **m.left()}})


def test_a_producer_with_no_row_or_no_moderator_seat(office, monkeypatch):
    """No meeting row: only the producer's end. A moderator that is not a
    participant: the meeting ends with the error, and the producer's end
    still goes out."""
    m = _Meeting(monkeypatch, "mtg-seatless", ["alpha", "beta"], {}, moderator="head")
    asyncio.run(m.produce())
    seatless = {"timeline": m.log, **m.left()}
    log: list = []
    engine = _Engine({}, {}, log)
    asyncio.run(MO.meeting_produce("mtg-missing", {}, _Timeline(log, engine),
                                   SimpleNamespace(chat_id="chat-none", system_queue=[])))
    check_golden("meeting-orchestrator/no-row-no-seat", {"no row": log, "no moderator seat": seatless})


# ---------------------------------------------------------------------------
# The round loop's own lines, read round by round.
# ---------------------------------------------------------------------------

def test_rounds_write_notes_and_departure_lines(office, monkeypatch):
    """A background note joins the transcript and waits for the moderator;
    a leave and a failure each leave a departure line that queues nobody;
    with nobody waiting and the moderator last, the loop is over."""
    m = _Meeting(monkeypatch, "mtg-lines", ["head", "alpha", "beta", "gamma"], {
        "head": [_turn("Alpha, report.", to=["alpha"]),
                 _turn("Beta, your turn.", to=["beta"], first=[_After("alpha")])],
        "alpha": [_turn("Reported; I am leaving.", calls=("leave_meeting",))],
        "beta": [[RuntimeError("the engine stopped")]],
    }, notes=("The background export finished.",))
    got = asyncio.run(m.rounds())
    check_golden("meeting-orchestrator/rounds-notes-departures", {"rounds": got, **m.left()})


def test_rounds_restate_a_thin_turn_and_check_in(office, monkeypatch):
    """A turn that relayed no text is restated by its agent alone before
    anyone it named runs, the restatement inherits its routing; three
    turns without the moderator queue its check-in."""
    m = _Meeting(monkeypatch, "mtg-thin", ["head", "alpha", "beta"], {
        "head": [_turn("Alpha, the numbers.", to=["alpha"]),
                 _turn("Good.", calls=("end_meeting",), first=[_After("alpha")])],
        "alpha": [_turn(tools=["mcp__files__read"], to=["beta"]),
                  _turn("Numbers: 42 sold, 7 returned."),
                  _turn("Beta, confirm the returns.", to=["beta"])],
        "beta": [_turn("Returns confirmed.", to=["alpha"])],
    })
    got = asyncio.run(m.rounds())
    check_golden("meeting-orchestrator/rounds-restate-checkin", {"rounds": got, **m.left()})


# ---------------------------------------------------------------------------
# A meeting that fails before its pump.
# ---------------------------------------------------------------------------

def _no_chat_meeting(mid: str, *, scope: str = "user", created_by: str = "user-admin") -> None:
    task_store.create_meeting(mid, "Plan the launch", json.dumps(["head", "alpha"]), "head",
                              "directed", 30, "", None, None, scope, created_by)


def _afterwards(mid: str) -> dict:
    row = task_store.get_meeting(mid) or {}
    return {"status": row.get("status"), "summary": row.get("summary"),
            "a pump on the chat": "" in _active_pumps, "the chat claimed": input_queue.is_claimed("")}


def test_a_meeting_that_fails_before_its_pump(office):
    """A meeting asked from no chat fails on its row alone: no pump, and
    the chat's claim free (no failure wait is reached). The start of a
    meeting that is not pending, or not there, changes nothing."""
    out = {}
    _no_chat_meeting("mtg-gone-1")
    asyncio.run(MO.fail_meeting("mtg-gone-1", "The convener lost access to Alpha."))
    out["failed by the offboarding"] = _afterwards("mtg-gone-1")

    _no_chat_meeting("mtg-gone-2", scope="agent", created_by="user-viewer")
    asyncio.run(MO.start_meeting("mtg-gone-2"))
    out["started by a viewer of its agents"] = _afterwards("mtg-gone-2")

    _no_chat_meeting("mtg-gone-3")
    task_store.update_meeting("mtg-gone-3", status=meeting_status.ACTIVE)
    asyncio.run(MO.start_meeting("mtg-gone-3"))
    out["started when already active"] = _afterwards("mtg-gone-3")

    asyncio.run(MO.start_meeting("mtg-nowhere"))
    out["started with no row"] = _afterwards("mtg-nowhere")
    check_golden("meeting-orchestrator/failed-before-the-pump", out)
