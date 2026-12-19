"""A tool's own job: the platform's half of a long tool call.

A tool that knows its work can outlast its caller's wait opens a job at the
start of its call (the shared helper, ``mcps/_shared/tool_job.py``), beats
while the work runs, and either ends the job inside its call or hands the
work on: its call answers ``HANDED_ON`` and the same program goes on. Every
end goes through ``end``: the row, the index, the frame, the job's line in
the chat, the wake or the note. The job acts for the chat it was opened in,
as the session's own record says, never as the request says.

The rules, each with its one owner here:

- where a job opens and for whom: ``open_job``;
- what a job's pass reaches: ``judge`` (the session's own pass of the
  session that opened the job, and the job's key, which only the tool's
  program holds);
- who may cancel it: ``cancel_refusal`` (the chat's door, then the reply's
  Stop rule);
- how it ends, and who is told: ``end``;
- what keeps its session open: the index (``running_in``), read by
  ``core/session/background_leash.holds_session``;
- when the platform ends it: ``session_forgotten``, ``stop_session``,
  ``at_boot``, ``sweep``.

A Docker tool's job is the same job with no helper: the platform's door holds
its call (``services/containers/door_jobs.py``), beats it, hands it on and
ends it through these same functions. It has no key, its client lives in the
platform's process (``in_platform``), and once handed on it leaves the
session's index (``detach``): its work runs on the server, so no session holds
it and no session's end ends it.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from storage.mcp import tool_job_store as store

logger = logging.getLogger("otodock.tool_jobs")

#: The first line of every answer that hands a call's work on. The shared
#: helper carries the same text (a test holds the two equal); the price of a
#: tool's call reads it (``mcp_cost_engine.evaluate``).
HANDED_ON = "Still running as a job."

#: A job not heard from this long, while its session lives, ends lost.
LEASE_S = 300
#: A call hands its work on after this long at the latest, and always this
#: long before its caller stops waiting (the shared helper's ``MARGIN_S``).
HAND_ON_S = 150.0
HAND_ON_MARGIN_S = 30.0
#: How often the door beats a Docker tool's job (the helper's ``BEAT_EVERY_S``).
DOOR_BEAT_S = 10.0
#: Running jobs one session may hold at once.
MAX_RUNNING_PER_SESSION = 8
#: How long an ended row is kept.
KEEP_ENDED = timedelta(days=7)

# The kinds of session no job opens for: their caller sees no job and their
# session ends with the call.
_NO_JOB_KINDS = frozenset({"phone", "meeting", "app"})

# Why a job stopped without an answer (the chat's line and the agent's wake).
REASON_RESTART = "The platform restarted while it ran."
REASON_AWAY = "The computer went offline while it ran."
REASON_PROGRAM = "Its program stopped."
REASON_CEILING = "The two hour time limit expired."
REASON_NO_TOOL = "The agent no longer has this tool."
REASON_NO_PERSON = "Its person no longer has the agent."
REASON_TOOL = "The tool ended while it ran."
REASON_DOOR = "The platform stopped waiting for its answer."
# The platform's own asks and the reason each ends a job with.
_PLATFORM_ASKS = {store.ASK_CEILING: REASON_CEILING, store.ASK_NO_TOOL: REASON_NO_TOOL,
                  store.ASK_NO_PERSON: REASON_NO_PERSON}
# A job past its ceiling is given this long for its tool's own cancel, then
# the platform ends it whatever its tool says.
CEILING_GRACE_S = 60.0

# A paid job stopped while its provider made it (the tool's ``_settle``):
# the chat's line. Each sentence is written here alone, with the tool's
# word for what it makes.
STILL_MADE = "The {noun} was already created, so it is counted."
SAVED_IN_ASSETS = "It is saved in generated-assets."
SAVED = "It is saved."
COUNTED_NOTHING_SAVED = "The request was already sent to the provider, so it is counted. No {noun} was saved."
ASSETS = "generated-assets"
NOUN_ANY = "work"
_NOUN = re.compile(r"[a-z][a-z ]{0,19}")
_SETTLED = ("saved", "counted")
# A running job a stop or a cancel was asked of: no badge shows it.
STOPPING = "stopping"

# The index: a session's running tool jobs, mirrored from the store, read on
# the loop by the leash. A reply's Stop marks a job here before its row.
_index: dict[str, set[str]] = {}
_stop_marked: set[str] = set()
# A press's running jobs (``press.py``): the platform's own client holds
# their calls, so a planned stop waits for them.
_press_running: set[str] = set()
# A Docker tool's jobs handed on, by id, with the session that opened them:
# the door holds their calls, no session holds them.
_door_running: dict[str, str] = {}
# When a job's frame last went out (a beat's frame is bounded).
_last_frame: dict[str, float] = {}
_FRAME_STEP = 0.05
_FRAME_EVERY_S = 2.0


# ---------------------------------------------------------------------------
# The index
# ---------------------------------------------------------------------------

def running_in(session_id: str) -> frozenset[str]:
    """The ids of the session's running tool jobs (memory only)."""
    return frozenset(_index.get(session_id, ()))


def work_of(chat: dict) -> frozenset[str]:
    """A chat's running tool jobs: its person's work in the chat, as a
    background command is (the others wait, a manager is warned and may end
    it). Memory only."""
    return running_in(chat.get("session_id") or "")


