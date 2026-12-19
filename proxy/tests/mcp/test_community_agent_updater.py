"""Template updates of installed community agents.

Load-bearing: an untouched install takes every piece of the new version
and gains what it adds; a piece someone edited is kept with the new
version stored beside it, and "take" swaps it in; a member's onboarding
copy follows the old canonical only while it still equals it; an install
without a baseline keeps everything and adds; the version moves last and
a second apply changes nothing; the apply refuses a moved version and a
running update; a local template never updates.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from tests.mcp.test_community_agent_installer import (
    ADMIN_SUB,
    _make_user,
    _write_template,
)

MEMBER_SUB = "user-viewer"
AGENT = "up-agent"
HOME = {"title": "Home", "egress": ["api.open-meteo.com"],
        "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}]}
LINT = {"name": "lint", "mandatory": True, "applies": ["chats"], "judge": {"rubric": "Is it tidy?"}}
DAILY = {"slug": "daily", "description": "Daily", "scope": "user", "prompt": "p1",
         "schedule": {"type": "cron", "cron": "0 8 * * *"}, "default_state": "paused"}
MONTHLY = {"slug": "monthly", "title": "Tidy up", "body": "b1", "scope": "user",
           "schedule": {"type": "cron", "cron": "0 9 1 * *"}, "default_state": "active"}


@pytest.fixture(autouse=True)
def _clean():
    from services.apps import app_supervisor
    from services.community import community_agent_updater as upd, template_app_seeder
    last_sweep = upd._last_notify_sweep
    yield
    upd._last_notify_sweep = last_sweep
    template_app_seeder._locks.clear()
    template_app_seeder._healed.clear()
    template_app_seeder._failure_told.clear()
    app_supervisor._instances.clear()
    upd._agent_locks.clear()
    upd._jobs.clear()
    from services.apps import releases
    releases._deploy_locks.clear()


def _patches():
    return (patch("services.community.community_agents_catalog.fetch_registry",
                  new=AsyncMock(return_value={"mcps": [], "agents": []})),
            patch("services.community.community_catalog.fetch_registry",
                  new=AsyncMock(return_value={"mcps": []})),
            patch("services.mcp.mcp_registry.get_all_manifests", return_value={}),
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()))


def _template(root: Path, version: str, *, persona="# P v1", notes="notes v1", extra=None,
              setup="setup v1", user_setup="user setup v1", daily_prompt="p1", weekly=False,
              monthly_body="b1", home_html="<p>v1</p>", lint_rubric="Is it tidy?", style=False,
              home_doc=None, daily_extra=None, home_server=None, more_tasks=(), triggers=(),
              more_notifications=(), lint_extra=None, more_checks=None, more_user_apps=None):
    tasks = [dict(DAILY, prompt=daily_prompt, **(daily_extra or {}))]
    if weekly:
        tasks.append({"slug": "weekly", "description": "Weekly", "scope": "agent", "prompt": "w",
                      "schedule": {"type": "cron", "cron": "0 8 * * 1"}, "default_state": "paused"})
    tasks += list(more_tasks)
    checks = {"lint": {**LINT, "judge": {"rubric": lint_rubric}, **(lint_extra or {})}, **(more_checks or {})}
    if style:
        checks["style"] = {"name": "style", "applies": ["tasks"], "judge": {"rubric": "House style?"}}
    context = {"notes.md": notes}
    if extra is not None:
        context["extra.md"] = extra
    d = _write_template(
        root, slug="uptpl", tasks=tasks, notifications=[dict(MONTHLY, body=monthly_body), *more_notifications],
        triggers=list(triggers),
        setup_md=setup, user_setup_md=user_setup, context_files=context,
        user_apps={"home": dict(home_doc or HOME, _files={"client/index.html": home_html,
                                                          **({"server/index.ts": home_server} if home_server else {})}),
                   **(more_user_apps or {})},
        checks=checks,
        agent_json_extra={"collaborative": False, "default_scope": "user", "version": version},
    )
    (d / "agent.md").write_text(persona)
    return d


def _install_v1(tmp_path, servers=None, **kw) -> None:
    from services.community.community_agent_installer import (
        install_from_extracted_template,
    )
    from services.community.community_agent_template_store import load_template_from_dir
    _make_user(ADMIN_SUB, "admin@test.com", "admin")
    _make_user(MEMBER_SUB, "viewer@test.com", "member")
    template = load_template_from_dir(_template(tmp_path / "v1", "1.0.0", **kw))
    p = _patches()
    # The engine the new agent gets: a template task's pins are judged against it.
    engine = patch("services.engines.subscription_pool.default_execution_layer_for_creator",
                   return_value="claude-code-cli")
    with p[0], p[1], p[2], p[3], engine:
        out = asyncio.run(install_from_extracted_template(
            template=template, target_slug=AGENT, installer_user_sub=ADMIN_SUB, installer_role="admin",
            source_label="uptpl", app_consent={a.slug: a.sig for a in template.apps},
            check_consent={c.name: c.sig for c in template.checks}, consent_by=ADMIN_SUB,
            server_consent=servers))
    assert out["seeded_apps"]["user"] == sorted(["home", *(kw.get("more_user_apps") or {})])
    assert out["seeded_checks"]["consented"] == ["lint"]
    from services.community import community_agent_installer as inst
    from storage import database as db
    db.add_user_agent(MEMBER_SUB, AGENT, "viewer", assigned_by=ADMIN_SUB)
    inst.on_user_added_to_agent(AGENT, MEMBER_SUB, "viewer")   # the member's guide; no app worker in tests


def _v2(tmp_path, sub="v2", **kw):
    from services.community.community_agent_template_store import load_template_from_dir
    defaults = dict(persona="# P v2", notes="notes v2", extra="extra v2", setup="setup v2",
                    user_setup="user setup v2", daily_prompt="p2", weekly=True, monthly_body="b2",
                    home_html="<p>v2</p>", lint_rubric="Is it tidy now?", style=True)
    defaults.update(kw)
    return load_template_from_dir(_template(tmp_path / sub, "2.0.0", **defaults))


def _apply(template, *, consent=True, by=ADMIN_SUB, role="admin", servers=None):
    from services.community import community_agent_updater as upd
    p = _patches()
    with p[0], p[1], p[2], p[3]:
        return asyncio.run(upd._apply_now(
            AGENT, template, by, role,
            app_consent={a.slug: a.sig for a in template.apps} if consent else None,
            check_consent={c.name: c.sig for c in template.checks} if consent else None,
            server_consent=servers))


def _catalog_serves(tmp_path, template):
    """``fetch_and_extract_template`` answering a fresh copy of ``template``'s
    folder each call, its parent a folder the caller removes, as the real one."""
    import shutil
    calls = []

    async def fetch(_slug):
        root = tmp_path / f"fetched-{len(calls)}"
        calls.append(root)
        shutil.copytree(template.source_dir, root / "uptpl")
        return root / "uptpl", None
    return patch("services.community.community_agents_catalog.fetch_and_extract_template", new=fetch)


def _persona_sha(template) -> str:
    from storage.agents import db_personas
    return db_personas.sha256(template.prompt_md)


def _app_record(slug: str) -> dict:
    """The agent's record of one of its catalog apps."""
    from storage.apps import db_catalog_apps
    record = db_catalog_apps.get(AGENT, slug)
    assert record is not None, slug
    return record


def _agent_dir() -> Path:
    import config
    return config.get_agent_dir(AGENT)


def test_an_untouched_install_takes_every_piece_and_gains_the_new_ones(tmp_path, temp_db):
    from services.checks import documents
    from storage import database as db
    from storage.agents import agent_store
    _install_v1(tmp_path)
    report = _apply(_v2(tmp_path))
    replaced = report["replaced"]
    for what in ("the community's text of the persona", "context/notes.md", "the setup guide (setup.md)",
                 "the per-user guide (user-setup.md)", "the notification 'monthly'", "the check 'lint'"):
        assert what in replaced, (what, report)
    assert any(r.startswith("the task 'daily'") for r in replaced)
    assert any(r.startswith("the app 'home'") for r in replaced)
    assert set(report["added"]) >= {"context/extra.md", "the task 'weekly'", "the check 'style'"}
    assert report["kept"] == [] and report["pending_apps"] == []
    d = _agent_dir()
    # The unedited persona became two parts: the new text is the community's
    # part, and agent.md, the installed text, is emptied.
    from storage.agents import db_personas
    assert db_personas.current(AGENT)["text"] == "# P v2"
    assert (d / "config" / "agent.md").read_text() == ""
    assert (d / "config" / "context" / "notes.md").read_text() == "notes v2"
    assert (d / "config" / "context" / "extra.md").read_text() == "extra v2"
    assert (d / "config" / "context" / "setup.md").read_text() == "setup v2"
    assert (d / "config" / "user-setup.md").read_text() == "user setup v2"
    # The untouched onboarding copies (the installer's and the member's)
    # followed the canonical.
    member = db.get_username_by_sub(MEMBER_SUB)
    assert (d / "users" / member / "context" / "user-setup.md").read_text() == "user setup v2"
    assert report["members"] == {"user_setup_replaced": 2, "user_setup_kept": 0}
    # The seeded rows took the new fields; the new task exists for the agent.
    from storage.automation import db_tasks
    assert db_tasks.find_template_task(AGENT, "daily", ADMIN_SUB)["prompt"] == "p2"
    assert db_tasks.find_template_task(AGENT, "weekly") is not None
    assert documents.load_check(AGENT, "", "lint").doc["judge"]["rubric"] == "Is it tidy now?"
    assert documents.load_check(AGENT, "", "style") is not None
    # The admin's app got a new release, approved by the new consent; the
    # member, who had no copy, got one.
    admin = db.get_username_by_sub(ADMIN_SUB)
    row = db.get_app_by_slug(AGENT, admin, "home")
    assert row["release_path"].endswith("/2") and db.app_actions_approved(row)
    assert (d / "users" / admin / "workspace" / "apps" / "home" / "client" / "index.html").read_text() == "<p>v2</p>"
    assert db.get_app_by_slug(AGENT, member, "home") is not None
    assert f"the app 'home' for {member}" in report["added"]
    # The version moved last, with the new record.
    agent = agent_store.get_agent(AGENT)
    assert agent["community_template_version"] == "2.0.0"
    data = agent_store.get_community_template_data(AGENT)
    assert data["version"] == "2.0.0" and _app_record("home")["consent"]["by"] == ADMIN_SUB
    # And a second apply of the same version changes nothing.
    again = _apply(_v2(tmp_path, sub="v2-again"))
    assert again["replaced"] == [] and again["added"] == [] and again["unchanged"] > 5


def test_edited_pieces_are_kept_with_the_new_version_beside_and_taken_on_request(tmp_path, temp_db):
    from services.checks import documents
    from services.community import community_agent_updater as upd
    from storage import database as db
    _install_v1(tmp_path)
    d = _agent_dir()
    (d / "config" / "agent.md").write_text("# mine")
    (d / "config" / "context" / "notes.md").write_text("my notes")
    admin = db.get_username_by_sub(ADMIN_SUB)
    (d / "users" / admin / "workspace" / "apps" / "home" / "client" / "index.html").write_text("<p>mine</p>")
    documents.write_check(AGENT, "", dict(LINT, judge={"rubric": "My own rubric"}), None, updated_by="admin")
    member = db.get_username_by_sub(MEMBER_SUB)
    (d / "users" / member / "context" / "user-setup.md").write_text("my onboarding")
    report = _apply(_v2(tmp_path))
    kept = {k["what"]: k for k in report["kept"]}
    for what in ("context/notes.md", "the check 'lint'"):
        assert what in kept and kept[what]["reason"] == "edited locally", (what, report)
    # The persona is no kept piece: its first update gives it two parts.
    assert not [w for w in kept if "persona" in w]
    # An edited app is never overwritten: its card offers the merge, and its
    # new version is the stored copy, not a tree beside it.
    assert kept[f"the app 'home' of {admin}"] == {"what": f"the app 'home' of {admin}", "path": "", "new_path": "",
                                                    "reason": "edited, its card offers a merge"}
    assert not (d / "config" / "community" / "2.0.0" / "agent.md").exists()
    assert (d / "config" / "community" / "2.0.0" / "context" / "notes.md").read_text() == "notes v2"
    assert not (d / "config" / "community" / "2.0.0" / "user-apps").exists()
    assert (d / "config" / "community" / "2.0.0" / "checks" / "lint" / "check.json").is_file()
    # The live pieces stayed the manager's.
    assert (d / "config" / "agent.md").read_text() == "# mine"
    assert documents.load_check(AGENT, "", "lint").doc["judge"]["rubric"] == "My own rubric"
    assert (d / "users" / member / "context" / "user-setup.md").read_text() == "my onboarding"
    # The installer's own untouched copy followed; the member's edited one stayed.
    assert report["members"] == {"user_setup_replaced": 1, "user_setup_kept": 1}
    # What was not edited still moved.
    assert "the setup guide (setup.md)" in report["replaced"]
    # An app takes its version on its card.
    from storage.agents import db_personas
    assert db_personas.current(AGENT)["text"] == "# P v2"
    p = _patches()
    with p[0], p[1], p[2], p[3]:
        with pytest.raises(HTTPException) as e:
            asyncio.run(upd.take(AGENT, "config/community/2.0.0/user-apps/home", ADMIN_SUB, "admin"))
        assert e.value.status_code == 409 and e.value.detail == upd.TAKE_ON_THE_CARD
    assert (d / "users" / admin / "workspace" / "apps" / "home" / "client" / "index.html").read_text() == "<p>mine</p>"
    with pytest.raises(HTTPException) as e:
        asyncio.run(upd.take(AGENT, "config/context/notes.md", ADMIN_SUB, "admin"))
    assert e.value.status_code == 400


