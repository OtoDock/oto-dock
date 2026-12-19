"""Re-adoption: what a machine's report of its sessions brings back after a
proxy restart (``run_recovery``'s second half).

``on_sessions_alive`` takes each reported session the platform still has a
context, a chat and a person's standing for: a parked run's turn and a plain
chat's live turn are replayed through a recovery pump (``_recover_session``)
and the run is finalized from what it wrote; an idle session is re-registered
in its own mode (``_take_back_idle``, ``_other_session``); the rest are closed
on the machine. A run the recovery ends here or in ``run_recovery`` reports to
its delegator through ``_fail_and_report`` and ``_report``. ``run_recovery``
re-exports what its own steps and its readers name.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
from collections.abc import Callable, Collection
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

import psycopg

import config
from core import placement
from core.background import spawn
from core.permission_modes import ASK_MODE
from core.session import session_closing, session_kind
from services.scheduler import cut_turns, run_end
from storage import database as task_store
from storage.automation import run_status
from storage.chat import cut_records, open_turns

if TYPE_CHECKING:
    from core.events.turn_ending import TurnEnding

logger = logging.getLogger("otodock.recovery")

#: Why a run ends when the boot or the pass does not take it up again. A boot
#: compares a live row's reason with this text (``_refused_by_a_boot``).
RUN_CUT = task_store.RUN_CUT_REASON
#: The same for a turn its machine's restart cut, and the sentences of a run
#: the recovery could not take back.
RUN_CUT_MACHINE = "Cut short when its machine restarted"
RUN_NOT_STARTED = "Not started. The platform restarted first."
RUN_MACHINE_NOT_BACK = RUN_CUT + ". Its machine did not come back in time."
#: The same for a turn its machine alone cut, when the machine went away and
#: did not come back within its day (a record whose cause is the machine).
RUN_MACHINE_AWAY = "Cut short when its machine went away. It did not come back within a day."
RUN_SESSION_CLOSED = RUN_CUT + ". Its session could not be taken back."
#: The output of a cut round whose lane goes on with a round its delegator
#: queued: the caller's card says so, and nobody is woken.
CUT_ROUND_WENT_ON = "A restart cut this round. The next round of this lane carries the work on."


# session_id -> parked recovery record. A record may or may not carry a run_id
# (a dashboard-driven continuation turn on a task chat has no scheduler task).
_parked: dict[str, dict] = {}
_lock = asyncio.Lock()
# The runs an adoption of this process drives (``_recover_session``), to its
# last line: the stranded sweep leaves them alone.
_driving: set[str] = set()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _lane_state(run_id: str, chat_id: str) -> tuple[dict | None, bool, int, int]:
    """The run; whether the lane ran again (a newer run of its chat, or
    another round that opened on it: a live run with its session on its row;
    a follow-up that only waits at the lane gate runs after this one); and
    its chat's cursors: the row before the run started
    (``run_recovery.start_cursor``) and the last row now."""
    from services.scheduler.run_recovery import start_cursor
    run = task_store.get_run(run_id)
    newest = (task_store.get_runs_for_chats([chat_id]).get(chat_id) or {}).get("id") or ""
    ran_again = bool(chat_id) and (
        newest != run_id
        or any(r["id"] != run_id and (r.get("session_id") or "")
               for r in task_store.live_delegate_rounds(chat_id)))
    return run, ran_again, start_cursor(run or {}, chat_id), task_store.get_last_chat_message_id(chat_id)


def _round_waits(run_id: str, chat_id: str) -> bool:
    """Another delegated round of the lane is live, opened or still at the
    lane gate: the delegator continued the lane. Synchronous."""
    return bool(chat_id) and any(
        r != run_id for r in task_store.live_delegate_run_ids_for_chat(chat_id))


def _lane_facts(run: dict, chat_id: str, cursor: int, end: int) -> dict[str, Any]:
    """The lane's facts a delegate result carries, as the runner passes them."""
    return {"worker_chat_id": chat_id, "output_cursor": cursor,
            "prompt_text": run.get("prompt_text") or "",
            "run_started_at": run.get("started_at") or "", "turn_end_cursor": end}


def _lane_chat(run: dict) -> str:
    """The chat a run's lane lives in: its own, else the one its task
    continues (a follow-up that never opened its round has none on its row).
    Synchronous."""
    chat_id = run.get("chat_id") or ""
    if chat_id:
        return chat_id
    dyn = task_store.get_dynamic_task(run.get("task_id") or "") or {}
    return dyn.get("target_chat_id") or ""


async def _fail_and_report(run_id: str, chat_id: str, reason: str, *, cause: str = "") -> None:
    """A parked run that will not come back fails with ``reason``, and its
    delegator hears that the restart cut the lane, as from a replay that
    never began (``_finalize_run``): the lane's round, collected as the
    runner collects it, under the restart's ending, so a lane with no report
    says so (``cause``: the record's, a machine's restart is named as one).
    A lane that ran again since, or that another round waits on (its
    delegator continued it: a second "continue it" would double the round),
    is reported to the caller's card alone, as cut and cancelled (the row
    stays failed), waking nobody. A run that never opened its round (no
    session on its row) says that it never started and names the lane it was sent to, with
    nothing collected: the lane's rows are other rounds'. Of two that end a
    run, only the one that failed it reports, and the run's task pages its
    people by its mode (``run_end``)."""
    before = await asyncio.to_thread(task_store.get_run, run_id) or {}
    started = bool(before.get("session_id"))
    # Read before the end, which keeps it as the report's shape for any sender.
    told = await _cut_result(before, run_id, chat_id, started, cause)
    row = await run_end.end(
        run_id, run_end.failed(reason if started else RUN_NOT_STARTED, completed_at=_now()),
        task=await _task_of(before), chat_id=chat_id, shape=told and run_end.result_shape(**told))
    if row is not None and row.get("first_end") and told:
        await _report(before, told.pop("status"), told.pop("words"), told.pop("ending"), **told)


async def _cut_result(run: dict, run_id: str, chat_id: str, started: bool,
                      cause: str) -> dict[str, Any] | None:
    from core.events import turn_ending
    if not started:
        ending = turn_ending.TurnEnding(reason=turn_ending.RESTARTED, detail=turn_ending.NOT_STARTED)
        return {"status": run_status.FAILED, "words": ending.line(), "ending": ending,
                "lane_chat_id": chat_id or await asyncio.to_thread(_lane_chat, run)}
    current, ran_again, cursor, end = await asyncio.to_thread(_lane_state, run_id, chat_id)
    if current is None:
        return None
    detail = turn_ending.MACHINE if cause == cut_records.CAUSE_MACHINE else ""
    ending = turn_ending.TurnEnding(reason=turn_ending.RESTARTED, detail=detail)
    if ran_again or await asyncio.to_thread(_round_waits, run_id, chat_id):
        return {"status": run_status.CANCELLED, "words": CUT_ROUND_WENT_ON, "ending": ending,
                "lane_chat_id": chat_id, "wake": False}
    return {"status": run_status.FAILED, "words": "", "ending": ending,
            **_lane_facts(current, chat_id, cursor, end)}


async def _task_of(run: dict):
    """The run's task as its run runs (``shared.as_run``), None when its row is gone."""
    from services.scheduler import scheduler, shared
    dyn = await asyncio.to_thread(task_store.get_dynamic_task, run.get("task_id") or "")
    return shared.as_run(scheduler._row_to_task(dyn), run) if dyn else None


