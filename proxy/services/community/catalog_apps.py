"""The community catalog's apps on an agent: the record of each app an agent
holds from the catalog, whether a template carried it, a template named it or
a manager added it alone, and the one install of such an app. The template
updater's app layer reads its copies here too."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import config
from core import layout
from services.community import template_sig
from services.community.community_agent_template_store import (
    AppItem,
    app_item_to_dict,
)
from storage.apps import db_catalog_apps

if TYPE_CHECKING:
    from collections.abc import Callable

    from services.community.catalog_trust import Checked
    from services.community.community_agent_updater import _Run

logger = logging.getLogger("otodock.community-agent-installer")

SLUG_TAKEN = "This agent already has an app named {slug}."
ENTRY_HELD = "This agent already has this app, called {title}."
APP_LIMIT = "This agent holds as many apps as it can. Remove one first."
BUTTON_TOOL_WAITS = ("This app's buttons use {tool}, which this agent does not have yet. An admin was asked for it. "
                     "Add the app again when it is on.")
KIND_REFUSED = {
    db_catalog_apps.KIND_AGENT: "This agent has no shared space, so it cannot take an app for the team.",
    db_catalog_apps.KIND_USER: "This agent has no personal spaces, so it cannot take an app for each member.",
}


class CatalogAppRefused(Exception):
    """An install refused before anything was written: ``status`` for the
    route, ``detail`` a sentence a person reads."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _installed_runs_server(agent: str, item: AppItem) -> bool:
    """Whether the installed version of a template app has a server: the
    agent's shared app of that name by its live release, else a per-user
    app's stored copy (the seed of the installed version). What cannot be
    read counts as none, so the dialog then says the new version adds one.
    A shared app of the same name that runs a server hides the line, and its
    consent then never covers a server added to a live copy."""
    from services.apps import app_sandbox, releases
    from services.community import template_app_seeder
    from storage import database as task_store
    row = task_store.get_app_by_slug(agent, "", item.slug)
    if row and releases.live_runs_server(row):
        return True
    source = template_app_seeder.seed_source_dir(agent, item.slug, item.visibility)
    return bool(template_app_seeder.unlinked(source, config.get_agent_dir(agent))
                and app_sandbox.server_entry(source))


def _tree_unchanged(folder: Path, old: AppItem | None, template_doc: dict) -> bool:
    """D6: the working tree minus app.json still hashes to the installed
    version's tree, and the manifest still reads as the template's (an app
    with fire_task buttons is compared without their targets, which the
    seed rewrote; a record from before that baseline, on its tree alone).
    Every file is read without following a link: a file turned into one
    after the walk makes the tree an edited one. Blocking: a worker-thread
    call."""
    from services.apps import releases
    if old is None:
        return False
    try:
        tree = template_sig.tree_sha(folder, [rel for rel, _path in releases.walk_tree(folder)])
    except (releases.ReleaseInvalid, OSError):
        return False
    if tree != old.tree_sha:
        return False
    try:
        local_doc = json.loads(template_sig.read_file(folder, template_sig.MANIFEST_DOC).decode("utf-8"))
    except (OSError, ValueError):
        local_doc = None
    if not isinstance(local_doc, dict):
        local_doc = None
    fires = [a for a in ((local_doc or template_doc).get("actions") or [])
             if isinstance(a, dict) and a.get("type") == "fire_task"]
    if fires:
        if not old.app_json_masked_sha:
            return True
        return local_doc is not None and template_sig.sha256_text(
            template_sig.canonical(template_sig.targets_masked(local_doc))) == old.app_json_masked_sha
    if local_doc is None:
        return False
    return template_sig.sha256_text(template_sig.canonical(local_doc)) == old.app_json_sha


def _plan_copy_triggers(run: _Run, item: AppItem, old: AppItem | None, owner_sub: str | None,
                        seen: set[str]) -> list[dict]:
    """Which of the new blueprint's triggers the re-import seeds for one
    copy: one with a row is passed
    (the seed re-points a stale handler and leaves the rest); one the
    installed version knew and the member deleted is left out — removed
    locally; one new to the record is added. Reported once per trigger,
    not per copy."""
    from storage.automation import trigger_store
    old_slugs = {str(t.get("slug") or "") for t in (old.blueprint.get("triggers") or [])} if old else set()
    out: list[dict] = []
    for t in item.blueprint.get("triggers") or []:
        if not isinstance(t, dict):
            continue
        slug = str(t.get("slug") or "")
        what = f"the trigger '{slug}' of the app '{item.slug}'"
        existing = trigger_store.find_template_trigger(
            run.agent, f"{item.slug}__{slug}", owner_sub if item.visibility == db_catalog_apps.KIND_USER else None)
        if existing is not None:
            out.append(t)
            continue
        if slug in old_slugs:
            if what not in seen:
                seen.add(what)
                run.removed(what)
            continue
        out.append(t)
        if what not in seen:
            seen.add(what)
            run.added(what)
    return out


def _pause_stale_triggers(run: _Run, item: AppItem, app_id: str, doc: dict) -> None:
    """After a copy took the new version: a seeded trigger whose handler
    the new manifest no longer declares is paused with the reason (an
    update never deletes); the report's notes say so."""
    from services.apps import manifest as _mf
    from storage.automation import trigger_store
    names = set(_mf.parse_handlers({"handlers": json.dumps(doc.get("handlers") or {})}).get("on_trigger") or [])
    for t in trigger_store.list_triggers_for_app(app_id):
        if not t.get("community_template") or not t.get("enabled") or (t.get("handler") or "") in names:
            continue
        trigger_store.set_trigger_enabled(t["id"], False)
        trigger_store.set_last_error(t["id"], f"the app's new version has no handler '{t.get('handler')}'")
        # Named as the blueprint names it (the report's other lines do), not
        # by the row's ``<app>-<slug>``.
        bslug = str(t.get("community_template_item_slug") or "").split("__", 1)[-1] or str(t.get("slug") or "")
        note = f"the trigger '{bslug}' of the app '{item.slug}' is paused: the new version has no handler '{t.get('handler')}'"
        notes = run.report.setdefault("notes", [])
        if note not in notes:
            notes.append(note)


# ── the one install ─────────────────────────────────────────────────────────


# Which copies a consent approves, recorded when it is given
# (``template_app_seeder.admits``): every copy (an admin's), the team's copy
# and the person's own (a person who may approve the agent's team apps), or
# the person's own copy alone.
REACH_EVERYONE = "everyone"
REACH_TEAM = "team"
REACH_OWN = "own"
# Every copy, given by a manager of the agent who is no admin over a version
# whose download OtoDock's catalog check proved (``catalog_trust.Checked``,
# kept beside it as ``checked``): an admin's reach while the key that
# signed the list is still trusted, the team's after.
REACH_CHECKED = "checked"
CONSENT_REACHES = (REACH_EVERYONE, REACH_TEAM, REACH_OWN, REACH_CHECKED)


def given_reach(by_sub: str, agent: str, *, proven: bool = False, capped: bool = False) -> str:
    """The reach of ``by_sub``'s consent on ``agent``, read from their
    standing at this moment through the approval rule
    (``manifest.sub_can_approve_surface``): it keeps covering what it
    covered then, after its person has left. ``proven``: OtoDock's catalog
    check proved the download the consent is given over (a manager's
    update): then a manager of the agent reaches every copy. ``capped``: the dialog said
    each member approves their own copy, so no reach is wider than the
    team's, an admin's either. Synchronous."""
    from auth import roles
    from auth.providers import effective_role_of
    from services.apps.manifest import sub_can_approve_surface
    if not sub_can_approve_surface(by_sub, {"agent": agent, "username": "", "owner_sub": None}):
        return REACH_OWN
    if capped:
        return REACH_TEAM
    role = effective_role_of(by_sub, agent)
    if roles.is_admin(role):
        return REACH_EVERYONE
    return REACH_CHECKED if proven and roles.can_manage(role) else REACH_TEAM


def consent_scope(reach: str) -> str:
    """The words a dialog says of a reach: ``everyone`` for every copy,
    ``own`` for the shared copies and one's own."""
    return "everyone" if reach in (REACH_EVERYONE, REACH_CHECKED) else "own"


#: An update's dialog said every member, and its download's check cannot give it.
SCOPE_CHANGED = "This version could not be checked now. Open the update again."