def running_count() -> int:
    """Every running job the index knows, tool jobs, press jobs and the door's
    (a planned stop waits for them as for background work)."""
    return sum(len(ids) for ids in _index.values()) + len(_press_running) + len(_door_running)


def detach(row: dict) -> None:
    """A Docker tool's job handed on: out of its session's index, held by the
    door alone. On the loop."""
    sid = row.get("session_id") or ""
    jobs = _index.get(sid)
    if jobs is not None:
        jobs.discard(row["id"])
        if not jobs:
            _index.pop(sid, None)
    _stop_marked.discard(row["id"])
    _door_running[row["id"]] = sid


def _index_add(session_id: str, job_id: str) -> None:
    if session_id:
        _index.setdefault(session_id, set()).add(job_id)


def _index_drop(session_id: str, job_id: str) -> None:
    jobs = _index.get(session_id)
    if jobs is not None:
        jobs.discard(job_id)
        if not jobs:
            _index.pop(session_id, None)
    _stop_marked.discard(job_id)
    _door_running.pop(job_id, None)
    _last_frame.pop(job_id, None)


def _indexed() -> set[str]:
    return ({j for ids in _index.values() for j in ids} | set(_press_running) | set(_stop_marked)
            | set(_door_running))


def _forget_gone(seen: set[str], running: set[str]) -> None:
    """Drop the jobs indexed before the store was read whose rows are gone
    or ended (removed with their chat or their person). A job indexed after
    the read is not in ``seen``, so an open racing the sweep keeps its entry."""
    gone = seen - running
    if not gone:
        return
    for sid in list(_index):
        _index[sid] -= gone
        if not _index[sid]:
            _index.pop(sid, None)
    _press_running.difference_update(gone)
    _stop_marked.difference_update(gone)
    for job_id in gone:
        _door_running.pop(job_id, None)


def rebuild_index() -> int:
    """The index from the store's running tool jobs (the boot). Synchronous:
    the DB executor."""
    _index.clear()
    _stop_marked.clear()
    rows = store.running()
    for row in rows:
        # A door's job never outlives the boot (``at_boot``, ``in_platform``).
        if row["kind"] == store.KIND_TOOL and not row.get("door"):
            _index_add(row["session_id"], row["id"])
    return len(rows)


def reset_for_tests() -> None:
    _index.clear()
    _stop_marked.clear()
    _door_running.clear()
    _last_frame.clear()


# ---------------------------------------------------------------------------
# The open
# ---------------------------------------------------------------------------

def _hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _in_platform(session_id: str) -> bool:
    """The session's tool client lives in the platform's own process (Direct
    LLM): a restart of the platform ends it, so its job ends at the boot."""
    from core.layers.direct.layer import DirectLLMExecutionLayer
    from core.session.session_manager import find_layer_for_session
    return isinstance(find_layer_for_session(session_id), DirectLLMExecutionLayer)


def _owner_at_open(chat: dict, session_id: str, client_type: str, *, mcp: str) -> dict:
    """The fee's whole owner, as a fee of this session's would be written
    now (the platform's record, never the request's): written once at the
    open, so a later round of the chat or a gone session moves nothing. Its
    person is the one the same call answered in the turn would be booked to
    (``turn_holder.call_person``: who typed the turn, else the lane's typist),
    never the person the session runs as; it counts in their limit unless
    the tool runs on their own account (``pump_rows.fee_owner``)."""
    from core.events.pump_rows import (
        _stored_binding,
        fee_owner,
        tool_account,
        usage_owner,
        usage_scope,
    )
    from core.session import session_kind
    from core.session.turn_holder import call_person
    from core.session.visibility import runs_as_chat
    from services.engines import subscription_pool
    source_type = session_kind.driver_source_type(client_type or None, chat, as_chat=runs_as_chat(chat or {}))
    payer = subscription_pool.bound_attribution(session_id)[1]
    if payer is None:
        payer = (_stored_binding(session_id) or {}).get("user_sub") or ""
    owner = usage_owner(chat, chat.get("id") or "", scope=usage_scope(chat, source_type, session_id),
                        source_type=source_type, payer=payer)
    return fee_owner(owner, person=call_person(chat.get("id") or "", session_id),
                     account=tool_account(session_id, mcp))


def _who(chat: dict, session_id: str) -> tuple[str, str, str, str]:
    """The person the job acts for and their name, and for a run of no
    person who set it up, as the Stop rule's holder reads a session."""
    from core.session import turn_holder
    h = turn_holder.holder_of(chat, turn_holder.Live(session_id, None, False, None))
    return h.sub, h.name, h.by, h.by_name


def no_job_reason(u, chat: dict | None, mcp: str, arguments: object) -> str:
    """Why no job opens for this session's call, "" when one may. The tool
    then works inside its call. Synchronous: the DB executor."""
    from core.session.session_state import get_session_client_type
    from storage.mcp import mcp_store
    if not u.session_id or not u.agent:
        return "not a session"
    if getattr(u, "is_external", False):
        return "an outside person's session"
    if get_session_client_type(u.session_id) in _NO_JOB_KINDS:
        return "a session whose caller sees no job"
    if not chat:
        return "a session with no chat"
    if (chat.get("agent") or "") != u.agent:
        return "a session of another agent"
    if mcp not in mcp_store.get_manager_enabled_mcps(u.agent):
        return "a tool the agent does not have"
    if len(json.dumps(arguments if isinstance(arguments, dict) else {}, default=str)) > store.ARGUMENTS_MAX:
        return "arguments too large"
    if store.count_running_for_limit(u.session_id, chat.get("id") or "") >= MAX_RUNNING_PER_SESSION:
        return "too many running jobs"
    return ""


