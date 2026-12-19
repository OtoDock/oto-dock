"""Storage for tool jobs (``tool_jobs``, ``storage/mcp/schema.init_tool_jobs``).

A tool job is one tool call whose work may outlast its caller's wait: a tool's
own job (``KIND_TOOL``, opened by the tool through the shared helper) or a
press's job (``KIND_PRESS``, an app button's call past its wait). The rules
live in ``services/tool_jobs``; this module only reads and writes rows.

Every state change that two doors may race on is one conditional ``UPDATE``:
the hand-on against a stop or a cancel, the end against a second end, the
count against a second count. A job ends once: ``end`` answers the row only to
the caller whose update ended it.

All functions are synchronous: call them through ``run_db`` from async code.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from psycopg.errors import UniqueViolation

from storage.pg import get_conn

KIND_TOOL = "tool"
KIND_PRESS = "press"

CALLING = "calling"
HANDED_ON = "handed_on"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
STOPPED = "stopped"
LOST = "lost"
RUNNING_STATES = (CALLING, HANDED_ON)
END_STATES = (DONE, FAILED, CANCELLED, STOPPED, LOST)

ASK_STOP = "stop"
ASK_CANCEL = "cancel"
# The platform's own asks, each with its cause: the job's ceiling, the agent
# that lost the tool, the person who lost the agent.
ASK_CEILING = "ceiling"
ASK_NO_TOOL = "no_tool"
ASK_NO_PERSON = "no_person"

# The longest text a row keeps of each field the tool writes.
TITLE_MAX = 120
MESSAGE_MAX = 200
NOTE_MAX = 500
ANSWER_MAX = 32 * 1024
ARGUMENTS_MAX = 32 * 1024

# The fields a chat's read of its running jobs answers: the badge's.
BADGE_FIELDS = ("id", "title", "state", "fraction", "message", "person", "set_up_by", "created_at")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cut(text: str | None, limit: int) -> str:
    return (text or "")[:limit]


def _row(r) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for key in ("owner", "arguments"):
        try:
            d[key] = json.loads(d.get(key) or "{}")
        except (TypeError, ValueError):
            d[key] = {}
    return d


def create(job: dict) -> dict:
    """Write a new running job. ``job`` names every column it sets; the
    tool's own texts are cut to their lengths here. Answers the row."""
    stamp = now()
    row = {
        "id": job["id"], "kind": job["kind"], "agent": job["agent"], "mcp": job["mcp"],
        "tool": job["tool"], "title": _cut(job.get("title"), TITLE_MAX),
        "chat_id": job.get("chat_id") or "", "session_id": job.get("session_id") or "",
        "machine_id": job.get("machine_id") or "", "in_platform": bool(job.get("in_platform")),
        "door": bool(job.get("door")),
        "person": job.get("person") or "",
        "person_name": job.get("person_name") or "", "set_up_by": job.get("set_up_by") or "",
        "set_up_by_name": job.get("set_up_by_name") or "", "cap": job.get("cap") or "",
        "key_hash": job.get("key_hash") or "", "owner": json.dumps(job.get("owner") or {}),
        "arguments": json.dumps(job.get("arguments") or {}), "app_id": job.get("app_id") or "",
        "action_id": job.get("action_id") or "", "presser": job.get("presser") or "",
        "flight": job.get("flight") or "", "state": job.get("state") or CALLING,
        "created_at": stamp, "last_seen": stamp,
    }
    columns = ", ".join(row)
    marks = ", ".join(["%s"] * len(row))
    with get_conn() as conn:
        out = conn.execute(f"INSERT INTO tool_jobs ({columns}) VALUES ({marks}) RETURNING *",
                           tuple(row.values())).fetchone()
        conn.commit()
    return _row(out) or {}


def get(job_id: str) -> dict | None:
    with get_conn() as conn:
        return _row(conn.execute("SELECT * FROM tool_jobs WHERE id = %s", (job_id,)).fetchone())


def running() -> list[dict]:
    """Every job that has not ended, oldest first (the boot's index)."""
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM tool_jobs WHERE ended_at = '' ORDER BY created_at").fetchall()
    return [d for r in rows if (d := _row(r)) is not None]