def scope_now(by_sub: str, agent: str, proven: bool) -> str:
    """The words an update's dialog says for ``by_sub`` on ``agent``, over a
    download the catalog check proves or not (``proven``; the store's
    preview has downloaded nothing and passes whether every address it may
    come from is OtoDock's): the reach the consent would record now.
    Synchronous."""
    return consent_scope(given_reach(by_sub, agent, proven=proven))


def update_reach(by_sub: str, agent: str, checked: Checked | None, said: str | None) -> dict[str, Any] | None:
    """How an update's consent is given, from the scope its dialog's box said
    (``said``, the body's ``consent_scope``): the verdict it may carry and
    whether it is capped (``given_consent``'s keywords). "everyone" stands
    only while this download's check (``checked``) gives it, else None, which
    the caller refuses with ``SCOPE_CHANGED``; "own" caps every presser at
    the team's, an admin too; None, from a dialog that sends none or an
    update with the box unticked, keeps the rule from before. The one rule
    of both updates. Synchronous."""
    if said == "everyone" and scope_now(by_sub, agent, checked is not None) != "everyone":
        return None
    return {"checked": checked if said == "everyone" else None, "capped": said == "own"}


def given_consent(item: AppItem, given_sig: str, by_sub: str, *, server: bool, agent: str,
                  checked: Checked | None = None, capped: bool = False) -> dict:
    """The consent a person gave to one app in a dialog: their signature
    when it is the folder's, else none. ``server``: the dialog showed the
    app's server (``template_app_seeder.consent_reach``). ``reach``: the
    copies it approves on ``agent`` (:func:`given_reach`, proven by the
    verdict ``checked``, and ``capped``); a ``checked`` reach keeps the
    verdict beside it.
    Synchronous: it reads the person's standing."""
    from services.apps import app_sandbox
    if not by_sub or not given_sig or given_sig != item.sig:
        return {}
    reach = given_reach(by_sub, agent, proven=checked is not None, capped=capped)
    entry: dict[str, Any] = {"sig": item.sig, "by": by_sub, "at": datetime.now(timezone.utc).isoformat(),
                             "reach": reach}
    if reach == REACH_CHECKED and checked is not None:
        entry["checked"] = checked.as_dict()
    if server and item.dir is not None and app_sandbox.server_entry(item.dir):
        entry["server"] = True
    return entry


NO_AGENT = "There is no such agent."


def mode_refusal(agent_row: dict, kind: str) -> str:
    """The sentence when the agent's mode takes no app of ``kind``, "" when
    it does. Synchronous."""
    from services.community import template_app_seeder as seeder
    return "" if kind in seeder.agent_kinds(agent_row) else KIND_REFUSED[kind]


def name_taken(agent: str, slug: str, kind: str, owner_username: str) -> bool:
    """Whether ``slug`` is taken on the agent: a record of a catalog app of
    that name, or an app or a folder of that name, with no row too, in the
    scope the first copy goes to (the shared scope for a team's app, the
    installer's own for an app of each member). Synchronous."""
    from storage import database as task_store
    if db_catalog_apps.get(agent, slug) is not None:
        return True
    username = owner_username if kind == db_catalog_apps.KIND_USER else ""
    if task_store.get_app_by_slug(agent, username, slug) is not None:
        return True
    return (config.get_agent_dir(agent) / layout.scope_workspace(username) / "apps" / slug).is_dir()


def entry_held(agent: str, entry: str, registry: dict | None = None) -> str:
    """The title of the app the agent already holds from the catalog entry
    ``entry``, under any slug and of either kind, "" when it holds none. A
    template's record stays while the template names the entry, whoever
    removed their copy; a manager's removal of an app added alone takes its
    record. A template's record with no entry holds it too where the
    catalog's version of that template (``registry``) names the entry under
    the record's slug: a template that carried the app before it named the
    entry wrote none (an install that comes from 2.0). Synchronous."""
    for record in db_catalog_apps.list_by_entry(entry, agent=agent):
        return str(record["item"].get("title") or record["slug"])
    named = _templates_naming(registry or {}, entry)
    if named:
        for record in db_catalog_apps.list_for_agent(agent):
            if not record["entry"] and (record["template"], record["slug"]) in named:
                return str(record["item"].get("title") or record["slug"])
    return ""


def _templates_naming(registry: dict, entry: str) -> set[tuple[str, str]]:
    """The ``(template, slug)`` pairs under which the registry's templates
    name the catalog entry ``entry`` (their ``apps.json``)."""
    return {(str(t.get("slug") or ""), str(a.get("slug") or ""))
            for t in registry.get("agents") or [] if isinstance(t, dict)
            for a in t.get("apps") or [] if isinstance(a, dict) and a.get("entry") == entry}


def install_refusal(agent: str, slug: str, kind: str, owner_username: str, *,
                    entry: str = "", registry: dict | None = None) -> CatalogAppRefused | None:
    """Why an install of ``slug`` of ``kind`` into ``agent`` is refused, None
    when it is not: the agent, its mode, a folder that is a link, the
    catalog ``entry`` the agent already holds (the store's install alone:
    a template's own apps never ask it), then the name. The preview asks the
    same rules, and an install asks this before it writes anything.
    Synchronous."""
    from storage.agents import agent_store
    row = agent_store.get_agent(agent)
    if not row:
        return CatalogAppRefused(404, NO_AGENT)
    refused = mode_refusal(row, kind)
    if refused:
        return CatalogAppRefused(409, refused)
    from core import agent_folder
    if agent_folder.is_link(agent):
        return CatalogAppRefused(409, agent_folder.LINKED_FOLDER)
    held = entry_held(agent, entry, registry) if entry else ""
    if held:
        return CatalogAppRefused(409, ENTRY_HELD.format(title=held))
    if name_taken(agent, slug, kind, owner_username):
        return CatalogAppRefused(409, SLUG_TAKEN.format(slug=slug))
    if not has_room(agent, kind, owner_username):
        return CatalogAppRefused(409, APP_LIMIT)
    return None


def has_room(agent: str, kind: str, owner_username: str) -> bool:
    """Whether the copy's place has room under the agent's app limit, the
    deploy's own count. Synchronous."""
    from storage import database as task_store
    scope = owner_username if kind == db_catalog_apps.KIND_USER else ""
    return task_store.count_apps(agent, scope) < task_store.MAX_APPS_PER_SCOPE


async def install_app(agent: str, item: AppItem, *, template: str, entry: str, version: str,
                      consent: dict, by_sub: str, owner_sub: str | None, lone: bool) -> dict:
    """One catalog app onto an agent, the one install for every road: a
    template that carries or names it (``template``), or a manager's install
    of an entry alone (``entry``, ``lone``). Writes the agent's record of the
    app and its stored copy, then cuts the first copy (the shared one, or
    ``owner_sub``'s own) and queues every other member the app admits.
    ``by_sub`` is the person whose consent this is; ``owner_sub`` differs
    from it only when an admin installs a template for another person.
    Answers ``{slug, status: seeded | pending | failed, detail}``; a lone
    install whose first copy fails leaves no record and no stored copy.
    Raises ``CatalogAppRefused`` before anything is written."""
    from services.community import template_app_seeder as seeder
    owner_username = await asyncio.to_thread(_username, owner_sub) if owner_sub else ""
    refused = await asyncio.to_thread(install_refusal, agent, item.slug, item.visibility, owner_username,
                                      entry=entry if lone else "")
    if refused is not None:
        raise refused
    record: dict[str, Any] = {"agent": agent, "slug": item.slug, "template": template, "entry": entry,
              "kind": item.visibility, "version": version, "item": app_item_to_dict(item),
              "consent": dict(consent)}
    first_scope = owner_username if item.visibility == db_catalog_apps.KIND_USER else ""
    marked_before = await asyncio.to_thread(_marked_tasks, agent, seeder.mark_of(record)) if lone else set()
    await asyncio.to_thread(seeder.write_seed_source, agent, item)
    await asyncio.to_thread(
        db_catalog_apps.upsert, agent, item.slug, template=template, entry=entry, kind=item.visibility,
        version=version, item=record["item"], consent=record["consent"], installed_by=by_sub)
    if item.visibility == db_catalog_apps.KIND_AGENT:
        status, detail = await seeder.seed_shared_copy(agent, item, record)
    elif owner_sub:
        status, detail = await seeder.seed_user_copy(agent, owner_sub, item.slug, record=record)
    else:
        status, detail = seeder.PENDING, "no member has a copy yet"
    if lone and status == seeder.FAILED:
        # The name check proved no folder stood there: what the import cut
        # is the install's own, and goes with it.
        await _take_back(agent, config.get_agent_dir(agent) / layout.scope_workspace(first_scope) / "apps" / item.slug,
                         seeder.mark_of(record), marked_before)
        await asyncio.to_thread(_forget, agent, item.slug, item.visibility)
        return {"slug": item.slug, "status": status, "detail": detail}
    if item.visibility == db_catalog_apps.KIND_USER:
        for member in await asyncio.to_thread(_members, agent):
            if member["sub"] == owner_sub or not seeder.member_records([record], member["agent_role"]):
                continue
            seeder.enqueue(agent, member["sub"], item.slug)
    return {"slug": item.slug, "status": status, "detail": detail}


