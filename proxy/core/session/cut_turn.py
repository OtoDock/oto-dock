"""Which turn was cut, read back from a chat's rows: the one owner of where
the cut turn starts. Two readers agree through it: the context the next
message carries ahead of its text (``ws/dashboard_cancelled.py``), and the
conversation Direct LLM rebuilds from the rows (``core/layers/direct/layer.py``),
which drops exactly what the context tells again.

A row of ``TURN_OPENERS`` is written before it is known whether it opens a
turn: the delivery ladder writes it, then steers its prompt into the turn
that runs, queues it behind that turn, or starts none
(``core/session/session_delivery.py``, the dashboard socket's handler). The
row ABOVE it says whether a turn could start there: the turn before ended
properly, or there is none, with only between-turn notes in between. A row
BELOW it says whether one did: a reply, a step, a thought or a ``turn_ended``
row of that turn. It opened the cut turn when both hold. A hard Stop before a
turn's first saved row leaves none: then the chat's last end says it, when it
came after the opener was written (``last_end``). Any other opener arrived while
the cut turn ran, or after it was cut.

A turn ended properly when its engine kept it: a finished one writes
``metadata`` at the engine's result, one that ended on an error, a limit or a
decline writes a ``turn_ended`` row that stamps no flags. A lost one writes a
``turn_ended`` row that does, a hard Stop writes nothing.

Below a properly ended turn, work with no row of its own before it was
started by the platform with a prompt written earlier (queued behind that
turn): the turn's start is that end, and no row says what it was.

A turn that ended properly after the cut is passed over with its rows, up to
the row that opened it, a ``turn_ended`` row above it (the cut turn's own end)
or a person's row in it (a running turn also takes a person's message: queued,
steered or a key's). That message was answered, so
it is never the one that was cut. A meeting's rows are the exception: its
speakers write ``metadata`` inside the person's own request. One that concluded
ended properly, whoever spoke in it.

A chat's rows are read in pages (``read_back``): the first row of a page that
is not the chat's first is no start.
"""

import json
from dataclasses import dataclass

from core.events import turn_ending
from core.events.common_events import (
    ROW_ASSISTANT,
    ROW_EVENT,
    ROW_USER,
    row_attachments,
)
from core.session import session_kind
from core.session.transcript_tool_events import tool_call_line
from storage import database as task_store
from ws import wire_events as wire

#: The rows of one read of a chat, and how many reads the cut turn's start is
#: looked for in.
PAGE = 500
PAGES = 10

#: The rows besides a person's message that may open a turn.
TURN_OPENERS = frozenset({
    wire.PERSISTED_SCHEDULE_WAKE, wire.DELEGATE_RESULT, wire.PERSISTED_BG_NUDGE,
    wire.PERSISTED_BG_COMMAND_NUDGE, wire.ARTIFACT_INTERACTION, wire.APP_ACTION,
})

# Rows that stand between two turns and belong to none, so an opener below
# them still follows the turn that ended: a check's card, a tool's cost, a
# compaction, and the system notes below. A row in neither set is a turn's.
_NOTE_ROWS = frozenset({wire.CHECK_VERDICT, wire.MCP_COST, wire.CONTEXT_COMPACT})
_NOTE_SUBTYPES = frozenset({
    wire.SUBTYPE_CHAT_MOVED, wire.SUBTYPE_SESSION_RELOADED, wire.SUBTYPE_SESSION_RESEEDED,
    wire.SUBTYPE_UNDELIVERED_INPUT, wire.SUBTYPE_TOOLS_INSTALLING, wire.SUBTYPE_FILES_LATE,
    wire.SUBTYPE_ENGINE_PROMPT_REFUSED, wire.SUBTYPE_MACHINE_RECONNECTING,
    wire.SUBTYPE_MACHINE_NOT_ANSWERING, wire.SUBTYPE_TOOL_REFUSED, wire.SUBTYPE_SOUND_AS_FILE,
})

# A meeting's lines between its start and its last row.
_MEETING_LINES = frozenset({
    wire.SUBTYPE_MEETING_TURN_START, wire.SUBTYPE_MEETING_TURN_END, wire.SUBTYPE_MEETING_AGENT_FAILED,
    wire.SUBTYPE_MEETING_AGENT_STOPPED, wire.SUBTYPE_MEETING_AGENT_LEFT,
})