async def _report(run: dict, final: str, output: str, ending: TurnEnding | None,
                  **lane: Any) -> None:
    """The delegate hand-off of a run the recovery ended (best-effort;
    ``_deliver_task_result`` gates itself on ``on_complete_agent``). The
    result wakes at most at the role the run was started at. A run live at
    a boot that did not catch up (a restore, a downtime past a day) wakes
    nobody, at that boot or a later one (``run_end.send``): its result is
    its delegating chat's card, as a report owed from before such a boot
    is."""
    from services.scheduler import scheduler
    task = await _task_of(run)
    if task is None:
        return
    try:
        await scheduler._deliver_task_result(task, final, output or "", run_id=run["id"],
                                             ending=ending, **lane)
    except Exception:
        logger.exception("Recovery delegate delivery failed for %s", run["id"])


def _placed_here(ctx, machine_id: str) -> bool:
    """A reloaded context belongs to the reporting machine: it names it, or
    it names none while its kind is a machine's (a meeting participant's
    context has that shape, and so has one built on a missing or unreadable
    machine row). A context of the platform's place belongs to no machine."""
    pl = getattr(ctx, "placement", None)
    placed_on = getattr(pl, "machine_id", "") or ""
    if placed_on:
        return placed_on == machine_id
    return getattr(pl, "kind", "") != placement.KIND_LOCAL


def _readopt_state(machine_id: str, session_id: str, chat: dict | None) -> tuple[str, int] | None:
    """The mode and token floor a reported session comes back with, or None
    when it must not come back. A session the platform closed on purpose (an
    idle reap, offboarding, a sign-out, a delete) lost its security context
    when it closed, and the index is written before the close returns, so a
    missing context is the record that it is closed; a context placed on
    another machine is that machine's session. The mode is the index's;
    an index written before modes were persisted falls back to the chat's
    (an unattended session runs ``auto``, a chat its row's mode). A session
    taken back in the same process (its record dropped at a reconnect after
    an expired grace) has no reloaded state: it keeps the mode and floor this
    process holds for it."""
    from core.session import session_kind
    from core.session.session_state import (
        get_session_client_type,
        get_session_security,
        security_context_expired,
    )
    ctx = get_session_security(session_id)
    if ctx is None or not _placed_here(ctx, machine_id):
        return None
    if security_context_expired(session_id):
        return None  # its process's token expired with it
    if _a_cut_call(machine_id, session_id, chat):
        return None  # its call ended: the person's next message builds the chat's session
    mode, floor = _kept_state(session_id)
    if not mode:
        if not session_kind.attended(get_session_client_type(session_id)):
            mode = "auto"
        else:
            mode = (chat or {}).get("permission_mode") or ASK_MODE
    return mode, floor


def _kept_state(session_id: str) -> tuple[str, int]:
    """The mode and token floor the security index kept for a session (the
    floor is the start of the token its process carries, 0 when unknown);
    a session taken back in this process keeps what this process holds."""
    from core.session.session_state import live_state, reloaded_state
    mode, floor = reloaded_state(session_id)
    if not mode and not floor:
        mode, floor = live_state(session_id)
    return mode, int(floor or 0)


def _a_cut_call(machine_id: str, session_id: str, chat: dict | None) -> bool:
    """A session in a chat a call wrote for a person (a Shared-only agent's
    shared chat included) that the index does not record as a chat's,
    placed on this machine, that no call socket of this process holds any
    more: a restart, or a socket that ended without its teardown, ended the
    call. The session index is written behind the security index, so a crash
    can leave a call's context with no kind beside it: only a session
    positively recorded as a chat's comes back. A cut call never does, so
    the person's next message builds the chat's own session on its
    conversation, and it is declined with its context. The agent's
    conversation comes back as before. Whether the session is a call's
    leftover is ``chat_rebuild.calls_leftover``'s answer; this adds that it
    is placed on this machine."""
    from core.session.chat_rebuild import calls_leftover
    from core.session.session_state import get_session_security
    if not calls_leftover(chat, session_id):
        return False
    ctx = get_session_security(session_id)
    return ctx is not None and _placed_here(ctx, machine_id)


def _mark_reported_starting(reported: dict[str, dict], machine_id: str,
                            others: dict[str, dict] | None = None) -> None:
    from core.session.session_manager import capabilities_for_path
    from core.session.session_state import (
        READOPT_MARK_TTL_S,
        get_session_security,
        mark_starting,
    )
    for sid, info in [*reported.items(), *(others or {}).items()]:
        ctx = get_session_security(sid) if sid else None
        if ctx is None or not _placed_here(ctx, machine_id):
            continue
        try:
            caps = capabilities_for_path(info.get("execution_path") or "")
        except ValueError:
            continue
        if caps.runtime.supports_reattach_after_restart or caps.runtime.readopts_idle_session:
            mark_starting(sid, READOPT_MARK_TTL_S)


def _clear_readopt_mark(session_id: str, machine_id: str) -> None:
    """A reported session this recovery will not adopt: its re-adoption
    mark goes now, not at the end of its window. (A chat that already has a
    live pump keeps it: that pump's own start owns the id; and a mark set
    for the machine the context is placed on is that machine's.)"""
    from core.session.session_state import clear_starting, get_session_security
    ctx = get_session_security(session_id)
    if ctx is None or _placed_here(ctx, machine_id):
        clear_starting(session_id)


def lost_standing(machine_id: str, reported: dict[str, dict], *,
                  stops: bool = True, starts: bool = True, setup: bool = True,
                  replays: frozenset[str] = frozenset(),
                  working: Collection[str] = ()) -> dict[str, str]:
    """``_lost_standing`` for a caller outside this module (the terminal
    claim, with ``stops`` False: a Stop never closes a terminal, ``starts``
    False: the claim asks ``start_refusal`` on its admin machine branch
    alone, and ``setup`` False: a terminal a team switch's close waits for
    is taken back as a terminal, and the close follows its turn and its
    unsent text)."""
    return _lost_standing(machine_id, reported, stops=stops, starts=starts, setup=setup,
                          replays=replays, working=working)


#: Why a reported session does not come back, by what the database holds.
LOST_ACCESS = "its person's access changed"
LOST_SIGNED_OUT = "its person was signed out everywhere"
LOST_NO_SEAT = "its person has no seat on the current plan"
LOST_PAUSED = "its agent is paused on the current plan"
LOST_STOPPED = cut_records.STOPPED_BY_PERSON
LOST_ACCOUNT = "an account its tools use left the agent"
LOST_REACH = "the GitHub repositories or Read only it was built with changed"
LOST_SETUP = "whose accounts its chat uses changed"
#: ... and by what a start of its chat would judge now (``start_refusal``).
LOST_ELSEWHERE = "its chat runs on another machine"
LOST_PLACE = "a start of its chat may not run on this machine now"
LOST_FOLDER = "a start of its chat would build another folder now"


