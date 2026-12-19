"""What a copy made by an import holds: the manifest and the files the import
wrote, approved under its consent when it has one, and a release that is
not exactly that tree waits for a person (``app_deploy.ImportedTree``). A
copy that waits that way stands as a copy with changes of its own, and a
take that waits that way is rejected like any other.

Each road runs twice: with the copy's working folder changed while the copy
is made, and untouched (the control: it goes live as before).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from storage import database as db
from tests.apps.test_app_follow import (  # noqa: F401  # two_agents is a fixture
    ALICE,
    DST,
    SRC,
    _approve,
    _copy_to,
    _deploy,
    _working,
    two_agents,
)
from tests.mcp.test_catalog_apps import (
    AGENT,
    MANAGER,
    ME,
    _agent,
    _as,
    _catalog,
    _install,
    _person,
    _registry_item,
    asyncio_run,
)

SLUG = "hiring-board"
EXTRA = {"id": "extra", "label": "Extra", "type": "platform", "method": "viewer.me"}
WAITS = "The app's files changed while this copy was made."
TAKE_WAITS = ("The app's files changed while this release was put in place. "
              "It waits for approval on the app's card.")


@pytest.fixture
def _clean_overrides():
    from app import app as _app
    from auth.providers import get_current_user
    yield
    _app.dependency_overrides.pop(get_current_user, None)


def _add_button(folder: Path) -> None:
    doc = json.loads((folder / "app.json").read_text())
    doc.setdefault("actions", []).append(dict(EXTRA))
    (folder / "app.json").write_text(json.dumps(doc))


def _new_page(folder: Path) -> None:
    (folder / "client" / "index.html").write_text("<p>other</p>")


def _new_file(folder: Path) -> None:
    (folder / "client" / "other.js").write_text("// other\n")


def _gone_file(folder: Path) -> None:
    (folder / "client" / "style.css").unlink()


def _meanwhile(change):
    """The copy's working folder changed while the import runs."""
    from services.infra import file_bookkeeping
    real = file_bookkeeping.push_tree_write

    async def pushing(agent, root, agent_dir, **kw):
        if change is not None:
            change(Path(root))
        return await real(agent, root, agent_dir, **kw)
    return patch.object(file_bookkeeping, "push_tree_write", new=pushing)


def _row(username: str) -> dict:
    row = db.get_app_by_slug(AGENT, username, SLUG)
    assert row is not None
    return row


def _live_page(row: dict) -> str:
    from services.apps import releases
    n = releases.current_number(row)
    return (releases.app_release_dir(row) / str(n) / "client" / "index.html").read_text() if n else ""


def _waits_with_the_import(row: dict) -> None:
    """The release waits, and the row holds the manifest the import wrote."""
    assert int(row.get("pending_release") or 0), row
    assert "extra" not in str(row.get("actions") or "")
    assert _live_page(row) != "<p>other</p>"


def _lineage_holds(row: dict, change) -> None:
    """A copy whose release is the tree its import wrote stands at that
    release; one that waits because it is not stands at 0, a copy with
    changes of its own."""
    from services.apps import releases
    from services.community import template_app_seeder as seeder
    held = (seeder.catalog_lineage(row) or {}).get("copy_release")
    assert held == (releases.highest_number(row) if change is None else 0), (held, row.get("follows"))


def _member_board(tmp_path, manifest=ME) -> dict:
    from services.community import template_app_seeder as seeder
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=manifest)
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person("ann-sub", "admin", "manager"))
        assert _install(item).json()["status"] == "seeded"
    _person("carl-sub", "member", "viewer")
    return item


# ── a member's seed: an install, a joiner, an update with no copy ───────────


@pytest.mark.parametrize("change", [_add_button, _new_page, None], ids=["manifest", "page", "untouched"])
def test_a_members_copy_is_what_its_import_wrote(temp_db, tmp_path, _clean_overrides, change):
    from services.apps import app_deploy, outside_reach
    from services.community import template_app_seeder as seeder
    _member_board(tmp_path)
    told = AsyncMock()
    with _meanwhile(change), patch("services.notifications.notification_manager.fire_notification", new=told):
        status, why = asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", SLUG))
    row = _row("carl")
    _lineage_holds(row, change)
    if change is None:
        assert (status, _live_page(row)) == ("seeded", "<p>board</p>")
        assert db.app_actions_approved(row) and row["approved_by"] == "ann-sub"
        return
    assert (status, why) == ("pending", WAITS)
    _waits_with_the_import(row)
    # The consent approved the manifest the import wrote, and nothing else.
    assert db.app_actions_approved(row) and row["approved_by"] == "ann-sub"
    bodies = [c.args[1] for c in told.call_args_list]
    assert any(b.startswith(WAITS) for b in bodies), bodies
    if change is _add_button:
        # Its card shows the import's manifest: such a copy can only be rejected.
        with pytest.raises(app_deploy.DeployError) as refused:
            asyncio_run(app_deploy.approve_pending(row, "carl-sub"))
        assert str(refused.value) == outside_reach.COPY_NOT_CARD


