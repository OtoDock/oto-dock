"""The weekly update of a community agent (decision 58, "The weekly update").

Once a week, while the admins' Agents switch is on, an agent whose template
has a newer catalog version takes it by itself only when ONE function says
yes: ``may_take``. It answers None only when every guard holds:

1. the agent is in two parts (a whole persona moves by a person's Update);
2. no manager keeps this agent as it is (``agents.weekly_persona_update``);
3. the daily notice saw this version, whole, a day or more before;
4. the platform is as new as the version needs.

A version it takes goes through the person's Update, run by the platform
(``community_agent_updater._apply_now``): what nobody changed moves, a
changed piece stays with the new version beside it, a new task, trigger or
scheduled notification arrives as the template marks it, an app release
that changes more than its page waits on its card and tells who may approve
it, a check nobody changed takes its new text in the state it has, a check
version or a new check that runs or reaches more waits for a manager, a new
tool a manager could turn on is turned on and any other is asked of the
admins once, a skill version with code waits for an admin. It runs as nobody, so it
records no consent, and ``agent.md`` is never written. The agent's managers
hear of it once, with what arrived and what stayed; the update history
keeps a line for every version it looked at.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import uuid
from datetime import datetime
from typing import Any

from services.community import catalog_auto_update
from storage import database as task_store

logger = logging.getLogger(__name__)

SWITCH = "community_agents_auto_update_enabled"

# Why a version waits, in the update history's words.
ONE_PART = "A manager updates it once. After that it updates by itself."
KEPT_AS_IT_IS = "A manager turned off its automatic updates."
NOT_SEEN = catalog_auto_update.NOT_SEEN
FLOOR = catalog_auto_update.FLOOR
BUSY = catalog_auto_update.BUSY
UNREAD = catalog_auto_update.UNREAD

#: What the managers read when the job took a version: one line for each
#: new task, trigger or scheduled notification, then what moved and what
#: stayed, in the update report's own words.
TOOK_TITLE = "{agent} was updated to version {version}"
TOOK_BODY = "Only the community's text changed."
NOTHING = "Nothing needed changing."
NEW_ITEM = {
    "task": ("A new task is on: {name}.", "A new task is paused: {name}."),
    "trigger": ("A new trigger is on: {name}.", "A new trigger is paused: {name}."),
    "notification": ("A new scheduled notification is on: {name}.",
                     "A new scheduled notification is paused: {name}."),
}
UPDATED = "Updated: {items}."
ADDED = "Added: {items}."
LEFT = "Not updated, because someone changed them: {items}."
LEFT_OTHER = "Not updated: {items}."
LEFT_OUT = "Left out, because someone removed them: {items}."
APPS_WAIT = "Waiting for approval on their cards: {items}."
CHECKS_OFFERED = "Checks offered, not mandatory: {items}."
CHECK_WAITS = "The check {name} was not updated. Its new version waits for a manager."
NEW_CHECK_WAITS = "A new check waits for a manager: {name}."
TOOL_ON = "A new tool is on: {name}."
TOOL_ASKED = "A new tool waits for an admin: {name}."
SKILLS_MOVED = "Skills updated: {items}."
#: What the managers read when the job stopped before the version moved: the
#: pieces already changed, in the lines a take would give them.
STOPPED_TITLE = "The update of {agent} to version {version} stopped"
STOPPED_BODY = "It stays on version {old}. The next weekly update tries again."
STOPPED_MOVED = "Already changed:"
#: The report's parts a stopped run carries to the take that finishes it.
CARRIED = ("replaced", "added", "kept", "pending_apps", "offered_checks", "notes", "task_pins_dropped",
           "tools_on", "tools_asked")


def enabled() -> bool:
    """The admins' Agents switch: on when unset, read alone."""
    return task_store.get_platform_setting(SWITCH) != "0"