def hand_on_after(wait_s: float) -> float:
    """When a call hands its work on, from its start: at ``HAND_ON_S`` at the
    latest, and ``HAND_ON_MARGIN_S`` before its caller stops waiting (the
    shared helper's ``hand_on_at``)."""
    return min(max(1.0, float(wait_s) - HAND_ON_MARGIN_S), HAND_ON_S)


def open_job(u, *, mcp: str, tool: str, title: str, arguments: object, door: bool = False) -> dict:
    """Open a tool's own job for the session ``u`` speaks for: ``{"job",
    "key", "wait_s"}``, or ``{"job": "", "wait_s"}`` where none opens. The
    job's person, maker, cap, chat and the fee's owner are the platform's
    record of the session; the tool's name and arguments are the tool's
    word. ``door``: a Docker tool's call the door holds, which gets no key
    and whose client lives in the platform's process. Synchronous: the DB
    executor."""
    from auth.providers import work_cap
    from core.session.session_state import get_session_client_type, get_session_security
    from services.mcp.mcp_session_config import tool_wait_s
    from storage import database as task_store
    wait_s = tool_wait_s(mcp)
    chat = task_store.get_chat_by_session(u.session_id) if u.session_id else None
    why = no_job_reason(u, chat, mcp, arguments)
    if why:
        logger.info("No job opens for %s/%s in session %s: %s", mcp, tool, (u.session_id or "")[:8], why)
        return {"job": "", "wait_s": wait_s}
    assert chat is not None
    client_type = get_session_client_type(u.session_id)
    person, person_name, by, by_name = _who(chat, u.session_id)
    ctx = get_session_security(u.session_id)
    key = "" if door else secrets.token_hex(32)
    row = store.create({
        "id": secrets.token_hex(16), "kind": store.KIND_TOOL, "agent": u.agent, "mcp": mcp,
        "tool": tool, "title": title, "chat_id": chat.get("id") or "", "session_id": u.session_id,
        "machine_id": getattr(getattr(ctx, "placement", None), "machine_id", "") or "",
        "in_platform": door or _in_platform(u.session_id), "door": door,
        "person": person, "person_name": person_name,
        "set_up_by": by, "set_up_by_name": by_name, "cap": work_cap(u, u.agent),
        "key_hash": _hash(key) if key else "",
        "owner": _owner_at_open(chat, u.session_id, client_type, mcp=mcp),
        "arguments": arguments if isinstance(arguments, dict) else {},
    })
    _index_add(u.session_id, row["id"])
    logger.info("Tool job %s opened: %s/%s, session %s, chat %s", row["id"][:8], mcp, tool,
                u.session_id[:8], (chat.get("id") or "")[:8])
    return {"job": row["id"], "key": key, "wait_s": wait_s}


# ---------------------------------------------------------------------------
# The job's pass
# ---------------------------------------------------------------------------

NOT_FOUND = "not found"
ENDED = "ended"


def judge(job: dict | None, u, key: str) -> str:
    """Whether the caller holds this job's pass: the pass of the session
    that opened it (its token's ``sid`` and agent, already found live by the
    middleware) and the job's key. "" when it does, ``NOT_FOUND`` for anyone
    else, ``ENDED`` for a job that ended. Answers no rights: ``rights_lost``
    does. Synchronous, no read."""
    if not job or not u.session_id or not key:
        return NOT_FOUND
    if u.session_id != job["session_id"] or u.agent != job["agent"]:
        return NOT_FOUND
    if not job["key_hash"] or not hmac.compare_digest(_hash(key), job["key_hash"]):
        return NOT_FOUND
    if job["ended_at"]:
        return ENDED
    return ""


def rights_lost(job: dict) -> str:
    """Why the job may no longer run, "" while it may: the agent no longer
    has the tool (``ASK_NO_TOOL``), or the person no longer holds the agent
    (``ASK_NO_PERSON``). Asked again at every sign of life. Synchronous: the
    DB executor."""
    from auth import roles
    from auth.providers import effective_role_of
    from storage.mcp import mcp_store
    if job["mcp"] not in mcp_store.get_manager_enabled_mcps(job["agent"]):
        return store.ASK_NO_TOOL
    if job["person"] and effective_role_of(job["person"], job["agent"]) == roles.NO_ACCESS:
        return store.ASK_NO_PERSON
    return ""


def _go(row: dict | None) -> dict:
    """A job's answer to its tool: go on, or stop, why, and the sentence a
    call that has not answered yet answers its agent with."""
    if row is None:
        return {"go": False, "why": ENDED, "say": "The platform ended this job."}
    asked = row.get("asked") or ""
    if not asked and row["id"] in _stop_marked and row["state"] == store.CALLING:
        asked = store.ASK_STOP
    if row.get("ended_at"):
        return {"go": False, "why": ENDED, "say": _say(row, asked)}
    if not asked:
        return {"go": True, "why": ""}
    why = ENDED if asked in _PLATFORM_ASKS else asked
    return {"go": False, "why": why, "say": _say(row, asked)}