SERVER = 'Bun.serve({ port: Number(process.env.PORT), hostname: "0.0.0.0", fetch: () => new Response("ok") });\n'


def test_the_update_dialog_says_which_app_the_new_version_gives_a_server(tmp_path, temp_db):
    """The plan's consent lines carry each app's server and say it adds one
    only where the installed version has none."""
    from services.community import community_agent_updater as upd, template_app_seeder
    from storage.agents import agent_store
    _install_v1(tmp_path)
    old = upd._load_old(AGENT, agent_store.get_community_template_data(AGENT))
    (home,) = template_app_seeder.consent_lines(AGENT, _v2(tmp_path, home_server=SERVER), old)["apps"]
    assert home["adds_server"] is True and home["row"]["has_server"] is True, home
    (home,) = template_app_seeder.consent_lines(AGENT, _v2(tmp_path, sub="v2-plain"), old)["apps"]
    assert home["adds_server"] is False and home["row"]["has_server"] is False, home


def test_an_update_dialog_says_nothing_new_of_a_server_the_installed_version_has(tmp_path, temp_db):
    from services.community import community_agent_updater as upd, template_app_seeder
    from storage.agents import agent_store
    _install_v1(tmp_path, home_server=SERVER)
    old = upd._load_old(AGENT, agent_store.get_community_template_data(AGENT))
    v2 = _v2(tmp_path, home_server=SERVER.replace("ok", "ok v2"))
    (home,) = template_app_seeder.consent_lines(AGENT, v2, old)["apps"]
    assert home["adds_server"] is False and home["row"]["has_server"] is True, home


def _two_live_copies(tmp_path) -> tuple[str, str]:
    """v1 with no server, the installer's copy and a member's, both live."""
    from services.community import template_app_seeder
    from storage import database as db
    _install_v1(tmp_path)
    assert asyncio.run(template_app_seeder.seed_user_copy(AGENT, MEMBER_SUB, "home"))[0] == "seeded"
    return db.get_username_by_sub(ADMIN_SUB), db.get_username_by_sub(MEMBER_SUB)


def _copy(username: str) -> dict:
    from storage import database as db
    return db.get_app_by_slug(AGENT, username, "home")


def test_one_consent_in_the_update_dialog_gives_every_copy_its_server(tmp_path, temp_db):
    """The admin's yes in the update dialog, which showed the server, counts
    for every copy it reaches: both copies take release 2 live with its
    server, with no card and nothing started."""
    from services.apps import app_supervisor, releases
    admin, member = _two_live_copies(tmp_path)
    with patch.object(app_supervisor, "start", side_effect=AssertionError("an update never starts a server")):
        report = _apply(_v2(tmp_path, home_server=SERVER), servers=["home"])
    assert not [p for p in report["pending_apps"] if p.startswith("home")], report
    for user in (admin, member):
        row = _copy(user)
        assert row["release_path"].endswith("/2") and not row["pending_release"], row
        assert releases.live_runs_server(row), user


def test_an_update_whose_dialog_did_not_show_the_server_waits_on_each_copy(tmp_path, temp_db):
    """A consent posted without the server (an older tab, an API caller)
    approves the manifest and leaves each copy's server on its card."""
    from services.apps import app_deploy
    admin, member = _two_live_copies(tmp_path)
    report = _apply(_v2(tmp_path, home_server=SERVER))
    assert {f"home ({admin})", f"home ({member})"} <= set(report["pending_apps"]), report
    for user in (admin, member):
        row = _copy(user)
        assert row["release_path"].endswith("/1") and row["pending_release"] == 2, row
        assert app_deploy.status(row)["adds_server"] is True


def test_a_managers_consent_reaches_their_own_copy_and_no_one_elses(tmp_path, temp_db):
    """Who may run the update is a manager; their consent covers what they
    may approve (their own copy), so each other member's copy waits."""
    from services.apps import releases
    from storage import database as db
    admin, member = _two_live_copies(tmp_path)
    _make_user("mgr-sub", "mgr@test.com", "member")
    db.add_user_agent("mgr-sub", AGENT, "manager", assigned_by=ADMIN_SUB)
    report = _apply(_v2(tmp_path, home_server=SERVER), by="mgr-sub", role="member", servers=["home"])
    for user in (admin, member):
        assert f"home ({user})" in report["pending_apps"], (user, report)
    own = db.get_app_by_slug(AGENT, db.get_username_by_sub("mgr-sub"), "home")
    assert own and own["release_path"].endswith("/1") and releases.live_runs_server(own)


def test_the_install_records_the_server_its_dialog_showed(tmp_path, temp_db):
    _install_v1(tmp_path, servers=["home"], home_server=SERVER)
    assert _app_record("home")["consent"]["server"] is True


def test_an_install_without_a_baseline_keeps_everything_and_adds(tmp_path, temp_db):
    from storage.agents import agent_store
    _install_v1(tmp_path)
    data = agent_store.get_community_template_data(AGENT)
    data.pop("baseline", None)          # an install made before 1.7
    agent_store.set_community_template_data(AGENT, data)
    report = _apply(_v2(tmp_path))
    kept = {k["what"]: k["reason"] for k in report["kept"]}
    assert "the persona" not in kept
    assert kept["context/notes.md"] == "no record of the installed version"
    assert "context/extra.md" in report["added"] and "the check 'style'" in report["added"]
    assert agent_store.get_agent(AGENT)["community_template_version"] == "2.0.0"
    assert agent_store.get_community_template_data(AGENT)["baseline"]   # the next update compares properly


def test_a_completed_setup_is_not_resurrected(tmp_path, temp_db):
    _install_v1(tmp_path)
    (_agent_dir() / "config" / "context" / "setup.md").unlink()
    report = _apply(_v2(tmp_path))
    assert not (_agent_dir() / "config" / "context" / "setup.md").exists()
    assert "the setup guide (setup.md)" not in report["replaced"] + report["added"]
    assert any("completed" in n for n in report.get("notes", []))


def test_unconsented_apps_wait_only_when_their_manifest_changed_and_checks_stay_offered(tmp_path, temp_db):
    """Without consent, a re-release whose manifest is the one already
    approved goes live under that approval (the tree is content, as on
    any deploy); one whose manifest changed parks on the card with the
    old release still live."""
    from services.checks import documents
    from storage import database as db
    _install_v1(tmp_path)
    admin = db.get_username_by_sub(ADMIN_SUB)
    report = _apply(_v2(tmp_path), consent=False)
    row = db.get_app_by_slug(AGENT, admin, "home")
    # The admin's approved copy took release 2 live; the member's first
    # copy, seeded now without consent, waits on their card.
    assert f"home ({admin})" not in report["pending_apps"], report
    assert db.app_actions_approved(row) and row["release_path"].endswith("/2")
    member = db.get_username_by_sub(MEMBER_SUB)
    assert f"home ({member})" in report["pending_apps"]
    assert set(report["offered_checks"]) == {"lint", "style"}
    assert documents.load_check(AGENT, "", "style").doc["mandatory"] is False
    # A new manifest (more egress) without consent: pending, the old live.
    report = _apply(_v2(tmp_path, sub="v2-egress", home_doc=dict(HOME, egress=["api.open-meteo.com", "x.example"])),
                    consent=False)
    row = db.get_app_by_slug(AGENT, admin, "home")
    assert any(p.startswith("home") for p in report["pending_apps"]), report
    assert not db.app_actions_approved(row)
    assert row["release_path"].endswith("/2") and int(row["pending_release"] or 0) == 3


def test_a_copy_its_owner_hid_is_left_alone(tmp_path, temp_db):
    from storage import database as db
    _install_v1(tmp_path)
    admin = db.get_username_by_sub(ADMIN_SUB)
    row = db.get_app_by_slug(AGENT, admin, "home")
    assert db.set_app_hidden(row["id"], True)
    report = _apply(_v2(tmp_path))
    kept = {k["what"]: k["reason"] for k in report["kept"]}
    assert kept[f"the app 'home' of {admin}"] == "hidden by its owner", report
    row = db.get_app_by_slug(AGENT, admin, "home")
    assert row["hidden"] and row["release_path"].endswith("/1")
    # Hiding never prunes a template copy, even past the scope's cap.
    from storage.apps import db_apps
    old_cap = db_apps.MAX_APPS_PER_SCOPE
    db_apps.MAX_APPS_PER_SCOPE = 0
    try:
        assert db.set_app_hidden(row["id"], True)
    finally:
        db_apps.MAX_APPS_PER_SCOPE = old_cap
    assert db.get_app_by_slug(AGENT, admin, "home") is not None


def test_blueprint_triggers_follow_the_update(tmp_path, temp_db):
    """A copy's seeded triggers across versions: one the new blueprint adds
    is created for every copy; one the member deleted stays deleted
    ("removed locally"); a fresh copy gets them all; a handler the new
    version renamed re-points the trigger, a handler it dropped pauses the
    trigger with the reason, never deletes it."""
    from storage import database as db
    from storage.automation import trigger_store

    def doc(handlers, triggers):
        return dict(HOME, handlers={"on_trigger": handlers},
                    _blueprint={"triggers": [{"slug": s, "handler": h, "description": s.title()}
                                             for s, h in triggers]})

    _install_v1(tmp_path, home_doc=doc(["ping"], [("ping", "ping")]))
    admin = db.get_username_by_sub(ADMIN_SUB)
    mine = trigger_store.find_template_trigger(AGENT, "home__ping", ADMIN_SUB)
    assert mine and mine["app_id"] == db.get_app_by_slug(AGENT, admin, "home")["id"]
    trigger_store.delete_trigger(mine["id"])
    # v2 keeps ping and adds pong: pong for the admin's copy, ping stays
    # gone there; the member's first copy gets both.
    report = _apply(_v2(tmp_path, home_doc=doc(["ping", "pong"], [("ping", "ping"), ("pong", "pong")])))
    kept = {k["what"]: k["reason"] for k in report["kept"]}
    assert kept.get("the trigger 'ping' of the app 'home'") == "removed locally", report
    assert "the trigger 'pong' of the app 'home'" in report["added"], report
    assert trigger_store.find_template_trigger(AGENT, "home__ping", ADMIN_SUB) is None
    pong = trigger_store.find_template_trigger(AGENT, "home__pong", ADMIN_SUB)
    assert pong and pong["handler"] == "pong" and pong["app_id"] == db.get_app_by_slug(AGENT, admin, "home")["id"]
    member = db.get_username_by_sub(MEMBER_SUB)
    theirs = db.get_app_by_slug(AGENT, member, "home")
    for slug in ("ping", "pong"):
        t = trigger_store.find_template_trigger(AGENT, f"home__{slug}", MEMBER_SUB)
        assert t and t["app_id"] == theirs["id"] and t["enabled"], slug
    # v3 renames pong's handler and drops ping: the admin's pong is
    # re-pointed; the member's ping is paused with the reason, still there.
    report = _apply(_v2(tmp_path, sub="v3", home_html="<p>v3</p>",
                        home_doc=doc(["pong2"], [("pong", "pong2")])))
    assert trigger_store.find_template_trigger(AGENT, "home__pong", ADMIN_SUB)["handler"] == "pong2"
    ping = trigger_store.find_template_trigger(AGENT, "home__ping", MEMBER_SUB)
    assert ping and not ping["enabled"] and ping["last_error"] == "the app's new version has no handler 'ping'"
    assert "the trigger 'ping' of the app 'home' is paused: the new version has no handler 'ping'" in report["notes"]
    assert trigger_store.find_template_trigger(AGENT, "home__pong", MEMBER_SUB)["handler"] == "pong2"


def test_an_update_enables_the_core_mcps_the_platform_gained_since(tmp_path, temp_db, monkeypatch):
    """The record remembers the platform's core MCPs when it was written;
    an update enables the ones the platform gained since (the agent's own
    migration to a new core tool), leaves one a manager disabled alone,
    and a record from before the rule treats every core MCP not enabled
    as new."""
    from services.mcp import mcp_manifest_store, mcp_registry
    from storage.agents import agent_store
    from storage.mcp import mcp_store
    core = ["memory-mcp"]
    monkeypatch.setattr(mcp_manifest_store, "core_mcp_names", lambda: list(core))
    monkeypatch.setattr(mcp_registry, "core_mcp_names", lambda: list(core))
    _install_v1(tmp_path)
    assert agent_store.get_community_template_data(AGENT)["core_mcps"] == ["memory-mcp"]
    assert "memory-mcp" in mcp_store.get_manager_enabled_mcps(AGENT)
    # The platform gains checks-mcp: the update enables it and says so.
    core.append("checks-mcp")
    report = _apply(_v2(tmp_path))
    assert "the core MCP 'checks-mcp'" in report["added"] and report["mcps"]["core"] == ["checks-mcp"]
    assert "checks-mcp" in mcp_store.get_manager_enabled_mcps(AGENT)
    assert agent_store.get_community_template_data(AGENT)["core_mcps"] == ["memory-mcp", "checks-mcp"]
    # A manager disables it: the next update leaves it disabled.
    mcp_store.remove_agent_mcp(AGENT, "checks-mcp")
    report = _apply(_v2(tmp_path, sub="v2b", home_html="<p>v2b</p>"))
    assert report["mcps"]["core"] == [] and "checks-mcp" not in mcp_store.get_manager_enabled_mcps(AGENT)
    # A record from before the rule (no list): every core MCP not enabled is new.
    data = agent_store.get_community_template_data(AGENT)
    data.pop("core_mcps")
    agent_store.set_community_template_data(AGENT, data)
    report = _apply(_v2(tmp_path, sub="v2c", home_html="<p>v2c</p>"))
    assert report["mcps"]["core"] == ["checks-mcp"] and "checks-mcp" in mcp_store.get_manager_enabled_mcps(AGENT)


