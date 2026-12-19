"""Chat REST API for dashboard chat persistence.

CRUD endpoints for chats and messages, authenticated via JWT session cookie.
"""

import asyncio
import functools
import logging
import time
import unicodedata
import uuid
from typing import Annotated, cast

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from api.agents._common import json_body, json_response
from auth import automations, roles
from auth.providers import (
    UserContext,
    get_current_user,
    require_agent_access,
    require_auth,
    require_human,
    require_user,
)
from core import layout, placement
from core.events import chat_writer
from core.plain_words import one_line
from core.session import session_kind, visibility as _vis
from core.session.visibility import (
    _governing_run,
    can_access_chat,
    is_phone_chat_owner,
    is_task_chat_owner,
)
from storage import database as task_store
from storage.chat import chat_pins
from storage.pg import run_db
from ws import chat_phase

logger = logging.getLogger("otodock.chat-api")
# No route here takes an anonymous caller (auth.providers.require_user).
router = APIRouter(dependencies=[Depends(require_user)])

# Manual-rename titles fan out to OTHER users' sidebars (title_updated), so
# sanitization is a spoofing defense, not cosmetics: one line with the marks
# OtoDock never puts into a sentence of its own taken out
# (``core.plain_words.one_line``).
_TITLE_MAX_LEN = 160  # code points, matching the client input's maxLength


# --- Request models ---


class CreateChatRequest(BaseModel):
    agent: str
    permission_mode: str = ""   # a PERMISSION_MODES word; none: Auto


class UpdateChatRequest(BaseModel):
    title: str | None = None


class ResolvePathRequest(BaseModel):
    # POST body, not a query string — path strings carry backslashes/unicode
    # that query strings mangle.
    path: str


# --- Endpoints ---


def _sanitize_title(raw: str) -> str:
    """Normalize + defang a manual rename: NFC, then one line with the
    hostile invisibles gone (``plain_words.one_line``), clipped. Returns ''
    for a title that was nothing but whitespace/invisibles — the handler
    rejects that with a 400."""
    return one_line(unicodedata.normalize("NFC", raw or ""))[:_TITLE_MAX_LEN].rstrip()


def can_mutate_chat(u: UserContext, chat: dict, run: dict | None = None,
                    *, act: str = automations.STOP, run_resolved: bool = False) -> bool:
    """May this user RENAME (``automations.USE``) or DELETE
    (``automations.STOP``) this chat? Stricter than view:

    - Task-history chats (a ``task_runs`` row exists: ``task-`` ids AND
      chat-surface delegate workers with uuid ids): the one rule on the RUN
      row (``auth/automations``), an admin included. A session with no person
      reaches no chat route and changes none.
    - admin: any other chat.
    - Shared-only chats (synthetic ``agent::`` owner, no run row): editor+.
      Viewers keep read access but no longer mutate shared history.
    - Everything else (per-user chats; phone's synthetic owner): owner only.

    ``run``/``run_resolved`` let listing endpoints pass a batch-resolved run
    (or its absence) so the flags they stamp use EXACTLY this logic without a
    per-row query."""
    from core.session.visibility import is_shared_chat_owner
    if not run_resolved:
        run = _governing_run(chat)
    if run is not None:
        row = automations.row_of(automations.RUN, {**run, "agent": chat.get("agent", "")})
        return not u.is_no_user_session and automations.may(u, automations.RUN, row, act)
    if u.is_admin:
        return True
    owner = chat.get("user_sub", "")
    if is_shared_chat_owner(owner):
        return u.can_edit_agent(chat.get("agent", ""))
    return owner == u.sub


def _task_scope_sub(u: UserContext) -> str | None:
    """The user-scope filter for task-mode listings — the user-view rule of
    ``/v1/tasks/runs`` (``_scope_filter_sub`` without audit): agent-scoped runs
    for anyone with agent access, user-scoped runs only for their creator.
    Only the master key skips filtering; admins get the user-view here too
    (the admin Task History page is the audit surface)."""
    return None if u.is_service else (u.acting_sub or "")


def _pin_owner(u: UserContext) -> str:
    """Whose pins a request reads: a dashboard sign-in's own, the principal
    ``require_human`` lets through. An API key and a session have none, so
    their pinned view is empty and their rows carry no pin."""
    return "" if u.is_api_key or u.api_key_id else u.sub


def _pinned_view(u: UserContext, agent: str | None, kind: str, pinned: bool) -> str | None:
    """The pin owner the pinned view filters by, None for the plain list.
    The view is the chat history's, of one agent."""
    if not pinned:
        return None
    if kind == "tasks":
        raise HTTPException(status_code=400, detail="Task runs cannot be pinned.")
    if not agent:
        raise HTTPException(status_code=400, detail="agent parameter required")
    return _pin_owner(u)


def _list_chats_sync(u: UserContext, agent: str | None, kind: str,
                     limit: int, before: tuple[str, str] | None = None,
                     pinned: bool = False) -> list[dict]:
    """The listing as ONE executor job: the access checks, the store reads
    and the flag stamping together, so the 30 s poll of every open
    dashboard costs the loop a hand-off and a JSON render, nothing more.
    A refusal raised here is answered exactly as before."""
    pinned_by = _pinned_view(u, agent, kind, pinned)
    # kind=tasks → the sidebar's task mode: the agent's task-run chats joined
    # with their latest run, gated by the run rules (see _task_scope_sub).
    if kind == "tasks":
        if not agent:
            raise HTTPException(status_code=400, detail="agent parameter required")
        require_agent_access(u, agent)
        chats = task_store.list_task_chats(agent, _task_scope_sub(u), limit=limit,
                                           own_only=not u.sees_agent_automations(agent),
                                           before=before)
        _stamp_mutation_flags(u, chats)
        return chats
    # Shared-only agents have ONE shared chat list (synthetic owner); every
    # other mode lists the user's own. A global (no-agent) list stays per-user,
    # on the agents the person holds.
    from core.session.visibility import chat_history_owner
    owner = chat_history_owner(agent, u.sub) if agent else u.sub
    hide = False
    if agent:
        require_agent_access(u, agent)
    if owner != u.sub:
        # The pool's delegated workers are the agent's own work.
        hide = not u.sees_agent_automations(cast("str", agent))
    chats = task_store.list_chats(owner, agent=agent, limit=limit, hide_agent_runs=hide,
                                  before=before, pinned_by=pinned_by,
                                  on_agents=None if agent or u.is_admin else list(u.agents))
    _stamp_mutation_flags(u, chats)
    return chats