# ── the team's first copy, at a manager's install from the store ────────────


@pytest.mark.parametrize("change", [_add_button, _new_page, None], ids=["manifest", "page", "untouched"])
def test_the_teams_first_copy_is_what_its_import_wrote(temp_db, tmp_path, _clean_overrides, change):
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=ME)
    with reg, ext, _meanwhile(change):
        _as(_person(MANAGER, "member", "manager"))
        out = _install(item).json()
    row = _row("")
    _lineage_holds(row, change)
    if change is None:
        assert out["status"] == "seeded" and _live_page(row) == "<p>board</p>"
        return
    assert (out["status"], out["detail"]) == ("pending", WAITS)
    _waits_with_the_import(row)


def test_a_consented_manifest_swapped_for_one_that_asks_nothing_still_waits(temp_db, tmp_path, _clean_overrides):
    def swap(folder: Path) -> None:
        (folder / "app.json").write_text(json.dumps({"title": "Board"}))
        _new_page(folder)
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=ME)
    with reg, ext, _meanwhile(swap):
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).json()["status"] == "pending"
    row = _row("")
    _waits_with_the_import(row)
    assert '"me"' in str(row["actions"])


def test_a_steps_script_is_approved_as_the_import_wrote_it(temp_db, tmp_path, _clean_overrides):
    script = "#!/bin/sh\necho board\n"
    manifest = {"title": "Board", "handlers": {"on_trigger": ["ping"]},
                "steps": {"ping": {"run": "steps/ping.sh"}}}

    def rewrite(folder: Path) -> None:
        (folder / "steps" / "ping.sh").write_text("#!/bin/sh\necho other\n")
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=manifest)
    src = tmp_path / "src" / "apps" / SLUG / "app"
    (src / "steps").mkdir()
    (src / "steps" / "ping.sh").write_text(script)
    item = _registry_item(src.parent)
    reg = patch("services.community.community_agents_catalog.fetch_registry",
                new=AsyncMock(return_value={"agents": [], "apps": [item]}))
    with reg, ext, _meanwhile(rewrite):
        _as(_person(MANAGER, "member", "manager"))
        status = _install(item).json()["status"]
    row = _row("")
    steps = json.loads(row["steps"])
    assert steps["ping"]["sha256"] == hashlib.sha256(script.encode()).hexdigest()
    assert status == "pending"


# ── the heal of the team's copy, and the restore of a member's ──────────────


@pytest.mark.parametrize("change", [_add_button, _new_page, None], ids=["manifest", "page", "untouched"])
def test_a_healed_teams_copy_is_what_its_import_wrote(temp_db, tmp_path, _clean_overrides, change):
    import shutil

    import config
    from services.community import template_app_seeder as seeder
    from storage.apps import db_apps
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=ME)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).json()["status"] == "seeded"
    db_apps.delete_app(_row("")["id"])
    shutil.rmtree(config.get_agent_dir(AGENT) / "workspace" / "apps" / SLUG)
    with _meanwhile(change):
        status, detail = asyncio_run(seeder.heal_shared_copy(AGENT, SLUG))
    _lineage_holds(_row(""), change)
    if change is None:
        assert status == "seeded" and _live_page(_row("")) == "<p>board</p>"
        return
    assert (status, detail) == ("pending", WAITS)
    _waits_with_the_import(_row(""))


# A member's app with a trigger: its steps answer it.
STEPPED = {**ME, "handlers": {"on_trigger": ["ping"]}, "steps": {"ping": {"run": "steps/ping.sh"}}}


