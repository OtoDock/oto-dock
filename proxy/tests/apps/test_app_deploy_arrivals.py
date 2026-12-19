"""Deploying folder apps: what arrives with a release. The folders an app
needs made (files.create) and a server that arrives (releases.adds_server).
The shared world and its helpers are those of ``test_app_deploy``."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from auth.path_policy import SecurityContext
from core.session import session_state
from services.apps import (
    app_deploy,
    app_supervisor,
    releases,
)
from storage import database as task_store
from tests.apps.test_app_deploy import (
    AGENT,
    ALICE,
    BOB,
    SERVER_OK,
    SID_SHARED,
    _agent_tree,
    _as,
    _clean,  # noqa: F401  (a fixture of this module's tests)
    _entries,
    _folder,
    _hook,
    _may_write_back,
    _served,
    _write,
    client,
)


@pytest.fixture
def agent_tree(tmp_path, monkeypatch):
    yield from _agent_tree(tmp_path, monkeypatch)


# ── the folders an app needs made (files.create) ────────────────────────────

FOLDER_APP = {"title": "Timeline", "files": {"read": ["workspace/videos/"],
                                             "create": ["workspace/videos/projects/"]}}


def test_files_create_is_validated_and_an_old_manifest_signs_as_before(agent_tree, monkeypatch):
    v = app_deploy.validate_app_json
    # Without create, the stored text of every shape is what it always was.
    assert v({"title": "T", "files": {"read": ["workspace/x/"]}}, AGENT, True).files_json \
        == '{"read":["workspace/x"],"write":[]}'
    assert v({"title": "T", "files": {"read": ["workspace/x"], "write": ["workspace/y"]}}, AGENT,
             True).files_json == '{"read":["workspace/x"],"write":["workspace/y"]}'
    assert v({"title": "T", "files": {"read": ["workspace/x"]}}, AGENT, False).files_json \
        == '{"read":["users/{owner}/workspace/x"],"write":[]}'
    assert v({"title": "T", "files": {"read": ["workspace/x"], "create": []}}, AGENT, True).files_json \
        == '{"read":["workspace/x"],"write":[]}'
    # Accepted: equal to or under a read or write prefix, stored like them.
    m = v({"title": "T", "files": {"read": ["workspace/videos"], "create": ["/workspace/videos/projects/"]}},
          AGENT, True)
    assert m.files_json == '{"create":["workspace/videos/projects"],"read":["workspace/videos"],"write":[]}'
    m = v({"title": "T", "files": {"write": ["workspace/out"], "create": ["workspace/out"]}}, AGENT, False)
    assert json.loads(m.files_json)["create"] == ["users/{owner}/workspace/out"]
    from services import path_roles
    monkeypatch.setattr(path_roles, "is_protected_credentials_path", lambda p: "vault" in str(p))
    for files, words in [
        ({"read": ["workspace/a"], "create": ["workspace/a/../b"]}, "no empty part"),
        ({"read": ["knowledge/a"], "create": ["knowledge/a/b"]}, "inside workspace/"),
        ({"read": ["workspace"], "create": ["workspace"]}, "inside workspace/"),
        ({"read": ["workspace/a"], "create": ["workspace/b"]}, "reads no folder there"),
        ({"read": ["workspace"], "create": ["workspace/x/data/y"]}, "never creates"),
        ({"read": ["workspace"], "create": ["workspace/Apps/x"]}, "never creates"),
        ({"read": ["workspace"], "create": ["workspace/.cache"]}, "starts with a dot"),
        ({"read": ["workspace"], "create": ["workspace/a//b"]}, "no empty part"),
        ({"read": ["workspace"], "create": ["workspace/a\\b"]}, "forward slashes"),
        ({"read": ["workspace"], "create": [f"workspace/{n}" for n in range(5)]}, "at most 4"),
        ({"read": ["workspace"], "create": [7]}, "as text"),
        ({"read": ["workspace"], "create": "workspace/a"}, "must be a list"),
        ({"read": ["workspace"], "create": ["workspace/vault"]}, "holds credentials"),
        ({"read": ["workspace"], "make": ["workspace/a"]}, "read, write and create"),
    ]:
        with pytest.raises(app_deploy.DeployError, match=words):
            v({"title": "T", "files": files}, AGENT, True)


def _status(app_id: str) -> dict:
    return client.get(f"/v1/apps/{app_id}/deploy/status").json()


def test_an_approved_release_makes_its_folders_and_a_waiting_one_does_not(agent_tree, tmp_path):
    _folder(agent_tree, manifest=FOLDER_APP)
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "pending approval" and "folders" not in body
    row = task_store.get_app(body["app_id"])
    path = "users/alice/workspace/videos/projects"
    target = agent_tree / path
    assert not target.exists()
    assert _status(row["id"])["folders"] == [{"path": path, "state": "missing"}]
    # Nothing a person has not approved makes a folder: a check, a preview.
    assert _hook("check", {"slug": "board"}).json()["status"] == "ok"
    assert _hook("preview", {"slug": "board"}).json()["status"] == "ok"
    assert not target.exists()
    r = client.post(f"/v1/apps/{row['id']}/deploy/approve")
    assert r.status_code == 200 and r.json()["folders"] == {"created": [path], "kept": [], "skipped": []}
    assert target.is_dir() and _status(row["id"])["folders"] == [{"path": path, "state": "present"}]
    # A file a person keeps there survives the next release.
    (target / "launch.vproj.json").write_text("{}")
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "ok" and body["folders"] == {"created": [], "kept": [path], "skipped": []}
    assert (target / "launch.vproj.json").read_text() == "{}"
    # A folder someone removed comes back at the next approved release.
    shutil.rmtree(target)
    assert _hook("deploy", {"slug": "board"}).json()["folders"]["created"] == [path]
    # A file in the way is reported and the release still goes live.
    shutil.rmtree(target)
    target.write_text("not a folder")
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "ok" and body["folders"]["skipped"] == [
        {"path": path, "reason": "a file is in the way"}]
    assert _status(row["id"])["folders"] == [{"path": path, "state": "blocked"}]
    # A link on the way is never followed.
    target.unlink()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.rmtree(agent_tree / "users/alice/workspace/videos")
    (agent_tree / "users/alice/workspace/videos").symlink_to(elsewhere)
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "ok" and body["folders"]["skipped"][0]["reason"].startswith("a link")
    assert list(elsewhere.iterdir()) == []
    assert _status(row["id"])["folders"] == [{"path": path, "state": "blocked"}]
    # A link at the folder's own name is blocked too, never followed.
    (agent_tree / "users/alice/workspace/videos").unlink()
    (agent_tree / "users/alice/workspace/videos").mkdir()
    target.symlink_to(elsewhere)
    assert _status(row["id"])["folders"] == [{"path": path, "state": "blocked"}]
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["folders"]["skipped"] == [{"path": path, "reason": "a link is in the way, and a link is never followed"}]


def test_a_rollback_makes_the_folders_once_their_manifest_is_approved(agent_tree):
    _folder(agent_tree, manifest=FOLDER_APP)
    row = task_store.get_app(_hook("deploy", {"slug": "board"}).json()["app_id"])
    assert client.post(f"/v1/apps/{row['id']}/deploy/approve").status_code == 200
    path = "users/alice/workspace/videos/projects"
    target = agent_tree / path
    # Release 2 keeps the manifest: a rollback to release 1 is approved as it
    # stands and makes the folder again.
    (agent_tree / row["rel_path"] / "client" / "index.html").write_text("<p>v2</p>")
    assert _hook("deploy", {"slug": "board"}).json()["release"] == 2
    shutil.rmtree(target)
    r = client.post(f"/v1/apps/{row['id']}/rollback")
    assert r.status_code == 200 and r.json()["release"] == 1 and r.json()["folders"]["created"] == [path]
    # Release 3 drops the folder (a new manifest, approved); a rollback to the
    # manifest that declares it waits for the plain card, which makes it.
    (agent_tree / row["rel_path"] / "app.json").write_text(json.dumps(
        {"title": "Timeline", "files": {"read": ["workspace/videos/"]}}))
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "pending approval"
    assert client.post(f"/v1/apps/{row['id']}/deploy/approve").status_code == 200
    shutil.rmtree(target)
    r = client.post(f"/v1/apps/{row['id']}/rollback")
    assert r.status_code == 200 and r.json()["folders"] == {"created": [], "kept": [], "skipped": []}
    assert not target.exists()
    row = task_store.get_app(row["id"])
    assert not task_store.app_actions_approved(row)
    r = client.post(f"/v1/apps/{row['id']}/approve", json={"sig": task_store.manifest_sig(row)})
    assert r.status_code == 200 and r.json()["folders"]["created"] == [path]
    assert target.is_dir()



def test_a_long_description_never_voids_a_release(agent_tree):
    # Releases cut before the description had its warning carry long ones; a
    # rollback, a reject and a member's seed validate them again.
    long = {"title": "Board", "description": "word " * 50, "actions": [
        {"id": "me", "label": "Who am I", "type": "platform", "method": "viewer.me"}]}
    _folder(agent_tree, manifest=long)
    row = task_store.get_app(_hook("deploy", {"slug": "board"}).json()["app_id"])
    assert client.post(f"/v1/apps/{row['id']}/deploy/approve").status_code == 200
    app_json = agent_tree / row["rel_path"] / "app.json"
    # A reject over the live release keeps its approval.
    app_json.write_text(json.dumps({**long, "actions": long["actions"] + [
        {"id": "you", "label": "Who else", "type": "platform", "method": "viewer.me"}]}))
    assert _hook("deploy", {"slug": "board"}).json()["status"] == "pending approval"
    assert client.post(f"/v1/apps/{row['id']}/deploy/reject").status_code == 200
    row = task_store.get_app(row["id"])
    assert task_store.app_actions_approved(row) and [a["id"] for a in json.loads(row["actions"])] == ["me"]
    # A release with another manifest, approved; the rollback puts the first
    # release's own manifest back on the row (a refused description would
    # leave the newer one there while the older code serves).
    app_json.write_text(json.dumps({**long, "actions": [
        {"id": "two", "label": "Who is it", "type": "platform", "method": "viewer.me"}]}))
    assert _hook("deploy", {"slug": "board"}).json()["status"] == "pending approval"
    assert client.post(f"/v1/apps/{row['id']}/deploy/approve").status_code == 200
    assert [a["id"] for a in json.loads(task_store.get_app(row["id"])["actions"])] == ["two"]
    r = client.post(f"/v1/apps/{row['id']}/rollback")
    assert r.status_code == 200 and r.json()["release"] == 1
    assert [a["id"] for a in json.loads(task_store.get_app(row["id"])["actions"])] == ["me"]


def test_a_template_consent_approves_like_a_click_for_an_app_open_to_external_identities(agent_tree, monkeypatch):
    """A seed or a template update approves on the installer's consent
    (``approve_as``): for an app an agent opened to external identities a
    change in the methods it opens to them tells the managers, as a person's
    approval does, and a release that reads a workspace folder waits for a
    manager's click."""
    from storage.agents import agent_store, outside_store
    agent_store.create_agent(AGENT, "Deploy Agent", created_by="alice-sub")
    told: list[dict] = []
    monkeypatch.setattr("services.notifications.notification_manager.fire_from_thread",
                        lambda **kw: told.append(kw))
    book = {"book": {"description": "Book", "min_role": "external"}}
    src = _folder(agent_tree, "booking", username="", manifest={"title": "Booking", "exports": {"methods": book}})
    first = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "booking", src, "workspace/apps/booking",
                                                 cold=True, approve_as="alice-sub"))
    app_id = first["app_id"]
    assert task_store.app_actions_approved(task_store.get_app(app_id))
    outside_store.update(AGENT, add_apps=[{"app_id": app_id, "methods": ["book"]}])
    # Picked, the app carries its list in every release: one with none is
    # refused before anything is written.
    before = task_store.get_app(app_id)
    (src / "app.json").write_text(json.dumps({"title": "Booking", "exports": {"methods": book}}))
    with pytest.raises(app_deploy.DeployError, match="must say what outside people reach"):
        asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "booking", src, "workspace/apps/booking",
                                             cold=True, approve_as="alice-sub"))
    assert task_store.get_app(app_id)["release_sha256"] == before["release_sha256"]
    # A template update that opens one more method: approved, the managers told.
    (src / "app.json").write_text(json.dumps({"title": "Booking", "external": {"reach": {}}, "exports": {"methods": {
        **book, "cancel": {"description": "Cancel", "min_role": "external"}}}}))
    asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "booking", src, "workspace/apps/booking",
                                         cold=True, approve_as="alice-sub"))
    assert task_store.app_actions_approved(task_store.get_app(app_id))
    assert len(told) == 1 and "can use: cancel" in told[0]["body"]
    assert outside_store.get_app_picks(AGENT)[app_id]["changed_at"]
    # A release that reads a workspace folder: the consent stands for no
    # manager, so it waits.
    (src / "app.json").write_text(json.dumps({"title": "Booking", "external": {"reach": {}},
                                              "exports": {"methods": book},
                                              "files": {"read": ["workspace/reports"]}}))
    out = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "booking", src, "workspace/apps/booking",
                                               cold=True, approve_as="alice-sub"))
    assert out["status"] == "pending approval" and out["manager_approves"] is True, out
    assert out["consent_refused"].startswith("A manager of this agent approves each release")
    assert not task_store.app_actions_approved(task_store.get_app(app_id))


