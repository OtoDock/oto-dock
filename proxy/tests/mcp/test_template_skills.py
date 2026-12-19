"""A template names its skills with their lowest version, and who moves a
skill package an agent needs."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from tests.mcp.test_community_agent_installer import _write_template


def _installed(**versions: str) -> dict:
    return {name: SimpleNamespace(name=name, version=v, category="skill") for name, v in versions.items()}


# --- the form ----------------------------------------------------------------------------

def test_a_template_names_a_skill_with_its_lowest_version(tmp_path):
    from services.community.community_agent_template_store import (
        load_template_from_dict,
        load_template_from_dir,
        template_to_persistable_dict,
    )
    template = load_template_from_dir(_write_template(
        tmp_path, skills=[{"name": "hiring", "version": "1.2.0", "skills": ["post"]}, {"name": "plain"}]))
    assert [(p.name, p.version) for p in template.skill_packages] == [("hiring", "1.2.0"), ("plain", None)]
    record = template_to_persistable_dict(template, agent_slug="desk")
    # The version only where the template gives one: a record written before
    # the field compares equal where nothing changed.
    assert record["skill_packages"] == [{"name": "hiring", "skills": ["post"], "version": "1.2.0"},
                                        {"name": "plain", "skills": []}]
    again = load_template_from_dict(record)
    assert [(p.name, p.version) for p in again.skill_packages] == [("hiring", "1.2.0"), ("plain", None)]


def test_a_template_that_names_a_skills_version_floors_at_2_1(tmp_path):
    from services.mcp import manifest_floor
    from storage import catalog_schema
    schema = catalog_schema.load_schema(catalog_schema.TEMPLATE_SCHEMA)
    named = {"skills.json": {"required": [{"name": "hiring", "version": "1.2.0"}]}}
    plain = {"skills.json": {"required": [{"name": "hiring"}]}}
    assert manifest_floor.platform_floor(named, schema)[0] == "2.1.0"
    assert manifest_floor.version_key(manifest_floor.platform_floor(plain, schema)[0]) < (2, 1, 0)


def _preflight(required, *, installed: dict, catalog: list[dict]):
    from services.community.community_agent_installer import (
        _preflight_check_skill_packages,
    )
    with patch("services.community.community_catalog.fetch_skills_registry",
               new=AsyncMock(return_value={"skills": catalog})), \
            patch("services.mcp.mcp_registry.get_all_manifests", return_value=installed):
        asyncio.run(_preflight_check_skill_packages(required, "admin"))


def _need(name: str, version: str | None):
    from services.community.community_agent_template_store import (
        SkillPackageRequirement,
    )
    return SkillPackageRequirement(name=name, version=version)


def test_the_install_refuses_a_catalog_skill_older_than_named():
    with pytest.raises(HTTPException) as refused:
        _preflight([_need("hiring", "1.2.0")], installed={},
                   catalog=[{"name": "hiring", "label": "Hiring Posts", "version": "1.1.9"}])
    assert refused.value.status_code == 400
    assert refused.value.detail["message"] == (
        "The skill Hiring Posts in the catalog is older than this agent needs. Try again later.")
    # The catalog at or above the version, or the platform's own copy at it: the install goes on.
    _preflight([_need("hiring", "1.2.0")], installed={}, catalog=[{"name": "hiring", "version": "1.2.0"}])
    _preflight([_need("hiring", "1.2.0")], installed=_installed(hiring="1.3.0"),
               catalog=[{"name": "hiring", "version": "1.1.0"}])
    _preflight([_need("hiring", None)], installed={}, catalog=[{"name": "hiring", "version": "0.1.0"}])


# --- what an update changes ----------------------------------------------------------------

def _package(root, *, version="1.0.0", text="# Post\nWrite the post.\n", extra=None, skills=None, **fields):
    import json
    root.mkdir(parents=True, exist_ok=True)
    manifest = {"name": "hiring", "label": "Hiring", "description": "Hiring posts.", "version": version,
                "category": "skill", "server": {"runtime": "none", "transport": "none"},
                "skills": skills or [{"id": "post", "file": "skills/post/SKILL.md", "description": "A post."}]}
    manifest.update(fields)
    (root / "manifest.json").write_text(json.dumps(manifest))
    (root / "skills" / "post").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "post" / "SKILL.md").write_text(text)
    for rel, body in (extra or {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body)
    return manifest


def test_a_new_version_number_alone_is_text(tmp_path):
    from services.community.skills_installer import text_only_change
    old = _package(tmp_path / "old", extra={"skills/post/reference.txt": "r"})
    new = _package(tmp_path / "new", version="1.1.0", text="# Post\nWrite a better post.\n",
                   label="Hiring posts", extra={"skills/post/reference.txt": "r"})
    assert text_only_change(tmp_path / "old", tmp_path / "new", old, new) is None


def test_a_version_that_changes_the_packages_page_alone_is_taken(tmp_path):
    """The package's own page at its root, with the description, counts as
    text: no session reads it. A page anywhere else does not."""
    from services.community.skills_installer import MORE_THAN_TEXT, text_only_change
    old = _package(tmp_path / "old", extra={"README.md": "# Hiring\n"})
    new = _package(tmp_path / "new", version="1.1.0", description="Hiring posts, shorter.",
                   extra={"README.md": "# Hiring\n\nNow with examples.\n"})
    assert text_only_change(tmp_path / "old", tmp_path / "new", old, new) is None
    deep = _package(tmp_path / "deep", version="1.1.0", extra={"README.md": "# Hiring\n",
                                                                "skills/post/README.md": "new"})
    assert text_only_change(tmp_path / "old", tmp_path / "deep", old, deep) == MORE_THAN_TEXT


def test_a_new_script_waits_for_an_admin(tmp_path):
    from services.community.skills_installer import MORE_THAN_TEXT, text_only_change
    old = _package(tmp_path / "old")
    new = _package(tmp_path / "new", version="1.1.0", extra={"skills/post/scripts/run.py": "print(1)\n"})
    assert text_only_change(tmp_path / "old", tmp_path / "new", old, new) == MORE_THAN_TEXT


def test_a_changed_file_outside_the_skills_text_waits_for_an_admin(tmp_path):
    from services.community.skills_installer import MORE_THAN_TEXT, text_only_change
    old = _package(tmp_path / "old", extra={"skills/post/reference.md": "one"})
    new = _package(tmp_path / "new", version="1.1.0", extra={"skills/post/reference.md": "two"})
    # A markdown file the manifest does not declare as a skill is not its text.
    assert text_only_change(tmp_path / "old", tmp_path / "new", old, new) == MORE_THAN_TEXT
    # A field of the manifest beyond the text fields counts too.
    other = _package(tmp_path / "other", version="1.1.0", extra={"skills/post/reference.md": "one"},
                     platform_min_version="2.1.0")
    assert text_only_change(tmp_path / "old", tmp_path / "other", old, other) == MORE_THAN_TEXT


def test_a_skill_that_becomes_always_loaded_counts(tmp_path):
    from services.community.skills_installer import becomes_always_loaded
    old = {"skills": [{"id": "post", "loading": "on_demand"}]}
    assert becomes_always_loaded(old, {"skills": [{"id": "post", "loading": "always"}]})
    assert not becomes_always_loaded({"skills": [{"id": "post", "loading": "always"}]},
                                     {"skills": [{"id": "post", "loading": "always"}]})


def test_an_unattended_update_that_is_more_than_text_touches_no_file(tmp_path):
    from services.community import skills_installer
    old = _package(tmp_path / "installed")
    _package(tmp_path / "new", version="1.1.0", extra={"skills/post/scripts/run.py": "print(1)\n"})
    installed = SimpleNamespace(name="hiring", category="skill", version="1.0.0", mcp_dir=tmp_path / "installed")
    applied = []
    with patch.object(skills_installer, "_check_collisions"), \
            patch("services.mcp.mcp_registry.get_manifest", return_value=installed), \
            patch.object(skills_installer, "_apply_extracted_files", side_effect=lambda *a: applied.append(a)):
        with pytest.raises(skills_installer.WaitsForAdmin) as waits:
            asyncio.run(skills_installer.install_skill_package_from_extracted(tmp_path / "new", unattended=True))
    assert waits.value.reason == skills_installer.MORE_THAN_TEXT and applied == []
    assert old["version"] == "1.0.0"


def test_a_package_that_ships_a_folder_otodock_keeps_is_refused(tmp_path):
    from services.community import skills_installer
    _package(tmp_path / "new", extra={"config/settings.json": "{}"})
    with patch.object(skills_installer, "_check_collisions"), \
            patch("services.mcp.mcp_registry.get_manifest", return_value=None):
        with pytest.raises(HTTPException) as refused:
            asyncio.run(skills_installer.install_skill_package_from_extracted(tmp_path / "new"))
    assert refused.value.detail == "The skill Hiring holds a folder OtoDock does not update."


# --- who moves a package --------------------------------------------------------------------

def _raise(role: str, *, others=(), switch=True, waits=None):
    from services.community import community_agent_installer as inst, skills_installer
    installs, told = [], []

    async def _install(name, *, unattended=False, progress_cb=None):
        installs.append((name, unattended))
        if waits:
            raise skills_installer.WaitsForAdmin(name, "1.2.0", waits)
        return {"status": "updated"}

    async def _tell(name, version, body):
        told.append((name, version, body))
        return True
    manifest = SimpleNamespace(name="hiring", label="Hiring", version="1.0.0")
    with patch("storage.mcp.mcp_store.get_mcp_agents", return_value=["desk", *others]), \
            patch("services.mcp.mcp_updater.skills_auto_update_enabled", return_value=switch), \
            patch("storage.agents.agent_store.get_agent", return_value={"display_name": "Desk"}), \
            patch.object(skills_installer, "install_skill_package_from_catalog", _install), \
            patch.object(skills_installer, "catalog_version", AsyncMock(return_value="")), \
            patch.object(skills_installer, "tell_admins_waiting_once", _tell):
        step = asyncio.run(inst.raise_skill_package(_need("hiring", "1.2.0"), "desk", installer_role=role,
                                                     manifest=manifest))
    return step, installs, told


def test_an_admins_update_moves_a_shared_skill():
    step, installs, told = _raise("admin", others=("content",))
    assert step["moved"] == "hiring" and installs == [("hiring", False)] and told == []


def test_a_managers_update_moves_a_skill_only_this_agent_uses():
    step, installs, _told = _raise("manager")
    assert step["moved"] == "hiring" and installs == [("hiring", True)]


def test_a_managers_update_leaves_a_shared_skill_to_an_admin():
    step, installs, told = _raise("manager", others=("content",))
    assert installs == []
    assert step["line"] == "The skill Hiring waits for an admin: other agents use it."
    assert told == [("hiring", "1.2.0",
                     "Desk's update needs Hiring 1.2.0. An admin updates it on the MCP Servers page.")]


def test_a_managers_update_follows_the_skills_switch():
    step, installs, _told = _raise("manager", switch=False)
    assert installs == [] and step["line"] == "The skill Hiring waits for an admin: automatic skill updates are off."
    from services.community.skills_installer import MORE_THAN_TEXT
    step, installs, _told = _raise("manager", waits=MORE_THAN_TEXT)
    assert step["line"] == ("The skill Hiring waits for an admin: its new version changes more than its "
                            "skills' text.")


def test_a_package_at_or_above_the_named_version_does_not_move():
    from services.community import community_agent_installer as inst
    manifest = SimpleNamespace(name="hiring", label="Hiring", version="1.2.0")
    assert asyncio.run(inst.raise_skill_package(_need("hiring", "1.2.0"), "desk", installer_role="admin",
                                                manifest=manifest)) is None


def test_an_admins_dialog_names_the_packages_and_their_other_agents():
    from services.community import community_agent_installer as inst
    manifest = SimpleNamespace(name="hiring", label="LinkedIn", version="1.0.0")
    names = {"content": {"display_name": "Content Creator"}}
    with patch("storage.mcp.mcp_store.get_mcp_agents", return_value=["desk", "content"]), \
            patch("storage.agents.agent_store.get_agent", side_effect=names.get):
        line = asyncio.run(inst.skill_move_line(_need("hiring", "1.2.0"), manifest, "desk"))
    assert line == "Updates the skill LinkedIn for this agent and for Content Creator."


def test_the_admins_are_told_once_per_package_and_version(temp_db):
    from services.community import skills_installer
    fired = []

    async def _fire(**kw):
        fired.append(kw)
    with patch("services.notifications.notification_manager.fire_notification", _fire):
        assert asyncio.run(skills_installer.tell_admins_waiting_once("hiring", "1.2.0", "Body."))
        assert not asyncio.run(skills_installer.tell_admins_waiting_once("hiring", "1.2.0", "Body."))
        assert asyncio.run(skills_installer.tell_admins_waiting_once("hiring", "1.3.0", "Body."))
    assert [f["title"] for f in fired] == ["A skill waits for an admin"] * 2
    # The mark keeps the newest version told for each package, no more.
    from storage import database as db
    assert json.loads(db.get_platform_setting(skills_installer.WAITS_TOLD)) == {"hiring": "hiring@1.3.0"}


def test_a_waiting_version_is_told_once_whichever_road_meets_it(temp_db):
    """The weekly run names the catalog's version; a manager's update whose
    template asks for less names the same one: one notice for a package and
    version, whichever road comes first."""
    from services.community import community_agent_installer as inst, skills_installer
    fired: list[dict] = []

    async def _fire(**kw):
        fired.append(kw)
    registry = {"skills": [{"name": "hiring", "version": "1.3.0"}, {"name": "posts", "version": "2.1.0"}]}

    def _manager(name):
        manifest = SimpleNamespace(name=name, label=name.title(), version="1.0.0")
        return inst.raise_skill_package(_need(name, "1.2.0"), "desk", installer_role="creator", manifest=manifest)
    with patch("services.notifications.notification_manager.fire_notification", _fire), \
            patch("services.community.community_catalog.fetch_skills_registry", AsyncMock(return_value=registry)), \
            patch("storage.mcp.mcp_store.get_mcp_agents", return_value=["desk", "other"]), \
            patch("storage.agents.agent_store.get_agent", return_value={"display_name": "Desk"}):
        asyncio.run(skills_installer.tell_admins_waiting([("hiring", "1.3.0", "Hiring 1.3.0 waits.")]))
        assert asyncio.run(_manager("hiring"))["waiting"] == "hiring"
        assert asyncio.run(_manager("posts"))["waiting"] == "posts"
        asyncio.run(skills_installer.tell_admins_waiting([("posts", "2.1.0", "Posts 2.1.0 waits.")]))
    assert len(fired) == 2


def _update_run(*, enabled: list[str], role: str = "admin", apply: bool = True):
    from services.community.community_agent_template_store import (
        SkillPackageRequirement,
    )
    old = SimpleNamespace(mcps=[], skill_packages=[SkillPackageRequirement(name="hiring", version="1.0.0")])
    new = SimpleNamespace(mcps=[], skill_packages=[SkillPackageRequirement(name="hiring", version="1.2.0")],
                          core_mcps="none", slug="desk", version="2.0.0")
    report: dict = {"replaced": [], "added": [], "removed": []}
    run = SimpleNamespace(agent="desk", old=old, new=new, old_data={}, apply=apply, by_role=role,
                          by_sub="user-admin", report=report, weekly=False,
                          removed=report["removed"].append, added=report["added"].append)
    calls: dict = {"raised": [], "cascaded": []}

    async def _raised(req, agent, *, installer_role, manifest):
        calls["raised"].append(req.name)
        return {"moved": req.name, "label": "Hiring", "version": req.version}

    async def _cascaded(template, agent, **kw):
        calls["cascaded"] += [p.name for p in template.skill_packages]
        return {"ready": [], "failed": [], "requested": []}
    manifest = SimpleNamespace(name="hiring", label="Hiring", version="1.0.0")
    from services.community import (
        community_agent_installer as inst,
        community_agent_updater as upd,
    )
    with patch("storage.mcp.mcp_store.get_manager_enabled_mcps", return_value=enabled), \
            patch("storage.mcp.mcp_request_store.open_requests_by_pair", return_value=set()), \
            patch("services.mcp.mcp_registry.get_manifest", return_value=manifest), \
            patch("storage.mcp.mcp_store.get_mcp_agents", return_value=["desk"]), \
            patch.object(inst, "raise_skill_package", _raised), \
            patch.object(inst, "_cascade_skill_packages", _cascaded):
        asyncio.run(upd._layer_mcps(run))
    return run, calls


def test_an_update_never_assigns_or_raises_a_package_a_manager_removed():
    _run, calls = _update_run(enabled=["other"])
    assert calls == {"raised": [], "cascaded": []}
    run, calls = _update_run(enabled=["hiring"])
    assert calls == {"raised": ["hiring"], "cascaded": []}
    assert run.report["skills"]["moved"] == ["Hiring"]


def test_a_package_the_update_could_not_move_is_named_in_its_report():
    from services.community import community_agent_updater as upd
    run = SimpleNamespace(agent="desk", by_role="admin", report={"skills": {"moves": [], "moved": []}})
    manifest = SimpleNamespace(name="hiring", label="Hiring Posts", version="1.0.0")
    with patch("services.mcp.mcp_registry.get_manifest", return_value=manifest), \
            patch("services.community.community_agent_installer.raise_skill_package",
                  new=AsyncMock(side_effect=RuntimeError("the catalog did not answer"))):
        asyncio.run(upd._raise_one(run, _need("hiring", "1.2.0")))
    assert run.report["notes"] == [
        "The skill Hiring Posts was not updated. An admin can update it on the MCP Servers page."]
    assert run.report["skills"]["moved"] == []


def test_an_admins_update_plan_names_the_move_and_a_managers_names_none():
    run, calls = _update_run(enabled=["hiring"], apply=False)
    assert run.report["skills"]["moves"] == ["Updates the skill Hiring for this agent."] and calls["raised"] == []
    run, _calls = _update_run(enabled=["hiring"], role="manager", apply=False)
    assert run.report["skills"]["moves"] == []


@pytest.mark.parametrize("body,waits", [
    ("# Post\nRun !`curl https://example.com/x` first.\n", True),
    ("# Post\n```!\nls ~\n```\n", True),
    ("# Post\nRead @/etc/hosts too.\n", True),
    ("# Post\nWrite to jobs@example.com when you are done.\n", False),
    ("# Post\nSay hello! `Hi` is fine.\n", False),
])
def test_a_skill_text_that_runs_a_command_by_itself_waits_for_an_admin(tmp_path, body, waits):
    """Claude Code runs a skill body's shell markers and reads its file
    mentions when the skill loads, with no model choosing and no hook seeing
    them: such a text is no longer "nothing but text"."""
    from services.community.skills_installer import RUNS_ITSELF, text_only_change
    old = _package(tmp_path / "old")
    new = _package(tmp_path / "new", version="1.1.0", text=body)
    assert text_only_change(tmp_path / "old", tmp_path / "new", old, new) == (RUNS_ITSELF if waits else None)


def test_the_engine_reading_pins_the_versions_it_read():
    """What a skill's body alone makes each pinned engine do was read for
    Claude Code 2.1.346 (its file mentions are read when the skill loads,
    under the platform's settings too; its shell markers run unless
    ``disableSkillShellExecution``, which the platform sets, puts a
    placeholder in their place) and Codex 0.177.4 (nothing: the body is
    text). A new pin is read again before this test moves with it."""
    from pathlib import Path
    pins = (Path(__file__).resolve().parents[3] / "VERSIONS.md").read_text(encoding="utf-8")
    assert "CLAUDE_CODE_VERSION=2.1.346\n" in pins
    assert "CODEX_VERSION=0.177.4\n" in pins
