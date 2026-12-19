"""Where a task runs: the word for the agent's default machine, the person a run acts for,
the machine a task may name, and the machine as a view shows it."""

import functools

from fastapi import HTTPException

from auth import roles
from auth.providers import UserContext
from core.session import visibility as _vis
from storage import database as task_store
from storage.pg import run_db

#: The word that names the agent's default machine (``chat_targets.find``).
MACHINE_DEFAULT = "default"


_NO_PERSON_MACHINE = ("Only a person can pick a machine for this work. Leave machine out "
                      "and it runs on the agent's default.")


_CHAT_TASK_MACHINE = "This task runs in its chat, which keeps its own machine."


def is_default_machine(wanted: str | None) -> bool:
    """``wanted`` names the agent's default: omitted, "" or ``default``."""
    return (wanted or "").strip() in ("", MACHINE_DEFAULT)


def task_run_person(agent: str, scope: str, created_by: str | None, *, chat_worker: bool = False):
    """The person a task's runs (or a delegated worker's) run as, for its
    machine: the creator of a user-scope task on an agent that is not
    Shared-only; no person otherwise (``resolve_task_identity``: those runs
    never reach a personal machine). A chat-surface worker a person
    delegated also names that person as its machine owner: it may run on
    their own computer, as that person, whatever its scope. Synchronous: the
    DB executor."""
    from auth.providers import acting_role_of
    from services.remote.chat_targets import RunPerson
    if scope == _vis.SCOPE_USER and created_by and not _vis.is_shared_only(agent):
        return RunPerson(created_by, acting_role_of(created_by, agent))
    owner = created_by if chat_worker and created_by and task_store.get_user(created_by) else None
    return RunPerson(None, roles.MANAGER, machine_owner=owner)


async def resolve_task_machine(u: UserContext, agent: str, wanted: str | None, *,
                               scope: str, created_by: str | None, engine_path: str = "",
                               chat_worker: bool = False) -> str:
    """The ``target_machine`` to store for ``wanted`` ("" = the agent's
    default), validated with ``chat_targets.resolve_work_machine`` for the
    run person (``task_run_person``); a platform admin writer is offered
    the admin machines. A caller with no person names only the default.
    Raises 400 with the refusal."""
    if is_default_machine(wanted):
        return ""
    if u.acting_sub is None:
        raise HTTPException(400, _NO_PERSON_MACHINE)
    from services.remote import chat_targets
    person = await run_db(functools.partial(task_run_person, agent, scope, created_by,
                                            chat_worker=chat_worker))
    machine, refusal = await run_db(functools.partial(
        chat_targets.resolve_work_machine, agent, str(wanted).strip(), person=person,
        admin_asker=u.is_admin, engine_path=engine_path or ""))
    if refusal:
        raise HTTPException(400, refusal)
    return machine


def _machine_view(target: str) -> dict:
    """A task's machine as the views show it: its name and live state ("" for
    the default; the server has no state). Synchronous: the DB executor."""
    if not target:
        return {"target_machine": "", "target_machine_label": "", "target_machine_state": ""}
    from core import placement
    from services.remote import chat_targets, remote_status
    from storage import remote_store
    if placement.is_local(target):
        return {"target_machine": target, "target_machine_label": chat_targets.label_of(target),
                "target_machine_state": ""}
    row = remote_store.get_remote_machine(target)
    return {"target_machine": target, "target_machine_label": chat_targets.label_of(target, row or {}),
            "target_machine_state": remote_status.get_live_machine_status(target, machine=row)["state"]}
