"""A release from a session built below its person's role waits for a person.

Such a session (its context carries ``role_cap``, ``auth/providers.work_cap``)
sets nothing live that runs later as the app's identity or its approver. One
condition (``waits_for_a_person``) for the ways a release goes live from a
session: a folder app's deploy parks its release (``app_deploy.deploy_folder``),
a single-file pin cuts its page into a release that waits on the app's card
(``park_page``), which a person approves as a deploy's
(``app_deploy.approve_pending``), and a rollback is left to a person, from the
app's menu (``ROLLBACK_WAITS``). A restart of an app's server releases nothing
and is not held.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from services.apps import releases
from storage import database as task_store
from storage.pg import run_db

#: The admin's company default (Admin, Security): every new folder app needs
#: a person's approval at every release. Off when absent.
EVERY_RELEASE_WAITS = "apps_every_release_waits"

#: What such a session reads when it rolls an app back.
ROLLBACK_WAITS = ("Rolling back '{slug}' waits for a person, because this session runs below its "
                  "person's role. Tell the user to open the app at /apps/{app_id} and roll it back "
                  "from its menu.")


def waits_for_a_person(session_id: str) -> bool:
    """Whether a release from ``session_id`` waits for a person: the session
    was built below its person's role."""
    from core.session.session_state import get_session_security
    return bool(session_id and getattr(get_session_security(session_id), "role_cap", ""))


def every_release_waits() -> bool:
    """Whether a new app's row starts with its approval switch on. Read
    through ``get_platform_setting``, so a managed install's forced value
    wins. It changes no app that exists. Synchronous."""
    return task_store.get_platform_setting(EVERY_RELEASE_WAITS) == "1"


async def park_page(row: dict, source: Path) -> dict:
    """A single-file pin's page as the next release, waiting on the app's
    card while viewers keep the live one, and the deploy's answer for it
    (``below_role``: the session's words are the deploy's). A pin while a
    page waits replaces the waiting copy, and the people who approve are
    told once per waiting episode. ``releases.ReleaseInvalid`` as the cut
    raises it."""
    from services.apps import app_deploy
    async with releases._deploy_lock(row["id"]):
        row = await run_db(task_store.get_app, row["id"]) or row
        replaced = int(row.get("pending_release") or 0)
        if replaced:
            await asyncio.to_thread(releases.remove_tree, releases.app_release_dir(row) / str(replaced))
        await asyncio.to_thread(releases.cut_release, row, source)
        n = await asyncio.to_thread(releases.highest_number, row)
        row = await run_db(task_store.set_deploy_state, row["id"],
                           deploy_state=task_store.DEPLOY_PENDING, pending_release=n) or row
    if not replaced:
        await app_deploy._notify_pending(row, n)
    return {"status": app_deploy.RESULT_PENDING_APPROVAL, "app_id": row["id"], "release": n,
            "live_release": releases.current_number(row), "superseded": bool(replaced),
            "waiting": "", "below_role": True}


async def drop_waiting_page(row: dict) -> dict:
    """A pin that goes live replaces a page that waits: the waiting copy
    goes and the row is idle again. Returns the row as it stands."""
    if not int(row.get("pending_release") or 0):
        return row
    async with releases._deploy_lock(row["id"]):
        row = await run_db(task_store.get_app, row["id"]) or row
        waiting = int(row.get("pending_release") or 0)
        if not waiting:
            return row
        await asyncio.to_thread(releases.remove_tree, releases.app_release_dir(row) / str(waiting))
        return await run_db(task_store.set_deploy_state, row["id"],
                            deploy_state=task_store.DEPLOY_IDLE, pending_release=0) or row
