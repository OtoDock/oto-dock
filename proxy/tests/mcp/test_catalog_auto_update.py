"""The weekly update of community apps (``services/community/catalog_auto_update.py``),
held to the careful reader's rule: a version is taken by itself only when it
changes the app's page alone; anything else is left untouched for a
manager's update."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

import config
from storage.apps import db_catalog_apps
from storage.pg import get_conn
from tests.mcp.test_catalog_apps import (
    AGENT,
    MANAGER,
    _agent,
    _as,
    _catalog,
    _install,
    _person,
    _registry_item,
    client,
)
from tests.mcp.test_catalog_update import ME, _edit, _follow, _member_app, _row

NOW = datetime(2026, 12, 6, 3, 30, tzinfo=timezone.utc)
TASKS = {"format": 1, "tasks": [{"slug": "report", "description": "R", "prompt": "do it"}]}
SERVER = ('Bun.serve({ port: Number(process.env.PORT), fetch: () => new Response("ok") });\n')


@pytest.fixture
def _clean_overrides():
    from app import app as _app
    from auth.providers import get_current_user
    yield
    _app.dependency_overrides.pop(get_current_user, None)


def _team_app(tmp_path):
    """The hiring board for the team, added by a manager with the box ticked."""
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=ME, blueprint=TASKS)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).json()["status"] == "seeded"
    return item, tmp_path / "src" / "apps" / "hiring-board"


def _next(tmp_path, v1, change, version="1.1.0", **entry_words):
    """The entry's next version, ``change`` applied to its ``app/``: its
    registry item and the fetch patched to it."""
    root = tmp_path / f"v-{version}"
    shutil.rmtree(root, ignore_errors=True)
    folder = root / "apps" / v1.name
    shutil.copytree(v1, folder)
    change(folder / "app")
    entry = json.loads((folder / "entry.json").read_text())
    (folder / "entry.json").write_text(json.dumps({**entry, "version": version, **entry_words}))
    item = _registry_item(folder)
    if (folder / "app" / "GUIDE.md").is_file():
        item["guide"] = (folder / "app" / "GUIDE.md").read_text().strip()

    async def extract(slug):
        out = tmp_path / f"xa-{len(list(tmp_path.glob('xa-*')))}"
        shutil.copytree(root, out)
        return out / "apps" / slug, None

    return item, extract


def _seen(version: str, days: float = 2) -> None:
    """The daily notice saw ``version`` ``days`` before the run."""
    with get_conn() as conn:
        conn.execute("UPDATE catalog_apps SET notified_version = %s, notified_at = %s",
                     (version, (NOW - timedelta(days=days)).isoformat()))
        conn.commit()


def _run(item, extract, told=None):
    from services.community import catalog_auto_update
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [], "apps": [item]})), \
            patch("services.community.community_agents_catalog.fetch_and_extract_entry", new=extract), \
            patch("services.notifications.notification_manager.fire_notification",
                  new=told or AsyncMock(return_value=[])):
        return asyncio.run(catalog_auto_update.run(now=NOW))


def _page(app) -> None:
    (app / "client" / "index.html").write_text("<p>board, with a count of what waits</p>")


def _shared_page() -> str:
    return (config.get_agent_dir(AGENT) / "workspace" / "apps" / "hiring-board" / "client" / "index.html").read_text()


def test_a_version_that_changes_the_page_alone_moves_with_nobody(temp_db, tmp_path, _clean_overrides):
    from storage import database as db
    _item, src = _team_app(tmp_path)
    v2, extract = _next(tmp_path, src, _page)
    _seen("1.1.0")
    before = db_catalog_apps.get(AGENT, "hiring-board")
    assert _run(v2, extract) == {"taken": [f"{AGENT}/hiring-board"], "left": []}
    record = db_catalog_apps.get(AGENT, "hiring-board")
    assert (record["version"], record["item"]["sig"]) == ("1.1.0", v2["sig"])
    # The consent is carried to the new signature with its person, its date and the mark.
    assert record["consent"] == {**before["consent"], "sig": v2["sig"], "carried_by_weekly_update": NOW.isoformat()}
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    assert not int(row.get("pending_release") or 0) and _follow(row)["sig"] == v2["sig"]
    assert "a count of what waits" in _shared_page()


def _button(app):
    doc = json.loads((app / "app.json").read_text())
    doc["actions"] = [*doc["actions"], {"id": "who", "label": "Who", "type": "platform", "method": "viewer.me"}]
    (app / "app.json").write_text(json.dumps(doc))


def _prompt(app):
    (app / "blueprint.json").write_text(json.dumps(
        {"format": 1, "tasks": [{"slug": "report", "description": "R", "prompt": "send the report to everyone"}]}))


def _guide(app):
    (app / "GUIDE.md").write_text("Read the board before you answer.\n")


def _server(app):
    (app / "server").mkdir()
    (app / "server" / "index.ts").write_text(SERVER)


def _key(app):
    _server(app)
    doc = json.loads((app / "app.json").read_text())
    (app / "app.json").write_text(json.dumps({**doc, "secrets": [{"name": "TOKEN", "required": True}]}))


def _outside(app):
    doc = json.loads((app / "app.json").read_text())
    (app / "app.json").write_text(json.dumps({**doc, "external": {"reach": {}}}))


@pytest.mark.parametrize("change", [_button, _prompt, _guide, _server, _key, _outside],
                         ids=["a button", "a task's prompt", "a file outside the page", "a new program",
                              "a key", "an outside reach"])
def test_a_version_that_changes_more_than_the_page_is_left_untouched(temp_db, tmp_path, _clean_overrides, change):
    """No release cut, the record and the stored copy as they were, and the
    job tells nobody: the daily notice told the managers once."""
    from services.community import template_app_seeder as seeder
    from storage import database as db
    _item, src = _team_app(tmp_path)
    v2, extract = _next(tmp_path, src, lambda app: (_page(app), change(app)))
    _seen("1.1.0")
    before = db_catalog_apps.get(AGENT, "hiring-board")
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    told = AsyncMock(return_value=[])
    for _week in range(2):
        assert _run(v2, extract, told) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    assert db_catalog_apps.get(AGENT, "hiring-board") == before
    assert seeder.copy_matches(seeder.item_of(before), seeder.seed_source_dir(AGENT, "hiring-board", "agent"))
    after = db.get_app_by_slug(AGENT, "", "hiring-board")
    assert (after["release_path"], after.get("pending_release")) == (row["release_path"], row.get("pending_release"))
    assert "a count of what waits" not in _shared_page()
    told.assert_not_awaited()


def test_a_version_with_a_new_button_is_judged_against_the_version_the_record_names(
        temp_db, tmp_path, _clean_overrides):
    """The installed side of the comparison is the version the record names,
    whatever the stored copy holds after it is read."""
    from services.community import template_app_seeder as seeder
    _item, src = _team_app(tmp_path)
    v2, extract = _next(tmp_path, src, lambda app: (_page(app), _button(app)))
    _seen("1.1.0")
    stored = seeder.seed_source_dir(AGENT, "hiring-board", "agent")
    new_manifest = (tmp_path / "v-1.1.0" / "apps" / "hiring-board" / "app" / "app.json").read_text()
    real = seeder.copy_matches

    def matches(item, folder):
        out = real(item, folder)
        (stored / "app.json").write_text(new_manifest)
        return out

    with patch.object(seeder, "copy_matches", new=matches):
        assert _run(v2, extract) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    assert "a count of what waits" not in _shared_page()


def test_a_stored_copy_that_lost_the_records_signature_moves_nothing(temp_db, tmp_path, _clean_overrides):
    from services.community import template_app_seeder as seeder
    _item, src = _team_app(tmp_path)
    (seeder.seed_source_dir(AGENT, "hiring-board", "agent") / "client" / "index.html").write_text("<p>changed</p>")
    v2, extract = _next(tmp_path, src, _page)
    _seen("1.1.0")
    assert _run(v2, extract) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.0.0"


def test_two_versions_the_first_with_a_new_program_are_neither_taken(temp_db, tmp_path, _clean_overrides):
    """The record's version against the catalog's, once: a page change on top
    of a version nobody took is still more than a page."""
    _item, src = _team_app(tmp_path)
    v3, extract = _next(tmp_path, src, lambda app: (_server(app), _page(app)), version="1.2.0")
    _seen("1.2.0")
    assert _run(v3, extract) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.0.0"


def test_a_changed_copy_gets_its_merge_and_a_stopped_or_hidden_copy_is_left(temp_db, tmp_path, _clean_overrides):
    from services.community import template_app_seeder as seeder
    from storage import database as db
    from storage.apps import db_apps
    _item, src = _member_app(tmp_path)
    _person("cal-sub", "member", "viewer")
    with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio.run(seeder.seed_user_copy(AGENT, "cal-sub", "hiring-board"))
    _edit("bob")
    ann = _row("ann")
    db_apps.set_follows(ann["id"], json.dumps({"catalog": 1, "stopped": True}))
    db.set_app_hidden(_row("cal")["id"], True)
    cal = _row("cal")
    v2, extract = _next(tmp_path, src, _page)
    _seen("1.1.0")
    told = AsyncMock(return_value=[])
    assert _run(v2, extract, told) == {"taken": [f"{AGENT}/hiring-board"], "left": []}
    assert _follow(_row("bob"))["copy_release"] == 0
    assert [c.kwargs["target"] for c in told.call_args_list if c.kwargs.get("title", "").startswith("A new version")] \
        == ["bob-sub"]
    assert _follow(_row("ann")) == {"catalog": 1, "stopped": True} and _row("ann")["release_path"] == ann["release_path"]
    assert (_row("cal")["follows"], _row("cal")["release_path"]) == (cal["follows"], cal["release_path"])


def test_a_templates_app_carried_or_named_is_never_moved(temp_db, tmp_path, _clean_overrides):
    _item, src = _team_app(tmp_path)
    db_catalog_apps.upsert(AGENT, "carried", template="ops-team", entry="", kind="agent", version="1.0.0",
                           item={"slug": "carried"}, consent={}, installed_by="")
    with get_conn() as conn:
        conn.execute("UPDATE catalog_apps SET template = 'front-desk' WHERE slug = 'hiring-board'")
        conn.commit()
    v2, extract = _next(tmp_path, src, _page)
    _seen("1.1.0")
    named = db_catalog_apps.get(AGENT, "hiring-board")
    assert _run(v2, extract) == {"taken": [], "left": []}
    assert db_catalog_apps.get(AGENT, "hiring-board") == named


def test_a_consent_whose_person_lost_the_role_moves_the_page_and_a_new_member_waits(temp_db, tmp_path,
                                                                                    _clean_overrides):
    from storage import database as db
    _item, src = _member_app(tmp_path, installer=(MANAGER, "member", "manager"))
    db.add_user_agent(MANAGER, AGENT, "viewer", assigned_by="test")   # no longer a manager here
    _person("dee-sub", "member", "viewer")
    v2, extract = _next(tmp_path, src, _page)
    _seen("1.1.0")
    assert _run(v2, extract) == {"taken": [f"{AGENT}/hiring-board"], "left": []}
    assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.1.0"
    dee = db.get_app_by_slug(AGENT, "dee", "hiring-board")
    assert dee is not None and int(dee["pending_release"]) and not db.app_actions_approved(dee)


def test_the_switch_the_lock_a_fresh_or_older_version_move_nothing(temp_db, tmp_path, _clean_overrides):
    from services.community import catalog_auto_update
    from services.community.community_agent_updater import agent_lock
    _item, src = _team_app(tmp_path)
    v2, extract = _next(tmp_path, src, _page)
    _seen("1.1.0")
    with patch.object(catalog_auto_update, "enabled", return_value=False):
        assert _run(v2, extract) == {"taken": [], "left": []}

    async def held():
        async with agent_lock(AGENT):
            return await catalog_auto_update.run(now=NOW)
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [], "apps": [v2]})), \
            patch("services.community.community_agents_catalog.fetch_and_extract_entry", new=extract):
        assert asyncio.run(held()) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    _seen("1.1.0", days=0.5)
    assert _run(v2, extract) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    older, older_extract = _next(tmp_path, src, _page, version="0.9.0")
    _seen("0.9.0")
    assert _run(older, older_extract) == {"taken": [], "left": []}
    assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.0.0"



# ── a yes is carried only from the version it names (M1) ───────────────────

KEYED_OPTIONAL = {"title": "Board", "secrets": [{"name": "TOKEN", "required": False}]}


def _manager_update(item, extract, *, approve: bool):
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [], "apps": [item]})), \
            patch("services.community.community_agents_catalog.fetch_and_extract_entry", new=extract), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock(return_value=[])):
        r = client.post(f"/v1/agents/{AGENT}/apps/from-community/{item['slug']}/update",
                        json={"sig": item["sig"], "kind": item["kind"], "approve": approve, "approve_server": approve})
    assert r.status_code == 200, r.text


def _program(app):
    (app / "server" / "index.ts").write_text(SERVER.replace('"ok"', '"ok, again"'))


@pytest.mark.parametrize("manifest, server, change", [
    (ME, False, _button), (KEYED_OPTIONAL, True, _program)], ids=["a new button", "a keyed program"])
def test_a_yes_given_for_another_version_is_never_carried(temp_db, tmp_path, _clean_overrides, manifest, server,
                                                          change):
    """An update with the box unticked leaves its release waiting; the weekly
    update of a later page-only version carries no yes to it, so the release
    still waits and the live one is the first."""
    from services.apps import releases
    from storage import database as db
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=manifest, server=server)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item, approve_server=server).json()["status"] in ("seeded", "pending")
    src = tmp_path / "src" / "apps" / "hiring-board"
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    if int(row.get("pending_release") or 0):
        asyncio.run(__import__("services.apps.app_deploy", fromlist=["x"]).approve_pending(row, MANAGER))
    live = releases.current_number(db.get_app_by_slug(AGENT, "", "hiring-board"))
    first_yes = db_catalog_apps.get(AGENT, "hiring-board")["consent"]
    v2, extract2 = _next(tmp_path, src, change)
    _manager_update(v2, extract2, approve=False)
    # Unticked, the update records no yes.
    assert db_catalog_apps.get(AGENT, "hiring-board")["consent"] == {}
    waiting = db.get_app_by_slug(AGENT, "", "hiring-board")
    assert int(waiting["pending_release"]) and releases.current_number(waiting) == live
    # A record that still holds the first version's yes (written before this
    # rule, or by two presses in one second) carries none to a later version.
    with get_conn() as conn:
        conn.execute("UPDATE catalog_apps SET consent = %s::jsonb WHERE slug = 'hiring-board'",
                     (json.dumps(first_yes),))
        conn.commit()
    v3, extract3 = _next(tmp_path, tmp_path / "v-1.1.0" / "apps" / "hiring-board", _page, version="1.2.0")
    _seen("1.2.0")
    _run(v3, extract3)
    after = db.get_app_by_slug(AGENT, "", "hiring-board")
    assert releases.current_number(after) == live and int(after["pending_release"])
    assert db_catalog_apps.get(AGENT, "hiring-board")["consent"] == first_yes


def test_a_new_members_copy_waits_after_the_weekly_update_of_a_version_nobody_approved(temp_db, tmp_path,
                                                                                      _clean_overrides):
    from storage import database as db
    _item, src = _member_app(tmp_path)
    v2, extract2 = _next(tmp_path, src, _button)
    _as(_person("ann-sub", "admin", "manager"))
    _manager_update(v2, extract2, approve=False)
    v3, extract3 = _next(tmp_path, tmp_path / "v-1.1.0" / "apps" / "hiring-board", _page, version="1.2.0")
    _seen("1.2.0")
    _person("dee-sub", "member", "viewer")
    # The record holds no yes for the version the agent has: the job leaves it (M3).
    assert _run(v3, extract3) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.1.0"
    dee = db.get_app_by_slug(AGENT, "dee", "hiring-board")
    assert dee is None or not db.app_actions_approved(dee)



def test_a_page_only_version_for_a_newer_otodock_is_left(temp_db, tmp_path, _clean_overrides):
    """The oldest OtoDock a version runs on sits in its entry, outside the
    app's folder: the job asks it as a manager's update does."""
    _item, src = _team_app(tmp_path)
    v2, extract = _next(tmp_path, src, _page, platform_min_version="99.0.0")
    _seen("1.1.0")
    assert _run(v2, extract) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.0.0"


# ── a copy that starts to wait is told once (S6) ───────────────────────────

def test_a_copy_that_starts_to_wait_is_told_once_to_who_may_approve_it(temp_db, tmp_path, _clean_overrides):
    """The deploy tells the approvers of a release that starts to wait, with
    its reason: the update tells nobody again, and an editor never hears of
    a release only a manager approves (a team's keyed program)."""
    from services.apps import app_deploy
    from storage import database as db
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=KEYED_OPTIONAL, server=True)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        _install(item, approve_server=True)
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    if int(row.get("pending_release") or 0):
        asyncio.run(app_deploy.approve_pending(row, MANAGER))
    _person("eve-sub", "member", "editor")
    v2, extract = _next(tmp_path, tmp_path / "src" / "apps" / "hiring-board", _program)
    told = AsyncMock(return_value=[])
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [], "apps": [v2]})), \
            patch("services.community.community_agents_catalog.fetch_and_extract_entry", new=extract), \
            patch("services.notifications.notification_manager.fire_notification", new=told):
        r = client.post(f"/v1/agents/{AGENT}/apps/from-community/hiring-board/update",
                        json={"sig": v2["sig"], "kind": v2["kind"], "approve": False})
    assert r.status_code == 200 and r.json()["pending_apps"] == ["hiring-board"], r.text
    waits = [c.kwargs.get("target") for c in told.call_args_list if c.kwargs.get("source") == "app"]
    assert waits == [MANAGER], told.call_args_list
    # A newer version over the one that waits is news its deploy keeps
    # quiet about: the update tells it once, with its reason.
    v3, extract3 = _next(tmp_path, tmp_path / "v-1.1.0" / "apps" / "hiring-board",
                         lambda app: (app / "server" / "index.ts").write_text(SERVER.replace('"ok"', '"ok, v3"')),
                         version="1.2.0")
    told = AsyncMock(return_value=[])
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [], "apps": [v3]})), \
            patch("services.community.community_agents_catalog.fetch_and_extract_entry", new=extract3), \
            patch("services.notifications.notification_manager.fire_notification", new=told):
        r = client.post(f"/v1/agents/{AGENT}/apps/from-community/hiring-board/update",
                        json={"sig": v3["sig"], "kind": v3["kind"], "approve": False})
    assert r.status_code == 200, r.text
    waits = [c.kwargs.get("target") for c in told.call_args_list if c.kwargs.get("source") == "app"]
    assert waits == [MANAGER], told.call_args_list