def _marked_tasks(agent: str, mark: str) -> set[str]:
    from storage import database as task_store
    return {t["id"] for t in task_store.list_dynamic_tasks(agent=agent) if t.get("community_template") == mark}


async def _take_back(agent: str, folder: Path, mark: str, before: set[str]) -> None:
    """A failed first copy's folder, through the files' own delete (a paired
    computer drops it too), and the tasks its import seeded."""
    from services.apps import app_follow
    from storage import database as task_store
    await app_follow.drop_folder(agent, folder)
    for task_id in await asyncio.to_thread(_marked_tasks, agent, mark) - before:
        await asyncio.to_thread(task_store.delete_dynamic_task, task_id)


def button_tools(app_json: dict) -> list[str]:
    """The tools an app's buttons call (its ``mcp_tool`` actions)."""
    return sorted({str(a.get("mcp")) for a in app_json.get("actions") or []
                   if isinstance(a, dict) and a.get("type") == "mcp_tool" and a.get("mcp")})


def _username(sub: str) -> str:
    from storage import database as task_store
    return task_store.get_username_by_sub(sub) or ""


def _members(agent: str) -> list[dict]:
    from storage.identity import db_users
    return db_users.get_agent_users(agent)


def _forget(agent: str, slug: str, kind: str) -> None:
    """A record and its stored copy go; the copies stay as they are."""
    from services.apps import releases
    from services.community import template_app_seeder as seeder
    from services.infra import safe_fs
    db_catalog_apps.delete(agent, slug)
    dst_root, dst_base = releases.agents_rel(seeder.seed_source_dir(agent, slug, kind))
    safe_fs.rmtree_beneath(dst_root, dst_base, missing_ok=True)


# ── an entry of the catalog, alone ──────────────────────────────────────────

NOT_IN_CATALOG = "This app is not in the catalog."
CHANGED = "This app changed in the catalog. Open it again."
NOT_PROVEN = "The catalog's page for this app does not match the app. Try again later."
MANAGERS_ONLY = "Only a manager of this agent adds, updates or removes a community app."
WITH_TEMPLATE = "This app came with the agent's template."
WITH_TEMPLATE_UPDATES = "This app came with the agent's template. It updates with the template."
NOT_HELD = "This agent holds no app of that name from the catalog."


def registry_entries(registry: dict) -> list[dict]:
    """The registry's app entries (2.0's registry has none)."""
    return [e for e in (registry.get("apps") or []) if isinstance(e, dict) and isinstance(e.get("slug"), str)]


def agent_apps(registry: dict, agent: str, can_manage: Callable[[str], bool]) -> list[dict]:
    """An agent's community apps as Agent Settings and the admin's panel
    list them: each record with its kind and version, the catalog's version
    and words, and what the viewer may do. A template's app updates with its
    template. Synchronous."""
    from services.community import template_app_seeder as seeder
    from services.community.community_agent_updater import catalog_is_newer
    entries = {e["slug"]: e for e in registry_entries(registry)}
    manages = can_manage(agent)
    out = []
    for r in db_catalog_apps.list_for_agent(agent):
        e = entries.get(r["entry"]) if r["entry"] else None
        lone = not r["template"]
        catalog_version = str((e or {}).get("version") or "")
        out.append({
            "slug": r["slug"], "entry": r["entry"], "kind": r["kind"], "version": r["version"],
            "title": str((e or {}).get("title") or seeder.item_of(r).title or r["slug"]),
            "summary": str((e or {}).get("summary") or ""), "has_icon": bool((e or {}).get("icon_url")),
            "with_template": r["template"], "catalog_version": catalog_version,
            "update_available": lone and catalog_is_newer(catalog_version, r["version"]),
            "can_update": lone and manages, "can_remove": lone and manages,
        })
    return out


def find_entry(registry: dict, slug: str) -> dict | None:
    return next((e for e in registry_entries(registry) if e["slug"] == slug), None)


def checked_entry(registry: dict, slug: str) -> dict:
    """The registry's entry, its documents proven against its signature
    (``template_sig.registry_item_holds``) and its kind one of the two.
    Raises ``CatalogAppRefused``."""
    entry = find_entry(registry, slug)
    if entry is None:
        raise CatalogAppRefused(404, NOT_IN_CATALOG)
    if entry.get("kind") not in db_catalog_apps.KINDS or not template_sig.registry_item_holds(entry):
        raise CatalogAppRefused(502, NOT_PROVEN)
    return entry


def installed_rows(agents_visible) -> dict[str, list[dict]]:
    """Every record that names an entry, by entry, for the store's rows:
    each ``{agent_slug, agent_name, slug, version, with_template}`` of an
    agent the viewer may see (``agents_visible(slug)``). Synchronous."""
    from storage.agents import agent_store
    out: dict[str, list[dict]] = {}
    names: dict[str, str] = {}
    for r in db_catalog_apps.list_entries():
        if not agents_visible(r["agent"]):
            continue
        if r["agent"] not in names:
            names[r["agent"]] = str((agent_store.get_agent(r["agent"]) or {}).get("display_name") or r["agent"])
        out.setdefault(r["entry"], []).append({
            "agent_slug": r["agent"], "agent_name": names[r["agent"]], "slug": r["slug"],
            "version": r["version"], "with_template": r["template"]})
    return out


async def install_entry(registry: dict, slug: str, *, agent: str, sig: str, kind: str, approve: bool,
                        approve_server: bool, u: Any) -> dict:
    """A manager's install of one catalog entry into an agent they manage:
    the entry named by its signature and kind as the dialog showed them,
    every refusal asked before anything is written, the folder fetched and
    proven against the registry's words, ``install_app``, and once its first
    copy did not fail, the tools the agent lacks through the install
    cascade. Answers ``{slug, status, detail, created_requests,
    ready_mcps}``; raises ``CatalogAppRefused`` (nothing written) with the
    sentence a person reads."""
    import shutil
    import uuid

    from services.community import community_agents_catalog, community_catalog
    from services.community.community_agent_template_store import (
        McpRequirement,
        TemplateValidationError,
        load_app_entry,
    )
    if not u.can_manage_agent(agent):
        raise CatalogAppRefused(403, MANAGERS_ONLY)
    entry = checked_entry(registry, slug)
    if entry.get("sig") != sig or entry.get("kind") != kind:
        raise CatalogAppRefused(409, CHANGED)
    if not community_catalog.platform_version_ok(entry.get("platform_min_version")):
        raise CatalogAppRefused(409, f"This app needs OtoDock {entry.get('platform_min_version')}.")
    owner_username = await asyncio.to_thread(_username, u.sub)
    refused = await asyncio.to_thread(install_refusal, agent, slug, kind, owner_username, entry=slug,
                                      registry=registry)
    if refused is not None:
        raise refused
    folder, _checked = await community_agents_catalog.fetch_and_extract_entry(slug)
    try:
        try:
            loaded = await asyncio.to_thread(load_app_entry, folder)
        except TemplateValidationError as exc:
            logger.warning("Catalog entry %s refused: %s", slug, exc)
            raise CatalogAppRefused(502, NOT_PROVEN) from exc
        if loaded.item.sig != sig or loaded.kind != kind or loaded.version != str(entry.get("version") or ""):
            raise CatalogAppRefused(409, CHANGED)
        if not registry_words_hold(entry, loaded.item, loaded.platform_min_version):
            raise CatalogAppRefused(502, NOT_PROVEN)
        consent = await asyncio.to_thread(given_consent, loaded.item, sig if approve else "", u.sub,
                                          server=approve_server, agent=agent)
        # A tool a button calls must be on before the copy's manifest is
        # checked: switched on by a presser who may, else asked of an admin
        # and nothing else written.
        buttons = button_tools(_manifest_of(cast("Path", loaded.item.dir)))
        if buttons:
            await _tools_first(agent, buttons, u, loaded.item.title or slug)
        # An admin who is no member of the agent gets no copy of an app for
        # each member: the members' copies are queued as for anyone.
        owner = u.sub if u.agent_roles.get(agent) or kind != db_catalog_apps.KIND_USER else None
        out = await install_app(agent, loaded.item, template="", entry=slug, version=loaded.version,
                                consent=consent, by_sub=u.sub, owner_sub=owner, lone=True)
    finally:
        await asyncio.to_thread(shutil.rmtree, folder.parents[1], True)
    from services.community import template_app_seeder as seeder
    if out["status"] == seeder.FAILED:
        return {**out, "created_requests": [], "ready_mcps": []}
    batch_id = str(uuid.uuid4())
    mcps = [McpRequirement(name=n) for n in loaded.item.requires_mcps if n not in buttons]
    cascade = await _cascade_missing(agent, mcps, u, batch_id, loaded.item.title or slug) if mcps else {
        "created_requests": [], "ready_mcps": []}
    if cascade["created_requests"]:
        from services.community import community_installer
        try:
            await community_installer.notify_batch_created(
                batch_id=batch_id, requester_sub=u.sub, target_agent_slug=agent, template_slug="",
                app_title=loaded.item.title or slug)
        except Exception:
            logger.exception("app %s on %s: the tools' notice was not sent", slug, agent)
    return {**out, **cascade}