def test_a_second_press_during_the_download_is_refused(tmp_path, temp_db):
    from services.community import community_agent_updater as upd
    _install_v1(tmp_path)
    template = _v2(tmp_path)
    gate = asyncio.Event()

    async def slow_fetch(_row):
        await gate.wait()
        return template, template.source_dir, {"slug": "uptpl", "version": "2.0.0"}

    async def go():
        with patch.object(upd, "_fetch_new", new=slow_fetch):
            p = _patches()
            with p[0], p[1], p[2], p[3]:
                first = asyncio.create_task(upd.apply(AGENT, ADMIN_SUB, "admin", from_version="1.0.0",
                                                      app_consent=None, check_consent=None,
                                                      persona_sha256=_persona_sha(template)))
                await asyncio.sleep(0.05)
                assert upd.status(AGENT)["status"] == "starting"
                with pytest.raises(HTTPException) as e:
                    await upd.apply(AGENT, ADMIN_SUB, "admin", from_version="1.0.0",
                                    app_consent=None, check_consent=None, persona_sha256=_persona_sha(template))
                assert e.value.status_code == 409 and "running" in e.value.detail
                gate.set()
                out = await first
                await upd._jobs[AGENT]["task"]
        assert out["to_version"] == "2.0.0" and upd.status(AGENT)["status"] == "done"

    asyncio.run(go())


def test_apply_refuses_a_moved_version_a_running_update_and_a_local_template(tmp_path, temp_db):
    from services.community import community_agent_updater as upd
    from storage.agents import agent_store
    _install_v1(tmp_path)
    template = _v2(tmp_path)

    async def fake_fetch(_row):
        return template, template.source_dir, {"slug": "uptpl", "version": "2.0.0"}

    async def go():
        with patch.object(upd, "_fetch_new", new=fake_fetch):
            with pytest.raises(HTTPException) as e:
                await upd.apply(AGENT, ADMIN_SUB, "admin", from_version="0.9.0", app_consent=None, check_consent=None,
                                persona_sha256=_persona_sha(template))
            assert e.value.status_code == 409 and "already at" in e.value.detail
            lock = upd._agent_locks.setdefault(AGENT, asyncio.Lock())
            async with lock:
                with pytest.raises(HTTPException) as e:
                    await upd.apply(AGENT, ADMIN_SUB, "admin", from_version="1.0.0", app_consent=None,
                                    check_consent=None, persona_sha256=_persona_sha(template))
                assert e.value.status_code == 409 and "running" in e.value.detail
            p = _patches()
            with p[0], p[1], p[2], p[3]:
                out = await upd.apply(AGENT, ADMIN_SUB, "admin", from_version="1.0.0",
                                      app_consent={a.slug: a.sig for a in template.apps}, check_consent=None,
                                      persona_sha256=_persona_sha(template))
                assert out["to_version"] == "2.0.0" and upd.status(AGENT)["running"]
                await upd._jobs[AGENT]["task"]
        st = upd.status(AGENT)
        assert st["status"] == "done" and st["report"]["to_version"] == "2.0.0"
        assert agent_store.get_agent(AGENT)["community_template_version"] == "2.0.0"
        # The real fetch refuses a local template and an older or equal catalog.
        with pytest.raises(HTTPException) as e:
            await upd._fetch_new({"community_template": "local:uptpl", "community_template_version": "1.0.0"})
        assert e.value.status_code == 400
        with patch("services.community.community_agents_catalog.fetch_registry",
                   new=AsyncMock(return_value={"agents": [{"slug": "uptpl", "version": "2.0.0"}]})):
            with pytest.raises(HTTPException) as e:
                await upd._fetch_new({"community_template": "uptpl", "community_template_version": "2.0.0"})
            assert e.value.status_code == 409

    asyncio.run(go())


def test_a_catalog_that_cannot_be_read_keeps_the_host_in_the_log(caplog):
    """The plan's 502 names no address; the host this server must reach
    and the network error itself go to the log."""
    import httpx

    from services.community import community_agent_updater as upd
    boom = AsyncMock(side_effect=httpx.ConnectError("[Errno 111] Connection refused"))
    with patch("services.community.community_agents_catalog.fetch_registry", new=boom), \
            caplog.at_level("WARNING", logger="otodock.community-agent-updater"), \
            caplog.at_level("WARNING", logger="otodock.community-catalog"), \
            pytest.raises(HTTPException) as e:
        asyncio.run(upd._fetch_new({"slug": "a", "community_template": "uptpl",
                                     "community_template_version": "1.0.0"}))
    assert e.value.status_code == 502
    assert e.value.detail == "Could not load the community agents."
    assert "Connection refused" in caplog.text
    assert "this server could not reach raw.githubusercontent.com" in caplog.text


def test_an_invalid_catalog_version_lists_its_problems(tmp_path, temp_db):
    """The update's fetch refuses a catalog version that does not load with
    the shape the dashboard's dialog lists (``message`` and ``problems``),
    and drops what it extracted."""
    from services.community import community_agent_updater as upd
    from services.community.community_agent_template_store import (
        TemplateValidationError,
        load_template_from_dir,
    )
    tdir = tmp_path / "fetched" / "uptpl"
    tdir.mkdir(parents=True)
    with pytest.raises(TemplateValidationError) as loaded:
        load_template_from_dir(tdir)

    async def go():
        with patch("services.community.community_agents_catalog.fetch_registry",
                   new=AsyncMock(return_value={"agents": [{"slug": "uptpl", "version": "2.0.0"}]})), \
                patch("services.community.community_agents_catalog.fetch_and_extract_template",
                      new=AsyncMock(return_value=(tdir, None))):
            with pytest.raises(HTTPException) as e:
                await upd._fetch_new({"community_template": "uptpl", "community_template_version": "1.0.0"})
        return e.value

    exc = asyncio.run(go())
    assert exc.status_code == 400
    assert exc.detail["error"] == "invalid_template"
    assert exc.detail["message"] == f"Invalid catalog template: {loaded.value}"
    assert exc.detail["problems"] == loaded.value.problems and exc.detail["problems"]
    assert not tdir.parent.exists()


def test_detect_and_the_listing_carry_the_installed_versions(tmp_path, temp_db):
    from services.community import community_agent_updater as upd
    assert upd.detect({"community_template": "x", "community_template_version": "1.0.0"},
                      {"slug": "x", "version": "1.1.0"})["update_available"] is True
    assert upd.detect({"community_template": "local:x", "community_template_version": "1.0.0"},
                      {"slug": "x", "version": "1.1.0"})["update_available"] is False
    assert upd.detect({"community_template": "x", "community_template_version": "1.1.0"},
                      {"slug": "x", "version": "1.1.0"})["update_available"] is False
    assert upd.detect({"community_template": "x", "community_template_version": "1.0.0"}, None)["update_available"] is False
    _install_v1(tmp_path)
    from fastapi.testclient import TestClient

    from app import app
    from auth.providers import UserContext, get_current_user
    app.dependency_overrides[get_current_user] = lambda: UserContext(
        sub=ADMIN_SUB, email="admin@test.com", name="Admin", role="admin", agents=[], agent_roles={})
    try:
        with patch("services.community.community_agents_catalog.fetch_registry",
                   new=AsyncMock(return_value={"agents": [{"slug": "uptpl", "version": "2.0.0", "required_mcps": []}]})):
            body = TestClient(app).get("/v1/community/agents").json()
            info = TestClient(app).get(f"/v1/agents/{AGENT}/info").json()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    (entry,) = body["agents"]
    assert entry["installed"] == [{"agent_slug": AGENT, "version": "1.0.0", "update_available": True,
                                   "compat_ok": True}]
    assert info["template_update"]["update_available"] is True and info["template_update"]["catalog_version"] == "2.0.0"


def test_the_daily_sweep_tells_the_managers_once_per_version(tmp_path, temp_db):
    from services.community import community_agent_updater as upd
    from storage.agents import agent_store
    _install_v1(tmp_path)
    fired = AsyncMock()
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [{"slug": "uptpl", "version": "2.0.0"}]})), \
            patch("services.notifications.notification_manager.fire_notification", new=fired):
        assert asyncio.run(upd.maybe_notify_updates()) == 1
        assert fired.call_args.kwargs["target"] == ADMIN_SUB
        # Plain words: what is new, what the person has, where to act.
        assert fired.call_args.kwargs["title"] == "A new version of Uptpl is ready"
        assert fired.call_args.kwargs["body"] == ("Version 2.0.0. You have 1.0.0. Open the agent's settings "
                                                  "to see what changes and to update.")
        assert fired.call_args.kwargs["href"] == f"/agents/{AGENT}/config"
        assert agent_store.get_community_template_data(AGENT)["update_notified"] == "2.0.0"
        upd._last_notify_sweep = float("-inf")
        assert asyncio.run(upd.maybe_notify_updates()) == 0


def test_the_first_sweep_after_a_reboot_runs_at_once(tmp_path, temp_db):
    # The sweep's clock is time.monotonic(), which counts from boot: a host
    # up five minutes must not wait a day for its first sweep.
    from services.community import community_agent_updater as upd
    _install_v1(tmp_path)
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [{"slug": "uptpl", "version": "2.0.0"}]})), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()), \
            patch.object(upd, "time", SimpleNamespace(monotonic=lambda: 300.0)):
        assert asyncio.run(upd.maybe_notify_updates()) == 1


def test_the_home_app_test_data_is_json(tmp_path):
    assert json.loads(json.dumps(HOME))["title"] == "Home"


def test_pieces_the_manager_removed_stay_removed(tmp_path, temp_db):
    """A task, a notification, a check or a context file the installed
    version had and the manager deleted is not brought back by an update:
    it is reported as removed locally, and the new version's additions
    still land."""
    from services.checks import documents
    from services.community import community_agent_updater as upd
    from storage.automation import db_tasks, notification_store
    _install_v1(tmp_path)
    d = _agent_dir()
    (d / "config" / "context" / "notes.md").unlink()
    for sub in (ADMIN_SUB, MEMBER_SUB):
        row = db_tasks.find_template_task(AGENT, "daily", sub)
        if row:
            assert db_tasks.delete_dynamic_task(row["id"])
    for sub in (ADMIN_SUB, MEMBER_SUB):
        nid = f"notif-uptpl-monthly-{AGENT}-{sub}"
        if notification_store.get_notification(nid):
            assert notification_store.delete_notification(nid)
    assert documents.delete_check(AGENT, "", "lint")
    report = _apply(_v2(tmp_path))
    removed = {k["what"] for k in report["kept"] if k["reason"] == upd.REMOVED}
    assert removed == {"context/notes.md", "the task 'daily'", "the notification 'monthly'", "the check 'lint'"}, report
    assert not (d / "config" / "context" / "notes.md").exists()
    assert db_tasks.find_template_task(AGENT, "daily", ADMIN_SUB) is None
    assert notification_store.get_notification(f"notif-uptpl-monthly-{AGENT}-{ADMIN_SUB}") is None
    assert documents.load_check(AGENT, "", "lint") is None
    # What the new version adds still lands, and the removed pieces are not
    # among the replaced or added ones.
    assert set(report["added"]) >= {"context/extra.md", "the task 'weekly'", "the check 'style'"}
    for what in removed:
        assert what not in report["replaced"] + report["added"]
    assert "left out (removed locally)" in upd._report_words(report)
    assert upd._report_words({"kept": [{"what": "context/a.md", "reason": "edited locally"}]}) == (
        "1 not updated, because you changed them")
    assert upd._report_words({"replaced": ["context/a.md", "the description"]}) == "2 updated"
    # A piece nobody changed is not counted among them.
    assert upd._report_words({"kept": [
        {"what": "context/a.md", "reason": "edited locally"},
        {"what": "context/b.md", "reason": "no record of the installed version"}]}) == (
        "1 not updated, because you changed them; 1 not updated")
    # A second update of the same agent still leaves them out.
    again = _apply(_v2(tmp_path, sub="v2-again"))
    assert {k["what"] for k in again["kept"] if k["reason"] == upd.REMOVED} == removed


def test_an_mcp_the_manager_disabled_is_not_re_enabled(tmp_path, temp_db):
    """The installed version required an MCP; the manager disabled it; the
    update leaves it disabled and says so. An MCP the new version adds
    cascades like an install."""
    from services.community import community_agent_updater as upd
    from services.community.community_agent_template_store import load_template_from_dir
    from storage.mcp import mcp_store
    _make_user(ADMIN_SUB, "admin@test.com", "admin")
    from services.community.community_agent_installer import (
        install_from_extracted_template,
    )
    v1 = _write_template(tmp_path / "m1", slug="mtpl", mcps=[{"name": "alpha-mcp"}],
                         agent_json_extra={"version": "1.0.0"})
    template = load_template_from_dir(v1)
    p = _patches()
    with p[0], p[1], patch("services.mcp.mcp_registry.get_all_manifests",
                           return_value={"alpha-mcp": object(), "beta-mcp": object()}), \
            patch("services.community.community_agent_installer._cascade_required_mcps",
                  new=AsyncMock(return_value={"ready_mcps": ["alpha-mcp"], "created_requests": []})), p[3]:
        asyncio.run(install_from_extracted_template(
            template=template, target_slug=AGENT, installer_user_sub=ADMIN_SUB, installer_role="admin",
            source_label="mtpl"))
    mcp_store.add_agent_mcp(AGENT, "alpha-mcp")
    mcp_store.remove_agent_mcp(AGENT, "alpha-mcp")          # the manager's choice
    v2 = load_template_from_dir(_write_template(
        tmp_path / "m2", slug="mtpl", mcps=[{"name": "alpha-mcp"}, {"name": "beta-mcp"}],
        agent_json_extra={"version": "2.0.0"}))
    cascade = AsyncMock(return_value={"ready_mcps": ["beta-mcp"], "created_requests": []})
    with p[0], p[1], p[2], p[3], \
            patch("services.community.community_agent_installer._cascade_required_mcps", new=cascade):
        report = asyncio.run(upd._apply_now(AGENT, v2, ADMIN_SUB, "admin", app_consent=None, check_consent=None))
    assert report["mcps"]["removed"] == ["alpha-mcp"] and report["mcps"]["new"] == ["beta-mcp"]
    assert "the MCP 'alpha-mcp'" in {k["what"] for k in report["kept"] if k["reason"] == upd.REMOVED}
    (called,) = cascade.call_args_list
    assert [m.name for m in called.kwargs["mcps"]] == ["beta-mcp"]
    assert "alpha-mcp" not in mcp_store.get_manager_enabled_mcps(AGENT)