@dataclass(frozen=True)
class Step:
    """A tool row of the cut turn (its stored block)."""
    block: dict


@dataclass(frozen=True)
class OpenerRow:
    """A row of ``TURN_OPENERS``: its kind and its data."""
    kind: str
    data: dict


@dataclass(frozen=True)
class CutTurn:
    """The cut turn as its rows tell it, oldest first.

    ``said``: the person's message it started with, each row's text, photos
    and files (empty when no person started it). ``opener``: the row the
    platform started it with. ``unnamed``: the platform started it and no row
    of the chat says with what. ``replies``: the agent's texts. ``entries``:
    its steps, with each opener row that arrived meanwhile in its place.
    ``ended``: the reason of its ``turn_ended`` row. ``told``: the indices
    into the rows read of what the context tells again."""
    said: tuple[tuple[str, list[str], list[str]], ...] = ()
    opener: OpenerRow | None = None
    unnamed: bool = False
    replies: tuple[str, ...] = ()
    entries: tuple[Step | OpenerRow, ...] = ()
    ended: str = ""
    told: frozenset[int] = frozenset()

    @property
    def found(self) -> bool:
        return bool(self.said) or self.opener is not None or self.unnamed


def person_row(msg: dict) -> tuple[str, list[str], list[str]] | None:
    """A person's row as the context reads it: its text and its photos' and
    files' paths. None for another row, or a person's row with nothing in it."""
    if msg.get("role") != ROW_USER:
        return None
    photos, files = row_attachments(msg.get("event_data"))
    text = msg.get("content") or ""
    return (text, photos, files) if (text or photos or files) else None