def test_a_new_release_of_an_agent_whose_folder_is_a_link_is_refused_with_a_sentence(agent_tree, tmp_path):
    # The install's operator made the agent's folder a link: the live release
    # keeps serving with its approved manifest, and a new one is refused.
    manifest = {"title": "Board", "actions": [
        {"id": "me", "label": "Who am I", "type": "platform", "method": "viewer.me"}]}
    _folder(agent_tree, manifest=manifest)
    body = _hook("deploy", {"slug": "board"}).json()
    _as(ALICE)
    assert client.post(f"/v1/apps/{body['app_id']}/deploy/approve").status_code == 200
    real = tmp_path / "disk2" / AGENT
    real.parent.mkdir()
    agent_tree.rename(real)
    agent_tree.symlink_to(real)
    try:
        manifest["actions"].append({"id": "me2", "label": "Me again", "type": "platform", "method": "viewer.me"})
        _folder(agent_tree, manifest=manifest, html="<p>v2</p>")
        r = _hook("deploy", {"slug": "board"})
        assert r.json()["detail"] == app_deploy.LINKED_AGENT_FOLDER, r.text
        row = task_store.get_app(body["app_id"])
        assert task_store.app_actions_approved(row) and releases.current_number(row) == 1
        assert "<p>v1</p>" in _served(row["id"])
    finally:
        agent_tree.unlink()



