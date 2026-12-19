"""A hosted install's seats and running agents: the rows the seat rule reads
and its writes, in one transaction (``api/auth/seat_lock.py`` decides who).

``users.seat_locked_at`` (NULL: holds a seat) and ``agents.paused_at``
(NULL: runs). A self-hosted install writes neither; its boot clears both.
Each writer of ``paused_at`` holds ``agent_store._paused_lock`` across its
transaction and stores the set it committed (``agent_store.store_paused``),
so the memory every start reads is always the last commit's.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from storage.pg import get_conn


@dataclass
class SeatChanges:
    """What the rule decided: subs to lock and unlock, slugs to pause and
    wake. Each list holds only rows whose state it changes."""
    lock: list[str] = field(default_factory=list)
    unlock: list[str] = field(default_factory=list)
    pause: list[str] = field(default_factory=list)
    wake: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.lock or self.unlock or self.pause or self.wake)


def apply(decide: Callable[[list[dict], list[dict]], SeatChanges]) -> SeatChanges:
    """Read every person and agent as the rule reads them, let ``decide``
    choose, write the changes and commit, under one lock on both tables: a
    person or an agent added meanwhile waits for the commit and is counted
    by the next pass. A writer holding a table past 10 s raises
    ``LockNotAvailable``."""
    from storage.agents import agent_store
    now = datetime.now(timezone.utc).isoformat()
    with agent_store._paused_lock, get_conn() as conn:
        conn.execute("SET LOCAL lock_timeout = '10s'")
        conn.execute("LOCK TABLE users, agents IN SHARE ROW EXCLUSIVE MODE")
        people = conn.execute(
            "SELECT u.sub, u.role, u.is_owner, u.seat_locked_at, u.created_at, u.last_login, "
            "(SELECT MAX(s.last_used_at) FROM sign_ins s WHERE s.user_sub = u.sub) AS last_used "
            "FROM users u").fetchall()
        agents = [dict(r) for r in conn.execute("SELECT slug, created_at, paused_at FROM agents").fetchall()]
        changes = decide([dict(r) for r in people], agents)
        if changes.lock:
            conn.execute("UPDATE users SET seat_locked_at = %s WHERE sub = ANY(%s) "
                         "AND seat_locked_at IS NULL", (now, changes.lock))
        if changes.unlock:
            conn.execute("UPDATE users SET seat_locked_at = NULL WHERE sub = ANY(%s)",
                         (changes.unlock,))
        if changes.pause:
            conn.execute("UPDATE agents SET paused_at = %s WHERE slug = ANY(%s) "
                         "AND paused_at IS NULL", (now, changes.pause))
        if changes.wake:
            conn.execute("UPDATE agents SET paused_at = NULL WHERE slug = ANY(%s)", (changes.wake,))
        conn.commit()
        paused = {a["slug"] for a in agents if a["paused_at"]}
        agent_store.store_paused((paused | set(changes.pause)) - set(changes.wake))
    return changes


def load_paused() -> frozenset[str]:
    """The paused agents read into memory (a hosted install's boot, before
    the server answers)."""
    from storage.agents import agent_store
    with agent_store._paused_lock, get_conn() as conn:
        rows = conn.execute("SELECT slug FROM agents WHERE paused_at IS NOT NULL").fetchall()
        agent_store.store_paused(r["slug"] for r in rows)
    return agent_store.paused_slugs()


def clear_all() -> tuple[int, int]:
    """Every lock and pause gone (a self-hosted install's boot): how many
    people and agents had one."""
    from storage.agents import agent_store
    with agent_store._paused_lock, get_conn() as conn:
        people = conn.execute("UPDATE users SET seat_locked_at = NULL "
                              "WHERE seat_locked_at IS NOT NULL").rowcount
        agents = conn.execute("UPDATE agents SET paused_at = NULL WHERE paused_at IS NOT NULL").rowcount
        conn.commit()
        agent_store.store_paused(())
    return people, agents


def count_seated_users() -> int:
    """The people who hold a seat (every person on a self-hosted install)."""
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE seat_locked_at IS NULL").fetchone()["cnt"]


def count_running_agents() -> int:
    """The agents that are not paused (every agent on a self-hosted install)."""
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) AS cnt FROM agents WHERE paused_at IS NULL").fetchone()["cnt"]


def is_seat_locked(sub: str) -> bool:
    """Whether the person's seat is locked (a read for a caller that holds
    no users row)."""
    with get_conn() as conn:
        row = conn.execute("SELECT seat_locked_at FROM users WHERE sub = %s", (sub,)).fetchone()
    return bool(row and row["seat_locked_at"])


def held_back() -> tuple[int, int]:
    """How many people hold no seat and how many agents are paused."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT (SELECT COUNT(*) FROM users WHERE seat_locked_at IS NOT NULL) AS people, "
            "(SELECT COUNT(*) FROM agents WHERE paused_at IS NOT NULL) AS agents").fetchone()
    return row["people"], row["agents"]