def _list_page_sync(u: UserContext, agent: str | None, kind: str, limit: int,
                    before: tuple[str, str] | None, pinned: bool = False) -> bytes:
    """One page of the listing and whether older rows remain: the store is
    asked one row more than the page (the messages page's idiom), and the
    extra row is dropped before the flags are stamped on the rest."""
    rows = _list_chats_sync(u, agent, kind, limit + 1, before, pinned)
    has_more = len(rows) > limit
    return json_body({"chats": rows[:limit], "has_more": has_more})


# The sidebar's cursor: the last shown row's sort key. Printable ASCII only,
# so a NUL or a `+` the query decoding turned into a space is refused here
# instead of failing the read or answering the wrong page.
_CURSOR_AT = r"^\d{4}-\d{2}-\d{2}T[0-9:.]{2,20}([+-]\d{2}:\d{2}|Z)?$"
_CURSOR_ID = r"^[\x21-\x7e]{1,200}$"


@router.get("/v1/chats")
async def list_chats(
    agent: str | None = Query(None),
    kind: str = Query("chats", pattern="^(chats|tasks)$"),
    limit: int = Query(50, ge=1, le=200),
    before_updated_at: Annotated[str | None, Query(pattern=_CURSOR_AT)] = None,
    before_chat_id: Annotated[str | None, Query(pattern=_CURSOR_ID)] = None,
    pinned: Annotated[bool, Query()] = False,
    user: UserContext | None = Depends(get_current_user),
):
    """The sidebar's lists, newest first, a page at a time: the first page
    without a cursor, then the rows after ``before_updated_at`` and
    ``before_chat_id`` (the last row shown). ``has_more`` says whether older
    rows remain. ``pinned`` is the chat history's pinned view: the same
    list, only the person's pinned chats."""
    u = require_auth(user)
    if (before_updated_at is None) != (before_chat_id is None):
        raise HTTPException(status_code=400,
                            detail="Send the time and the id of the last chat together, or neither.")
    before = (before_updated_at, before_chat_id) if before_updated_at and before_chat_id else None
    return json_response(await run_db(_list_page_sync, u, agent, kind, limit, before, pinned))


def _chats_body(rows_of, *args) -> bytes:
    """A chat listing's answer, rows and bytes in the same executor job:
    the sidebar's fifty rows are the largest answer a page load makes."""
    return json_body({"chats": rows_of(*args)})


def _stamp_mutation_flags(u: UserContext, rows: list[dict]) -> None:
    """Server-computed per-row ``can_rename``/``can_delete`` — the client
    renders menu options from these and NEVER re-implements the role matrix,
    so the flags must judge exactly what the mutation endpoints will.

    Task-listing rows carry their run/definition columns inline
    (``_TASK_RUN_COLS``); plain chat rows batch-resolve runs in ONE query
    (uuid delegate-worker chats live in plain lists). ``can_delete`` judges
    the RUN (delete removes the chat's history entry), and ``can_rename``
    equals it on every row: a task row's rename edits its run's chat too
    (``PATCH /v1/chats``), never the task definition.

    ``can_pin`` and ``pinned`` (a person's pinned chats): the row is a chat
    of this person's history they may open, the gate of ``PUT .../pinned``
    on the run already resolved, and it is among their pins (one read per
    page). A task row carries neither."""
    if not rows:
        return
    need_lookup = [r.get("id", "") for r in rows if "run_id" not in r]
    runs_by_chat = task_store.get_runs_for_chats(need_lookup) if need_lookup else {}
    # A chat lane is judged by its first round, as the drive rule judges it
    # (``visibility._governing_run``).
    lanes = [r.get("id", "") for r in rows if "run_id" not in r and _vis.is_lane_chat(r)]
    runs_by_chat.update(task_store.first_delegate_rounds(lanes) if lanes else {})
    pin_owner = _pin_owner(u)
    pinned = chat_pins.pinned_ids(pin_owner, need_lookup)
    for r in rows:
        if "run_id" in r:
            run = ({"scope": r.get("run_scope"),
                    "created_by": r.get("run_created_by")}
                   if r.get("run_id") else None)
        else:
            run = runs_by_chat.get(r.get("id", ""))
        r["can_delete"] = can_mutate_chat(u, r, run, run_resolved=True)
        r["can_rename"] = can_mutate_chat(u, r, run, act=automations.USE, run_resolved=True)
        # Sharing a chat as a snapshot: the owner of a per-user
        # chat, editor and above on a shared-only agent's chat, never a task
        # run — the same rule the share routes apply.
        r["can_share"] = run is None and can_share_chat(u, r)
        history = "run_id" not in r and _vis.in_chat_history(r, pin_owner)
        r["can_pin"] = history and can_access_chat(u, r, run=run)
        r["pinned"] = history and r.get("id", "") in pinned


def can_share_chat(u: UserContext, chat: dict) -> bool:
    """May this user share the chat as a snapshot? Cookie principals only
    decide at the route (``require_human``); this is the role half."""
    from core.session.visibility import is_shared_chat_owner
    owner = chat.get("user_sub", "") or ""
    if is_task_chat_owner(owner) or session_kind.of_chat(chat) is session_kind.TASK:
        return False
    if is_phone_chat_owner(owner):
        return False
    if u.is_admin:
        return True
    if is_shared_chat_owner(owner):
        return u.can_edit_agent(chat.get("agent", ""))
    return owner == u.sub


def sub_can_share_chat(sub: str, chat: dict) -> bool:
    """``can_share_chat`` for a stored sub (a link's creator, re-checked at
    every click): their CURRENT platform and per-agent role. A creator with
    no place on the chat's agent shares nothing: the link pauses, and works
    again once they are added again."""
    from core.session.visibility import is_shared_chat_owner
    if not sub:
        return False
    user = task_store.get_user(sub)
    from auth import license
    if not user or license.seat_locked(user):
        return False
    owner = chat.get("user_sub", "") or ""
    if is_task_chat_owner(owner) or is_phone_chat_owner(owner) or session_kind.of_chat(chat) is session_kind.TASK:
        return False
    role = roles.effective_role(user.get("role"), task_store.get_user_agent_roles(sub), chat.get("agent", ""))
    if roles.is_admin(role):
        return True
    if role == roles.NO_ACCESS:
        return False
    if is_shared_chat_owner(owner):
        return roles.can_edit(role)
    return owner == sub


