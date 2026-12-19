"""The context of a turn that ended short, read back from the chat's rows:
what started it (the person's message, or the row the platform opened it
with: a wake, a worker's result, a review, an app's button, a page event),
what the agent had answered, the steps it had taken and what arrived
meanwhile, for the engine that lost it (a hard Stop, an exited, silent or
lost turn). The next message carries it ahead of its own text. Which rows are
the cut turn's is ``core/session/cut_turn.py``'s; this module words them."""

from core.session import cut_turn
from core.session.transcript_tool_events import tool_call_line
from storage import database as task_store
from ws import wire_events as wire

# What the context repeats of the cut turn: its message, its partial reply and
# each text taken from a platform row, each cut at this many characters, and
# the newest steps it had taken.
_TEXT_MAX = 2000
_STEPS_MAX = 20

# The context's own lines: none of them may come from a text it repeats.
_HEAD_STOPPED = "[Your previous response was cancelled by the user. "
_HEAD_ENDED = "[Your previous turn ended early ("
_HEAD_REST = ("The cancelled turn was not saved to your session context, "
              "so here is what happened:]")
_CLOSING = "[End of cancelled context. The user's new message follows below.]"

# The rows a press or a page event writes ahead of its own turn.
_PRESS_ROWS = frozenset({wire.APP_ACTION, wire.ARTIFACT_INTERACTION})


def cancelled_context(cid: str, *, new_text: str | None = None, new_rows: int = 1,
                      framed: bool = False, inline_photos: bool = False) -> str:
    """Read the cancelled turn's messages from DB and format for injection.

    The current user message was JUST saved before this is called (with
    the person's waiting messages an idle send took: ``new_rows`` rows
    in all), unless ``new_text`` names it (a queued batch whose rows land
    after its turn starts). ``framed``: the new turn carries app presses or
    page events, whose rows stand last; with ``new_rows`` 0 it has no person's
    row. What stands above them is the cut turn's (``cut_turn.read_back``):
    what started it, and any partial response and steps after it.

    A message of photos or files alone is a message. The cut message's
    attachments are named by their paths (an engine that takes photos
    inline, ``inline_photos``, gets their count), so Resume, which sends
    none, still gives the agent what the turn was about.
    """
    messages = task_store.get_chat_messages(cid, cut_turn.PAGE)
    if not messages:
        return ""

    end = len(messages)
    # The new message's attachments, known when its row is read here.
    new_attached: set[str] | None = None
    skip = 0 if new_text is not None else max(0 if framed else 1, new_rows)
    if skip:
        new_text, new_attached = "", set()
        read_new = False
        for i in range(len(messages) - 1, -1, -1):
            person = cut_turn.person_row(messages[i])
            if person is None:
                continue
            text, photos, files = person
            if not read_new:
                new_text, new_attached, read_new = text, set(photos + files), True
            skip -= 1
            if not skip:
                end = i
                break
        if skip:
            return ""
    while framed and end and messages[end - 1].get("event_type") in _PRESS_ROWS:
        end -= 1

    _rows, turn = cut_turn.read_back(task_store.get_chat(cid) or {"id": cid}, messages[:end],
                                     before=messages[0]["id"], whole=len(messages) < cut_turn.PAGE)
    if not turn.found:
        return ""
    said = "\n\n".join(text for text, _p, _f in turn.said if text)
    photos = [p for _t, ps, _f in turn.said for p in ps]
    files = [f for _t, _p, fs in turn.said for f in fs]
    if turn.said and new_text is not None and new_text.strip() == said.strip() and (
            new_attached is None or new_attached <= set(photos + files)):
        # The same message again (the card's Send again, its photos that
        # could still be read): the engine gets it once, with no copy of the
        # turn it repeats.
        return ""

    head = f"{_HEAD_ENDED}{turn.ended}) before it finished. " if turn.ended else _HEAD_STOPPED
    parts = [head + _HEAD_REST]
    if turn.opener is not None:
        parts.append(_opener_line(turn.opener))
    elif turn.unnamed:
        parts.append("The platform had started that turn itself.")
    else:
        parts.append(f"User said: {_repeated(said, 'message')}" if said else "User sent attachments with no text.")
    named = files if inline_photos else photos + files
    if inline_photos and photos:
        parts.append(f"Attached to it: {len(photos)} photo(s).")
    if named:
        parts.append("Attached to it (open them with your Read tool):\n"
                     + "\n".join(f"- /{path}" for path in named))
    if turn.replies:
        parts.append("Your partial response before cancellation:\n"
                     + _repeated("\n".join(turn.replies), "response"))
    else:
        parts.append("(You had not started responding yet when cancelled)")
    parts += _entry_lines(turn)
    parts.append(_CLOSING)

    return "\n".join(parts)