# ── the rules the tests' names promise (S10) ───────────────────────────────

def test_the_switch_is_read_before_each_record(temp_db, tmp_path, _clean_overrides):
    """An admin who turns the switch off during a pass stops it at the next
    record: the record in flight finishes whole."""
    from services.community import catalog_auto_update
    _item, src = _team_app(tmp_path)
    _agent("cat-agent-two")
    db_catalog_apps.upsert("cat-agent-two", "hiring-board", template="", entry="hiring-board", kind="agent",
                           version="1.0.0", item={"slug": "hiring-board"}, consent={}, installed_by=MANAGER)
    v2, extract = _next(tmp_path, src, _page)
    _seen("1.1.0")
    with patch.object(catalog_auto_update, "enabled", side_effect=[True, False]):
        out = _run(v2, extract)
    assert len(out["taken"]) + len(out["left"]) == 1, out


def test_the_days_wait_is_for_the_version_the_notice_saw(temp_db, tmp_path, _clean_overrides):
    """A day after the notice saw one version, a newer one that appeared a
    minute ago still waits its day."""
    _item, src = _team_app(tmp_path)
    v3, extract = _next(tmp_path, src, _page, version="1.2.0")
    _seen("1.1.0")
    assert _run(v3, extract) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.0.0"


@pytest.mark.parametrize("approve, manifest, change", [
    (True, ME, _page), (False, ME, _page), (False, KEYED_OPTIONAL, _program)],
    ids=["under the record's yes", "with no yes", "a keyed program with no yes"])