def _lost_standing(machine_id: str, reported: dict[str, dict], *,
                   stops: bool = True, starts: bool = True, setup: bool = True,
                   replays: frozenset[str] = frozenset(),
                   working: Collection[str] = ()) -> dict[str, str]:
    """The reported sessions that may not come back, each with its cause,
    whatever the security index's file still says (a close whose removal a
    crash cut leaves its record there): the role the context started with
    outranks the person's role now, or the person lost the agent (the rule
    the offboarding closer applies to held sessions; these are not held yet);
    the person was signed out everywhere after the session's start (its
    token floor, ``_kept_state``); an account its tools were built on left
    the agent and it is a session that removal closes
    (``account_closing.kept_on_leave``: work that runs on is taken back, its
    re-provision withdraws that tool), or the GitHub reach it was built with is
    no longer its row's (``github_apps.reach_moved``); with ``setup``, idle, a team account's
    switch waits to close it (``setup_reload.closes_waiting_for``; a busy one is taken back and
    closed once its answer ends, and so is one of ``replays``, whose turn waits to be replayed:
    its answer lands first); with ``stops``, a person's Stop closed it
    (the run's own session, its cut record settled by the Stop at or after the
    start); or, with ``starts``, a start of its chat now would not build it
    there (``start_refusal``). A start not known (a floor of 0) is judged by
    the role and the accounts. On a hosted install a person with no seat on
    the plan loses every reported session, whatever its start; a paused
    agent loses only the idle ones: a session in ``working`` (a parked run,
    a turn live at the shutdown or replayed) is work under way, which a
    pause never cuts. Synchronous: runs on the DB executor."""
    from auth import license
    from core.session import interactive_session
    from core.session.session_state import get_session_security
    from services.agents import offboarding_sessions as offboard
    from services.remote import account_closing
    contexts = {}
    for sid in reported:
        ctx = get_session_security(sid) if sid else None
        if ctx is not None and _placed_here(ctx, machine_id) and not ctx.is_external:
            contexts[sid] = ctx
    if not contexts:
        return {}
    floors = {sid: _kept_state(sid)[1] for sid in contexts}
    lost = {sid: LOST_ACCOUNT for sid, ctx in contexts.items() if offboard.account_left(ctx) and not (
        account_closing.kept_on_leave(sid, task_store.get_chat_by_session(sid), interactive_session.get(sid),
                                      turn_open=sid in working))}
    from services.oauth import github_apps
    lost.update({sid: LOST_REACH for sid in contexts if sid not in lost and github_apps.reach_moved(sid)})
    if setup:
        from services.remote import setup_reload
        lost.update({sid: LOST_SETUP for sid in setup_reload.closes_waiting_for(
            [sid for sid in contexts if sid not in lost and sid not in replays
             and not reported[sid].get("turn_active")])})
    people = {c.username for c in contexts.values() if c.username}
    if people:
        from auth.providers import session_token_is_current
        rows, by_name = offboard._people(set(), people)
        for sid, ctx in contexts.items():
            if not ctx.username:
                continue
            sub = by_name.get(ctx.username, "")
            if offboard._outranked(ctx.role or "", offboard._role_now(rows, sub, ctx.agent), False):
                lost[sid] = LOST_ACCESS
                continue
            user = (rows.get(sub) or (None, {}))[0]
            if user and license.seat_locked(user):
                lost[sid] = LOST_NO_SEAT
            elif user and floors[sid] and not session_token_is_current(user, {"iat": floors[sid]}):
                lost[sid] = LOST_SIGNED_OUT
    for sid, ctx in contexts.items():
        if sid not in working and license.agent_paused(ctx.agent or ""):
            lost[sid] = LOST_PAUSED
    if stops:
        from services.scheduler import stranded_runs
        for sid, record in cut_records.stopped_sessions(
                [sid for sid in contexts if sid not in lost and floors[sid]]).items():
            settled = _epoch_of(record.get("settled_at") or "")
            if settled is not None and settled >= floors[sid] \
                    and stranded_runs._is_the_runs_own_session(record, sid):
                lost[sid] = LOST_STOPPED
    if starts:
        from storage import remote_store
        machine = remote_store.get_remote_machine(machine_id)
        for sid, ctx in contexts.items():
            if sid in lost:
                continue
            why = start_refusal(machine_id, sid, ctx, task_store.get_chat_by_session(sid), machine)
            if why:
                lost[sid] = why
    return lost


#: The kinds of session a start of a chat builds: a person's chat and a run.
#: A call's, a meeting's and an app's sessions are their own builders'.
_STARTED_KINDS = frozenset({session_kind.DASHBOARD.name, session_kind.TASK.name})


def start_refusal(machine_id: str, session_id: str, ctx, chat: dict | None,
                  machine: dict | None) -> str:
    """Why a start of ``chat`` now would not build the session ``machine_id``
    reported, ``""`` when it would. The place is the chat's pin, asked as
    the build asks it: no pin refuses nothing; the platform's place asks no
    guard, and the reporting machine must serve it (a compute machine); a
    machine must be the reporting one and asks the build's guard
    (``config_builder._placement_refusal`` for a person's chat, with the
    personal machines setting and the lane rule;
    ``task_config_builder._guard_passes`` for a run's session). The person
    is the one the context was built for, at their role now: a start of that
    person now would be admitted at it, so a person promoted since keeps
    their session. The folder is the scope and the person that build would
    mount now, which must be the context's. A store that cannot be read
    refuses nothing: a wrong decline closes a process under its turn.
    Synchronous: the DB executor."""
    from core.session.visibility import VisibilityUnavailable
    if ctx is None or chat is None:
        return ""
    try:
        return _start_refusal(machine_id, session_id, ctx, chat, machine)
    except (psycopg.Error, VisibilityUnavailable):
        logger.warning("Recovery: %s on %s: what a start would judge was not read",
                       session_id[:8], machine_id[:8], exc_info=True)
        return ""


def _start_refusal(machine_id: str, session_id: str, ctx, chat: dict,
                   machine: dict | None) -> str:
    from core.session.session_state import get_session_client_type
    agent = chat.get("agent") or ""
    kind = get_session_client_type(session_id) or (
        session_kind.TASK.name if task_store.get_run_by_session(session_id) is not None
        else _client_type_of(chat))
    if kind not in _STARTED_KINDS:
        return ""
    if (ctx.agent or "") != agent:
        return LOST_FOLDER
    build = _build_of(chat, session_id, ctx, kind)
    if build is None:
        return ""   # its person's standing is ``_lost_standing``'s
    pin = chat.get("execution_target") or ""
    # A machine with no row is no start's to judge: the build asks no guard.
    if pin and machine is not None:
        if not placement.runs_on(pin, machine_id,
                                 platform_machine=placement.machine_is_compute(machine)):
            return LOST_ELSEWHERE
        if not placement.is_local(pin) and not build.may_run_on(machine_id, machine):
            return LOST_PLACE
    if build.scope != ctx.session_scope:
        return LOST_FOLDER
    return ""


@dataclasses.dataclass(frozen=True)
class _Build:
    """What a start of a chat would build a reported session as: the scope
    of the folder a build for the context's person mounts, the person the
    placement is for, and the placement question."""
    scope: str
    person: str
    may_run_on: Callable[[str, dict | None], bool]


def _build_of(chat: dict, session_id: str, ctx, kind: str) -> _Build | None:
    """A start of ``chat`` for the person the context names, or for nobody,
    at that person's role now. Its folder is that build's
    (``visibility.resolve_visibility``: a lane the agent works in as itself
    builds in the agent's folder for a person). Its placement is asked as a
    person's chat asks it (``config_builder._placement_refusal``), and as the
    run asks it for a run's session, a task chat's and the agent's own
    session of a chat a run works in (``task_config_builder._guard_passes``).
    None for a person the store no longer has."""
    from auth.providers import acting_role_of
    from core.config import config_builder
    from core.session import visibility
    from storage.agents import agent_store
    agent = chat.get("agent") or ""
    sub = (task_store.get_user_sub_by_username(ctx.username) or "") if ctx.username else ""
    if ctx.username and not sub:
        return None
    role = acting_role_of(sub, agent) if sub else ""
    lane = chat if sub and visibility.lane_scope(chat) is not None else None
    vis = visibility.resolve_visibility(agent, username=ctx.username or "", user_role=role,
                                        user_sub=sub, agents_work=lane is not None)
    as_run = (kind == session_kind.TASK.name or not ctx.username
              or session_kind.is_task_chat_id(chat.get("id")))
    run = _run_of(chat, session_id) if as_run else None
    if run is not None:
        person, may = _run_guard(run, chat)
        return _Build(vis.mount_scope, person, may)
    default = (agent_store.get_agent(agent) or {}).get("execution_target")

    def _may(machine_id: str, _machine: dict | None) -> bool:
        return not config_builder._placement_refusal(machine_id, sub or None, role, default, lane)
    return _Build(vis.mount_scope, ctx.username or "", _may)


