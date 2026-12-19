"""The seconds of sound a conversation holds, by both roads the platform hands
a model sound: the person's recordings a send names (the engine's
``turn_files``) and the clips the listen hook grants a tool
(``api/hooks/listen.py``). The engine keeps a clip in the conversation and
sends it again with every later request until a compaction summarises it, so
the count runs from the conversation's start or its last compaction. It is
cleared where the platform already learns that a conversation holds none of
its earlier turns: ``start_context.reset`` (a new conversation under the id,
a resume the engine refused, a compaction the engine reports or the
dashboard asks for) and ``start_context.compacted``. A compaction inside a
reply, and a new thread a revive opened for a send, keep what that send
named: the message's own recordings stay in the conversation.

Kept in memory by session id, as the session's other per-process records
are: a restart of the server starts every count at zero. A session's close
keeps its count, since a resume carries the same conversation on. At most
``_CAP`` sessions, the one touched longest ago dropped first.
"""

from __future__ import annotations

import math
import threading
from collections import OrderedDict

#: The most seconds of sound one conversation holds by both roads together,
#: a clip the hook grants included: what the real service carried in one
#: request. The hook refuses a clip past it; a person's recording counts
#: toward it and is bounded by its own send's limits.
LIMIT_S = 900.0
_CAP = 4096

_lock = threading.Lock()
# Session -> (the seconds its conversation holds, the seconds its latest send
# named).
_held: OrderedDict[str, tuple[float, float]] = OrderedDict()


def _put(session_id: str, seconds: float, sent: float) -> None:
    """Under ``_lock``: the session's count, the newest touched."""
    _held[session_id] = (seconds, sent)
    _held.move_to_end(session_id)
    while len(_held) > _CAP:
        _held.popitem(last=False)


def add(session_id: str, seconds: float) -> None:
    """The recordings one send names as sound, called once a send (0 for a
    send that names none): counted, never refused, and kept as that send's
    own, which a compaction inside its reply leaves in the conversation
    (``reset(keep_sent=True)``). A length that is not a number, endless or
    below 0 counts nothing. A value that is no number, or a whole number too
    large for a float, raises: no caller gives one, since a send's verdict
    keeps lengths of at most 1,200 seconds."""
    if not session_id or not math.isfinite(seconds) or seconds < 0:
        return
    with _lock:
        entry = _held.get(session_id)
        if entry is None and seconds == 0:
            return
        held_now = entry[0] if entry is not None else 0.0
        _put(session_id, round(held_now + seconds, 6), seconds)


def charge(session_id: str, seconds: float) -> float | None:
    """A clip the hook grants, checked and counted in one step: the seconds
    left after it, or None (and nothing counted) when the conversation would
    hold more than ``LIMIT_S`` with it. Parallel callers never pass the
    limit together. Counted to the microsecond, so that sums of fractions
    never drift past the limit; the seconds left to the millisecond."""
    with _lock:
        held_now, sent = _held.get(session_id, (0.0, 0.0))
        total = round(held_now + seconds, 6)
        if total > LIMIT_S:
            return None
        _put(session_id, total, sent)
        return round(LIMIT_S - total, 3)


def held(session_id: str) -> float:
    """The seconds of sound the session's conversation holds, as counted."""
    with _lock:
        return _held.get(session_id, (0.0, 0.0))[0]


def reset(session_id: str, *, keep_sent: bool = False) -> None:
    """The conversation holds none of its earlier sound: a new conversation
    under the id, or a compaction. ``keep_sent``: it still holds what its
    latest send named, the reply under way's own (a compaction inside that
    reply, a new thread a revive opened for that send)."""
    with _lock:
        entry = _held.pop(session_id, None)
        if keep_sent and entry is not None and entry[1] > 0:
            _put(session_id, entry[1], entry[1])
