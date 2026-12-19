"""What an MCP call costs, and when it counts: once, when the engine's own
answer is there and it did not fail.

A tool whose manifest declares ``costs`` is paid. Every engine gives one
answer per call, with the call's name, its arguments and its failure flag, as
one ``TOOL_ANSWER`` (``common_events``), and nothing else decides a figure:
not a frame that only ends a step on the page, not a hook's post, not a word
of the answer's text, not a call with no answer. The pump counts the answers
of its turn (``pump_event_handlers._on_tool_answer``). An answer read between
two turns, with no pump (a background sub-agent's), is counted by
``fees_between_turns``. One line of an answer's text does decide: an answer
whose first line is ``Still running as a job.`` (a tool's hand-on,
``mcp_cost_engine.handed_on``) has no price, since its job counts the work
when it ends (``services/tool_jobs``).

Claude Code says a call and its answer in two lines: an ``assistant`` frame
with the parsed input, a ``user`` frame with the result and its ``is_error``.
``claude_answers`` is the one reader of the two, for a main agent's calls and
a sub-agent's alike. The calls in between wait in the session's ``CallBook``,
which hands a call out once: a line read by two readers, or fed twice, is one
answer. The book holds the calls of priced tools alone, of each only what a
price can read, and the event loop alone reads and writes it.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.session.transcript_tool_events import extract_result_text
from ws import wire_events as wire

if TYPE_CHECKING:
    from services.mcp.mcp_registry import CostsBlock

logger = logging.getLogger("otodock")

_MCP = "mcp__"
# A session writes its lines, a paired computer's among them, so nothing here
# grows with what it writes: how many sessions' books are kept (the ones with
# no open call go first), how many open calls one holds, how many answered ids
# it remembers, the longest id and name of a call (an engine's are far
# shorter, a longer one's call is dropped and not counted). What is kept of a
# call's arguments is bounded by the engine's ``kept``, a number in it by the
# JSON reader's own limit, at 4,300 digits.
_BOOKS_MAX = 512
_OPEN_MAX = 1024
_ANSWERED_MAX = 4096
_ID_MAX = 256


@dataclass(frozen=True)
class Fee:
    """One call's price, and whose it is."""
    amount: float
    provider: str
    model: str
    tool: str
    mcp: str

    def event(self) -> dict:
        """The ``mcp_cost`` frame, which is also its stored row: a tool fee is
        money whatever credential the model runs on, so it is billed."""
        return {
            "type": wire.MCP_COST,
            "cost_usd": self.amount,
            "cost_billed": True,
            "provider": self.provider,
            "model": self.model,
            "tool": self.tool,
            "mcp": self.mcp,
        }


def fee_of(tool_name: str, tool_input: object, answer: str) -> Fee | None:
    """The fee of one call that worked: its manifest's first rule that
    matches the arguments and the answer. None for a tool with no price."""
    try:
        from services.mcp import mcp_cost_engine
        found = _costs_of(tool_name)
        if found is None:
            return None
        mcp_name, plain_tool, costs_block = found
        if not isinstance(tool_input, dict):
            logger.debug("%s: a call whose arguments are no object has no price", tool_name)
            return None
        hit = mcp_cost_engine.evaluate(mcp_name, plain_tool, tool_input, costs_block, tool_result=answer)
    except Exception:
        logger.exception("mcp cost evaluation failed for %s", tool_name)
        return None
    if hit is None or hit.amount <= 0:
        return None
    return Fee(amount=hit.amount, provider=hit.provider, model=hit.model, tool=plain_tool, mcp=mcp_name)


def _costs_of(tool_name: str) -> tuple[str, str, CostsBlock] | None:
    if not tool_name.startswith(_MCP):
        return None
    from services.mcp import mcp_cost_engine
    return mcp_cost_engine.find_costs_block_for_tool(tool_name)


