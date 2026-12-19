"""Tool jobs over HTTP (``services/tool_jobs``).

A tool's routes sit under ``/v1/agents/{agent}/`` with the session's own
pass: the open; and, with the job's key besides (``X-Tool-Job-Key``), the
beat, the hand-on and the end. A person's routes: a chat's running jobs
(the status bar's badge after a reload) and the cancel. The key is never
logged, and a job of another session or agent answers like no job at all.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from auth.providers import UserContext, get_current_user, require_auth
from services.tool_jobs import jobs
from storage.mcp import tool_job_store as store
from storage.pg import run_db

logger = logging.getLogger("otodock.tool_jobs")

router = APIRouter()

KEY_HEADER = "X-Tool-Job-Key"
# The longest a tool keeps a job's row for a later call (a draft keeps fourteen days).
KEEP_AT_MOST_DAYS = 31


class OpenBody(BaseModel):
    mcp: str = Field(min_length=1, max_length=200)
    tool: str = Field(min_length=1, max_length=200)
    title: str = ""
    arguments: dict = Field(default_factory=dict)


class BeatBody(BaseModel):
    fraction: float | None = None
    message: str | None = None
    note: str | None = None
    #: The provider had started a stopped job's work: it is counted now.
    made: bool = False


class FinishBody(BaseModel):
    outcome: str = Field(pattern="^(done|failed|cancelled|stopped)$")
    answer: str = ""
    answered_in_call: bool = False
    #: The work's result came back, or its vendor made or billed it.
    made: bool = False
    #: A job its tool settled after a stop (``saved``, ``counted``, ``none``),
    #: what its work makes and the folder a saved file is in: the line's words.
    settled: str = Field("", pattern="^(saved|counted|none)?$")
    noun: str = Field("", max_length=40)
    saved_in: str = Field("", max_length=120)
    #: A name a later call gives this work (a draft's id), and the day until
    #: which its row is kept for that call.
    ref: str = Field("", pattern=r"^[A-Za-z0-9._:-]{0,120}$")
    keep_until: str = Field("", pattern=r"^(\d{4}-\d{2}-\d{2})?$")

    @field_validator("keep_until")
    @classmethod
    def _a_day_within_reach(cls, value: str) -> str:
        if not value:
            return value
        try:
            day = date.fromisoformat(value)
        except ValueError as e:
            raise ValueError("keep_until is no day") from e
        if day > datetime.now(timezone.utc).date() + timedelta(days=KEEP_AT_MOST_DAYS):
            raise ValueError(f"a row is kept {KEEP_AT_MOST_DAYS} days at most")
        return value


class CollectedBody(BaseModel):
    answer: str = ""


def _session_caller(user: UserContext | None, agent: str) -> UserContext:
    u = require_auth(user)
    if not u.session_id or u.agent != agent:
        raise HTTPException(404, "Not found")
    return u


async def _held(user: UserContext | None, agent: str, job_id: str, request: Request) -> dict:
    """The job, when the caller holds its pass; 404 otherwise. An ended job
    answers its end (``go: false``) through the routes that read it."""
    u = _session_caller(user, agent)
    job = await run_db(store.get, job_id)
    why = jobs.judge(job, u, request.headers.get(KEY_HEADER, ""))
    if why == jobs.NOT_FOUND:
        raise HTTPException(404, "Not found")
    assert job is not None
    return job


@router.post("/v1/agents/{agent}/tool-jobs")
async def open_tool_job(agent: str, body: OpenBody, user: UserContext | None = Depends(get_current_user)):
    """A tool opens a job for its call. ``{"job": ""}`` where none opens:
    the tool then works inside its call."""
    u = _session_caller(user, agent)
    # No frame yet: a job shows from its first beat, so a call that ends in
    # seconds never shows on the badge.
    return await run_db(lambda: jobs.open_job(u, mcp=body.mcp, tool=body.tool, title=body.title,
                                              arguments=body.arguments))


@router.post("/v1/agents/{agent}/tool-jobs/{job_id}/beat")
async def beat_tool_job(agent: str, job_id: str, body: BeatBody, request: Request,
                        user: UserContext | None = Depends(get_current_user)):
    """A sign of life with progress. ``{"go": false, "why"}`` asks the tool to
    stop its work: a stop, a cancel, or an end the platform asked."""
    job = await _held(user, agent, job_id, request)
    if body.made:
        await jobs.made_word(job)
    if job["ended_at"]:
        return await run_db(jobs.stop_answer, job)
    return await jobs.beat_shown(job, fraction=body.fraction, message=body.message, note=body.note)


@router.post("/v1/agents/{agent}/tool-jobs/{job_id}/hand-on")
async def hand_on_tool_job(agent: str, job_id: str, request: Request,
                           user: UserContext | None = Depends(get_current_user)):
    """The call answers without its result and the work goes on."""
    job = await _held(user, agent, job_id, request)
    if job["ended_at"]:
        return await run_db(jobs.stop_answer, job)
    return await jobs.hand_on_shown(job)


@router.post("/v1/agents/{agent}/tool-jobs/{job_id}/finish")
async def finish_tool_job(agent: str, job_id: str, body: FinishBody, request: Request,
                          user: UserContext | None = Depends(get_current_user)):
    """The tool's own end of its job. An end that arrives after the platform
    ended the job uncounted (its computer was away) counts its work once,
    when the work was made, and says it was ``late``: the job's end was the
    platform's, so the tool keeps its record of the work for a fetch."""
    job = await _held(user, agent, job_id, request)
    jobs._last_frame.pop(job_id, None)
    if body.ref and body.keep_until:
        await run_db(store.keep, job_id, agent, body.ref, body.keep_until)
    if job["ended_at"]:
        made = body.made or body.outcome == "done"
        return {"ok": True, "late": True, "counted": made and await jobs.collected(job, body.answer)}
    await jobs.finish(job, outcome=body.outcome, answer=body.answer,
                      answered_in_call=body.answered_in_call, made=body.made, settled=body.settled,
                      noun=body.noun, saved_in=body.saved_in)
    return {"ok": True}


