"""Apps that follow their source (services/apps/app_follow.py): a bundle
names the row it came from and never the data snapshot a release folder keeps; a copy another agent received records the
lineage (an own re-import and a bundle from elsewhere record none); the
card's states and each marker's settlement; the update's overlay, data
preservation and working-tree refusal; the restore after a refused and
after a rejected update; the merge's folder; the send-back held on the
source with the source's own tasks kept; stop; the routes' roles; the list
shape per viewer; the column on a pre-existing table.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import config
from app import app
from auth.path_policy import SecurityContext
from auth.providers import UserContext, get_current_user
from core.session import session_state
from services.apps import app_blueprints, app_deploy, app_follow, releases
from storage import database as task_store
from storage.pg import get_conn
from tests.apps.test_app_blueprints import _as, _folder, _user, client

SRC = "src-agent"
DST = "dst-agent"
ALICE = _user(agent_roles={SRC: "manager", DST: "manager"})
BOB_DST_ONLY = _user("bob-sub", {DST: "editor"})
VIEWER = _user("vic-sub", {DST: "viewer", SRC: "viewer"})


@pytest.fixture
def two_agents(tmp_path, monkeypatch):
    from storage.agents import agent_store
    agents_root = tmp_path / "agents"
    for a in (SRC, DST):
        (agents_root / a / "workspace").mkdir(parents=True)
        (agents_root / a / "users" / "alice" / "workspace").mkdir(parents=True)
        agent_store.create_agent(a, a.title(), created_by="alice-sub")
    monkeypatch.setattr(config, "AGENTS_DIR", agents_root)
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", agents_root.resolve())
    for sub, name in (("alice-sub", "Alice"), ("bob-sub", "Bob"), ("vic-sub", "Vic")):
        task_store.upsert_user(sub, f"{sub}@test.com", name, "member")
    with get_conn() as conn:
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", ("alice", "alice-sub"))
        conn.commit()
    task_store.add_user_agent("alice-sub", SRC, "manager", "test")
    task_store.add_user_agent("alice-sub", DST, "manager", "test")
    task_store.add_user_agent("bob-sub", DST, "editor", "test")
    task_store.add_user_agent("vic-sub", DST, "viewer", "test")
    task_store.add_user_agent("vic-sub", SRC, "viewer", "test")
    _as(ALICE)
    yield agents_root
    # The override outlives the test otherwise (the blueprint module's own
    # autouse cleanup does not reach this module) and every later request
    # on the worker would run as alice.
    app.dependency_overrides.pop(get_current_user, None)
    for sid in ("sess-src", "sess-dst"):
        session_state._session_security.pop(sid, None)


def _write(agent: str, slug: str, files: dict[str, str], manifest: dict | None = None) -> Path:
    root = config.get_agent_dir(agent) / "workspace" / "apps" / slug
    _folder(root, manifest or {"title": slug.title()})
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def _deploy(agent: str, slug: str, files: dict[str, str], manifest: dict | None = None, *,
            approve: bool = True) -> dict:
    """A deploy of the agent's own working folder, approved by alice."""
    root = _write(agent, slug, files, manifest)
    out = asyncio.run(app_deploy.deploy_folder(agent, "", None, slug, root, f"workspace/apps/{slug}", cold=True))
    assert out.get("app_id"), out
    row = task_store.get_app(out["app_id"])
    if approve and out["status"] == app_deploy.RESULT_PENDING_APPROVAL:
        asyncio.run(app_deploy.approve_pending(row, "alice-sub"))
        row = task_store.get_app(out["app_id"])
    return row


def _approve(row: dict) -> dict:
    """The pending release approved by alice; a copy with nothing to approve
    went live at the import already."""
    row = task_store.get_app(row["id"])
    if row["deploy_state"] == "pending":
        asyncio.run(app_deploy.approve_pending(row, "alice-sub"))
    return task_store.get_app(row["id"])


# A manifest with something to approve: its copies wait on the card.
ASKS = {"title": "Board", "actions": [{"id": "me", "label": "Who am I", "type": "platform", "method": "viewer.me"}]}


def _copy_to(target: str, source_row: dict, *, slug: str | None = None) -> dict:
    """The share's path in process: the live release as a bundle, imported
    on the target with the bundle's source as the lineage."""
    live = releases.live_release_dir(source_row)
    data, _bp = app_blueprints.export_bundle(source_row, release_dir=live)
    folder, bp = app_blueprints.read_bundle(data)
    slug = slug or source_row["slug"]
    try:
        out = asyncio.run(app_blueprints.import_folder(
            target, "", None, slug, folder, template_slug=f"bundle:{slug}", tasks=bp.get("tasks") or [],
            origin=app_blueprints.clean_origin(bp) or ("", ""), follows=app_blueprints.clean_source(bp)))
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
    assert out.get("app_id"), out
    return task_store.get_app(out["app_id"])


def _copy_personal(target: str, source_row: dict, username: str = "alice", owner: str = "alice-sub") -> dict:
    """A personal copy: the share's path into a person's own scope."""
    live = releases.live_release_dir(source_row)
    data, _bp = app_blueprints.export_bundle(source_row, release_dir=live)
    folder, bp = app_blueprints.read_bundle(data)
    try:
        out = asyncio.run(app_blueprints.import_folder(
            target, username, owner, source_row["slug"], folder, template_slug=f"bundle:{source_row['slug']}",
            tasks=bp.get("tasks") or [], follows=app_blueprints.clean_source(bp)))
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
    assert out.get("app_id"), out
    return task_store.get_app(out["app_id"])


def test_a_personal_copy_names_the_persons_own_folders(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_personal(DST, src))
    assert copy["username"] == "alice" and app_follow.parse(copy)["slug"] == "board"
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    out = asyncio.run(app_follow.stage_merge(task_store.get_app(copy["id"]), ALICE))
    assert out["path"] == "/users/alice/workspace/apps/board.source-r2"
    assert out["text"] == ("Release 2 of Src-Agent's app is unpacked at /users/alice/workspace/apps/board.source-r2. "
                           'Tell the agent to merge it into the app "Board" at /users/alice/workspace/apps/board and '
                           "deploy one release.")
    # The request names the person's own folder, as their session reads it.
    assert out["ask"].startswith("Merge release 2 of Src-Agent’s app, unpacked at "
                                 "/users/alice/workspace/apps/board.source-r2, into the app at "
                                 "/users/alice/workspace/apps/board and deploy one release.")
    assert (config.get_agent_dir(DST) / "users" / "alice" / "workspace" / "apps" / "board.source-r2" / "app.json").is_file()
    # Only the owner takes the source's releases into a personal copy.
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(task_store.get_app(copy["id"]), BOB_DST_ONLY))
    assert exc.value.status == 403 and exc.value.detail == "Only the person who owns this app updates it."


def _working(row: dict) -> Path:
    return config.get_agent_dir(row["agent"]) / row["rel_path"]


def _live_index(row: dict) -> str:
    return releases.read_release(task_store.get_app(row["id"])).decode()


# ── the bundle and the lineage ──────────────────────────────────────────────

def test_the_bundle_names_its_source_and_never_the_data_snapshot(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    assert releases.current_number(src) == 1
    live = releases.live_release_dir(src)
    (live / releases.DB_BEFORE_NAME).write_bytes(b"the data")
    data, bp = app_blueprints.export_bundle(src, release_dir=live)
    assert bp["source"] == {"id": src["id"], "agent": SRC, "username": "", "slug": "board", "release": 1}
    folder, _bp = app_blueprints.read_bundle(data)
    try:
        names = sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())
        assert names == ["app.json", "client/app.js", "client/index.html"]
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
    # A working folder exported stands for the live release, edits not
    # released yet included: the copy is never offered an older release.
    assert app_blueprints.export_bundle(src)[1]["source"]["release"] == 1
    (_working(src) / "client" / "index.html").write_text("<p>v1 edited</p>")
    assert app_blueprints.export_bundle(src)[1]["source"]["release"] == 1
    assert app_blueprints.clean_source(bp) == bp["source"]
    assert app_blueprints.clean_source({"source": {**bp["source"], "release": "1"}}) is None
    assert app_blueprints.clean_source({"source": {**bp["source"], "slug": "Bad Slug"}}) is None
    assert app_blueprints.clean_source({"source": {**bp["source"], "username": "../x"}}) is None
    assert app_blueprints.clean_source({}) is None
    # Agent slugs of two characters, or with a digit first, are agents too.
    for agent in ("hr", "qa", "2d-office"):
        assert app_blueprints.clean_source({"source": {**bp["source"], "agent": agent}})["agent"] == agent
    for agent in ("h", "-hr", "hr-", "HR", "a" * 41):
        assert app_blueprints.clean_source({"source": {**bp["source"], "agent": agent}}) is None