def test_a_refused_copy_on_an_agent_whose_folder_is_no_link_never_reads_the_link_sentence(
        agent_tree, monkeypatch):
    from services.infra import safe_fs
    _folder(agent_tree)

    def refused(*a, **kw):
        raise safe_fs.SafeFsError("a link inside the app's folder")
    monkeypatch.setattr(releases, "cut_folder_release", refused)
    with pytest.raises(safe_fs.SafeFsError):
        _hook("deploy", {"slug": "board"})

# ── a server that arrives (releases.adds_server) ────────────────────────────

MEDIA_APP = {"title": "Board", "files": {"read": ["workspace/media"]},
             "actions": [{"id": "m", "label": "Show", "type": "platform", "method": "files.media"}]}
SHARED_REL = "workspace/apps/{slug}"


def _shared(agent_tree: Path, manifest: dict | None = None, *, server: str | None = None,
            slug: str = "board") -> Path:
    return _folder(agent_tree, slug, username="", manifest=manifest, server=server)


def _deploy_shared(slug: str = "board") -> dict:
    return _hook("deploy", {"slug": slug, "visibility": "agent"}, sid=SID_SHARED).json()


async def _deploy_direct(root: Path, slug: str = "board") -> dict:
    return await app_deploy.deploy_folder(AGENT, "", None, slug, root, SHARED_REL.format(slug=slug))


async def _first_with_server(root: Path, slug: str = "board") -> dict:
    """A new app's first release with a server: it waits for a person, who
    approves it here."""
    first = await _deploy_direct(root, slug)
    assert first["status"] == "pending approval" and first["adds_server"] is True, first
    return await app_deploy.approve_pending(task_store.get_app(first["app_id"]), "alice-sub")


def test_a_release_that_adds_a_server_waits_for_a_person(agent_tree, placed, healthy, monkeypatch, caplog):
    """A client-only app approved and live; release 2 brings a server with
    the manifest unchanged and the switch off: it waits on the card and
    says why, a viewer cannot take it live, the person who may approve does
    through the one route, and the server's next code change flows."""
    told: list[str] = []

    async def fire(title, body, **kw):
        told.append(body)
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fire)
    root = _shared(agent_tree, MEDIA_APP)
    first = _deploy_shared()
    assert first["status"] == "pending approval", first           # a new manifest waits
    app_id = first["app_id"]
    assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code == 200
    _write(root, {"server/index.ts": SERVER_OK})
    body = _deploy_shared()
    assert body["status"] == "pending approval" and body["adds_server"] is True, body
    assert body["manifest_changed"] is False and body["live_release"] == 1, body
    assert "runs its own program on your OtoDock" in told[-1], told
    status = client.get(f"/v1/apps/{app_id}/deploy/status").json()
    assert status["adds_server"] is True and status["release"] == 1 and status["manifest_approved"]
    assert client.get(f"/v1/apps/{app_id}").json()["pending_has_server"] is True
    assert not placed.of("app_server_start")
    _as(BOB)
    assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code == 403
    _as(ALICE)

    async def run() -> None:
        with caplog.at_level("INFO", logger="otodock.apps"):
            out = await app_deploy.approve_pending(task_store.get_app(app_id), "alice-sub")
        assert out["release"] == body["release"], out
        assert f"release {body['release']} brings a server, approved by alice-sub" in caplog.text
        assert app_supervisor.get(app_id).state == "up" and len(placed.of("app_server_start")) == 1
        # The server is approved now: a change to its code goes live as before.
        (root / "server" / "index.ts").write_text(SERVER_OK.replace('"1"', '"2"'))
        again = await _deploy_direct(root)
        assert again["status"] == "ok" and "adds_server" not in again, again
        await app_supervisor.stop_all()

    asyncio.run(run())


SECRET_APP = {"title": "Board", "secrets": [{"name": "PAY_KEY", "required": False, "env": True}]}


def test_a_changed_server_of_an_app_that_holds_secrets_waits_for_a_person(agent_tree, placed, healthy, monkeypatch):
    """With the approval switch off, an app that holds a secret takes a
    release that keeps its server live, from a live release in 2.0's shape
    (no record of what served) too: an app approved before asks nothing
    again. A release that changes a file of its server waits, and the
    answer, the notice and the card name the files, and its check runs it
    as unapproved code on empty data. The approval takes it live. An app
    with no secret takes the same change live (the test of a release that
    adds a server)."""
    from services.apps import app_render
    told: list[str] = []
    renders: list[tuple[bool, bool]] = []

    async def recording(row, tree_dir, *, approved, seed):
        renders.append((approved, seed))
        return app_render.RenderReport()

    async def fire(title, body, **kw):
        told.append(body)
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fire)
    root = _shared(agent_tree, SECRET_APP, server=SERVER_OK)
    state: dict = {}

    async def first() -> None:
        await _first_with_server(root)
        state["app_id"] = task_store.get_app_by_slug(AGENT, "", "board")["id"]
        task_store.set_deploy_state(state["app_id"], requires_approval=False)
        row = task_store.get_app(state["app_id"])
        (releases.app_release_dir(row) / releases.SERVED_NAME).unlink(missing_ok=True)
        _write(root, {"client/notes.txt": "kept"})
        monkeypatch.setattr(app_render, "render_tree", recording)
        same = await _deploy_direct(root)
        assert same["status"] == "ok" and "server_changed" not in same, same
        (root / "server" / "index.ts").write_text(SERVER_OK.replace('"1"', '"2"'))
        changed = await _deploy_direct(root)
        assert changed["status"] == "pending approval" and changed["server_changed"] == ["server/index.ts"], changed
        assert changed["manifest_changed"] is False, changed
        assert "changes the app's own program, and the app holds secrets" in told[-1], told
        assert renders == [(True, True), (False, False)], renders
        state["release"] = changed["release"]
        # Its preview runs as unapproved code too: no live rows, no site.
        row = task_store.get_app(state["app_id"])
        data = releases.app_data_dir(row)
        data.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(data / "app.db")
        con.execute("CREATE TABLE t (x)")
        con.commit()
        con.close()
        monkeypatch.setattr(app_supervisor, "_allow_hosts", lambda r, hosts=None: ["203.0.113.7"])
        await app_deploy.cut_preview(row, root)
        assert not (releases.preview_dir(row) / "data" / "app.db").exists()
        await app_supervisor.start(task_store.get_app(state["app_id"]), app_supervisor.PREVIEW)
        assert "203.0.113.7" not in json.dumps(placed.of("app_server_start")[-1])
        await app_supervisor.stop(state["app_id"], app_supervisor.PREVIEW)

    asyncio.run(first())
    status = client.get(f"/v1/apps/{state['app_id']}/deploy/status").json()
    assert status["server_changed"] == ["server/index.ts"], status

    async def approve() -> None:
        out = await app_deploy.approve_pending(task_store.get_app(state["app_id"]), "alice-sub")
        assert out["release"] == state["release"], out
        await app_supervisor.stop_all()

    asyncio.run(approve())
    assert "server_changed" not in client.get(f"/v1/apps/{state['app_id']}/deploy/status").json()


KEY_VALUE = "value-a-manager-set-0123456789"