def registry_words_hold(shown: dict, item: AppItem, floor: str = "") -> bool:
    """Whether the registry's words for an app outside its signature are its
    folder's: the kind, that it has its own program, the oldest OtoDock it
    runs on (``floor``, an entry's own) and the guide it brings for the
    agent. A dialog showed them, and a first copy's program goes live under
    the consent."""
    from services.apps import app_sandbox
    has_server = bool(item.dir is not None and app_sandbox.server_entry(item.dir))
    kind = str(shown.get("kind") or shown.get("visibility") or "")
    return ((shown.get("has_server") is True) == has_server
            and str(shown.get("platform_min_version") or "") == (floor or "")
            and str(shown.get("guide") or "").strip() == item.guide
            and kind in ("", item.visibility))


def consent_for_shown(registry_item: dict, apps: list[AppItem], consent: dict[str, str]) -> dict[str, str]:
    """A template dialog's consent, keeping only the apps whose registry
    words are their folders' (``registry_words_hold``): an app the dialog
    showed otherwise gets no consent and waits on its card."""
    shown = {str(a.get("slug") or ""): a for a in registry_item.get("apps") or [] if isinstance(a, dict)}
    kept = dict(consent)
    for item in apps:
        if item.slug in kept and item.slug in shown and not registry_words_hold(shown[item.slug], item, item.floor):
            logger.warning("app %s: the catalog's words differ from its folder, its consent is not kept", item.slug)
            kept.pop(item.slug)
    return kept


async def _tools_first(agent: str, names: list[str], u: Any, title: str) -> None:
    """The tools an app's buttons call, before any write: the ones the agent
    lacks go through the install cascade (an admin's press, or a tool every
    agent may have, switches them on); one still missing after it waits for
    an admin, who is told, and the install refuses with its sentence."""
    import uuid

    from services.apps.manifest import assigned_mcp_keys
    from services.community import community_agents_catalog, community_installer
    from services.community.community_agent_template_store import McpRequirement
    missing = [n for n in names if n not in await asyncio.to_thread(assigned_mcp_keys, agent)]
    if not missing:
        return
    batch_id = str(uuid.uuid4())
    cascade = await _cascade_missing(agent, [McpRequirement(name=n) for n in missing], u, batch_id, title)
    still = [n for n in missing if n not in await asyncio.to_thread(assigned_mcp_keys, agent)]
    if not still:
        return
    if cascade["created_requests"]:
        try:
            await community_installer.notify_batch_created(
                batch_id=batch_id, requester_sub=u.sub, target_agent_slug=agent, template_slug="", app_title=title)
        except Exception:
            logger.exception("app %s on %s: the tools' notice was not sent", title, agent)
    labels = await community_agents_catalog.mcp_labels(still)
    raise CatalogAppRefused(409, BUTTON_TOOL_WAITS.format(tool=", ".join(labels.get(n, n) for n in still)))


async def _cascade_missing(agent: str, mcps: list, u: Any, batch_id: str, title: str) -> dict:
    """The tools the app needs that the agent lacks, through the install
    cascade: an admin's install adds them, anyone else's asks under one
    batch."""
    from services.community import community_agent_installer as inst
    from storage.mcp import mcp_request_store, mcp_store
    enabled = set(await asyncio.to_thread(mcp_store.get_manager_enabled_mcps, agent))
    open_pairs = await asyncio.to_thread(mcp_request_store.open_requests_by_pair)
    wanted = [m for m in mcps if m.name not in enabled and (m.name, agent) not in open_pairs]
    if not wanted:
        return {"created_requests": [], "ready_mcps": []}
    return await inst._cascade_required_mcps(
        mcps=wanted, source=f"the community app '{title}'", target_slug=agent, installer_user_sub=u.sub,
        installer_role=u.role, batch_id=batch_id)


async def remove_app(agent: str, slug: str, u: Any) -> dict:
    """A manager takes an app they added alone out of an agent: the record
    and its stored copy go, the copies stay as their people's own apps (the
    mark and the catalog's lineage cleared, a link to another agent's app
    kept, their tasks and triggers theirs), and no further member gets one.
    A copy its person removed and left empty (no folder, no release) goes,
    so the name is free again. A template's app is the template's. It waits
    for a running update of the agent, which writes the record back last."""
    if not u.can_manage_agent(agent):
        raise CatalogAppRefused(403, MANAGERS_ONLY)
    from services.community import template_app_seeder as seeder
    from services.community.community_agent_updater import agent_lock
    from storage import database as task_store
    async with agent_lock(agent):
        record = await asyncio.to_thread(db_catalog_apps.get, agent, slug)
        if record is None:
            raise CatalogAppRefused(404, NOT_HELD)
        if record["template"]:
            raise CatalogAppRefused(409, WITH_TEMPLATE)
        ref = seeder.template_ref(seeder.mark_of(record), slug)
        rows = await asyncio.to_thread(task_store.list_rows_by_template_ref, agent, ref)
        kept = 0
        for row in rows:
            await asyncio.to_thread(_release_copy, row)
            kept += await asyncio.to_thread(_drop_if_empty, row)
        await asyncio.to_thread(_forget, agent, slug, record["kind"])
    return {"slug": slug, "copies": kept}


def _release_copy(row: dict) -> None:
    from services.community import template_app_seeder as seeder
    from storage import database as task_store
    from storage.apps import db_apps
    task_store.release_template_row(row["id"])
    if seeder.catalog_lineage(row) is not None:
        db_apps.set_follows(row["id"], "")


def _drop_if_empty(row: dict) -> int:
    """0 when ``row`` was a copy its person removed and nothing of it is
    left (no release, no folder), deleted so the name is free; else 1."""
    from storage.apps import db_apps
    empty = (row.get("template_state") == "opted_out" and not row.get("release_path")
             and not _copy_folder(row).is_dir())
    if empty:
        db_apps.delete_app(row["id"])
        return 0
    return 1


# ── one update ──────────────────────────────────────────────────────────────

EDITED = "Your copy of {app} has changes of its own. Its card offers a merge with the new version."
EDITED_TITLE = "A new version of {app}"
EDITED_REASON = "edited, its card offers a merge"
SEND_REFUSED = "This app came from the community catalog. Changes go back to the catalog by its own review."
STORED_CHANGED = ("This agent's copy of the catalog's version was changed on this install. Ask a manager to update "
                  "the app again.")
NO_NEW_VERSION = "This app has no newer version from the community catalog."
MERGE_DUE = "This app has changes of its own. Ask the agent to merge, or replace it with the catalog's version."
MERGE_ASKED = "Version {version} waits beside this app. This card goes when the agent has merged it and deployed."


def _copy_folder(row: dict) -> Path:
    return config.get_agent_dir(row["agent"]) / (row.get("rel_path") or "")


