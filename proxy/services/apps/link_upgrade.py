"""What an install with shared links is told at an upgrade, each step once
under its own flag (an install that skipped a version still gets each).

- The first 2.0 start: every visitor of an app's link is an external
  identity from then on (the role ``external`` in the claim the app's code
  reads and at its buttons), and a link to an app that reads a folder
  outsiders may not see stops serving. The admins, each agent's managers for
  its shared apps and each owner of a personal app are told. Every app with
  a live link is named, since a declared ``viewer`` floor is stored as no
  floor and the two cannot be told apart.
- The first 2.1 start: an app says what outside people reach with a list in
  its manifest (``outside_reach``), and one with no list shows them nothing.
  The links 2.0's folder rule stopped are removed, live, expired or paused,
  since a list would open them again with no new choice by anyone, and only
  links made before that start: a manager may open such an app in 2.1. Each
  agent's managers and each owner of a personal app are told which of their
  apps have a link or a pick and no list, and which apps lost links.

2.0's folder rule is read here alone, once (:func:`_stopped_in_2_0`).

An install with nothing to say is told nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from datetime import datetime, timezone

from storage import database as task_store
from storage.agents import agent_store

logger = logging.getLogger("otodock")

FLAG = "shared_links_first_boot"
NOTICE_TITLE = "Visitors of shared links are now external identities"
# Names past this many are counted, not listed.
LIST_MAX = 20


def _named(titles: list[str]) -> str:
    shown = titles[:LIST_MAX]
    more = len(titles) - len(shown)
    return ", ".join(shown) + (f", and {more} more" if more else "")


def _stopped_in_2_0(row: dict, knowledge: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """The folders 2.0's rule stopped ``row``'s links for, none when none: an
    app with a server whose manifest names a folder outside its agent's
    knowledge picks (``knowledge`` keeps each agent's picks, read once).
    Synchronous."""
    from services.apps import app_folders
    from services.mcp import outside_picks
    from storage.apps import db_apps
    if not row or not db_apps.app_kind_of(row).may_serve:
        return ()
    agent = row.get("agent") or ""
    if agent not in knowledge:
        knowledge[agent] = outside_picks.load(agent).knowledge
    return app_folders.folders_outside_picks(row, knowledge[agent])


def _apps_with_links() -> list[dict]:
    """One entry per app with a live link: its agent, title, owner, and the
    folder that now stops its link ("" when none). Synchronous."""
    from storage.sharing import share_store
    apps: dict[str, dict] = {}
    knowledge: dict[str, tuple[str, ...]] = {}
    for link in share_store.live_app_links():
        if link["app_id"] in apps:
            continue
        row = task_store.get_app(link["app_id"]) or {}
        apps[link["app_id"]] = {
            "agent": link["agent"], "title": link["title"] or link["slug"],
            "agent_label": (agent_store.get_agent(link["agent"]) or {}).get("display_name") or link["agent"],
            "owner_sub": link["owner_sub"] if link["username"] else "",
            "stopped": _stopped_in_2_0(row, knowledge),
        }
    return list(apps.values())


def _body(intro: str, apps: list[dict], *, with_agent: bool = False) -> str:
    """The notice's words; ``with_agent`` names each app with its agent (the
    admins' list spans agents, where two may hold an app of one title)."""
    name = (lambda a: f"{a['title']} on {a['agent_label']}") if with_agent else (lambda a: a["title"])
    lines = [f"{intro} {_named([name(a) for a in apps])}.",
             "Their visitors now count as external identities.",
             "A button on such a link works only if the app opens it to them."]
    stopped = [name(a) for a in apps if a["stopped"]]
    if stopped:
        lines.append(f"The links of these apps no longer open, because each reads a folder its visitors may not "
                     f"see: {_named(stopped)}.")
    lines.append("Ask the agent to update the app if something stops working.")
    return " ".join(lines)


async def first_boot() -> str | None:
    """Each upgrade step whose flag is not set yet, in order: its notices,
    then its flag (a notice that fails is retried at the next start)."""
    said = [line for line in (await shared_links_step(), await list_step()) if line]
    return "; ".join(said) or None


async def shared_links_step() -> str | None:
    """Once, at the first start of 2.0. Silent on an install with no live
    link."""
    if await asyncio.to_thread(task_store.get_platform_setting, FLAG):
        return None
    apps = await asyncio.to_thread(_apps_with_links)
    if apps:
        await _tell(apps)
    await asyncio.to_thread(task_store.set_platform_setting, FLAG, "1")
    return f"{len(apps)} apps with a shared link told" if apps else None


async def _tell(apps: list[dict]) -> None:
    from auth import roles
    from services.notifications import notification_manager
    await notification_manager.fire_notification(
        title=NOTICE_TITLE, body=_body("These apps have a shared link:", apps, with_agent=True),
        severity="warning", scope="admin", source="platform", source_id="shared-links/first-boot",
    )
    shared: dict[str, list[dict]] = defaultdict(list)
    personal: dict[str, list[dict]] = defaultdict(list)
    for app in apps:
        (personal[app["owner_sub"]] if app["owner_sub"] else shared[app["agent"]]).append(app)
    for agent, items in shared.items():
        await notification_manager.fire_notification(
            title=NOTICE_TITLE, body=_body("This agent's apps with a shared link:", items),
            severity="warning", scope="agent", target=agent, agent_slug=agent,
            source="platform", source_id=f"shared-links/first-boot/{agent}", audience=roles.MANAGER,
        )
    for owner, items in personal.items():
        await notification_manager.fire_notification(
            title=NOTICE_TITLE, body=_body("Your apps with a shared link:", items),
            severity="warning", scope="user", target=owner, agent_slug=items[0]["agent"],
            source="platform", source_id="shared-links/first-boot/personal",
        )


# ── 2.1: the list ───────────────────────────────────────────────────────────

LIST_FLAG = "outside_list_first_boot"
LIST_TITLE = "Apps now say what outside people reach"
# Written once, before the step removes anything: ``since``, the instant of
# the first 2.1 start (only links made before it are 2.0's), and
# ``removed``, the apps whose links went, so a notice that failed and is
# retried at a later start still names them.
LIST_START = "outside_list_start"


def _start_record() -> dict:
    """The step's start record, written at its first run and kept after.
    Synchronous."""
    raw = task_store.get_platform_setting(LIST_START)
    if raw:
        return json.loads(raw)
    # The clock and the form a share's ``created_at`` is written in.
    record = {"since": datetime.now(timezone.utc).isoformat(), "removed": []}
    task_store.set_platform_setting(LIST_START, json.dumps(record))
    return record


def _remove_stopped_links(since: str) -> list[dict]:
    """Every unrevoked link 2.0's folder rule stops and made before
    ``since``, revoked: one ``{agent, title, owner_sub}`` per app that lost
    one. Synchronous."""
    from storage.sharing import share_store
    rows = task_store.get_apps_by_ids([r["id"] for r in task_store.list_all_app_ids()])
    knowledge: dict[str, tuple[str, ...]] = {}
    removed: list[dict] = []
    for row in rows.values():
        if not _stopped_in_2_0(row, knowledge):
            continue
        links = [s for s in share_store.list_target_shares("app", row["id"])
                 if s.get("scope") == share_store.EXTERNAL and (s.get("created_at") or "") < since]
        revoked = [share_store.revoke_share(link["id"]) for link in links]
        if any(revoked):
            removed.append({"agent": row.get("agent") or "", "title": row.get("title") or row.get("slug") or "",
                            "owner_sub": (row.get("owner_sub") or "") if row.get("username") else ""})
    return removed


def _apps_with_no_list() -> list[dict]:
    """One entry per app with a link not revoked (an ended or paused one
    too: bringing it back is a person's step) or a pick, whose serving
    release has no list: its agent, title and owner. Synchronous."""
    from services.apps import outside_reach
    rows = task_store.get_apps_by_ids([r["id"] for r in task_store.list_all_app_ids()])
    out: list[dict] = []
    for row in rows.values():
        if outside_reach.shut_by(row) == outside_reach.NOLIST and outside_reach.reached(row):
            out.append({"agent": row.get("agent") or "", "title": row.get("title") or row.get("slug") or "",
                        "owner_sub": (row.get("owner_sub") or "") if row.get("username") else ""})
    return out


def _by_person(items: list[dict]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """The titles for each agent's managers and for each owner."""
    shared: dict[str, list[str]] = defaultdict(list)
    personal: dict[str, list[str]] = defaultdict(list)
    for item in items:
        (personal[item["owner_sub"]] if item["owner_sub"] else shared[item["agent"]]).append(item["title"])
    return shared, personal


def _list_body(apps: list[str], removed: list[str], *, owner: bool = False) -> str:
    """The notice's words, for an agent's managers or, with ``owner``, for
    the owner of personal apps (whose app that reads their folders takes no
    link in 2.1)."""
    lines: list[str] = []
    if apps:
        lines += [f"These apps are open to people outside OtoDock but do not say what those people may reach: "
                  f"{_named(apps)}. They show them nothing now.",
                  "Ask the agent to add the list of what visitors may reach to each app."]
    if removed and owner:
        lines += [f"The links of these apps had stopped because each app uses your own files: {_named(removed)}.",
                  "Those links were removed. A personal app that uses your own files cannot have a shared link."]
    elif removed:
        lines += [f"The links of these apps had stopped because each app uses files visitors may not see: "
                  f"{_named(removed)}.",
                  "Those links were removed. Make a new link once the app says what visitors reach."]
    return " ".join(lines)


async def _tell_people(title: str, source: str, apps: list[dict], removed: list[dict],
                       body) -> None:
    from auth import roles
    from services.notifications import notification_manager
    shared_apps, personal_apps = _by_person(apps)
    shared_gone, personal_gone = _by_person(removed)
    for agent in sorted(set(shared_apps) | set(shared_gone)):
        await notification_manager.fire_notification(
            title=title, body=body(shared_apps.get(agent, []), shared_gone.get(agent, [])),
            severity="warning", scope="agent", target=agent, agent_slug=agent,
            source="platform", source_id=f"{source}/{agent}", audience=roles.MANAGER,
        )
    for owner in sorted(set(personal_apps) | set(personal_gone)):
        await notification_manager.fire_notification(
            title=title, body=body(personal_apps.get(owner, []), personal_gone.get(owner, []), owner=True),
            severity="warning", scope="user", target=owner, source="platform", source_id=f"{source}/personal",
        )


async def list_step() -> str | None:
    """Once, at the first 2.1 start: the start record, the stopped links
    removed, then the notices, then the flag. A notice that fails leaves the
    flag unset, so the step runs again at the next start: it removes no link
    made since its first run, and names the apps it removed then."""
    if await asyncio.to_thread(task_store.get_platform_setting, LIST_FLAG):
        return None
    record = await asyncio.to_thread(_start_record)
    now_removed = await asyncio.to_thread(_remove_stopped_links, record["since"])
    if now_removed:
        record["removed"] = record["removed"] + now_removed
        await asyncio.to_thread(task_store.set_platform_setting, LIST_START, json.dumps(record))
    removed = record["removed"]
    apps = await asyncio.to_thread(_apps_with_no_list)
    if apps or removed:
        await _tell_people(LIST_TITLE, "outside-list/first-boot", apps, removed, _list_body)
    await asyncio.to_thread(task_store.set_platform_setting, LIST_FLAG, "1")
    if not (apps or removed):
        return None
    return f"{len(apps)} apps with no list told, the stopped links of {len(removed)} apps removed"