def test_a_secret_brought_back_over_a_program_no_person_saw_with_it_waits(agent_tree, placed, healthy,
                                                                         monkeypatch):
    """With the approval switch off, a release that drops the secret changes
    the program freely: no key reaches it. The next release that declares the
    secret again over that program waits, since the live release declared
    none: its whole program counts as changed and the card names it. No start
    of the live server carries the value before a person approves."""
    from services.apps import app_render
    from storage.apps import db_app_secrets

    async def quiet(row, tree_dir, *, approved, seed):
        return app_render.RenderReport()
    monkeypatch.setattr(app_render, "render_tree", quiet)
    told: list[str] = []

    async def fire(title, body, **kw):
        told.append(body)
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fire)
    root = _shared(agent_tree, SECRET_APP, server=SERVER_OK)
    state: dict = {}

    async def run() -> None:
        await _first_with_server(root)
        app_id = task_store.get_app_by_slug(AGENT, "", "board")["id"]
        state["app_id"] = app_id
        task_store.set_deploy_state(app_id, requires_approval=False)
        db_app_secrets.set_value(app_id, "PAY_KEY", KEY_VALUE, "alice-sub")
        (root / "app.json").write_text(json.dumps({"title": "Board"}))
        (root / "server" / "index.ts").write_text(SERVER_OK.replace('"1"', '"2"'))
        dropped = await _deploy_direct(root)
        assert dropped["status"] == "ok", dropped
        (root / "app.json").write_text(json.dumps(SECRET_APP))
        back = await _deploy_direct(root)
        assert back["status"] == "pending approval" and back["server_changed"] == ["server/index.ts"], back
        assert "gives secrets to an app whose live release holds none" in told[-1], told
        assert back["secrets_reason"] == releases.SECRETS_GIVEN, back
        row = task_store.get_app(app_id)
        assert app_deploy.status(row)["server_changed"] == ["server/index.ts"]
        assert app_deploy.status(row)["secrets_reason"] == releases.SECRETS_GIVEN
        await app_supervisor.stop(app_id, app_supervisor.LIVE)
        await app_supervisor.start(row, app_supervisor.LIVE)
        assert KEY_VALUE not in json.dumps(placed.of("app_server_start")[-1]), "the live program gets no key"
        out = await app_deploy.approve_pending(task_store.get_app(app_id), "alice-sub")
        assert out["release"] == back["release"], out
        assert KEY_VALUE in json.dumps(placed.of("app_server_start")[-1]), "the approved release gets it"
        await app_supervisor.stop_all()

    asyncio.run(run())


def test_a_value_set_before_the_first_release_reaches_no_program_unasked(agent_tree, placed, healthy,
                                                                         monkeypatch):
    """An app with no live release: a value a person sets while its first
    release waits reaches no program. The first release brings a server, so
    it waits for a person whatever the switch says, and a deploy that
    replaces it waits too. Nothing starts before the approval."""
    from services.apps import app_render
    from storage.apps import db_app_secrets

    async def quiet(row, tree_dir, *, approved, seed):
        return app_render.RenderReport()
    monkeypatch.setattr(app_render, "render_tree", quiet)
    root = _shared(agent_tree, SECRET_APP, server=SERVER_OK)

    async def run() -> None:
        first = await _deploy_direct(root)
        assert first["status"] == "pending approval" and first["adds_server"] is True, first
        app_id = first["app_id"]
        task_store.set_deploy_state(app_id, requires_approval=False)
        db_app_secrets.set_value(app_id, "PAY_KEY", KEY_VALUE, "alice-sub")
        (root / "server" / "index.ts").write_text(SERVER_OK.replace('"1"', '"2"'))
        again = await _deploy_direct(root)
        assert again["status"] == "pending approval" and again["adds_server"] is True, again
        assert not any(KEY_VALUE in json.dumps(f) for f in placed.of("app_server_start"))
        await app_supervisor.stop_all()

    asyncio.run(run())


def test_a_second_secret_over_an_unchanged_program_waits_by_its_manifest(agent_tree, placed, healthy,
                                                                        monkeypatch):
    """With the switch off, a release that declares one more secret and
    leaves the program as it is waits for its changed manifest, and the live
    program gets the new secret's value only from the release that declares
    it."""
    from services.apps import app_render
    from storage.apps import db_app_secrets

    async def quiet(row, tree_dir, *, approved, seed):
        return app_render.RenderReport()
    monkeypatch.setattr(app_render, "render_tree", quiet)
    root = _shared(agent_tree, SECRET_APP, server=SERVER_OK)
    two = {**SECRET_APP, "secrets": SECRET_APP["secrets"] + [{"name": "MAIL_KEY", "required": False, "env": True}]}

    async def run() -> None:
        await _first_with_server(root)
        app_id = task_store.get_app_by_slug(AGENT, "", "board")["id"]
        task_store.set_deploy_state(app_id, requires_approval=False)
        db_app_secrets.set_value(app_id, "MAIL_KEY", "mail-value-0123456789", "alice-sub")
        (root / "app.json").write_text(json.dumps(two))
        more = await _deploy_direct(root)
        assert more["status"] == "pending approval" and more["manifest_changed"] is True, more
        assert "server_changed" not in more, more
        assert not any("mail-value-0123456789" in json.dumps(f) for f in placed.of("app_server_start"))
        await app_supervisor.stop_all()

    asyncio.run(run())


def test_a_template_s_consent_covers_a_changed_program_of_an_app_with_secrets(agent_tree, placed, healthy,
                                                                             monkeypatch):
    """A template's copy whose recorded consent covers that very release,
    its program shown, goes live as the consent says, as it does for a new
    program."""
    from services.apps import app_render

    async def quiet(row, tree_dir, *, approved, seed):
        return app_render.RenderReport()
    monkeypatch.setattr(app_render, "render_tree", quiet)
    monkeypatch.setattr(releases, "code_sha", lambda release_dir: "consented-tree")
    root = _shared(agent_tree, SECRET_APP, server=SERVER_OK)

    async def run() -> None:
        await _first_with_server(root)
        app_id = task_store.get_app_by_slug(AGENT, "", "board")["id"]
        task_store.set_deploy_state(app_id, requires_approval=False)
        (root / "server" / "index.ts").write_text(SERVER_OK.replace('"1"', '"2"'))
        out = await app_deploy.deploy_folder(AGENT, "", None, "board", root, SHARED_REL.format(slug="board"),
                                             approve_as="alice-sub", consent_tree="consented-tree",
                                             consent_server=True)
        assert out["status"] == "ok" and "server_changed" not in out, out
        await app_supervisor.stop_all()

    asyncio.run(run())