def test_the_update_and_take_never_go_through_a_link(tmp_path, temp_db):
    # /config is writable from a manager's session: a symlink planted where
    # the update keeps a new version, or where "Take" reads or writes, is
    # never followed — no host file is read into the agent or overwritten.
    from services.community import community_agent_updater as upd
    from services.community.template_app_seeder import LinkedPath
    _install_v1(tmp_path)
    d = _agent_dir()
    notes = d / "config" / "context" / "notes.md"
    notes.write_text("my notes")
    outside = tmp_path / "outside.txt"
    outside.write_text("HOST SECRET")
    (d / "config" / "community" / "2.0.0" / "context").mkdir(parents=True)
    (d / "config" / "community" / "2.0.0" / "context" / "notes.md").symlink_to(outside)
    with pytest.raises(upd.UpdateFailed) as refused:
        _apply(_v2(tmp_path))
    assert isinstance(refused.value.__cause__, LinkedPath)
    assert outside.read_text() == "HOST SECRET"
    (d / "config" / "community" / "2.0.0" / "context" / "notes.md").unlink()
    _apply(_v2(tmp_path, sub="v2b"))
    stored = d / "config" / "community" / "2.0.0" / "context" / "notes.md"
    assert stored.read_text() == "notes v2"
    # Take: a stored copy swapped for a link is not read...
    stored.unlink()
    stored.symlink_to(outside)
    p = _patches()
    with p[0], p[1], p[2], p[3]:
        with pytest.raises(HTTPException) as e:
            asyncio.run(upd.take(AGENT, "config/community/2.0.0/context/notes.md", ADMIN_SUB, "admin"))
    assert e.value.status_code in (400, 404) and notes.read_text() == "my notes"
    # ...and a live piece swapped for a link is not written through.
    stored.unlink()
    stored.write_text("notes v2")
    notes.unlink()
    notes.symlink_to(outside)
    with p[0], p[1], p[2], p[3]:
        with pytest.raises(HTTPException) as e:
            asyncio.run(upd.take(AGENT, "config/community/2.0.0/context/notes.md", ADMIN_SUB, "admin"))
    assert e.value.status_code == 400 and outside.read_text() == "HOST SECRET"


def test_the_app_copies_are_hashed_and_seeded_without_following_a_link(tmp_path, temp_db, monkeypatch):
    # The seed copy and a member's working copy sit in trees a session
    # writes: a file swapped for a link after the walk judged the tree is
    # refused, never read through (even one naming the same bytes), and a
    # seed destination re-created as a link is never written through.
    import shutil

    from services.apps import releases
    from services.community import (
        community_agent_updater as upd,
        template_app_seeder as seeder,
    )
    from services.community.community_agent_template_store import (
        load_template_from_dir,
    )
    from storage import database as db
    from storage.agents import agent_store
    _install_v1(tmp_path)
    item = upd._load_old(AGENT, agent_store.get_community_template_data(AGENT)).apps[0]
    sources = [load_template_from_dir(_template(tmp_path / f"src{n}", "1.0.0")).apps[0] for n in (1, 2)]
    seed = seeder.seed_source_dir(AGENT, "home", "user")
    working = _agent_dir() / "users" / db.get_username_by_sub(ADMIN_SUB) / "workspace" / "apps" / "home"
    doc = json.loads((seed / "app.json").read_text())
    assert seeder.copy_matches(item, seed) and upd._tree_unchanged(working, item, doc)
    twin = tmp_path / "twin.html"
    twin.write_text((seed / "client" / "index.html").read_text())
    secret = tmp_path / "secret.html"
    secret.write_text("SECRET-CONTENT")
    real_walk = releases.walk_tree
    link_to = [twin]

    def swapping(source):
        files = real_walk(source)
        page = Path(source) / "client" / "index.html"
        if not page.is_symlink():
            page.unlink()
            page.symlink_to(link_to[0])
        return files

    monkeypatch.setattr(releases, "walk_tree", swapping)
    assert not seeder.copy_matches(item, seed)
    assert not upd._tree_unchanged(working, item, doc)
    # The seed copy written from a template folder whose page turned into a
    # link after the walk: refused, the link's bytes land nowhere.
    link_to[0] = secret
    with pytest.raises(OSError):
        seeder.write_seed_source(AGENT, sources[0])
    for p in seed.rglob("*") if seed.is_dir() else []:
        assert not p.is_file() or "SECRET-CONTENT" not in p.read_text(errors="replace"), p
    # The seed destination re-created as a link while the walk ran.
    outside = tmp_path / "outside"
    outside.mkdir()

    def relinking(source):
        files = real_walk(source)
        if seed.is_dir() and not seed.is_symlink():
            shutil.rmtree(seed)
        if not seed.is_symlink():
            seed.parent.mkdir(parents=True, exist_ok=True)
            seed.symlink_to(outside, target_is_directory=True)
        return files

    monkeypatch.setattr(releases, "walk_tree", relinking)
    with pytest.raises(OSError):
        seeder.write_seed_source(AGENT, sources[1])
    assert list(outside.iterdir()) == []


def test_a_catalog_version_is_a_release_number():
    # The version names a folder under config/community.
    from services.community import community_agent_updater as upd
    for ok in ("2.0.0", "3.1.2", "1.0.0-beta.1", "10.2+build.7"):
        assert upd._VERSION_RE.match(ok), ok
    for bad in ("", "../x", "user-apps", "dashboards", "1/2", "v2.0.0", ".."):
        assert not upd._VERSION_RE.match(bad), bad


def test_a_check_script_without_a_final_newline_is_untouched_after_install(tmp_path, temp_db):
    # The folder keeps the script with a final newline; the record's hash is
    # the written one, so an update does not take the untouched check for
    # an edited one and keep it forever.
    from services.checks import documents
    from services.community.community_agent_installer import (
        install_from_extracted_template,
    )
    from services.community.community_agent_template_store import load_template_from_dir
    from storage.agents import agent_store
    _make_user(ADMIN_SUB, "admin@test.com", "admin")
    check = {"name": "run-it", "script": {"run": "check.sh"}, "_script": "#!/bin/sh\nexit 0"}
    template = load_template_from_dir(_write_template(tmp_path / "t", slug="nltpl", checks={"run-it": check}))
    p = _patches()
    with p[0], p[1], p[2], p[3]:
        asyncio.run(install_from_extracted_template(
            template=template, target_slug=AGENT, installer_user_sub=ADMIN_SUB, installer_role="admin",
            source_label="nltpl", check_consent={c.name: c.sig for c in template.checks},
            consent_by=ADMIN_SUB))
    rec = agent_store.get_community_template_data(AGENT)
    assert rec["checks"][0]["script_sha256"] == documents.load_check(AGENT, "", "run-it").script_sha256


def test_auto_attach_an_admin_turned_off_stays_off(tmp_path, temp_db):
    # The installed version asked for auto-attach; an admin cleared it; an
    # update of a version that still asks for it does not turn it back on.
    # A version that newly asks for it is still offered to an admin.
    from services.community import community_agent_updater as upd
    from services.community.community_agent_installer import (
        install_from_extracted_template,
    )
    from services.community.community_agent_template_store import load_template_from_dir
    from storage.agents import agent_store
    _make_user(ADMIN_SUB, "admin@test.com", "admin")
    auto = {"default_for_new_users": {"enabled": True, "role": "viewer"}}
    v1 = load_template_from_dir(_write_template(tmp_path / "a1", slug="atpl",
                                                agent_json_extra={"version": "1.0.0", **auto}))
    p = _patches()
    with p[0], p[1], p[2], p[3]:
        asyncio.run(install_from_extracted_template(
            template=v1, target_slug=AGENT, installer_user_sub=ADMIN_SUB, installer_role="admin",
            source_label="atpl"))
    assert agent_store.get_agent(AGENT)["default_for_new_users_role"] == "viewer"
    agent_store.set_default_for_new_users_role(AGENT, "")        # the admin's choice
    v2 = load_template_from_dir(_write_template(tmp_path / "a2", slug="atpl",
                                                agent_json_extra={"version": "2.0.0", **auto}))
    with p[0], p[1], p[2], p[3]:
        report = asyncio.run(upd._apply_now(AGENT, v2, ADMIN_SUB, "admin", app_consent=None, check_consent=None))
    assert not agent_store.get_agent(AGENT)["default_for_new_users_role"]
    assert "auto-attach for new users" not in report["added"]


def test_an_update_offers_no_below_editor_default_on_a_shared_only_agent(tmp_path, temp_db):
    from services.community import community_agent_updater as upd
    from services.community.community_agent_installer import (
        install_from_extracted_template,
    )
    from services.community.community_agent_template_store import load_template_from_dir
    from storage.agents import agent_store
    _make_user(ADMIN_SUB, "admin@test.com", "admin")
    v1 = load_template_from_dir(_write_template(tmp_path / "s1", slug="stpl",
                                                agent_json_extra={"version": "1.0.0"}))
    p = _patches()
    with p[0], p[1], p[2], p[3]:
        asyncio.run(install_from_extracted_template(
            template=v1, target_slug=AGENT, installer_user_sub=ADMIN_SUB, installer_role="admin",
            source_label="stpl"))
    agent_store.update_agent(AGENT, collaborative=False, default_scope="agent")
    v2 = load_template_from_dir(_write_template(
        tmp_path / "s2", slug="stpl",
        agent_json_extra={"version": "2.0.0",
                          "default_for_new_users": {"enabled": True, "role": "viewer"}}))
    with p[0], p[1], p[2], p[3]:
        report = asyncio.run(upd._apply_now(AGENT, v2, ADMIN_SUB, "admin", app_consent=None, check_consent=None))
    assert not agent_store.get_agent(AGENT)["default_for_new_users_role"]
    assert "default_for_new_users" in report["ignored_fields"]


def test_a_managers_mandatory_choice_survives_an_update(tmp_path, temp_db):
    # Installed as consented (mandatory), turned off by a manager: the new
    # version's document lands, still offered. Installed offered, made
    # mandatory by a manager: it stays mandatory without a new consent.
    from services.checks import documents
    _install_v1(tmp_path)
    local = documents.load_check(AGENT, "", "lint")
    assert local.mandatory is True
    documents.write_check(AGENT, "", dict(local.doc, mandatory=False), None, updated_by="manager")
    report = _apply(_v2(tmp_path))
    lint = documents.load_check(AGENT, "", "lint")
    assert "the check 'lint'" in report["replaced"], report
    assert lint.mandatory is False and lint.doc["judge"]["rubric"] == "Is it tidy now?"
    style = documents.load_check(AGENT, "", "style")
    documents.write_check(AGENT, "", dict(style.doc, mandatory=True), None, updated_by="manager")
    report = _apply(_v2(tmp_path, sub="v3", lint_rubric="Tidier?"), consent=False)
    style = documents.load_check(AGENT, "", "style")
    assert style.mandatory is True and "style" not in report["offered_checks"], report


def test_member_guides_made_from_an_edited_guide_keep_it(tmp_path, temp_db):
    # The manager edited the per-user guide (kept by the update); a copy
    # made from the edited guide stays; a copy still on the installed
    # version's text moves to the new version.
    from storage import database as db
    _install_v1(tmp_path)
    d = _agent_dir()
    (d / "config" / "user-setup.md").write_text("our own onboarding")
    admin = db.get_username_by_sub(ADMIN_SUB)
    member = db.get_username_by_sub(MEMBER_SUB)
    (d / "users" / member / "context" / "user-setup.md").write_text("our own onboarding")
    report = _apply(_v2(tmp_path))
    assert (d / "config" / "user-setup.md").read_text() == "our own onboarding"
    assert (d / "users" / member / "context" / "user-setup.md").read_text() == "our own onboarding"
    assert (d / "users" / admin / "context" / "user-setup.md").read_text() == "user setup v2"
    assert report["members"] == {"user_setup_replaced": 1, "user_setup_kept": 1}


def test_take_is_offered_only_on_the_pressers_own_copy(tmp_path, temp_db):
    # "Update this file" acts on the presser's own copy, so another
    # member's kept copy is listed without it (it would replace the
    # presser's copy, not theirs).
    from services.community import template_app_seeder
    from storage import database as db
    _install_v1(tmp_path)
    with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio.run(template_app_seeder.seed_user_copy(AGENT, MEMBER_SUB, "home"))
    d = _agent_dir()
    admin = db.get_username_by_sub(ADMIN_SUB)
    member = db.get_username_by_sub(MEMBER_SUB)
    for who in (admin, member):
        (d / "users" / who / "workspace" / "apps" / "home" / "client" / "index.html").write_text(f"<p>{who}</p>")
    report = _apply(_v2(tmp_path))
    kept = {k["what"]: k for k in report["kept"]}
    # No copy gets a tree beside it: each edited one's card offers the merge.
    assert kept[f"the app 'home' of {admin}"]["new_path"] == ""
    assert kept[f"the app 'home' of {member}"]["new_path"] == ""