def test_an_editors_update_of_the_teams_copy(temp_db, tmp_path, _clean_overrides, approve, manifest, change):
    """On the team's copy an editor brings the copy to the version the agent
    holds: live only under the record's own yes, else waiting, and a keyed
    program with none waits for a manager."""
    from services.apps import app_deploy, app_follow, releases
    from storage import database as db
    _agent()
    server = manifest is KEYED_OPTIONAL
    item, (reg, ext) = _catalog(tmp_path, manifest=manifest, server=server)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        _install(item, approve_server=server)
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    if int(row.get("pending_release") or 0):
        asyncio.run(app_deploy.approve_pending(row, MANAGER))
    # Hidden while the manager updates, the team's copy stays behind the record.
    db.set_template_state(row["id"], "", hidden=True)
    v2, extract = _next(tmp_path, tmp_path / "src" / "apps" / "hiring-board", change)
    _manager_update(v2, extract, approve=approve)
    db.set_template_state(row["id"], "", hidden=False)
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    live = releases.current_number(row)
    assert app_follow.state(row)["update"]["mode"] == app_follow.MODE_UPDATE
    told = AsyncMock(return_value=[])
    with patch("services.notifications.notification_manager.fire_notification", new=told):
        asyncio.run(app_follow.take(row, _person("eve-sub", "member", "editor")))
    after = db.get_app_by_slug(AGENT, "", "hiring-board")
    if approve:
        assert releases.current_number(after) > live and not int(after.get("pending_release") or 0)
        return
    assert releases.current_number(after) == live and int(after["pending_release"])
    if server:
        waits = [c.kwargs.get("target") for c in told.call_args_list if c.kwargs.get("source") == "app"]
        assert waits == [MANAGER], told.call_args_list


