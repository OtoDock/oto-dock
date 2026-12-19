"""Whose turn runs on a shared chat, and who may act on it while it runs.

A shared chat is a judged one (``visibility.judged``): any chat of a
Shared-only agent and an agent's shared chat, not a task run's, a delegated
lane's or a call's. While a turn runs there, from its start to its end, its
person alone sends, speaks, answers its cards and drives the chat. Everyone
else reads one sentence that names that person. A manager of the agent, an
admin among them, may stop the turn. A turn of no person (the agent's own
work) takes a message only from the person who set the work up, which waits
for the turn's end, and that person may stop it too. A meeting's person is
its convener.

What runs is read on the loop with no await (``live``), whom it acts for and
the names on the DB executor (``holder_of``), and ``holder`` reads what runs
once more before it answers, so a caller acts on what runs now. Whether a
person's input may enter a live session is another question, answered by
``spender.session_serves``.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace

from auth import roles

#: How many times ``holder`` reads what runs before it takes the last read.
_READS = 3


@dataclass(frozen=True)
class Live:
    """What holds a turn on a chat, read on the loop: the session it runs on
    ("" for one still starting), the person it was started for when that is
    known without a read (``None``: ask the session), whether it is a
    meeting, the object that holds it (``token``), which a second read
    compares (a pump or a terminal by identity, a starting fact by value),
    and ``by``, the person who set up a turn of no person when the delivery
    that brings it up says so."""
    session_id: str
    person: str | None
    meeting: bool
    token: object
    by: str = ""


@dataclass(frozen=True)
class Holder:
    """Whose turn runs: ``sub`` the person it acts for ("" no person),
    ``name`` how a sentence names them, ``by`` the person who set up a turn of
    no person (they may stop it, and their message waits for its end), and
    ``by_name`` how a sentence names them."""
    sub: str
    name: str
    by: str = ""
    meeting: bool = False
    by_name: str = ""


def live(chat: dict, *, leave_out: Collection[tuple] = ()) -> Live | None:
    """What holds a turn on ``chat`` now, None when nothing does: a turn open
    on it (``chat_rebuild.open_turn``), or a turn being brought up for
    someone (a delivery riding or starting a session, a first turn the chat
    holds for, a key's turn, a continuation after a limit waiting to go on,
    a starter holding the chat's claim for its turn, a warm-up that carries
    a person's message). A warm-up with no message is no turn. The one
    answer to "a turn runs here": the doors of a person's acts read it
    beside their own facts. The queue's delivery, a viewer's drain and a
    meeting's start take the chat's claim alone and give way only to a pump
    or another claim: none of them lets one person act as another.
    ``chat`` is the chat's row: a card that waits is read from its session,
    so a dict with no ``session_id`` key is refused. ``leave_out``: the
    starting facts of the one who asks (``(kind, person)``: a key's own
    hold, a limit's waiter and the first turn it holds, a follow-up passing
    over a limit's waiter), passed over while every other fact is still
    read. On the loop, no await."""
    from core.events import input_queue
    from core.session import chat_rebuild, key_rows, session_delivery, warmup_registry
    from services.engines import pool_limits
    if "session_id" not in chat:
        raise ValueError("turn_holder.live reads the chat's row: a card that waits is read from its session")
    cid = chat.get("id") or ""
    mark = session_delivery.delivering_for(cid)
    held = chat_rebuild.open_turn(chat)
    if held is not None:
        if held.kind == chat_rebuild.OPEN_PUMP:
            return live_of_pump(held.holder)
        if held.kind == chat_rebuild.OPEN_TERMINAL:
            isess = held.holder
            person = "" if getattr(isess, "runs_for_nobody", False) else (
                getattr(isess, "sole_driver", "") or "")
            return Live(getattr(isess, "session_id", "") or "", person, False, isess)
        if held.kind == chat_rebuild.OPEN_ONESHOT:
            person, by = mark or ("", "")
            return Live("", person, False, held.holder, by)
        return Live(str(held.holder), None, False, held.holder)
    if mark is not None:
        return Live("", mark[0], False, ("delivering", *mark), mark[1])
    for kind, person in (("first", input_queue.first_turn_person(cid)),
                         ("key", key_rows.held_person(cid)),
                         ("limit", pool_limits.limit_waiter_person(cid))):
        if person is not None and (kind, person) not in leave_out:
            return Live("", person, False, (kind, person))
    claimed = input_queue.claimed_for(cid)
    if claimed is not None:
        return Live("", claimed[0], False, ("claim", *claimed), claimed[1])
    warming = warmup_registry.get(cid)
    if warming is not None and warming.prompt_for:
        return Live("", warming.prompt_for, False, ("warm-up", warming.prompt_for))
    return None


def typist(chat_id: str, session_id: str) -> str:
    """Who typed the turn ``session_id`` runs on ``chat_id`` now: its pump's
    ``typed_by``, a terminal's line its person sent since the platform last
    typed into it, "" for a turn nobody typed or no turn at all. A lane the
    turn delegates is attended only by them, and a picture as a person is
    drawn only in a turn its person typed or nobody did. On the loop, no
    await."""
    from core.events.stream_pump import _active_pumps
    from core.session import interactive_session
    if not chat_id or not session_id:
        return ""
    pump = _active_pumps.get(chat_id)
    if pump is not None and not pump.is_done:
        return pump.typed_by if pump.session_id == session_id else ""
    terminal = interactive_session.get(session_id)
    if terminal is not None and terminal.alive and (terminal.chat_id or "") == chat_id:
        return terminal.typed_by or ""
    return ""


#: The facts that hold a chat, each by name. A turn is one of them, and which
#: of the others count differs from door to door on purpose (a key joins
#: nobody's queue, a move's own resume must not give way to itself, a lane's
#: idle terminal is quiet), so each door names the ones that hold it.
TURN = "turn"                        # a turn runs or starts (``live``)
PUMP_RUNS = "pump runs"              # a pump streams on it
PUMP = "pump"                        # one is registered, done or not: its end hands the queue on
ONESHOT = "one-shot"                 # a delivery that started a session of its own
CLAIM = "claim"                      # a starter holds it, for a turn or not
WARMING = "warm-up"                  # its session is being started, or a hold registered it so
GETTING_READY = "getting ready"      # a warm-up, or a first turn that has not started
WAITING = "waiting message"          # in its queue
TERMINAL = "terminal"                # a live one, idle too
KEY = "key"                          # a key's turn, and the one who asks is not it
DELETING = "deletion"

#: What holds an engine switch, read where it is asked and where it is written:
#: a starter that read the old engine would run its turn there, on a row that
#: names the new one. A waiting card is no such fact: the close that frees the
#: dead session ends its wait.
HOLDS_A_SWITCH = (WARMING, ONESHOT, PUMP_RUNS, GETTING_READY, CLAIM, KEY, DELETING)



def call_person(chat_id: str, session_id: str) -> str:
    """The person a paid call ``session_id`` makes on ``chat_id`` now is made
    for, read where no pump is at hand (a tool's job at its open): the rule
    the pump's own charge asks (``pump_rows.fee_person_of``) on the
    session's running pump, else who typed its terminal's turn (``typist``).
    Reads memory only, from any thread."""
    from core.events import pump_rows
    from core.events.stream_pump import _active_pumps
    pump = _active_pumps.get(chat_id)
    if pump is not None and not pump.is_done and pump.session_id == session_id:
        return pump_rows.fee_person_of(pump)
    return typist(chat_id, session_id)

def taken(chat: dict, by: Collection[str], *, session_id: str = "", leave_out: Collection[tuple] = ()) -> str:
    """The first of the facts ``by`` that holds ``chat`` now, "" when none
    does. ``chat`` is its row where ``TURN`` is asked, else its id alone will
    do. ``session_id``: a live terminal under that id counts too, whichever
    chat it is of, for a door that would write beside it. ``leave_out``: as
    ``live`` takes it. No await, and no read of the store: a door on the
    executor asks the same."""
    from core.events import input_queue
    from core.events.stream_pump import _active_pumps
    from core.session import (
        interactive_session,
        key_rows,
        session_delivery,
        warmup_registry,
    )
    cid = chat.get("id") or ""
    pump = _active_pumps.get(cid)
    holds = {
        TURN: lambda: live(chat, leave_out=leave_out) is not None,
        PUMP_RUNS: lambda: pump is not None and not pump.is_done,
        PUMP: lambda: pump is not None,
        ONESHOT: lambda: session_delivery.oneshot_inflight(cid) is not None,
        CLAIM: lambda: input_queue.is_claimed(cid),
        WARMING: lambda: warmup_registry.get(cid) is not None,
        GETTING_READY: lambda: input_queue.getting_ready(cid),
        WAITING: lambda: bool(input_queue.peek(cid)),
        TERMINAL: lambda: interactive_session.find_live_for_chat(cid, or_session=session_id) is not None,
        KEY: lambda: key_rows.taken_by_another(cid),
        DELETING: lambda: input_queue.deleting(cid),
    }
    return next((fact for fact in by if holds[fact]()), "")


def live_of_pump(pump) -> Live:
    """``live`` for a pump in hand: its session, a meeting's convener, and the
    person who set up the work a delivery brings up on it, so the line its
    start announces and every door read the same turn."""
    from core.session import session_delivery, session_kind
    meeting = getattr(pump, "source_type", "") == session_kind.MEETING.source_type
    found = Live(getattr(pump, "session_id", "") or "",
                 (getattr(pump, "convener", None) or "") if meeting else None, meeting, pump)
    mark = session_delivery.delivering_for(getattr(pump, "chat_id", "") or "")
    return found if mark is None or meeting else replace(found, by=mark[1])


def line_on(chat: dict, now: Live) -> dict | None:
    """``line`` of the turn ``now`` on ``chat``, None off a shared chat.
    Synchronous: the DB executor or the chat's writer lane."""
    from core.session import visibility
    if not chat or not visibility.judged(chat):
        return None
    return line(holder_of(chat, now))


def announce(chat: dict, turn_for: dict | None, pump) -> None:
    """Tell every page of a shared chat whose turn ``pump`` runs there, never
    after the turn's own end. On the loop."""
    if not turn_for or pump.is_done:
        return
    from services.notifications import notification_manager
    from ws import chat_phase
    notification_manager.broadcast_chat_status(
        chat.get("user_sub") or "", chat.get("id") or "", chat_phase.STREAMING,
        agent=chat.get("agent") or "", turn_for=turn_for)


def announce_over(chat: dict | None) -> None:
    """Tell every page of a chat that the turn it named is over while the
    chat keeps its streaming state (a turn that left background work
    running sends no ``ready``). On the loop, no read."""
    if not chat:
        return
    from services.notifications import notification_manager
    from ws import chat_phase
    notification_manager.broadcast_chat_status(
        chat.get("user_sub") or "", chat.get("id") or "", chat_phase.STREAMING,
        agent=chat.get("agent") or "", turn_over=True)


def holder_of(chat: dict, now: Live) -> Holder:
    """Whom the turn ``now`` acts for, and the names a sentence reads. An
    identity that cannot be read is no person's. Synchronous: the DB
    executor."""
    from core.config import spender
    from core.session import session_state
    if now.person is not None:
        sub = now.person
    else:
        sub = spender.session_person(now.session_id) or ""
    by = ""
    if not sub:
        by = now.by or (session_state.built_for(now.session_id) if now.session_id else "")
    agent = chat.get("agent") or ""
    return Holder(sub, _name(sub, agent), by, now.meeting, _name(by, agent) if by else "")


def _name(sub: str, agent: str) -> str:
    """A person's display name, else their username; the agent's display name
    for no person. Synchronous: the DB executor."""
    from storage import database as task_store
    from storage.agents import agent_store
    if sub:
        user = task_store.get_user(sub) or {}
        return user.get("display_name") or user.get("name") or user.get("username") or "Someone"
    row = agent_store.get_agent(agent) or {}
    return row.get("display_name") or agent or "The agent"


async def holder(chat: dict) -> Holder | None:
    """Whose turn runs on ``chat`` now, None off a judged chat or when nothing
    runs. What runs is read again after the names are: a caller acts right
    after this returns, with no await between."""
    from core.session import visibility
    from storage.pg import run_db
    if not chat.get("id") or not await run_db(visibility.judged, chat):
        return None
    now = live(chat)
    for _ in range(_READS):
        if now is None:
            return None
        found = await run_db(holder_of, chat, now)
        again = live(chat)
        if again == now:
            return found
        now = again
    if now is None:
        return None
    # What runs kept changing under the reads: no person's turn, so nobody
    # but a manager acts on it until it settles.
    return Holder("", await run_db(_name, "", chat.get("agent") or ""), meeting=now.meeting)


def background_work(chat: dict) -> Live | None:
    """The background work an idle session of ``chat`` still runs, None when
    it runs none, or past the ceiling such work has (``background_leash``). A
    terminal's is a turn already (``chat_rebuild.open_turn``). ``token`` names
    the jobs, so the same work is told from later one. On the loop, no await."""
    from core.session import background_leash, session_manager
    from services.tool_jobs import jobs as tool_jobs
    sid = chat.get("session_id") or ""
    jobs = tool_jobs.work_of(chat)
    if not sid or not (jobs or background_leash.background_pending_count(sid)):
        return None
    held = session_manager.live_session(sid)
    if held is None:
        return None
    idle = held.layer.session_idle_seconds(sid) or 0.0
    if not jobs and not background_leash.spare_reason(sid, idle):
        return None
    return Live(sid, None, False, ("work", sid, background_leash.running_jobs(sid) | jobs))


def work_named(chat: dict) -> str | None:
    """The background work the chat's agent still runs, by the text its
    badges show ("" when no name is known), None for none: the work a
    terminal's last Stop reported while no turn of it runs, or an idle
    headless session's (``background_work``). A move's own two looks read it;
    ``chat_rebuild.open_turn``'s other readers never do. No await."""
    from core.session import background_leash, interactive_registry, interactive_session
    terminal = interactive_session.find_live_for_chat(chat.get("id") or "")
    if terminal is not None:
        busy = terminal.turn_open or terminal.question_parked or terminal.submit_settling
        return "" if not busy and interactive_registry.background_reported(terminal) else None
    live = background_work(chat)
    return background_leash.jobs_named(live.session_id) if live is not None else None


def work_in_the_way(chat: dict, now: Live, sub: str, role: str) -> tuple[Holder | None, str]:
    """Whose background work ``now`` is, for ``sub`` at ``role`` on the chat's
    agent, about to end it with its session, and why they may not ("" when
    they may stop it). None for work that is their own, or a session that
    acts for them. Synchronous: the DB executor."""
    from core.config import spender
    found = holder_of(chat, now)
    if sub and found.sub == sub:
        return None, ""
    if spender.session_serves(now.session_id, chat, sub, spender.serving_facts(now.session_id, sub)):
        return None, ""
    return found, work_refusal(found, sub, role)


def work_refusal(h: Holder, sub: str, role: str, *, spoken: bool = False, resume: bool = False) -> str:
    """Why ``sub``'s message, which would end the background work of ``h`` and
    its session, may not go out now: those who may stop the work may send, and
    everyone else waits for its end, as for a turn. ``resume``: a local
    ``otodock`` resume's words."""
    if not stop_refusal(h, sub, role):
        return ""
    if resume:
        return f"{_wait(h)}, then resume."
    return f"{_wait(h)}, then say it again." if spoken else f"{_wait(h)}."


def work_warning(h: Holder, *, spoken: bool = False, pick: bool = False, press: bool = False,
                 resume: bool = False) -> str:
    """What a person who may stop that work is told before their message, a
    pick, a press, a spoken turn or a local resume ends it, in the words of
    what they did."""
    again = ("Say it again" if spoken else "Pick it again" if pick else "Press it again" if press
             else "Run the command again" if resume else "Send your message again")
    return f"{_lead(h)} {again} to stop that work and go on."


def _lead(h: Holder) -> str:
    if h.meeting:
        return f"{h.name} is running a meeting in this chat."
    return f"{h.name} is working in this chat."


def _done(h: Holder) -> str:
    """When it is over, as a person reads it (the word "turn" is ours, not
    theirs)."""
    return "the meeting has ended" if h.meeting else "the agent has finished"


def _wait(h: Holder) -> str:
    return f"{_lead(h)} Please wait until {_done(h)}"


def _theirs(h: Holder, sub: str) -> bool:
    return bool(sub) and h.sub == sub


def _set_up_by(h: Holder, sub: str) -> bool:
    return not h.sub and bool(sub) and h.by == sub


def send_refusal(h: Holder | None, sub: str) -> str:
    """Why ``sub`` may not send into the chat now, "" when they may: no turn
    runs, it is theirs, or it is a turn of no person they set up (their
    message then waits for its end)."""
    if h is None or _theirs(h, sub) or _set_up_by(h, sub):
        return ""
    return f"{_wait(h)}."


def speak_refusal(h: Holder | None, sub: str) -> str:
    """``send_refusal``'s spoken words."""
    if h is None or not send_refusal(h, sub):
        return ""
    return f"{_wait(h)}, then say it again."


def key_refusal(h: Holder | None, sub: str) -> str:
    """``send_refusal``'s words for a personal key's turn."""
    if h is None or not send_refusal(h, sub):
        return ""
    return f"{_wait(h)}, then send it again."


def card_refusal(h: Holder | None, sub: str, role: str = "") -> str:
    """Why ``sub``, at ``role`` on the chat's agent, may not answer a card of
    the running turn: its person answers, on a turn of no person the person
    who set it up, and on the agent's own work a manager of the agent."""
    if h is None or _theirs(h, sub) or _set_up_by(h, sub):
        return ""
    if h.sub:
        return f"{_lead(h)} Only {h.name} can answer this."
    if h.by:
        return f"{_lead(h)} Only {h.by_name} can answer this."
    if roles.can_manage(role):
        return ""
    return f"{_lead(h)} Only a manager of this agent can answer this."


def drive_refusal(h: Holder | None, sub: str) -> str:
    """Why ``sub`` may not change how the chat runs now (a pick, a press, a
    switch, a take-over): only the turn's person does while it runs."""
    if h is None or _theirs(h, sub):
        return ""
    return f"{_wait(h)}, then try again."


def stop_refusal(h: Holder | None, sub: str, role: str) -> str:
    """Why ``sub``, at ``role`` on the chat's agent, may not stop the running
    turn: its person, the person who set up a turn of no person, and a
    manager of the agent (an admin is one) may."""
    if h is None or _theirs(h, sub) or _set_up_by(h, sub) or roles.can_manage(role):
        return ""
    if h.sub:
        what = "the meeting" if h.meeting else "the agent"
        return f"{_lead(h)} Only {h.name} or a manager of this agent can stop {what}."
    if h.by:
        return f"{_lead(h)} Only {h.by_name} or a manager of this agent can stop it."
    return f"{_lead(h)} Only a manager of this agent can stop it."


def delete_refusal(h: Holder | None, sub: str, role: str) -> str:
    """Why ``sub`` may not delete the chat while its turn runs: those who may
    stop the turn may delete the chat."""
    if h is None or not stop_refusal(h, sub, role):
        return ""
    return f"{_lead(h)} You can delete the chat when {_done(h)}."


def line(h: Holder | None) -> dict | None:
    """What the dashboard shows while the turn runs (``turn_for``): the
    person's sub, their name, the person who set up a turn of no person,
    whether it is a meeting, and ``line``, the sentence everyone else reads
    (the page keeps no copy of the words)."""
    if h is None:
        return None
    return {"sub": h.sub, "name": h.name, "by": h.by, "meeting": h.meeting, "line": f"{_wait(h)}."}