def _say(row: dict, asked: str) -> str:
    """Who stopped the job, in one sentence, so the agent does not call
    again for it: the person's own name for a cancel."""
    if asked == store.ASK_CANCEL or row.get("state") == store.CANCELLED:
        name = _name_of(row["asked_by"], row["agent"]) if row.get("asked_by") else ""
        return f"{name or 'Someone'} cancelled this job. Do not make it again."
    if asked == store.ASK_STOP or row.get("state") == store.STOPPED:
        return "This job was stopped with the reply."
    reason = _PLATFORM_ASKS.get(asked) or (row.get("message") or "" if row.get("state") == store.LOST else "")
    return f"The platform ended this job. {reason}".strip()


def stop_answer(job: dict) -> dict:
    """The answer to a tool whose job has ended. Synchronous: the DB
    executor (a cancel's name is read)."""
    return _go(job)


def beat(job: dict, *, fraction: float | None = None, message: str | None = None,
         note: str | None = None) -> dict:
    """A sign of life from the job's tool, with what it says. A job whose
    rights were lost is asked to end, with its cause. Synchronous: the DB
    executor."""
    cause = rights_lost(job)
    if cause:
        store.ask(job["id"], cause, "", only_calling=False)
        return _go(store.get(job["id"]))
    return _go(store.beat(job["id"], fraction=fraction, message=message, note=note))


def hand_on(job: dict) -> dict:
    """The call answered without its result: the job runs on. A stop or a
    cancel asked first wins (``{"go": false}``). Synchronous: the DB
    executor."""
    if job["id"] in _stop_marked or not store.hand_on(job["id"]):
        if job["id"] in _stop_marked:
            store.ask(job["id"], store.ASK_STOP, job.get("person") or "", only_calling=True)
        return _go(store.get(job["id"]))
    return {"go": True, "why": ""}


# ---------------------------------------------------------------------------
# The stops the platform asks
# ---------------------------------------------------------------------------

def stop_session(session_id: str) -> None:
    """A reply's Stop on ``session_id``: its jobs not yet handed on are asked
    to stop. On the loop before its caller awaits anything: marked in memory
    at once, the rows after."""
    ids = list(running_in(session_id))
    if not ids:
        return
    _stop_marked.update(ids)
    with _no_loop():
        from core.background import spawn
        spawn(_write_stops(ids), name=f"stop-{session_id[:8]}", owner="tool_jobs")


async def _write_stops(ids: list[str]) -> None:
    from storage.pg import run_db
    for job_id in ids:
        if await run_db(store.ask, job_id, store.ASK_STOP, "", only_calling=True):
            await frame_asked(job_id)


class _no_loop:
    """Suppress the RuntimeError of a caller with no running loop (a test
    that calls a synchronous door alone)."""

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        return kind is RuntimeError


def session_forgotten(session_id: str) -> None:
    """The session's close forgot it (``session_state.forget_gathered``): its
    running jobs leave the index now, and end lost, each with its line and
    its wake. Only the jobs opened before this close: a start of the same id
    after it keeps its own. Synchronous, on the loop."""
    ids = list(running_in(session_id))
    if not ids:
        return
    closed_at = store.now()
    for job_id in ids:
        _index_drop(session_id, job_id)
    with _no_loop():
        from core.background import spawn
        spawn(_end_forgotten(session_id, ids, closed_at), name=f"forgotten-{session_id[:8]}",
              owner="tool_jobs")


async def _end_forgotten(session_id: str, ids: list[str], closed_at: str) -> None:
    from storage.pg import run_db
    for job_id in ids:
        row = await run_db(store.get, job_id)
        # A door's job runs on the server: its call hands on when its
        # engine hangs up, and no session's end ends it.
        if row and not row["ended_at"] and row["created_at"] <= closed_at and not row.get("door"):
            reason = await run_db(_reason_of_close, row)
            await end(row, store.LOST, reason=reason)


def _reason_of_close(row: dict) -> str:
    """Why a job ended without its tool, at its session's close, its lease
    or its backstop: its computer stopped answering, else its program
    stopped. Synchronous: the DB executor."""
    from services.remote import away_day
    if row.get("machine_id") and away_day.away(row["machine_id"]) is not None:
        return REASON_AWAY
    return REASON_PROGRAM


# ---------------------------------------------------------------------------
# The end
# ---------------------------------------------------------------------------

def _line(row: dict, state: str, reason: str, by_name: str) -> str:
    """The job's own line in its chat, "" where none is written."""
    title = row.get("title") or row.get("tool") or "tool"
    if state == store.DONE:
        return f"The job {title} finished."
    if state == store.FAILED:
        return f"The job {title} failed."
    if state == store.LOST:
        return f"The job {title} stopped without an answer. {reason}".strip()
    if state == store.CANCELLED:
        return f"{by_name or 'Someone'} cancelled the job {title}."
    if state == store.STOPPED:
        return f"The job {title} was stopped."
    return ""


def _noun_of(noun: str) -> str:
    """The tool's word for what it makes, as a line may carry it."""
    noun = (noun or "").strip().lower()
    return noun if _NOUN.fullmatch(noun) else NOUN_ANY


def settled_sentences(settled: str, noun: str, saved_in: str) -> str:
    """What a settled job's line says of its work: saved, or counted with
    nothing saved. "" for a job its provider never started."""
    noun = _noun_of(noun)
    if settled == "saved":
        return f"{STILL_MADE.format(noun=noun)} {SAVED_IN_ASSETS if saved_in == ASSETS else SAVED}"
    if settled == "counted":
        return COUNTED_NOTHING_SAVED.format(noun=noun)
    return ""