def running_in_session(session_id: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM tool_jobs WHERE session_id = %s AND ended_at = '' ORDER BY created_at",
            (session_id,)).fetchall()
    return [d for r in rows if (d := _row(r)) is not None]


def count_running_in_session(session_id: str) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM tool_jobs WHERE session_id = %s AND ended_at = ''",
            (session_id,)).fetchone()
    return int(row["n"]) if row else 0


def count_running_for_limit(session_id: str, chat_id: str) -> int:
    """The running jobs a new job counts against: its session's, and its
    chat's jobs a Docker tool's door holds, which no session holds once
    handed on, so a chat's next session cannot open more of them."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM tool_jobs WHERE ended_at = '' "
            "AND (session_id = %s OR (door AND chat_id <> '' AND chat_id = %s))",
            (session_id, chat_id)).fetchone()
    return int(row["n"]) if row else 0


def running_in_chat(chat_id: str) -> list[dict]:
    """A chat's running jobs, the badge's fields alone: a job shows from its
    first beat (a call that ends in seconds shows nothing), and leaves at a
    stop or a cancel asked of it."""
    fields = ", ".join(BADGE_FIELDS)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT {fields} FROM tool_jobs WHERE chat_id = %s AND ended_at = '' AND kind = %s "
            "AND asked = '' AND (state <> %s OR last_seen > created_at) ORDER BY created_at",
            (chat_id, KIND_TOOL, CALLING)).fetchall()
    return [dict(r) for r in rows]


def mark_made(job_id: str) -> dict | None:
    """The provider had started a stopped job's work: the row says so."""
    with get_conn() as conn:
        out = conn.execute("UPDATE tool_jobs SET made = TRUE WHERE id = %s RETURNING *", (job_id,)).fetchone()
        conn.commit()
    return _row(out)


def beat(job_id: str, *, fraction: float | None = None, message: str | None = None,
         note: str | None = None) -> dict | None:
    """A sign of life: ``last_seen`` now, and what the tool said, on a job
    that runs. Answers the row as it is after the beat, None for a job that
    is not there or has ended."""
    sets = ["last_seen = %s"]
    args: list = [now()]
    if fraction is not None:
        sets.append("fraction = %s")
        args.append(max(0.0, min(1.0, float(fraction))))
    if message is not None:
        sets.append("message = %s")
        args.append(_cut(message, MESSAGE_MAX))
    if note is not None:
        sets.append("note = %s")
        args.append(_cut(note, NOTE_MAX))
    with get_conn() as conn:
        out = conn.execute(
            f"UPDATE tool_jobs SET {', '.join(sets)} WHERE id = %s AND ended_at = '' RETURNING *",
            (*args, job_id)).fetchone()
        conn.commit()
    return _row(out)


def hand_on(job_id: str) -> bool:
    """The call answered without its result: True when this update moved the
    job from calling to handed on. A stop or a cancel asked first wins."""
    with get_conn() as conn:
        out = conn.execute(
            "UPDATE tool_jobs SET state = %s, last_seen = %s "
            "WHERE id = %s AND state = %s AND asked = '' AND ended_at = '' RETURNING id",
            (HANDED_ON, now(), job_id, CALLING)).fetchone()
        conn.commit()
    return out is not None


def ask(job_id: str, asked: str, by: str = "", *, only_calling: bool = False) -> bool:
    """Ask a running job to stop (``ASK_STOP``, ``ASK_CANCEL``, or one of the
    platform's own asks):
    True when this update asked it. The first ask stays. ``only_calling``: a
    job already handed on is left alone (a reply's Stop)."""
    state_rule = " AND state = %s" if only_calling else ""
    args: tuple = (asked, by, job_id) + ((CALLING,) if only_calling else ())
    with get_conn() as conn:
        out = conn.execute(
            "UPDATE tool_jobs SET asked = %s, asked_by = %s "
            f"WHERE id = %s AND asked = '' AND ended_at = ''{state_rule} RETURNING id",
            args).fetchone()
        conn.commit()
    return out is not None