def test_the_share_card_copies_the_live_release_and_records_the_lineage(two_agents):
    """The share_app card's own run: the source's live release lands on the
    target, never the working folder's unreleased edits, and the copy
    follows it from that release."""
    from api.cards import actions_team
    from services.cards import status as st
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    (_working(src) / "client" / "index.html").write_text("<p>not released</p>")
    out = asyncio.run(actions_team.SHARE_APP.run({"app_slug": "board", "target_agent": DST, "_agent": SRC}, {}, ALICE))
    assert out.status == st.OUTCOME_DONE, out.text
    copy = task_store.get_app_by_slug(DST, "", "board")
    assert (_working(copy) / "client" / "index.html").read_text() == "<p>v1</p>"
    assert app_follow.parse(copy) == {"id": src["id"], "agent": SRC, "username": "", "slug": "board",
                                      "release": 1, "copy_release": releases.current_number(copy), "base": 1}


def test_a_copy_records_the_lineage_and_an_own_or_foreign_bundle_does_not(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"}, ASKS)
    copy = _copy_to(DST, src)
    assert copy["deploy_state"] == "pending" and copy["pending_release"] == 1
    assert app_follow.parse(copy) == {"id": src["id"], "agent": SRC, "username": "", "slug": "board",
                                      "release": 1, "copy_release": 1, "base": 1}
    st = app_follow.state(copy)
    assert {k: v for k, v in st["source"].items() if not k.startswith("approved_")} == {
        "agent": SRC, "agent_name": "Src-Agent", "slug": "board", "release": 1, "exists": True,
        "held_release": 0}
    assert st["update"] is None
    # The same agent importing its own export under its own slug follows nothing.
    own = _copy_to(SRC, src)
    assert own["id"] == src["id"] and own["follows"] == ""
    # A bundle whose source row is not on this install follows nothing.
    data, bp = app_blueprints.export_bundle(src, release_dir=releases.live_release_dir(src))
    bp["source"]["id"] = "another-install-row"
    folder, _ = app_blueprints.read_bundle(data)
    try:
        out = asyncio.run(app_blueprints.import_folder(
            DST, "", None, "other", folder, template_slug="bundle:other", tasks=[],
            follows=app_blueprints.clean_source(bp)))
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
    assert task_store.get_app(out["app_id"])["follows"] == ""


def test_the_states_update_merge_and_none(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    assert app_follow.state(copy)["update"] is None
    # The source releases again: an update, since the copy never released on its own.
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    assert app_follow.state(copy)["update"] == {"release": 2, "mode": "update"}
    # The copy releases on its own: a merge.
    _deploy(DST, "board", {"client/index.html": "<p>mine</p>"})
    copy = task_store.get_app(copy["id"])
    assert releases.current_number(copy) == 2
    assert app_follow.state(copy)["update"] == {"release": 2, "mode": "merge"}
    # A rollback on the source offers nothing.
    asyncio.run(app_deploy.rollback_folder(task_store.get_app(src["id"]), by_person=True))
    assert releases.current_number(task_store.get_app(src["id"])) == 1
    assert app_follow.state(copy)["update"] is None
    # Stop following: the row keeps nothing.
    app_follow.stop(copy)
    assert app_follow.state(task_store.get_app(copy["id"])) is None


# ── the update ───────────────────────────────────────────────────────────────

def test_take_puts_the_release_on_the_copy_held_for_approval_and_keeps_its_data(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>", "client/old.js": "old()"})
    copy = _approve(_copy_to(DST, src))
    # The copy's data, a dotfile and a module folder live beside the files.
    import sqlite3
    data_dir = releases.app_data_dir(copy)
    data_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data_dir / "app.db")
    con.execute("CREATE TABLE rows (x)")
    con.execute("INSERT INTO rows VALUES ('kept')")
    con.commit()
    con.close()
    (_working(copy) / ".env.local").write_text("secret")
    (_working(copy) / "node_modules").mkdir()
    (_working(copy) / "node_modules" / "x.js").write_text("dep")
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>", "client/new.js": "fresh()"})
    (_working(task_store.get_app(src["id"])) / "client" / "old.js").unlink()
    _deploy(SRC, "board", {"client/index.html": "<p>v3</p>", "client/new.js": "fresh()"})
    out = asyncio.run(app_follow.take(copy, ALICE))
    assert out["release"] == 2 and out["source_release"] == 3
    assert out["text"] == ('Release 2 of "Board" waits for approval here. It carries release 3 of '
                           "Src-Agent's app. The app's data stays.")
    copy = task_store.get_app(copy["id"])
    assert copy["deploy_state"] == "pending" and copy["pending_release"] == 2
    # The deploy card names where the held release came from.
    assert app_follow.state(copy)["source"]["held_release"] == 2
    assert (_working(copy) / "client" / "index.html").read_text() == "<p>v3</p>"
    assert (_working(copy) / "client" / "new.js").is_file()
    assert not (_working(copy) / "client" / "old.js").exists()
    assert (_working(copy) / ".env.local").read_text() == "secret"
    assert (_working(copy) / "node_modules" / "x.js").is_file()
    con = sqlite3.connect(data_dir / "app.db")
    assert con.execute("SELECT x FROM rows").fetchall() == [("kept",)]
    con.close()
    # The marker names the cut by its number and its tree.
    tree = releases.tree_sha(releases.app_release_dir(copy) / "2")
    assert tree and app_follow.parse(copy)["pending"] == {"release": 2, "source_release": 3, "tree": tree, "tasks": []}
    # While the release waits nothing more is offered; approved, the lineage folds.
    assert app_follow.state(copy)["update"] is None
    copy = _approve(copy)
    assert _live_index(copy) == "<p>v3</p>"
    con = sqlite3.connect(data_dir / "app.db")
    assert con.execute("SELECT x FROM rows").fetchall() == [("kept",)]
    con.close()
    st = app_follow.state(copy)
    assert st["update"] is None and st["source"]["release"] == 3
    assert app_follow.parse(task_store.get_app(copy["id"])) == {
        "id": src["id"], "agent": SRC, "username": "", "slug": "board", "release": 3, "copy_release": 2, "base": 3}
    assert not (releases.app_release_dir(copy) / app_follow.BACKUP_DIRNAME).exists()


def _deletes(monkeypatch) -> list[tuple[str, str]]:
    """The files' own delete's push, recorded: what a paired machine is
    told to drop."""
    from services.infra import file_bookkeeping
    pushed: list[tuple[str, str]] = []

    async def fake_push_delete(agent, rel, *a, **kw):
        pushed.append((agent, rel))
    monkeypatch.setattr(file_bookkeeping, "push_file_delete", fake_push_delete)
    return pushed


def test_the_files_a_move_drops_go_through_the_files_own_delete(two_agents, monkeypatch):
    pushed = _deletes(monkeypatch)
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>", "client/old.js": "old()"})
    copy = _approve(_copy_to(DST, src))
    (_working(task_store.get_app(src["id"])) / "client" / "old.js").unlink()
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>", "client/new.js": "fresh()"})
    # The update's overlay drops old.js: the machine is told to drop it too.
    asyncio.run(app_follow.take(copy, ALICE))
    assert (DST, "workspace/apps/board/client/old.js") in pushed
    assert not (_working(copy) / "client" / "old.js").exists()
    # A rejected update puts the live files back: new.js goes the same way.
    pushed.clear()
    asyncio.run(app_deploy.reject_pending(task_store.get_app(copy["id"])))
    assert (DST, "workspace/apps/board/client/new.js") in pushed
    assert (_working(copy) / "client" / "old.js").read_text() == "old()"
    assert not (_working(copy) / "client" / "new.js").exists()


def test_take_refuses_without_an_update_a_merge_due_or_an_edited_working_folder(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(copy, ALICE))
    assert exc.value.detail == "Src-Agent's app has no newer release."
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    (_working(copy) / "client" / "index.html").write_text("<p>edited, not released</p>")
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(copy, ALICE))
    assert exc.value.detail == app_follow.WORKING_CHANGED
    _deploy(DST, "board", {"client/index.html": "<p>mine</p>"})
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    assert exc.value.detail == app_follow.MERGE_DUE
    # The roles on both sides: an editor of the copy alone, a viewer, a row that follows nothing.
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(task_store.get_app(copy["id"]), BOB_DST_ONLY))
    assert exc.value.status == 403 and exc.value.detail == "Only editors and managers of Src-Agent take its releases."
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(task_store.get_app(copy["id"]), VIEWER))
    assert exc.value.status == 403 and exc.value.detail == app_follow.COPY_NEEDS_EDITOR
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(task_store.get_app(src["id"]), ALICE))
    assert exc.value.detail == app_follow.NOT_FOLLOWING