def _manifest_of(folder: Path) -> dict:
    try:
        doc = json.loads(template_sig.read_file(folder, template_sig.MANIFEST_DOC).decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def write_lineages(agent: str, record: dict) -> int:
    """The lineage of every copy of a record, once, before the record first
    moves, judged against the item it holds at that moment: an unchanged
    copy at its highest release (a cut that waits for approval counts), an
    edited one at 0, so its card offers the merge. Every row of the record is
    written whatever its state; a row that holds a lineage already (a stopped
    one, or one that follows another agent's app) is left as it is. The
    record keeps the mark that it was done (``lineage_done``), so neither a
    second run nor a restart judges again. Synchronous."""
    from services.apps import releases
    from services.community import template_app_seeder as seeder
    from storage import database as task_store
    from storage.apps import db_apps
    if record.get("lineage_done"):
        return 0
    item = seeder.item_of(record)
    doc = _manifest_of(seeder.seed_source_dir(agent, record["slug"], record["kind"]))
    ref = seeder.template_ref(seeder.mark_of(record), record["slug"])
    written = 0
    for row in task_store.list_rows_by_template_ref(agent, ref):
        if row.get("follows"):
            continue
        unchanged = _tree_unchanged(_copy_folder(row), item, doc)
        db_apps.set_follows(row["id"], json.dumps(
            {seeder.LINEAGE: 1, "sig": item.sig, "copy_release": releases.highest_number(row) if unchanged else 0},
            sort_keys=True))
        written += 1
    db_catalog_apps.mark_lineage_done(agent, record["slug"])
    return written


def _keep_base(row: dict, seed: Path, version: str) -> None:
    """An edited copy at an update: its lineage stands at 0, so its card
    offers the merge, and the stored copy of the version it stands at is kept
    beside its releases as the base the merge compares with (a first base
    stays)."""
    from services.apps import app_follow, releases
    from services.community import template_app_seeder as seeder
    from storage.apps import db_apps
    follow = seeder.catalog_lineage(row)
    if follow is None or follow.get("stopped"):
        return
    follow = {**follow, "copy_release": 0}
    if not follow.get("base") and seed.is_dir():
        try:
            releases.copy_tree(seed, releases.app_release_dir(row) / app_follow.BASE_DIRNAME, replace=True)
            follow["base"] = version
        except (OSError, releases.ReleaseInvalid):
            logger.warning("App %s: the version it stands at was not kept as its merge base", row.get("slug"))
    db_apps.set_follows(row["id"], json.dumps(follow, sort_keys=True))


def _merged_base(row: dict, follow: dict, record: dict) -> None:
    """A copy whose merge settled keeps the version it merged as its base:
    the stored copy of the record's version, while that is the merged one,
    else no base. Synchronous."""
    from services.apps import app_follow, releases
    from services.community import template_app_seeder as seeder
    base_dir = releases.app_release_dir(row) / app_follow.BASE_DIRNAME
    item = seeder.item_of(record)
    seed = seeder.matched_copy(item, seeder.seed_source_dir(row["agent"], row["slug"], record["kind"])) \
        if item.sig == follow.get("sig") else None
    try:
        if seed is not None:
            releases.copy_tree(seed, base_dir, replace=True)
            follow["base"] = str(record.get("version") or "")
            return
    except (OSError, releases.ReleaseInvalid):
        logger.warning("App %s: the version it merged was not kept as its merge base", row.get("slug"))
    finally:
        seeder.drop_copy(seed)
    follow.pop("base", None)
    releases.remove_tree(base_dir)


async def _tell_edited(agent: str, owner_sub: str, item: AppItem, version: str) -> None:
    from services.notifications import notification_manager
    try:
        await notification_manager.fire_notification(
            title=EDITED_TITLE.format(app=item.title or item.slug), body=EDITED.format(app=item.title or item.slug),
            severity="info", scope="user", target=owner_sub, source="community_app",
            source_id=f"{agent}:{item.slug}:{version}")
    except Exception:
        logger.exception("app %s on %s: the edited copy's notice was not sent", item.slug, agent)


async def update_copies(run: _Run, item: AppItem, record: dict, old_item: AppItem | None, *, mark: str,
                        origin: tuple[str, str], version: str, old_version: str, members: list[dict],
                        trig_seen: set[str], hold: bool = False) -> None:
    """Every copy of one catalog app at a manager's update (a template's, or
    Browse's of an app added alone), the record about to move to ``item``.
    An untouched copy takes the new version at once, written over its folder
    (``data/``, dotfiles and ``node_modules`` stay), live where the record's
    consent covers it, else waiting on its member's card; an edited one is
    never overwritten, keeps the version it stands at as its merge base, and
    its card offers the merge, its member told once; a hidden, opted-out or
    removed copy is left alone; a member without a copy gets one. ``hold``
    (an update given no yes) parks every copy's new release for a person.
    Each copy's lineage was written before (``write_lineages``)."""
    from services.apps import app_blueprints, app_deploy
    from services.community import template_app_seeder as seeder
    from storage import database as task_store
    from storage.pg import run_db
    assert item.dir is not None
    doc = _manifest_of(item.dir)
    ref = seeder.template_ref(mark, item.slug)
    seed = seeder.seed_source_dir(run.agent, item.slug, item.visibility)
    copies: list[tuple[str, str | None]] = []
    if item.visibility != "user":
        copies.append(("", None))
    else:
        rows = await asyncio.to_thread(task_store.list_rows_by_template_ref, run.agent, ref)
        seen = set()
        for r in rows:
            if r.get("template_state") in ("opted_out", "removed"):
                continue
            copies.append((r.get("username") or "", r.get("owner_sub")))
            seen.add(r.get("owner_sub"))
    judged: list[tuple[str, str | None, dict | None, str]] = []
    for username, owner_sub in copies:
        what = f"the app '{item.slug}'" + (f" of {username}" if username else "")
        folder = run.agent_dir / layout.scope_workspace(username) / "apps" / item.slug
        row = await asyncio.to_thread(task_store.get_app_by_slug, run.agent, username, item.slug)
        if row is None and not folder.is_dir():
            judged.append((username, owner_sub, None, "missing"))
        elif row is not None and not row.get("template_ref"):
            run.report["kept"].append({"what": what, "reason": "own app", "path": "", "new_path": ""})
        elif row is not None and row.get("hidden"):
            # The dashboard's X parked it; a release would unhide it.
            run.report["kept"].append({"what": what, "reason": "hidden by its owner", "path": "", "new_path": ""})
        elif row is not None and (seeder.catalog_lineage(row) or {}).get("stopped"):
            run.report["kept"].append({"what": what, "reason": "it stopped following the catalog",
                                       "path": "", "new_path": ""})
        elif (old_item is None or old_item.sig != item.sig) and await asyncio.to_thread(
                _tree_unchanged, folder, item, doc):
            # A retry after an update that failed later on: this copy took
            # the new version already (the record still names the old one).
            run.same()
        elif await asyncio.to_thread(_tree_unchanged, folder, old_item, doc):
            judged.append((username, owner_sub, row, "take" if old_item is None or old_item.sig != item.sig
                           else "same"))
        else:
            judged.append((username, owner_sub, row, "edited"))
            if run.apply and row is not None:
                await asyncio.to_thread(_keep_base, row, seed, old_version)
    if run.apply:
        await asyncio.to_thread(seeder.write_seed_source, run.agent, item)
    for username, owner_sub, row, verdict in judged:
        what = f"the app '{item.slug}'" + (f" of {username}" if username else "")
        if verdict == "same":
            run.same()
            continue
        if verdict == "edited":
            run.report["kept"].append({"what": what, "reason": EDITED_REASON, "path": "", "new_path": ""})
            if run.apply and owner_sub:
                await _tell_edited(run.agent, owner_sub, item, version)
            continue
        if verdict == "missing":
            if item.visibility != "user":
                if old_item is not None:
                    run.removed(what)
                    continue
                if run.apply:
                    st, _detail = await seeder.seed_shared_copy(run.agent, item, record, hold=hold)
                    if st == "pending":
                        run.report["pending_apps"].append(item.slug)
                run.added(what)
            continue
        if run.apply and verdict == "take" and row is not None and not await asyncio.to_thread(
                _tree_unchanged, run.agent_dir / layout.scope_workspace(username) / "apps" / item.slug, old_item, doc):
            # Changed between the first look and its write: kept, as an edited copy.
            await asyncio.to_thread(_keep_base, row, seed, old_version)
            run.report["kept"].append({"what": what, "reason": EDITED_REASON, "path": "", "new_path": ""})
            if owner_sub:
                await _tell_edited(run.agent, owner_sub, item, version)
            continue
        trig_items = await asyncio.to_thread(_plan_copy_triggers, run, item, old_item, owner_sub, trig_seen)
        if run.apply:
            entry = record.get("consent") or None
            by, _why = await run_db(seeder.admits, item, entry, run.agent, username, owner_sub)
            try:
                res = await app_blueprints.import_folder(
                    run.agent, username, owner_sub, item.slug, item.dir,
                    template_slug=mark, tasks=list(item.blueprint.get("tasks") or []),
                    cold=True, approve_as=by, **seeder.consent_reach(item, entry, row), template_ref=ref,
                    triggers=trig_items, origin=origin, hold=hold, replace=False)
            except Exception as e:  # noqa: BLE001  # an app's deploy spans the store and the pipeline, it is reported kept
                run.report["kept"].append({"what": what, "reason": f"the new version failed to deploy: {e}",
                                           "path": "", "new_path": ""})
                continue
            if res.get("status") == app_deploy.RESULT_REFUSED:
                problems = "; ".join(str(p.get("message") or p) if isinstance(p, dict) else str(p)
                                     for p in (res.get("problems") or [])[:3])
                run.report["kept"].append({"what": what, "path": "", "new_path": "",
                                           "reason": "the new version was refused: " + (problems or "see the app's card")})
                continue
            waits = res.get("status") == app_deploy.RESULT_PENDING_APPROVAL
            if waits:
                run.report["pending_apps"].append(item.slug + (f" ({username})" if username else ""))
                # A copy that starts to wait was told by its deploy, with the
                # reason. A new version over a release that already waited
                # is news its deploy keeps quiet about: told here, with the
                # result's reasons, so only who may approve it hears.
                fresh = await run_db(task_store.get_app, str(res.get("app_id") or "")) \
                    if res.get("superseded") else None
                if fresh is not None:
                    await app_deploy._notify_pending(
                        fresh, int(fresh.get("pending_release") or 0), str(res.get("waiting") or ""),
                        lowers=bool(res.get("lowers_approval")), adds_server=bool(res.get("adds_server")),
                        manager=bool(res.get("manager_approves")), keys_reason=str(res.get("secrets_reason") or ""),
                        folder_changed=res.get("folder_changed") is True)
            if res.get("app_id"):
                await asyncio.to_thread(_pause_stale_triggers, run, item, str(res["app_id"]), doc)
                edited = res.get("folder_changed") is True
                await asyncio.to_thread(_moved_lineage, str(res["app_id"]), item.sig, edited=edited)
                taken = await run_db(task_store.get_app, str(res["app_id"])) if edited else None
                if taken is not None:
                    await asyncio.to_thread(_keep_base, taken, seed, version)
            if waits:
                # Named under the releases that wait, never as updated.
                continue
        run.replaced(what)
    if item.visibility == "user":
        have = {o for _u, o in copies}
        for m in members:
            if m["sub"] in have or not seeder.member_records([record], m["agent_role"]):
                continue
            who = await asyncio.to_thread(task_store.get_username_by_sub, m["sub"]) or m["sub"]
            if run.apply:
                st, _detail = await seeder.seed_user_copy(run.agent, m["sub"], item.slug, record=record, hold=hold)
                if st == "pending":
                    run.report["pending_apps"].append(f"{item.slug} ({who})")
                if st not in ("seeded", "pending"):
                    continue
            run.added(f"the app '{item.slug}' for {who}")


def _moved_lineage(app_id: str, sig: str, *, edited: bool = False) -> None:
    """A copy that took the new version at an update: its lineage moves to it
    (the merge base it kept is the version before, so it goes), at 0 when
    the copy holds changes of its own (``edited``), so its card offers the
    merge."""
    from services.apps import app_follow, releases
    from services.community import template_app_seeder as seeder
    from storage import database as task_store
    from storage.apps import db_apps
    row = task_store.get_app(app_id)
    if row is None or (seeder.catalog_lineage(row) or {}).get("stopped"):
        return
    if row.get("follows") and seeder.catalog_lineage(row) is None:
        return
    db_apps.set_follows(app_id, json.dumps({seeder.LINEAGE: 1, "sig": sig,
                                            "copy_release": 0 if edited else releases.highest_number(row)},
                                           sort_keys=True))
    releases.remove_tree(releases.app_release_dir(row) / app_follow.BASE_DIRNAME)


class _LoneRun:
    """What ``update_copies`` reports into at Browse's update of an app added
    alone: the template update's run, its report alone."""

    def __init__(self, agent: str, by_sub: str) -> None:
        self.agent = agent
        self.agent_dir = config.get_agent_dir(agent)
        self.apply = True
        self.by_sub = by_sub
        self.report: dict[str, Any] = {"replaced": [], "added": [], "kept": [], "unchanged": 0, "pending_apps": []}

    def replaced(self, what: str) -> None:
        self.report["replaced"].append(what)

    def added(self, what: str) -> None:
        self.report["added"].append(what)

    def same(self) -> None:
        self.report["unchanged"] += 1

    def removed(self, what: str) -> None:
        self.report["kept"].append({"what": what, "reason": "removed locally", "path": "", "new_path": ""})


async def update_entry(registry: dict, slug: str, *, agent: str, sig: str, kind: str, approve: bool,
                       approve_server: bool, u: Any, consent_scope: str | None = None) -> dict:
    """Browse's Update of an app a manager added alone, by a manager of the
    agent: the entry's newer version named by the signature and kind its
    dialog showed, every copy's lineage written before anything moves, then
    each copy (``update_copies``), and the record moves last under the new
    consent (none given: the copies wait on their cards). A template's app
    updates with its template. ``consent_scope`` is the scope the dialog's
    box said, as the agent's update reads it (``community_agent_updater
    .apply``). Answers the copies' report."""
    import shutil

    from services.community import (
        community_agents_catalog,
        community_catalog,
    )
    from services.community.community_agent_template_store import (
        TemplateValidationError,
        load_app_entry,
    )
    from services.community.community_agent_updater import agent_lock, catalog_is_newer
    if not u.can_manage_agent(agent):
        raise CatalogAppRefused(403, MANAGERS_ONLY)
    # The record is read under the lock: a removal or another update that
    # ran meanwhile is what this one starts from.
    async with agent_lock(agent):
        record = await asyncio.to_thread(db_catalog_apps.get, agent, slug)
        if record is None:
            raise CatalogAppRefused(404, NOT_HELD)
        if record["template"]:
            raise CatalogAppRefused(409, WITH_TEMPLATE_UPDATES)
        entry = checked_entry(registry, record["entry"])
        if entry.get("sig") != sig or entry.get("kind") != kind or kind != record["kind"]:
            raise CatalogAppRefused(409, CHANGED)
        if not catalog_is_newer(str(entry.get("version") or ""), str(record.get("version") or "")):
            raise CatalogAppRefused(409, NO_NEW_VERSION)
        if not community_catalog.platform_version_ok(entry.get("platform_min_version")):
            raise CatalogAppRefused(409, f"This app needs OtoDock {entry.get('platform_min_version')}.")
        folder, checked = await community_agents_catalog.fetch_and_extract_entry(record["entry"])
        try:
            try:
                loaded = await asyncio.to_thread(load_app_entry, folder)
            except TemplateValidationError as exc:
                logger.warning("Catalog entry %s refused: %s", record["entry"], exc)
                raise CatalogAppRefused(502, NOT_PROVEN) from exc
            if loaded.item.sig != sig or loaded.kind != kind or loaded.version != str(entry.get("version") or ""):
                raise CatalogAppRefused(409, CHANGED)
            if not registry_words_hold(entry, loaded.item, loaded.platform_min_version):
                raise CatalogAppRefused(502, NOT_PROVEN)
            # Unticked, the update records no yes: a yes names the version it was given for.
            reach = await asyncio.to_thread(update_reach, u.sub, agent, checked, consent_scope if approve else None)
            if reach is None:
                raise CatalogAppRefused(409, SCOPE_CHANGED)
            consent = await asyncio.to_thread(given_consent, loaded.item, sig if approve else "", u.sub,
                                              server=approve_server, agent=agent, **reach)
            report = await move_record(agent, record, loaded, consent, by_sub=u.sub, hold=not consent)
        finally:
            await asyncio.to_thread(shutil.rmtree, folder.parents[1], True)
    return {"slug": slug, "version": loaded.version, **report}


async def move_record(agent: str, record: dict, loaded: Any, consent: dict, *, by_sub: str,
                      hold: bool = False) -> dict:
    """An app added alone moves to the version ``loaded`` holds: every copy's
    lineage first, then each copy (``update_copies``, ``hold`` passed on),
    then the record under ``consent``. A manager's update and the weekly
    update share it, each under the agent's update lock. Answers the copies'
    report."""
    from services.community import template_app_seeder as seeder
    item = loaded.item
    item.slug = record["slug"]
    await asyncio.to_thread(write_lineages, agent, record)
    moved = {**record, "version": loaded.version, "item": app_item_to_dict(item), "consent": consent}
    run = _LoneRun(agent, by_sub)
    await update_copies(cast("_Run", run), item, moved, seeder.item_of(record), mark=seeder.mark_of(record),
                        origin=seeder._origin(moved), version=loaded.version,
                        old_version=str(record.get("version") or ""),
                        members=await asyncio.to_thread(_members, agent), trig_seen=set(), hold=hold)
    await asyncio.to_thread(
        db_catalog_apps.upsert, agent, record["slug"], template="", entry=record["entry"], kind=record["kind"],
        version=loaded.version, item=moved["item"], consent=consent, installed_by=record["installed_by"])
    return run.report


NOTIFY_SWEEP_S = 24 * 3600
_last_notify_sweep = float("-inf")
NEW_VERSION_TITLE = "A new version of {app} is ready"
NEW_VERSION_BODY = "Version {version} is in the catalog. {agent} has {installed}. {who} updates it under Apps, in the agent's settings."


async def maybe_notify_updates() -> int:
    """Once a day: the managers of every agent that holds an entry added
    alone hear of the entry's newer version, once per version, the admins
    when the agent has no manager (a template's app is told by its
    template's notice). An unreachable registry tells nobody."""
    global _last_notify_sweep
    import time

    import httpx

    from auth import roles
    from services.community import community_agents_catalog
    from services.community.community_agent_updater import catalog_is_newer
    from services.notifications import notification_manager
    from storage.identity import db_users
    now = time.monotonic()
    if now - _last_notify_sweep < NOTIFY_SWEEP_S:
        return 0
    _last_notify_sweep = now
    try:
        registry = await community_agents_catalog.fetch_registry()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError):
        return 0
    entries = {e["slug"]: e for e in registry_entries(registry)}
    told = 0
    for record in await asyncio.to_thread(db_catalog_apps.list_entries):
        entry = entries.get(record["entry"])
        if record["template"] or entry is None:
            continue
        newer = str(entry.get("version") or "")
        if record.get("notified_version") == newer or not catalog_is_newer(newer, str(record.get("version") or "")):
            continue
        managers = [m["sub"] for m in await asyncio.to_thread(db_users.get_agent_users, record["agent"])
                    if roles.can_manage(m.get("agent_role"))]
        name = str(entry.get("title") or record["slug"])
        agent_name = await asyncio.to_thread(_agent_name, record["agent"])
        # An agent with no manager: an admin updates it.
        for sub in managers or [""]:
            try:
                await notification_manager.fire_notification(
                    title=NEW_VERSION_TITLE.format(app=name),
                    body=NEW_VERSION_BODY.format(version=newer, agent=agent_name, who="A manager" if sub else "An admin",
                                                 installed=(f"version {record['version']}" if record.get("version")
                                                            else "an older version")),
                    severity="info", source="community_app", source_id=f"{record['agent']}:{record['slug']}",
                    href=f"/agents/{record['agent']}/apps",
                    **({"scope": "user", "target": sub} if sub else {"scope": "admin"}))
                told += 1
            except Exception:
                logger.exception("app %s on %s: the new version's notice was not sent", record["slug"], record["agent"])
        await asyncio.to_thread(db_catalog_apps.mark_notified, record["agent"], record["slug"], newer)
    return told