def _widget_shows_agent(u: UserContext, agent: str) -> bool:
    """Assignment-scoped agent gate for the Active-now widget — deliberately
    NOT ``can_access_agent`` (admin bypass): an admin CAN open any agent's
    chats, but the widget ADVERTISES work and must not surface agents the
    viewer never added to their list (the sample agents' unread chats on
    an admin's widget). Mirrors the ``chat_status`` WS fan-out, which
    already scopes to the agent's assigned users."""
    return agent in (u.agents or ()) or \
        (u.is_session and bool(u.agent) and agent == u.agent)


def _widget_chat_visible(u: UserContext, chat: dict) -> bool:
    """May this chat appear in the viewer's Active-now widget? Own chats
    the viewer may open; shared-only chats when the agent is on the viewer's
    list. Other users' personal chats never — even for admins
    (``can_access_chat`` still governs actually OPENING them; the widget is
    discovery, not audit)."""
    from core.session.visibility import is_shared_chat_owner
    owner = chat.get("user_sub", "")
    if owner == u.sub:
        return can_access_chat(u, chat)
    return is_shared_chat_owner(owner) and _widget_shows_agent(u, chat.get("agent", ""))


def _hidden_workers(u: UserContext, chats: list[dict]) -> frozenset[str]:
    """The shared-pool chats among ``chats`` that carry an agent-scope run
    (delegated workers) on agents whose own work the viewer does not see:
    one read, only when such a chat is there. Synchronous."""
    from core.session.visibility import is_shared_chat_owner
    ids = [c.get("id") or "" for c in chats
           if is_shared_chat_owner(c.get("user_sub") or "")
           and session_kind.of_chat(c) is not session_kind.TASK
           and not u.sees_agent_automations(c.get("agent") or "")]
    return frozenset(task_store.chat_ids_with_agent_runs(ids)) if ids else frozenset()


def _shape_active_row(u: UserContext, chat: dict, status: str, *,
                      runs: dict[str, dict], dyn_names: dict[str, str],
                      hidden: frozenset[str] = frozenset()) -> dict | None:
    """One Active-now widget row, or None when the viewer must not see it.
    ``runs`` (run id → row) and ``dyn_names`` (task id → name) are the
    batched reads of ``_active_rows``; a run absent from the map hides the
    row exactly as an absent row did.

    Shared by the streaming set and the warming backfill so BOTH re-derive
    per-viewer visibility from the CHAT ROW with the same gates:

    - Task rows (``session_kind.of_chat(chat) is TASK`` — the column, or the
      ``task-`` id for a row minted before the write) click through to the per-agent Task
      History, which scopes runs like /v1/tasks/runs (audit=false):
      agent-scoped runs for anyone with agent access, user-scoped runs only
      for their creator — deliberately NO admin bypass (the admin audit page
      is the full-view surface). Gate the row on the RUN's visibility so the
      widget never emits a row whose destination page is empty. Task rows are
      labeled as the sidebar's task mode labels them: the run chat's own title
      once the title model wrote it or a person renamed it
      (``title_generated``), else the task's NAME, else the chat title (a run
      whose task row is already gone).
    - Chat rows follow ``_widget_chat_visible`` (assignment-scoped, no admin
      bypass); ``hidden`` names the shared pool's delegated workers the viewer
      may not see (an agent-scope run below the editor tier, ``_hidden_workers``).
    """
    from core.session.visibility import is_shared_chat_owner
    cid = chat.get("id", "")
    title = chat.get("title") or ""
    kind = session_kind.of_chat(chat)
    if kind is session_kind.TASK:
        run = runs.get(session_kind.run_id_of_chat(cid))
        if not run or not _widget_shows_agent(u, run.get("agent", "")):
            return None
        if (run.get("scope") or "agent") == "user":
            if run.get("created_by") != u.acting_sub:
                return None
        elif not u.sees_agent_automations(run.get("agent", "")):
            return None
        if not (chat.get("title_generated") and title):
            title = dyn_names.get(run.get("task_id") or "") or title
    elif cid in hidden or not _widget_chat_visible(u, chat):
        return None
    return {
        "id": cid,
        "agent": chat.get("agent", ""),
        "title": title,
        "status": status,
        # The row's kind — the column, or the id prefix for a task row
        # minted before the column was written (session_kind.of_chat). The
        # widget renders task rows purple and routes them to the run view.
        "source_type": kind.source_type,
        "owner_is_shared": is_shared_chat_owner(chat.get("user_sub", "")),
        "last_response_at": chat.get("last_response_at"),
    }


@router.get("/v1/chats/active")
async def list_active_chats(
    user: UserContext | None = Depends(get_current_user),
):
    """Chats with an OPEN TURN or an in-flight WARMUP right now, across every
    agent this user may see.

    The seed for the sidebar's cross-agent "Active now" widget: the client
    keeps rows live from the ``chat_status`` WS broadcasts it already
    receives; this endpoint only supplies the metadata (title/agent) those
    broadcasts don't carry. Composition mirrors the WS connect snapshot
    (``ws/dashboard.py`` chat_status_snapshot): the union of pump turns and
    interactive PTY turns: both in-memory sets, snapshotted here and
    resolved by ``_active_rows`` as ONE executor job of three batched reads
    (a burst of tabs re-seeding on one ``chat_status`` frame costs the loop
    nothing measurable). Per-row visibility is
    ASSIGNMENT-scoped (``_widget_chat_visible``): own chats + shared chats of
    agents on the viewer's list — deliberately narrower than
    ``can_access_chat``'s admin bypass, matching the ``chat_status`` WS
    fan-out (the widget advertises work; the admin audit pages are the
    full-view surfaces). NOTE: declared before ``/v1/chats/{chat_id}`` so the
    literal path isn't captured by the param route.
    """
    u = require_auth(user)
    return json_response(await viewer_active_body(u))


async def viewer_active_rows(u: UserContext) -> list[dict]:
    """The Active-now rows this viewer may see right now: the open turns,
    the warmups and the recent finished-unread chats, through
    ``_shape_active_row``'s gates. The agents map reads its live pulse from
    the same rows (``api/agents/activity.py``), so it shows a viewer exactly
    what the Active-now list shows them."""
    rows, _ = await _active_entry(u)
    return rows