def test_the_program_is_every_file_outside_client_and_a_change_there_waits(agent_tree, placed, healthy,
                                                                          monkeypatch):
    """The app's server can load any file of its release, so its program is
    every file outside ``client/`` (``app.json`` aside). With the switch off,
    a release that changes only a module beside ``server/`` waits, and so does
    one that adds a file at the app's root; one that changes only ``client/``
    goes live."""
    from services.apps import app_render

    async def quiet(row, tree_dir, *, approved, seed):
        return app_render.RenderReport()
    monkeypatch.setattr(app_render, "render_tree", quiet)
    root = _shared(agent_tree, SECRET_APP, server='import { reply } from "../lib/run.ts";\n' + SERVER_OK)
    _write(root, {"lib/run.ts": 'export function reply() { return "one"; }\n'})

    async def run() -> None:
        await _first_with_server(root)
        app_id = task_store.get_app_by_slug(AGENT, "", "board")["id"]
        task_store.set_deploy_state(app_id, requires_approval=False)
        _write(root, {"lib/run.ts": 'export function reply() { return "two"; }\n'})
        beside = await _deploy_direct(root)
        assert beside["status"] == "pending approval" and beside["server_changed"] == ["lib/run.ts"], beside
        assert (await app_deploy.reject_pending(task_store.get_app(app_id)))["status"] == "rejected"
        _write(root, {"lib/run.ts": 'export function reply() { return "one"; }\n', "bunfig.toml": "preload = []\n"})
        at_root = await _deploy_direct(root)
        assert at_root["status"] == "pending approval" and at_root["server_changed"] == ["bunfig.toml"], at_root
        assert (await app_deploy.reject_pending(task_store.get_app(app_id)))["status"] == "rejected"
        (root / "bunfig.toml").unlink()
        _write(root, {"client/index.html": "<p>a new page</p>"})
        page = await _deploy_direct(root)
        assert page["status"] == "ok" and "server_changed" not in page, page
        await app_supervisor.stop_all()

    asyncio.run(run())


def test_an_app_with_nothing_to_approve_that_gains_a_server_waits_too(agent_tree):
    """A manifest with nothing in it is approved by definition, so the app
    never showed a card: the release that brings its server waits all the
    same, and a reject keeps the live release as it was."""
    root = _shared(agent_tree)
    first = _deploy_shared()
    assert first["status"] == "ok", first
    _write(root, {"server/index.ts": SERVER_OK})
    body = _deploy_shared()
    assert body["status"] == "pending approval" and body["adds_server"] is True, body
    assert client.post(f"/v1/apps/{first['app_id']}/deploy/reject").status_code == 200
    row = task_store.get_app(first["app_id"])
    assert releases.current_number(row) == 1 and row["deploy_state"] == "idle" and not row["pending_release"]
    assert task_store.app_actions_approved(row) and app_supervisor.get(row["id"]) is None


def test_a_release_from_a_session_built_below_its_persons_role_waits_for_a_person(agent_tree):
    """Its code would run later as the app's owner: a person approves it,
    and the session reads why. The same app's next release from a session
    built at its person's role goes live as before."""
    import sys

    from tests._paths import CUSTOM_MCPS
    if str(CUSTOM_MCPS / "display-mcp") not in sys.path:
        sys.path.insert(0, str(CUSTOM_MCPS / "display-mcp"))
    import app_tools
    root = _shared(agent_tree)
    first = _deploy_shared()
    assert first["status"] == "ok", first
    session_state.set_session_security(SID_SHARED, SecurityContext(
        role="manager", role_cap="manager", username="", agent=AGENT, is_admin_agent=False))
    (root / "client" / "index.html").write_text("<p>from the call</p>")
    body = _deploy_shared()
    assert body["status"] == "pending approval" and body["below_role"] is True, body
    assert body["manifest_changed"] is False and "adds_server" not in body
    row = task_store.get_app(first["app_id"])
    assert releases.current_number(row) == 1 and row["pending_release"] == body["release"]
    said = app_tools._deploy_reply("board", body, "deploy again")[0].text
    assert "WAITING FOR APPROVAL because this session runs below its person's role" in said
    session_state.set_session_security(SID_SHARED, SecurityContext(
        role="manager", username="", agent=AGENT, is_admin_agent=False))
    body = _deploy_shared()
    assert body["status"] == "ok" and "below_role" not in body, body


def test_only_a_server_that_arrives_makes_a_release_wait(agent_tree, placed, healthy):
    """Once a person approved the app's server, a renamed entry, a removed
    server and a client-only release that replaces a waiting one go live as
    before; a wait for another reason names no server."""
    root = _shared(agent_tree, server=SERVER_OK)

    async def run() -> dict:
        first = await _first_with_server(root)
        assert first["status"] == "ok" and "adds_server" not in first, first
        (root / "server" / "index.ts").rename(root / "server" / "index.js")
        assert (await _deploy_direct(root))["status"] == "ok"
        shutil.rmtree(root / "server")
        assert (await _deploy_direct(root))["status"] == "ok"
        _write(root, {"server/index.ts": SERVER_OK})
        waiting = await _deploy_direct(root)
        assert waiting["status"] == "pending approval" and waiting["adds_server"] is True, waiting
        shutil.rmtree(root / "server")
        (root / "client" / "index.html").write_text("<p>v9</p>")
        out = await _deploy_direct(root)
        assert out["status"] == "ok" and out["superseded"] == waiting["release"], out
        await app_supervisor.stop_all()
        return first

    app_id = asyncio.run(run())["app_id"]
    app_supervisor._instances.clear()
    app_supervisor._locks.clear()
    task_store.set_deploy_state(app_id, requires_approval=True)
    (root / "client" / "index.html").write_text("<p>v10</p>")
    switch = _deploy_shared()
    assert switch["status"] == "pending approval" and "adds_server" not in switch, switch
    assert "adds_server" not in client.get(f"/v1/apps/{app_id}/deploy/status").json()
    task_store.set_deploy_state(app_id, requires_approval=False)
    (root / "app.json").write_text(json.dumps({"title": "Board", "egress": ["api.example.com"]}))
    changed = _deploy_shared()
    assert changed["status"] == "pending approval" and changed["manifest_changed"], changed
    assert "adds_server" not in changed
    assert "adds_server" not in client.get(f"/v1/apps/{app_id}/deploy/status").json()


def test_a_live_copy_that_cannot_be_read_counts_as_no_server(agent_tree, placed, healthy):
    """What cannot be read is judged closed: a live copy that is gone (the
    next copy is byte for byte the gone one, under its number) or damaged
    makes a release with a server wait."""
    gone = _shared(agent_tree, server=SERVER_OK, slug="gone")
    damaged = _shared(agent_tree, server=SERVER_OK, slug="damaged")

    async def run() -> tuple[dict, dict]:
        a = await _first_with_server(gone, "gone")
        b = await _first_with_server(damaged, "damaged")
        assert a["status"] == b["status"] == "ok", (a, b)
        await app_supervisor.stop_all()
        return a, b

    a, b = asyncio.run(run())
    app_supervisor._instances.clear()
    app_supervisor._locks.clear()
    row = task_store.get_app(a["app_id"])
    shutil.rmtree(releases.app_release_dir(row) / "1")
    out = _deploy_shared("gone")
    assert out["status"] == "pending approval" and out["adds_server"] is True, out
    row = task_store.get_app(b["app_id"])
    (releases.app_release_dir(row) / "1" / releases.MANIFEST_NAME).write_text("{}")
    (damaged / "client" / "index.html").write_text("<p>v2</p>")
    out = _deploy_shared("damaged")
    assert out["status"] == "pending approval" and out["adds_server"] is True, out


