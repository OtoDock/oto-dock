"""A press's job: an app's button whose call outlasts the press's wait.

The platform's own client holds the call (``services/apps/headless_exec``).
A press from a host that follows jobs (the dashboard's frame) whose call has
not answered after ``PRESS_WAIT_S`` answers ``running`` with a job; the
call goes on up to its tool's own limit, on a manager taken out of the pool,
and the job keeps the answer the press would have given for its presser to
read. A press nobody follows keeps today's answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets

from storage.mcp import tool_job_store as store

logger = logging.getLogger("otodock.tool_jobs")

#: How long a press waits for its call before it becomes a job.
PRESS_WAIT_S = 60.0
#: Press jobs that run outside the pool at once, on the install.
MAX_PRESS_JOBS = 4
#: How long a press job's answer is kept for its reader after its end.
KEEP_ANSWER_S = 600


def reserve() -> bool:
    """A slot for a followed press's long call: False past the bound (the
    press then keeps today's 60 s answer)."""
    from services.tool_jobs import jobs
    if len(jobs._press_running) + _reserved[0] >= MAX_PRESS_JOBS:
        return False
    _reserved[0] += 1
    return True


def release() -> None:
    _reserved[0] = max(0, _reserved[0] - 1)


_reserved = [0]


def running_for_flight(flight: str, presser: str) -> str:
    """The running job of the same press by the same presser, "" for none.
    Synchronous: the DB executor."""
    from services.tool_jobs import jobs
    for job_id in list(jobs._press_running):
        row = store.get(job_id)
        if row and not row["ended_at"] and row["flight"] == flight and row["presser"] == presser:
            return job_id
    return ""


def open_job(row: dict, action: dict, merged_args: dict, *, presser: str, flight: str,
             owner: dict | None) -> str:
    """The press's job row. Synchronous: the DB executor."""
    from services.tool_jobs import jobs
    job = store.create({
        "id": secrets.token_hex(16), "kind": store.KIND_PRESS, "agent": row.get("agent") or "",
        "mcp": str(action.get("mcp") or ""), "tool": str(action.get("tool") or ""),
        "title": str(action.get("label") or action.get("id") or ""), "app_id": row.get("id") or "",
        "action_id": str(action.get("id") or ""), "presser": presser, "flight": flight,
        "owner": owner or {}, "arguments": merged_args, "in_platform": True,
        "state": store.HANDED_ON,
    })
    jobs._press_running.add(job["id"])
    return job["id"]


def end_job(job_id: str, out: dict) -> None:
    """The press's answer, kept for its reader. Synchronous: the DB
    executor."""
    from services.tool_jobs import jobs
    # A press answers "done" with its result, as the job's row says it.
    state = store.DONE if out.get("status") == store.DONE else store.FAILED
    store.end(job_id, state, answer=json.dumps(out, default=str))
    jobs._press_running.discard(job_id)


def read(job_id: str, app_id: str, presser: str) -> dict | None:
    """What a press's job answers its presser: ``running``, or the press's
    own answer. None for anyone else's job, or a job past its keep.
    Synchronous: the DB executor."""
    job = store.get(job_id)
    if not job or job["kind"] != store.KIND_PRESS or job["app_id"] != app_id or job["presser"] != presser:
        return None
    if not job["ended_at"]:
        return {"status": "running", "job": job_id}
    if job["state"] == store.LOST:
        return {"status": "error", "reason": RESTARTED}
    try:
        return json.loads(job["answer"] or "{}")
    except ValueError:
        return {"status": "error", "reason": RESTARTED}


#: What a page reads of a press whose job the platform's restart ended.
RESTARTED = "The platform restarted before the tool answered. Check whether it was made before you press again."


async def call_or_hand_on(call: asyncio.Future, *, open_row) -> tuple[bool, str]:
    """Wait ``PRESS_WAIT_S`` for the press's call: ``(True, "")`` when it
    answered, else ``(False, job_id)`` with the job opened by ``open_row``
    (a callable on the DB executor)."""
    from storage.pg import run_db
    done, _ = await asyncio.wait({call}, timeout=PRESS_WAIT_S)
    if done:
        return True, ""
    job_id = await run_db(open_row)
    logger.info("App press became job %s after %ss", job_id[:8], int(PRESS_WAIT_S))
    return False, job_id