async def viewer_active_body(u: UserContext) -> bytes:
    """The Active-now answer as JSON bytes, encoded in the rows' job."""
    _, body = await _active_entry(u)
    return body


async def _active_entry(u: UserContext) -> tuple[list[dict], bytes]:
    """The in-memory snapshot on the loop, the rows and their encoded
    answer in one batched job, and a 1 s memo keyed by everything the rows
    depend on besides the database (the viewer and the id sets): the tabs
    of one person seeding at once share one job and its bytes, and a tab
    that navigates away cancels nobody's."""
    from datetime import datetime, timedelta, timezone

    from core.session import warmup_registry
    from services.delegation import lane_status

    streaming = lane_status.working_chat_ids()
    warming = list(warmup_registry.inflight_chat_ids())
    since = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    key = (u.sub, u.acting_sub, u.role, u.kind, u.agent, u.is_api_key,
           tuple(sorted(u.agents)), tuple(sorted(u.agent_roles.items())),
           tuple(sorted(set(streaming))), tuple(sorted(set(warming))))
    return await _active_memo.get(
        key, lambda: run_db(_active_rows_and_body, u, streaming, warming, since))


def _active_rows_and_body(u: UserContext, streaming_ids: list[str], warming_ids: list[str],
                          since: str) -> tuple[list[dict], bytes]:
    rows = _active_rows(u, streaming_ids, warming_ids, since)
    return rows, json_body({"chats": rows})


_ACTIVE_MEMO_TTL_S = 1.0
_ACTIVE_MEMO_MAX = 256


class _ActiveMemo:
    """``/v1/chats/active`` answers, memoized per key for ``ttl`` from the
    job's completion and single-flighted: concurrent callers of one key
    share the job (through ``asyncio.shield``, so a cancelled caller cancels
    nobody's), a job that raises leaves no entry, and expired entries are
    pruned on insert, at most ``cap`` kept. The entry is whatever the job
    answered (the rows with their encoded bytes)."""

    def __init__(self, ttl: float = _ACTIVE_MEMO_TTL_S, cap: int = _ACTIVE_MEMO_MAX) -> None:
        self.ttl = ttl
        self.cap = cap
        self._done: dict[tuple, tuple[float, object]] = {}
        self._flights: dict[tuple, asyncio.Future] = {}
        self.hits = 0

    async def get(self, key: tuple, job):
        now = time.monotonic()
        entry = self._done.get(key)
        if entry is not None and now - entry[0] < self.ttl:
            self.hits += 1
            return entry[1]
        flight = self._flights.get(key)
        if flight is not None:
            self.hits += 1
        else:
            # The job is its own task and every caller, the first included,
            # awaits it shielded: a cancelled caller cancels nobody's job.
            flight = self._flights[key] = asyncio.get_running_loop().create_task(job())
            flight.add_done_callback(lambda f: self._finish(key, f))
        return await asyncio.shield(flight)

    def _finish(self, key: tuple, flight: asyncio.Task) -> None:
        self._flights.pop(key, None)
        if not flight.cancelled() and flight.exception() is None:
            self._store(key, flight.result())

    def _store(self, key: tuple, value: object) -> None:
        now = time.monotonic()
        if len(self._done) >= self.cap:
            for k, (at, _) in list(self._done.items()):
                if now - at >= self.ttl:
                    del self._done[k]
            while len(self._done) >= self.cap:
                del self._done[next(iter(self._done))]
        self._done[key] = (now, value)

    def reset(self) -> None:
        self._done.clear()
        self._flights.clear()
        self.hits = 0


_active_memo = _ActiveMemo()


def _active_rows(u: UserContext, streaming_ids: list[str], warming_ids: list[str],
                 since: str) -> list[dict]:
    """The Active-now rows for the id snapshots the handler took, as ONE
    executor job: the chat rows, the run rows behind the task chats and
    their task names in three batched reads, then the per-viewer gates of
    ``_shape_active_row`` unchanged, then the finished-unread backfill."""
    from core.session.visibility import is_shared_chat_owner

    chats = task_store.get_chats_by_ids(streaming_ids + warming_ids)
    runs = task_store.get_runs_by_ids([
        session_kind.run_id_of_chat(cid) for cid, chat in chats.items()
        if session_kind.of_chat(chat) is session_kind.TASK
    ])
    dyn_names = task_store.get_dynamic_task_names(
        [run.get("task_id") or "" for run in runs.values()])

    unread = task_store.list_unread_finished_chats(since)
    hidden = _hidden_workers(u, [*chats.values(), *unread])
    rows: list[dict] = []
    seen: set[str] = set()
    for ids, status in ((streaming_ids, chat_phase.STREAMING),
                        (warming_ids, chat_phase.WARMING)):
        for cid in ids:
            if not cid or cid in seen:
                continue
            seen.add(cid)
            chat = chats.get(cid)
            if not chat:
                continue
            row = _shape_active_row(u, chat, status, runs=runs, dyn_names=dyn_names,
                                    hidden=hidden)
            if row:
                rows.append(row)

    # Finished-unread backfill: recent responses nobody opened yet stay in the
    # widget across page reloads (status 'finished' — the client renders the
    # steady done tint + dot and retires the row on open). Same per-row access
    # rule as the streaming set; 48h window, so an abandoned chat eventually
    # ages out of the widget while staying unread in its own history list.
    for chat in unread:
        cid = chat.get("id", "")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        if cid in hidden or not _widget_chat_visible(u, chat):
            continue
        rows.append({
            "id": cid,
            "agent": chat.get("agent", ""),
            "title": chat.get("title") or "",
            "status": chat_phase.FINISHED,
            "source_type": session_kind.of_chat(chat).source_type,
            "owner_is_shared": is_shared_chat_owner(chat.get("user_sub", "")),
            "last_response_at": chat.get("last_response_at"),
            "unread": True,
        })
    return rows