def test_an_edited_manifest_of_an_app_with_task_buttons_is_kept(tmp_path, temp_db):
    # The seed rewrites a fire_task button's target, so its manifest is
    # compared without the targets: an untouched copy takes the new
    # version, one whose manifest was edited is kept.
    import json as _json

    from storage import database as db
    doc = dict(HOME, actions=[{"id": "go", "label": "Go", "type": "fire_task", "task": "brief"}],
               _blueprint={"tasks": [{"slug": "brief", "prompt": "Write the brief"}]})
    _install_v1(tmp_path, home_doc=doc)
    d = _agent_dir()
    admin = db.get_username_by_sub(ADMIN_SUB)
    manifest = d / "users" / admin / "workspace" / "apps" / "home" / "app.json"
    assert "task_id" in manifest.read_text()
    report = _apply(_v2(tmp_path, home_doc=doc))
    assert f"the app 'home' of {admin}" in report["replaced"], report
    local = _json.loads(manifest.read_text())
    local["title"] = "My home"
    manifest.write_text(_json.dumps(local))
    report = _apply(_v2(tmp_path, sub="v3", home_doc=doc, home_html="<p>v3</p>"))
    kept = {k["what"]: k for k in report["kept"]}
    assert kept[f"the app 'home' of {admin}"]["reason"] == "edited, its card offers a merge", report
    assert _json.loads(manifest.read_text())["title"] == "My home"


def test_a_retry_after_a_failed_update_does_not_call_moved_copies_edited(tmp_path, temp_db):
    # The update failed after the apps moved (the record and the version
    # stay old): the retry sees copies already on the new version as such,
    # never as edited locally with a copy stored beside them.
    from storage import database as db
    _install_v1(tmp_path)
    admin = db.get_username_by_sub(ADMIN_SUB)
    with patch("services.community.community_checks.layer", side_effect=RuntimeError("the checks step broke")):
        with pytest.raises(RuntimeError):
            _apply(_v2(tmp_path))
    report = _apply(_v2(tmp_path, sub="v2-retry"))
    assert f"the app 'home' of {admin}" not in {k["what"] for k in report["kept"]}, report
    d = _agent_dir()
    assert (d / "users" / admin / "workspace" / "apps" / "home" / "client" / "index.html").read_text() == "<p>v2</p>"


def test_the_daily_sweep_never_undoes_a_record_saved_meanwhile(tmp_path, temp_db):
    # An update that saves the new version's record while the notices go
    # out keeps it: the sweep's mark lands on the record as it is then.
    from services.community import community_agent_updater as upd
    from storage.agents import agent_store

    async def an_update_lands(*_a, **_kw):
        data = agent_store.get_community_template_data(AGENT)
        agent_store.set_community_template_data(AGENT, dict(data, version="2.0.0", saved_by="the update"))
    _install_v1(tmp_path)
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [{"slug": "uptpl", "version": "2.0.0"}]})), \
            patch("services.notifications.notification_manager.fire_notification",
                  new=AsyncMock(side_effect=an_update_lands)):
        asyncio.run(upd.maybe_notify_updates())
    data = agent_store.get_community_template_data(AGENT)
    assert data["version"] == "2.0.0" and data["saved_by"] == "the update"


def _fake_running_scheduler(monkeypatch):
    from types import SimpleNamespace

    from services.community import community_agent_installer as inst
    from services.notifications import notification_manager
    from services.scheduler import scheduler
    tasks: list = []
    notifs: list = []
    monkeypatch.setattr(inst.config, "SCHEDULER_MODE", "embedded")
    monkeypatch.setattr(scheduler, "get_scheduler",
                        lambda: SimpleNamespace(running=True, remove_job=lambda job_id: None))
    monkeypatch.setattr(scheduler, "_register_task", tasks.append)
    monkeypatch.setattr(notification_manager, "_register_notification", notifs.append)
    monkeypatch.setattr(notification_manager, "unregister_notification", lambda nid: None)
    return tasks, notifs


def test_seeded_and_replaced_rows_reach_the_running_scheduler(tmp_path, temp_db, monkeypatch):
    # The store writes alone registered a template's tasks and notifications
    # only at the next start (a job also keeps the prompt it was registered
    # with): a notification seeded at install, and a task and a notification
    # an update rewrote, reach the running scheduler at once; a paused task
    # stays unregistered.
    from storage.pg import get_conn
    tasks, notifs = _fake_running_scheduler(monkeypatch)
    _install_v1(tmp_path)
    assert tasks == [] and [n["body"] for n in notifs] == ["b1", "b1"]   # installer + member
    with get_conn() as conn:                                  # a member resumed the task
        conn.execute("UPDATE dynamic_tasks SET enabled = TRUE WHERE agent = %s", (AGENT,))
        conn.commit()
    tasks.clear()
    notifs.clear()
    report = _apply(_v2(tmp_path))
    assert any(w.startswith("the task 'daily'") for w in report["replaced"]), report
    assert {t.prompt for t in tasks if "-daily-" in t.id} == {"p2"}
    assert {n["body"] for n in notifs} == {"b2"}


def test_an_active_template_task_is_scheduled_at_install(tmp_path, temp_db, monkeypatch):
    from services.community.community_agent_installer import (
        install_from_extracted_template,
    )
    from services.community.community_agent_template_store import load_template_from_dir
    tasks, _notifs = _fake_running_scheduler(monkeypatch)
    _make_user(ADMIN_SUB, "admin@test.com", "admin")
    template = load_template_from_dir(_write_template(
        tmp_path / "act", slug="acttpl", tasks=[dict(DAILY, scope="agent", default_state="active")],
        agent_json_extra={"version": "1.0.0"}))
    p = _patches()
    with p[0], p[1], p[2], p[3]:
        asyncio.run(install_from_extracted_template(
            template=template, target_slug=AGENT, installer_user_sub=ADMIN_SUB, installer_role="admin",
            source_label="acttpl"))
    assert [t.prompt for t in tasks] == ["p1"] and tasks[0].agent == AGENT


# --- a task's own model, engine and notification mode -----------------------------

def _models(*ids: str) -> None:
    from storage.billing import subscription_store
    for model_id in ids:
        # Builtin rows: a retired builtin reads as its successor, a custom
        # row an admin added keeps its id.
        subscription_store.add_model("claude-code-cli", model_id, model_id, is_builtin=True)


def _daily_rows() -> dict[str, dict]:
    from storage.automation import db_tasks
    return {sub: db_tasks.find_template_task(AGENT, "daily", sub) for sub in (ADMIN_SUB, MEMBER_SUB)}


def _on_claude() -> None:
    from storage.agents import agent_store
    assert agent_store.get_agent(AGENT)["execution_path"] == "claude-code-cli"


def test_a_members_own_notification_mode_never_stops_the_next_prompt(tmp_path, temp_db):
    from storage.automation import db_tasks
    _install_v1(tmp_path)
    db_tasks.update_dynamic_task(_daily_rows()[MEMBER_SUB]["id"], {"notification_mode": "auto"})
    report = _apply(_v2(tmp_path))
    rows = _daily_rows()
    assert rows[MEMBER_SUB]["prompt"] == "p2" and rows[MEMBER_SUB]["notification_mode"] == "auto"
    assert rows[ADMIN_SUB]["prompt"] == "p2" and rows[ADMIN_SUB]["notification_mode"] == "manual"
    assert any(k["what"] == "the task 'daily'" and k["reason"] == "edited locally" for k in report["kept"])


def test_an_update_moves_an_untouched_pin_and_keeps_an_edited_one(tmp_path, temp_db):
    from storage.automation import db_tasks
    _models("pin-a", "pin-b", "pin-c")
    _install_v1(tmp_path, daily_extra={"override_model": "pin-a", "notification_mode": "none"})
    _on_claude()
    assert {r["override_model"] for r in _daily_rows().values()} == {"pin-a"}
    db_tasks.update_dynamic_task(_daily_rows()[MEMBER_SUB]["id"], {"override_model": "pin-b"})
    report = _apply(_v2(tmp_path, daily_prompt="p1", daily_extra={"override_model": "pin-c",
                                                                  "notification_mode": "none"}))
    rows = _daily_rows()
    assert rows[ADMIN_SUB]["override_model"] == "pin-c" and rows[MEMBER_SUB]["override_model"] == "pin-b"
    assert report["task_pins_dropped"] == []


def test_an_update_moves_an_untouched_mode_and_timeout_and_keeps_each_changed_one(tmp_path, temp_db):
    from storage.automation import db_tasks
    _install_v1(tmp_path)
    db_tasks.update_dynamic_task(_daily_rows()[MEMBER_SUB]["id"], {"timeout_seconds": 900})
    report = _apply(_v2(tmp_path, daily_prompt="p1",
                        daily_extra={"permission_mode": "autoReview", "timeout_seconds": 1800}))
    rows = _daily_rows()
    assert rows[ADMIN_SUB]["permission_mode"] == "autoReview" and rows[ADMIN_SUB]["timeout_seconds"] == 1800
    # The groups are apart: their own timeout stays, the mode still moves.
    assert rows[MEMBER_SUB]["permission_mode"] == "autoReview" and rows[MEMBER_SUB]["timeout_seconds"] == 900
    assert any(k["what"] == "the task 'daily'" and k["reason"] == "edited locally" for k in report["kept"])


def test_a_template_auto_stays_off_a_row_pinned_to_an_engine_with_no_reviewer(tmp_path, temp_db):
    from storage.automation import db_tasks
    _install_v1(tmp_path)
    db_tasks.update_dynamic_task(_daily_rows()[MEMBER_SUB]["id"],
                                 {"override_execution_path": "direct-llm"})
    with patch("services.scheduler.task_fields.mode_problem",
               lambda agent, layer, mode: ("no reviewer" if mode and layer == "direct-llm" else "")):
        report = _apply(_v2(tmp_path, daily_prompt="p1", daily_extra={"permission_mode": "autoReview"}))
    rows = _daily_rows()
    assert rows[ADMIN_SUB]["permission_mode"] == "autoReview"
    assert rows[MEMBER_SUB]["permission_mode"] == ""
    assert any(k["what"] == "the task 'daily'" for k in report["kept"])


def test_a_row_the_old_record_never_named_is_judged_without_a_baseline(temp_db):
    from services.community import community_agent_updater as upd
    from services.community.community_agent_template_store import TaskItem
    report = {"kept": []}
    run = SimpleNamespace(apply=False, agent=AGENT, report=report,
                          replaced=lambda what: None, same=lambda: None)
    item = TaskItem(slug="daily", description="Daily", scope="agent", prompt="p", schedule_kind="cron",
                    cron="0 8 * * *", interval_seconds=None, run_at=None, default_state="paused",
                    auto_create_for_new_users=True, roles=None)
    row = {"id": "t1", "prompt": "mine", "name": "Mine", "schedule": "0 9 * * *", "interval_seconds": None,
           "run_at": None, "override_model": "", "override_execution_path": "",
           "notification_mode": "manual", "permission_mode": "", "timeout_seconds": 600}
    upd._merge_task_row(run, row, item, None, "the task 'daily'")
    assert report["kept"] == [{"what": "the task 'daily'", "reason": "edited locally", "path": "", "new_path": ""}]


def test_a_new_pin_the_agent_cannot_run_is_reported_and_left_out(tmp_path, temp_db):
    _install_v1(tmp_path)
    report = _apply(_v2(tmp_path, daily_extra={"override_model": "no-such-model"}))
    assert len(report["task_pins_dropped"]) == 1 and "'daily'" in report["task_pins_dropped"][0]
    assert {r["override_model"] for r in _daily_rows().values()} == {""}


def test_a_retired_pin_the_boot_walk_moved_is_not_an_edit(tmp_path, temp_db, monkeypatch):
    import config
    from storage.automation import db_tasks
    _models("pin-old", "pin-new")
    _install_v1(tmp_path, daily_extra={"override_model": "pin-old"})
    _on_claude()
    # The model retires after the install: the boot walk rewrites the rows.
    monkeypatch.setitem(config.MODEL_SUCCESSORS, "pin-old", "pin-new")
    for row in _daily_rows().values():
        db_tasks.update_dynamic_task(row["id"], {"override_model": "pin-new"})
    report = _apply(_v2(tmp_path, daily_extra={"override_model": "pin-old"}))
    assert not any(k["what"] == "the task 'daily'" for k in report["kept"]), report["kept"]
    rows = _daily_rows()
    assert {r["prompt"] for r in rows.values()} == {"p2"}
    assert {r["override_model"] for r in rows.values()} == {"pin-new"}


def _with_board(tmp_path, sub, html):
    """The next version with one shared dashboard, ``board``."""
    from services.community.community_agent_template_store import load_template_from_dir
    src = _template(tmp_path / sub, "2.0.0", persona="# P v2")
    # A shared dashboard is offered by a collaborative template only.
    manifest = json.loads((src / "agent.json").read_text())
    manifest["collaborative"] = True
    (src / "agent.json").write_text(json.dumps(manifest))
    (src / "dashboards.json").write_text(json.dumps(
        {"dashboards": [{"slug": "board", "file": "board.html", "visibility": "agent"}]}))
    (src / "dashboards").mkdir(exist_ok=True)
    (src / "dashboards" / "board.html").write_text(html)
    return load_template_from_dir(src)


def _dashboards_run(template, *, apply: bool):
    """The update's dashboards, alone."""
    import config
    from services.community import community_agent_updater as upd
    from storage.agents import agent_store
    old_data = agent_store.get_community_template_data(AGENT) or {}
    run = upd._Run(agent=AGENT, agent_dir=config.get_agent_dir(AGENT), new=template,
                   old=upd._load_old(AGENT, old_data), old_data=old_data, baseline=old_data.get("baseline") or {},
                   apply=apply, by_sub=ADMIN_SUB, by_role="admin", loop=None)
    upd._layer_dashboards(run)
    return run.report