def _settled_line(row: dict, state: str, reason: str, by_name: str, said: str) -> str:
    """A settled job's line: who stopped it, then what was counted and saved."""
    title = row.get("title") or row.get("tool") or "tool"
    if state == store.LOST:
        return f"The job {title} was ended. {reason} {said}".replace("  ", " ").strip()
    head = _line(row, state, reason, by_name)
    return f"{head} {said}".strip()


def _wake_text(row: dict, state: str, reason: str, answer: str) -> str:
    title = row.get("title") or row.get("tool") or "tool"
    if state == store.DONE:
        head = f"The job {title} you started has finished."
    elif state == store.FAILED:
        head = f"The job {title} you started failed."
    else:
        head = f"The job {title} stopped without an answer. {reason}".strip()
        note = row.get("note") or ""
        return f"{head}\n{note}".strip()
    return f"{head}\n{answer}".strip()


def _note_text(row: dict, state: str, by_name: str, said: str = "", shown: str = "") -> str:
    """The note the next message carries. A settled job's says what was
    counted and saved, and what the tool said of it (``shown``: the saved
    file, or with nothing saved the tool's own note on how to collect it)."""
    head = _line(row, store.CANCELLED if state == store.CANCELLED else store.STOPPED, "", by_name)
    if said:
        head += f" {said}"
    elif state == store.CANCELLED:
        head += " Do not wait for its result."
    return f"{head}\n{shown}".strip()


async def end(row: dict, state: str, *, answer: str = "", reason: str = "", by_name: str = "",
              in_call: bool = False, wakes: bool = True, offer: bool = True, asked: str = "",
              made: bool = False, settled: str = "", noun: str = "", saved_in: str = "") -> dict | None:
    """End a job once, and tell its chat. In this order: the row, the index,
    the frame, the job's line, the count, the wake or the note stored, the
    wake's offer spawned, so the tool's own post never waits behind a
    session's start and a failed line or wake skips no count. ``in_call``:
    the call answered with its result, so the chat hears nothing more.
    ``wakes`` False: no wake (a restore, a day's downtime). ``offer`` False:
    the wake is stored and the boot's own redelivery offers it after the
    settle. ``made``: the tool says its work was made or billed, the one
    way a job that did not end done is counted (the row's own mark, which
    the provider's word set, counts too). ``asked``: the stop or cancel its
    caller read, which tells the chat as the row's own ask does (a Stop marked
    before its ask was written). ``settled``: a job its tool settled after a
    stop (``saved``, ``counted``, ``none``): its line says who stopped it and
    what was counted and saved, and it wakes nobody but for a job the platform
    asked to end, whose agent is woken with the reason. Answers the ended row,
    None when another door ended it first."""
    from storage.pg import run_db
    answer = _bounded(answer)       # the line and the wake carry it as the row keeps it
    ended = await run_db(store.end, row["id"], state, answer=answer, message=reason or None)
    if ended is None:
        return None
    _index_drop(ended["session_id"], ended["id"])
    _frame(ended)
    said = settled_sentences(settled, noun, saved_in) if settled in _SETTLED else ""
    told = not in_call and (ended["state"] != store.STOPPED or bool(ended.get("asked") or asked) or bool(said))
    if told and ended["chat_id"]:
        # A chat being deleted hears nothing: its session's close ends the
        # job before the rows go.
        from core.events import input_queue
        told = not input_queue.deleting(ended["chat_id"])
    # With nothing saved, what the tool said of collecting it (its note).
    shown = _bounded(answer if settled == "saved" else (ended.get("note") or answer)) if said else ""
    line = (_settled_line(ended, state, reason, by_name, said) if said else _line(ended, state, reason, by_name)
            ) if told else ""
    if line:
        await _write_line(ended, line, shown if said else (answer if state in (store.DONE, store.FAILED) else ""))
    if not in_call and (state == store.DONE or ((made or ended.get("made")) and state != store.FAILED)):
        await count(ended)
    if told and ended["chat_id"]:
        try:
            if (said or settled) and state != store.LOST:
                await _note_agent(ended, _note_text(ended, state, by_name, said, shown))
            else:
                # A job the platform asked to end wakes its agent with the
                # reason, settled by its tool or not.
                text = f"{_settled_line(ended, state, reason, by_name, said)}\n{shown}".strip() if said else ""
                await _tell_agent(ended, state, reason, answer, by_name, wakes=wakes, offer=offer, text=text)
        except Exception:
            logger.exception("Tool job %s: its wake could not be stored", ended["id"][:8])
    logger.info("Tool job %s ended %s%s", ended["id"][:8], state, f" ({reason})" if reason else "")
    return ended


def fee_of_job(row: dict, answer: str):
    """The fee of a job's work, priced from ``answer`` as the call's own answer
    would be (``tool_fees.fee_of``), None for a tool or an answer with no
    price. The one price read of a job."""
    from core.events import tool_fees
    args = row.get("arguments") if isinstance(row.get("arguments"), dict) else {}
    return tool_fees.fee_of(f"mcp__{row['mcp']}__{row['tool']}", args, answer)