def paid_tool(tool_name: str) -> str:
    """The MCP whose manifest prices this tool, "" for a tool with no price."""
    found = _costs_of(tool_name)
    return found[0] if found is not None else ""


class CallBook:
    """One engine session's priced calls between their two lines."""

    def __init__(self) -> None:
        self._open: OrderedDict[str, tuple[str, dict]] = OrderedDict()
        self._told: set[str] = set()   # the open calls a line named already
        self._answered: OrderedDict[str, None] = OrderedDict()

    def opened(self, call_id: str, name: str, tool_input: dict) -> None:
        if call_id in self._answered:
            return   # a line fed again
        self._open[call_id] = (name, tool_input)
        while len(self._open) > _OPEN_MAX:
            self._open.popitem(last=False)

    def answered(self, call_id: str) -> tuple[str, dict] | None:
        """The call's name and arguments, the first time its answer comes."""
        call = self._open.pop(call_id, None)
        if call is not None:
            self._answered[call_id] = None
            while len(self._answered) > _ANSWERED_MAX:
                self._answered.popitem(last=False)
        return call

    @property
    def has_open(self) -> bool:
        return bool(self._open)

    def untold(self) -> list[str]:
        """The names of the open calls not asked for before."""
        names = [name for call_id, (name, _given) in self._open.items() if call_id not in self._told]
        self._told = set(self._open)
        return names


_books: OrderedDict[str, CallBook] = OrderedDict()


def book(session_id: str) -> CallBook:
    """The session's book, made with its first priced call."""
    found = _books.get(session_id)
    if found is None:
        while len(_books) >= _BOOKS_MAX:
            idle = next((sid for sid, b in _books.items() if not b.has_open), next(iter(_books)))
            del _books[idle]
        found = _books[session_id] = CallBook()
    _books.move_to_end(session_id)
    return found


def untold(session_id: str) -> list[str]:
    """The names of the session's priced calls that wait for an answer, the
    main agent's and its sub-agents', each once (``CallBook.untold``)."""
    found = _books.get(session_id)
    return found.untold() if found is not None else []


def _blocks(frame: dict, kind: str) -> list[dict]:
    message = frame.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == kind]


def claude_answers(session_id: str, frame: dict) -> list[dict]:
    """The ``TOOL_ANSWER`` data of the priced calls a Claude Code line
    answers: an ``assistant`` line opens its calls, a ``user`` line answers
    them. The main agent's lines and a sub-agent's are the same here. A line
    of any shape costs a figure at most, never the turn that reads it."""
    if not isinstance(frame, dict):
        return []
    answers = []
    # Each block by itself: one nobody can read costs no other call its answer.
    for read, kind in ((_opened, "tool_use"), (_answered, "tool_result")):
        for block in _blocks(frame, kind):
            try:
                answer = read(session_id, block)
            except Exception:
                logger.exception("session %s: a paid call's line could not be read", session_id[:8])
                continue
            if answer is not None:
                answers.append(answer)
    return answers


def _opened(session_id: str, block: dict) -> None:
    call_id, name, given = str(block.get("id") or ""), block.get("name"), block.get("input")
    if not (0 < len(call_id) <= _ID_MAX and isinstance(name, str) and len(name) <= _ID_MAX
            and isinstance(given, dict)):
        return
    found = _costs_of(name)
    if found is not None:
        from services.mcp import mcp_cost_engine
        book(session_id).opened(call_id, name, mcp_cost_engine.kept(found[1], given, found[2]))


def _answered(session_id: str, block: dict) -> dict | None:
    call_id = str(block.get("tool_use_id") or "")
    call = book(session_id).answered(call_id) if call_id and session_id in _books else None
    if call is None:
        return None
    name, tool_input = call
    return {"tool_id": call_id, "name": name, "tool_input": tool_input, "once": True,
            "is_error": bool(block.get("is_error")),
            "answer": extract_result_text(block.get("content"))}