def test_a_new_or_replaced_dashboard_is_never_written_through_a_link(tmp_path, temp_db):
    # The shared workspace is the agent's sessions' to write: a link at a
    # dashboard's name is never written through, and the dry run and the
    # apply say the same thing about it.
    _install_v1(tmp_path)
    d = _agent_dir()
    apps = d / "workspace" / "apps"
    apps.mkdir(parents=True, exist_ok=True)
    away = d / "workspace" / "made-here.html"
    (apps / "board.html").symlink_to(away)
    template = _with_board(tmp_path, "v2", "<h1>Board</h1>")
    dry = _dashboards_run(template, apply=False)
    report = _apply(template)
    assert not away.exists() and (apps / "board.html").is_symlink()
    assert "the dashboard 'board'" not in report["added"]
    assert [k["what"] for k in report["kept"] if "board" in k["what"]] == ["the dashboard 'board'"]
    assert [k["what"] for k in dry["kept"] if "board" in k["what"]] == ["the dashboard 'board'"]


@pytest.fixture
def linked_agent(tmp_path, temp_db):
    """v1 installed, then its folder moved outside the stand-in agents
    folder with a link at its name (an operator's layout,
    ``core/agent_folder.py``). The link goes at the end: the next test's
    agents folder holds none."""
    _install_v1(tmp_path)
    d = _agent_dir()
    real = tmp_path / "disk2" / AGENT
    real.parent.mkdir()
    d.rename(real)
    d.symlink_to(real)
    yield real
    d.unlink(missing_ok=True)


def test_a_linked_agents_folder_takes_the_new_dashboard(tmp_path, linked_agent):
    report = _dashboards_run(_with_board(tmp_path, "v2", "<h1>Board</h1>"), apply=True)
    assert report["added"] == ["the dashboard 'board'"]
    assert (linked_agent / "workspace" / "apps" / "board.html").read_text() == "<h1>Board</h1>"


def test_a_link_below_a_linked_agents_folder_keeps_the_dashboard_out(tmp_path, linked_agent):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (linked_agent / "workspace" / "apps").mkdir(parents=True, exist_ok=True)
    (linked_agent / "workspace" / "apps").rmdir()
    (linked_agent / "workspace" / "apps").symlink_to(elsewhere)
    report = _dashboards_run(_with_board(tmp_path, "v2", "<h1>Board</h1>"), apply=True)
    assert [k["what"] for k in report["kept"]] == ["the dashboard 'board'"]
    assert list(elsewhere.iterdir()) == []


def test_a_members_guide_reached_through_a_link_is_neither_read_nor_written(tmp_path, temp_db):
    """A member's copy of the per-user guide is read and replaced beneath
    the agent's real folder with no link followed: a context folder that is
    a link to a file holding the installed text is left alone."""
    import shutil
    _install_v1(tmp_path)
    d = _agent_dir()
    member = next(p.name for p in (d / "users").iterdir() if p.is_dir())
    stand_in = tmp_path / "stand-in"
    stand_in.mkdir()
    (stand_in / "user-setup.md").write_text("user setup v1")
    shutil.rmtree(d / "users" / member / "context")
    (d / "users" / member / "context").symlink_to(stand_in)
    report = _apply(_v2(tmp_path))
    assert (stand_in / "user-setup.md").read_text() == "user setup v1"
    assert report["members"]["user_setup_replaced"] <= 1


# --- A piece that is there but cannot be read as text is kept ------------


def _kept_reasons(report: dict) -> dict:
    return {k["what"]: k["reason"] for k in report["kept"]}


@pytest.mark.parametrize("local", [
    pytest.param("x" * (9 * 1024 * 1024), id="past-the-cap"),
    pytest.param("σημειώσεις του διαχειριστή".encode("cp1253"), id="not-utf8"),
])
def test_a_piece_that_cannot_be_read_as_text_is_kept_with_the_new_version_beside(tmp_path, temp_db, local):
    """An admin's edit the update cannot read as text (past the cap, or saved
    in another encoding) is kept as it is, never taken for missing."""
    _install_v1(tmp_path)
    notes = _agent_dir() / "config" / "context" / "notes.md"
    data = local.encode() if isinstance(local, str) else local
    notes.write_bytes(data)
    report = _apply(_v2(tmp_path))
    assert notes.read_bytes() == data
    assert "context/notes.md" not in report["added"]
    assert _kept_reasons(report)["context/notes.md"] == "not a plain text file"
    beside = _agent_dir() / "config" / "community" / "2.0.0" / "context" / "notes.md"
    assert beside.read_text() == "notes v2"


def test_a_link_at_a_pieces_name_is_kept_and_never_written_through(tmp_path, temp_db):
    _install_v1(tmp_path)
    notes = _agent_dir() / "config" / "context" / "notes.md"
    stand_in = tmp_path / "stand-in.md"
    stand_in.write_text("theirs")
    notes.unlink()
    notes.symlink_to(stand_in)
    report = _apply(_v2(tmp_path))
    assert notes.is_symlink() and stand_in.read_text() == "theirs"
    assert "context/notes.md" not in report["added"]
    assert _kept_reasons(report)["context/notes.md"] == "not a plain text file"


def test_a_dashboard_past_the_cap_is_kept_never_reported_removed(tmp_path, temp_db):
    """A dashboard the installed version had, edited past the cap (an HTML
    page with its pictures inlined), is kept with the new version beside,
    never taken for one the manager removed."""
    import config
    from services.community import community_agent_updater as upd
    _install_v1(tmp_path)
    board = _agent_dir() / "workspace" / "apps" / "board.html"
    board.parent.mkdir(parents=True, exist_ok=True)
    big = b"<p>" + b"x" * (9 * 1024 * 1024) + b"</p>"
    board.write_bytes(big)
    old = _with_board(tmp_path, "old", "<h1>Board</h1>")
    new = _with_board(tmp_path, "v2", "<h1>Board v2</h1>")
    run = upd._Run(agent=AGENT, agent_dir=config.get_agent_dir(AGENT), new=new, old=old, old_data={},
                   baseline={}, apply=True, by_sub=ADMIN_SUB, by_role="admin", loop=None)
    upd._layer_dashboards(run)
    assert board.read_bytes() == big
    assert _kept_reasons(run.report)["the dashboard 'board'"] == "not a plain file"
    beside = _agent_dir() / "config" / "community" / "2.0.0" / "dashboards" / "board.html"
    assert beside.read_text() == "<h1>Board v2</h1>"


def test_an_agent_behind_the_operators_link_takes_the_new_pieces(tmp_path, linked_agent):
    """The update's file pieces on an agent folder an admin moved behind a
    link: untouched pieces are replaced in the real folder, an edited one is
    kept with the new version beside, as on any other agent. (The apps'
    layer roots at the agents folder with the agent's name first, as 1.9.1
    did, so the whole update is not run here.)"""
    import config
    from services.community import community_agent_updater as upd
    from storage.agents import agent_store
    (linked_agent / "config" / "context" / "notes.md").write_text("my notes")
    old_data = agent_store.get_community_template_data(AGENT) or {}
    run = upd._Run(agent=AGENT, agent_dir=config.get_agent_dir(AGENT), new=_v2(tmp_path),
                   old=upd._load_old(AGENT, old_data), old_data=old_data, baseline=old_data.get("baseline") or {},
                   apply=True, by_sub=ADMIN_SUB, by_role="admin", loop=None)
    from services.community import community_persona
    for layer in (community_persona.layer, upd._layer_context, upd._layer_setup, upd._layer_user_setup):
        layer(run)
    assert [row[1] for row in run.persona_rows] == ["# P v1", "# P v2"]
    assert "the community's text of the persona" in run.report["replaced"]
    # The config history records nothing behind the operator's link, so the
    # move, whose commit must land first, leaves agent.md and says why.
    asyncio.run(community_persona.finish_move(run))
    assert (linked_agent / "config" / "agent.md").read_text() == "# P v1"
    assert run.report["notes"] == [community_persona.HISTORY_NOT_SAVED]
    assert (linked_agent / "config" / "context" / "notes.md").read_text() == "my notes"
    assert _kept_reasons(run.report)["context/notes.md"] == "edited locally"
    assert (linked_agent / "config" / "community" / "2.0.0" / "context" / "notes.md").read_text() == "notes v2"


@pytest.mark.parametrize("shape", ["folder", "dangling-link"])
def test_a_known_context_name_that_is_not_a_plain_file_is_kept_not_removed(tmp_path, temp_db, shape):
    """A context file the installed version knew, where a folder or a link
    now sits: kept with the new version beside, never listed as removed."""
    _install_v1(tmp_path)
    notes = _agent_dir() / "config" / "context" / "notes.md"
    notes.unlink()
    if shape == "folder":
        notes.mkdir()
    else:
        notes.symlink_to(tmp_path / "nowhere.md")
    report = _apply(_v2(tmp_path))
    assert _kept_reasons(report)["context/notes.md"] == "not a plain text file"
    assert (_agent_dir() / "config" / "community" / "2.0.0" / "context" / "notes.md").read_text() == "notes v2"
    assert notes.is_dir() if shape == "folder" else notes.is_symlink()


def test_a_setup_guide_that_is_a_folder_is_kept_not_called_completed(tmp_path, temp_db):
    _install_v1(tmp_path)
    setup = _agent_dir() / "config" / "context" / "setup.md"
    setup.unlink()
    setup.mkdir()
    report = _apply(_v2(tmp_path))
    assert _kept_reasons(report)["the setup guide (setup.md)"] == "not a plain text file"
    assert not report.get("notes")
    assert setup.is_dir()


def test_taking_the_new_version_over_a_folder_answers_with_a_sentence(tmp_path, temp_db):
    """"Update this file" where a folder now sits at the piece's name
    answers 400 with one plain sentence, and the folder stays."""
    from fastapi import HTTPException

    from services.community import community_agent_updater as upd
    _install_v1(tmp_path)
    d = _agent_dir()
    (d / "config" / "context" / "notes.md").write_text("my notes")
    _apply(_v2(tmp_path))
    (d / "config" / "context" / "notes.md").unlink()
    (d / "config" / "context" / "notes.md").mkdir()
    with pytest.raises(HTTPException) as e:
        asyncio.run(upd.take(AGENT, "config/community/2.0.0/context/notes.md", ADMIN_SUB, "admin"))
    assert e.value.status_code == 400
    assert e.value.detail == "config/context/notes.md is a folder: remove it first"
    assert (d / "config" / "context" / "notes.md").is_dir()


def test_update_reads_the_record(tmp_path, temp_db):
    """A template update between the halves reads the installed version's
    apps and consents from the agent's records and writes the new version's
    there, where the version moves: an unchanged copy is replaced, an edited
    one is kept with its stored copy, a member without a copy gets one, and
    the record holds the new signature after."""
    from services.community import template_app_seeder as seeder
    from storage import database as db
    from storage.agents import agent_store
    _install_v1(tmp_path)
    assert "user_apps" not in (agent_store.get_community_template_data(AGENT) or {})
    v1_sig = _app_record("home")["item"]["sig"]
    assert asyncio.run(seeder.seed_user_copy(AGENT, MEMBER_SUB, "home"))[0] in ("seeded", "pending")
    member = db.get_username_by_sub(MEMBER_SUB)
    (_agent_dir() / "users" / member / "workspace" / "apps" / "home" / "client" / "index.html").write_text("<p>mine</p>")
    _make_user("user-third", "third@test.com", "member")
    db.add_user_agent("user-third", AGENT, "viewer", assigned_by=ADMIN_SUB)
    v2 = _v2(tmp_path)
    report = _apply(v2)
    admin = db.get_username_by_sub(ADMIN_SUB)
    assert any(r == f"the app 'home' of {admin}" for r in report["replaced"]), report
    kept = {k["what"]: k for k in report["kept"]}
    assert kept[f"the app 'home' of {member}"]["reason"] == "edited, its card offers a merge"
    third = db.get_username_by_sub("user-third")
    assert f"the app 'home' for {third}" in report["added"] and db.get_app_by_slug(AGENT, third, "home")
    record = _app_record("home")
    (home,) = [a for a in v2.apps if a.slug == "home"]
    assert record["version"] == "2.0.0" and record["item"]["sig"] == home.sig != v1_sig
    assert record["consent"]["sig"] == home.sig and record["template"] == "uptpl"


def test_template_update_leaves_a_lone_app_of_that_name(tmp_path, temp_db):
    """The new version brings an app under the name of an app a manager
    added alone: the lone record, its stored copy and its copies stay as
    they were, and the report says the app was not added."""
    import shutil

    from services.community import catalog_apps, template_app_seeder as seeder
    from services.community.community_agent_template_store import load_app_entry
    from storage import database as db
    from tests.mcp.test_catalog_apps import _entry
    _install_v1(tmp_path)
    lone = load_app_entry(_entry(tmp_path / "lone", "board", kind="user"))
    with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        out = asyncio.run(catalog_apps.install_app(AGENT, lone.item, template="", entry="board", version="1.0.0",
                                                   consent={}, by_sub=ADMIN_SUB, owner_sub=ADMIN_SUB, lone=True))
    assert out["status"] in ("seeded", "pending"), out
    before = _app_record("board")
    stored = seeder.seed_source_dir(AGENT, "board", "user")
    copy = db.get_app_by_slug(AGENT, "admin", "board")
    assert copy is not None
    folder = _agent_dir() / "users" / "admin" / "workspace" / "apps" / "board"
    v2_dir = _template(tmp_path / "v2", "2.0.0")
    shutil.copytree(v2_dir / "user-apps" / "home", v2_dir / "user-apps" / "board")
    (v2_dir / "user-apps" / "board" / "client" / "index.html").write_text("<p>the template's board</p>")
    from services.community.community_agent_template_store import load_template_from_dir
    report = _apply(load_template_from_dir(v2_dir))
    assert _app_record("board") == before
    assert (stored / "client" / "index.html").read_text() == "<p>board</p>"
    assert (folder / "client" / "index.html").read_text() == "<p>board</p>"
    after = db.get_app_by_slug(AGENT, "admin", "board")
    assert after is not None and (after["template_ref"], after["follows"]) == (copy["template_ref"], copy["follows"])
    assert {"what": "the app 'board'", "reason": "not added, the agent has another app of that name",
            "path": "", "new_path": ""} in report["kept"]
    assert _catalog_slugs(AGENT) == ["board", "home"]


