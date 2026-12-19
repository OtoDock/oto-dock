"""A command the platform may send twice runs once.

The platform holds a start, a message, a terminal's open and a steer at a
drop and sends the same frame, with the same ``command_id``, once more when
this process signs in again (``auth.capabilities.runs_once``, the process's
id). ``RunOnce`` remembers the ids of those kinds this process took, each
with the answer it sent: a first id runs; a repeated one is answered with
that answer, or, while the first still runs, not at all (its answer comes
when it ends). The memory is the process's: a restarted program signs in
with another id and the platform sends nothing again.
"""

import time
from collections import OrderedDict

#: The kinds of command the platform may send again.
KINDS = frozenset({"start_session", "send_message", "pty_open", "steer_turn", "codex_steer"})
#: How long an id is remembered: longer than the platform holds a command
#: (its window plus the command's own timeout).
KEEP_S = 600.0
#: The most ids remembered; past it the oldest goes.
MOST = 4096


class RunOnce:
    """The ids of ``KINDS`` this process took, each with its answer."""

    def __init__(self, keep_s: float = KEEP_S, most: int = MOST) -> None:
        self._keep_s = keep_s
        self._most = most
        # command id -> (when it was taken, its answer or None while it runs)
        self._seen: OrderedDict[str, tuple[float, dict | None]] = OrderedDict()

    def _forget_old(self, now: float) -> None:
        while self._seen:
            cid, (taken, _answer) = next(iter(self._seen.items()))
            if now - taken < self._keep_s and len(self._seen) <= self._most:
                return
            del self._seen[cid]

    def first(self, msg_type: object, command_id: object) -> bool:
        """True when this frame runs: not one of ``KINDS``, carrying no id, or
        an id this process has not taken. The id is noted then."""
        if msg_type not in KINDS or not isinstance(command_id, str) or not command_id:
            return True
        now = time.monotonic()
        self._forget_old(now)
        if command_id in self._seen:
            return False
        self._seen[command_id] = (now, None)
        self._forget_old(now)
        return True

    def answer(self, command_id: object) -> dict | None:
        """The answer this process sent for ``command_id``; None while the
        command runs, or for an id it does not remember."""
        entry = self._seen.get(command_id) if isinstance(command_id, str) else None
        return dict(entry[1]) if entry is not None and entry[1] is not None else None

    def note(self, frame: dict) -> None:
        """An ``ack`` this process sends: kept when it answers a noted id."""
        if frame.get("type") != "ack":
            return
        command_id = frame.get("command_id")
        entry = self._seen.get(command_id) if isinstance(command_id, str) else None
        if entry is not None and entry[1] is None:
            self._seen[command_id] = (entry[0], dict(frame))