def test_the_server_is_judged_against_the_release_live_under_the_lock(agent_tree, placed, healthy):
    """A deploy that read the row while a server was live, and waited for
    the lock while a rollback took that server away, judges the release
    live when it holds the lock: its server arrives, so it waits."""
    root = _shared(agent_tree)

    async def run() -> None:
        one = await _deploy_direct(root)
        app_id = one["app_id"]
        _write(root, {"server/index.ts": SERVER_OK})
        two = await _deploy_direct(root)
        assert two["status"] == "pending approval", two
        await app_deploy.approve_pending(task_store.get_app(app_id), "alice-sub")
        (root / "server" / "index.ts").write_text(SERVER_OK.replace('"1"', '"2"'))
        lock = app_deploy._deploy_lock(app_id)
        await lock.acquire()
        deploy = asyncio.create_task(_deploy_direct(root))
        for _ in range(500):
            if lock._waiters:
                break
            await asyncio.sleep(0.01)
        back = await app_deploy.rollback_folder(task_store.get_app(app_id), by_person=True)
        assert back["release"] == 1, back
        lock.release()
        out = await deploy
        assert out["status"] == "pending approval" and out["adds_server"] is True, out
        await app_supervisor.stop_all()

    asyncio.run(run())


def test_the_rollback_reads_the_row_again_under_the_lock(agent_tree):
    """The route hands the rollback a row read before the lock: a release
    that started waiting since is seen, and the rollback is refused."""
    root = _shared(agent_tree)
    assert _deploy_shared()["status"] == "ok"
    (root / "client" / "index.html").write_text("<p>v2</p>")
    two = _deploy_shared()
    assert two["status"] == "ok", two
    stale = task_store.get_app(two["app_id"])
    (root / "app.json").write_text(json.dumps({"title": "Board", "egress": ["api.example.com"]}))
    assert _deploy_shared()["status"] == "pending approval"
    with pytest.raises(app_deploy.DeployError, match="waiting for approval"):
        asyncio.run(app_deploy.rollback_folder(stale, by_person=True))
    assert releases.current_number(task_store.get_app(two["app_id"])) == 2


def test_the_pending_notification_names_the_secret_and_the_switch_before_the_server(agent_tree, monkeypatch):
    told: list[str] = []

    async def fire(title, body, **kw):
        told.append(body)
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fire)
    _shared(agent_tree)
    row = task_store.get_app(_deploy_shared()["app_id"])
    asyncio.run(app_deploy._notify_pending(row, 2, adds_server=True))
    assert told[-1].startswith("This release of the app runs its own program on your OtoDock."), told
    asyncio.run(app_deploy._notify_pending(row, 2, lowers=True, adds_server=True))
    assert told[-1].startswith("This release turns off approval for every deploy"), told
    asyncio.run(app_deploy._notify_pending(row, 2, "API_KEY is not set", lowers=True, adds_server=True))
    assert told[-1].startswith("API_KEY is not set: set it"), told


def test_a_release_with_no_server_stops_the_old_one(agent_tree, placed, healthy):
    root = _shared(agent_tree, server=SERVER_OK)

    async def run():
        one = await _first_with_server(root)
        assert one["status"] == "ok", one
        live = app_supervisor._instances.get((one["app_id"], app_supervisor.LIVE))
        assert live is not None and live.proc is not None
        shutil.rmtree(root / "server")
        assert (await _deploy_direct(root))["status"] == "ok"
        after = app_supervisor._instances.get((one["app_id"], app_supervisor.LIVE))
        await app_supervisor.stop_all()
        return live, after

    live, after = asyncio.run(run())
    assert after is None and live.state == app_supervisor.STOPPED


def test_a_deploy_that_stops_after_its_cut_leaves_no_copy_and_rolls_back_to_what_served(agent_tree, placed,
                                                                                       monkeypatch):
    from services.apps import app_render
    root = _shared(agent_tree)
    order: list[str] = []
    real_seed, real_cut = releases.seed_served, releases.cut_folder_release
    monkeypatch.setattr(releases, "seed_served", lambda row: (order.append("seed"), real_seed(row))[1])
    monkeypatch.setattr(releases, "cut_folder_release",
                        lambda *a, **k: (order.append("cut"), real_cut(*a, **k))[1])

    async def run():
        one = await _deploy_direct(root)
        assert order == ["seed", "cut"]
        assert one["status"] == "ok", one
        row = task_store.get_app(one["app_id"])
        assert releases.served(row) == {1}
        (root / "client" / "index.html").write_text("<p>broken render</p>")

        async def stops(*a, **k):
            raise RuntimeError("the render stopped")

        real = app_render.render_tree
        monkeypatch.setattr(app_render, "render_tree", stops)
        with pytest.raises(RuntimeError):
            await _deploy_direct(root)
        assert not (releases.app_release_dir(row) / "2").exists()
        monkeypatch.setattr(app_render, "render_tree", real)
        (root / "client" / "index.html").write_text("<p>three</p>")
        three = await _deploy_direct(root)
        return one["app_id"], three

    app_id, three = asyncio.run(run())
    row = task_store.get_app(app_id)
    assert three["status"] == "ok" and releases.previous_number(row) == 1
    (releases.app_release_dir(row) / releases.SERVED_NAME).write_text("x")
    with pytest.raises(app_deploy.DeployError, match="record of this app's releases is damaged"):
        asyncio.run(app_deploy.rollback_folder(row, by_person=True))


def test_a_row_with_2_0_copies_is_seeded_at_its_first_deploy(agent_tree, placed, monkeypatch):
    """Copies on disk with no record of what served, as 2.0 left them, one of
    them never taken live: the first deploy since counts them as 2.0 did,
    even one that stops after its cut, the copy a deploy cuts goes on the
    record only by going live, and a roll back can bring back the copy 2.0
    counted."""
    from services.apps import app_render
    root = _shared(agent_tree)

    async def stops(*a, **k):
        raise RuntimeError("the render stopped")

    async def run() -> str:
        for i in (1, 2):
            (root / "client" / "index.html").write_text(f"<p>{i}</p>")
            assert (await _deploy_direct(root))["status"] == "ok"
        row = task_store.get_app_by_slug(AGENT, "", "board")
        (root / "client" / "index.html").write_text("<p>cut by 2.0</p>")
        releases.cut_folder_release(row, root)
        (releases.app_release_dir(row) / releases.SERVED_NAME).unlink()
        real = app_render.render_tree
        monkeypatch.setattr(app_render, "render_tree", stops)
        (root / "client" / "index.html").write_text("<p>stopped</p>")
        with pytest.raises(RuntimeError):
            await _deploy_direct(root)
        assert releases.served(task_store.get_app(row["id"])) == {1, 2, 3}
        monkeypatch.setattr(app_render, "render_tree", real)
        (root / "client" / "index.html").write_text("<p>4</p>")
        four = await _deploy_direct(root)
        assert four["status"] == "ok" and four["release"] == 4, four
        return row["id"]

    row = task_store.get_app(asyncio.run(run()))
    assert releases.served(row) == {1, 2, 3, 4} and releases.previous_number(row) == 3
    assert asyncio.run(app_deploy.rollback_folder(row, by_person=True))["release"] == 3


def test_a_go_live_that_stops_after_its_server_started_stops_that_server(agent_tree, placed, healthy,
                                                                          monkeypatch):
    """When pointing the row fails after the new release's server started,
    that server stops with the copy it runs from: the row still names the
    release before, which the next open starts again."""
    root = _shared(agent_tree, server=SERVER_OK)

    async def run() -> None:
        await _first_with_server(root)
        row = task_store.get_app_by_slug(AGENT, "", "board")
        task_store.set_deploy_state(row["id"], requires_approval=False)
        assert app_supervisor.get(row["id"]) is not None
        _write(root, {"client/notes.txt": "two"})

        def full(*a, **k):
            raise OSError("no space left on the disk")
        monkeypatch.setattr(releases, "point_to", full)
        with pytest.raises(OSError):
            await _deploy_direct(root)
        assert app_supervisor.get(row["id"]) is None, "the server started from the dropped copy stops"
        assert not (releases.app_release_dir(row) / "2").exists()
        assert releases.current_number(task_store.get_app(row["id"])) == 1
        await app_supervisor.stop_all()

    asyncio.run(run())