def _run_of(chat: dict, session_id: str) -> dict | None:
    """The run a session is the session of: by its id, else its task chat's
    own, else the newest round of the lane its chat is."""
    run = task_store.get_run_by_session(session_id)
    if run is None and session_kind.is_task_chat_id(chat.get("id")):
        run = task_store.get_run(session_kind.run_id_of_chat(chat.get("id")))
    if run is None:
        from core.session import visibility
        run = visibility.newest_lane_round(chat.get("id") or "")
    return run


def _run_guard(run: dict, chat: dict) -> tuple[str, Callable[[str, dict | None], bool]]:
    """The person a run's start places its session for (its creator for a
    user-scope run, nobody for the agent's), and the guard it asks."""
    from types import SimpleNamespace

    from core.config import task_config_builder as tcb
    agent = chat.get("agent") or ""
    identity = tcb.resolve_task_identity(agent, run.get("scope") or "agent", run.get("created_by"),
                                         cap=run.get("role_cap") or "")
    owner = tcb.worker_machine_owner(SimpleNamespace(
        task_type=run.get("task_type") or "", target_chat_id=chat.get("id") or "",
        created_by=run.get("created_by") or "", agent=agent))

    def _may(_machine_id: str, machine: dict | None) -> bool:
        return tcb._guard_passes(machine, identity, owner, agent=agent)
    return identity.username or "", _may


def _epoch_of(iso: str) -> float | None:
    try:
        when = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


async def on_sessions_alive(machine_id: str, sessions: list[dict],
                            other_sessions: list[dict] | None = None) -> None:
    """A satellite reported its headless sessions post-auth: ``sessions``,
    the live ones of the engines whose turn survives a proxy restart, and
    ``other_sessions`` (0.5.138; None when the frame did not carry it),
    every other one it holds.

    First the records of this machine whose stream an expired grace severed
    are dropped. Then: adopt each parked run whose session the satellite
    still holds (a parked run it does not name waits for ``on_alive_report``);
    adopt plain (non-run) chats with a live turn so their tail lands;
    take back an idle session the platform still has a chat and a context
    for, and close the rest on the satellite.

    First of all the machine's return is judged (``away_day.came_back``):
    back within its day, its doors resume what waited for it; back after
    it, the wakes stored on its chats are not offered (each rides the
    person's next message there, ``delivery.keep_past_day``, done before
    this returns, so before the report's hooks clear the answer), and the
    turns cut there that it no longer holds get the card
    (``cut_turns.machine_reported``)."""
    reported = {s.get("session_id", ""): s for s in sessions}
    others = {s.get("session_id", ""): s for s in (other_sessions or ())
              if s.get("session_id") and s.get("session_id") not in reported}

    # Before the first await: a session the satellite kept alive is live
    # again for the re-adoption window (its context survived the restart in
    # the security index; only an engine whose sessions are re-adopted). The
    # adoption paths clear the mark when they insert or decline.
    _mark_reported_starting(reported, machine_id, others)
    from core.remote import satellite_link
    from core.session.session_state import take_recover_pending
    # Every reported session's replay mark is read now, a parked one's too,
    # so none outlives this report.
    marked = {sid for sid in reported if take_recover_pending(sid)}
    # A turn the restart cut that its machine still holds is replayed even
    # when it finished while the platform was down: the satellite kept it.
    marked |= {sid for sid in reported if cut_turns.waiting(sid)}
    from services.remote import away_day
    try:
        back = await asyncio.to_thread(away_day.came_back, machine_id)
    except Exception:
        # Its mark stays for the next return: this one resumes as within the day.
        logger.exception("Recovery: the return of %s was not judged", machine_id[:8])
        back = None
    if back:
        # A cut turn that waited for it within its day is the pass's again.
        from services.scheduler import continue_pass
        continue_pass.kick()

    from core.session.session_manager import _get_remote_layer
    remote = _get_remote_layer()
    left_to_resume = await _drop_severed(remote, machine_id, reported, others)

    async with _lock:
        # Parked runs for THIS machine.
        mine = {
            sid: rec for sid, rec in _parked.items()
            if rec["machine_id"] == machine_id
        }

    # A session it does not name stays parked with its deadline: only a
    # complete report (``on_alive_report``) says it is gone.
    to_adopt: list[tuple[str, dict, dict]] = []
    for sid, rec in mine.items():
        info = reported.get(sid)
        if info is not None:
            to_adopt.append((sid, rec, info))

    async with _lock:
        for sid, _rec, _info in to_adopt:
            _parked.pop(sid, None)

    async def _decline(sid: str, why: str, *, drop_state: bool = False,
                       incarnation: str = "") -> None:
        """A reported session the platform does not take back: its mark goes
        and its process on the satellite ends, only the object the report
        named (``drop_state``: and the context the index kept for it, when it
        is this machine's, with the session's local caches)."""
        _clear_readopt_mark(sid, machine_id)
        logger.info("Recovery: closing %s on %s (%s)", sid[:8], machine_id[:8], why)
        if remote is not None:
            await remote.close_unadopted(machine_id, sid, incarnation)
        # (free: no start or record owns the id by now; read with no await before)
        if drop_state and session_closing.free(sid):
            # After the machine is told: it ends the process on the word, so
            # a record a crash leaves behind finds nothing to take back.
            _drop_local_state(sid)

    # Adopt parked runs, unless the database says the session may not come back.
    adopting = {sid: info for sid, _rec, info in to_adopt}
    lost_parked = (await asyncio.to_thread(functools.partial(
        _lost_standing, machine_id, adopting, working=set(adopting), replays=frozenset(marked)))
        if to_adopt else {})
    for sid, rec, info in to_adopt:
        state = _readopt_state(machine_id, sid, None)
        if state is None or sid in lost_parked:
            rid = rec.get("run_id")
            if rid:
                await _fail_and_report(rid, rec.get("chat_id") or "", RUN_SESSION_CLOSED)
            await _decline(sid, lost_parked.get(sid) or "no security context for its run",
                           drop_state=sid in lost_parked, incarnation=info.get("incarnation") or "")
            continue
        satellite_link.adoption_begins(machine_id, sid)
        spawn(_recover_session(
            machine_id, sid, info,
            run_id=rec.get("run_id"), chat_id=rec["chat_id"],
            agent=rec["agent"], state=state, cut=cut_turns.claim(sid),
            client_type=_client_type_of(None, rec.get("run_id") or "run"),
        ), name="recover_session", owner="run_recovery")

    # Adopt plain chats whose turn was live at the shutdown (no parked run)
    # so their output lands and the turn closes: a turn the satellite still
    # runs, and one the shutdown marked that finished while the proxy was
    # down (replayed from the satellite's retained turn). Skip anything
    # already live, being spawned or parked. A chat session whose person
    # lost the standing it started with is closed instead (a run is stopped
    # by its own path). Each step looks again at "held or spawning" right
    # before it acts: a person's start may have taken the id meanwhile.
    lost = await asyncio.to_thread(functools.partial(
        _lost_standing, machine_id, {**reported, **others},
        working={sid for sid, info in reported.items() if info.get("turn_active") or sid in marked},
        replays=frozenset(marked)))
    already = {sid for sid, _, _ in to_adopt}
    replayed: set[str] = set()
    for sid, info in reported.items():
        if sid in already or sid in _parked or sid in left_to_resume:
            continue
        if not info.get("turn_active") and sid not in marked:
            continue
        replayed.add(sid)
        if _held_or_spawning(remote, sid):
            _clear_readopt_mark(sid, machine_id)
            continue  # already re-registered, or a start owns it
        incarnation = info.get("incarnation") or ""
        if sid in lost:
            await _decline(sid, lost[sid], drop_state=True, incarnation=incarnation)
            continue
        chat, runs = await asyncio.to_thread(_chat_of, sid)
        if _held_or_spawning(remote, sid):
            continue
        if not chat:
            await _decline(sid, "no chat row",
                           drop_state=_readopt_state(machine_id, sid, None) is not None,
                           incarnation=incarnation)
            continue
        state = _readopt_state(machine_id, sid, chat)
        if state is None:
            await _decline(sid, "closed on purpose, placed on another machine, or a cut call",
                           drop_state=_a_cut_call(machine_id, sid, chat), incarnation=incarnation)
            continue
        satellite_link.adoption_begins(machine_id, sid)
        spawn(_recover_session(
            machine_id, sid, info,
            run_id=None, chat_id=chat["id"], agent=chat.get("agent") or "",
            state=state, cut=cut_turns.claim(sid),
            client_type=_client_type_of(chat, session_id=sid, live_run=runs),
        ), name="recover_session", owner="run_recovery")
        # A team account's switch that waits to close it does so once its answer ends.
        from services.remote import setup_reload
        await setup_reload.taken_back(chat["id"], sid)

    # Idle sessions the satellite kept alive across the restart get
    # re-REGISTERED (registry only — nothing streams). Without this they
    # were invisible to the remote idle reaper and lived forever
    # satellite-side, eating the machine's session capacity until every
    # new spawn failed "at capacity" (a few proxy restarts in a row are
    # enough). With a chat row they become normal idle sessions again, in
    # their own mode and with their own context — resumable, reaped on the
    # standard leash; a session with no chat row, or one the platform
    # closed on purpose, is closed on the satellite.
    if remote is not None:
        # The machine's file policy as it is now, for the sessions taken back
        # idle below (read once per report, off the loop).
        from storage import remote_store
        machine_row = await asyncio.to_thread(remote_store.get_remote_machine, machine_id)
        allow_full_fs = bool((machine_row or {}).get("allow_full_fs"))
        for sid, info in reported.items():
            if (sid in already or sid in replayed or sid in _parked
                    or sid in left_to_resume or info.get("turn_active")):
                continue
            if _held_or_spawning(remote, sid):
                continue
            incarnation = info.get("incarnation") or ""
            if sid in lost:
                await _decline(sid, lost[sid], drop_state=True, incarnation=incarnation)
                continue
            chat, runs = await asyncio.to_thread(_chat_of, sid)
            if _held_or_spawning(remote, sid):
                continue
            if not chat:
                await _decline(sid, "no chat row",
                               drop_state=_readopt_state(machine_id, sid, None) is not None,
                               incarnation=incarnation)
                continue
            state = _readopt_state(machine_id, sid, chat)
            if state is None:
                await _decline(sid, "closed on purpose, placed on another machine, or a cut call",
                               drop_state=_a_cut_call(machine_id, sid, chat), incarnation=incarnation)
                continue
            try:
                # Every satellite that reports sessions_alive names each session's engine.
                if await _take_back_idle(remote, machine_id, sid, info, chat, state,
                                         info.get("execution_path") or "", allow_full_fs,
                                         live_run=runs):
                    logger.info(
                        "Recovery: re-leashed idle session %s on %s (mode %s)",
                        sid[:8], machine_id[:8], state[0])
            except Exception:
                logger.exception(
                    "Recovery: idle adoption failed for %s on %s",
                    sid[:8], machine_id[:8])

        for sid, entry in others.items():
            if sid in left_to_resume:
                continue
            try:
                await _other_session(remote, machine_id, sid, entry, lost, _decline)
            except Exception:
                logger.exception("Recovery: the held session %s on %s failed",
                                 sid[:8], machine_id[:8])

    # This machine is back: redeliver any delegate wakes parked on ITS chats —
    # including idle ones the adopt loops above never touch (a wake stored
    # while the machine was away can only deliver now).
    async def _machine_wake_pass() -> None:
        from services.scheduler import delivery, scheduler as _sched
        try:
            held = remote.session_ids_on(machine_id) if remote is not None else []
            if back is False:
                await delivery.keep_past_day(machine_id, held)
            else:
                await _sched.redeliver_pending_wakes(machine_id=machine_id, session_ids=held)
        except Exception:
            logger.exception(
                "Wake redelivery failed for machine %s", machine_id[:8],
            )
    if back is False:
        await _machine_wake_pass()
    else:
        spawn(_machine_wake_pass(), name="machine_wake_pass", owner="run_recovery")
    spawn(_machine_resume_pass(machine_id, set(reported) | set(others), late=back is False),
          name="machine_resume_pass", owner="run_recovery")