async def count(row: dict, answer: str | None = None) -> bool:
    """The job's fee, at most once, on the owner written at its open: priced
    from its work's answer (``answer``, else the row's) as the call's own
    answer would be, and written by the between-turns writer. Its callers
    decide that the work was made (``end``, ``collected``); a failed job's
    answer has no price; a press's job is counted by its press.
    The guard is set before the row is written: a crash between the two
    leaves the fee in no figure, never in two. True when it counted."""
    from core.events import fees_between_turns
    from storage.pg import run_db
    if row["kind"] != store.KIND_TOOL or not row.get("chat_id") or row["state"] == store.FAILED:
        return False
    fee = fee_of_job(row, (row.get("answer") or "") if answer is None else answer)
    if fee is None or not await run_db(store.mark_counted, row["id"]):
        return False
    try:
        await fees_between_turns.count(row["chat_id"], fee, row.get("owner") or {})
    except Exception:
        logger.exception("Tool job %s: its fee could not be written", row["id"][:8])
    return True


_COLLECTABLE = (store.LOST, store.CANCELLED, store.STOPPED)


async def collected(job: dict, answer: str) -> bool:
    """The work of an ended job that was not counted (lost, cancelled,
    stopped), collected later by its tool: its fee, once, as at its end."""
    # A door's job has no later road: its door counted what it received.
    if not job["ended_at"] or job["state"] not in _COLLECTABLE or job.get("fee_counted") or job.get("door"):
        return False
    return await count(job, answer)


def _frame(row: dict, *, line: str = "", answer: str = "") -> None:
    """The job's state to its chat's viewers (the badge); with ``line``, the
    end's line and the tool's answer too, which an open chat shows as the
    row it now holds."""
    if not row.get("chat_id"):
        return
    from core.session.state.pump_bridge import _push_to_chat
    _push_to_chat(row["chat_id"], {**frame_of(row), "line": line, "answer": answer} if line else frame_of(row))


def frame_of(row: dict) -> dict:
    from ws import wire_events as wire
    return {
        "type": wire.TOOL_JOB, "chat_id": row.get("chat_id") or "", "job_id": row["id"],
        "title": row.get("title") or "",
        "state": STOPPING if row.get("asked") and row["state"] in store.RUNNING_STATES else row["state"],
        "fraction": row.get("fraction"), "message": row.get("message") or "",
        "person": row.get("person") or "", "set_up_by": row.get("set_up_by") or "",
    }


async def _write_line(row: dict, line: str, answer: str) -> None:
    """The job's own row in its chat, before any wake: the chat says what
    was made even where the wake is dropped."""
    from core.events import chat_writer
    from storage import database as task_store
    from ws import wire_events as wire
    # The row's data is the event itself, ``type`` included, as history
    # rebuilds a stored frame into its block.
    data = json.dumps({"type": wire.TOOL_JOB, "job_id": row["id"], "title": row.get("title") or "",
                       "state": row["state"], "line": line, "answer": answer})
    try:
        await chat_writer.submit(row["chat_id"], functools.partial(
            task_store.add_chat_message, row["chat_id"], "event", line,
            event_type=wire.TOOL_JOB, event_data=data), label="tool_job_line")
    except Exception:
        logger.exception("Tool job %s: its line could not be written", row["id"][:8])
        return
    _frame(row, line=line, answer=answer)


async def _note_agent(row: dict, text: str) -> None:
    """A note the chat's next message carries; it starts no turn."""
    from services.scheduler import delivery
    await delivery.store_job_result(row["chat_id"], text, person=row.get("person") or "",
                                    by=row.get("set_up_by") or "", cap=row.get("cap") or "", wake=False)


def _bounded(text: str) -> str:
    """A tool's words as a line or a note carries them: as long as the row
    keeps its answer."""
    return (text or "")[:store.ANSWER_MAX]


async def _tell_agent(row: dict, state: str, reason: str, answer: str, by_name: str, *,
                      wakes: bool, offer: bool = True, text: str = "") -> None:
    from services.scheduler import delivery
    if state in (store.CANCELLED, store.STOPPED):
        await _note_agent(row, _note_text(row, state, by_name))
        return
    if not wakes:
        return
    await delivery.store_job_result(row["chat_id"], text or _wake_text(row, state, reason, answer),
                                    person=row.get("person") or "", by=row.get("set_up_by") or "",
                                    cap=row.get("cap") or "", wake=True, offer=offer)


async def finish(job: dict, *, outcome: str, answer: str, answered_in_call: bool,
                 made: bool = False, settled: str = "", noun: str = "", saved_in: str = "") -> dict | None:
    """The tool's own end. A Stop or a cancel that reached the job before it
    makes the job the one that tells (and counts, when its work was made),
    whatever the tool says about its call. A job the platform asked to end
    ends lost with that ask's own reason."""
    asked = job.get("asked") or ("stop" if job["id"] in _stop_marked else "")
    states = {"done": store.DONE, "failed": store.FAILED, "cancelled": store.CANCELLED,
              "stopped": store.STOPPED}
    state = states.get(outcome, store.FAILED)
    if settled and state in (store.DONE, store.FAILED):
        # A job its tool settled after a stop never ends done: it wakes nobody.
        state = store.STOPPED
    if asked == store.ASK_CANCEL and state in (store.STOPPED, store.CANCELLED):
        state = store.CANCELLED
    elif asked == store.ASK_STOP and state in (store.CANCELLED, store.STOPPED):
        state = store.STOPPED
    elif asked in _PLATFORM_ASKS and state not in (store.DONE, store.FAILED):
        state = store.LOST
    # Only a Stop cuts the call's own answer. After any other ask the work
    # never heard, a call that answered its result in its call counts it.
    in_call = answered_in_call and asked != store.ASK_STOP and job["state"] == store.CALLING
    by_name = ""
    if state == store.CANCELLED and job.get("asked_by"):
        by_name = _name_of(job["asked_by"], job["agent"])
    reason = _PLATFORM_ASKS.get(asked, "") if state == store.LOST else ""
    return await end(job, state, answer=answer, reason=reason, by_name=by_name, in_call=in_call and not settled,
                     asked=asked, made=made, settled=settled, noun=noun, saved_in=saved_in)