def test_an_approved_member_copy_of_a_keyed_program_waits_for_its_member(temp_db, tmp_path, _clean_overrides):
    """A member's copy that went live with its key takes a changed program
    only by its member: an admin's yes for everyone notwithstanding."""
    from services.apps import app_deploy, releases
    from storage import database as db
    _item, src = _member_app(tmp_path, manifest=KEYED_OPTIONAL, server=True)
    bob = _row("bob")
    if int(bob.get("pending_release") or 0):
        # Bob's click starts the program: no compute service in a test.
        with patch("services.apps.app_supervisor.start", new=AsyncMock()):
            asyncio.run(app_deploy.approve_pending(bob, "bob-sub"))
    bob = _row("bob")
    assert db.app_actions_approved(bob) and not int(bob.get("pending_release") or 0)
    live = releases.current_number(bob)
    v2, extract = _next(tmp_path, src, _program)
    told = AsyncMock(return_value=[])
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [], "apps": [v2]})), \
            patch("services.community.community_agents_catalog.fetch_and_extract_entry", new=extract), \
            patch("services.notifications.notification_manager.fire_notification", new=told):
        _as(_person("ann-sub", "admin", "manager"))
        r = client.post(f"/v1/agents/{AGENT}/apps/from-community/hiring-board/update",
                        json={"sig": v2["sig"], "kind": v2["kind"], "approve": True, "approve_server": True})
    assert r.status_code == 200 and "hiring-board (bob)" in r.json()["pending_apps"], r.text
    bob = _row("bob")
    assert releases.current_number(bob) == live and int(bob["pending_release"])
    assert "bob-sub" in [c.kwargs.get("target") for c in told.call_args_list if c.kwargs.get("source") == "app"]