def _held_or_spawning(remote, session_id: str) -> bool:
    """The layer holds the id, or a start of it is in flight (a layer's, a door's)."""
    return session_closing.any_start(session_id) or (remote is not None and (
        session_id in getattr(remote, "_sessions", {}) or remote.is_spawning(session_id)))


def _drop_local_state(session_id: str) -> None:
    """A declined session's context and the platform-side caches kept for it
    (the caches are named by its context, so they go first)."""
    from core.session.session_state import (
        cleanup_session_permission_state,
        get_session_security,
    )
    try:
        from core.remote import remote_file_flow
        remote_file_flow.cleanup_session(session_id)
    except Exception:  # noqa: BLE001  # purging a recovered session's leftovers, the recovery goes on
        logger.warning("Recovery: remote file cache of %s not purged", session_id[:8],
                       exc_info=True)
    ctx = get_session_security(session_id)
    if ctx is not None:
        try:
            from services.mcp import mcp_output_relocation
            mcp_output_relocation.cleanup_session(session_id, ctx.agent, ctx.username)
        except Exception:  # noqa: BLE001  # purging a recovered session's leftovers, the recovery goes on
            logger.warning("Recovery: MCP outputs of %s not purged", session_id[:8],
                           exc_info=True)
    cleanup_session_permission_state(session_id)


async def _drop_severed(remote, machine_id: str, reported: dict[str, dict],
                        others: dict[str, dict]) -> set[str]:
    """The records of this machine whose stream was severed
    (``remote_stream_severed``: the record survives, its queue is not on the
    machine's current link), dropped: the record only, never the satellite's
    process, the context, mode, floor and binding kept. The report then takes
    an idle one back like any idle session. One the report names turn-active
    is returned: no replay (its turn ended when its queue was lost and was
    persisted then), its next turn resumes it."""
    left: set[str] = set()
    if remote is None:
        return left
    for sid in remote.session_ids_on(machine_id):
        if remote.is_spawning(sid) or not remote.remote_stream_severed(sid):
            continue
        try:
            await remote.prepare_resume(sid)
        except Exception:
            logger.exception("Recovery: severed record %s on %s not dropped",
                             sid[:8], machine_id[:8])
            continue
        entry = reported.get(sid) or others.get(sid)
        if entry is not None and entry.get("turn_active"):
            left.add(sid)
            _clear_readopt_mark(sid, machine_id)
        logger.info("Recovery: %s on %s lost its stream to an expired grace; its record "
                    "is dropped", sid[:8], machine_id[:8])
    return left


def _client_type_of(chat: dict | None, run_id: str | None = None, session_id: str = "", *,
                    live_run: bool = False) -> str:
    """The kind an adopted session is recorded under: a run's session is
    the scheduler's; a chat's session the kind the index kept for it (the
    person's own session in a chat a call wrote is a chat's), else a live
    run's (``live_run``: a worker chat's run has this session), else its
    row's (a dashboard chat, a call). Recorded so a later record of the
    session (``continue_pass.session_gone``) reads one; before 2.0 an
    adopted session had none."""
    if run_id or session_kind.is_task_chat_id((chat or {}).get("id")):
        return session_kind.TASK.name
    from core.session.session_state import get_session_client_type
    kept = session_id and get_session_client_type(session_id)
    if kept:
        return kept
    return session_kind.TASK.name if live_run else session_kind.of_chat(chat).name