def _agent_name(agent: str) -> str:
    from storage.agents import agent_store
    return str((agent_store.get_agent(agent) or {}).get("display_name") or agent)


# ── a catalog copy's card (services/apps/app_follow.py's catalog source) ────

NEVER_RELEASED = "This app has changes that were never released. Ask the agent to deploy them first, or to merge."
CATALOG_GONE = "This app no longer follows the community catalog. Choose Stop following in the app's menu."
MERGE_SENT = ("Version {version} of {app} is unpacked at {path}. Tell the agent to merge it into the app at "
              "/{rel} and deploy one release.")


def _stage_rel(row: dict, version: str, *, base: bool = False) -> str:
    """Where a merge unpacks the catalog's version (``base``: the version the
    copy stands at), beside the copy under a name no slug can take."""
    name = f"{row['slug']}.catalog-base" if base else f"{row['slug']}.catalog-v{version}"
    return f"{layout.scope_workspace(row.get('username') or '')}/apps/{name}"


def _copy_plain(src: Path, dest: Path) -> None:
    """The files of an app's folder ``src`` written to ``dest`` (cleared
    first), each read beneath its root without following a link."""
    from services.apps import releases
    from services.infra import safe_fs
    agents_root, dest_rel = releases.agents_rel(dest)
    src_root, src_base = releases.tree_root(src)
    safe_fs.rmtree_beneath(agents_root, dest_rel, missing_ok=True)
    for rel, _path in releases.walk_tree(src):
        safe_fs.copy_file_beneath(src_root, f"{src_base}/{rel}" if src_base else rel, agents_root, f"{dest_rel}/{rel}",
                                  max_size=releases.MAX_RELEASE_FILE_BYTES, mode=releases.RELEASE_FILE_MODE,
                                  mkdirs=True)