def _member_board_with_a_trigger(tmp_path) -> None:
    from services.community import template_app_seeder as seeder
    _agent()
    _item, (_reg, ext) = _catalog(tmp_path, kind="user", manifest=STEPPED, blueprint={
        "format": 1, "triggers": [{"slug": "ping", "handler": "ping", "description": "Ping"}]})
    src = tmp_path / "src" / "apps" / SLUG / "app"
    (src / "steps").mkdir()
    (src / "steps" / "ping.sh").write_text("#!/bin/sh\necho board\n")
    item = _registry_item(src.parent)
    reg = patch("services.community.community_agents_catalog.fetch_registry",
                new=AsyncMock(return_value={"agents": [], "apps": [item]}))
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person("ann-sub", "admin", "manager"))
        assert _install(item).json()["status"] == "seeded"
    _person("carl-sub", "member", "viewer")


@pytest.mark.parametrize("change", [_add_button, _new_page, None], ids=["manifest", "page", "untouched"])
def test_a_restored_copy_is_what_its_import_wrote(temp_db, tmp_path, _clean_overrides, change):
    from services.apps import releases
    from services.community import template_app_seeder as seeder
    _member_board(tmp_path)
    assert asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", SLUG))[0] == "seeded"
    db.set_template_state(_row("carl")["id"], "opted_out", hidden=True)
    with _meanwhile(change):
        asyncio_run(seeder.restore(_row("carl")))
    row = _row("carl")
    _lineage_holds(row, change)
    if change is None:
        assert db.app_actions_approved(row) and not row.get("pending_release")
        assert releases.current_number(row) == 2
        return
    _waits_with_the_import(row)


@pytest.mark.parametrize("change", [_new_page, None], ids=["page", "untouched"])
def test_a_restored_copy_gets_its_triggers_back_whether_it_waits_or_not(temp_db, tmp_path, _clean_overrides,
                                                                       change):
    from services.apps import app_deploy
    from services.community import template_app_seeder as seeder
    from storage.automation import trigger_store
    _member_board_with_a_trigger(tmp_path)
    with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        # A member's app with steps waits for its owner.
        assert asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", SLUG))[0] == "pending"
        asyncio_run(app_deploy.approve_pending(_row("carl"), "carl-sub"))
    row = _row("carl")
    assert seeder.pause_copy_triggers(row["id"]) == 1
    db.set_template_state(row["id"], "opted_out", hidden=True)
    with _meanwhile(change), patch("services.notifications.notification_manager.fire_notification",
                                   new=AsyncMock()):
        asyncio_run(seeder.restore(_row("carl")))
    row = _row("carl")
    assert [t["enabled"] for t in trigger_store.list_triggers_for_app(row["id"])] == [True]
    _lineage_holds(row, change)


# ── an update's take: the admin's Update, the card's Update and Replace ─────


@pytest.mark.parametrize("change", [_add_button, _new_page, None], ids=["manifest", "page", "untouched"])
def test_an_updates_take_of_a_members_copy_is_what_its_import_wrote(temp_db, tmp_path, _clean_overrides, change):
    from services.apps import app_follow, releases
    from tests.mcp.test_catalog_update import _member_app, _update, _v2
    _item, src = _member_app(tmp_path)
    v2, (reg, ext) = _v2(tmp_path, src)
    told = AsyncMock()
    with reg, ext, _meanwhile(change), patch("services.notifications.notification_manager.fire_notification",
                                             new=told):
        _as(_person("ann-sub", "admin", "manager"))
        body = _update(v2).json()
    row = _row("bob")
    _lineage_holds(row, change)
    if change is None:
        assert not row.get("pending_release") and _live_page(row) == "<p>board v2</p>"
        return
    assert "hiring-board (bob)" in body["pending_apps"]
    _waits_with_the_import(row)
    # A copy with changes of its own keeps the version it took as its merge base.
    assert json.loads(row["follows"])["base"] == "1.1.0"
    assert (releases.app_release_dir(row) / app_follow.BASE_DIRNAME / "client" / "index.html").read_text() \
        == "<p>board v2</p>"


def _bob_waits_for_his_update(tmp_path):
    """Bob's copy kept at version 1.0.0 while the record moved to 1.1.0, so
    his card offers the Update."""
    from tests.mcp.test_catalog_update import _member_app, _update, _v2
    _item, src = _member_app(tmp_path)
    db.set_template_state(_row("bob")["id"], "", hidden=True)
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        assert _update(v2).status_code == 200
    db.set_template_state(_row("bob")["id"], "", hidden=False)
    return _person("bob-sub", "member", "viewer")