def _entry_lines(turn: cut_turn.CutTurn) -> list[str]:
    """The steps the cut turn had taken, the newest ``_STEPS_MAX``, with each
    platform row that arrived while it ran (or after it was cut) in its place."""
    extra = sum(isinstance(e, cut_turn.Step) for e in turn.entries) - _STEPS_MAX
    lines, took = [], 0
    arrived = any(isinstance(e, cut_turn.OpenerRow) for e in turn.entries)
    for entry in turn.entries:
        if isinstance(entry, cut_turn.Step):
            took += 1
            if took <= extra:
                continue
            lines.append(tool_call_line(entry.block) or "")
        else:
            lines.append(_arrival_line(entry))
    if not lines:
        return []
    if not took:
        title = "What arrived while it ran or after it was cut:"
    elif arrived:
        title = "Steps you had already taken, with what arrived meanwhile (do not repeat a step that finished):"
    else:
        title = "Steps you had already taken (do not repeat one that finished):"
    return [title + "\n" + "\n".join(f"- {line}" for line in lines if line)]


def _row_words(row: cut_turn.OpenerRow) -> tuple[str, str]:
    """What a platform row is and what it names, each folded to one line
    with no square bracket, as the step lines: it is the agent's, a worker's,
    an app's or a page's own text, and must not imitate the context's
    markers."""
    def text(key: str) -> str:
        return _one_line(str(row.data.get(key) or ""))

    if row.kind == wire.DELEGATE_RESULT:
        agent = text("agent")
        return "A worker's result", ", ".join(t for t in (
            text("task_name"), f"from {agent}" if agent else "") if t)
    if row.kind in (wire.PERSISTED_BG_NUDGE, wire.PERSISTED_BG_COMMAND_NUDGE):
        labels = row.data.get("labels")
        named = labels if isinstance(labels, list) else []
        return "The results of your background work", _one_line(", ".join(str(label) for label in named if label))
    if row.kind == wire.APP_ACTION:
        title = text("title")
        return "An app's button", ", ".join(t for t in (text("label"), f"in {title}" if title else "") if t)
    if row.kind == wire.PERSISTED_SCHEDULE_WAKE:
        # A wake with a source (a move, a reload, a restart) carries the
        # platform's own words; one without is a scheduled continuation's.
        return ("The platform's message" if row.data.get("source") else "Your scheduled continuation"), text("prompt")
    title = text("title")   # what an app's page sent the agent
    return "A page event", f"from {title}" if title else ""


def _opener_line(row: cut_turn.OpenerRow) -> str:
    """The one line that says what started the cut turn when no person did."""
    if row.kind == wire.PERSISTED_SCHEDULE_WAKE:
        prompt = _row_words(row)[1]
        who = "The platform had woken you" if row.data.get("source") else "Your scheduled continuation woke you"
        return f"{who} with: {prompt}" if prompt else f"{who}."
    what, detail = _row_words(row)
    sep = ", " if row.kind == wire.ARTIFACT_INTERACTION else ": "
    return f"{what} had started that turn" + (f"{sep}{detail}" if detail else "") + "."


def _arrival_line(row: cut_turn.OpenerRow) -> str:
    """One line for a platform row that did not start the cut turn."""
    what, detail = _row_words(row)
    sep = ", " if row.kind == wire.ARTIFACT_INTERACTION else ": "
    return f"{what} arrived" + (f"{sep}{detail}" if detail else "") + "."


def _one_line(text: str) -> str:
    """A text folded to one line with no square bracket, cut at
    ``_TEXT_MAX`` characters."""
    text = " ".join(text.replace("[", "").replace("]", "").split())
    return text if len(text) <= _TEXT_MAX else text[:_TEXT_MAX - 1].rstrip() + "…"


def _repeated(text: str, what: str) -> str:
    """A person's or the agent's own text as the context repeats it: cut at
    ``_TEXT_MAX`` characters, and a line that equals one of the context's own
    loses its brackets, so it can neither end the context nor open one."""
    if len(text) > _TEXT_MAX:
        text = f"{text[:_TEXT_MAX]}\n... ({what} was truncated)"
    return "".join(line.replace("[", "").replace("]", "") if _own_line(line.strip()) else line
                   for line in text.splitlines(keepends=True))


def _own_line(line: str) -> bool:
    return line == _CLOSING or (line.startswith((_HEAD_STOPPED, _HEAD_ENDED)) and line.endswith(_HEAD_REST))