def test_a_refused_update_puts_the_working_folder_back_and_removes_what_it_seeded(two_agents, monkeypatch):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>", "client/new.js": "fresh()"})
    real = app_deploy.deploy_folder

    async def refusing(*a, **kw):
        return {"status": app_deploy.RESULT_REFUSED, "slug": "board", "problems": 1, "warnings": 0,
                "findings": [{"severity": "fail", "message": "the page calls a host the manifest does not allow"}]}

    monkeypatch.setattr(app_deploy, "deploy_folder", refusing)
    try:
        with pytest.raises(app_follow.FollowRefused) as exc:
            asyncio.run(app_follow.take(copy, ALICE))
    finally:
        monkeypatch.setattr(app_deploy, "deploy_folder", real)
    assert exc.value.detail == "The page calls a host the manifest does not allow."
    assert (_working(copy) / "client" / "index.html").read_text() == "<p>v1</p>"
    assert not (_working(copy) / "client" / "new.js").exists()
    assert "pending" not in (app_follow.parse(task_store.get_app(copy["id"])) or {})
    assert not (releases.app_release_dir(copy) / app_follow.BACKUP_DIRNAME).exists()
    assert app_follow.state(task_store.get_app(copy["id"]))["update"] == {"release": 2, "mode": "update"}


def test_a_restore_that_fails_says_so_and_keeps_the_files_it_holds(two_agents, monkeypatch):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})

    async def failing(row, from_dir):
        return False

    async def refusing(*a, **kw):
        return {"status": app_deploy.RESULT_REFUSED, "findings": [{"severity": "fail", "message": "no"}]}
    real_deploy, real_restore, real_snapshot = app_deploy.deploy_folder, app_follow._restore, app_follow._snapshot
    monkeypatch.setattr(app_follow, "_restore", failing)
    monkeypatch.setattr(app_deploy, "deploy_folder", refusing)
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    assert exc.value.detail == "No. The app's files could not be put back. Ask the agent to deploy its last release again."
    # The snapshot is kept: it holds the only copy of the files the move replaced.
    backup = releases.app_release_dir(copy) / app_follow.BACKUP_DIRNAME
    assert (backup / "client" / "index.html").read_text() == "<p>v1</p>"
    # A rejection whose restore fails says so in its answer.
    # (Never monkeypatch.undo() here: it would undo the fixture's agents folder too.)
    monkeypatch.setattr(app_deploy, "deploy_folder", real_deploy)
    monkeypatch.setattr(app_follow, "_restore", real_restore)
    # The failed restore left the update's files in the folder: put the live release back first.
    live_copy = task_store.get_app(copy["id"])
    assert asyncio.run(real_restore(live_copy, releases.live_release_dir(live_copy)))
    asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    monkeypatch.setattr(app_follow, "_restore", failing)
    out = asyncio.run(app_deploy.reject_pending(task_store.get_app(copy["id"])))
    assert out["status"] == app_deploy.RESULT_REJECTED and out["warning"] == app_follow.NOT_PUT_BACK
    # A working folder that cannot be read refuses the move, never a server error.
    monkeypatch.setattr(app_follow, "_restore", real_restore)
    assert real_snapshot is app_follow._snapshot
    live_copy = task_store.get_app(copy["id"])
    assert asyncio.run(real_restore(live_copy, releases.live_release_dir(live_copy)))

    def unreadable(row):
        raise OSError("gone")
    monkeypatch.setattr(app_follow, "_snapshot", unreadable)
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    assert exc.value.status == 409 and exc.value.detail == app_follow.NOT_READ


def test_a_rejected_update_removes_the_tasks_its_new_buttons_seeded(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    task_store.create_dynamic_task("task-src-report", SRC, "Weekly report", "write it", "cli", "trigger",
                                   None, None, None, 600, SRC, scope="agent")
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"}, {"title": "Board", "actions": [
        {"id": "report", "label": "Report", "type": "fire_task", "task_id": "task-src-report"}]})

    def seeded() -> list[str]:
        return [t["id"] for t in task_store.list_dynamic_tasks(agent=DST) if t.get("community_template") == "bundle:board"]
    assert seeded() == []
    asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    (task_id,) = seeded()
    assert app_follow.parse(task_store.get_app(copy["id"]))["pending"]["tasks"] == [task_id]
    asyncio.run(app_deploy.reject_pending(task_store.get_app(copy["id"])))
    assert seeded() == []
    assert (_working(copy) / "client" / "index.html").read_text() == "<p>v1</p>"