def version_sig(template: Any, agent: str) -> str:
    """The whole version as this agent would take it: the record the take
    writes, the apps' signatures and the community's text. A version
    published again under the same number with any part changed gets
    another one. Blocking."""
    from services.community.community_agent_template_store import (
        template_to_persistable_dict,
    )
    from services.community.template_sig import canonical, sha256_text
    from storage.agents import db_personas
    data = template_to_persistable_dict(template, agent_slug=agent)
    data.pop("consent", None)
    apps = sorted([a.slug, a.visibility, a.sig or "", a.version or ""] for a in template.apps)
    return sha256_text(canonical({"record": data, "apps": apps, "persona": db_personas.sha256(template.prompt_md)}))


def seen_mark(template: Any, now: datetime, agent: str) -> dict:
    """What the daily notice records of a newer version it saw."""
    return {"version": template.version, "whole": version_sig(template, agent), "at": now.isoformat()}


def _seen_a_day(seen: Any, template: Any, now: datetime, agent: str) -> bool:
    if not isinstance(seen, dict) or seen.get("version") != template.version:
        return False
    if seen.get("whole") != version_sig(template, agent):
        return False
    return catalog_auto_update.seen_a_day_before(seen.get("at"), now)


def may_take(agent: str, record: dict, template: Any, entry: dict, now: datetime | None) -> str | None:
    """None when the weekly update may take ``template`` for ``agent`` by
    itself, else the reason it waits. The rule sits here alone; with no
    ``now`` the day's wait is left out (``takes_by_itself``). Blocking."""
    from services.community import community_catalog
    from storage.agents import agent_store, db_personas
    if not db_personas.has_community_part(agent):
        return ONE_PART
    if not (agent_store.get_agent(agent) or {}).get("weekly_persona_update", True):
        return KEPT_AS_IT_IS
    if now is not None and not _seen_a_day(record.get("seen"), template, now, agent):
        return NOT_SEEN
    if not community_catalog.platform_version_ok(entry.get("platform_min_version")):
        return FLOOR
    return None


def takes_by_itself(agent: str, record: dict, template: Any, entry: dict) -> bool:
    """Whether the weekly update will take ``template`` for ``agent`` once
    the day's wait is over: the daily notice says so. Blocking."""
    return enabled() and template is not None and may_take(agent, record, template, entry, None) is None


def _before_a_fetch(agent: str, record: dict, catalog_version: str, now: datetime) -> str | None:
    """The guards a fetch is not needed for: two parts, the switch, and
    this version seen a day or more before. Blocking."""
    from storage.agents import agent_store, db_personas
    if not db_personas.community_texts(agent):
        return ONE_PART
    if not (agent_store.get_agent(agent) or {}).get("weekly_persona_update", True):
        return KEPT_AS_IT_IS
    seen = record.get("seen")
    if not isinstance(seen, dict) or seen.get("version") != catalog_version:
        return NOT_SEEN
    if not catalog_auto_update.seen_a_day_before(seen.get("at"), now):
        return NOT_SEEN
    return None


async def _template_of(entry: dict, fetched: dict[str, Any]) -> Any:
    """The catalog's template for ``entry``, fetched once a run (``fetched``
    keeps each, with its folder, for the run's end); None when it could not
    be read."""
    import httpx
    from fastapi import HTTPException

    from services.community import community_agents_catalog
    from services.community.community_agent_template_store import (
        TemplateValidationError,
    )
    slug = str(entry.get("slug") or "")
    if slug not in fetched:
        fetched[slug] = None
        try:
            fetched[slug] = await community_agents_catalog.fetch_template(slug)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError, OSError, TemplateValidationError,
                HTTPException) as exc:
            logger.info("community agents' weekly update: the template %s could not be read: %s", slug, exc)
    found = fetched[slug]
    return found[0] if found else None


async def _drop(fetched: dict[str, Any]) -> None:
    """The folders of the templates a run fetched."""
    for found in fetched.values():
        if found:
            await asyncio.to_thread(shutil.rmtree, found[1], True)


