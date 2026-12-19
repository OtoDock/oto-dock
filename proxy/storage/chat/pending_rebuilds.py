"""A reload, a move, or a continuation after a usage limit, that waits for
its chat's turn to end, and the close a team account's switch waits to make
(``chat_pending_rebuilds``).

The waiter itself is a task of this process (``services/remote/chat_reload.py``,
``chat_move.py``, ``setup_reload.py``). The row is what a restart finds: who
asked, why, the account choices of a reload, the place of a move, the
session and account of a continuation or the session a switch closes
(``target``), and when the wait runs out. A chat holds one row a slot. Slot
``turn`` holds a reload, a move or a continuation: a later request replaces
an earlier one, as the waiters do, but a continuation never replaces another
kind's row. Slot ``setup`` holds the switch's close, which no request of the
other slot replaces. A row is deleted when its waiter ends, unless the
platform's own stop cut the wait. Synchronous.
"""

import json
from datetime import datetime, timedelta, timezone

from storage.pg import get_conn

RELOAD = "reload"
MOVE = "move"
LIMIT = "limit"
SETUP = "setup"

#: The slots of a chat's rows: a reload, a move or a continuation, and the
#: close a team account's switch waits to make.
TURN = "turn"
SETUP_SLOT = "setup"


def slot_of(what: str) -> str:
    """The slot a row of kind ``what`` is kept in."""
    return SETUP_SLOT if what == SETUP else TURN


def save(chat_id: str, what: str, *, person: str, wait_s: float, reason: str = "",
         target: str = "", choices: dict[str, str] | None = None, replace: bool = True,
         cap: str = "") -> None:
    """Into the slot of ``what``. ``replace`` False keeps a row the slot
    already has. ``cap``: the role a session built below its person's role
    asked at ("" none)."""
    now = datetime.now(timezone.utc)
    on_conflict = ("""DO UPDATE SET what=EXCLUDED.what, person=EXCLUDED.person,
                   reason=EXCLUDED.reason, target=EXCLUDED.target, choices=EXCLUDED.choices,
                   deadline=EXCLUDED.deadline, created_at=EXCLUDED.created_at, cap=EXCLUDED.cap""" if replace
                   else "DO NOTHING")
    with get_conn() as conn:
        conn.execute(
            f"""INSERT INTO chat_pending_rebuilds (chat_id, slot, what, person, reason, target, choices,
                                                  deadline, created_at, cap)
               SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s WHERE EXISTS (SELECT 1 FROM chats WHERE id=%s)
               ON CONFLICT (chat_id, slot) {on_conflict}""",
            (chat_id, slot_of(what), what, person, reason, target, json.dumps(choices or {}),
             (now + timedelta(seconds=wait_s)).isoformat(), now.isoformat(), cap or "", chat_id),
        )
        conn.commit()


def clear(chat_id: str, what: str, *, target: str | None = None) -> None:
    """The waiter ended: its row goes from the slot of ``what`` (a later
    request of another kind keeps its own; with ``target``, a later one of
    the same kind for another target too)."""
    with get_conn() as conn:
        conn.execute("DELETE FROM chat_pending_rebuilds WHERE chat_id=%s AND slot=%s AND what=%s "
                     "AND (%s::text IS NULL OR target=%s)", (chat_id, slot_of(what), what, target, target))
        conn.commit()


def take(chat_id: str, slot: str = TURN) -> dict | None:
    """The chat's row of ``slot``, removed: whoever settles it does so once.
    The other slot's row stays."""
    with get_conn() as conn:
        row = conn.execute(
            "DELETE FROM chat_pending_rebuilds WHERE chat_id=%s AND slot=%s RETURNING *", (chat_id, slot),
        ).fetchone()
        conn.commit()
    return _shaped(row)


def listed(slot: str | None = None) -> list[dict]:
    """Every row, oldest first; with ``slot``, that slot's only."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_pending_rebuilds WHERE %s::text IS NULL OR slot=%s ORDER BY created_at",
            (slot, slot)).fetchall()
    return [r for r in (_shaped(row) for row in rows) if r]


def _shaped(row) -> dict | None:
    if not row:
        return None
    out = dict(row)
    try:
        out["choices"] = {str(k): str(v) for k, v in json.loads(out.get("choices") or "{}").items()}
    except (TypeError, ValueError, AttributeError):
        out["choices"] = {}
    return out


def seconds_left(row: dict) -> float:
    """What is left of the row's wait, 0 when it ran out."""
    try:
        deadline = datetime.fromisoformat(row["deadline"])
    except (KeyError, TypeError, ValueError):
        return 0.0
    return max(0.0, (deadline - datetime.now(timezone.utc)).total_seconds())