def test_the_agents_rollback_never_brings_back_a_server_the_live_release_has_not(agent_tree, placed, healthy):
    """The agent's rollback_app from a release without a server back to one
    with a server is refused with a sentence; the person's Roll back from
    the menu does it."""
    root = _shared(agent_tree, server=SERVER_OK)

    async def run() -> str:
        one = await _first_with_server(root)
        assert one["status"] == "ok", one
        shutil.rmtree(root / "server")
        assert (await _deploy_direct(root))["status"] == "ok"
        await app_supervisor.stop_all()
        return one["app_id"]

    app_id = asyncio.run(run())
    app_supervisor._instances.clear()
    app_supervisor._locks.clear()
    row = client.get(f"/v1/apps/{app_id}").json()
    assert row["has_server"] is False and "rollback_adds_server" not in row, row
    r = _hook("rollback", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED)
    assert r.status_code == 409, r.text
    assert "A person rolls it back from the app's menu." in r.json()["detail"]
    assert releases.current_number(task_store.get_app(app_id)) == 2
    r = client.post(f"/v1/apps/{app_id}/rollback")
    assert r.status_code == 200 and r.json()["release"] == 1, r.text


def test_code_that_adds_a_server_runs_before_approval_on_empty_data_and_reaches_no_site(
        agent_tree, placed, healthy, monkeypatch):
    """The deploy's render of a release that adds a server, and the preview
    of such a working tree at every start, run as code a person has not
    approved: on empty data, and with none of the approved sites. Once a
    person approved the release that brings it, the preview reaches them."""
    from services.apps import app_render
    seen: list[tuple[bool, bool]] = []

    async def recording(row, tree_dir, *, approved, seed):
        seen.append((approved, seed))
        return app_render.RenderReport()

    monkeypatch.setattr(app_render, "render_tree", recording)
    monkeypatch.setattr(app_supervisor, "_allow_hosts", lambda row, hosts=None: ["203.0.113.7"])
    root = _shared(agent_tree, {"title": "Board", "egress": ["api.example.com"]})
    first = _deploy_shared()
    app_id = first["app_id"]
    assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code == 200
    row = task_store.get_app(app_id)
    data = releases.app_data_dir(row)
    data.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data / "app.db")
    con.execute("CREATE TABLE t (x)")
    con.commit()
    con.close()
    (root / "client" / "index.html").write_text("<p>v2</p>")
    assert _deploy_shared()["status"] == "ok"
    assert seen[-1] == (True, True), seen                     # code that goes live unasked
    _write(root, {"server/index.ts": SERVER_OK})
    assert _deploy_shared()["status"] == "pending approval"
    assert seen[-1] == (False, False), seen

    def last_start() -> str:
        return json.dumps(placed.of("app_server_start")[-1])

    async def run() -> None:
        await app_deploy.cut_preview(task_store.get_app(app_id), root)
        assert not (releases.preview_dir(row) / "data" / "app.db").exists()
        await app_supervisor.start(task_store.get_app(app_id), app_supervisor.PREVIEW)
        assert "203.0.113.7" not in last_start()
        await app_supervisor.stop(app_id, app_supervisor.PREVIEW)
        await app_supervisor.ensure_up(task_store.get_app(app_id), app_supervisor.PREVIEW)
        assert "203.0.113.7" not in last_start()
        await app_deploy.approve_pending(task_store.get_app(app_id), "alice-sub")
        assert "203.0.113.7" in last_start()                   # the live server, approved
        await app_deploy.cut_preview(task_store.get_app(app_id), root)
        await app_supervisor.start(task_store.get_app(app_id), app_supervisor.PREVIEW)
        assert "203.0.113.7" in last_start()
        await app_supervisor.stop_all()

    asyncio.run(run())


def test_a_new_app_with_its_switch_on_and_a_server_names_the_server_too(agent_tree, monkeypatch):
    """A first release is judged for its server like any other: a new app
    with the approval switch on and a server waits for both, and the answer,
    the notification and the status say it brings a server."""
    told: list[str] = []

    async def fire(title, body, **kw):
        told.append(body)
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fire)
    _shared(agent_tree, {"title": "Board", "deploy_requires_approval": True}, server=SERVER_OK)
    body = _deploy_shared()
    assert body["status"] == "pending approval" and body["adds_server"] is True, body
    assert told and told[0].startswith("This release of the app runs its own program on your OtoDock."), told
    assert client.get(f"/v1/apps/{body['app_id']}/deploy/status").json()["adds_server"] is True


def test_a_new_app_whose_first_release_brings_a_server_waits_with_nothing_else_to_approve(
        agent_tree, placed, healthy, monkeypatch):
    """No app server goes live before a person said yes: a new app with an
    empty manifest and a server waits on its card, says why, starts nothing,
    and goes live with its server at the approval. A new app with no server
    goes live as before."""
    told: list[str] = []

    async def fire(title, body, **kw):
        told.append(body)
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fire)
    _shared(agent_tree, server=SERVER_OK)
    body = _deploy_shared()
    assert body["status"] == "pending approval" and body["adds_server"] is True, body
    assert body["manifest_changed"] is False and body["live_release"] == 0, body
    assert told == ["This release of the app runs its own program on your OtoDock. Open the app to approve "
                    "or reject it."], told
    app_id = body["app_id"]
    status = client.get(f"/v1/apps/{app_id}/deploy/status").json()
    assert status["adds_server"] is True and status["manifest_approved"] and status["release"] == 0, status
    assert not placed.of("app_server_start")

    async def run() -> None:
        out = await app_deploy.approve_pending(task_store.get_app(app_id), "alice-sub")
        assert out["status"] == "ok" and out["release"] == 1, out
        assert app_supervisor.get(app_id).state == "up" and len(placed.of("app_server_start")) == 1
        await app_supervisor.stop_all()

    asyncio.run(run())
    plain = _shared(agent_tree, slug="plain")
    assert plain.is_dir()
    assert _deploy_shared("plain")["status"] == "ok"


def test_an_unpinned_app_deployed_again_with_its_server_waits_again(agent_tree, placed, healthy):
    """The agent's hard unpin removes the row and its approval: the next
    deploy is a new app's first release, so its server waits once more."""
    root = _shared(agent_tree, server=SERVER_OK)

    async def run() -> None:
        await _first_with_server(root)
        await app_supervisor.stop_all()

    asyncio.run(run())
    app_supervisor._instances.clear()
    app_supervisor._locks.clear()
    assert _hook("unpin", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED).json()["status"] == "ok"
    again = _deploy_shared()
    assert again["status"] == "pending approval" and again["adds_server"] is True, again