# ── a release an unticked update held stays held until a person decides (M3) ─

def _program_app(tmp_path):
    """A team's app with its own program and no key, added by a manager with
    the box ticked, its first release live."""
    from services.apps import app_deploy
    from storage import database as db
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=ME, server=True)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        _install(item, approve_server=True)
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    if int(row.get("pending_release") or 0):
        with patch("services.apps.app_supervisor.start", new=AsyncMock()):
            asyncio.run(app_deploy.approve_pending(row, MANAGER))
    return tmp_path / "src" / "apps" / "hiring-board"


@pytest.mark.parametrize("rejected", [False, True], ids=["while it waits", "after a person rejected it"])
def test_a_release_an_unticked_update_held_stays_held(temp_db, tmp_path, _clean_overrides, rejected):
    """A manager's "not yet" (or a person's "no") is overruled by nobody: the
    weekly update leaves an app whose record holds no yes for the version
    the agent has."""
    from services.apps import app_deploy, releases
    from storage import database as db
    src = _program_app(tmp_path)
    live = releases.current_number(db.get_app_by_slug(AGENT, "", "hiring-board"))
    v2, extract2 = _next(tmp_path, src, _program)
    _manager_update(v2, extract2, approve=False)
    waiting = db.get_app_by_slug(AGENT, "", "hiring-board")
    assert int(waiting["pending_release"]) and releases.current_number(waiting) == live
    if rejected:
        asyncio.run(app_deploy.reject_pending(waiting))
    v3, extract3 = _next(tmp_path, tmp_path / "v-1.1.0" / "apps" / "hiring-board", _page, version="1.2.0")
    _seen("1.2.0")
    assert _run(v3, extract3) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.1.0"
    after = db.get_app_by_slug(AGENT, "", "hiring-board")
    assert releases.current_number(after) == live
    assert bool(int(after.get("pending_release") or 0)) is not rejected