def priced_arguments(row: dict) -> dict:
    """What a kept record answers of its call's arguments: those the tool's
    price rules read, as the price reads them (``mcp_cost_engine.kept``), so
    no person's words leave the row."""
    from services.mcp import mcp_cost_engine, mcp_registry
    manifest = mcp_registry.get_all_manifests().get(row.get("mcp") or "")
    if manifest is None or manifest.costs is None:
        return {}
    held = mcp_cost_engine.kept(row.get("tool") or "", row.get("arguments") or {}, manifest.costs)
    return {key: list(value) if isinstance(value, range) else value for key, value in held.items()}


async def made_word(job: dict) -> bool:
    """The provider's word that it had started a stopped job's work: the
    job is counted at once, and its row keeps the mark for every later end.
    A word on a job that already ended follows the late end's rule
    (``collected``): a job its call or its end already counted is never
    counted again. True when this counted it."""
    from storage.pg import run_db
    if job["ended_at"]:
        return await collected(job, job.get("answer") or "")
    row = await run_db(store.mark_made, job["id"])
    return await count(row) if row is not None else False


async def frame_asked(job_id: str) -> None:
    """A job asked to stop leaves its chat's badge at the ask (its line
    tells the rest)."""
    from storage.pg import run_db
    row = await run_db(store.get, job_id)
    if row is not None and not row["ended_at"]:
        _frame(row)


def _frame_if_moved(before: dict, after: dict | None) -> None:
    """A beat's frame: when the fraction moves enough or the message changes,
    at most every ``_FRAME_EVERY_S``, and the first one always."""
    if after is None or not after.get("chat_id"):
        return
    now = time.monotonic()
    moved = (after.get("message") or "") != (before.get("message") or "") or abs(
        (after.get("fraction") or 0.0) - (before.get("fraction") or 0.0)) >= _FRAME_STEP
    if after["id"] not in _last_frame or (moved and now - _last_frame[after["id"]] >= _FRAME_EVERY_S):
        _last_frame[after["id"]] = now
        _frame(after)


async def beat_shown(job: dict, *, fraction: float | None = None, message: str | None = None,
                     note: str | None = None) -> dict:
    """A beat (``beat``) and its frame to the chat's viewers: the one way a
    tool's helper and the door beat a job."""
    from storage.pg import run_db
    out = await run_db(lambda: beat(job, fraction=fraction, message=message, note=note))
    if out.get("go"):
        _frame_if_moved(job, await run_db(store.get, job["id"]))
    else:
        await frame_asked(job["id"])
    return out


async def hand_on_shown(job: dict) -> dict:
    """The hand-on (``hand_on``) and its frame: the one way a tool's helper
    and the door hand a call on."""
    from storage.pg import run_db
    out = await run_db(hand_on, job)
    if out.get("go"):
        row = await run_db(store.get, job["id"])
        if row is not None:
            _frame(row)
    else:
        await frame_asked(job["id"])
    return out


def _name_of(sub: str, agent: str) -> str:
    from core.session import turn_holder
    return turn_holder._name(sub, agent)


# ---------------------------------------------------------------------------
# The save's identity
# ---------------------------------------------------------------------------

#: Why a job's save has nobody to save as (``wake_context``).
SAVE_NO_AGENT = "no_agent"      # its person, or the maker of a run of no person, no longer has the agent
SAVE_SHARED = "shared"          # a Shared-only agent's shared chat, its person below the editor role
SAVE_REMOVED = "removed"        # the job's chat is gone


async def wake_context(row: dict, chat: dict | None):
    """Who a Docker tool's job saves its file as when it answers after its
    hand-on: the person its wake will run as, read now
    (``delivery_identity.wake_role`` of the record its wake is stored with),
    in the context a wake builds for them, at the platform's own placement.
    ``(context, "")``, or ``(None, why)`` when nobody may save: one of
    ``SAVE_NO_AGENT``, ``SAVE_SHARED``, ``SAVE_REMOVED``. A job whose chat is
    gone has no wake, so it has nobody."""
    from auth import roles
    from core.config.task_config_builder import build_delivery_security_context
    from services.scheduler import delivery
    from services.scheduler.delivery_identity import wake_role
    from storage.pg import run_db
    if row.get("chat_id") and chat is None:
        return None, SAVE_REMOVED
    record = delivery.job_wake_record(row.get("person") or "", row.get("set_up_by") or "",
                                      row.get("cap") or "")
    wake = await run_db(wake_role, record, chat or {"agent": row["agent"]})
    if wake.refused:
        shared = bool(wake.standing) and wake.standing != roles.NO_ACCESS
        return None, SAVE_SHARED if shared else SAVE_NO_AGENT
    if not wake.role:
        return None, SAVE_NO_AGENT
    ctx = await build_delivery_security_context(
        row["agent"], user_sub=wake.person or None, role=wake.role, target="",
        role_cap=row.get("cap") or "", agents_work=wake.agents_work)
    return ctx, ""