def _catalog_slugs(agent: str) -> list[str]:
    from storage.apps import db_catalog_apps
    return sorted(r["slug"] for r in db_catalog_apps.list_for_agent(agent))


# ── a manager's update over a version the catalog check proved ──────────────

MANAGER_SUB = "mgr-sub"
WIDER_HOME = {**HOME, "egress": [*HOME["egress"], "api.example.org"]}


def _manager_on_the_agent() -> None:
    from storage import database as db
    _make_user(MANAGER_SUB, "mgr@test.com", "member")
    db.add_user_agent(MANAGER_SUB, AGENT, "manager", assigned_by=ADMIN_SUB)


def _member(sub: str, email: str) -> str:
    from services.community import community_agent_installer as inst
    from storage import database as db
    _make_user(sub, email, "member")
    db.add_user_agent(sub, AGENT, "viewer", assigned_by=ADMIN_SUB)
    inst.on_user_added_to_agent(AGENT, sub, "viewer")
    return db.get_username_by_sub(sub)


def _version(tmp_path, version: str, sub: str, **kw):
    from services.community.community_agent_template_store import load_template_from_dir
    return load_template_from_dir(_template(tmp_path / sub, version, **{"home_doc": WIDER_HOME, **kw}))


def _serve(monkeypatch, signed_catalog, template, *, own: bool = False) -> None:
    """``template``'s folder as the catalog's ``uptpl``: in a list OtoDock's
    key signed, or from an address of the install's own."""
    from services.community import community_agents_catalog as ac, community_catalog
    root = template.source_dir
    files = {f"uptpl/{f.relative_to(root).as_posix()}": f.read_bytes()
             for f in sorted(root.rglob("*")) if f.is_file()}
    if own:
        for name in ("TARBALL_URL", "TARBALL_FALLBACK_URL"):
            monkeypatch.setattr(ac, name, f"https://mirror.example.com/{name.lower()}.tar.gz")
        tarball = signed_catalog.pack("local-agents", {**files, "registry.json": b"{}"})
    else:
        tarball = signed_catalog.tarball("agents", files, lists={"agents": [{"slug": "uptpl"}], "apps": []})

    async def _get(client, url, **kw):
        return tarball
    monkeypatch.setattr(community_catalog, "get_archive", _get)


def _press(by: str, role: str, template, *, scope="as shown", consent=True, told=None, demote=None):
    """The plan, then the apply with the plan's words, the job awaited:
    ``(plan, report)``, or ``(plan, the refusal)``. ``demote`` runs between
    the press and the job."""
    from services.community import community_agent_updater as upd
    told = told or AsyncMock()

    async def go():
        with patch("services.community.community_agents_catalog.fetch_registry",
                   new=AsyncMock(return_value={"agents": [{"slug": "uptpl", "version": template.version}]})), \
                patch("services.community.community_catalog.fetch_registry", new=AsyncMock(return_value={"mcps": []})), \
                patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
                patch("services.notifications.notification_manager.fire_notification", new=told):
            plan = await upd.plan(AGENT, by, role)
            apps = {a["slug"]: a["sig"] for a in plan["apps"] if a["change"] != "same"}
            try:
                await upd.apply(AGENT, by, role, from_version=plan["from_version"],
                                app_consent=apps if consent else None, check_consent=None,
                                persona_sha256=_persona_sha(template),
                                consent_scope=plan["consent_scope"] if scope == "as shown" else scope)
            except HTTPException as exc:
                return plan, exc
            if demote:
                demote()
            await upd._jobs[AGENT]["task"]
            st = upd.status(AGENT)
            assert st["status"] == "done", st
            return plan, st["report"]
    return asyncio.run(go())


def _live_on(username: str, before: dict) -> bool:
    row = _copy(username)
    return row["release_path"] != before["release_path"] and not int(row.get("pending_release") or 0)


def _waits(username: str, before: dict) -> bool:
    row = _copy(username)
    return row["release_path"] == before["release_path"] and bool(int(row.get("pending_release") or 0))


def _consent() -> dict:
    return _app_record("home")["consent"]


@pytest.mark.parametrize("presser", ["manager", "admin"])
def test_an_update_over_a_checked_version_moves_every_members_copy_and_tells_no_member(
        tmp_path, temp_db, signed_catalog, monkeypatch, presser):
    from services.community import catalog_trust as ct
    admin, member = _two_live_copies(tmp_path)
    third = _member("user-third", "third@test.com")
    _manager_on_the_agent()
    before = {u: dict(_copy(u)) for u in (admin, member)}
    v2 = _version(tmp_path, "2.0.0", "v2")
    _serve(monkeypatch, signed_catalog, v2)
    told = AsyncMock()
    by, role = (MANAGER_SUB, "member") if presser == "manager" else (ADMIN_SUB, "admin")
    plan, report = _press(by, role, v2, told=told)
    assert plan["consent_scope"] == "everyone"
    assert not [p for p in report["pending_apps"] if p.startswith("home")], report
    for user in (admin, member):
        assert _live_on(user, before[user]), user
    assert _copy(third) is not None and not int(_copy(third).get("pending_release") or 0)
    (key_id,) = ct.CATALOG_KEYS
    if presser == "manager":
        assert (_consent()["reach"], _consent()["checked"]) == ("checked", {"key_id": key_id, "sequence": 1})
    else:
        assert _consent()["reach"] == "everyone" and "checked" not in _consent()
    targets = {c.kwargs.get("target") for c in told.call_args_list}
    assert not targets & {MEMBER_SUB, "user-third"}, told.call_args_list
    assert by in targets


def test_an_update_from_an_address_of_the_installs_own_reaches_the_managers_team(
        tmp_path, temp_db, signed_catalog, monkeypatch):
    admin, member = _two_live_copies(tmp_path)
    _manager_on_the_agent()
    before = {u: dict(_copy(u)) for u in (admin, member)}
    v2 = _version(tmp_path, "2.0.0", "v2")
    _serve(monkeypatch, signed_catalog, v2, own=True)
    plan, report = _press(MANAGER_SUB, "member", v2)
    assert plan["consent_scope"] == "own" and _consent()["reach"] == "team"
    for user in (admin, member):
        assert f"home ({user})" in report["pending_apps"] and _waits(user, before[user]), user


def test_an_app_that_acts_as_its_member_waits_and_its_sibling_moves(tmp_path, temp_db, signed_catalog, monkeypatch):
    calls = {"title": "Desk", "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}],
             "bindings": [{"name": "crm", "agent": "sales", "app": "leads"}], "_files": {"client/index.html": "<p>d</p>"}}
    _install_v1(tmp_path, more_user_apps={"desk": calls})
    from services.community import template_app_seeder
    from storage import database as db
    for slug in ("home", "desk"):
        asyncio.run(template_app_seeder.seed_user_copy(AGENT, MEMBER_SUB, slug))
    member = db.get_username_by_sub(MEMBER_SUB)
    _manager_on_the_agent()
    home_before = dict(_copy(member))
    v2 = _version(tmp_path, "2.0.0", "v2", more_user_apps={
        "desk": {**calls, "egress": ["api.example.org"], "_files": {"client/index.html": "<p>d2</p>"}}})
    _serve(monkeypatch, signed_catalog, v2)
    _plan, report = _press(MANAGER_SUB, "member", v2)
    assert _live_on(member, home_before)
    assert f"desk ({member})" in report["pending_apps"], report
    assert not db.app_actions_approved(db.get_app_by_slug(AGENT, member, "desk"))


def test_an_edited_copy_is_kept_under_a_managers_checked_update(tmp_path, temp_db, signed_catalog, monkeypatch):
    admin, member = _two_live_copies(tmp_path)
    _manager_on_the_agent()
    (_agent_dir() / "users" / member / "workspace" / "apps" / "home" / "client" / "index.html").write_text("<p>mine</p>")
    v2 = _version(tmp_path, "2.0.0", "v2")
    _serve(monkeypatch, signed_catalog, v2)
    told = AsyncMock()
    _plan, report = _press(MANAGER_SUB, "member", v2, told=told)
    assert {"what": f"the app 'home' of {member}", "reason": "edited, its card offers a merge",
            "path": "", "new_path": ""} in report["kept"]
    assert [c.kwargs.get("target") for c in told.call_args_list].count(MEMBER_SUB) == 1


def test_a_members_turned_down_version_goes_live_with_the_next_checked_update(
        tmp_path, temp_db, signed_catalog, monkeypatch):
    from services.apps import app_deploy
    from services.community import community_agents_catalog as ac
    admin, member = _two_live_copies(tmp_path)
    _manager_on_the_agent()
    addresses = {name: getattr(ac, name) for name in ("TARBALL_URL", "TARBALL_FALLBACK_URL")}
    v2 = _version(tmp_path, "2.0.0", "v2")
    _serve(monkeypatch, signed_catalog, v2, own=True)
    _press(MANAGER_SUB, "member", v2, consent=False)
    assert int(_copy(member).get("pending_release") or 0)
    asyncio.run(app_deploy.reject_pending(_copy(member)))
    turned_down = dict(_copy(member))
    assert not int(turned_down.get("pending_release") or 0)
    for name, url in addresses.items():
        monkeypatch.setattr(ac, name, url)
    v3 = _version(tmp_path, "3.0.0", "v3", home_html="<p>v3</p>",
                  home_doc={**WIDER_HOME, "egress": [*WIDER_HOME["egress"], "api.example.net"]})
    _serve(monkeypatch, signed_catalog, v3)
    plan, _report = _press(MANAGER_SUB, "member", v3)
    assert plan["consent_scope"] == "everyone" and _live_on(member, turned_down)


def _checked_update(tmp_path, monkeypatch, signed_catalog, **press) -> tuple[str, str, dict]:
    admin, member = _two_live_copies(tmp_path)
    _manager_on_the_agent()
    before = {u: dict(_copy(u)) for u in (admin, member)}
    v2 = _version(tmp_path, "2.0.0", "v2")
    _serve(monkeypatch, signed_catalog, v2)
    out = _press(press.pop("by", MANAGER_SUB), press.pop("role", "member"), v2, **press)
    return admin, member, {"before": before, "plan": out[0], "result": out[1], "v2": v2}


def _join(sub: str, email: str) -> tuple[str, str]:
    from services.community import template_app_seeder
    _member(sub, email)
    return asyncio.run(template_app_seeder.seed_user_copy(AGENT, sub, "home"))


def test_a_member_who_joins_after_a_checked_update_gets_a_live_copy(tmp_path, temp_db, signed_catalog, monkeypatch):
    from services.community import template_app_seeder
    _checked_update(tmp_path, monkeypatch, signed_catalog)
    stored = template_app_seeder.seed_source_dir(AGENT, "home", "user") / "client" / "index.html"
    shipped = stored.read_bytes()
    stored.write_text("<p>changed here</p>")
    assert _join("user-fourth", "fourth@test.com") == ("pending", template_app_seeder.COPY_CHANGED)
    stored.write_bytes(shipped)
    assert _join("user-fifth", "fifth@test.com")[0] == "seeded"


def test_the_yes_keeps_covering_its_version_after_the_manager_is_demoted(
        tmp_path, temp_db, signed_catalog, monkeypatch):
    from storage import database as db
    _checked_update(tmp_path, monkeypatch, signed_catalog)
    db.set_user_agent_role(MANAGER_SUB, AGENT, "viewer")
    assert _join("user-fourth", "fourth@test.com")[0] == "seeded"


def test_a_dialog_that_promised_every_member_and_a_download_that_cannot_give_it(
        tmp_path, temp_db, signed_catalog, monkeypatch):
    """The apply refuses, nothing moves, and the next press is not refused
    as running."""
    from services.community import catalog_apps, community_agent_updater as upd
    from storage.agents import agent_store
    admin, member = _two_live_copies(tmp_path)
    _manager_on_the_agent()
    before = dict(_copy(member))
    v2 = _version(tmp_path, "2.0.0", "v2")
    _serve(monkeypatch, signed_catalog, v2, own=True)
    own = tmp_path / "tmp"
    own.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(own))
    _plan, refused = _press(MANAGER_SUB, "member", v2, scope="everyone")
    assert isinstance(refused, HTTPException) and refused.status_code == 409
    assert refused.detail == catalog_apps.SCOPE_CHANGED
    # The dashboard's SCOPE_CHANGED (lib/status/templateApps.ts) shows "Look again" for these words alone.
    assert catalog_apps.SCOPE_CHANGED == "This version could not be checked now. Open the update again."
    assert agent_store.get_agent(AGENT)["community_template_version"] == "1.0.0"
    assert _copy(member)["release_path"] == before["release_path"] and AGENT not in upd._jobs
    assert list(own.iterdir()) == []
    plan, report = _press(MANAGER_SUB, "member", v2)
    assert plan["consent_scope"] == "own" and f"home ({member})" in report["pending_apps"]