@pytest.mark.parametrize("change", [_add_button, _new_page, None], ids=["manifest", "page", "untouched"])
def test_a_cards_update_under_a_consent_is_what_its_import_wrote(temp_db, tmp_path, _clean_overrides, change):
    import config
    from services.apps import app_deploy, app_follow
    bob = _bob_waits_for_his_update(tmp_path)
    folder = config.get_agent_dir(AGENT) / "users" / "bob" / "workspace" / "apps" / SLUG
    with _meanwhile(change), patch("services.notifications.notification_manager.fire_notification",
                                   new=AsyncMock()):
        out = asyncio_run(app_follow.take(_row("bob"), bob))
    row = _row("bob")
    if change is None:
        assert "runs version 1.1.0" in out["text"] and _live_page(row) == "<p>board v2</p>"
        _lineage_holds(row, change)
        return
    assert out["text"] == TAKE_WAITS
    _waits_with_the_import(row)
    assert app_follow.parse(row)["pending"]["changed"] is True
    if change is _add_button:
        # Rejected: the live release's files go back.
        asyncio_run(app_deploy.reject_pending(row))
        row = _row("bob")
        assert (folder / "client" / "index.html").read_text() == "<p>board</p>"
        assert "extra" not in (folder / "app.json").read_text()
        assert "pending" not in app_follow.parse(row)
        return
    # Approved: the version it took, with changes of its own.
    asyncio_run(app_deploy.approve_pending(row, "bob-sub"))
    state = app_follow.state(_row("bob"))
    assert state is not None and state["update"] is None and state["source"]["version"] == "1.1.0"
    assert json.loads(_row("bob")["follows"])["copy_release"] == 0


@pytest.mark.parametrize("change", [_add_button, _new_page, None], ids=["manifest", "page", "untouched"])
def test_a_cards_replace_never_words_a_changed_copy_as_the_catalogs(temp_db, tmp_path, _clean_overrides, change):
    import config
    from services.apps import app_deploy, app_follow
    from tests.mcp.test_catalog_update import _edit, _member_app, _update, _v2
    _item, src = _member_app(tmp_path)
    _edit("bob")
    folder = config.get_agent_dir(AGENT) / "users" / "bob" / "workspace" / "apps" / SLUG
    asyncio_run(app_deploy.deploy_folder(AGENT, "bob", "bob-sub", SLUG, folder,
                                         f"users/bob/workspace/apps/{SLUG}", cold=True))
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        _update(v2)
        bob = _person("bob-sub", "member", "viewer")
        with _meanwhile(change):
            out = asyncio_run(app_follow.replace(_row("bob"), bob))
    if change is None:
        assert "from the community catalog" in out["text"]
        return
    assert out["text"] == TAKE_WAITS
    row = _row("bob")
    _waits_with_the_import(row)
    assert app_follow.parse(row)["pending"]["changed"] is True
    asyncio_run(app_deploy.reject_pending(row))
    assert (folder / "client" / "index.html").read_text() == "<p>Bob's own board</p>"
    assert "extra" not in (folder / "app.json").read_text()
    assert "pending" not in app_follow.parse(_row("bob"))


# ── a release another agent's app sends: a follow's take and a send-back ────


def _bundle_tasks() -> list[str]:
    return [t["id"] for t in db.list_dynamic_tasks(agent=DST) if t.get("community_template") == "bundle:board"]


@pytest.mark.parametrize("change", [_new_page, None], ids=["page", "untouched"])
def test_a_follows_take_that_waits_is_rejected_like_any(two_agents, change):  # noqa: F811
    from services.apps import app_deploy, app_follow
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    db.create_dynamic_task("task-src-report", SRC, "Weekly report", "write it", "cli", "trigger",
                           None, None, None, 600, SRC, scope="agent")
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"}, {"title": "Board", "actions": [
        {"id": "report", "label": "Report", "type": "fire_task", "task_id": "task-src-report"}]})
    with _meanwhile(change):
        out = asyncio.run(app_follow.take(db.get_app(copy["id"]), ALICE))
    copy = db.get_app(copy["id"])
    if change is None:
        assert out["text"].startswith("Release 2 of ")
        return
    assert out == {"release": 2, "source_release": 2, "text": TAKE_WAITS}
    assert app_follow.parse(copy)["pending"]["changed"] is True and len(_bundle_tasks()) == 1
    asyncio.run(app_deploy.reject_pending(copy))
    copy = db.get_app(copy["id"])
    assert (_working(copy) / "client" / "index.html").read_text() == "<p>v1</p>"
    assert _bundle_tasks() == [] and "pending" not in app_follow.parse(copy)