def _chat_of(session_id: str) -> tuple[dict | None, bool]:
    """A reported session's chat, and whether a live run has the session
    (``_client_type_of``). Synchronous: the DB executor."""
    chat = task_store.get_chat_by_session(session_id)
    run = task_store.get_run_by_session(session_id) if chat else None
    return chat, run is not None and run_status.is_live(run.get("status"))


def _adopted_model(chat: dict, execution_path: str, reported: str) -> str:
    """The model an adopted session runs on: the chat's when its engine
    serves it, else the one the satellite reported. Synchronous: call it on
    the DB executor."""
    model = (chat or {}).get("model") or ""
    if reported and model != reported and config.successor_model(reported) == model:
        # The first start moved the chat off a retired id while its process
        # lived. The process is the engine it started on, which may not run
        # the successor: it keeps its own model, priced as its successor, and
        # the chat's next process starts on the chat's model.
        return reported
    if model:
        try:
            from storage.billing import subscription_store
            if any((m.get("model_id") or "") == model
                   for m in subscription_store.list_models(execution_path)):
                return model
        except psycopg.Error:
            logger.debug("model check failed for %s", execution_path, exc_info=True)
    return reported or model


async def _take_back_idle(remote, machine_id: str, sid: str, entry: dict, chat: dict,
                          state: tuple[str, int], path: str, allow_full_fs: bool, *,
                          live_run: bool = False) -> bool:
    """An idle session of a report is its chat's again, on the chat's model: the
    machine sends its own at every turn, so one swapped meanwhile reaches it
    here. A satellite older than 0.5.171 names no thread, model or tools."""
    reported = entry.get("model") or ""
    model = await asyncio.to_thread(_adopted_model, chat, path, reported)
    if not await remote.adopt_idle_session(
            machine_id=machine_id, session_id=sid, execution_path=path,
            agent_name=chat.get("agent") or entry.get("agent_slug") or "",
            use_native_permissions=bool(entry.get("use_native_permissions")),
            mode=state[0], token_floor=state[1], resume_handle=entry.get("resume_handle") or "",
            model=model, used_mcps=entry.get("mcp_servers") or (), allow_full_fs=allow_full_fs,
            client_type=_client_type_of(chat, session_id=sid, live_run=live_run),
            incarnation=entry.get("incarnation") or ""):
        return False
    if reported and model != reported:
        try:
            await remote.change_model(sid, model)
        except Exception:  # noqa: BLE001  # the session is back, its next model pick reaches it
            logger.warning("Recovery: session %s kept its machine's model", sid[:8], exc_info=True)
    return True


async def _other_session(remote, machine_id: str, sid: str, entry: dict,
                         lost: dict[str, str], decline) -> None:
    """One ``other_sessions`` entry: an idle session of an engine that takes
    one back, with a thread to resume, its chat on this engine and machine,
    its person's standing and its context, is taken back; anything else is
    closed on the satellite by the incarnation the report named."""
    from core.session.session_manager import (
        capabilities_for_path,
        resolve_execution_path,
    )
    if _held_or_spawning(remote, sid):
        return
    path = entry.get("execution_path") or ""
    try:
        takes_back = capabilities_for_path(path).runtime.readopts_idle_session
    except ValueError:
        takes_back = False
    why, drop, chat, state, runs = "", False, None, None, False
    if not entry.get("alive"):
        why = "its process is not running"
    elif entry.get("turn_active"):
        why = "a turn nobody follows is running"
    elif not takes_back:
        why = f"{path or 'an unknown engine'} is not taken back"
    elif not entry.get("resume_handle"):
        why = "no thread to resume"
    elif sid in lost:
        why, drop = lost[sid], True
    else:
        chat, runs = await asyncio.to_thread(_chat_of, sid)
        pin = (chat or {}).get("execution_target") or ""
        from storage import remote_store
        machine = await asyncio.to_thread(remote_store.get_remote_machine, machine_id) if chat else None
        if not chat:
            why, drop = "no chat row", _readopt_state(machine_id, sid, None) is not None
        elif resolve_execution_path(chat.get("agent") or "",
                                    chat.get("execution_path") or "") != path:
            why = "its chat runs another engine"
        elif pin and not placement.runs_on(pin, machine_id,
                                           platform_machine=placement.machine_is_compute(machine)):
            why = "its chat runs on another machine"
        else:
            state = _readopt_state(machine_id, sid, chat)
            if state is None:
                why = "closed on purpose, placed on another machine, or a cut call"
                drop = _a_cut_call(machine_id, sid, chat)
    if why:
        if not _held_or_spawning(remote, sid):
            await decline(sid, why, drop_state=drop, incarnation=entry.get("incarnation") or "")
        return
    chat, state = cast("dict", chat), cast("tuple[str, int]", state)  # no why: the last branch set both
    if await _take_back_idle(remote, machine_id, sid, entry, chat, state, path,
                             bool((machine or {}).get("allow_full_fs")), live_run=runs):
        logger.info("Recovery: took back the idle %s session %s on %s (mode %s)",
                    path, sid[:8], machine_id[:8], state[0])


async def _unseen_for_its_review(remote, sid: str) -> bool:
    """A background command of the session ended while the platform was away
    (a line the machine kept resolved it at the take-back) and its engine
    does not review by itself: the platform's monitor brings its review. An
    engine that wakes itself (Claude Code) reviews it on its own, and a
    monitor armed beside it would pay for a second review."""
    from core.events.bg_command_state import peek_bg_command_registry
    from core.events.pump_bg_monitors import _self_wakes
    reg = peek_bg_command_registry(sid)
    return bool(reg is not None and reg.unsurfaced_count and not await _self_wakes(remote, sid))


async def _machine_resume_pass(machine_id: str, reported: set[str], *, late: bool = False) -> None:
    """The machine is back: what its blip left waiting resumes, beside the
    wake replay (which waits on every replayed turn). A background monitor
    rides out the grace, and one that outlived it has exited (the registries
    keep the still-running jobs): monitors are armed again for each session
    the satellite reported with its stream attached whose chat takes the
    chat contract (an ordinary chat, a worker or task chat outside its run's
    report). And the chats on the machine holding queued messages get their
    delivery armed: a start that fell in the gap deferred them, and nothing
    else would send them before the chat's next turn ends; their chips stop
    saying the machine is reconnecting. ``late``: the machine came back
    after its day (``away_day.came_back``), and nothing that waited for it
    goes out by itself: the messages go back to their people, their text
    kept on the undelivered card (``input_queue.PAST_DAY``)."""
    from core.events import input_queue
    from core.events.pump_bg_monitors import arm_bg_monitors
    from core.session import background_leash
    from core.session.session_manager import _get_remote_layer
    from services.scheduler import lanes
    remote = _get_remote_layer()
    on_machine: list[str] = []
    try:
        if remote is not None:
            on_machine = remote.session_ids_on(machine_id)
        for sid in on_machine:
            if sid not in reported or remote.remote_stream_severed(sid):
                continue
            if (not background_leash.background_pending_count(sid)
                    and not await _unseen_for_its_review(remote, sid)):
                continue
            chat = await asyncio.to_thread(task_store.get_chat_by_session, sid)
            if lanes.takes_chat_contract(chat, sid):
                arm_bg_monitors(remote, sid, cast("dict", chat)["id"])  # the contract needs a chat row
    except Exception:
        logger.exception("Resume pass: monitors failed for machine %s", machine_id[:8])
    # A team switch's close that waits for a session of this machine, or for
    # a chat a message waits in there, goes first.
    from services.remote import setup_reload
    setup_reload.look_again_on(machine_id)
    try:
        for chat_id in await asyncio.to_thread(
                task_store.list_chats_with_waiting_input, machine_id, on_machine):
            if late:
                await input_queue.return_all(chat_id, input_queue.PAST_DAY)
                continue
            input_queue.clear_waiting(chat_id)
            # A message that waited on this machine's unanswered probe before
            # it dropped waits for nothing now either.
            input_queue.clear_waiting(chat_id, input_queue.WAITING_MACHINE)
            setup_reload.look_again(chat_id)
            input_queue.arm(chat_id)
    except Exception:
        logger.exception("Resume pass: queued messages failed for machine %s",
                         machine_id[:8])