# ---------------------------------------------------------------------------
# The cancel
# ---------------------------------------------------------------------------

def cancel_refusal(job: dict, chat: dict | None, u) -> tuple[int, str]:
    """Whether ``u`` may cancel ``job``: the chat's door first (anyone who
    may not open the job's chat finds nothing, ``can_access_chat``), then the
    reply's Stop rule (the job's person, the person who set up a run of no
    person, a manager of the agent, ``turn_holder.stop_refusal``). ``(0, "")``
    when they may. Synchronous: the DB executor."""
    from core.session import turn_holder
    from core.session.visibility import can_access_chat, role_on
    if not chat or not can_access_chat(u, chat):
        return 404, "Not found"
    h = turn_holder.Holder(job.get("person") or "", job.get("person_name") or "",
                           job.get("set_up_by") or "", False, job.get("set_up_by_name") or "")
    if not turn_holder.stop_refusal(h, u.acting_sub or "", role_on(u, chat.get("agent") or "")):
        return 0, ""
    if h.sub:
        return 403, f"Only {h.name} or a manager of this agent can cancel this job."
    if h.by:
        return 403, f"Only {h.by_name} or a manager of this agent can cancel it."
    return 403, "Only a manager of this agent can cancel it."


def ask_cancel(job: dict, sub: str) -> bool:
    """The cancel asked of a running job: its tool reads it at its next
    beat. Synchronous: the DB executor."""
    return store.ask(job["id"], store.ASK_CANCEL, sub)


# ---------------------------------------------------------------------------
# The boot and the sweep
# ---------------------------------------------------------------------------

async def at_boot() -> int:
    """The boot: a job whose tool's client lived in the platform's own
    process ends lost (it can never be taken back), and after a restore or
    a day's downtime every running job ends lost with no wake. Every other
    job keeps running: its session's forgetting or the sweep ends it."""
    from services.infra import platform_marks
    from storage.pg import run_db
    rows = await run_db(store.running)
    boot = platform_marks.boot()
    # A restore, or a downtime past its day on a database that carries the
    # marks (decision 55): what waited is not sent. An unmarked database is
    # an older release's and sets nothing aside.
    gone = boot.restored or (boot.stamped and not boot.catches_up)
    ended = 0
    for row in rows:
        if gone:
            ended += await end(row, store.LOST, reason=REASON_RESTART, wakes=False) is not None
        elif row["kind"] == store.KIND_PRESS or row.get("in_platform"):
            ended += await end(row, store.LOST, reason=REASON_RESTART, offer=False) is not None
    # Every job left starts its lease again: a platform that was away a few
    # minutes ends none whose session and tool come back.
    await run_db(store.renew_leases)
    await run_db(rebuild_index)
    return ended


def _kept(session_id: str) -> bool:
    """The session lives, or its context is kept (a computer's session not
    signed in again since a restart): a job of it is not ended by the
    backstop."""
    from core.session.session_state import get_session_security
    from core.session.state.liveness import session_is_live
    return session_is_live(session_id) or get_session_security(session_id) is not None


async def sweep(now: float | None = None) -> int:
    """Every minute: the ceiling, the lease of a job whose session lives,
    the backstop for a job whose session is neither live nor kept, and the
    removal of rows ended a week ago."""
    import config
    from storage.pg import run_db
    stamp = now if now is not None else time.time()
    seen = _indexed()
    rows = await run_db(store.running)
    _forget_gone(seen, {r["id"] for r in rows})
    ended = 0
    for row in rows:
        if row["kind"] != store.KIND_TOOL:
            continue
        age = stamp - _epoch(row["created_at"])
        quiet = stamp - _epoch(row["last_seen"])
        ceiling = float(config.BACKGROUND_WORK_CEILING_S)
        # A door's job is heard through its door's beats alone: its session
        # may end while it runs.
        door = bool(row.get("door"))
        if age > ceiling:
            if not row.get("asked") and await run_db(store.ask, row["id"], store.ASK_CEILING, ""):
                await frame_asked(row["id"])
            # Beats or not: past a short grace for its tool's own cancel.
            gone = not door and not _kept(row["session_id"])
            if quiet > LEASE_S or gone or age > ceiling + CEILING_GRACE_S:
                ended += await end(row, store.LOST, reason=REASON_CEILING) is not None
            continue
        if door:
            if quiet > LEASE_S:
                ended += await end(row, store.LOST, reason=REASON_DOOR) is not None
            continue
        if not _kept(row["session_id"]) or (quiet > LEASE_S and _live(row["session_id"])):
            ended += await end(row, store.LOST, reason=await run_db(_reason_of_close, row)) is not None
    cutoff = (datetime.fromtimestamp(stamp, timezone.utc) - KEEP_ENDED).isoformat()
    today = datetime.fromtimestamp(stamp, timezone.utc).date().isoformat()
    await run_db(lambda: store.remove_ended_before(cutoff, today=today))
    from services.tool_jobs.press import KEEP_ANSWER_S
    press_cutoff = (datetime.fromtimestamp(stamp, timezone.utc) - timedelta(seconds=KEEP_ANSWER_S)).isoformat()
    await run_db(store.remove_ended_before, press_cutoff, kind=store.KIND_PRESS)
    return ended


def _live(session_id: str) -> bool:
    from core.session.state.liveness import session_is_live
    return session_is_live(session_id)


def _epoch(stamp: str) -> float:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError):
        return 0.0