@pytest.mark.parametrize("change", [_new_page, None], ids=["page", "untouched"])
def test_a_follows_take_that_waits_and_is_approved_merges_the_next_release(two_agents, change):  # noqa: F811
    from services.apps import app_follow
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    with _meanwhile(change):
        asyncio.run(app_follow.take(db.get_app(copy["id"]), ALICE))
    copy = _approve(copy)
    state = app_follow.state(copy)
    assert state is not None and state["update"] is None
    _deploy(SRC, "board", {"client/index.html": "<p>v3</p>"})
    state = app_follow.state(db.get_app(copy["id"]))
    assert state is not None
    assert state["update"]["mode"] == ("update" if change is None else "merge")


@pytest.mark.parametrize("change", [_new_page, None], ids=["page", "untouched"])
def test_a_send_back_that_waits_is_rejected_like_any(two_agents, change):  # noqa: F811
    from services.apps import app_deploy, app_follow, releases
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(DST, "board", {"client/index.html": "<p>better</p>"})
    with _meanwhile(change):
        out = asyncio.run(app_follow.send_back(db.get_app(copy["id"]), ALICE))
    if change is None:
        assert out == {"release": 2, "text": "Release 2 of Src-Agent's app waits for approval there."}
        return
    assert out == {"release": 2, "text": TAKE_WAITS}
    src = db.get_app(src["id"])
    assert app_follow.parse(db.get_app(copy["id"]))["sent"]["release"] == 2
    assert (releases.app_release_dir(src) / app_follow.SENT_BACK_NAME).exists()
    asyncio.run(app_deploy.reject_pending(src))
    assert (_working(src) / "client" / "index.html").read_text() == "<p>v1</p>"
    assert "sent" not in (app_follow.parse(db.get_app(copy["id"])) or {})


# ── an import with no consent: an app that asks for nothing, a share ────────


def _bare_app(root: Path) -> Path:
    (root / "client").mkdir(parents=True)
    (root / "app.json").write_text(json.dumps({"title": "Board"}))
    (root / "client" / "index.html").write_text("<p>board</p>")
    (root / "client" / "style.css").write_text("p { margin: 0 }\n")
    return root


@pytest.mark.parametrize("change", [_new_page, None], ids=["page", "untouched"])
def test_an_import_with_no_consent_of_an_app_that_asks_nothing(temp_db, tmp_path, change):
    from services.apps import app_blueprints
    _agent()
    _person("carl-sub", "member", "viewer")
    with _meanwhile(change), patch("services.notifications.notification_manager.fire_notification",
                                   new=AsyncMock()):
        out = asyncio_run(app_blueprints.import_folder(
            AGENT, "carl", "carl-sub", SLUG, _bare_app(tmp_path / "bundle"), template_slug="", tasks=[]))
    row = _row("carl")
    if change is None:
        assert out["status"] == "ok" and _live_page(row) == "<p>board</p>"
        return
    assert out["status"] == "pending approval" and out.get("folder_changed") is True
    assert "consent_refused" not in out
    _waits_with_the_import(row)


@pytest.mark.parametrize("change", [_new_page, None], ids=["page", "untouched"])
def test_a_shared_app_that_asks_nothing(two_agents, change):  # noqa: F811
    from api.cards import actions_team
    _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    params = {"_agent": SRC, "app_slug": "board", "target_agent": DST}
    with _meanwhile(change):
        out = asyncio.run(actions_team._share_run(params, {}, ALICE))
    copy = db.get_app_by_slug(DST, "", "board")
    assert copy is not None
    if change is None:
        assert out.text.endswith("is live on Dst-Agent.") and not copy.get("pending_release")
        return
    assert out.text.endswith("Its first release waits for approval there.") and copy.get("pending_release")


# ── the importer alone, a member's copy and the team's ──────────────────────


@pytest.mark.parametrize("username, owner_sub", [("carl", "carl-sub"), ("", None)], ids=["member", "team"])
@pytest.mark.parametrize("change", [_add_button, _new_page, _new_file, _gone_file, None],
                         ids=["manifest", "page", "file-added", "file-removed", "untouched"])
