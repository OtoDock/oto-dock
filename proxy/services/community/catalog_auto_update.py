"""The weekly update of community apps and agents, decision 58's exceptions.

Once a week, while the admin's switch is on, every app a manager added alone
whose catalog version is newer is looked at. A version is taken by itself
only when it changes the app's page alone: its ``app.json``, its
``blueprint.json`` and every file outside ``client/`` are those of the
agent's stored copy, and the stored copy still gives the record's signature.
Then the record moves (``catalog_apps.move_record``, a manager's update's own
road) and the consent it holds is carried to the new signature with a mark.
Any other version is left untouched: the daily notice told the agent's
managers, and a manager's Update brings it in under a real consent. A
template's app moves with its template. A version is taken only a day or
more after the daily notice first saw it, so the catalog's writer has a day.

The same run then looks at each community agent while the Agents switch is
on (``agents_weekly``): an agent in two parts takes a whole new version
through the person's Update. The two switches are independent; the window
and the last run are shared. Every version either pass looks at writes one
line of the update history (``history``), the tools' and skills' log.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from core.background import spawn
from services.community import catalog_apps, community_catalog
from services.infra import weekly_window
from storage import database as task_store
from storage.apps import db_catalog_apps
from storage.pg import run_db

logger = logging.getLogger(__name__)

SWITCH = "community_apps_auto_update_enabled"
LAST_RUN_KEY = "community_apps_auto_update_last_run"
SEEN_FOR = timedelta(days=1)
# The mark a carried consent holds: when the weekly update carried it.
CARRIED = "carried_by_weekly_update"

# Why a version waits, in the update history's words (the agents' pass
# says the same ones).
NOT_SEEN = "OtoDock waits a day after it first sees a new version."
FLOOR = "It needs a newer OtoDock."
BUSY = "An update of this agent was running."
UNREAD = "The catalog's version could not be read."
APP_UNAPPROVED = "Its current version still waits for approval on its card."
APP_MORE = "This version changes what the app can do. A manager updates it."

_run_lock = asyncio.Lock()


def enabled() -> bool:
    """The admin's switch, on by default."""
    return task_store.get_platform_setting(SWITCH) != "0"


async def maybe_run_weekly() -> None:
    """Polled every minute by the start's sweeps: one run a week, in the
    window or past it when a window was missed, while either switch is on."""
    from services.community import agents_weekly
    if _run_lock.locked():
        return
    if not (await run_db(enabled) or await run_db(agents_weekly.enabled)):
        return
    now = weekly_window.now_utc()
    due, overdue = await run_db(weekly_window.is_due, LAST_RUN_KEY, now)
    if not due or not (overdue or weekly_window.in_window(now)):
        return
    await run_db(weekly_window.set_last_run, LAST_RUN_KEY, now)
    spawn(weekly(now), name="community_apps_weekly", owner="catalog_auto_update")


async def weekly(now: datetime) -> None:
    """The weekly run: the apps' pass, then the agents' pass, each while its
    own switch is on; a failure of the first never skips the second."""
    from services.community import agents_weekly
    if await run_db(enabled):
        try:
            await run(now)
        except Exception:  # the agents' pass is its own
            logger.exception("community apps' weekly update failed")
    if await run_db(agents_weekly.enabled):
        async with _run_lock:
            await agents_weekly.run_pass(now)


async def run(now: datetime | None = None) -> dict[str, list[str]]:
    """One pass: ``{"taken": [...], "left": [...]}``, each ``<agent>/<slug>``
    of an app whose catalog version is newer. The switch is read before
    each record; a record in flight finishes whole."""
    import httpx

    from services.community import community_agents_catalog
    out: dict[str, list[str]] = {"taken": [], "left": []}
    run_id = uuid.uuid4().hex
    async with _run_lock:
        now = now or weekly_window.now_utc()
        try:
            registry = await community_agents_catalog.fetch_registry()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError) as exc:
            logger.info("community apps' weekly update: the catalog could not be read: %s", exc)
            return out
        for record in await asyncio.to_thread(db_catalog_apps.list_entries):
            if not await asyncio.to_thread(enabled):
                break
            if record["template"]:
                continue
            try:
                took = await _take(record, registry, now, run_id)
            except Exception:  # one app's failure never stops the pass over the others
                logger.exception("community apps' weekly update: app %s on %s", record["slug"], record["agent"])
                took = False
            if took is not None:
                out["taken" if took else "left"].append(f"{record['agent']}/{record['slug']}")
    if out["taken"] or out["left"]:
        logger.info("community apps' weekly update: took %s, left %s", out["taken"], out["left"])
    return out


async def _take(record: dict, registry: dict, now: datetime, run_id: str = "") -> bool | None:
    """True when the record moved, False when its newer version is left,
    None when the catalog has nothing newer for it. A version looked at
    writes one line of the update history."""
    from services.community.community_agent_updater import catalog_is_newer
    from storage.mcp import mcp_autoupdate_store as log_store
    entry = catalog_apps.find_entry(registry, record["entry"])
    newer = str((entry or {}).get("version") or "")
    if entry is None or not catalog_is_newer(newer, str(record.get("version") or "")):
        return None
    reason = await _look(record, entry, newer, now)
    if reason is None:
        return None
    await history(run_id or uuid.uuid4().hex, log_store.KIND_APP, f"{record['agent']}/{record['slug']}",
                  await _app_label(record), str(record.get("version") or ""), newer,
                  log_store.STATUS_WAITS if reason else log_store.STATUS_UPDATED, reason)
    return not reason