@router.get("/v1/chats/search")
async def search_chats(
    q: str = Query(..., min_length=1),
    agent: str | None = Query(None),
    kind: str = Query("chats", pattern="^(chats|tasks)$"),
    limit: int = Query(50, ge=1, le=100),
    pinned: Annotated[bool, Query()] = False,
    user: UserContext | None = Depends(get_current_user),
):
    """FTS over chat titles + content, newest first (every word of ``q`` as a
    prefix, parsed like the index). Search follows the sidebar mode:
    kind=chats scopes to the viewer's history owner and excludes task-run
    chats; kind=tasks searches the agent's task-run chats under the run
    permission rules (same gating as the kind=tasks listing). One executor
    job, like the listing. ``pinned`` searches the pinned view."""
    u = require_auth(user)
    if not agent:
        raise HTTPException(status_code=400, detail="agent parameter required")
    return json_response(await run_db(_chats_body, _search_chats_sync, u, agent, kind, q, limit,
                                      pinned))


def _search_chats_sync(u: UserContext, agent: str, kind: str, q: str,
                       limit: int, pinned: bool = False) -> list[dict]:
    pinned_by = _pinned_view(u, agent, kind, pinned)
    if kind == "tasks":
        require_agent_access(u, agent)
        results = task_store.search_task_chats(agent, q, _task_scope_sub(u), limit=limit,
                                               own_only=not u.sees_agent_automations(agent))
        _stamp_mutation_flags(u, results)
        return results
    from core.session.visibility import chat_history_owner
    require_agent_access(u, agent)
    owner = chat_history_owner(agent, u.sub)
    hide = False
    if owner != u.sub:
        hide = not u.sees_agent_automations(agent)
    results = task_store.search_chats(owner, agent, q, limit=limit, hide_agent_runs=hide,
                                      pinned_by=pinned_by)
    _stamp_mutation_flags(u, results)
    return results


@router.get("/v1/chats/{chat_id}")
async def get_chat(
    chat_id: str,
    before_id: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=200),
    user: UserContext | None = Depends(get_current_user),
):
    u = require_auth(user)

    def _job():
        chat = task_store.get_chat(chat_id)
        if not chat or not can_access_chat(u, chat):
            return chat, False, None
        # One paged logic for both the initial window and lazy scroll-back: the
        # newest `limit` rows (older than `before_id` when scrolling back) +
        # whether still-older rows remain. An older page needs no `chat`; the
        # initial fetch carries it.
        return chat, True, task_store.get_chat_messages_page(
            chat_id, limit, before_id=before_id)

    chat, allowed, page = await run_db(_job)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    if not allowed:
        raise HTTPException(status_code=403, detail="Access denied")
    messages, has_more = page
    if before_id is not None:
        return {"messages": messages, "has_more": has_more}
    return {"chat": chat, "messages": messages, "has_more": has_more}