def test_a_rejected_update_puts_the_live_files_back_and_offers_again(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    asyncio.run(app_follow.take(copy, ALICE))
    copy = task_store.get_app(copy["id"])
    assert (_working(copy) / "client" / "index.html").read_text() == "<p>v2</p>"
    asyncio.run(app_deploy.reject_pending(copy))
    copy = task_store.get_app(copy["id"])
    assert (_working(copy) / "client" / "index.html").read_text() == "<p>v1</p>"
    assert "pending" not in app_follow.parse(copy)
    assert app_follow.state(copy)["update"] == {"release": 2, "mode": "update"}


# ── the merge ────────────────────────────────────────────────────────────────

def test_stage_merge_unpacks_the_release_beside_the_app_and_the_copys_release_settles_it(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(DST, "board", {"client/index.html": "<p>mine</p>"})
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>", "client/new.js": "fresh()"})
    copy = task_store.get_app(copy["id"])
    assert app_follow.state(copy)["update"]["mode"] == "merge"
    out = asyncio.run(app_follow.stage_merge(copy, ALICE))
    assert out["release"] == 2 and out["path"] == "/workspace/apps/board.source-r2"
    assert out["text"] == ("Release 2 of Src-Agent's app is unpacked at /workspace/apps/board.source-r2. Tell the "
                           'agent to merge it into the app "Board" at /workspace/apps/board and deploy one release.')
    # One writer of the request, the press's answer and the card's state alike.
    ask = ("Merge release 2 of Src-Agent’s app, unpacked at /workspace/apps/board.source-r2, into the app at "
           "/workspace/apps/board and deploy one release. Release 1, the one this app stands at, is at "
           "/workspace/apps/board.source-base-r1: compare the two to see what changed there. Their buttons "
           "name Src-Agent’s tasks, so keep this app’s own.")
    assert out["ask"] == ask
    staged = config.get_agent_dir(DST) / "workspace" / "apps" / "board.source-r2"
    assert (staged / "client" / "new.js").read_text() == "fresh()" and (staged / "app.json").is_file()
    assert not (staged / releases.MANIFEST_NAME).exists()
    # The copy's own files are untouched; the state names where the release is unpacked.
    assert (_working(copy) / "client" / "index.html").read_text() == "<p>mine</p>"
    copy = task_store.get_app(copy["id"])
    assert app_follow.state(copy)["update"] == {"release": 2, "mode": "asked",
                                                "path": "/workspace/apps/board.source-r2", "base_release": 1,
                                                "base_path": "/workspace/apps/board.source-base-r1", "ask": ask}
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(copy, ALICE))
    assert exc.value.detail == ("Release 2 is unpacked beside this app. The card clears when the agent deploys "
                                "the merged release.")
    # The agent's merged release goes live: the lineage stands at release 2.
    _deploy(DST, "board", {"client/index.html": "<p>merged</p>", "client/new.js": "fresh()"})
    copy = task_store.get_app(copy["id"])
    st = app_follow.state(copy)
    assert st["update"] is None and st["source"]["release"] == 2
    assert "staged" not in app_follow.parse(task_store.get_app(copy["id"]))
    # The settled staging stays until the next merge, which drops it first.
    assert staged.is_dir()
    _deploy(DST, "board", {"client/index.html": "<p>mine again</p>", "client/new.js": "fresh()"})
    _deploy(SRC, "board", {"client/index.html": "<p>v3</p>", "client/new.js": "fresh()"})
    # Folders a person made with like names are none of the merge's.
    apps_dir = config.get_agent_dir(DST) / "workspace" / "apps"
    for name in ("board.source-rough", "board.source-r2-old", "board.source-base-r1-keep"):
        (apps_dir / name).mkdir()
        (apps_dir / name / "note.txt").write_text("mine")
    out = asyncio.run(app_follow.stage_merge(task_store.get_app(copy["id"]), ALICE))
    assert out["release"] == 3 and not staged.exists()
    for name in ("board.source-rough", "board.source-r2-old", "board.source-base-r1-keep"):
        assert (apps_dir / name / "note.txt").read_text() == "mine"
    assert (config.get_agent_dir(DST) / "workspace" / "apps" / "board.source-r3" / "client" / "index.html").is_file()


def test_a_merge_unpacks_the_release_the_copy_stands_at_beside_the_newer_one(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    base = releases.app_release_dir(copy) / app_follow.BASE_DIRNAME
    assert app_follow.parse(copy)["base"] == 1 and releases.read_manifest(base) is not None
    _deploy(DST, "board", {"client/index.html": "<p>mine</p>"})
    # The source moves on past what it keeps: the copy's base still holds release 1.
    for n in (2, 3, 4, 5):
        _deploy(SRC, "board", {"client/index.html": f"<p>v{n}</p>"})
    assert not (releases.app_release_dir(task_store.get_app(src["id"])) / "1").exists()
    out = asyncio.run(app_follow.stage_merge(task_store.get_app(copy["id"]), ALICE))
    assert out["release"] == 5 and out["base_release"] == 1
    assert out["base_path"] == "/workspace/apps/board.source-base-r1"
    apps = config.get_agent_dir(DST) / "workspace" / "apps"
    assert (apps / "board.source-base-r1" / "client" / "index.html").read_text() == "<p>v1</p>"
    assert not (apps / "board.source-base-r1" / releases.MANIFEST_NAME).exists()
    assert (apps / "board.source-r5" / "client" / "index.html").read_text() == "<p>v5</p>"
    # The merged release settles the lineage at 5, and release 5 becomes the base.
    _deploy(DST, "board", {"client/index.html": "<p>merged</p>"})
    copy = task_store.get_app(copy["id"])
    assert app_follow.state(copy)["update"] is None
    follow = app_follow.parse(task_store.get_app(copy["id"]))
    assert follow["release"] == 5 and follow["base"] == 5
    assert releases.read_release_file(base, "client/index.html") == b"<p>v5</p>"
    # The next merge drops both older stagings first.
    _deploy(SRC, "board", {"client/index.html": "<p>v6</p>"})
    asyncio.run(app_follow.stage_merge(task_store.get_app(copy["id"]), ALICE))
    assert sorted(p.name for p in apps.iterdir() if p.name.startswith("board.")) == [
        "board.source-base-r5", "board.source-r6"]
    # Stopping the follow drops the kept base.
    app_follow.stop(task_store.get_app(copy["id"]))
    assert not base.exists()


def test_a_copy_whose_base_is_gone_gets_the_newer_release_alone(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    releases.remove_tree(releases.app_release_dir(copy) / app_follow.BASE_DIRNAME)
    _deploy(DST, "board", {"client/index.html": "<p>mine</p>"})
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    out = asyncio.run(app_follow.stage_merge(task_store.get_app(copy["id"]), ALICE))
    assert out["release"] == 2 and "base_path" not in out
    assert not (config.get_agent_dir(DST) / "workspace" / "apps" / "board.source-base-r1").exists()
    assert "base_path" not in app_follow.state(task_store.get_app(copy["id"]))["update"]


# ── the send-back ────────────────────────────────────────────────────────────

def test_send_back_holds_the_release_on_the_source_and_keeps_the_sources_own_tasks(two_agents):
    task_store.create_dynamic_task("task-src-report", SRC, "Weekly report", "write it", "cli", "trigger",
                                   None, None, None, 600, SRC, scope="agent")
    manifest = {"title": "Board", "actions": [{"id": "report", "label": "Report", "type": "fire_task",
                                                "task_id": "task-src-report"}]}
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"}, manifest)
    copy = _approve(_copy_to(DST, src))
    seeded = [t for t in task_store.list_dynamic_tasks(agent=DST) if t.get("community_template") == "bundle:board"]
    assert len(seeded) == 1
    # The copy releases a change and sends it back.
    _deploy(DST, "board", {"client/index.html": "<p>better</p>"}, manifest={
        "title": "Board", "actions": [{"id": "report", "label": "Report", "type": "fire_task",
                                       "task_id": seeded[0]["id"]}]})
    copy = task_store.get_app(copy["id"])
    out = asyncio.run(app_follow.send_back(copy, ALICE))
    assert out == {"release": 2, "text": "Release 2 of Src-Agent's app waits for approval there."}
    src = task_store.get_app(src["id"])
    assert src["deploy_state"] == "pending" and src["pending_release"] == 2
    # The source's card names the copy that sent the waiting release.
    from services.apps import app_deploy
    assert app_deploy.status(src)["sent_back"] == {"agent": DST, "agent_name": app_follow._display(DST)}
    # A note whose tree is not the waiting release's names another release.
    note_path = releases.app_release_dir(src) / app_follow.SENT_BACK_NAME
    kept_note = note_path.read_text()
    note_path.write_text(json.dumps({**json.loads(kept_note), "tree": "another-tree"}))
    assert "sent_back" not in app_deploy.status(src)
    note_path.write_text(kept_note)
    assert (_working(src) / "client" / "index.html").read_text() == "<p>better</p>"
    stored = json.loads((_working(src) / "app.json").read_text())
    assert stored["actions"][0]["task_id"] == "task-src-report"
    assert [t for t in task_store.list_dynamic_tasks(agent=SRC) if t.get("community_template") == "bundle:board"] == []
    assert app_follow.parse(task_store.get_app(copy["id"]))["sent"] == {"release": 2, "copy_release": 2}
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.send_back(task_store.get_app(copy["id"]), ALICE))
    assert exc.value.detail == "A release of this app already waits on Src-Agent."
    # Approved on the source: the copy stands at that release, nothing offered.
    _approve(src)
    st = app_follow.state(task_store.get_app(copy["id"]))
    assert st["update"] is None and st["source"]["release"] == 2
    assert "sent" not in app_follow.parse(task_store.get_app(copy["id"]))
    # The source's note for its reject path goes with the approval.
    assert not (releases.app_release_dir(src) / app_follow.SENT_BACK_NAME).exists()
    assert "sent_back" not in app_deploy.status(task_store.get_app(src["id"]))


def test_a_copy_release_made_after_a_send_is_merged_never_overwritten(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(DST, "board", {"client/index.html": "<p>sent</p>"})
    asyncio.run(app_follow.send_back(task_store.get_app(copy["id"]), ALICE))
    # The copy ships its own release 3 while release 2 waits on the source.
    _deploy(DST, "board", {"client/index.html": "<p>the copy's own work</p>"})
    _approve(task_store.get_app(src["id"]))
    copy = task_store.get_app(copy["id"])
    st = app_follow.state(copy)
    assert st["source"]["release"] == 2 and st["update"] is None
    assert app_follow.parse(task_store.get_app(copy["id"]))["copy_release"] == 2
    # The source releases again: the copy's release 3 is not in it, so a merge.
    _deploy(SRC, "board", {"client/index.html": "<p>v3 of the source</p>"})
    assert app_follow.state(task_store.get_app(copy["id"]))["update"] == {"release": 3, "mode": "merge"}
    with pytest.raises(app_follow.FollowRefused):
        asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    assert (_working(copy) / "client" / "index.html").read_text() == "<p>the copy's own work</p>"


def test_a_copy_merged_then_changed_again_takes_the_next_release_as_a_merge(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(DST, "board", {"client/index.html": "<p>mine</p>"})
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    asyncio.run(app_follow.stage_merge(task_store.get_app(copy["id"]), ALICE))
    assert app_follow.parse(task_store.get_app(copy["id"]))["staged"] == {"release": 2, "above": 2, "base": 1}
    # The merged release 3 and a further own release 4 land before any read.
    _deploy(DST, "board", {"client/index.html": "<p>merged</p>"})
    _deploy(DST, "board", {"client/index.html": "<p>merged, then my own change</p>"})
    st = app_follow.state(task_store.get_app(copy["id"]))
    assert st["source"]["release"] == 2 and st["update"] is None
    assert app_follow.parse(task_store.get_app(copy["id"]))["copy_release"] == 0
    _deploy(SRC, "board", {"client/index.html": "<p>v3</p>"})
    assert app_follow.state(task_store.get_app(copy["id"]))["update"] == {"release": 3, "mode": "merge"}


def _own_release(copy: dict, files: dict[str, str]) -> dict:
    """A release of the copy from its working folder with ``files`` written,
    approved by alice."""
    copy = task_store.get_app(copy["id"])
    root = _working(copy)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    out = asyncio.run(app_deploy.deploy_folder(DST, copy.get("username") or "", copy.get("owner_sub"), copy["slug"],
                                               root, copy["rel_path"], cold=True))
    assert out.get("app_id"), out
    return _approve(copy)


def _merged_once(copy: dict) -> dict:
    """The copy changed by its person, then release 2 merged by its agent:
    the merged release holds both."""
    _own_release(copy, {"client/mine.js": "mine()"})
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    asyncio.run(app_follow.stage_merge(task_store.get_app(copy["id"]), ALICE))
    _own_release(copy, {"client/index.html": "<p>v2</p>"})
    assert app_follow.state(task_store.get_app(copy["id"]))["update"] is None
    return task_store.get_app(copy["id"])


@pytest.mark.parametrize("personal", [False, True], ids=["team", "personal"])
def test_a_merged_copy_takes_the_next_release_as_a_merge_from_the_merged_base(two_agents, personal):
    """A merge leaves the copy with changes of its own: the next release is
    a merge again, from the merged release as its base, and the Update that
    would put the source's files over the copy is refused. A copy of the same
    source that nobody changed takes it as an update."""
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_personal(DST, src) if personal else _copy_to(DST, src))
    plain = _approve(_copy_to(DST, src, slug="plain"))
    copy = _merged_once(copy)
    follow = app_follow.parse(copy)
    assert (follow["release"], follow["copy_release"], follow["base"]) == (2, 0, 2)
    _deploy(SRC, "board", {"client/index.html": "<p>v3</p>"})
    copy = task_store.get_app(copy["id"])
    assert app_follow.state(copy)["update"] == {"release": 3, "mode": "merge"}
    assert app_follow.state(task_store.get_app(plain["id"]))["update"] == {"release": 3, "mode": "update"}
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(copy, ALICE))
    assert exc.value.detail == app_follow.MERGE_DUE
    out = asyncio.run(app_follow.stage_merge(copy, ALICE))
    assert (out["release"], out["base_release"]) == (3, 2)
    base = config.get_agent_dir(DST) / out["base_path"].lstrip("/")
    assert (base / "client" / "index.html").read_text() == "<p>v2</p>"
    assert (_working(copy) / "client" / "mine.js").read_text() == "mine()"


def test_a_rolled_back_merge_still_takes_the_next_release_as_a_merge(two_agents):
    """The person rolls the merged release back: their change is live again,
    and the next release is a merge, never an update over it."""
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _merged_once(_approve(_copy_to(DST, src)))
    asyncio.run(app_deploy.rollback_folder(copy, by_person=True, by_sub="alice-sub"))
    rolled = task_store.get_app(copy["id"])
    assert releases.read_release_file(releases.live_release_dir(rolled), "client/mine.js") == b"mine()"
    assert _live_index(rolled) == "<p>v1</p>"
    _deploy(SRC, "board", {"client/index.html": "<p>v3</p>"})
    assert app_follow.state(task_store.get_app(copy["id"]))["update"] == {"release": 3, "mode": "merge"}


def test_two_copies_sending_to_one_source_at_once_wait_for_each_other(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    shared = _approve(_copy_to(DST, src))
    personal = _approve(_copy_personal(DST, src))
    _deploy(DST, "board", {"client/index.html": "<p>the team's change</p>"})
    root = _working(personal)
    (root / "client" / "index.html").write_text("<p>alice's change</p>")
    out = asyncio.run(app_deploy.deploy_folder(DST, "alice", "alice-sub", "board", root,
                                               "users/alice/workspace/apps/board", cold=True))
    assert out["status"] == app_deploy.RESULT_OK, out

    async def both():
        return await asyncio.gather(
            app_follow.send_back(task_store.get_app(shared["id"]), ALICE),
            app_follow.send_back(task_store.get_app(personal["id"]), ALICE), return_exceptions=True)

    first, second = asyncio.run(both())
    results = [r for r in (first, second) if isinstance(r, dict)]
    refused = [r for r in (first, second) if isinstance(r, app_follow.FollowRefused)]
    assert len(results) == 1 and len(refused) == 1, (first, second)
    assert refused[0].detail == "Src-Agent's app has a release waiting for approval. Approve or reject it first."
    # One release waits on the source, whole, and no backup is left behind.
    src = task_store.get_app(src["id"])
    assert src["pending_release"] == results[0]["release"]
    assert (releases.app_release_dir(src) / str(results[0]["release"]) / "client" / "index.html").is_file()
    assert not (releases.app_release_dir(src) / app_follow.BACKUP_DIRNAME).exists()
    assert app_follow._locks == {} and app_follow._holders == {}


def test_a_send_back_waits_while_the_source_has_its_own_release_waiting(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(DST, "board", {"client/index.html": "<p>better</p>"})
    # The source's own agent ships release 2, which waits on its card.
    waiting = _deploy(SRC, "board", {"client/index.html": "<p>v2 of the source</p>"}, ASKS, approve=False)
    assert waiting["deploy_state"] == "pending" and waiting["pending_release"] == 2
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.send_back(task_store.get_app(copy["id"]), ALICE))
    assert exc.value.detail == "Src-Agent's app has a release waiting for approval. Approve or reject it first."
    # The waiting release, its files and the source's working folder are untouched.
    src = task_store.get_app(src["id"])
    assert src["pending_release"] == 2 and (releases.app_release_dir(src) / "2").is_dir()
    assert (_working(src) / "client" / "index.html").read_text() == "<p>v2 of the source</p>"
    assert "sent" not in app_follow.parse(task_store.get_app(copy["id"]))
    # The card's check says the same at the draw.
    why = app_follow.refusal(task_store.get_app(copy["id"]), ALICE, app_follow.MOVE_SEND)
    assert why is not None and why.detail == exc.value.detail


def test_a_rejected_send_back_restores_the_sources_files_and_frees_the_copy(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(DST, "board", {"client/index.html": "<p>better</p>"})
    asyncio.run(app_follow.send_back(task_store.get_app(copy["id"]), ALICE))
    src = task_store.get_app(src["id"])
    assert (_working(src) / "client" / "index.html").read_text() == "<p>better</p>"
    asyncio.run(app_deploy.reject_pending(src))
    assert (_working(src) / "client" / "index.html").read_text() == "<p>v1</p>"
    assert not (releases.app_release_dir(src) / app_follow.SENT_BACK_NAME).exists()
    # The reject clears the copy's marker itself, before any read of the copy.
    assert "sent" not in (app_follow.parse(task_store.get_app(copy["id"])) or {})
    assert app_follow.state(task_store.get_app(copy["id"]))["update"] is None
    # Fresh after the read: the copy may send again; a source whose working
    # folder moved on refuses.
    (_working(src) / "client" / "index.html").write_text("<p>v1 and an edit</p>")
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.send_back(task_store.get_app(copy["id"]), ALICE))
    assert exc.value.detail == ("The files of Src-Agent's app changed since its last release. Ask its agent to "
                                "take this release by hand.")


def test_a_stale_note_never_puts_back_over_the_sources_own_work(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(DST, "board", {"client/index.html": "<p>sent</p>"})
    asyncio.run(app_follow.send_back(task_store.get_app(copy["id"]), ALICE))
    assert app_follow._note(task_store.get_app(src["id"]))["copy"] == copy["id"]
    # The source's own agent deploys over the sent release (it is replaced),
    # then has its own release 3 rejected; nobody reads the copy meanwhile.
    _deploy(SRC, "board", {"client/index.html": "<p>the source's own A</p>"}, ASKS, approve=False)
    asyncio.run(app_deploy.reject_pending(task_store.get_app(src["id"])))
    # Release number 2 comes back for the source's next own release.
    again = _deploy(SRC, "board", {"client/index.html": "<p>the source's own B</p>"}, ASKS, approve=False)
    assert again["pending_release"] == 2
    asyncio.run(app_deploy.reject_pending(task_store.get_app(src["id"])))
    # The stale note names release 2 with another tree: the working folder stays the agent's.
    assert (_working(src) / "client" / "index.html").read_text() == "<p>the source's own B</p>"
    # The copy's read clears its marker and drops the note.
    app_follow.state(task_store.get_app(copy["id"]))
    assert "sent" not in app_follow.parse(task_store.get_app(copy["id"]))
    assert not (releases.app_release_dir(src) / app_follow.SENT_BACK_NAME).exists()


def test_a_copy_with_no_live_release_has_nothing_to_send(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"}, ASKS)
    copy = _copy_to(DST, src)
    assert copy["deploy_state"] == "pending"
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.send_back(copy, ALICE))
    assert exc.value.detail == app_follow.NOTHING_TO_SEND


# ── a replaced source ────────────────────────────────────────────────────────

def test_a_purged_source_reads_gone_and_a_re_pinned_one_re_bases(two_agents):
    from services.apps import app_lifecycle
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    asyncio.run(app_lifecycle.purge(src))
    st = app_follow.state(task_store.get_app(copy["id"]))
    assert st["source"]["exists"] is False and st["update"] is None
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    assert exc.value.detail == app_follow.SOURCE_GONE
    again = _deploy(SRC, "board", {"client/index.html": "<p>new life</p>"})
    assert again["id"] != src["id"] and releases.current_number(again) == 1
    st = app_follow.state(task_store.get_app(copy["id"]))
    assert st["source"]["exists"] is True and st["source"]["release"] == 1 and st["update"] is None
    assert app_follow.parse(task_store.get_app(copy["id"]))["id"] == again["id"]
    _deploy(SRC, "board", {"client/index.html": "<p>new life 2</p>"})
    assert app_follow.state(task_store.get_app(copy["id"]))["update"] == {"release": 2, "mode": "update"}


# ── the routes and the list shape ────────────────────────────────────────────

def test_the_routes_take_a_person_with_rights_on_both_sides(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    # The list shape names the source and the update for whoever may manage the copy.
    apps = {a["slug"]: a for a in client.get(f"/v1/apps?agent={DST}").json()["apps"]}
    assert {k: v for k, v in apps["board"]["follows"].items() if not k.startswith("approved_")} == {
        "agent": SRC, "agent_name": "Src-Agent", "slug": "board", "release": 1,
        "exists": True, "held_release": 0, "can_take": True,
        "update": {"release": 2, "mode": "update"}}
    _as(BOB_DST_ONLY)
    apps = {a["slug"]: a for a in client.get(f"/v1/apps?agent={DST}").json()["apps"]}
    assert apps["board"]["follows"]["can_take"] is False
    r = client.post(f"/v1/apps/{copy['id']}/follow/take", json={"mode": "update"})
    assert r.status_code == 403 and r.json()["detail"] == "Only editors and managers of Src-Agent take its releases."
    r = client.post(f"/v1/apps/{copy['id']}/follow/send")
    assert r.status_code == 403 and r.json()["detail"] == "Only editors and managers of Src-Agent take its releases."
    _as(VIEWER)
    apps = {a["slug"]: a for a in client.get(f"/v1/apps?agent={DST}").json()["apps"]}
    assert "follows" not in apps["board"]
    assert client.delete(f"/v1/apps/{copy['id']}/follow").status_code == 403
    # A key or a session token never presses them: a person at the keyboard does.
    _as(UserContext(sub="alice-sub", email="a@test.com", name="Alice", role="member", agents=[SRC, DST],
                    is_api_key=True, agent_roles={SRC: "manager", DST: "manager"}))
    assert client.post(f"/v1/apps/{copy['id']}/follow/take", json={"mode": "update"}).status_code == 403
    assert client.post(f"/v1/apps/{copy['id']}/follow/send").status_code == 403
    assert client.delete(f"/v1/apps/{copy['id']}/follow").status_code == 403
    assert app_follow.parse(task_store.get_app(copy["id"])) is not None
    _as(ALICE)
    r = client.post(f"/v1/apps/{copy['id']}/follow/take", json={"mode": "bad"})
    assert r.status_code == 400
    r = client.post(f"/v1/apps/{copy['id']}/follow/take", json={"mode": "update"})
    assert r.status_code == 200 and r.json()["release"] == 2 and r.json()["mode"] == "update", r.text
    r = client.post(f"/v1/apps/{copy['id']}/follow/take", json={"mode": "update"})
    assert r.status_code == 409
    assert client.delete(f"/v1/apps/{copy['id']}/follow").status_code == 200
    assert task_store.get_app(copy["id"])["follows"] == ""
    assert client.delete(f"/v1/apps/{copy['id']}/follow").status_code == 409
    r = client.post(f"/v1/apps/{copy['id']}/follow/send")
    assert r.status_code == 409 and r.json()["detail"] == app_follow.NOT_FOLLOWING


REPORT = {"id": "report", "label": "Report", "type": "fire_task", "task_id": "task-src-report"}
DIGEST = {"id": "digest", "label": "Digest", "type": "fire_task", "task_id": "task-src-digest"}
ROOT = UserContext(sub="root-sub", email="root@test.com", name="Root", role="admin", agents=[], agent_roles={})


def _source_task(task_id: str) -> None:
    task_store.create_dynamic_task(task_id, SRC, task_id, f"the source's words for {task_id}", "cli", "trigger",
                                   None, None, None, 600, SRC, scope="agent")


def test_only_its_owner_presses_update_merge_and_send_on_a_person_s_own_copy(two_agents):
    """The careful read's probe A turned round: the source's next release adds
    a button that runs a task. An admin's press of Update on a person's own
    copy made that task in the person's own scope with the source's words.
    Update, Merge and Send are now the owner's alone there: the card offers
    the admin none of them, each door refuses with the copy's own sentence
    and makes nothing, the owner's press makes the task, and an admin still
    approves the release that waits."""
    from api.apps import apps as apps_api
    task_store.upsert_user("root-sub", "root@test.com", "Root", "admin")
    _source_task("task-src-report")
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"}, {"title": "Board", "actions": [REPORT]})
    copy = _approve(_copy_personal(DST, src))
    before = {t["id"] for t in task_store.list_dynamic_tasks(agent=DST)}
    _source_task("task-src-digest")
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"}, {"title": "Board", "actions": [REPORT, DIGEST]})
    _as(ROOT)
    [card] = apps_api.shape_app_rows([task_store.get_app(copy["id"])], ROOT)
    assert card["follows"]["can_take"] is False
    for path, body in (("take", {"mode": "update"}), ("take", {"mode": "merge"}), ("send", None)):
        r = client.post(f"/v1/apps/{copy['id']}/follow/{path}", json=body)
        assert r.status_code == 403 and r.json()["detail"] == app_follow.COPY_NEEDS_OWNER, (path, body)
    row = task_store.get_app(copy["id"])
    assert {t["id"] for t in task_store.list_dynamic_tasks(agent=DST)} == before
    assert not int(row.get("pending_release") or 0) and not (app_follow.parse(row) or {}).get("staged")
    # The owner may press each of them, and her Update makes the new button's task.
    _as(ALICE)
    [card] = apps_api.shape_app_rows([row], ALICE)
    assert card["follows"]["can_take"] is True
    for move in (app_follow.MODE_UPDATE, app_follow.MODE_MERGE, app_follow.MOVE_SEND):
        assert app_follow.refusal(row, ALICE, move) is None, move
    r = client.post(f"/v1/apps/{copy['id']}/follow/take", json={"mode": "update"})
    assert r.status_code == 200 and r.json()["release"] == 2, r.text
    [new] = [t for t in task_store.list_dynamic_tasks(agent=DST) if t["id"] not in before]
    assert new["scope"] == "user" and new["created_by"] == "alice-sub"
    # An admin still approves a release that waits on a person's own copy.
    _as(ROOT)
    r = client.post(f"/v1/apps/{copy['id']}/deploy/approve")
    assert r.status_code == 200 and releases.current_number(task_store.get_app(copy["id"])) == 2, r.text
    _as(ALICE)


def test_a_team_copy_s_moves_stay_with_its_editors_and_an_admin(two_agents):
    """A team copy keeps its rule: a new button's task is the agent's, an
    editor may make such a task by hand, and the release still waits for a
    manager. Stop following stays an admin's on a person's own copy too."""
    task_store.upsert_user("root-sub", "root@test.com", "Root", "admin")
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    team = _approve(_copy_to(DST, src))
    personal = _approve(_copy_personal(DST, src))
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    _as(ROOT)
    r = client.post(f"/v1/apps/{team['id']}/follow/take", json={"mode": "update"})
    assert r.status_code == 200 and r.json()["release"] == 2, r.text
    assert app_follow.may_move(team, ROOT) and not app_follow.may_move(personal, ROOT)
    assert app_follow.may_manage(personal, ROOT)
    assert client.delete(f"/v1/apps/{personal['id']}/follow").status_code == 200
    _as(ALICE)


def test_only_its_owner_moves_a_person_s_own_app_that_a_team_copy_follows(two_agents):
    """F1's rule on the source's side (the careful read's probe A turned
    round): a team copy follows a person's own app. An admin who is not that
    person is offered none of Update, Merge and Send, each door refuses with
    the source's sentence, nothing waits and nothing is staged. The owner,
    an editor of the copy's agent, may press all three."""
    from api.apps import apps as apps_api
    task_store.upsert_user("root-sub", "root@test.com", "Root", "admin")
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    own = _approve(_copy_personal(SRC, src))
    team = _approve(_copy_to(DST, own))
    assert (app_follow.parse(team) or {}).get("username") == "alice"
    root = _working(own)
    (root / "client" / "index.html").write_text("<p>own v2</p>")
    asyncio.run(app_deploy.deploy_folder(SRC, "alice", "alice-sub", own["slug"], root, own["rel_path"], cold=True))
    own = _approve(task_store.get_app(own["id"]))
    assert releases.current_number(own) == 2
    said = app_follow.SOURCE_NEEDS_OWNER.format(source="Src-Agent")
    _as(ROOT)
    [card] = apps_api.shape_app_rows([task_store.get_app(team["id"])], ROOT)
    assert card["follows"]["can_take"] is False
    for path, body in (("take", {"mode": "update"}), ("take", {"mode": "merge"}), ("send", None)):
        r = client.post(f"/v1/apps/{team['id']}/follow/{path}", json=body)
        assert r.status_code == 403 and r.json()["detail"] == said, (path, body, r.text)
    team = task_store.get_app(team["id"])
    assert not int(team.get("pending_release") or 0) and not (app_follow.parse(team) or {}).get("staged")
    assert not int(task_store.get_app(own["id"]).get("pending_release") or 0)
    # The owner, a manager of the copy's agent, may press each of them.
    _as(ALICE)
    [card] = apps_api.shape_app_rows([team], ALICE)
    assert card["follows"]["can_take"] is True
    for move in (app_follow.MODE_UPDATE, app_follow.MODE_MERGE, app_follow.MOVE_SEND):
        assert app_follow.refusal(team, ALICE, move) is None, move


def test_the_agents_list_hook_names_the_source(two_agents):
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    copy = _approve(_copy_to(DST, src))
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"})
    sid = "sess-dst"
    session_state.set_session_security(sid, SecurityContext(role="manager", username="alice", agent=DST,
                                                             is_admin_agent=False))
    with patch("api.hooks.pins.verify_session_match_async"):
        r = client.post("/v1/hooks/apps/list", json={"session_id": sid}, headers={"Authorization": "Bearer x"})
    assert r.status_code == 200, r.text
    (row,) = [a for a in r.json()["apps"] if a["id"] == copy["id"]]
    assert row["follows"]["agent"] == SRC and row["follows"]["update"] == {"release": 2, "mode": "update"}


def _columns() -> set[str]:
    with get_conn() as conn:
        return {r["column_name"] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name='pinned_apps'").fetchall()}


def test_the_column_is_added_to_a_table_from_before(temp_db):
    """The forward migration adds the column to a table from before it. The
    pool is closed around each change of the table's shape (the audience
    migration test's pattern): a connection kept across one answers "cached
    plan must not change result type" to the next ``SELECT *``."""
    from storage import pg, schema as pg_schema
    from storage.agents import agent_store
    from storage.apps import db_apps
    agent_store.create_agent("mig-agent", "Mig")
    old = db_apps.upsert_app("mig-agent", "", None, "board", title="Board", rel_path="workspace/apps/board",
                             kind="folder")
    pg.close_pool()
    with get_conn() as conn:
        conn.execute("ALTER TABLE pinned_apps DROP COLUMN follows")
        conn.commit()
    pg.close_pool()
    assert "follows" not in _columns()
    pg.close_pool()
    with get_conn() as conn:
        pg_schema.run_migrations(conn)
        conn.commit()
    pg.close_pool()
    assert "follows" in _columns()
    # The row from before follows nothing; a second run keeps what a row holds.
    assert task_store.get_app(old["id"])["follows"] == ""
    db_apps.set_follows(old["id"], '{"id": "x"}')
    pg.close_pool()
    with get_conn() as conn:
        pg_schema.run_migrations(conn)
        conn.commit()
    pg.close_pool()
    assert task_store.get_app(old["id"])["follows"] == '{"id": "x"}'


def test_the_note_is_never_read_or_removed_through_a_link(two_agents, tmp_path):
    """The source's note sits beside its releases, which only the server
    writes: read and removed beneath the agent's real folder, never through
    a link at the note or above it."""
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    out = tmp_path / "outside"
    out.mkdir()
    (out / app_follow.SENT_BACK_NAME).write_text(json.dumps({"release": 7, "copy": "elsewhere"}))
    note = releases.app_release_dir(src) / app_follow.SENT_BACK_NAME
    note.symlink_to(out / app_follow.SENT_BACK_NAME)
    assert app_follow._note(src) == {}
    note.unlink()
    folder = releases.app_release_dir(src)
    folder.rename(folder.with_name(folder.name + "-moved"))
    folder.symlink_to(out, target_is_directory=True)
    assert app_follow._note(src) == {}
    app_follow._drop_note(src, 7)
    assert json.loads((out / app_follow.SENT_BACK_NAME).read_text())["release"] == 7


def test_a_note_is_never_removed_through_a_link_above_it(two_agents, tmp_path, monkeypatch):
    """The note names its release; the removal is beneath the agent's real
    folder all the same, so a folder swapped for a link keeps what it
    points at."""
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"})
    out = tmp_path / "outside"
    out.mkdir()
    (out / app_follow.SENT_BACK_NAME).write_text(json.dumps({"release": 7}))
    folder = releases.app_release_dir(src)
    folder.rename(folder.with_name(folder.name + "-moved"))
    folder.symlink_to(out, target_is_directory=True)
    monkeypatch.setattr(app_follow, "_note_release", lambda _row: 7)
    app_follow._drop_note(src, 7)
    assert (out / app_follow.SENT_BACK_NAME).is_file()


def test_the_copy_names_who_approved_the_sources_buttons_and_when(two_agents):
    """The approval's time is kept with it, cleared with it and carried when
    the manifest is unchanged; a copy's state names the approver only while
    the source's approval stands."""
    manifest = {"title": "Board", "actions": [{"id": "go", "label": "Go", "type": "send_prompt",
                                                "prompt": "go"}]}
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"}, manifest)
    copy = _approve(_copy_to(DST, src))
    task_store.approve_app_actions(src["id"], task_store.manifest_sig(task_store.get_app(src["id"])), "alice-sub")
    src = task_store.get_app(src["id"])
    assert src["actions_approved_at"]
    source = app_follow.state(task_store.get_app(copy["id"]))["source"]
    assert source["approved_at"] == src["actions_approved_at"] and source["approved_by_name"]
    # The same manifest again keeps the approval and its time.
    task_store.upsert_app(SRC, "", None, "board", title="Board", rel_path=src["rel_path"],
                          actions_json=src["actions"])
    assert task_store.get_app(src["id"])["actions_approved_at"] == src["actions_approved_at"]
    # A source that drops every button has nothing approved to name.
    task_store.upsert_app(SRC, "", None, "board", title="Board", rel_path=src["rel_path"], actions_json="[]")
    assert "approved_by_name" not in app_follow.state(task_store.get_app(copy["id"]))["source"]
    task_store.upsert_app(SRC, "", None, "board", title="Board", rel_path=src["rel_path"],
                          actions_json=src["actions"])
    task_store.clear_app_approval(src["id"])
    assert task_store.get_app(src["id"])["actions_approved_at"] == ""
    assert "approved_by_name" not in app_follow.state(task_store.get_app(copy["id"]))["source"]


def _seeded_board(agent_scope: bool = True, personal: bool = False):
    """A source with one task button, and a copy of it; the copy's task id."""
    task_store.create_dynamic_task("task-src-report", SRC, "Weekly report", "write it", "cli", "trigger",
                                   None, None, None, 600, SRC, scope="agent")
    manifest = {"title": "Board", "actions": [{"id": "report", "label": "Report", "type": "fire_task",
                                                "task_id": "task-src-report"}]}
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"}, manifest)
    copy = _approve(_copy_personal(DST, src) if personal else _copy_to(DST, src))
    (task_id,) = [t["id"] for t in task_store.list_dynamic_tasks(agent=DST)
                  if t.get("community_template") == "bundle:board"]
    return src, copy, task_id, manifest


def _lines(app_id: str, viewer: str = "") -> list[dict]:
    """The card's lines of the waiting prompts, as the dashboard builds them."""
    follow = app_follow.parse(task_store.get_app(app_id)) or {}
    return app_follow.prompt_lines(follow, (follow.get("pending") or {}).get("prompts") or {}, viewer)


def test_a_prompt_changed_between_the_press_and_the_approval_is_kept(two_agents):
    """The check that keeps a person's change runs again at the approval: the
    card says the change is kept, and so does the approval's answer."""
    src, copy, task_id, manifest = _seeded_board()
    task_store.update_dynamic_task("task-src-report", {"prompt": "write it twice"})
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"}, manifest)
    asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    task_store.update_dynamic_task(task_id, {"prompt": "my own words"})
    [line] = _lines(copy["id"])
    assert line == {"name": "Weekly report", "old": "my own words", "new": "write it twice",
                    "kept": "Your change to the task Weekly report is kept."}
    out = asyncio.run(app_deploy.approve_pending(task_store.get_app(copy["id"]), "alice-sub"))
    assert out["kept_prompts"] == ["Your change to the task Weekly report is kept."]
    assert task_store.get_dynamic_task(task_id)["prompt"] == "my own words"


def test_an_admins_approval_never_writes_a_persons_own_task(two_agents):
    """A person's own copy runs their own task: an admin's approval of its
    update keeps the task's prompt and says who changes it; the owner's
    approval of the next one writes it."""
    task_store.upsert_user("adm-sub", "adm-sub@test.com", "Ada", "admin")
    src, copy, task_id, manifest = _seeded_board(personal=True)
    task = task_store.get_dynamic_task(task_id)
    assert task["scope"] == "user" and task["created_by"] == "alice-sub"
    task_store.update_dynamic_task("task-src-report", {"prompt": "write it twice"})
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"}, manifest)
    asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    said = f"The task {task['name']} keeps its prompt. Only Alice changes it."
    # The card tells each viewer what their approval would do.
    from api.apps import apps as apps_api
    admin = UserContext(sub="adm-sub", email="adm-sub@test.com", name="Ada", role="admin", agents=[DST],
                        agent_roles={DST: "manager"})
    [as_admin] = apps_api.shape_app_rows([task_store.get_app(copy["id"])], admin)
    [as_owner] = apps_api.shape_app_rows([task_store.get_app(copy["id"])], ALICE)
    assert as_admin["follows"]["pending_prompts"][0]["kept"] == said
    assert "kept" not in as_owner["follows"]["pending_prompts"][0]
    out = asyncio.run(app_deploy.approve_pending(task_store.get_app(copy["id"]), "adm-sub"))
    assert out["kept_prompts"] == [said]
    assert task_store.get_dynamic_task(task_id)["prompt"] == "write it"
    task_store.update_dynamic_task("task-src-report", {"prompt": "write it thrice"})
    _deploy(SRC, "board", {"client/index.html": "<p>v3</p>"}, manifest)
    asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    out = asyncio.run(app_deploy.approve_pending(task_store.get_app(copy["id"]), "alice-sub"))
    assert "kept_prompts" not in out
    assert task_store.get_dynamic_task(task_id)["prompt"] == "write it thrice"


def test_the_words_come_from_the_release_the_copy_takes(two_agents):
    """A release of the source that waits names another task for the same
    button: the copy takes the live release, and its words are those of the
    task the live release's own buttons name."""
    src, copy, task_id, manifest = _seeded_board()
    task_store.update_dynamic_task("task-src-report", {"prompt": "write it twice"})
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"}, manifest)
    task_store.create_dynamic_task("task-src-other", SRC, "Other", "something else", "cli", "trigger",
                                   None, None, None, 600, SRC, scope="agent")
    task_store.set_deploy_state(src["id"], requires_approval=True)
    waiting = _deploy(SRC, "board", {"client/index.html": "<p>v3</p>"}, {
        "title": "Board", "actions": [{"id": "report", "label": "Report", "type": "fire_task",
                                       "task_id": "task-src-other"}]}, approve=False)
    assert waiting["deploy_state"] == "pending"
    asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    [line] = _lines(copy["id"])
    assert line["new"] == "write it twice"


def test_a_seeded_tasks_prompt_follows_the_source_when_the_release_goes_live(two_agents):
    """The prompt a copy's task was seeded with follows the source's change
    once the copy's release is approved, never before; a reject keeps it; a
    prompt a person changed on the copy is kept and the answer says so."""
    task_store.create_dynamic_task("task-src-report", SRC, "Weekly report", "write it", "cli", "trigger",
                                   None, None, None, 600, SRC, scope="agent")
    manifest = {"title": "Board", "actions": [{"id": "report", "label": "Report", "type": "fire_task",
                                                "task_id": "task-src-report"}]}
    src = _deploy(SRC, "board", {"client/index.html": "<p>v1</p>"}, manifest)
    copy = _approve(_copy_to(DST, src))
    (task_id,) = [t["id"] for t in task_store.list_dynamic_tasks(agent=DST)
                  if t.get("community_template") == "bundle:board"]
    assert app_follow.parse(task_store.get_app(copy["id"]))["seeded"] == {task_id: app_follow.prompt_hash("write it")}

    def prompt() -> str:
        return task_store.get_dynamic_task(task_id)["prompt"]

    # The source's prompt changes in a new release: it waits with the copy's release.
    task_store.update_dynamic_task("task-src-report", {"prompt": "write it twice"})
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"}, manifest)
    asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    assert prompt() == "write it"
    asyncio.run(app_deploy.reject_pending(task_store.get_app(copy["id"])))
    assert prompt() == "write it"
    asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    assert _lines(copy["id"]) == [{"name": "Weekly report", "old": "write it", "new": "write it twice"}]
    # Any session of the agent reads the tasks' names alone.
    assert app_follow.state(task_store.get_app(copy["id"]))["source"]["pending_prompts"] == ["Weekly report"]
    _approve(task_store.get_app(copy["id"]))
    assert prompt() == "write it twice"
    assert "pending_prompts" not in app_follow.state(task_store.get_app(copy["id"]))["source"]
    assert app_follow.parse(task_store.get_app(copy["id"]))["seeded"][task_id] == app_follow.prompt_hash("write it twice")
    # A person's own change stays, and the answer says so.
    task_store.update_dynamic_task(task_id, {"prompt": "my own words"})
    task_store.update_dynamic_task("task-src-report", {"prompt": "write it thrice"})
    _deploy(SRC, "board", {"client/index.html": "<p>v3</p>"}, manifest)
    out = asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    assert "Your change to the task" in out["text"] and "is kept." in out["text"]
    _approve(task_store.get_app(copy["id"]))
    assert prompt() == "my own words"


def test_the_agent_s_list_names_a_waiting_task_and_never_its_words(two_agents):
    """A viewer's session lists the agent's apps while an update with new
    task words waits: it reads the task's name alone, as the task routes
    hide the task from that viewer; a manager's card reads the words."""
    from unittest.mock import patch
    src, copy, task_id, manifest = _seeded_board()
    task_store.update_dynamic_task("task-src-report", {"prompt": "the new words of the source"})
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"}, manifest)
    asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    with get_conn() as conn:
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", ("vic", "vic-sub"))
        conn.commit()
    _as(VIEWER)
    assert client.get(f"/v1/tasks/{task_id}").status_code == 404
    sid = "sess-dst-list"
    session_state.set_session_security(sid, SecurityContext(role="viewer", username="vic", agent=DST,
                                                             is_admin_agent=False))
    try:
        with patch("api.hooks.pins.verify_session_match_async"):
            r = client.post("/v1/hooks/apps/list", json={"session_id": sid}, headers={"Authorization": "Bearer x"})
    finally:
        session_state._session_security.pop(sid, None)
        _as(ALICE)
    assert r.status_code == 200
    [row] = [a for a in r.json()["apps"] if a.get("id") == copy["id"]]
    assert row["follows"]["pending_prompts"] == ["Weekly report"]
    assert "write it" not in r.text and "the new words of the source" not in r.text
    from api.apps import apps as apps_api
    [as_manager] = apps_api.shape_app_rows([task_store.get_app(copy["id"])], ALICE)
    assert as_manager["follows"]["pending_prompts"][0]["new"] == "the new words of the source"


def test_nobody_and_a_person_who_is_gone_may_change_no_task(two_agents):
    """The task rule is asked of a person who exists: an approval with no
    person, or by one removed since, changes no task's prompt."""
    from services.apps import app_follow
    task = {"id": "t-1", "agent": "agent-x", "scope": "agent", "created_by": "agent-x"}
    assert app_follow.may_change_task("", task) is False
    assert app_follow.may_change_task("removed-sub", task) is False


def test_a_team_copy_s_kept_line_names_who_may_change_its_task(two_agents):
    """A seeded task of a team copy is changed by a manager alone (no person
    made it): an editor's card says so; a task a person made names them."""
    task_store.upsert_user("bob-sub", "bob-sub@test.com", "Bob", "member")
    src, copy, task_id, manifest = _seeded_board()
    task_store.update_dynamic_task("task-src-report", {"prompt": "write it twice"})
    _deploy(SRC, "board", {"client/index.html": "<p>v2</p>"}, manifest)
    asyncio.run(app_follow.take(task_store.get_app(copy["id"]), ALICE))
    [line] = _lines(copy["id"], "bob-sub")
    assert line["kept"] == "The task Weekly report keeps its prompt. Only a manager of the agent changes it."
    task = {**task_store.get_dynamic_task(task_id), "created_by": "alice-sub", "scope": "agent"}
    assert app_follow.kept_sentence(task, changed=False) == (
        "The task Weekly report keeps its prompt. Only Alice or a manager of the agent changes it.")