async def _recover_session(
    machine_id: str, session_id: str, info: dict,
    *, run_id: str | None, chat_id: str, agent: str,
    state: tuple[str, int] = ("", 0), cut: dict | None = None,
    client_type: str = "",
) -> None:
    """Drive the adopted turn through a recovery pump, then finalize the run.
    ``cut``: the turn's waiting closing-row entry (``cut_turns.claim``), held
    by this adoption until ``replay_settled``. Its open-turn record is taken
    before the replay pump writes its own, and the replay's first event
    decides (``_settle_cut``). A parked run whose turn is not adopted after
    all (the chat streams already, no remote layer) was taken out of the
    parked set for this adoption: nothing else would end it, so it fails here
    with its report. So does one whose adoption meets an exception while it
    still holds its claim: the claim is closed with its card, never left
    held. A claim already handed back is the pass's, and so is its run. While
    this runs, the run is driven (``_driving``): the stranded sweep leaves it
    alone."""
    if run_id:
        _driving.add(run_id)
    try:
        await _recover_session_turn(machine_id, session_id, info, run_id=run_id,
                                    chat_id=chat_id, agent=agent, state=state, cut=cut,
                                    client_type=client_type)
        from auth import license
        if not run_id and license.agent_paused(agent):
            # Its turn under way was taken back; the paused agent's chat
            # closes once that turn is over, as the pause's live half does.
            from services.remote import chat_reload
            chat_reload.close_when_idle(chat_id, reason=license.PAUSE_CLOSE)
    except Exception:
        logger.exception("Recovery: the adoption of %s on %s failed", session_id[:8],
                         machine_id[:8])
        if cut_turns.holds(cut):
            await cut_turns.close_claimed(cut)
        if run_id and not (cut or {}).get("handed_back"):
            await _fail_and_report(run_id, chat_id, RUN_SESSION_CLOSED)
    finally:
        if run_id:
            _driving.discard(run_id)
        # Off its way to a binding, whatever it reached (``adopt_session``
        # says so itself once it restored one).
        from core.remote import satellite_link
        satellite_link.adoption_ends(machine_id, session_id)


async def _recover_session_turn(
    machine_id: str, session_id: str, info: dict,
    *, run_id: str | None, chat_id: str, agent: str,
    state: tuple[str, int], cut: dict | None, client_type: str,
) -> None:
    from core.events.stream_pump import ChatStreamPump, _active_pumps
    from core.session.session_manager import _get_remote_layer

    # Never double-drive a chat already streaming (a user's warmup may have
    # re-registered it while we were dispatching).
    existing = _active_pumps.get(chat_id)
    if existing is not None and not existing.is_done:
        logger.info(
            "Recovery: chat %s already has a live pump — skipping adopt",
            chat_id[:16],
        )
        await cut_turns.close_claimed(cut)
        if run_id:
            await _fail_and_report(run_id, chat_id, RUN_SESSION_CLOSED)
        return

    layer = _get_remote_layer()
    if layer is None:
        _clear_readopt_mark(session_id, machine_id)
        await cut_turns.close_claimed(cut)
        if run_id:
            await _fail_and_report(run_id, chat_id, RUN_SESSION_CLOSED)
        return
    taken = await _take_cut(chat_id, cut)
    if run_id and not await _run_is_live(run_id):
        # A person stopped the run after this adoption claimed its turn
        # (``stranded_runs.stop``). The Stop left the session to the adoption
        # in flight, so the adoption declines it: the process on the machine
        # ends (only the object the report named) and nothing is replayed.
        # The engine does not go on for the rest of a turn nobody wants.
        logger.info("Recovery: run %s is no longer live, closing %s on %s instead of "
                    "adopting its turn", run_id, session_id[:8], machine_id[:8])
        _clear_readopt_mark(session_id, machine_id)
        await cut_turns.close_claimed(cut)
        await layer.close_unadopted(machine_id, session_id, info.get("incarnation") or "")
        # After the machine is told, as a declined report's (``_decline``).
        if session_closing.free(session_id):
            _drop_local_state(session_id)
        return
    closed = False      # the replay never began: the cut turn got its closing row
    began = False       # the machine still held the turn: the replay writes it

    command_id = info.get("command_id", "")
    use_native = bool(info.get("use_native_permissions"))
    event_queue: asyncio.Queue = asyncio.Queue()

    async def _produce():
        from core.events.common_events import (
            DONE,
            ERROR,
            PRODUCER_DONE,
            TEXT,
            CommonEvent,
        )
        from core.remote.remote_resume import REPLAY_BEGIN
        nonlocal closed, began
        settled = False
        if not run_id:
            await read_scope(pump)
        try:
            async for event in layer.adopt_session(
                machine_id=machine_id, session_id=session_id,
                agent_name=agent, command_id=command_id,
                execution_path=info.get("execution_path") or "",
                use_native_permissions=use_native,
                mode=state[0], token_floor=state[1],
                resume_handle=info.get("resume_handle") or "",
                model=info.get("model") or "",
                used_mcps=info.get("mcp_servers") or (),
                client_type=client_type,
                incarnation=info.get("incarnation") or "",
            ):
                if not settled:
                    settled = True
                    began = event.type not in (DONE, ERROR)
                    truncated = (bool(event.data.get("truncated"))
                                 if event.type == REPLAY_BEGIN else False)
                    closed = await _settle_cut(chat_id, taken, began=began,
                                      errored=event.type == ERROR or _cut_unbegun(began))
                    if began:
                        # The rows saved before the cut stay: the replay
                        # writes only what they do not hold, and a truncated
                        # one its mark only when rows are missing between the
                        # two. With no such rows the mark is the turn's first
                        # block.
                        marker = str(event.data.get("marker") or "") if truncated else ""
                        overlap = await _kept_rows(chat_id, taken, marker)
                        if overlap is not None:
                            pump.replay_overlap = overlap
                        elif marker:
                            await event_queue.put(CommonEvent(type=TEXT, data={"content": marker}))
                if event.type != REPLAY_BEGIN:
                    await event_queue.put(event)
        except Exception as e:  # the producer turns any failure into an error event for the pump
            logger.exception("Recovery producer failed for %s", session_id[:8])
            settled = True
            await event_queue.put(CommonEvent(type=ERROR,
                                              data={"message": str(e)}))
        finally:
            if not settled:
                closed = await _settle_cut(chat_id, taken, began=False, errored=_cut_unbegun(False))
            await event_queue.put(CommonEvent(type=PRODUCER_DONE, data={}))

    def _cut_unbegun(began_: bool) -> bool:
        """Its machine came back without the session before the replay
        began (the report's reader marked the chat the pass's): the turn
        goes back to the pass, as once the replay runs, and gets no card."""
        from core.events.stream_pump import _pass_takes
        if began_ or chat_id not in _pass_takes:
            return False
        pump.cut_by_machine = True
        return True

    # A re-adopted run's usage goes to whoever pays, as its own pump's: read
    # before the producer starts, so no await falls between its start and
    # the pump's registration. A turn with no run reads it as its producer's
    # first step, by the session's own kind (a lane's wake is a task's).
    from core.config import spender
    from core.events.pump_rows import read_scope
    from core.session.visibility import SCOPE_AGENT
    scope = await asyncio.to_thread(spender.run_bucket, run_id) if run_id else SCOPE_AGENT
    producer = asyncio.create_task(_produce())
    from core.session.session_state import get_permission_queue
    pump = ChatStreamPump(
        chat_id=chat_id,
        session_id=session_id,
        producer=producer,
        event_queue=event_queue,
        perm_queue=get_permission_queue(session_id),
        scope=scope,
        source_type=(session_kind.TASK if run_id else session_kind.DASHBOARD).source_type,
    )
    # The replayed turn is the run's: a machine that loses the session under
    # it leaves the run to the pass by this name. No ``TaskRun`` follows this
    # pump, so a limit keeps its card (there is nobody to take its round).
    pump.run_id = run_id or ""
    pump.limit_round_taken = bool(run_id)
    # The replayed turn is typed by whoever typed the turn its record kept.
    pump.typed_by = taken.typist if taken is not None else ""
    # The holder's own pump: a machine that cuts it is read from it.
    cut_turns.drives(cut, pump)
    _active_pumps[chat_id] = pump
    pump.start()
    logger.info(
        "Recovery: adopting turn for chat=%s session=%s run=%s",
        chat_id[:16], session_id[:8], run_id or "(none)",
    )
    # asyncio.wait, not the task: cancelling this coroutine at shutdown must
    # never cancel the adopted pump (its chat stays recoverable).
    await asyncio.wait({cast("asyncio.Task", pump._task)})  # start() set it
    if not cast("asyncio.Task", pump._task).cancelled() and cast("asyncio.Task", pump._task).exception() is not None:
        logger.error("Recovery pump error for chat %s", chat_id[:16],
                     exc_info=cast("asyncio.Task", pump._task).exception())

    await cut_turns.replay_settled(cut, began=began)
    if run_id:
        await _finalize_run(run_id, chat_id, cut_short=closed, pump=pump)


