"""``core/session/cut_turn.py`` read over every short chat: each sequence of
actions on one chat writes the rows its real writers write, with the truth
beside them (which requests ended, which were cut and not told since). Wherever
the next person's message would carry the cut turn's context, the rule's answer
is compared with the truth.

The sequences count alike, so the numbers compare rules and say nothing about
how often a chat looks so. The rows cannot decide every shape, so some answers
are wrong. Each count is exact: none may rise, also not for another's fall, and
a change that lowers one writes its number here. The first is the one that must
never be traded for: the agent may do an ended request again. Its reads are
held one by one too, by a digest of their actions: no read may join them, also
not for another that leaves. No randomness; about five seconds."""

import hashlib
import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace

import pytest

from core.events import turn_ending
from core.events.stream_pump import _serialize_turn_rows, turn_ended_block
from core.session import cut_turn
from tests.session import test_cut_turn as t
from ws import wire_events as wire
from ws.dashboard_server_events import result_event_from_notify

# -- the rows -----------------------------------------------------------------


def _saved(block: dict) -> dict:
    """A turn's block as the pump saves it."""
    [(role, content, kind, data)] = _serialize_turn_rows([block])
    return {"role": role, "content": content, "event_type": kind, "event_data": data}


def _person(text: str, meta: dict | None = None) -> dict:
    return {"role": "user", "content": text, "event_type": "", "event_data": json.dumps(meta) if meta else ""}


def _result(name: str) -> dict:
    return {"role": "event", "content": "", "event_type": wire.DELEGATE_RESULT,
            "event_data": json.dumps(result_event_from_notify({**t.RESULT, "task_name": name}))}


STEP, REPLY, END = _saved(t._tool("Bash", "a step")), _saved(t._text("a reply")), _saved(t.METADATA)
LOST = _saved(turn_ended_block(turn_ending.TurnEnding(turn_ending.LOST)))
ERROR = _saved(turn_ended_block(turn_ending.TurnEnding(turn_ending.ERROR)))
# What a meeting's speaker leaves (its reply, as the serialiser stamps it).
SPOKE = {**REPLY, "event_data": json.dumps({"agent_slug": "alpha", "badge": "meeting"})}


def _meeting(subtype: str, **extra) -> dict:
    return _saved({"type": wire.SYSTEM, "subtype": subtype, "meeting_id": "m", **extra})


STARTED, SPOKEN = _meeting(wire.SUBTYPE_MEETING_STARTED), _meeting(wire.SUBTYPE_MEETING_TURN_END)
CONCLUDED = _meeting(wire.SUBTYPE_MEETING_CONCLUDED)
CANCELLED = _meeting(wire.SUBTYPE_MEETING_CONCLUDED, cancelled=True)


# -- the chats ----------------------------------------------------------------

@dataclass(frozen=True)
class Chat:
    """A chat after some actions. ``asks``: the requests of the turn that
    runs; ``opener``: the result that opened it; ``queued``: the prompts behind
    it. ``cut``: the cut requests no context has told. ``last_end``: when its
    last turn ended, as a row's time the number of the action."""
    trace: tuple[str, ...] = ()
    rows: tuple[dict, ...] = ()
    runs: str = ""            # "" idle, "turn", "meeting"
    asks: frozenset[str] = frozenset()
    opener: str = ""
    queued: int = 0
    flagged: bool = False     # the next person's message carries the context
    ended: frozenset[str] = frozenset()
    cut: frozenset[str] = frozenset()
    last_end: str = ""


def _now(chat: Chat) -> str:
    return f"{len(chat.trace):02d}"


def _starts(chat: Chat, asks: frozenset[str] = frozenset(), opener: str = "", queued: int = 0) -> Chat:
    return replace(chat, runs="turn", asks=asks, opener=opener, queued=queued)


def _ends(chat: Chat) -> Chat:
    """The turn ended and the engine kept it; a queued prompt's turn follows."""
    done = replace(chat, runs="", ended=chat.ended | chat.asks | ({chat.opener} - {""}), asks=frozenset(), opener="",
                   queued=0)
    # One pump drives the queued prompts' turns too: it ends once.
    return _starts(done, queued=chat.queued - 1) if chat.queued else replace(done, last_end=_now(chat))


def _is_cut(chat: Chat) -> Chat:
    return replace(chat, runs="", cut=chat.cut | chat.asks, asks=frozenset(), opener="", queued=0, flagged=True,
                   last_end=_now(chat))


def _after(chat: Chat, action: str) -> Chat:
    name = f"{action}-{len(chat.trace)}"
    chat = replace(chat, trace=(*chat.trace, action))

    def wrote(*rows: dict) -> Chat:
        return replace(chat, rows=chat.rows + tuple({**row, "created_at": _now(chat)} for row in rows))
    match action:
        # On an idle chat.
        case "person":          # a person's send: it carries the context
            return _starts(replace(wrote(_person(name)), flagged=False, cut=frozenset()), frozenset({name}))
        case "key":             # an API key's message: it carries none
            return _starts(wrote(_person(name, {"api_key": {"request_id": name}})), frozenset({name}))
        case "result":          # a worker's result opens a turn
            return _starts(wrote(_result(name)), opener=name)
        case "kept":            # one that is kept with no turn
            return wrote(_result(name))
        case "rowless":         # a turn with no row of its own (a replayed wake's)
            return _starts(chat)
        # While a turn runs.
        case "step":
            return wrote(STEP)
        case "reply":
            return wrote(REPLY)
        case "steer":           # a person's message into the turn
            return replace(wrote(_person(name)), asks=chat.asks | {name})
        case "result-in":       # a result steered into it
            return wrote(_result(name))
        case "result-behind":   # a result queued behind it
            return replace(wrote(_result(name)), queued=chat.queued + 1)
        case "next":            # its end, and a queued person's message taken by the same pump
            ended = replace(wrote(END, _person(name, {"queue_id": "q"})), ended=chat.ended | chat.asks | (
                {chat.opener} - {""}))
            return _starts(ended, frozenset({name}), queued=chat.queued)
        case "end":
            return _ends(wrote(END))
        case "stop":            # a hard Stop: no row of its own
            return _is_cut(chat)
        case "lost":
            return _is_cut(wrote(LOST))
        case "error":           # the engine keeps its history, the queue closes
            return _ends(replace(wrote(ERROR), queued=0))
        case "meet":            # the turn ends and the meeting it asked for starts
            return replace(wrote(END, STARTED), runs="meeting", last_end=_now(chat))
        # While a meeting runs.
        case "speaker":         # a speaker with a cost
            return wrote(SPOKE, SPOKEN, END)
        case "free speaker":
            return wrote(SPOKE, SPOKEN)
        case "conclude":
            return _ends(wrote(CONCLUDED))
        case "cancel":          # a Stop whose last row the pump still saved
            return _is_cut(wrote(CANCELLED))
    raise AssertionError(action)