async def _look(agent: str, entry: dict, record: dict, now: datetime,
                fetched: dict[str, Any] | None) -> tuple[str, Any]:
    """One agent's look under its update lock: ``("took", (report,
    template))``, ``("waits", reason)``, ``("stopped", (UpdateFailed,
    template))`` for a failure anywhere once the template is read (a guard,
    before the first layer, a layer, the last write), or ``("", None)`` when
    the agent moved past the version meanwhile."""
    from services.community.community_agent_updater import (
        UpdateFailed,
        agent_lock,
        catalog_is_newer,
    )
    from storage.agents import agent_store
    newer = str(entry.get("version") or "")
    reason = await asyncio.to_thread(_before_a_fetch, agent, record, newer, now)
    if reason is not None:
        return "waits", reason
    lock = agent_lock(agent)
    if lock.locked():
        return "waits", BUSY
    async with lock:
        fresh = await asyncio.to_thread(agent_store.get_community_template_data, agent)
        record = fresh or {}
        if not record or not catalog_is_newer(newer, str(record.get("version") or "")):
            return "", None
        own = fetched if fetched is not None else {}
        try:
            template = await _template_of(entry, own)
            if template is None or template.version != newer:
                return "waits", UNREAD
            try:
                reason = await asyncio.to_thread(may_take, agent, record, template, entry, now)
                if reason is not None:
                    return "waits", reason
                return "took", (await _apply(agent, template), template)
            except UpdateFailed as failed:
                return "stopped", (failed, template)
            except Exception as exc:  # a guard's or a first step's failure is a stop like any other
                logger.exception("community agents' weekly update: %s %s", agent, newer)
                return "stopped", (UpdateFailed(exc, {}), template)
        finally:
            if fetched is None:
                await _drop(own)


async def take(agent: str, entry: dict, now: datetime, fetched: dict[str, Any] | None = None,
               run_id: str = "") -> bool | None:
    """One agent's weekly look: True when it took the catalog's newer
    version, False when that version waits or the update stopped, None when
    there is nothing newer. Each look writes one line of the update history;
    a version taken, or an update that stopped, tells the managers once. A
    stopped update's changes ride on the record (the mark ``stopped``) to the
    take that finishes it, whose notice names them all."""
    from services.community.community_agent_updater import catalog_is_newer
    from storage.agents import agent_store
    from storage.mcp import mcp_autoupdate_store as log_store
    newer = str(entry.get("version") or "")
    record = await asyncio.to_thread(agent_store.get_community_template_data, agent) or {}
    old = str(record.get("version") or "")
    if not record or not catalog_is_newer(newer, old):
        return None
    outcome, detail = await _look(agent, entry, record, now, fetched)
    if not outcome:
        return None
    label = await _label(agent)
    run_id = run_id or uuid.uuid4().hex
    if outcome == "waits":
        logger.info("community agents' weekly update: %s %s waits: %s", agent, newer, detail)
        await catalog_auto_update.history(run_id, log_store.KIND_AGENT, agent, label, old, newer,
                                          log_store.STATUS_WAITS, detail)
        return False
    carried = _carried(record, newer)
    if outcome == "stopped":
        failed, template = detail
        logger.warning("community agents' weekly update: %s %s stopped: %s", agent, newer, failed)
        await catalog_auto_update.history(run_id, log_store.KIND_AGENT, agent, label, old, newer,
                                          log_store.STATUS_FAILED, str(failed))
        this_run = _compact(failed.report, stopped=True)
        await asyncio.to_thread(agent_store.mark_community_template, agent, old, "stopped",
                                {"version": newer, "report": _merged(carried, this_run)})
        await _tell_stopped(agent, label, newer, old, _lines(this_run, template))
        return False
    report, template = detail
    await catalog_auto_update.history(run_id, log_store.KIND_AGENT, agent, label, old, newer,
                                      log_store.STATUS_UPDATED, "")
    await _tell(agent, label, newer, notice_lines(report, template, carried))
    return True