async def _look(record: dict, entry: dict, newer: str, now: datetime) -> str | None:
    """"" when the record moved to ``newer``, the reason when it waits, None
    when it moved past ``newer`` meanwhile."""
    from services.community import (
        community_agents_catalog,
        template_app_seeder as seeder,
    )
    from services.community.community_agent_template_store import (
        TemplateValidationError,
        load_app_entry,
    )
    from services.community.community_agent_updater import agent_lock, catalog_is_newer
    if not _seen_a_day(record, newer, now):
        return NOT_SEEN
    # The loaded version's floor must equal this one (registry_words_hold).
    if not community_catalog.platform_version_ok(entry.get("platform_min_version")):
        return FLOOR
    agent, slug = record["agent"], record["slug"]
    lock = agent_lock(agent)
    if lock.locked():
        return BUSY
    async with lock:
        fresh = await asyncio.to_thread(db_catalog_apps.get, agent, slug)
        if fresh is None or fresh["template"] or not catalog_is_newer(newer, str(fresh.get("version") or "")):
            return None
        record = fresh
        # Only under a yes for the version the agent holds: after an update
        # with the box unticked, a person decides (``carried`` moves that yes).
        if (record.get("consent") or {}).get("sig") != seeder.item_of(record).sig:
            return APP_UNAPPROVED
        folder, _checked = await community_agents_catalog.fetch_and_extract_entry(record["entry"])
        try:
            try:
                loaded = await asyncio.to_thread(load_app_entry, folder)
            except TemplateValidationError as exc:
                logger.info("app %s on %s: the catalog's version is refused: %s", slug, agent, exc)
                return UNREAD
            if ((loaded.item.sig, loaded.kind, loaded.version) != (entry.get("sig"), record["kind"], newer)
                    or not catalog_apps.registry_words_hold(entry, loaded.item, loaded.platform_min_version)):
                return UNREAD
            stored = seeder.seed_source_dir(agent, slug, record["kind"])
            if not await asyncio.to_thread(page_alone, stored, Path(str(loaded.item.dir)), seeder.item_of(record)):
                return APP_MORE
            consent = carried(dict(record.get("consent") or {}), seeder.item_of(record).sig, loaded.item.sig, now)
            await catalog_apps.move_record(agent, record, loaded, consent, by_sub="")
            return ""
        finally:
            await asyncio.to_thread(shutil.rmtree, folder.parents[1], True)


async def _app_label(record: dict) -> str:
    """"<app> of <agent>", as a person reads them."""
    from services.community import template_app_seeder as seeder
    from services.notifications import notification_manager
    agent = record["agent"]
    with contextlib.suppress(Exception):
        agent = str(await run_db(notification_manager.agent_label, agent) or agent)
    title = ""
    with contextlib.suppress(Exception):
        title = seeder.item_of(record).title
    return f"{title or record['slug']} of {agent}"


async def history(run_id: str, kind: str, name: str, label: str, old: str, new: str, status: str,
                  why: str) -> None:
    """One line of the update history for an app or an agent the weekly
    run looked at. A line that cannot be written is logged, never raised."""
    from storage.mcp import mcp_autoupdate_store as log_store
    try:
        await run_db(log_store.record_result, run_id, name, old_version=old, new_version=new, status=status,
                     error=why, kind=kind, label=label)
    except Exception:
        logger.exception("the weekly update's history line for %s %s was not written", kind, name)


def seen_a_day_before(at: Any, now: datetime) -> bool:
    """A daily notice's time, a day or more before ``now`` (``SEEN_FOR``):
    the catalog's writer had a day. False for a time that does not read."""
    try:
        seen = datetime.fromisoformat(str(at or ""))
    except ValueError:
        return False
    return now - seen >= SEEN_FOR


def _seen_a_day(record: dict, version: str, now: datetime) -> bool:
    """The daily notice saw ``version`` a day or more before ``now``."""
    return record.get("notified_version") == version and seen_a_day_before(record.get("notified_at"), now)


def page_alone(stored: Path, new: Path, item: Any) -> bool:
    """Whether the new version changes the app's page alone: a private copy
    of the stored copy gives the record's signature (``matched_copy``), and
    every file outside ``client/`` (``app.json`` and ``blueprint.json``
    among them) is the same, none added and none gone. Blocking."""
    from services.community import template_app_seeder as seeder
    copy = seeder.matched_copy(item, stored)
    if copy is None:
        return False
    try:
        return changes_page_alone(copy, new)
    finally:
        seeder.drop_copy(copy)


def changes_page_alone(old: Path, new: Path) -> bool:
    """Whether ``new`` differs from ``old`` in the app's page alone: every
    file outside ``client/`` is the same, none added and none gone. The
    agents catalog's review asks it of a published release. Blocking."""
    try:
        return _outside_client(old) == _outside_client(new)
    except OSError:
        return False


def _outside_client(folder: Path) -> dict[str, str]:
    from services.apps import releases
    from services.community import template_sig
    return {rel: hashlib.sha256(template_sig.read_file(folder, rel)).hexdigest()
            for rel, _path in releases.walk_tree(folder) if not rel.startswith("client/")}


def carried(consent: dict, held_sig: str, sig: str, now: datetime) -> dict:
    """The record's consent on the new signature, its person and date kept,
    marked as the weekly update's carrying, only when it names the version
    the agent holds (``held_sig``). A yes for any other version stays as it
    is and approves nothing; none stays none. A manager's yes over a checked
    version (``catalog_apps.REACH_CHECKED``) is carried as their team's."""
    if not consent or consent.get("sig") != held_sig:
        return dict(consent)
    out = {**consent, "sig": sig, CARRIED: now.isoformat()}
    if out.get("reach") == catalog_apps.REACH_CHECKED:
        # The check proved the version its person saw, not this one.
        out["reach"] = catalog_apps.REACH_TEAM
        out.pop("checked", None)
    return out