class _CatalogSource:
    """A copy whose lineage is the catalog's: its record is the agent's own
    record of the app (``(agent, slug)``, the copy's mark), its newer version
    the record's when the signature differs from the lineage's."""

    SEND_REFUSED = SEND_REFUSED

    @staticmethod
    def record(row: dict) -> dict | None:
        from services.community import template_app_seeder as seeder
        record = db_catalog_apps.get(row["agent"], row["slug"])
        if record is None or row.get("template_ref") != seeder.template_ref(seeder.mark_of(record), row["slug"]):
            return None
        return record

    def state(self, row: dict, follow: dict) -> dict:
        """The card's state, the markers settled first (each settlement one
        write): ``pending`` (a take waits for approval) and ``staged`` (a
        merge was asked for). Synchronous."""
        from services.apps import app_follow, releases
        from services.community import template_app_seeder as seeder
        from storage.apps import db_apps
        record = None if follow.get("stopped") else self.record(row)
        out: dict[str, Any] = {
            "source": {"catalog": True, "agent": "", "agent_name": "the community catalog", "slug": row["slug"],
                       "release": 0, "version": "", "exists": record is not None, "held_release": 0},
            "update": None,
        }
        if record is None:
            return out
        follow = dict(follow)
        changed = False
        current = releases.current_number(row)
        pending = follow.get("pending")
        if pending:
            if current >= int(pending["release"]):
                # A release that was not the tree its take wrote is this
                # version with changes of its own: the next one is a merge.
                follow.update(sig=pending["sig"],
                              copy_release=0 if pending.get("changed") else int(pending["release"]))
                if follow.pop("base", None):
                    # The base kept was an older version than the one taken.
                    releases.remove_tree(releases.app_release_dir(row) / app_follow.BASE_DIRNAME)
                follow.pop("pending")
                changed = True
            elif int(row.get("pending_release") or 0) != int(pending["release"]):
                follow.pop("pending")
                changed = True
        staged = follow.get("staged")
        if staged and current > int(staged["above"]):
            # The merge holds the copy's own changes beside the version: the
            # next one is a merge again, from this version as its base.
            follow.update(sig=staged["sig"], copy_release=0)
            follow.pop("staged")
            _merged_base(row, follow, record)
            staged = None
            changed = True
        if changed:
            db_apps.set_follows(row["id"], json.dumps(follow, sort_keys=True))
        sig_now = seeder.item_of(record).sig
        version = str(record.get("version") or "")
        out["source"]["version"] = version if follow.get("sig") == sig_now else ""
        out["source"]["held_release"] = int((follow.get("pending") or {}).get("release") or 0)
        if follow.get("pending") or follow.get("sig") == sig_now:
            return out
        if staged and staged.get("sig") == sig_now:
            update: dict[str, Any] = {"release": 0, "version": version, "mode": app_follow.MODE_ASKED,
                                      "path": "/" + _stage_rel(row, version)}
            if staged.get("base"):
                update["base_path"] = "/" + _stage_rel(row, version, base=True)
            update["ask"] = _merge_request(row, version, update["path"], update.get("base_path", ""))
            out["update"] = update
            return out
        edited = bool(staged) or releases.highest_number(row) > int(follow.get("copy_release") or 0)
        out["update"] = {"release": 0, "version": version,
                         "mode": app_follow.MODE_MERGE if edited else app_follow.MODE_UPDATE}
        return out

    def may_take(self, row: dict, u: Any) -> bool:
        from services.apps import app_follow
        return self.record(row) is not None and app_follow.may_move(row, u)

    def refusal(self, row: dict, u: Any, move: str) -> Any:
        """Why a move would refuse now, or None. Synchronous."""
        from services.apps import app_follow
        from services.community import template_app_seeder as seeder
        follow = app_follow.parse(row) or {}
        if move == app_follow.MOVE_SEND:
            return app_follow.FollowRefused(409, SEND_REFUSED)
        record = None if follow.get("stopped") else self.record(row)
        if record is None:
            return app_follow.FollowRefused(409, CATALOG_GONE)
        if not app_follow.may_move(row, u):
            return app_follow.FollowRefused(403, app_follow.needs_role(row))
        update = self.state(row, follow)["update"]
        if not update:
            return app_follow.FollowRefused(409, NO_NEW_VERSION)
        if move == app_follow.MODE_UPDATE:
            if update["mode"] == app_follow.MODE_ASKED:
                return app_follow.FollowRefused(409, MERGE_ASKED.format(version=update["version"]))
            if update["mode"] == app_follow.MODE_MERGE or not app_follow._working_matches_latest(row):
                return app_follow.FollowRefused(409, MERGE_DUE)
        if move == app_follow.MODE_REPLACE and not app_follow._working_matches_latest(row):
            # A change written to the folder and never deployed is in no
            # release: Replace would lose it.
            return app_follow.FollowRefused(409, NEVER_RELEASED)
        item = seeder.item_of(record)
        if not seeder.copy_matches(item, seeder.seed_source_dir(row["agent"], row["slug"], record["kind"])):
            return app_follow.FollowRefused(409, STORED_CHANGED)
        return None

    async def take(self, row: dict, u: Any, *, replace: bool = False) -> dict:
        """The catalog's version onto the copy (Update), or over an edited
        copy (``replace``, always held for a person): live at once where the
        record's consent covers this copy, else waiting on its card."""
        from services.apps import app_deploy, app_follow
        from services.community import template_app_seeder as seeder
        from storage import database as task_store
        from storage.pg import run_db
        move = app_follow.MODE_REPLACE if replace else app_follow.MODE_UPDATE
        async with app_follow._locked(row["id"]):
            row = await run_db(task_store.get_app, row["id"]) or row
            why = await asyncio.to_thread(self.refusal, row, u, move)
            if why is not None:
                raise why
            record = cast("dict", await asyncio.to_thread(self.record, row))
            item = seeder.item_of(record)
            copy = await asyncio.to_thread(
                seeder.matched_copy, item, seeder.seed_source_dir(row["agent"], row["slug"], record["kind"]))
            if copy is None:
                raise app_follow.FollowRefused(409, STORED_CHANGED)
            entry = record.get("consent") or None
            try:
                by = ""
                if not replace:
                    manifest = await asyncio.to_thread(seeder.copy_manifest, copy)
                    by = (await run_db(seeder.admits, item, entry, row["agent"], row.get("username") or "",
                                       row.get("owner_sub"), manifest=manifest))[0]
                n, seeded, status, changed = await app_follow.put_folder(
                    row, copy, mark=seeder.mark_of(record), tasks=seeder._blueprint_tasks(copy),
                    origin=seeder._origin(record), hold=not by, approve_as=by,
                    **seeder.consent_reach(item, entry, row), template_ref=row.get("template_ref"),
                    triggers=seeder._blueprint_triggers(copy))
            finally:
                await asyncio.to_thread(seeder.drop_copy, copy)
            fresh = await run_db(task_store.get_app, row["id"]) or row
            follow = dict(app_follow.parse(fresh) or {})
            if status == app_deploy.RESULT_PENDING_APPROVAL:
                follow["pending"] = {"release": n, "sig": item.sig, "tree": app_follow._cut_tree(row, n),
                                     "tasks": seeded, **({"changed": True} if changed else {})}
                await asyncio.to_thread(app_follow._write, row["id"], follow)
                text = app_follow.TAKE_FOLDER_CHANGED if changed else (
                    f'Release {n} of "{row.get("title") or row["slug"]}" waits for approval here. It carries '
                    f"version {record.get('version')} from the community catalog. The app's data stays.")
            else:
                await asyncio.to_thread(_moved_lineage, row["id"], item.sig)
                text = (f'"{row.get("title") or row["slug"]}" runs version {record.get("version")} from the '
                        "community catalog now. The app's data stayed.")
            return {"release": n, "version": str(record.get("version") or ""), "text": text}

    async def stage_merge(self, row: dict, u: Any) -> dict:
        """The catalog's version unpacked beside the copy for the agent to
        merge, with the version the copy stands at when it was kept; the
        ``staged`` marker."""
        from services.apps import app_follow
        from services.community import template_app_seeder as seeder
        from storage import database as task_store
        from storage.pg import run_db
        async with app_follow._locked(row["id"]):
            row = await run_db(task_store.get_app, row["id"]) or row
            why = await asyncio.to_thread(self.refusal, row, u, app_follow.MODE_MERGE)
            if why is not None:
                raise why
            record = cast("dict", await asyncio.to_thread(self.record, row))
            version = str(record.get("version") or "")
            seed = await asyncio.to_thread(seeder.matched_copy, seeder.item_of(record),
                                           seeder.seed_source_dir(row["agent"], row["slug"], record["kind"]))
            if seed is None:
                raise app_follow.FollowRefused(409, STORED_CHANGED)
            try:
                await app_follow._drop_stagings(row)
                follow = dict(app_follow.parse(row) or {})
                agent_dir = config.get_agent_dir(row["agent"])
                rel, base_rel = _stage_rel(row, version), _stage_rel(row, version, base=True)
                base_dir = app_follow._base_dir(row)

                def _unpack() -> bool:
                    _copy_plain(seed, agent_dir / rel)
                    return bool(follow.get("base")) and app_follow._copy_release(base_dir, agent_dir / base_rel,
                                                                                 with_manifest=False)

                try:
                    with_base = await asyncio.to_thread(_unpack)
                except OSError as exc:
                    raise app_follow.FollowRefused(409, "The catalog's version could not be unpacked here. Try again.") from exc
            finally:
                await asyncio.to_thread(seeder.drop_copy, seed)
            from services.infra import file_bookkeeping
            for folder in (agent_dir / rel, agent_dir / base_rel) if with_base else (agent_dir / rel,):
                try:
                    await file_bookkeeping.push_tree_write(row["agent"], folder, agent_dir, writer="app-follow")
                except Exception:
                    logger.exception("App %s: workspace push failed (continuing)", row.get("slug"))
            from services.apps import releases
            follow["staged"] = {"sig": seeder.item_of(record).sig, "above": releases.highest_number(row),
                                **({"base": True} if with_base else {})}
            await asyncio.to_thread(app_follow._write, row["id"], follow)
            out: dict[str, Any] = {"release": 0, "version": version, "path": "/" + rel,
                                   "text": MERGE_SENT.format(version=version, app=row.get("title") or row["slug"],
                                                             path="/" + rel, rel=row["rel_path"])}
            if with_base:
                out["base_path"] = "/" + base_rel
            out["ask"] = _merge_request(row, version, out["path"], out.get("base_path", ""))
            return out


def _merge_request(row: dict, version: str, path: str, base_path: str = "") -> str:
    """What the agent is asked to merge a catalog version (the card sends it
    or hands it to the person to copy)."""
    ask = (f"Merge version {version} of {row.get('title') or row['slug']} from the community catalog. It is "
           f"unpacked at {path}. Merge it into the app at /{row['rel_path']} and deploy one release.")
    if not base_path:
        return ask
    return (f"{ask} The version this app stands at is at {base_path}. Compare the two to see what changed, "
            "and keep this app's own changes.")


def _register() -> None:
    from services.apps import app_follow
    app_follow.catalog_source = _CatalogSource()


_register()