def test_the_agents_rollback_between_two_releases_with_a_server_goes_on(agent_tree, placed, healthy):
    """The refusal reads the live release too: from a release with a server
    back to an older one with a server, the agent's rollback_app works as in
    1.9.1."""
    root = _shared(agent_tree, server=SERVER_OK)

    async def run() -> str:
        one = await _first_with_server(root)
        assert one["status"] == "ok", one
        (root / "server" / "index.ts").write_text(SERVER_OK.replace('"1"', '"2"'))
        assert (await _deploy_direct(root))["status"] == "ok"
        await app_supervisor.stop_all()
        return one["app_id"]

    app_id = asyncio.run(run())
    app_supervisor._instances.clear()
    app_supervisor._locks.clear()
    r = _hook("rollback", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED)
    assert r.status_code == 200 and r.json()["release"] == 1, r.text
    assert releases.current_number(task_store.get_app(app_id)) == 1


def test_a_deploy_that_read_no_row_judges_the_release_a_deploy_before_it_took_live(agent_tree, monkeypatch):
    """Two first deploys of one new slug: the one that read no row before the
    lock finds, under the lock, a client-only release the other took live.
    Its server arrives, so it waits."""
    root = _shared(agent_tree)
    first = _deploy_shared()
    assert first["status"] == "ok", first
    _write(root, {"server/index.ts": SERVER_OK})
    real = task_store.get_app_by_slug
    monkeypatch.setattr(task_store, "get_app_by_slug",
                        lambda agent, username, slug: None if slug == "board" else real(agent, username, slug))
    body = _deploy_shared()
    assert body["status"] == "pending approval" and body["adds_server"] is True, body
    assert releases.current_number(task_store.get_app(first["app_id"])) == 1


def test_the_approval_names_the_copy_the_card_showed_by_its_tree(agent_tree):
    """A number is handed out again after a reject: the card's click names
    the waiting copy's tree too, so it never takes another copy live. A
    click without it works as before."""
    root = _shared(agent_tree, MEDIA_APP)
    first = _deploy_shared()
    app_id = first["app_id"]
    shown = client.get(f"/v1/apps/{app_id}/deploy/status").json()["pending_sha"]
    assert shown
    assert client.post(f"/v1/apps/{app_id}/deploy/reject").status_code == 200
    (root / "client" / "index.html").write_text("<p>another copy</p>")
    second = _deploy_shared()
    assert second["release"] == first["release"], second
    sig = task_store.manifest_sig(task_store.get_app(app_id))
    r = client.post(f"/v1/apps/{app_id}/deploy/approve", json={"release": second["release"], "sig": sig,
                                                                "sha": shown})
    assert r.status_code == 409 and "Review it again." in r.json()["detail"], r.text
    now = client.get(f"/v1/apps/{app_id}/deploy/status").json()["pending_sha"]
    assert now and now != shown
    r = client.post(f"/v1/apps/{app_id}/deploy/approve", json={"release": second["release"], "sig": sig,
                                                                "sha": now})
    assert r.status_code == 200, r.text


def test_pull_folder_refuses_a_file_changed_on_the_computer_too(agent_tree, monkeypatch):
    """What would be copied is not what the person sees there: nothing changes."""
    from core.remote import remote_file_flow as rff
    listing = ["users/alice/workspace/apps/board/app.json"]

    async def fake_list(sid, prefix, *, report_skipped=False):
        return _entries(listing)

    async def left(sid, rel, clash=None):
        clash.append((rel, True))
        p = agent_tree / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}")
        return p

    class Info:
        agent_name = AGENT

    monkeypatch.setattr(rff, "list_remote_entries", fake_list)
    monkeypatch.setattr(rff, "pull_through", left)
    monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: Info())
    monkeypatch.setattr(rff, "write_back_allowed", _may_write_back)
    with pytest.raises(app_deploy.DeployError,
                       match="app.json was changed here and on the computer. It can be written after the next "
                             "sync. Nothing was changed."):
        asyncio.run(app_deploy.pull_folder("sid", "users/alice/workspace/apps/board"))


def test_a_picture_of_a_folder_never_deployed_says_what_to_do(agent_tree):
    """``screenshot_app`` on a slug with no row answers what to do, never a
    bare not-found; the check still smoke-starts such a folder."""
    _folder(agent_tree)
    r = _hook("screenshot", {"slug": "board"})
    assert r.status_code == 404
    assert r.json()["detail"] == "Deploy the app first, or call check_app."


def test_a_picture_as_the_person_needs_the_live_app_their_chat_and_a_pause(agent_tree, monkeypatch):
    """``screenshot_app(as_person=true)`` draws the live release as the
    person ``person_render`` names, and refuses with its sentence otherwise;
    a second ask in that chat within 20 seconds is told to wait."""
    from api.hooks import app_deploy as hook
    from services.apps import app_render, person_render
    _folder(agent_tree, "board")
    assert _hook("deploy", {"slug": "board"}).json()["status"] == "ok"
    r = _hook("screenshot", {"slug": "board", "as_person": True})
    assert r.status_code == 400 and r.json()["detail"] == hook.AS_PERSON_LIVE

    async def refused(sid, row):
        return person_render.NOT_THEIR_CHAT
    monkeypatch.setattr(person_render, "person_of_chat", refused)
    r = _hook("screenshot", {"slug": "board", "source": "live", "as_person": True})
    assert r.status_code == 403 and r.json()["detail"] == person_render.NOT_THEIR_CHAT
    drawn: list[str] = []

    async def found(sid, row):
        return person_render.PersonOfChat("alice-sub", {"id": f"chat-of-{sid}"})

    async def live(row, *, approved, person=""):
        drawn.append(person)
        return app_render.RenderReport(status="ok", ready=True)
    monkeypatch.setattr(person_render, "person_of_chat", found)
    monkeypatch.setattr(app_render, "render_live", live)
    from api.apps import apps as apps_api
    apps_api._fire_rate.clear()
    r = _hook("screenshot", {"slug": "board", "source": "live", "as_person": True})
    assert r.status_code == 200 and r.json()["render"]["status"] == "ok" and drawn == ["alice-sub"]
    r = _hook("screenshot", {"slug": "board", "source": "live", "as_person": True})
    assert r.status_code == 429 and r.json()["detail"] == hook.PERSON_RENDER_PACE and drawn == ["alice-sub"]


def test_an_apps_description_is_stored_cut_and_outside_the_signature(agent_tree):
    """app.json's description is stored as its first line, cut at 200
    characters and never refused; a release that changes only it keeps the
    approval; describe returns it."""
    from api.apps import app_bindings
    from services.apps.app_json import _description
    assert _description("Sells tickets.\nSecond line") == "Sells tickets."
    assert _description("  " + "x" * 300) == "x" * 200
    assert _description(42) == "" and _description("") == ""
    manifest = {"title": "Board", "description": "Shows the board.\nignored",
                "actions": [{"id": "go", "label": "Go", "type": "send_prompt", "prompt": "go"}]}
    _folder(agent_tree, manifest=manifest)
    r = _hook("deploy", {"slug": "board"})
    assert r.status_code == 200, r.text
    row = task_store.get_app(r.json()["app_id"])
    assert row["description"] == "Shows the board."
    task_store.approve_app_actions(row["id"], task_store.manifest_sig(row), "alice-sub")
    sig = task_store.manifest_sig(row)
    _folder(agent_tree, manifest={**manifest, "description": "Shows the board, now in color."})
    assert _hook("deploy", {"slug": "board"}).status_code == 200
    row = task_store.get_app(row["id"])
    assert row["description"] == "Shows the board, now in color."
    assert task_store.manifest_sig(row) == sig and task_store.app_actions_approved(row)
    assert app_bindings.describe(row)["description"] == "Shows the board, now in color."