def test_the_importer_under_a_consent_approves_what_it_wrote(temp_db, tmp_path, username, owner_sub, change):
    from services.apps import app_blueprints
    _agent()
    _person("ann-sub", "admin", "manager")
    _person("carl-sub", "member", "viewer")
    src = _bare_app(tmp_path / "version")
    (src / "app.json").write_text(json.dumps(ME))
    with _meanwhile(change), patch("services.notifications.notification_manager.fire_notification",
                                   new=AsyncMock()):
        out = asyncio_run(app_blueprints.import_folder(
            AGENT, username, owner_sub, SLUG, src, template_slug="tpl", tasks=[], cold=True,
            approve_as="ann-sub", template_ref=f"tpl:{SLUG}", origin=("tpl", "1.0.0")))
    row = _row(username)
    if change is None:
        assert out["status"] == "ok" and db.app_actions_approved(row) and not row.get("pending_release")
        return
    assert out.get("consent_refused") == WAITS and out.get("folder_changed") is True
    _waits_with_the_import(row)


@pytest.mark.parametrize("change", [_new_page, None], ids=["page", "untouched"])
def test_the_consents_own_reason_is_kept_when_the_files_changed_too(temp_db, tmp_path, change):
    from services.apps import app_blueprints
    _agent()
    _person("ann-sub", "admin", "manager")
    src = _bare_app(tmp_path / "version")
    (src / "app.json").write_text(json.dumps(ME))
    reason = "Ann may no longer approve this app."
    with _meanwhile(change), patch("services.apps.manifest._manifest_target_error", return_value=reason), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        out = asyncio_run(app_blueprints.import_folder(
            AGENT, "", None, SLUG, src, template_slug="tpl", tasks=[], cold=True,
            approve_as="ann-sub", template_ref=f"tpl:{SLUG}", origin=("tpl", "1.0.0")))
    assert out.get("consent_refused") == reason
    assert out.get("folder_changed", False) is (change is not None)


# ── after the person's answer: the record a take leaves, the update's notice ─


@pytest.mark.parametrize("change", [_new_page, None], ids=["page", "untouched"])
def test_an_approved_replace_keeps_no_older_base(temp_db, tmp_path, _clean_overrides, change):
    import config
    from services.apps import app_deploy, app_follow, releases
    from tests.mcp.test_catalog_update import _edit, _member_app, _update, _v2
    _item, src = _member_app(tmp_path)
    _edit("bob")
    folder = config.get_agent_dir(AGENT) / "users" / "bob" / "workspace" / "apps" / SLUG
    asyncio_run(app_deploy.deploy_folder(AGENT, "bob", "bob-sub", SLUG, folder,
                                         f"users/bob/workspace/apps/{SLUG}", cold=True))
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        _update(v2)
        bob = _person("bob-sub", "member", "viewer")
        assert json.loads(_row("bob")["follows"])["base"] == "1.0.0"
        with _meanwhile(change):
            asyncio_run(app_follow.replace(_row("bob"), bob))
        asyncio_run(app_deploy.approve_pending(_row("bob"), "bob-sub"))
    state = app_follow.state(_row("bob"))
    assert state is not None and state["update"] is None
    follow = json.loads(_row("bob")["follows"])
    based = (releases.app_release_dir(_row("bob")) / app_follow.BASE_DIRNAME).is_dir()
    if change is None:
        assert follow["copy_release"] > 0
        return
    assert follow["copy_release"] == 0 and "base" not in follow and not based


@pytest.mark.parametrize("change", [_new_page, None], ids=["page", "untouched"])
def test_an_update_over_a_copy_that_waits_says_why(temp_db, tmp_path, _clean_overrides, change):
    import config
    from services.apps import app_deploy
    from tests.mcp.test_catalog_update import _member_app, _update, _v2
    _item, src = _member_app(tmp_path)
    folder = config.get_agent_dir(AGENT) / "users" / "bob" / "workspace" / "apps" / SLUG
    db.set_deploy_state(_row("bob")["id"], requires_approval=True)
    with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio_run(app_deploy.deploy_folder(AGENT, "bob", "bob-sub", SLUG, folder,
                                             f"users/bob/workspace/apps/{SLUG}", cold=True))
    assert int(_row("bob").get("pending_release") or 0)
    v2, (reg, ext) = _v2(tmp_path, src)
    told = AsyncMock()
    with reg, ext, _meanwhile(change), patch("services.notifications.notification_manager.fire_notification",
                                             new=told):
        _as(_person("ann-sub", "admin", "manager"))
        _update(v2)
    # Bob's copy waited already, so the update's own notice tells him.
    bodies = [c.args[1] for c in told.call_args_list if c.kwargs.get("target") == "bob-sub"]
    assert bodies and bodies[0].startswith(WAITS) is (change is not None), bodies