@router.get("/v1/chats/{chat_id}/project")
async def get_chat_project(
    chat_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """The delegation project this chat participates in: the sibling lanes
    (orchestrator + workers, any agent) with their LIVE lane status. Anchor
    authz = access to the anchor chat; each sibling row is then filtered by
    the same per-chat rule, so a project spanning agents never leaks lanes the
    viewer couldn't open. The board file itself is read client-side through
    the workspace files API — this endpoint only supplies the lane graph.

    Every delegation gets the dock, project slug or not: without a
    ``project_id`` the graph falls back to LINEAGE — the anchor's root chat
    (its parent, or itself when it is the delegating chat) plus the workers
    that root spawned. 404 only for chats with no delegation markers at all."""
    u = require_auth(user)

    def _job():
        chat = task_store.get_chat(chat_id)
        if not chat or not can_access_chat(u, chat):
            return chat, False, None
        project_id = chat.get("project_id") or ""
        if project_id:
            rows = task_store.list_chats_by_project(project_id)
        elif chat.get("parent_chat_id") or chat.get("delegate_role") \
                or chat.get("origin") == "delegated":
            root_id = chat.get("parent_chat_id") or chat_id
            root = chat if root_id == chat_id else task_store.get_chat(root_id)
            rows = ([root] if root else []) + task_store.list_chats_by_parent(root_id)
        else:
            return chat, True, None
        return chat, True, [r for r in rows if can_access_chat(u, r)]

    chat, allowed, rows = await run_db(_job)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    if not allowed:
        raise HTTPException(status_code=403, detail="Access denied")
    project_id = chat.get("project_id") or ""
    if rows is None:
        raise HTTPException(status_code=404, detail="Chat has no project")
    from services.delegation.lane_status import chat_status
    lanes = [
        {
            "id": r["id"],
            "title": r.get("title") or "",
            "agent": r.get("agent", ""),
            "delegate_role": r.get("delegate_role") or "",
            # Lineage lets the client scope the live cards to the anchor's own
            # delegation round — a reused project slug spans many rounds.
            "parent_chat_id": r.get("parent_chat_id") or "",
            "status": chat_status(r["id"]),
            "updated_at": r.get("updated_at"),
        }
        for r in rows
    ]
    return {"project_id": project_id, "chats": lanes}


@router.get("/v1/chats/{chat_id}/pins")
async def get_chat_pins(
    chat_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """The chat's Dock pins: its own chat-scoped app (if any) and — when
    the chat belongs to a delegation project — the project-scoped one. Anchor
    authz = access to the chat (same rule as opening it); each pin row is then
    filtered by the app's OWN serve rule (``app_access``: personal rows →
    owner only), so a personal-scope project pin never leaks to other viewers
    — the documented v1 limit. Rows are shaped exactly like ``GET /v1/apps``
    (id/actions/sig/approval) so the overlay reuses AppFrame + the approval
    card unchanged. Soft-hidden pins are absent, like every viewer surface.

    ``files`` carries the Dock FILE pins (chat scope + project scope, in pin
    order) — just references: the overlay reads the content through the
    files API, where the viewer's own path-policy role decides what renders
    (a pin row itself leaks only the path + title)."""
    u = require_auth(user)

    def _job():
        chat = task_store.get_chat(chat_id)
        return chat, bool(chat) and can_access_chat(u, chat)

    chat, allowed = await run_db(_job)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    if not allowed:
        raise HTTPException(status_code=403, detail="Access denied")
    from api.apps.apps import shape_app_rows
    from services.apps.audience import app_access

    def _load() -> dict:
        out: dict = {"chat": None, "project": None, "files": []}
        project_id = chat.get("project_id") or ""
        pairs = [("chat", task_store.get_scoped_app(chat_id=chat_id))]
        if project_id:
            pairs.append(
                ("project", task_store.get_scoped_app(project_id=project_id)))
        for key, row in pairs:
            if not row or row.get("hidden") or not app_access(row, u):
                continue
            shaped = shape_app_rows([row], u)[0]
            shaped["agent"] = row.get("agent") or ""
            out[key] = shaped
        file_rows = task_store.list_file_pins(chat_id=chat_id)
        if project_id:
            file_rows += task_store.list_file_pins(project_id=project_id)
        out["files"] = [{
            "id": r["id"],
            "agent": r["agent"],
            "rel_path": r["rel_path"],
            "title": r["title"],
            "pin_scope": "chat" if r.get("scope_chat_id") else "project",
            "updated_at": r["updated_at"],
        } for r in file_rows]
        return out

    return await asyncio.to_thread(_load)


# --- resolve-path: live file-path chips (chat markdown → previewable file) ---

# Document types the workspace preview stack renders: Collabora's doc types
# (via ``/v1/documents/wopi-url``) and ``.pdf``, which the Files tab
# previews. The proxy has NO existing extension classification (the
# dashboard's ``lib/fileTypes.ts`` DOCUMENT_EXTENSIONS is frontend-only;
# ``wopi.py`` gates on location, not extension), so this small module-level
# set is defined here.
_COLLABORA_DOC_EXTENSIONS = frozenset({
    ".docx", ".doc", ".odt", ".rtf",
    ".xlsx", ".xls", ".ods", ".csv",
    ".pptx", ".ppt", ".odp",
    ".pdf",
})

# Agent-tree top-level segments a chip path may name directly. Deliberately
# NOT path_policy_v2._SANDBOX_VIRTUAL_SEGMENTS — ``screenshots`` is not a
# preview surface for chips.
_RESOLVE_TREE_SEGMENTS = layout.HEADS


def _normalize_chip_path(raw: str) -> str:
    """Normalize FIRST (backslash→slash, drive-letter lowercase, ``//``
    collapse — ``services.path_policy_v2.normalize_path``), THEN reject NUL /
    empty / ``..`` / empty segments. The order is load-bearing: a ``/``-split
    segment check on the raw string misses backslash-carried ``..``
    (``workspace\\..\\config\\x``). Returns ``""`` for a rejected path."""
    from services.infra.path_confinement import PathOutsideRoot, normalize_rel_path
    from services.path_policy_v2 import normalize_path
    if not raw or not isinstance(raw, str) or "\x00" in raw:
        return ""
    normalized = normalize_path(raw)
    if not normalized:
        return ""
    segs = normalized.split("/")
    # A leading '/' yields one empty head segment (legitimate absolute form)
    # and ``.`` segments are dropped; any OTHER empty segment (``//host`` UNC
    # heads included) or ``..`` rejects (``normalize_rel_path``).
    is_abs = normalized.startswith("/")
    body = [s for s in (segs[1:] if is_abs else segs) if s != "."]
    try:
        rel = normalize_rel_path("/".join(body))
    except PathOutsideRoot:
        return ""
    return ("/" + rel) if is_abs else rel


def _satellite_fold_candidate(agent: str, chat: dict, normalized: str) -> str:
    """Fold a satellite-host absolute (or ``~/``-rooted) path into an
    agent-tree-relative candidate using the chat machine's reported
    capabilities. Returns ``""`` whenever the rule does not apply — local
    target, unknown machine, empty ``agents_dir`` (legacy satellites report
    ``""``; an empty prefix would over-match any ``/{agent}/…`` path), or a
    path outside the reported tree."""
    import json as _json

    from services.path_policy_v2 import _is_under, expand_tilde, normalize_path
    from services.remote import remote_status
    from storage import remote_store

    target = (chat.get("execution_target") or "").strip()
    if placement.is_local(target):
        # create_chat's INSERT does not stamp execution_target on every path —
        # fall back to the agent-default resolution before skipping the rule.
        try:
            target, _reason = remote_status.resolve_execution_target(agent)
        except psycopg.Error:
            return ""
    # The offline sentinel still names the intended machine; the fold is pure
    # prefix translation against the platform-synced tree — reachability-free.
    machine_id = placement.machine_of(target)
    if not machine_id:
        return ""
    machine = remote_store.get_remote_machine(machine_id)
    if not machine:
        return ""
    caps_raw = machine.get("capabilities") or "{}"
    try:
        caps = _json.loads(caps_raw) if isinstance(caps_raw, str) else dict(caps_raw or {})
    except (ValueError, TypeError):
        return ""
    # Capability values go through normalize_path too — Windows satellites
    # report raw backslashed ``C:\…`` values a plain startswith never matches.
    agents_dir = normalize_path(str(caps.get("agents_dir") or ""))
    if not agents_dir:
        return ""
    home_dir = normalize_path(str(caps.get("home_dir") or ""))
    target_os = (str(caps.get("os") or "").strip().lower()) or "linux"
    path = normalized
    if path == "~" or path.startswith("~/"):
        if not home_dir:
            return ""
        path, _was = expand_tilde(path, home_dir)
        path = normalize_path(path)
    base = agents_dir.rstrip("/") + "/" + agent
    # Case-insensitive prefix compare keyed on the machine's reported OS being
    # windows/darwin (NOT on drive-letter presence — macOS is case-insensitive
    # with no drive letter). _is_under only case-folds for compare, so the
    # length-based slice below stays valid.
    if not _is_under(path, base, target_os):
        return ""
    return path[len(base):].lstrip("/")


def _chip_path_candidates(
    agent: str, chat: dict, normalized: str, username: str,
) -> list[str]:
    """Agent-tree-relative candidates for a normalized chip path, in the
    audited order: sandbox-virtual strip → platform-host absolute (this
    chat's agent ONLY, even for admins) → satellite fold → relative forms
    (same spirit as hooks._file_pin_candidates). Purely lexical — the caller
    gates each candidate through safe_agent_path."""
    from services.path_policy_v2 import _WINDOWS_DRIVE_RE, normalize_path
    candidates: list[str] = []

    def _add(cand: str) -> None:
        if cand and cand not in candidates:
            candidates.append(cand)

    is_tilde = normalized == "~" or normalized.startswith("~/")
    is_abs = normalized.startswith("/") or bool(_WINDOWS_DRIVE_RE.match(normalized))

    if normalized.startswith("/"):
        # Sandbox-virtual: /workspace/…, /users/{u}/…, /knowledge/…, /config/…
        if normalized[1:].split("/", 1)[0] in _RESOLVE_TREE_SEGMENTS:
            _add(normalized.lstrip("/"))
    if is_abs:
        # Platform-host absolute under str(AGENTS_DIR)/{agent}/ only — another
        # agent's tree is never a match; the chip resolves only against the
        # chat's own agent.
        import config
        base = normalize_path(str(config.AGENTS_DIR)).rstrip("/") + "/" + agent + "/"
        if normalized.startswith(base):
            _add(normalized[len(base):])
    if is_abs or is_tilde:
        _add(_satellite_fold_candidate(agent, chat, normalized))
    if not is_abs and not normalized.startswith("~"):
        # Relative (no leading slash/drive/tilde).
        _add(f"{layout.WORKSPACE}/" + normalized)
        if username:  # get_username_by_sub may return None → skip
            _add(f"{layout.scope_workspace(username)}/{normalized}")
        if normalized.split("/", 1)[0] in _RESOLVE_TREE_SEGMENTS:
            _add(normalized)
    return candidates


def _resolve_chip_in_chat(u: UserContext, chat: dict, raw_path: str) -> dict:
    """The resolve-path answer for a chat the viewer may open. Blocking (the
    username, the agent row, the chat machine's row, the file checks): run it
    on the DB lane."""
    agent = chat.get("agent", "")
    normalized = _normalize_chip_path(raw_path)
    if not normalized:
        return {"found": False}

    from api.agents._common import _get_agent_dir
    from api.agents.files import safe_agent_path
    try:
        agent_dir = _get_agent_dir(agent)
    except HTTPException:
        return {"found": False}  # deleted agent — same no-oracle contract

    username = task_store.get_username_by_sub(u.sub) or ""
    for candidate in _chip_path_candidates(agent, chat, normalized, username):
        # ONE gate per candidate: safe_agent_path normalizes, confines after
        # symlink resolution, and runs the OAuth + role checks internally. It
        # raises 400/403 — it never returns "no" — so every HTTPException is
        # "not a match", which is what keeps the {found: false} contract.
        try:
            resolved, _uname = safe_agent_path(
                agent_dir, agent, candidate, u, writing=False, username=username)
        except HTTPException:
            continue
        if not resolved.is_file():
            continue  # directories → found:false (v1 previews files only)
        try:
            size = resolved.stat().st_size
        except OSError:
            continue  # vanished between checks — not a match
        rel = resolved.relative_to(agent_dir.resolve()).as_posix()
        # previewable mirrors the /v1/documents/wopi-url confinement (workspace/
        # + users/ only) so the client never requests a preview that endpoint
        # would reject, AND the extension must be a previewable document type.
        previewable = (
            resolved.suffix.lower() in _COLLABORA_DOC_EXTENSIONS
            and layout.head_of(rel) in (layout.WORKSPACE, layout.USERS)
        )
        return {
            "found": True,
            "agent": agent,
            "path": rel,
            "filename": resolved.name,
            "size": size,
            "previewable": previewable,
        }
    return {"found": False}


@router.post("/v1/chats/{chat_id}/resolve-path")
async def resolve_chat_path(
    chat_id: str,
    req: ResolvePathRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Resolve a file-path string from this chat's markdown to a live file in
    the chat agent's tree (the clickable file-chip backend).

    Pure translation + existence/permission check: it NEVER serves bytes and
    NEVER mints tokens — serving stays on the existing endpoints (files GET,
    ``/v1/documents/wopi-url``, ``/v1/media/token``). Chat-scoped so the
    chat's agent + execution_target drive the satellite-prefix fold.

    Every non-match — malformed path, traversal, role/OAuth denial,
    directory, missing file, deleted agent — returns 200 ``{found: false}``
    (no existence/role oracle). Only the chat 404/403 escape as status codes.
    Agent-tree candidate matching stays case-exact (platform storage is
    Linux); case-insensitivity applies only to the satellite-prefix fold.
    Read-only by construction: the gate never passes ``writing=True``.
    """
    u = require_auth(user)

    def _job():
        chat = task_store.get_chat(chat_id)
        if not chat or not can_access_chat(u, chat):
            return chat, False, None
        return chat, True, _resolve_chip_in_chat(u, chat, req.path)

    chat, allowed, result = await run_db(_job)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    if not allowed:
        raise HTTPException(status_code=403, detail="Access denied")
    return result


@router.post("/v1/chats")
async def create_chat(
    req: CreateChatRequest,
    user: UserContext | None = Depends(get_current_user),
):
    u = require_auth(user)
    require_agent_access(u, req.agent)
    chat = await run_db(_create_chat_sync, u, req.agent, req.permission_mode)
    from services.apps import catalog
    catalog.announce_new_chat(chat)
    return {"chat": chat}


def _create_chat_sync(u: UserContext, agent: str, permission_mode: str) -> dict:
    # Shared-only agents collapse into ONE shared chat list (synthetic owner).
    from core.session.chat_rebuild import new_chat_mode
    from core.session.visibility import chat_history_owner
    owner = chat_history_owner(agent, u.sub)
    return task_store.create_chat(str(uuid.uuid4()), owner, agent,
                                  new_chat_mode(agent, owner, u.acting_role(agent), permission_mode))


def _mutable_chat(u: UserContext, chat_id: str, action: str) -> dict:
    """The row a rename or delete may touch, or the refusal: 404 for a chat
    that does not exist, 403 when the viewer may not mutate it. One
    executor job, since the checks read the run row of a task chat."""
    chat = task_store.get_chat(chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    act = automations.USE if action == "rename" else automations.STOP
    if not can_access_chat(u, chat) or not can_mutate_chat(u, chat, act=act):
        raise HTTPException(
            status_code=403,
            detail=f"You don't have permission to {action} this chat")
    return chat


@router.patch("/v1/chats/{chat_id}")
async def update_chat(
    chat_id: str,
    req: UpdateChatRequest,
    user: UserContext | None = Depends(get_current_user),
):
    u = require_auth(user)
    chat = await run_db(_mutable_chat, u, chat_id, "rename")
    updates: dict = {}
    if req.title is not None:
        title = _sanitize_title(req.title)
        if not title:
            raise HTTPException(status_code=400, detail="Title cannot be empty")
        updates["title"] = title
        # A manual rename finalizes the title — mark it generated so the one-time
        # LLM title upgrade (services/title_generator.py) never overwrites it.
        updates["title_generated"] = True
    if updates:
        # The row write and its search-row rebuild ride the chat's writer
        # lane, behind any row job of the chat still queued (a turn ending
        # right now); the response waits for it, so the sidebar's refetch
        # and its search read the new title.
        await chat_writer.submit(
            chat_id, functools.partial(task_store.update_chat, chat_id, **updates),
            label="rename")
        if "title" in updates:
            # Fan out to every viewer's sidebar + Active-now widget NOW — a
            # rename must not wait for the next navigation refetch. Pass the
            # ROW's owner (chat_status_targets resolves agent::/task:: owners
            # to the agent's assigned users).
            try:
                from services.notifications import notification_manager
                notification_manager.broadcast_chat_title(
                    chat.get("user_sub") or "", chat_id, updates["title"],
                    agent=chat.get("agent") or "",
                )
            except ImportError:
                logger.debug("rename broadcast failed for %s", chat_id,
                             exc_info=True)
    # Echo the sanitized title so the client renders what was stored.
    return {"status": "ok", "title": updates.get("title")}


# A person's pinned chats (storage/chat/chat_pins.py). Who may pin is who may
# open the chat (can_access_chat), and only a chat of their own history.
_NOT_A_HISTORY_CHAT = "Only a chat in your chat history can be pinned."


def _pin_sync(u: UserContext, chat_id: str) -> None:
    """A chat that does not exist and one the person may not open get the
    same answer."""
    chat = task_store.get_chat(chat_id)
    if not chat or not can_access_chat(u, chat):
        raise HTTPException(status_code=404, detail="Chat not found")
    if not _vis.in_chat_history(chat, u.sub):
        raise HTTPException(status_code=400, detail=_NOT_A_HISTORY_CHAT)
    if not chat_pins.pin(u.sub, chat_id):
        raise HTTPException(status_code=404, detail="Chat not found")


@router.put("/v1/chats/{chat_id}/pinned")
async def pin_chat(
    chat_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Pin a chat for this person alone. Pinning twice keeps the first."""
    u = require_human(user)
    await run_db(_pin_sync, u, chat_id)
    return {"pinned": True}


@router.delete("/v1/chats/{chat_id}/pinned")
async def unpin_chat(
    chat_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Remove this person's own pin. It needs no access to the chat, so a pin
    is never stuck after its person lost the chat, and the answer says
    nothing of the chat."""
    u = require_human(user)
    await run_db(chat_pins.unpin, u.sub, chat_id)
    return {"pinned": False}


# The engine switch (ws/dashboard_dispatch.py) refuses the same window with
# its own sentence; a session still starting is registered nowhere a close
# can reach, so the delete waits for it to exist.
_STILL_STARTING = "This chat is still starting. Wait a moment, then delete it."
# A meeting runs on its parent chat's pump: a delete under it would end the
# meeting mid-round. One that has ended has a done pump and deletes as usual.
_MEETING_RUNNING = "A meeting is running on this chat. Stop it first, then delete the chat."


@router.delete("/v1/chats/{chat_id}")
async def delete_chat(
    chat_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    u = require_auth(user)
    chat = await run_db(_mutable_chat, u, chat_id, "delete")
    # A live/queued run would keep writing rows (and holding a session)
    # against a deleted chat — deliberately an EXISTS over ALL the chat's
    # runs, never "the latest run's status" (a pending run has no started_at
    # and sorts last on a multi-run worker chat).
    if await run_db(task_store.has_live_run, chat_id):
        raise HTTPException(
            status_code=409,
            detail="A task is still running in this chat. Cancel it first, "
                   "then delete the chat.")
    from core.events.stream_pump import _active_pumps
    from core.session import turn_holder as th
    pump = _active_pumps.get(chat_id)
    live_pump = pump is not None and not pump.is_done
    if pump is not None and live_pump and pump.source_type == session_kind.MEETING.source_type:
        raise HTTPException(status_code=409, detail=_MEETING_RUNNING)
    # The hold (its first turn enqueued, not started) counts as starting
    # too: the kick would run on a deleted chat. A one-shot (a wake, a turn
    # continued after a restart) starts until its turn's pump is on the
    # chat: from then its session is in its layer and the close below ends
    # it, a plan review it waits on included.
    if th.taken(chat, (th.GETTING_READY,) if live_pump else (th.GETTING_READY, th.ONESHOT)):
        raise HTTPException(status_code=409, detail=_STILL_STARTING)
    # Deleting a shared chat ends its running turn: its person's or a
    # manager's to do. The removal marks the chat before its first await.
    said = th.delete_refusal(await th.holder(chat), u.acting_sub or "",
                             u.acting_role(chat.get("agent") or ""))
    if said:
        raise HTTPException(status_code=409, detail=said)
    from services.agents import chat_removal
    await chat_removal.remove_chat(chat)
    return {"status": "ok"}


@router.patch("/v1/chats/{chat_id}/dismiss-preview/{file_id}")
async def dismiss_preview(
    chat_id: str,
    file_id: str,
    snapshot_id: str | None = None,
    message_id: int | None = None,
    user: UserContext | None = Depends(get_current_user),
):
    """Dismiss document_preview events for a file_id in a chat. Persisted.

    ``snapshot_id`` / ``message_id`` scope the dismissal to one preview
    instance (a "previous version" block closing itself); with neither, every
    instance for the file is dismissed (the live block's close)."""
    u = require_auth(user)
    count, freed = await run_db(
        _dismiss_preview_sync, u, chat_id, file_id, snapshot_id, message_id)
    if freed:
        from services.media import preview_snapshots

        def _drop() -> None:
            for sid in freed:
                preview_snapshots.delete_snapshot(chat_id, sid)
        await asyncio.to_thread(_drop)
    return {"status": "ok", "dismissed": count}


def _dismiss_preview_sync(u: UserContext, chat_id: str, file_id: str,
                          snapshot_id: str | None, message_id: int | None):
    chat = task_store.get_chat(chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    if not can_access_chat(u, chat):
        raise HTTPException(status_code=403, detail="Access denied")
    return task_store.dismiss_document_previews(
        chat_id, file_id, snapshot_id=snapshot_id, db_message_id=message_id,
    )