async def _apply(agent: str, template: Any) -> dict:
    """The person's Update, run by nobody: no consent is given, so none is
    recorded, and the weekly road's rules hold (an app's release that
    changes more than its page waits, a check that runs or reaches more
    waits: ``community_agent_updater._apply_now``)."""
    from services.community.community_agent_updater import _apply_now
    return await _apply_now(agent, template, "", "", app_consent=None, check_consent=None, weekly=True)


def _compact(report: dict, *, stopped: bool = False) -> dict:
    """The parts of a report the managers read, in a form the record keeps.
    The community's text moves only with the version, so a stopped run's is
    not among them."""
    from services.community.community_persona import COMMUNITY_PIECE
    out: dict[str, list] = {key: list(report.get(key) or []) for key in CARRIED}
    out["kept"] = [{"what": str(k.get("what") or ""), "reason": str(k.get("reason") or "")} for k in out["kept"]]
    out["skills_moved"] = list((report.get("skills") or {}).get("moved") or [])
    if stopped:
        out["replaced"] = [what for what in out["replaced"] if what != COMMUNITY_PIECE]
    return out


def _carried(record: dict, version: str) -> dict | None:
    """What an earlier stopped run of this same version had changed."""
    mark = record.get("stopped")
    if isinstance(mark, dict) and mark.get("version") == version and isinstance(mark.get("report"), dict):
        return mark["report"]
    return None


def _merged(carried: dict | None, compact: dict) -> dict:
    if not carried:
        return compact
    out: dict[str, list] = {}
    for key in (*CARRIED, "skills_moved"):
        joined: list = []
        for value in list(carried.get(key) or []) + list(compact.get(key) or []):
            if value not in joined:
                joined.append(value)
        out[key] = joined
    return out


def _lines(compact: dict, template: Any) -> list[str]:
    """The managers' lines for the parts in ``compact``: each new task,
    trigger and scheduled notification as the template seeds it, then what
    moved, what stayed and what waits."""
    from core.plain_words import NAME_LIMIT, one_line
    from services.community import community_checks
    from services.community.community_agent_updater import CHANGED_REASONS, REMOVED
    from services.community.template_task_seeder import _seeded_enabled
    added = list(compact.get("added") or [])
    lines: list[str] = []
    for kind, items in (("task", template.tasks), ("trigger", template.triggers),
                        ("notification", template.notifications)):
        for item in items:
            what = f"the {kind} '{item.slug}'"
            if what in added:
                added.remove(what)
                # A scheduled notification is named by its title, a task or a trigger by its description.
                name = getattr(item, "title", "") or getattr(item, "description", "") or item.slug
                lines.append(NEW_ITEM[kind][not _seeded_enabled(item)].format(name=one_line(name, NAME_LIMIT)))
    kept = compact.get("kept") or []
    changed = [k["what"] for k in kept if k.get("reason") in CHANGED_REASONS]
    removed = [k["what"] for k in kept if k.get("reason") == REMOVED]
    held = [k["what"] for k in kept if k.get("reason") == community_checks.VERSION_WAITS]
    new_held = [k["what"] for k in kept if k.get("reason") == community_checks.NEW_CHECK_WAITS]
    waiting = (REMOVED, community_checks.VERSION_WAITS, community_checks.NEW_CHECK_WAITS)
    other = [k["what"] for k in kept if k.get("reason") not in CHANGED_REASONS and k.get("reason") not in waiting]
    for words, items in ((UPDATED, compact.get("replaced")), (ADDED, added), (LEFT, changed), (LEFT_OTHER, other),
                         (LEFT_OUT, removed), (APPS_WAIT, compact.get("pending_apps")),
                         (CHECKS_OFFERED, compact.get("offered_checks")),
                         (SKILLS_MOVED, compact.get("skills_moved"))):
        if items:
            lines.append(words.format(items=", ".join(items)))
    lines += [CHECK_WAITS.format(name=_check_name(what)) for what in held]
    lines += [NEW_CHECK_WAITS.format(name=_check_name(what)) for what in new_held]
    lines += [TOOL_ON.format(name=one_line(name, NAME_LIMIT)) for name in compact.get("tools_on") or []]
    lines += [TOOL_ASKED.format(name=one_line(name, NAME_LIMIT)) for name in compact.get("tools_asked") or []]
    lines += list(compact.get("notes") or []) + list(compact.get("task_pins_dropped") or [])
    return lines