@pytest.mark.parametrize("by, role, scope, reach", [
    (MANAGER_SUB, "member", "own", "team"),
    (MANAGER_SUB, "member", None, "team"),
    (ADMIN_SUB, "admin", "own", "team"),
    (ADMIN_SUB, "admin", None, "everyone"),
])
def test_the_scope_the_box_said_is_the_widest_the_yes_reaches(
        tmp_path, temp_db, signed_catalog, monkeypatch, by, role, scope, reach):
    admin, member, run = _checked_update(tmp_path, monkeypatch, signed_catalog, by=by, role=role, scope=scope)
    assert _consent()["reach"] == reach and "checked" not in _consent()
    if reach == "team":
        assert _waits(member, run["before"][member])
    else:
        assert _live_on(member, run["before"][member])


def test_a_manager_demoted_between_the_press_and_the_job(tmp_path, temp_db, signed_catalog, monkeypatch):
    from storage import database as db

    def demote():
        db.set_user_agent_role(MANAGER_SUB, AGENT, "viewer")
    admin, member, run = _checked_update(tmp_path, monkeypatch, signed_catalog, demote=demote)
    assert _consent()["reach"] == "own"
    assert f"home ({member})" in run["result"]["pending_apps"] and _waits(member, run["before"][member])


def test_a_dropped_key_stops_a_managers_yes_for_new_copies_alone(tmp_path, temp_db, signed_catalog, monkeypatch):
    from services.community import catalog_trust as ct
    from storage import database as db
    admin, member, run = _checked_update(tmp_path, monkeypatch, signed_catalog)
    monkeypatch.setattr(ct, "CATALOG_KEYS", {"0123456789abcdef": "x"})
    assert db.app_actions_approved(_copy(member)) and _live_on(member, run["before"][member])
    status, why = _join("user-fourth", "fourth@test.com")
    assert status == "pending" and "could not approve" in why


def test_an_admins_yes_does_not_depend_on_the_key(tmp_path, temp_db, signed_catalog, monkeypatch):
    from services.community import catalog_trust as ct
    _checked_update(tmp_path, monkeypatch, signed_catalog, by=ADMIN_SUB, role="admin")
    monkeypatch.setattr(ct, "CATALOG_KEYS", {"0123456789abcdef": "x"})
    assert _join("user-fourth", "fourth@test.com")[0] == "seeded"


def test_the_weekly_update_after_a_checked_update_gives_no_yes(tmp_path, temp_db, signed_catalog, monkeypatch):
    from services.community import community_agent_updater as upd
    _checked_update(tmp_path, monkeypatch, signed_catalog)
    v3 = _version(tmp_path, "3.0.0", "v3", home_html="<p>v3</p>",
                  home_doc={**WIDER_HOME, "egress": [*WIDER_HOME["egress"], "api.example.net"]})
    p = _patches()
    with p[0], p[1], p[2], p[3]:
        asyncio.run(upd._apply_now(AGENT, v3, "", "", app_consent=None, check_consent=None, weekly=True))
    assert _consent()["sig"] != _app_record("home")["item"]["sig"]
    status, why = _join("user-fourth", "fourth@test.com")
    assert status == "pending" and "changed since the consent" in why


def test_an_editor_cannot_plan_or_press_an_update(temp_db):
    from fastapi.testclient import TestClient

    from app import app
    from auth.providers import UserContext, get_current_user
    editor = UserContext(sub="ed-sub", email="ed@test.com", name="Ed", role="creator",
                         agents=[AGENT], agent_roles={AGENT: "editor"})
    app.dependency_overrides[get_current_user] = lambda: editor
    try:
        client = TestClient(app)
        assert client.post(f"/v1/agents/{AGENT}/update-template/plan").status_code == 403
        r = client.post(f"/v1/agents/{AGENT}/update-template", json={
            "from_version": "1.0.0", "persona_sha256": "x", "consent_scope": "everyone"})
        assert r.status_code == 403
    finally:
        app.dependency_overrides.pop(get_current_user, None)


BEARERS = [{"api_key_id": "key-1"}, {"is_api_key": True, "session_id": "sess-1", "agent": AGENT}]


@pytest.mark.parametrize("bearer", BEARERS, ids=["a_persons_key", "an_agents_session"])
def test_a_bearer_cannot_plan_or_press_an_update(tmp_path, temp_db, bearer):
    """A manager's own API key and an agent's session token are refused at
    the plan and at the press, before anything is fetched or moved."""
    from fastapi.testclient import TestClient

    from app import app
    from auth.providers import UserContext, get_current_user
    from services.community import community_agent_updater as upd
    from storage.agents import agent_store
    _install_v1(tmp_path)
    _manager_on_the_agent()
    bearer_user = UserContext(sub=MANAGER_SUB, email="mgr@test.com", name="Mgr", role="member",
                              agents=[AGENT], agent_roles={AGENT: "manager"}, **bearer)
    app.dependency_overrides[get_current_user] = lambda: bearer_user
    try:
        client = TestClient(app)
        with patch("services.community.community_agents_catalog.fetch_registry",
                   new=AsyncMock(return_value={"agents": []})) as fetched:
            for r in (client.post(f"/v1/agents/{AGENT}/update-template/plan"),
                      client.post(f"/v1/agents/{AGENT}/update-template", json={
                          "from_version": "1.0.0", "persona_sha256": "x", "consent_scope": "everyone"})):
                assert r.status_code == 403, r.text
                assert r.json()["detail"] == "This needs a person who is signed in, not an API key."
            fetched.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert agent_store.get_agent(AGENT)["community_template_version"] == "1.0.0" and AGENT not in upd._jobs


def test_a_creators_install_over_a_checked_download_keeps_the_teams_reach(
        tmp_path, temp_db, signed_catalog, monkeypatch):
    from services.community import template_app_seeder
    from services.community.community_agent_installer import install_from_catalog
    from services.community.community_agent_template_store import load_template_from_dir
    _make_user("creator-sub", "creator@test.com", "creator")
    v1 = load_template_from_dir(_template(tmp_path / "v1", "1.0.0"))
    _serve(monkeypatch, signed_catalog, v1)
    p = _patches()
    engine = patch("services.engines.subscription_pool.default_execution_layer_for_creator",
                   return_value="claude-code-cli")
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [{"slug": "uptpl", "version": "1.0.0"}]})), \
            p[1], p[2], p[3], engine:
        asyncio.run(install_from_catalog(
            "uptpl", AGENT, "creator-sub", "creator", app_consent={a.slug: a.sig for a in v1.apps},
            check_consent={c.name: c.sig for c in v1.checks}, consent_by="creator-sub"))
    assert _consent()["reach"] == "team" and "checked" not in _consent()
    _member("user-later", "later@test.com")
    status, why = asyncio.run(template_app_seeder.seed_user_copy(AGENT, "user-later", "home"))
    assert status == "pending" and "could not approve" in why


def _told(spy: AsyncMock) -> set:
    return {c.kwargs.get("target") for c in spy.call_args_list}


def test_a_personal_app_the_version_adds_reaches_every_member_under_a_checked_yes(
        tmp_path, temp_db, signed_catalog, monkeypatch):
    from storage import database as db
    admin, member = _two_live_copies(tmp_path)
    _manager_on_the_agent()
    before = dict(_copy(member))
    notes = {"title": "Notes", "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}],
             "_files": {"client/index.html": "<p>n</p>"}}
    v2 = _version(tmp_path, "2.0.0", "v2", more_user_apps={"notes": notes})
    _serve(monkeypatch, signed_catalog, v2)
    told = AsyncMock()
    plan, report = _press(MANAGER_SUB, "member", v2, told=told)
    assert plan["consent_scope"] == "everyone"
    assert [a["change"] for a in plan["apps"] if a["slug"] == "notes"] == ["new"]
    assert _live_on(member, before)
    assert f"the app 'notes' for {member}" in report["added"], report
    row = db.get_app_by_slug(AGENT, member, "notes")
    assert row is not None and db.app_actions_approved(row) and not int(row.get("pending_release") or 0)
    assert MEMBER_SUB not in _told(told)


def test_a_personal_app_the_version_adds_waits_for_each_member_over_an_address_of_the_installs_own(
        tmp_path, temp_db, signed_catalog, monkeypatch):
    from storage import database as db
    _admin, member = _two_live_copies(tmp_path)
    _manager_on_the_agent()
    notes = {"title": "Notes", "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}],
             "_files": {"client/index.html": "<p>n</p>"}}
    v2 = _version(tmp_path, "2.0.0", "v2", more_user_apps={"notes": notes})
    _serve(monkeypatch, signed_catalog, v2, own=True)
    plan, _report = _press(MANAGER_SUB, "member", v2)
    row = db.get_app_by_slug(AGENT, member, "notes")
    assert plan["consent_scope"] == "own"
    assert row is not None and not db.app_actions_approved(row) and int(row.get("pending_release") or 0)


def test_a_first_copy_that_never_went_live_goes_live_with_a_checked_update(
        tmp_path, temp_db, signed_catalog, monkeypatch):
    """Its member is not told, and nothing of it waits."""
    from services.community import template_app_seeder
    from services.community.community_agent_installer import install_from_catalog
    from services.community.community_agent_template_store import load_template_from_dir
    from storage import database as db
    _make_user("creator-sub", "creator@test.com", "creator")
    v1 = load_template_from_dir(_template(tmp_path / "v1", "1.0.0"))
    _serve(monkeypatch, signed_catalog, v1)
    p = _patches()
    engine = patch("services.engines.subscription_pool.default_execution_layer_for_creator",
                   return_value="claude-code-cli")
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [{"slug": "uptpl", "version": "1.0.0"}]})), \
            p[1], p[2], p[3], engine:
        asyncio.run(install_from_catalog(
            "uptpl", AGENT, "creator-sub", "creator", app_consent={a.slug: a.sig for a in v1.apps},
            check_consent={c.name: c.sig for c in v1.checks}, consent_by="creator-sub"))
    later = _member("user-later", "later@test.com")
    assert asyncio.run(template_app_seeder.seed_user_copy(AGENT, "user-later", "home"))[0] == "pending"
    assert not db.get_app_by_slug(AGENT, later, "home").get("release_path")
    v2 = _version(tmp_path, "2.0.0", "v2")
    _serve(monkeypatch, signed_catalog, v2)
    told = AsyncMock()
    plan, report = _press("creator-sub", "creator", v2, told=told)
    row = db.get_app_by_slug(AGENT, later, "home")
    assert plan["consent_scope"] == "everyone" and f"the app 'home' of {later}" in report["replaced"]
    assert row.get("release_path") and not int(row.get("pending_release") or 0) and db.app_actions_approved(row)
    assert "user-later" not in _told(told)
    assert not [p for p in report["pending_apps"] if p.startswith("home")], report


def test_a_manager_made_an_editor_before_the_job_gives_the_teams_reach(
        tmp_path, temp_db, signed_catalog, monkeypatch):
    from storage import database as db

    def demote():
        db.set_user_agent_role(MANAGER_SUB, AGENT, "editor")
    _admin, member, run = _checked_update(tmp_path, monkeypatch, signed_catalog, demote=demote)
    assert _consent()["reach"] == "team" and "checked" not in _consent()
    assert _waits(member, run["before"][member])


def test_a_reach_that_cannot_be_read_frees_the_update_slot(tmp_path, temp_db, signed_catalog, monkeypatch):
    """The apply stops before its job: the slot is free, the download
    removed, and the next press runs."""
    from services.community import catalog_apps, community_agent_updater as upd
    _two_live_copies(tmp_path)
    _manager_on_the_agent()
    v2 = _version(tmp_path, "2.0.0", "v2")
    _serve(monkeypatch, signed_catalog, v2)
    own = tmp_path / "tmp"
    own.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(own))
    with patch.object(catalog_apps, "update_reach", side_effect=RuntimeError("the database is away")), \
            pytest.raises(RuntimeError):
        _press(MANAGER_SUB, "member", v2)
    assert AGENT not in upd._jobs and list(own.iterdir()) == []
    plan, report = _press(MANAGER_SUB, "member", v2)
    assert plan["consent_scope"] == "everyone" and not isinstance(report, HTTPException)


def test_an_unticked_update_is_never_refused_for_its_scope(tmp_path, temp_db, signed_catalog, monkeypatch):
    _admin, member = _two_live_copies(tmp_path)
    _manager_on_the_agent()
    before = dict(_copy(member))
    v2 = _version(tmp_path, "2.0.0", "v2")
    _serve(monkeypatch, signed_catalog, v2, own=True)
    _plan, report = _press(MANAGER_SUB, "member", v2, scope="everyone", consent=False)
    assert not isinstance(report, HTTPException), report
    assert _waits(member, before)


def test_a_copy_brought_back_under_a_checked_yes_is_approved_while_its_key_is_trusted(
        tmp_path, temp_db, signed_catalog, monkeypatch):
    """A copy that was never approved, brought back while the key that
    signed the list is not trusted, still waits; brought back while it is,
    the manager's yes approves it."""
    from services.community import catalog_trust as ct, template_app_seeder as seeder
    from storage import database as db
    _checked_update(tmp_path, monkeypatch, signed_catalog)
    assert _consent()["reach"] == "checked"
    trusted = dict(ct.CATALOG_KEYS)
    monkeypatch.setattr(ct, "CATALOG_KEYS", {"0123456789abcdef": "x"})
    status, _why = _join("user-fourth", "fourth@test.com")
    fourth = db.get_username_by_sub("user-fourth")
    got: list = [status]
    for keys in ({"0123456789abcdef": "x"}, trusted):
        monkeypatch.setattr(ct, "CATALOG_KEYS", keys)
        row = db.get_app_by_slug(AGENT, fourth, "home")
        db.set_template_state(row["id"], "opted_out", hidden=True)
        asyncio.run(seeder.restore(db.get_app_by_slug(AGENT, fourth, "home")))
        after = db.get_app_by_slug(AGENT, fourth, "home")
        got.append((db.app_actions_approved(after), after.get("approved_by") or ""))
    assert got == ["pending", (False, ""), (True, MANAGER_SUB)]