async def _run_is_live(run_id: str) -> bool:
    run = await asyncio.to_thread(task_store.get_run, run_id)
    return run is not None and run_status.is_live(run.get("status"))


async def _take_cut(chat_id: str, cut: dict | None) -> open_turns.Taken | None:
    """The claimed cut turn's record, taken on the chat's lane before the
    replay pump writes its own: its early ranges and its start, None when
    there is none."""
    if cut is None:
        return None
    from core.events import chat_writer
    try:
        return await chat_writer.submit(chat_id, functools.partial(
            open_turns.take_record, chat_id, cut["token"]), label="turn_replay_take")
    except Exception:  # the replay goes on: at worst it repeats rows a checkpoint saved
        logger.exception("Recovery: chat %s: the cut turn's record was not taken", chat_id[:16])
        return None


async def _kept_rows(chat_id: str, taken: open_turns.Taken | None, marker: str):
    """The walk a replay's pump saves through
    (``core/events/replay_overlap.ReplayOverlap``): the rows the cut turn
    saved before the cut, read on the chat's lane. None when the turn saved
    none (the record was not taken, no checkpoint ran) or they could not be
    read: the replay then writes all it has."""
    if taken is None or not taken.early:
        return None
    from core.events import chat_writer
    from core.events.replay_overlap import ReplayOverlap
    try:
        rows = await chat_writer.submit(chat_id, functools.partial(
            task_store.chat_rows_in_ranges, chat_id, taken.early), label="turn_replay_early")
    except Exception:  # the replay goes on: at worst it repeats rows a checkpoint saved
        logger.exception("Recovery: chat %s: the rows saved before the cut were not read",
                         chat_id[:16])
        return None
    if not rows:
        return None
    logger.info("Recovery: chat %s: a replay, %d row(s) saved before the cut stay",
                chat_id[:16], len(rows))
    return ReplayOverlap(rows, marker)


async def _settle_cut(chat_id: str, taken: open_turns.Taken | None, *,
                      began: bool, errored: bool) -> bool:
    """The replay's first event decides the cut turn's early rows, before the
    replay writes anything: a replay, truncated or not, keeps them and writes
    only what they do not hold (``_kept_rows``: a row saved before the cut
    holds its tool's result, which the replay cannot give again); no replay
    at all keeps them and writes the closing row (an error's own card ends
    the turn instead). True when it wrote the closing row."""
    if taken is None or began or errored:
        return False
    try:
        await cut_turns.close_taken(chat_id, taken.started_at)
        return True
    except Exception:  # the replay goes on
        logger.exception("Recovery: chat %s: the cut turn's early rows were not settled", chat_id[:16])
    return False


async def _finalize_run(run_id: str, chat_id: str, *, cut_short: bool = False,
                        pump=None) -> None:
    """Complete a recovered run: persist the collected output + cost, then
    fire the delegate callback if any. Called after the recovery pump ends.
    ``cut_short``: the replay never began and the chat got the restart's
    closing row: the run fails with the same ending, its callback says so.
    ``pump``: the replay's. A turn its machine cut (the machine came back
    without the session) is no verdict: the run is left as it is for the
    continue pass, which reopens it (the replay's end handed its record back,
    ``cut_turns.replay_settled``). A replayed turn ends the run as a live
    run's turn does: a person's Stop (its ``stopped`` ending) as stopped by
    them, an engine's usage limit or refusal as the engine's own end, any
    other typed ending as failed."""
    from core.events import turn_ending
    from services.scheduler import scheduler
    if pump is not None and getattr(pump, "cut_by_machine", False):
        logger.info("Recovery: run %s left for the continue pass, its machine cut the "
                    "replayed turn", run_id)
        return
    ending = turn_ending.TurnEnding(reason=turn_ending.RESTARTED) if cut_short else None
    if ending is None and pump is not None:
        ending = getattr(pump, "last_ending", None)
    run = await asyncio.to_thread(task_store.get_run, run_id)
    if not run or not run_status.is_live(run.get("status")):
        return  # already terminal (a concurrent path finished it)
    _run, _again, cursor, end = await asyncio.to_thread(_lane_state, run_id, chat_id)
    output = await asyncio.to_thread(scheduler._collect_task_output, chat_id, cursor)
    chat_row = await asyncio.to_thread(task_store.get_chat, chat_id) or {}
    cost = chat_row.get("total_cost") or 0
    fields = dict(output_text=output[:10000] if output else "", completed_at=_now(),
                  cost_usd=cost if cost > 0 else None, chat_id=chat_id)
    final, ends = await _replayed_end(run_id, ending, output, pump, fields)
    row = await run_end.end(run_id, ends, task=await _task_of(run), chat_id=chat_id)
    if row is None or not row.get("first_end"):
        return
    logger.info("Recovery: run %s %s after re-adopt", run_id, final)
    await _report({**run, "id": run_id}, final, output, ending,
                  **_lane_facts(run, chat_id, cursor, end))


async def _replayed_end(run_id: str, ending: TurnEnding | None, output: str, pump,
                        fields: dict[str, Any]) -> tuple[str, run_end.Ending]:
    """The delegator's status and the run's end for a replayed turn, by the
    one table a live run's turn ends by (``run_end.of_turn``): its typed
    ending, a usage-limit notice its output ended on, its pump's engine
    error, a check that did not pass."""
    from services.scheduler import lanes
    error = (getattr(pump, "last_error", "") or "").strip() or None
    return await run_end.of_turn(run_id, ending, limit_line=lanes._limit_notice(output),
                                 error=error, **fields)