def renew_leases() -> int:
    """The boot: every running tool job heard from now, so a platform that
    was away a few minutes ends none whose session comes back."""
    with get_conn() as conn:
        n = conn.execute("UPDATE tool_jobs SET last_seen = %s WHERE ended_at = '' AND kind = %s",
                         (now(), KIND_TOOL)).rowcount
        conn.commit()
    return n


def end(job_id: str, state: str, *, answer: str = "", message: str | None = None) -> dict | None:
    """End a job once: the row as it is after this update, or None when the
    job is not there or another door ended it first."""
    if state not in END_STATES:
        raise ValueError(f"not an end state: {state}")
    stamp = now()
    sets = "state = %s, answer = %s, ended_at = %s, last_seen = %s"
    args: list = [state, _cut(answer, ANSWER_MAX), stamp, stamp]
    if message is not None:
        sets += ", message = %s"
        args.append(_cut(message, MESSAGE_MAX))
    with get_conn() as conn:
        out = conn.execute(
            f"UPDATE tool_jobs SET {sets} WHERE id = %s AND ended_at = '' RETURNING *",
            (*args, job_id)).fetchone()
        conn.commit()
    return _row(out)


def mark_counted(job_id: str) -> bool:
    """The count's guard: True for the one caller that set it. Set before
    the usage row is written, so a crash between the two leaves the fee in
    no figure rather than in two."""
    with get_conn() as conn:
        out = conn.execute(
            "UPDATE tool_jobs SET fee_counted = TRUE WHERE id = %s AND NOT fee_counted RETURNING id",
            (job_id,)).fetchone()
        conn.commit()
    return out is not None


def remove_for_chat(chat_id: str, *, conn=None) -> int:
    """A deleted chat's jobs go with it: the rows hold its person's words.
    Inside the chat delete's own transaction when ``conn`` is given. A job
    still running learns it at its next beat (the platform knows no such
    job) and stops its work."""
    return _remove("chat_id = %s", (chat_id,), conn)


def remove_for_person(sub: str, *, conn=None) -> int:
    """A deleted person's jobs and presses go with them, inside the person
    delete's own transaction when ``conn`` is given."""
    return _remove("person = %s OR presser = %s", (sub, sub), conn)


def _remove(rule: str, params: tuple, conn) -> int:
    if conn is not None:
        return conn.execute(f"DELETE FROM tool_jobs WHERE {rule}", params).rowcount
    with get_conn() as own:
        n = own.execute(f"DELETE FROM tool_jobs WHERE {rule}", params).rowcount
        own.commit()
    return n


def remove_ended_before(stamp: str, *, kind: str = "", today: str = "") -> int:
    """The sweep: rows that ended before ``stamp`` (of one ``kind``, or
    every kind), but for a row kept until ``today`` or later."""
    rule = " AND kind = %s" if kind else ""
    today = today or now()[:10]
    with get_conn() as conn:
        n = conn.execute(f"DELETE FROM tool_jobs WHERE ended_at <> '' AND ended_at < %s{rule} "
                         "AND (keep_until = '' OR keep_until < %s)",
                         (stamp, kind, today) if kind else (stamp, today)).rowcount
        conn.commit()
    return n


def keep(job_id: str, agent: str, ref: str, keep_until: str) -> bool:
    """Name a job's work for a later call (``ref``) and keep its row until
    ``keep_until``. The first job of the agent that claims a name keeps it:
    a later claim changes nothing. True when this one holds it."""
    with get_conn() as conn:
        try:
            row = conn.execute(
                "UPDATE tool_jobs SET ref = %s, keep_until = %s WHERE id = %s AND agent = %s AND ref = '' "
                "AND NOT EXISTS (SELECT 1 FROM tool_jobs WHERE agent = %s AND ref = %s) RETURNING id",
                (ref, keep_until, job_id, agent, agent, ref)).fetchone()
            conn.commit()
        except UniqueViolation:
            conn.rollback()
            return False
    return row is not None


def kept(agent: str, mcp: str, ref: str) -> dict | None:
    """The ended job of ``agent``'s tool ``mcp`` that holds the name ``ref``."""
    with get_conn() as conn:
        return _row(conn.execute(
            "SELECT * FROM tool_jobs WHERE agent = %s AND mcp = %s AND ref = %s AND ended_at <> ''",
            (agent, mcp, ref)).fetchone())