@router.get("/v1/agents/{agent}/tool-jobs/kept/{ref}")
async def kept_tool_job(agent: str, ref: str, mcp: str = "", user: UserContext | None = Depends(get_current_user)):
    """The platform's record of a job's work its tool named for a later
    call (a draft's id): the call's arguments its tool's price reads, never
    the person's words, while the row is kept. The same agent's session
    acting for the job's person (any of the agent's sessions for a job of no
    person)."""
    u = _session_caller(user, agent)
    row = await run_db(store.kept, agent, mcp, ref)
    today = datetime.now(timezone.utc).date().isoformat()
    if (not row or (row.get("person") or "") not in ("", u.sub) or row.get("kind") != store.KIND_TOOL
            or (row.get("keep_until") or "") < today):
        raise HTTPException(404, "Not found")
    return {"tool": row["tool"], "arguments": jobs.priced_arguments(row), "ref": row["ref"],
            "keep_until": row["keep_until"]}


@router.post("/v1/agents/{agent}/tool-jobs/{job_id}/collected")
async def collected_tool_job(agent: str, job_id: str, body: CollectedBody,
                             user: UserContext | None = Depends(get_current_user)):
    """The work of an ended job that was not counted, collected later by its
    tool (``fetch_video`` of a lost clip): its fee, once. A session's pass of
    the job's agent acting for the job's person, which need not be the
    session that opened it and holds no key; all it can do is add the count."""
    u = _session_caller(user, agent)
    job = await run_db(store.get, job_id)
    if not job or job["agent"] != agent or (job.get("person") or "") not in ("", u.sub):
        raise HTTPException(404, "Not found")
    return {"counted": await jobs.collected(job, body.answer)}


@router.get("/v1/chats/{chat_id}/tool-jobs")
async def chat_tool_jobs(chat_id: str, user: UserContext | None = Depends(get_current_user)):
    """A chat's running jobs, the badge's fields alone, for whoever may open
    the chat."""
    from core.session.visibility import can_access_chat
    from storage import database as task_store
    u = require_auth(user)
    chat = await run_db(task_store.get_chat, chat_id)
    if not chat or not await run_db(can_access_chat, u, chat):
        raise HTTPException(404, "Not found")
    return {"jobs": await run_db(store.running_in_chat, chat_id)}


@router.post("/v1/tool-jobs/{job_id}/cancel")
async def cancel_tool_job(job_id: str, user: UserContext | None = Depends(get_current_user)):
    """A person asks a running job to stop: its tool reads it at its next
    beat. Who may: ``jobs.cancel_refusal``."""
    from storage import database as task_store
    u = require_auth(user)
    job = await run_db(store.get, job_id)
    if job is None or job["kind"] != store.KIND_TOOL:
        raise HTTPException(404, "Not found")
    chat = await run_db(task_store.get_chat, job["chat_id"]) if job["chat_id"] else None
    status, sentence = await run_db(jobs.cancel_refusal, job, chat, u)
    if status:
        raise HTTPException(status, sentence)
    if job["ended_at"]:
        return {"ok": True, "state": job["state"]}
    if await run_db(jobs.ask_cancel, job, u.acting_sub or ""):
        await jobs.frame_asked(job_id)
    logger.info("Tool job %s: a cancel was asked", job_id[:8])
    return {"ok": True, "state": job["state"]}


@router.get("/v1/apps/{app_id}/jobs/{job_id}")
async def press_job(app_id: str, job_id: str, user: UserContext | None = Depends(get_current_user)):
    """A press's job, read by its presser while the app is theirs to open:
    ``running``, or the press's own answer."""
    from api.apps.apps import _visible_row
    from services.tool_jobs import press
    u = require_auth(user)
    row = await run_db(_visible_row, app_id, u)
    if not row:
        raise HTTPException(404, "Not found")
    out = await run_db(press.read, job_id, row.get("id") or app_id, u.sub)
    if out is None:
        raise HTTPException(404, "Not found")
    return out