def _check_name(what: str) -> str:
    """``the check 'lint'`` → ``lint``."""
    return what.removeprefix("the check '").removesuffix("'")


def notice_lines(report: dict, template: Any, carried: dict | None = None) -> list[str]:
    """The managers' lines for an update the job took, with what an earlier
    stopped run of the same version had changed (``carried``)."""
    from services.community.community_persona import COMMUNITY_PIECE
    lines = _lines(_merged(carried, _compact(report)), template)
    if lines == [UPDATED.format(items=COMMUNITY_PIECE)]:
        return [TOOK_BODY]
    return lines or [NOTHING]


async def _label(agent: str) -> str:
    from services.notifications import notification_manager
    from storage.pg import run_db
    with contextlib.suppress(Exception):
        return str(await run_db(notification_manager.agent_label, agent) or agent)
    return agent


async def _tell(agent: str, label: str, version: str, lines: list[str]) -> None:
    """The agent's managers, once; an agent with no manager tells its
    admins instead. No member gets this notice; the update's own layers may
    still tell a member of their own copy (an app release that waits for
    them, a merge offered on an edited copy, a trigger not added)."""
    from services.notifications import notification_manager
    await notification_manager.tell_agent_managers(
        agent, title=TOOK_TITLE.format(agent=label, version=version), body="\n".join(lines),
        source="community_agent", href=f"/agents/{agent}/config")


async def _tell_stopped(agent: str, label: str, version: str, old: str, lines: list[str]) -> None:
    """The managers of an agent whose update stopped: it stays on its old
    version, and what had already changed is named in a take's own lines."""
    from services.notifications import notification_manager
    body = "\n".join([STOPPED_BODY.format(old=old), *([STOPPED_MOVED, *lines] if lines else [])])
    await notification_manager.tell_agent_managers(
        agent, title=STOPPED_TITLE.format(agent=label, version=version), body=body,
        source="community_agent", href=f"/agents/{agent}/config")


async def run_pass(now: datetime) -> dict[str, list[str]]:
    """The agents' pass of the weekly run: ``{"taken": [...], "left": [...]}``.
    The switch is read before each agent; an agent in flight finishes whole."""
    import httpx

    from services.community import community_agents_catalog
    from services.community.community_agent_updater import installed_versions
    out: dict[str, list[str]] = {"taken": [], "left": []}
    try:
        registry = await community_agents_catalog.fetch_registry()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError) as exc:
        logger.info("community agents' weekly update: the catalog could not be read: %s", exc)
        return out
    entries = {e.get("slug"): e for e in registry.get("agents", [])}
    fetched: dict[str, Any] = {}
    run_id = uuid.uuid4().hex
    try:
        for agent, info in (await installed_versions()).items():
            if not await asyncio.to_thread(enabled):
                break
            entry = entries.get(info["template"])
            if entry is None:
                continue
            try:
                took = await take(agent, entry, now, fetched, run_id)
            except Exception:  # one agent's failure never stops the pass over the others
                logger.exception("community agents' weekly update: agent %s", agent)
                took = False
            if took is not None:
                out["taken" if took else "left"].append(agent)
    finally:
        await _drop(fetched)
    if out["taken"] or out["left"]:
        logger.info("community agents' weekly update: took %s, left %s", out["taken"], out["left"])
    return out