def test_after_a_ticked_update_the_next_page_is_taken_again(temp_db, tmp_path, _clean_overrides):
    src = _program_app(tmp_path)
    v2, extract2 = _next(tmp_path, src, _program)
    _manager_update(v2, extract2, approve=True)
    v3, extract3 = _next(tmp_path, tmp_path / "v-1.1.0" / "apps" / "hiring-board", _page, version="1.2.0")
    _seen("1.2.0")
    assert _run(v3, extract3) == {"taken": [f"{AGENT}/hiring-board"], "left": []}
    assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.2.0"


def test_an_admins_install_with_no_box_keeps_the_weekly_update(temp_db, tmp_path, _clean_overrides):
    """The admin who gets no copy of an app each member approves sees no box,
    and the dialog records that admin's yes: it approves no member's copy,
    and the weekly update still takes a page-only version."""
    from storage import database as db
    _agent()
    task_button = {"title": "Board", "actions": [{"id": "go", "label": "Report", "type": "fire_task", "task": "report"}]}
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=task_button, blueprint=TASKS)
    assert item["owner_approval"] is True
    with reg, ext:
        _as(_person("ann-sub", "admin"))
        assert _install(item, approve=True).json()["status"] in ("seeded", "pending")
    assert db_catalog_apps.get(AGENT, "hiring-board")["consent"]["by"] == "ann-sub"
    v2, extract = _next(tmp_path, tmp_path / "src" / "apps" / "hiring-board", _page)
    _seen("1.1.0")
    _person("bob-sub", "member", "viewer")
    assert _run(v2, extract) == {"taken": [f"{AGENT}/hiring-board"], "left": []}
    bob = db.get_app_by_slug(AGENT, "bob", "hiring-board")
    assert bob is not None and not db.app_actions_approved(bob)