def event_data(msg: dict) -> dict:
    """An event row's data, {} when it holds none or no object."""
    try:
        data = json.loads(msg.get("event_data") or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_resume(person: tuple[str, list[str], list[str]]) -> bool:
    """An earlier Resume: part of the same work, never what started it."""
    return person[0].strip() == wire.RESUME_TEXT


def _kind(msg: dict) -> str:
    return str(msg.get("event_type") or "") if msg.get("role") == ROW_EVENT else ""


def _is_note(msg: dict) -> bool:
    kind = _kind(msg)
    if kind == wire.SYSTEM:
        return event_data(msg).get("subtype") in _NOTE_SUBTYPES
    # A tool still open when its turn ended is saved behind that turn's end.
    return kind in _NOTE_ROWS or (kind == wire.PERSISTED_TOOL and event_data(msg).get("active") is True)


def _ended_properly(msg: dict) -> bool:
    """A row that ends a turn whose engine kept it: its result's ``metadata``,
    a ``turn_ended`` row whose reason stamps no flags, or the end of a meeting
    nobody stopped."""
    kind = _kind(msg)
    if kind != wire.SYSTEM:
        return kind == wire.METADATA
    data = event_data(msg)
    if _concluded(data):
        return True
    ending = turn_ending.from_dict(data) if data.get("subtype") == wire.SUBTYPE_TURN_ENDED else None
    return ending is not None and ending.abort_stamps() is None


def _concluded(data: dict) -> bool:
    """A meeting's last row, when nobody stopped it and it did not fail."""
    return data.get("subtype") == wire.SUBTYPE_MEETING_CONCLUDED and not (data.get("cancelled") or data.get("error"))


def _cut_by(msg: dict) -> str:
    """The reason of a ``turn_ended`` row, "" for any other row."""
    data = event_data(msg) if _kind(msg) == wire.SYSTEM else {}
    return str(data.get("reason") or "error") if data.get("subtype") == wire.SUBTYPE_TURN_ENDED else ""


def _run_start(rows: list[dict], at: int, whole: bool) -> int | None:
    """Where the openers around ``rows[at]`` start, or None when no turn could
    start there: the first row above them, past the notes, ends a turn
    properly, or there is none (``whole``: the rows reach the chat's first).
    The oldest of the run opened the turn, the rest joined it."""
    first = at
    for j in range(at - 1, -1, -1):
        if _ended_properly(rows[j]):
            return first
        if _kind(rows[j]) in TURN_OPENERS:
            first = j
        elif not _is_note(rows[j]):
            return None
    return first if whole else None


def last_end(chat: dict) -> str:
    """When the chat's last turn ended, a stopped one too (the pump stamps it
    once its rows are on their way, so it is later than the row that opened the
    turn). A row kept with no turn is written after it. A task run's turn keeps
    a prompt and ends after its row: "" there, as it says nothing."""
    return "" if session_kind.is_task_chat_id(str(chat.get("id") or "")) else str(chat.get("last_response_at") or "")


def _ran(rows: list[dict], at: int, ended: str) -> bool:
    """Whether a turn ended (``last_end``) after the opener ``rows[at]`` was
    written. A meeting takes a prompt as a note and ends after its row, so
    right below a speaker's rows it says nothing."""
    if str(rows[at].get("created_at") or "") >= ended:
        return False
    above = next((rows[j] for j in range(at - 1, -1, -1) if _kind(rows[j]) != wire.METADATA
                  and _kind(rows[j]) not in TURN_OPENERS and not _is_note(rows[j])), {})
    data = event_data(above)
    return not (_of_a_meeting(data) or data.get("subtype") == wire.SUBTYPE_MEETING_TURN_END)


def _of_a_meeting(data: dict) -> bool:
    """A row a meeting's speaker wrote (the pump stamps it): each speaker
    writes a ``metadata`` row of its own, so one never ends what the person
    asked for."""
    return bool(data.get("badge") or data.get("_meeting_agent"))


def _ends_a_meeting(rows: list[dict], at: int, whole: bool) -> bool:
    """Whether the ``turn_ended`` row ``rows[at]`` ends a meeting whose request
    the exception tells: up from it the meeting's rows with a speaker's
    ``metadata``, its start, and a person's row with the end of the turn that
    asked for it at most in between, no opener. Undecided in a cut window."""
    spoke = started = asked = False
    for j in range(at - 1, -1, -1):
        kind, data = _kind(rows[j]), event_data(rows[j])
        person = person_row(rows[j]) is not None
        line = data.get("subtype") if kind == wire.SYSTEM else ""
        if started:
            if person or kind in TURN_OPENERS:
                return person
            if _ended_properly(rows[j]):
                if asked:
                    return False
                asked = True
        elif line == wire.SUBTYPE_MEETING_STARTED:
            if not spoke:
                return False
            started = True
        elif kind == wire.METADATA:
            spoke = True
        elif not (person or kind in TURN_OPENERS or line in _MEETING_LINES
                  or _of_a_meeting(data) or _is_note(rows[j])):
            return False
    return not whole


def read(rows: list[dict], *, whole: bool = True, ended_at: str = "") -> CutTurn:
    """The cut turn among ``rows`` (a chat's rows, oldest first, without the
    new message's own). Walks up from the newest. ``whole``: the rows reach
    the chat's first. In a cut window its first row starts nothing, and a
    message whose rows may go on above it is not found. ``ended_at``: the
    chat's ``last_end``."""
    said: list[tuple[str, list[str], list[str]]] = []
    opener: OpenerRow | None = None
    unnamed = False
    replies: list[str] = []
    entries: list[Step | OpenerRow] = []
    ended = ""
    told: set[int] = set()
    passing = False   # inside a turn that ended properly after the cut
    speakers = False  # its rows are a meeting's
    closed = False    # ... that concluded
    passed = False    # one was met
    answered = False  # among the person's rows such a turn took
    began = False     # a row only a turn that ran writes was met
    worked = False    # a reply, an ended step or the end of the cut turn was met

    for i in range(len(rows) - 1, -1, -1):
        msg = rows[i]
        person = person_row(msg)
        if person is not None:
            if _is_resume(person):
                told.add(i)
                continue
            if answered or (passing and (closed or not speakers)):
                passing, answered = False, True
                continue
            # The cut message, with the rows that went with it right above.
            for j in range(i, -1, -1):
                part = person_row(rows[j])
                if part is None or _is_resume(part):
                    break
                said.insert(0, part)
                told.add(j)
            else:
                if not whole:
                    return CutTurn()
            break
        answered = False
        kind = _kind(msg)
        if msg.get("role") == ROW_ASSISTANT and msg.get("content"):
            if passing:
                speakers = speakers or _of_a_meeting(event_data(msg))
                continue
            replies.insert(0, msg["content"])
            told.add(i)
            began = True
            worked = worked or not _of_a_meeting(event_data(msg))
        elif _ended_properly(msg):
            if worked:
                # The cut turn's work started right after this one, with no
                # row of its own.
                unnamed = True
                break
            closed = (passing and closed) or (kind == wire.SYSTEM and _concluded(event_data(msg)))
            passing, passed, speakers = True, True, passing and speakers
        elif reason := _cut_by(msg):
            # A turn was cut here, so one that is passed over started below
            # it. With a proper end right above, it had no row of its own,
            # but a meeting's speakers write theirs inside the request.
            ended = ended or reason
            began, passing = True, False
            worked = worked or not _ends_a_meeting(rows, i, whole)
        elif passing:
            if kind in TURN_OPENERS:
                passing = False
            elif kind == wire.PERSISTED_TOOL:
                speakers = speakers or _of_a_meeting(event_data(msg))
        elif kind in TURN_OPENERS:
            ran = began or (not passed and _ran(rows, i, ended_at))
            first = _run_start(rows, i, whole) if ran else None
            if first is None:
                entries.insert(0, OpenerRow(kind, event_data(msg)))
                continue
            for j in range(i, first, -1):
                if _kind(rows[j]) in TURN_OPENERS:
                    entries.insert(0, OpenerRow(_kind(rows[j]), event_data(rows[j])))
            opener = OpenerRow(_kind(rows[first]), event_data(rows[first]))
            break
        elif kind == wire.PERSISTED_TOOL:
            block = event_data(msg)
            if tool_call_line(block):
                entries.insert(0, Step(block))
                began = True
                worked = worked or (not _of_a_meeting(block)
                                    and (block.get("active") is False or wire.TOOL_RESULT in block))
        elif kind == wire.THINKING:
            began = True

    turn = CutTurn(said=tuple(said), opener=opener, unnamed=unnamed, replies=tuple(replies),
                   entries=tuple(entries), ended=ended, told=frozenset(told))
    return turn if turn.found else CutTurn()


def read_back(chat: dict, rows: list[dict], *, before: int, whole: bool) -> tuple[list[dict], CutTurn]:
    """The cut turn among a chat's newest ``rows``, read on in pages until its
    start is among them, with the rows it was read from. ``chat``: its row;
    ``before``: the id of the newest page's first row; ``whole``: that page
    reaches the chat's first. Without a start, the rows as given and an empty
    turn."""
    ended_at = last_end(chat)
    seen, turn = rows, read(rows, whole=whole, ended_at=ended_at)
    for _ in range(PAGES - 1):
        if turn.found or whole:
            break
        page = task_store.get_chat_messages(chat["id"], PAGE, before_id=before)
        whole = len(page) < PAGE
        if page:
            before, seen = page[0]["id"], page + seen
        turn = read(seen, whole=whole, ended_at=ended_at)
    return (seen, turn) if turn.found else (rows, turn)


def rows_untold(rows: list[dict], turn: CutTurn | None = None) -> list[dict]:
    """The rows a rebuilt conversation keeps when the cut turn's context is
    told again in the next message: all but what it tells. A conversation
    starts with the person, so a reply whose question was told goes too when
    nothing precedes it."""
    told = (turn or read(rows)).told
    if not told:
        return rows
    kept = [m for i, m in enumerate(rows) if i not in told]
    spoken = [m for m in kept if m.get("role") in (ROW_USER, ROW_ASSISTANT) and m.get("content")]
    started = [m for m in rows if m.get("role") in (ROW_USER, ROW_ASSISTANT) and m.get("content")]
    if not (spoken and spoken[0]["role"] == ROW_ASSISTANT and started[0]["role"] == ROW_USER):
        return kept
    first_user = next((k for k, m in enumerate(kept) if m.get("role") == ROW_USER and m.get("content")), len(kept))
    return [m for k, m in enumerate(kept) if k >= first_user or m.get("role") != ROW_ASSISTANT]