IDLE = ("person", "key", "result", "kept", "rowless")
TURN = ("step", "reply", "steer", "result-in", "result-behind", "next", "end", "stop", "lost", "error")
CHATS = {"": IDLE, "turn": TURN}
MEETINGS = {"": ("person", "result", "kept", "rowless"), "turn": ("reply", "end", "stop", "meet"),
            "meeting": ("speaker", "free speaker", "steer", "conclude", "stop", "cancel", "lost")}


def _told_in(actions: dict[str, tuple[str, ...]], length: int) -> Iterator[Chat]:
    """Every chat of at most ``length`` actions whose next person's message
    carries the context."""
    waiting = [Chat()]
    while waiting:
        chat = waiting.pop()
        if chat.flagged and not chat.runs:
            yield chat
        if len(chat.trace) < length:
            waiting += [_after(chat, action) for action in actions[chat.runs]]


def _wrong(chat: Chat, turn: cut_turn.CutTurn) -> set[str]:
    said = {text for text, _photos, _files in turn.said}
    named = {str(turn.opener.data.get("task_name"))} if turn.opener else set()
    return ({"an ended request told as cut"} if said & chat.ended else set()) | (
        {"an ended platform turn told as cut"} if named & chat.ended else set()) | (
        {"a cut request not told"} if chat.cut - said else set())


def _digest(traces: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(traces)).encode()).hexdigest()[:16]


@pytest.mark.parametrize(("actions", "length", "reads", "exact", "digest"), [
    (CHATS, 6, 51_392, {"an ended request told as cut": 1_118, "an ended platform turn told as cut": 50,
                        "a cut request not told": 6_314}, "be123d12cd59bb91"),
    (MEETINGS, 7, 14_142, {"an ended request told as cut": 17, "an ended platform turn told as cut": 0,
                           "a cut request not told": 3_641}, "0bfe20263a0b2f55"),
], ids=["turns", "meetings"])
def test_no_more_answers_are_wrong_than_the_rows_make_wrong(actions, length, reads, exact, digest):
    counts: Counter[str] = Counter()
    examples: dict[str, tuple[str, ...]] = {}
    told: list[str] = []
    for chat in _told_in(actions, length):
        counts["reads"] += 1
        for wrong in _wrong(chat, cut_turn.read(list(chat.rows), ended_at=chat.last_end)):
            counts[wrong] += 1
            examples[wrong] = min(examples.get(wrong, chat.trace), chat.trace, key=len)
            if wrong == "an ended request told as cut":
                told.append(",".join(chat.trace))
    assert counts["reads"] == reads
    for wrong, count in exact.items():
        assert counts[wrong] == count, f"{wrong}: {counts[wrong]}, for example {examples.get(wrong)}"
    assert _digest(told) == digest


@pytest.mark.parametrize(("actions", "length"), [(CHATS, 4), (MEETINGS, 6)], ids=["turns", "meetings"])
def test_a_read_that_joins_for_one_that_leaves_fails_the_check(monkeypatch, actions, length):
    """Two reads swapped at the verdict move no count: the digest fails. A
    count that is one off fails by its own name."""
    harm, counts = "an ended request told as cut", Counter({"reads": 0})
    told, swap = [], {}
    for chat in _told_in(actions, length):
        counts["reads"] += 1
        wrong = _wrong(chat, cut_turn.read(list(chat.rows), ended_at=chat.last_end))
        counts.update(wrong)
        if harm in wrong:
            told.append(",".join(chat.trace))
        if wrong == {harm}:
            swap.setdefault("leaves", chat.trace)
        elif not wrong and chat.ended:
            swap.setdefault("joins", chat.trace)
    exact = {kind: counts[kind] for kind in (harm, "an ended platform turn told as cut", "a cut request not told")}
    check = (actions, length, counts["reads"], exact, _digest(told))
    test_no_more_answers_are_wrong_than_the_rows_make_wrong(*check)
    for kind in exact:
        with pytest.raises(AssertionError, match=f"{kind}: {counts[kind]}"):
            test_no_more_answers_are_wrong_than_the_rows_make_wrong(
                *check[:3], {**exact, kind: exact[kind] + 1}, check[4])
    real = _wrong

    def swapped(chat: Chat, turn: cut_turn.CutTurn) -> set[str]:
        return (set() if chat.trace == swap["leaves"] else {harm} if chat.trace == swap["joins"]
                else real(chat, turn))
    monkeypatch.setitem(globals(), "_wrong", swapped)
    with pytest.raises(AssertionError, match=_digest(told)):
        test_no_more_answers_are_wrong_than_the_rows_make_wrong(*check)