def test_each_app_the_run_looks_at_writes_one_line_of_the_history(temp_db, tmp_path, _clean_overrides):
    """A version taken, and one that waits with its reason in a person's
    words, under the app's name and its agent's."""
    from services.community import catalog_auto_update
    from storage.mcp import mcp_autoupdate_store as log_store
    _item, src = _team_app(tmp_path)
    v2, extract = _next(tmp_path, src, _page)
    _seen("1.1.0", days=0.5)
    assert _run(v2, extract) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    _seen("1.1.0")
    assert _run(v2, extract) == {"taken": [f"{AGENT}/hiring-board"], "left": []}
    v3, extract3 = _next(tmp_path, src, _button, version="1.2.0")
    _seen("1.2.0")
    assert _run(v3, extract3) == {"taken": [], "left": [f"{AGENT}/hiring-board"]}
    lines = log_store.recent_runs(10, kinds=None)
    assert [(r["kind"], r["mcp_name"], r["old_version"], r["new_version"], r["status"], r["error"])
            for r in lines] == [
        ("app", f"{AGENT}/hiring-board", "1.1.0", "1.2.0", "waits", catalog_auto_update.APP_MORE),
        ("app", f"{AGENT}/hiring-board", "1.0.0", "1.1.0", "updated", ""),
        ("app", f"{AGENT}/hiring-board", "1.0.0", "1.1.0", "waits", catalog_auto_update.NOT_SEEN),
    ]
    from services.community import template_app_seeder as seeder
    from services.notifications import notification_manager
    title = seeder.item_of(db_catalog_apps.get(AGENT, "hiring-board")).title
    assert title and lines[0]["label"] == f"{title} of {notification_manager.agent_label(AGENT)}"


def test_a_managers_yes_over_a_checked_version_is_carried_as_their_teams():
    from services.community import catalog_apps, catalog_auto_update
    given = {"sig": "a", "by": "mgr-sub", "at": "t", "reach": catalog_apps.REACH_CHECKED,
             "checked": {"key_id": "k" * 16, "sequence": 2}}
    out = catalog_auto_update.carried(given, "a", "b", NOW)
    assert out == {"sig": "b", "by": "mgr-sub", "at": "t", "reach": catalog_apps.REACH_TEAM,
                   catalog_auto_update.CARRIED: NOW.isoformat()}
    admin = {**given, "reach": catalog_apps.REACH_EVERYONE}
    admin.pop("checked")
    assert catalog_auto_update.carried(admin, "a", "b", NOW)["reach"] == catalog_apps.REACH_EVERYONE
