"""Who a server-originated prompt wakes a chat as: the person a delegate
result runs as, their role, the standing gate, and the visibility of the
session it respawns. One rule of whose role a wake carries
(``wake_role``), asked of a wake's record and its chat, live and from the
store alike: the live delivery (``resolve_delivery_person``, shared by the
delivery ladder in ``delivery.py`` and the result-files attach in
``services/delegation/result_files.py``, whose destination tree follows the
same person, and the continuation fire in ``firing.py``), the wake sweep
(``delivery._sweep_identity``) and a start after its slot's wait
(``wake_session._role_after_wait``).

One piece of the task scheduler. Every ``core.*`` import that is not a leaf
stays function-local so the standalone scheduler can import this package
without the platform.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from auth import roles
from core.session.visibility import is_synthetic_owner, is_task_chat_owner
from storage import database as task_store

if TYPE_CHECKING:
    from core.session.visibility import VisibilityResolution


def _standing_of(sub: str, agent: str) -> str:
    """A person's current standing on the agent: ``roles.NO_ACCESS`` when
    they hold none, ADMIN for a platform admin, else their row. Once the
    standing gate passed it is the role the dashboard reads for them
    (``acting_role_of``). Synchronous: call it on the DB executor."""
    from auth.providers import effective_role_of
    return effective_role_of(sub, agent)


def _wake_refused(standing: str, *, shared: bool) -> bool:
    """A person gets no wake when they no longer hold the agent, and on a
    Shared-only chat (it runs from the agent's own state) when they are below
    the editor tier: offboarding treats that as gone from the agent too."""
    return standing == roles.NO_ACCESS or (shared and not roles.can_edit(standing))


def _shared_chat_person(chat: dict | None, created_by: str | None) -> str:
    """The person a delivery into a Shared-only chat runs as: the one its task
    row recorded (a continuation's creator, the person whose session delegated
    the work), when the chat is the agent's shared history and the agent is
    Shared-only now. "" when no person is on record (a session without one
    records the agent's own slug) or the chat is of another kind (a chat
    left from before a mode change keeps the agent's identity: its
    conversation lives where it was written). Any agent's slug is nobody,
    even one equal to a user's id. Synchronous: call it on the DB
    executor."""
    from core.session.visibility import is_shared_only, shared_chat_owner
    from storage.agents import agent_store
    agent = (chat or {}).get("agent") or ""
    if (not agent or not created_by or created_by == agent
            or (chat or {}).get("user_sub") != shared_chat_owner(agent)
            or not is_shared_only(agent) or agent_store.agent_exists(created_by)):
        return ""
    return created_by


def _wake_visibility(agent: str, username: str, role: str,
                     user_sub: str | None, *, agents_work: bool = False) -> "VisibilityResolution":
    """The visibility of a respawned session, from the same inputs as its
    security context (``build_delivery_security_context``): the person's own
    tree for a personal chat, the agent scope with the person present on a
    Shared-only agent and in a chat the agent works in as itself
    (``agents_work``), the agent scope with nobody otherwise. Synchronous:
    call it on the DB executor."""
    from core.session.visibility import SCOPE_AGENT, SCOPE_USER, resolve_visibility
    return resolve_visibility(
        agent, username=username, user_role=role or "", user_sub=user_sub or "",
        scope_override=SCOPE_USER if user_sub else SCOPE_AGENT,
        agents_work=agents_work,
    )


def _lane_round_person(chat: dict) -> tuple[str, str, bool] | None:
    """Who a turn nobody typed in a chat the agent works in as itself
    (``visibility.lane_scope``) runs as, whoever owns the chat: who its
    newest round is. On the delegator's own computer, the chat's place, the
    delegator at their role, as the round runs there
    (``task_config_builder.worker_machine_owner``), refused below the editor
    tier as that round's start is. Anywhere else nobody, at the round's
    role. ``(person, role, refused)``, None for any other chat. Synchronous:
    call it on the DB executor."""
    from core import placement
    from core.session.visibility import SCOPE_AGENT, lane_scope, newest_lane_round
    if lane_scope(chat) is None:
        return None
    from core.config.task_config_builder import resolve_task_identity
    from storage import remote_store
    agent = chat.get("agent") or ""
    run = newest_lane_round(chat.get("id") or "") or {}
    by = run.get("created_by") or ""
    machine_id = placement.machine_of(chat.get("execution_target") or "")
    if by and placement.owner_of(remote_store.get_remote_machine(machine_id) if machine_id else None) == by:
        from auth.providers import acting_role_of
        role = acting_role_of(by, agent)
        return by, role, not roles.can_edit(role)
    return "", resolve_task_identity(agent, SCOPE_AGENT, by or None, cap=run.get("role_cap") or "").role, False


@dataclass(frozen=True)
class WakeRole:
    """Who one wake runs as, and at which role (``wake_role``)."""

    person: str          # "" when the wake runs as nobody
    role: str            # the role it runs at, "" when refused
    shared: bool         # the delegating person of a Shared-only shared chat
    refused: bool        # the person may not be woken: nothing is warmed or kept
    standing: str = ""   # the person's effective role on the agent (NO_ACCESS when none)
    agents_work: bool = False  # a chat the agent works in as itself: the wake's scope is the agent's


def _own_work_role(agent: str, cap: str) -> str:
    """The role a run of the agent's own work starts at on ``agent``
    (``resolve_task_identity`` at the agent's scope, with no person: admin
    on an admin-only agent, else manager), at most at ``cap``. Synchronous:
    the DB executor."""
    from core.config.task_config_builder import resolve_task_identity
    from core.session.visibility import SCOPE_AGENT
    return resolve_task_identity(agent, SCOPE_AGENT, None, cap=cap).role


def wake_role(record: Mapping[str, Any], chat: Mapping[str, Any]) -> WakeRole:
    """Whose role one wake runs at: the one rule, live and from the store
    alike. ``record`` is the wake as the store keeps it (its ``person``,
    ``role``, ``by``, ``cap`` and ``run_id``); ``chat`` is the row of the
    chat it wakes. A caller that already holds the person (a start after its
    slot's wait) hands the agent alone (``{"agent": ...}``), so the record's
    person stands.

    - A chat the agent works in as itself runs as its newest round is
      (``_lane_round_person``), whoever owns it.
    - A person's own chat runs as its owner, any other chat as the record's
      person: at their role now, the one the dashboard reads for them (on a
      Shared-only chat their effective role, which is the same). Refused
      when they no longer hold the agent, and on a Shared-only chat below
      the editor tier.
    - A wake of nobody with a creator (``by``, a person, never an agent's
      name) runs at the creator's role now (``acting_role_of``: a platform
      admin is admin on every agent).
    - A wake of nobody with no creator runs at the role a run of the
      agent's own work starts at, when it is a run's; a record of no run
      (a continuation's, one stored before records named their run) keeps
      the role it stored, else the chat kind's default (a task chat or
      none: manager; a shared or phone chat: viewer).

    Every answer is at most the record's ``cap``. Synchronous: call it on
    the DB executor."""
    from auth.providers import acting_role_of
    from core.session import chat_rebuild
    agent = chat.get("agent") or ""
    cap = record.get("cap") or ""

    def _capped(role: str) -> str:
        return roles.capped(role, cap) if cap and role else role

    lane = _lane_round_person(dict(chat)) if chat.get("id") else None
    if lane is not None:
        person, role, refused = lane
        return WakeRole(person, "" if refused else _capped(role), False, refused,
                        role if person else "", agents_work=True)
    owner = chat.get("user_sub") or ""
    person = owner if owner and not is_synthetic_owner(owner) else (record.get("person") or "")
    if person:
        shared = bool(_shared_chat_person(dict(chat), person))
        standing = _standing_of(person, agent)
        if _wake_refused(standing, shared=shared):
            return WakeRole(person, "", shared, True, standing)
        return WakeRole(person, _capped(standing), shared, False, standing)
    creator = chat_rebuild.wake_creator(record.get("by") or "", agent)
    if creator:
        return WakeRole("", _capped(acting_role_of(creator, agent)), False, False)
    if record.get("run_id"):
        return WakeRole("", _own_work_role(agent, cap), False, False)
    stored = record.get("role") or ""
    if not stored:
        stored = roles.MANAGER if not owner or is_task_chat_owner(owner) else roles.VIEWER
    return WakeRole("", _capped(stored), False, False)


@dataclass(frozen=True)
class DeliveryPerson:
    """Who a delegate result wakes the delegating chat as."""

    person: str          # "" when the delivery runs as nobody
    role: str            # the role the wake runs at, at most the work's cap
    shared: bool         # the delegating person of a Shared-only shared chat
    refused: bool        # the standing gate refused the person: nothing is warmed
    chat: dict | None    # the chat the delivery targets (by id, else by session)
    standing: str = ""   # the person's effective role on the agent (NO_ACCESS when none)
    agents_work: bool = False  # a chat the agent works in as itself: the wake's scope is the agent's


async def resolve_delivery_person(chat_id: str | None, session_id: str,
                                  created_by: str | None, scope: str,
                                  agent: str, *, cap: str = "",
                                  run_id: str = "", role: str = "") -> DeliveryPerson:
    """The live delivery's question to ``wake_role``, of the record it would
    store: a result's (``delivery._do_deliver``) and a scheduled
    continuation's (``firing._fire_continuation``). The chat decides who
    wakes, not the worker's scope: a Shared-only agent's shared chat wakes
    as the person whose session delegated or scheduled the work (the row's
    ``created_by``), a chat a person owns as its owner, a chat the agent
    works in as itself as its round is, any other chat (a task or phone
    chat, none at all) by the worker's scope rule: its creator for a
    user-scope worker, else nobody, at its creator's role or the role its
    run started at. ``cap`` is the role the work keeps, ``run_id`` the run
    whose result this is, and ``role`` the role a record of no run and no
    creator is stored with."""
    from storage.pg import run_db
    target_chat = (await run_db(task_store.get_chat, chat_id) if chat_id
                   else await run_db(task_store.get_chat_by_session, session_id))
    shared_person = await run_db(_shared_chat_person, target_chat, created_by)
    person = shared_person or ((created_by or "") if scope == "user" else "")
    record = {"person": person, "by": created_by or "", "cap": cap, "run_id": run_id, "role": role}
    wake = await run_db(wake_role, record, target_chat or {"agent": agent})
    return DeliveryPerson(wake.person, wake.role, wake.shared, wake.refused, target_chat,
                          wake.standing, agents_work=wake.agents_work)
