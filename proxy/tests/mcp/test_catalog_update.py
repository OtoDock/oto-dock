"""One update of a catalog app (``services/community/catalog_apps.py``): every
copy's lineage written once before the record moves, a manager's update that
moves every untouched copy at once, an edited copy never overwritten and its
card's merge and replace (``services/apps/app_follow.py``'s catalog source)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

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
    asyncio_run,
    client,
)


@pytest.fixture
def _clean_overrides():
    from app import app as _app
    from auth.providers import get_current_user
    yield
    _app.dependency_overrides.pop(get_current_user, None)


ME = {"title": "Board", "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}]}


def _v2(tmp_path, v1_folder, *, html: str = "<p>board v2</p>", version: str = "1.1.0", manifest=None,
        **entry_words):
    """The entry's next version in a catalog of its own, its registry item
    and the two catalog reads patched to it."""
    root = tmp_path / "v2"
    folder = root / "apps" / v1_folder.name
    shutil.copytree(v1_folder, folder)
    (folder / "app" / "client" / "index.html").write_text(html)
    if manifest is not None:
        (folder / "app" / "app.json").write_text(json.dumps(manifest))
    entry = json.loads((folder / "entry.json").read_text())
    (folder / "entry.json").write_text(json.dumps({**entry, "version": version, **entry_words}))
    item = _registry_item(folder)

    async def extract(slug):
        out = tmp_path / f"x2-{len(list(tmp_path.glob('x2-*')))}"
        shutil.copytree(root, out)
        return out / "apps" / slug, None

    return item, (patch("services.community.community_agents_catalog.fetch_registry",
                        new=AsyncMock(return_value={"agents": [], "apps": [item]})),
                  patch("services.community.community_agents_catalog.fetch_and_extract_entry", new=extract))


def _update(item, *, agent=AGENT, **over):
    body = {"sig": item["sig"], "kind": item["kind"], "approve": True, **over}
    return client.post(f"/v1/agents/{agent}/apps/from-community/{item['slug']}/update", json=body)


def _follow(row: dict) -> dict:
    return json.loads(row.get("follows") or "{}")


def _member_app(tmp_path, *, manifest=ME, installer=("ann-sub", "admin", "manager"), server=False):
    """An app for each member installed by ``installer``, Bob a member with
    his own copy."""
    from services.community import template_app_seeder as seeder
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=manifest, server=server)
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person(*installer))
        # A keyed program's first release waits for a person (decision 57).
        assert _install(item, approve_server=server).json()["status"] in (("seeded", "pending") if server else ("seeded",))
    _person("bob-sub", "member", "viewer")
    with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio_run(seeder.seed_user_copy(AGENT, "bob-sub", "hiring-board"))
    return item, tmp_path / "src" / "apps" / "hiring-board"


def _row(username: str) -> dict:
    from storage import database as db
    row = db.get_app_by_slug(AGENT, username, "hiring-board")
    assert row is not None
    return row


def _edit(username: str) -> None:
    import config
    (config.get_agent_dir(AGENT) / "users" / username / "workspace" / "apps" / "hiring-board" / "client"
     / "index.html").write_text("<p>Bob's own board</p>")


def test_every_copy_gets_its_lineage_once_before_the_record_moves(temp_db, tmp_path, _clean_overrides):
    from services.apps import releases
    from services.community import catalog_apps, template_app_seeder as seeder
    from storage.apps import db_apps
    item, _src = _member_app(tmp_path)
    _person("cal-sub", "member", "viewer")
    with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio_run(seeder.seed_user_copy(AGENT, "cal-sub", "hiring-board"))
    # Copies cut before half 2 hold no lineage, and the record was never
    # judged; Cal's copy follows another agent's app.
    link = json.dumps({"agent": "other", "slug": "board", "id": "x", "release": 1, "copy_release": 1})
    for who in ("ann", "bob"):
        db_apps.set_follows(_row(who)["id"], "")
    db_apps.set_follows(_row("cal")["id"], link)
    with get_conn() as conn:
        conn.execute("UPDATE catalog_apps SET lineage_done = FALSE")
        conn.commit()
    _edit("bob")
    record = db_catalog_apps.get(AGENT, "hiring-board")
    assert catalog_apps.write_lineages(AGENT, record) == 2
    assert _follow(_row("ann")) == {"catalog": 1, "sig": item["sig"],
                                    "copy_release": releases.highest_number(_row("ann"))}
    assert _follow(_row("bob")) == {"catalog": 1, "sig": item["sig"], "copy_release": 0}
    assert _row("cal")["follows"] == link
    # Judged once: a row with no lineage after the mark is not judged again.
    db_apps.set_follows(_row("ann")["id"], "")
    assert catalog_apps.write_lineages(AGENT, db_catalog_apps.get(AGENT, "hiring-board")) == 0
    assert _row("ann")["follows"] == ""


def test_an_admins_update_moves_every_untouched_member_copy_at_once(temp_db, tmp_path, _clean_overrides):
    from services.apps import app_follow
    from storage import database as db
    item, src = _member_app(tmp_path)
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        r = _update(v2)
    assert r.status_code == 200, r.text
    body = r.json()
    assert sorted(body["replaced"]) == ["the app 'hiring-board' of ann", "the app 'hiring-board' of bob"]
    for who in ("ann", "bob"):
        row = _row(who)
        assert db.app_actions_approved(row) and _follow(row)["sig"] == v2["sig"]
        assert app_follow.state(row)["update"] is None
    record = db_catalog_apps.get(AGENT, "hiring-board")
    assert (record["version"], record["item"]["sig"], record["consent"]["sig"]) == ("1.1.0", v2["sig"], v2["sig"])


def test_a_managers_update_moves_a_members_copy_to_wait_for_that_member(temp_db, tmp_path, _clean_overrides):
    from storage import database as db
    _item, src = _member_app(tmp_path, installer=(MANAGER, "member", "manager"))
    v2, (reg, ext) = _v2(tmp_path, src)
    told = AsyncMock(return_value=[])
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=told):
        _as(_person(MANAGER, "member", "manager"))
        body = _update(v2).json()
    # A copy whose new version waits is named as waiting, never as updated.
    assert "the app 'hiring-board' of bob" not in body["replaced"] and "hiring-board (bob)" in body["pending_apps"]
    bob = _row("bob")
    assert int(bob["pending_release"]) and not db.app_actions_approved(bob)
    # The waiting version is the approval on Bob's app itself, and his notice opens it.
    assert any(c.kwargs.get("target") == "bob-sub" and c.kwargs.get("href") == f"/apps/{bob['id']}"
               for c in told.call_args_list), told.call_args_list


def test_an_edited_member_copy_is_never_overwritten_and_its_card_offers_the_merge(
        temp_db, tmp_path, _clean_overrides):
    import config
    from services.apps import app_follow, releases
    _item, src = _member_app(tmp_path)
    _edit("bob")
    before = releases.highest_number(_row("bob"))
    v2, (reg, ext) = _v2(tmp_path, src)
    told = AsyncMock()
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=told):
        _as(_person("ann-sub", "admin", "manager"))
        body = _update(v2).json()
    assert {"what": "the app 'hiring-board' of bob", "reason": "edited, its card offers a merge",
            "path": "", "new_path": ""} in body["kept"]
    bob = _row("bob")
    folder = config.get_agent_dir(AGENT) / "users" / "bob" / "workspace" / "apps" / "hiring-board"
    assert (folder / "client" / "index.html").read_text() == "<p>Bob's own board</p>"
    assert releases.highest_number(bob) == before
    titles = [c.kwargs.get("title") for c in told.call_args_list if c.kwargs.get("target") == "bob-sub"]
    assert titles == ["A new version of Board"]
    follow = _follow(bob)
    assert follow["copy_release"] == 0 and follow["base"] == "1.0.0"
    assert (releases.app_release_dir(bob) / app_follow.BASE_DIRNAME / "client" / "index.html").read_text() \
        == "<p>board</p>"
    state = app_follow.state(bob)
    assert state["source"]["catalog"] is True and state["update"]["mode"] == app_follow.MODE_MERGE
    assert state["update"]["version"] == "1.1.0"
    bobu = _person("bob-sub", "member", "viewer")
    why = app_follow.refusal(bob, bobu, app_follow.MODE_UPDATE)
    assert why is not None and why.detail.startswith("This app has changes of its own.")
    # The merge: the catalog's version and the version Bob stands at, beside his copy.
    out = asyncio_run(app_follow.stage_merge(bob, bobu))
    staged = config.get_agent_dir(AGENT) / out["path"].lstrip("/")
    assert staged.name == "hiring-board.catalog-v1.1.0"
    assert (staged / "client" / "index.html").read_text() == "<p>board v2</p>"
    assert (config.get_agent_dir(AGENT) / out["base_path"].lstrip("/") / "client" / "index.html").read_text() \
        == "<p>board</p>"
    assert out["ask"].startswith("Merge version 1.1.0 of Board from the community catalog")
    assert app_follow.state(_row("bob"))["update"]["mode"] == app_follow.MODE_ASKED
    # Another member may not move Bob's copy.
    other = _person("cal-sub", "member", "viewer")
    assert app_follow.refusal(_row("bob"), other, app_follow.MODE_REPLACE).status == 403


def _bob_release(files: dict[str, str]) -> dict:
    """A release of Bob's copy from his working folder with ``files``
    written, approved by Bob."""
    import config
    from services.apps import app_deploy
    folder = config.get_agent_dir(AGENT) / "users" / "bob" / "workspace" / "apps" / "hiring-board"
    for rel, text in files.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(text)
    asyncio_run(app_deploy.deploy_folder(AGENT, "bob", "bob-sub", "hiring-board", folder,
                                         "users/bob/workspace/apps/hiring-board", cold=True))
    if int(_row("bob").get("pending_release") or 0):
        asyncio_run(app_deploy.approve_pending(_row("bob"), "bob-sub"))
    return _row("bob")


def _bob_merged_once(tmp_path):
    """Bob's copy with a change of his own, version 1.1.0 merged into it by
    his agent; answers the entry's source folder and Bob."""
    from services.apps import app_follow
    _item, src = _member_app(tmp_path)
    bob = _person("bob-sub", "member", "viewer")
    _bob_release({"client/mine.js": "mine()"})
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        assert _update(v2).status_code == 200
    asyncio_run(app_follow.stage_merge(_row("bob"), bob))
    _bob_release({"client/index.html": "<p>board v2</p>"})
    assert app_follow.state(_row("bob"))["update"] is None
    return src, bob


def _next_version_while_hidden(tmp_path, src, html: str, version: str) -> None:
    """The record moves to ``version`` while Bob's copy is hidden, so the
    update leaves it and his card offers the version."""
    from storage import database as db
    db.set_template_state(_row("bob")["id"], "", hidden=True)
    nxt, (reg, ext) = _v2(tmp_path / version, src, html=html, version=version)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        assert _update(nxt).status_code == 200
    db.set_template_state(_row("bob")["id"], "", hidden=False)


def test_a_merged_catalog_copy_takes_the_next_version_as_a_merge_from_the_merged_version(
        temp_db, tmp_path, _clean_overrides):
    """A merge leaves the copy with changes of its own: its card offers the
    next version as a merge, from the merged version as its base, and its
    Update is refused."""
    import config
    from services.apps import app_follow, releases
    src, bob = _bob_merged_once(tmp_path)
    follow = _follow(_row("bob"))
    assert (follow["copy_release"], follow["base"]) == (0, "1.1.0")
    assert (releases.app_release_dir(_row("bob")) / app_follow.BASE_DIRNAME / "client" / "index.html").read_text() \
        == "<p>board v2</p>"
    _next_version_while_hidden(tmp_path, src, "<p>board v3</p>", "1.2.0")
    state = app_follow.state(_row("bob"))
    assert (state["update"]["mode"], state["update"]["version"]) == (app_follow.MODE_MERGE, "1.2.0")
    why = app_follow.refusal(_row("bob"), bob, app_follow.MODE_UPDATE)
    assert why is not None and why.detail.startswith("This app has changes of its own.")
    out = asyncio_run(app_follow.stage_merge(_row("bob"), bob))
    assert (config.get_agent_dir(AGENT) / out["base_path"].lstrip("/") / "client" / "index.html").read_text() \
        == "<p>board v2</p>"
    folder = config.get_agent_dir(AGENT) / "users" / "bob" / "workspace" / "apps" / "hiring-board"
    assert (folder / "client" / "mine.js").read_text() == "mine()"


def test_a_merge_that_settles_after_the_record_moved_on_keeps_no_base(temp_db, tmp_path, _clean_overrides):
    """The record moved past the merged version before the merged release
    came: the copy keeps no base rather than a version it never merged."""
    from services.apps import app_follow, releases
    _item, src = _member_app(tmp_path)
    bob = _person("bob-sub", "member", "viewer")
    _bob_release({"client/mine.js": "mine()"})
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        assert _update(v2).status_code == 200
    asyncio_run(app_follow.stage_merge(_row("bob"), bob))
    _next_version_while_hidden(tmp_path, src, "<p>board v3</p>", "1.2.0")
    _bob_release({"client/index.html": "<p>board v2</p>"})
    state = app_follow.state(_row("bob"))
    assert (state["update"]["mode"], state["update"]["version"]) == (app_follow.MODE_MERGE, "1.2.0")
    follow = _follow(_row("bob"))
    assert follow["copy_release"] == 0 and "base" not in follow
    assert not (releases.app_release_dir(_row("bob")) / app_follow.BASE_DIRNAME).exists()


def test_a_merged_catalog_copy_replaced_takes_the_next_version_plainly(temp_db, tmp_path, _clean_overrides):
    """Replace puts the catalog's version over a merged copy, and the
    version after it is a plain update again."""
    from services.apps import app_deploy, app_follow
    src, bob = _bob_merged_once(tmp_path)
    _next_version_while_hidden(tmp_path, src, "<p>board v3</p>", "1.2.0")
    with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio_run(app_follow.replace(_row("bob"), bob))
    asyncio_run(app_deploy.approve_pending(_row("bob"), "bob-sub"))
    assert app_follow.state(_row("bob"))["update"] is None
    assert _follow(_row("bob"))["copy_release"] > 0
    assert "base" not in _follow(_row("bob"))
    _next_version_while_hidden(tmp_path, src, "<p>board v4</p>", "1.3.0")
    state = app_follow.state(_row("bob"))
    assert (state["update"]["mode"], state["update"]["version"]) == (app_follow.MODE_UPDATE, "1.3.0")


def test_a_copy_replaced_after_a_merge_and_changed_again_merges_from_the_replaced_version(
        temp_db, tmp_path, _clean_overrides):
    """Merged at 1.1.0, replaced with 1.2.0, changed again: version 1.3.0
    is merged from 1.2.0, the version the copy stands at."""
    from services.apps import app_deploy, app_follow, releases
    src, bob = _bob_merged_once(tmp_path)
    _next_version_while_hidden(tmp_path, src, "<p>board v3</p>", "1.2.0")
    with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio_run(app_follow.replace(_row("bob"), bob))
    asyncio_run(app_deploy.approve_pending(_row("bob"), "bob-sub"))
    assert app_follow.state(_row("bob"))["update"] is None
    _bob_release({"client/mine.js": "mine again()"})
    v4, (reg, ext) = _v2(tmp_path / "1.3.0", src, html="<p>board v4</p>", version="1.3.0")
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        assert _update(v4).status_code == 200
    assert _follow(_row("bob"))["base"] == "1.2.0"
    assert (releases.app_release_dir(_row("bob")) / app_follow.BASE_DIRNAME / "client" / "index.html").read_text() \
        == "<p>board v3</p>"
    out = asyncio_run(app_follow.stage_merge(_row("bob"), bob))
    assert out["ask"].startswith("Merge version 1.3.0 of Board from the community catalog")


def test_replace_puts_the_catalogs_version_over_an_edited_copy_held_for_its_person(
        temp_db, tmp_path, _clean_overrides):
    import config
    from services.apps import app_deploy, app_follow, releases
    _item, src = _member_app(tmp_path)
    _edit("bob")
    folder = config.get_agent_dir(AGENT) / "users" / "bob" / "workspace" / "apps" / "hiring-board"
    # Bob's agent deployed its change: a release holds it.
    deployed = asyncio_run(app_deploy.deploy_folder(AGENT, "bob", "bob-sub", "hiring-board", folder,
                                                    "users/bob/workspace/apps/hiring-board", cold=True))
    kept = int(deployed.get("release") or releases.highest_number(_row("bob")))
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        _update(v2)
        out = asyncio_run(app_follow.replace(_row("bob"), _person("bob-sub", "member", "viewer")))
    assert out["release"] and "waits for approval" in out["text"]
    assert (folder / "client" / "index.html").read_text() == "<p>board v2</p>"
    bob = _row("bob")
    assert int(bob["pending_release"]) == out["release"] and _follow(bob)["pending"]["sig"] == v2["sig"]
    # The earlier release keeps Bob's change, so a roll back brings it back.
    assert "Bob's own board" in (releases.app_release_dir(bob) / str(kept) / "client" / "index.html").read_text()


def test_replace_refuses_a_change_no_release_holds(temp_db, tmp_path, _clean_overrides):
    """A change written to the folder and never deployed is in no release:
    Replace would lose it, so it refuses, as Update does."""
    import config
    from services.apps import app_follow
    _item, src = _member_app(tmp_path)
    _edit("bob")
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        _update(v2)
        with pytest.raises(app_follow.FollowRefused) as refused:
            asyncio_run(app_follow.replace(_row("bob"), _person("bob-sub", "member", "viewer")))
    assert refused.value.status == 409
    assert str(refused.value.detail) == ("This app has changes that were never released. "
                                         "Ask the agent to deploy them first, or to merge.")
    folder = config.get_agent_dir(AGENT) / "users" / "bob" / "workspace" / "apps" / "hiring-board"
    assert (folder / "client" / "index.html").read_text() == "<p>Bob's own board</p>"


def test_a_copy_that_stopped_following_keeps_its_version(temp_db, tmp_path, _clean_overrides):
    from services.apps import app_follow, releases
    _item, src = _member_app(tmp_path)
    before = releases.highest_number(_row("bob"))
    app_follow.stop(_row("bob"))
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        body = _update(v2).json()
    assert {"what": "the app 'hiring-board' of bob", "reason": "it stopped following the catalog",
            "path": "", "new_path": ""} in body["kept"]
    assert _follow(_row("bob")) == {"catalog": 1, "stopped": True}
    assert releases.highest_number(_row("bob")) == before


def test_a_catalog_copy_sends_nothing_back(temp_db, tmp_path, _clean_overrides):
    from services.apps import app_follow
    _member_app(tmp_path)
    with pytest.raises(app_follow.FollowRefused) as exc:
        asyncio_run(app_follow.send_back(_row("bob"), _person("bob-sub", "member", "viewer")))
    assert exc.value.detail == ("This app came from the community catalog. Changes go back to the catalog by "
                                "its own review.")
    # The card's own check before it draws the move says the same.
    why = app_follow.refusal(_row("bob"), _person("bob-sub", "member", "viewer"), app_follow.MOVE_SEND)
    assert why is not None and why.detail == exc.value.detail


def test_browses_update_is_a_managers_and_needs_a_newer_version(temp_db, tmp_path, _clean_overrides):
    item, src = _member_app(tmp_path)
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [], "apps": [item]})):
        _as(_person("ann-sub", "admin", "manager"))
        r = _update(item)
        assert r.status_code == 409 and r.json()["detail"] == "This app has no newer version from the community catalog."
        _as(_person("bob-sub", "member", "viewer"))
        assert _update(item).status_code == 403
    db_catalog_apps.upsert(AGENT, "home", template="ops-team", entry="home", kind="user", version="1",
                           item={"slug": "home"}, consent={}, installed_by="")
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext:
        _as(_person("ann-sub", "admin", "manager"))
        r = client.post(f"/v1/agents/{AGENT}/apps/from-community/home/update",
                        json={"sig": v2["sig"], "kind": "user", "approve": True})
    assert r.status_code == 409 and r.json()["detail"].endswith("It updates with the template.")


def test_an_update_with_the_box_unticked_holds_every_copys_release(temp_db, tmp_path, _clean_overrides):
    """The dialog says the app waits for approval on its card: a new page
    that every copy's standing approval would cover waits all the same."""
    from services.apps import releases
    _item, src = _member_app(tmp_path)
    live = {who: releases.current_number(_row(who)) for who in ("ann", "bob")}
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        body = _update(v2, approve=False).json()
    assert sorted(body["pending_apps"]) == ["hiring-board (ann)", "hiring-board (bob)"], body
    for who in ("ann", "bob"):
        row = _row(who)
        assert releases.current_number(row) == live[who] and int(row["pending_release"]), who
    assert db_catalog_apps.get(AGENT, "hiring-board")["consent"] == {}


def test_an_update_keeps_a_copys_data_and_dotfiles(temp_db, tmp_path, _clean_overrides):
    """The look that calls a copy untouched reads neither ``data/`` nor a
    dotfile, so the new version is written over the folder, as the card's
    Update writes it, and both stay."""
    import config
    _item, src = _member_app(tmp_path)
    folder = config.get_agent_dir(AGENT) / "users" / "bob" / "workspace" / "apps" / "hiring-board"
    (folder / "data").mkdir()
    (folder / "data" / "notes.json").write_text('{"kept": true}')
    (folder / ".local").write_text("mine")
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        body = _update(v2).json()
    assert "the app 'hiring-board' of bob" in body["replaced"], body
    assert (folder / "client" / "index.html").read_text() == "<p>board v2</p>"
    assert (folder / "data" / "notes.json").read_text() == '{"kept": true}'
    assert (folder / ".local").read_text() == "mine"


@pytest.fixture
def _fresh_locks(monkeypatch):
    """The agents' update locks of this test's own loop."""
    from services.community import community_agent_updater
    monkeypatch.setattr(community_agent_updater, "_agent_locks", {})


def _manager(sub: str = "ann-sub"):
    from types import SimpleNamespace
    return SimpleNamespace(sub=sub, can_manage_agent=lambda _agent: True)


def test_a_removal_waits_for_a_running_update(temp_db, tmp_path, _clean_overrides, _fresh_locks):
    """An update stamps the copies and writes the record back last: a
    removal at that moment waits for it, so no copy gets updates again."""
    import asyncio

    from services.community import catalog_apps
    from services.community.community_agent_updater import agent_lock
    _member_app(tmp_path)

    async def scenario() -> None:
        async with agent_lock(AGENT):
            removal = asyncio.ensure_future(catalog_apps.remove_app(AGENT, "hiring-board", _manager()))
            done, _pending = await asyncio.wait({removal}, timeout=1)
            assert not done and db_catalog_apps.get(AGENT, "hiring-board") is not None
        await removal
    asyncio_run(scenario())
    assert db_catalog_apps.get(AGENT, "hiring-board") is None


def test_an_update_reads_its_record_under_the_lock(temp_db, tmp_path, _clean_overrides, _fresh_locks):
    """An update that waited for the lock reads the record then: an app a
    manager removed meanwhile is not written back."""
    import asyncio

    from services.community import catalog_apps
    from services.community.community_agent_updater import agent_lock
    _item, src = _member_app(tmp_path)
    v2, (reg, ext) = _v2(tmp_path, src)

    async def scenario() -> None:
        async with agent_lock(AGENT):
            update = asyncio.ensure_future(catalog_apps.update_entry(
                {"agents": [], "apps": [v2]}, "hiring-board", agent=AGENT, sig=v2["sig"], kind=v2["kind"],
                approve=True, approve_server=False, u=_manager()))
            done, _pending = await asyncio.wait({update}, timeout=1)
            assert not done
            catalog_apps._forget(AGENT, "hiring-board", "user")
        with pytest.raises(catalog_apps.CatalogAppRefused) as refused:
            await update
        assert refused.value.status == 404
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio_run(scenario())
    assert db_catalog_apps.get(AGENT, "hiring-board") is None


def test_the_chat_cards_update_of_a_catalog_copy_names_its_version(monkeypatch):
    from api.cards import actions_team
    from services.apps import app_follow
    row = {"id": "a-1", "slug": "board", "title": "Crew board"}

    async def followed(_params, _u):
        return AGENT, row
    monkeypatch.setattr(actions_team, "_followed_row", followed)
    monkeypatch.setattr(app_follow, "parse", lambda _row: {"catalog": 1, "sig": "old"})
    monkeypatch.setattr(app_follow, "state", lambda _row: {
        "source": {"catalog": True, "agent_name": "the community catalog"},
        "update": {"release": 0, "version": "1.2.0", "mode": app_follow.MODE_UPDATE}})
    assert asyncio_run(actions_team._update_words({"app_slug": "board"}, None)) == {
        "title": 'Update the app "Crew board" to version 1.2.0',
        "text": ('Brings version 1.2.0 from the community catalog to "board". The app\'s data stays. A version no '
                 "manager approved for this agent waits for approval here."),
        "label": "Update"}


def test_an_update_refuses_an_entry_whose_kind_changed(temp_db, tmp_path, _clean_overrides):
    """An app for each member never turns into the team's under an update."""
    _item, src = _member_app(tmp_path)
    v2, (reg, ext) = _v2(tmp_path, src, kind="agent")
    assert v2["kind"] == "agent"
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        r = _update(v2)
    assert r.status_code == 409 and r.json()["detail"] == "This app changed in the catalog. Open it again."
    record = db_catalog_apps.get(AGENT, "hiring-board")
    assert (record["kind"], record["version"]) == ("user", "1.0.0")


KEYED = {"title": "Board", "secrets": [{"name": "TOKEN", "required": True}]}


def test_keyed_member_release_waits_for_its_owner(temp_db, tmp_path, _clean_overrides):
    """An app that holds a member's own key acts as that member: an admin's
    update puts the new version on every copy at once, the admin's own copy
    goes live under the admin's consent, and a member's copy waits for that
    member, an admin's consent for everyone notwithstanding."""
    from storage import database as db
    _item, src = _member_app(tmp_path, manifest=KEYED, server=True)
    v2, (reg, ext) = _v2(tmp_path, src, manifest={**KEYED, "title": "Board v2"})
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        body = _update(v2, approve_server=True).json()
    assert "hiring-board (bob)" in body["pending_apps"], body
    bob = _row("bob")
    assert int(bob["pending_release"]) and not db.app_actions_approved(bob)


def test_the_app_names_the_release_that_waits_when_a_later_one_replaced_the_first(
        temp_db, tmp_path, _clean_overrides):
    """Bob's first release waits for his key, and an update puts release 2
    in its place: his app says release 2 waits, never the first."""
    _item, src = _member_app(tmp_path, manifest=KEYED, server=True)
    assert int(_row("bob")["pending_release"]) == 1 and not _row("bob")["release_path"]
    v2, (reg, ext) = _v2(tmp_path, src, manifest={**KEYED, "title": "Board v2"})
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        assert _update(v2, approve_server=True).status_code == 200
    bob = _row("bob")
    assert int(bob["pending_release"]) == 2 and not bob["release_path"]
    _as(_person("bob-sub", "member", "viewer"))
    r = client.get(f"/v1/apps/{bob['id']}/html")
    assert r.status_code == 404 and "Release 2 of this app waits for approval on its card." in r.text, r.text


def test_the_sweep_tells_the_managers_once_for_each_new_version(temp_db, tmp_path, _clean_overrides):
    from services.community import catalog_apps
    _item, src = _member_app(tmp_path, installer=(MANAGER, "member", "manager"))
    # A template's app of the same entry is told by its template's notice.
    db_catalog_apps.upsert(AGENT, "crew", template="ops-team", entry="hiring-board", kind="user", version="1",
                           item={"slug": "crew"}, consent={}, installed_by="")
    v2, (reg, _ext) = _v2(tmp_path, src)
    told = AsyncMock()
    with reg, patch("services.notifications.notification_manager.fire_notification", new=told):
        catalog_apps._last_notify_sweep = float("-inf")
        assert asyncio_run(catalog_apps.maybe_notify_updates()) == 1
        call = told.call_args.kwargs
        assert (call["target"], call["title"]) == (MANAGER, "A new version of Board is ready")
        assert call["body"] == ("Version 1.1.0 is in the catalog. Cat-Agent has version 1.0.0. A manager updates it "
                                "under Apps, in the agent's settings.")
        assert call["href"] == f"/agents/{AGENT}/apps"
        catalog_apps._last_notify_sweep = float("-inf")
        assert asyncio_run(catalog_apps.maybe_notify_updates()) == 0


def test_the_sweep_tells_the_admins_of_an_agent_with_no_manager(temp_db, tmp_path, _clean_overrides):
    from services.community import catalog_apps
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=ME)
    with reg, ext:
        _as(_person("ann-sub", "admin"))
        assert _install(item).json()["status"] == "seeded"
    v2, (reg, _ext) = _v2(tmp_path, tmp_path / "src" / "apps" / "hiring-board")
    told = AsyncMock()
    with reg, patch("services.notifications.notification_manager.fire_notification", new=told):
        catalog_apps._last_notify_sweep = float("-inf")
        assert asyncio_run(catalog_apps.maybe_notify_updates()) == 1
        call = told.call_args.kwargs
        assert (call["scope"], call.get("target"), call["href"]) == ("admin", None, f"/agents/{AGENT}/apps")
        assert call["body"] == ("Version 1.1.0 is in the catalog. Cat-Agent has version 1.0.0. An admin updates it "
                                "under Apps, in the agent's settings.")
        catalog_apps._last_notify_sweep = float("-inf")
        assert asyncio_run(catalog_apps.maybe_notify_updates()) == 0


def test_a_teams_copy_comes_back_from_its_stored_copy(temp_db, tmp_path, _clean_overrides):
    import config
    from services.community import template_app_seeder as seeder
    from storage import database as db
    from storage.apps import db_apps
    _agent()
    item, (reg, ext) = _catalog(tmp_path)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).json()["status"] == "seeded"
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    db_apps.delete_app(row["id"])
    shutil.rmtree(config.get_agent_dir(AGENT) / "workspace" / "apps" / "hiring-board")
    seeder._healed.clear()
    with patch.object(seeder, "enqueue", return_value=True) as queued:
        assert seeder.heal_missing(AGENT, MANAGER, "mgr") == 1
    assert (AGENT, "", "hiring-board") in [c.args for c in queued.call_args_list]
    status, _detail = asyncio_run(seeder.heal_shared_copy(AGENT, "hiring-board"))
    assert status == "seeded" and db.get_app_by_slug(AGENT, "", "hiring-board") is not None


def test_a_copy_changed_between_the_look_and_its_write_is_kept(temp_db, tmp_path, _clean_overrides):
    """Every copy is judged first and written after, minutes apart on a large
    agent: each is judged again just before its write."""
    from services.community import catalog_apps
    _item, src = _member_app(tmp_path)
    v2, (reg, ext) = _v2(tmp_path, src)
    real = catalog_apps._tree_unchanged
    installed = db_catalog_apps.get(AGENT, "hiring-board")["item"]["sig"]
    looks: dict = {}

    def changes_after_the_look(folder, old, doc):
        # Bob's copy matches the installed version at the look, and no longer at its write.
        if "bob" in str(folder) and old is not None and old.sig == installed:
            looks[str(folder)] = looks.get(str(folder), 0) + 1
            if looks[str(folder)] > 1:
                return False
        return real(folder, old, doc)

    with reg, ext, patch.object(catalog_apps, "_tree_unchanged", side_effect=changes_after_the_look), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock(return_value=[])):
        _as(_person("ann-sub", "admin", "manager"))
        body = _update(v2).json()
    assert {"what": "the app 'hiring-board' of bob", "reason": "edited, its card offers a merge",
            "path": "", "new_path": ""} in body["kept"], body
    assert _follow(_row("bob"))["copy_release"] == 0 and not int(_row("bob")["pending_release"] or 0)


def test_a_cards_update_takes_the_version_its_consent_names(temp_db, tmp_path, _clean_overrides):
    """A member's own Update on the card brings the version the record's
    consent names."""
    from services.apps import app_follow
    from services.community import template_app_seeder as seeder
    from storage import database as db
    from tests.mcp.test_catalog_apps import (
        _live_holds,
        _other_version,
        _written_after_its_check,
        _written_during_import,
    )
    _item, src = _member_app(tmp_path)
    db.set_template_state(_row("bob")["id"], "", hidden=True)
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        assert _update(v2).status_code == 200
    db.set_template_state(_row("bob")["id"], "", hidden=False)
    stored = seeder.seed_source_dir(AGENT, "hiring-board", "user")
    seen: dict = {}
    real_put = app_follow.put_folder

    async def putting(*args, **kw):
        seen.update(tasks=kw.get("tasks") or [], triggers=kw.get("triggers") or [])
        return await real_put(*args, **kw)

    # The card checks once before the copy is made: the second check is the copy's.
    with _written_after_its_check(_other_version(stored), fire_on=2), _written_during_import(stored), \
            patch.object(app_follow, "put_folder", new=putting):
        out = asyncio_run(app_follow.take(_row("bob"), _person("bob-sub", "member", "viewer")))
    assert "runs version 1.1.0" in out["text"], out
    _live_holds(_row("bob"), v2, "<p>board v2</p>", v2["app_json"]["actions"])
    assert not [t for t in seen["tasks"] + seen["triggers"] if t.get("slug") == "other"], seen


def test_a_merge_whose_copy_cannot_be_unpacked_leaves_no_private_copy(
        temp_db, tmp_path, _clean_overrides, monkeypatch):
    import tempfile

    from services.apps import app_follow
    from services.community import catalog_apps
    _item, src = _member_app(tmp_path)
    _edit("bob")
    v2, (reg, ext) = _v2(tmp_path, src)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        assert _update(v2).status_code == 200
    own = tmp_path / "tmp"
    own.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(own))
    with patch.object(catalog_apps, "_copy_plain", side_effect=OSError("no room")), \
            pytest.raises(app_follow.FollowRefused):
        asyncio_run(app_follow.stage_merge(_row("bob"), _person("bob-sub", "member", "viewer")))
    assert list(own.iterdir()) == []


# ── a manager's update over a version the catalog check proved ──────────────

WIDER = {**ME, "egress": ["api.example.org"]}


def _signed(monkeypatch, signed_catalog, root, *, own: bool = False) -> None:
    """The entry under ``root/apps`` served as the catalog's download: in a
    list OtoDock's key signed, or from an address of the install's own."""
    from services.community import community_agents_catalog as ac, community_catalog
    files = {f"apps/{f.relative_to(root / 'apps').as_posix()}": f.read_bytes()
             for f in sorted((root / "apps").rglob("*")) if f.is_file()}
    if own:
        for name in ("TARBALL_URL", "TARBALL_FALLBACK_URL"):
            monkeypatch.setattr(ac, name, f"https://mirror.example.com/{name.lower()}.tar.gz")
        tarball = signed_catalog.pack("local-agents", {**files, "registry.json": b"{}"})
    else:
        tarball = signed_catalog.tarball("agents", files, lists={"agents": [], "apps": [{"slug": "hiring-board"}]})

    async def _get(client, url, **kw):
        return tarball
    monkeypatch.setattr(community_catalog, "get_archive", _get)


def _preview_scope(agent: str = AGENT) -> str:
    r = client.get(f"/v1/community/apps/hiring-board/preview?agent={agent}")
    assert r.status_code == 200, r.text
    return r.json()["consent_scope"]


def test_a_managers_checked_update_of_an_app_added_alone_moves_every_copy(
        temp_db, tmp_path, _clean_overrides, signed_catalog, monkeypatch):
    from storage import database as db
    _item, src = _member_app(tmp_path)
    before = dict(_row("bob"))
    v2, (reg, _ext) = _v2(tmp_path, src, manifest=WIDER)
    _signed(monkeypatch, signed_catalog, tmp_path / "v2")
    told = AsyncMock(return_value=[])
    with reg, patch("services.notifications.notification_manager.fire_notification", new=told):
        _as(_person(MANAGER, "member", "manager"))
        assert _preview_scope() == "everyone"
        r = _update(v2, consent_scope="everyone")
    assert r.status_code == 200, r.text
    bob = _row("bob")
    assert db.app_actions_approved(bob) and bob["release_path"] != before["release_path"]
    assert not int(bob.get("pending_release") or 0)
    assert db_catalog_apps.get(AGENT, "hiring-board")["consent"]["reach"] == "checked"
    assert "bob-sub" not in {c.kwargs.get("target") for c in told.call_args_list}


def test_a_cards_update_over_a_record_written_before_waits_for_its_owner(
        temp_db, tmp_path, _clean_overrides, monkeypatch):
    """The card's Update reads the copy's own manifest too: the record moved
    to a version that calls other apps while its mark was written under the
    older list, and a copy hidden then takes that version from its card. It
    waits for approval there."""
    from services.apps import app_follow
    from services.community import template_sig
    from storage import database as db
    from tests.mcp.test_catalog_apps import CALLS
    _item, src = _member_app(tmp_path)
    db.set_template_state(_row("bob")["id"], "", hidden=True)
    monkeypatch.setattr(template_sig, "OWNER_BLOCKS", ("handlers", "steps", "inbound", "secrets"))
    v2, (reg, ext) = _v2(tmp_path, src, manifest=CALLS)
    with reg, ext, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        assert _update(v2).status_code == 200
    assert db_catalog_apps.get(AGENT, "hiring-board")["item"]["owner_approval"] is False
    monkeypatch.undo()
    db.set_template_state(_row("bob")["id"], "", hidden=False)
    out = asyncio_run(app_follow.take(_row("bob"), _person("bob-sub", "member", "viewer")))
    assert "waits for approval" in out["text"] and int(_row("bob").get("pending_release") or 0)


def test_an_unticked_store_update_is_never_refused_for_its_scope(
        temp_db, tmp_path, _clean_overrides, signed_catalog, monkeypatch):
    _item, src = _member_app(tmp_path)
    before = dict(_row("bob"))
    v2, (reg, _ext) = _v2(tmp_path, src, manifest=WIDER)
    _signed(monkeypatch, signed_catalog, tmp_path / "v2", own=True)
    with reg, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock(return_value=[])):
        _as(_person(MANAGER, "member", "manager"))
        r = _update(v2, consent_scope="everyone", approve=False)
    assert r.status_code == 200, r.text
    bob = _row("bob")
    assert bob["release_path"] == before["release_path"] and int(bob.get("pending_release") or 0)


def test_a_copy_that_changes_while_a_checked_update_writes_it_waits_and_its_member_is_told(
        temp_db, tmp_path, _clean_overrides, signed_catalog, monkeypatch):
    """Under a manager's yes for every member, a copy whose files changed
    while the update wrote it waits as a copy with changes of its own, and
    its member is told why; the other member's copy goes live, untold."""
    from services.community import template_app_seeder as seeder
    from services.infra import file_bookkeeping
    from storage import database as db
    from tests.apps.test_import_handover import WAITS, _lineage_holds, _new_page
    _item, src = _member_app(tmp_path)
    _person("carl-sub", "member", "viewer")
    with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        assert asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))[0] == "seeded"
    before = {u: dict(_row(u)) for u in ("bob", "carl")}
    v2, (reg, _ext) = _v2(tmp_path, src, manifest=WIDER)
    _signed(monkeypatch, signed_catalog, tmp_path / "v2")
    real = file_bookkeeping.push_tree_write

    async def pushing(agent, root, agent_dir, **kw):
        if "carl" in Path(root).parts:
            _new_page(Path(root))
        return await real(agent, root, agent_dir, **kw)
    told = AsyncMock(return_value=[])
    with reg, patch.object(file_bookkeeping, "push_tree_write", new=pushing), \
            patch("services.notifications.notification_manager.fire_notification", new=told):
        _as(_person(MANAGER, "member", "manager"))
        r = _update(v2, consent_scope="everyone")
    assert r.status_code == 200, r.text
    assert db_catalog_apps.get(AGENT, "hiring-board")["consent"]["reach"] == "checked"
    bob, carl = _row("bob"), _row("carl")
    assert db.app_actions_approved(bob) and bob["release_path"] != before["bob"]["release_path"]
    assert not int(bob.get("pending_release") or 0)
    assert carl["release_path"] == before["carl"]["release_path"] and int(carl.get("pending_release") or 0)
    _lineage_holds(carl, _new_page)
    bodies = {c.kwargs.get("target"): c.args[1] for c in told.call_args_list}
    assert bodies.get("carl-sub", "").startswith(WAITS), bodies
    assert "bob-sub" not in bodies


@pytest.mark.parametrize("bearer", [{"api_key_id": "key-1"}, {"is_api_key": True, "session_id": "sess-1",
                                                                "agent": AGENT}],
                         ids=["a_persons_key", "an_agents_session"])
def test_a_bearer_cannot_update_an_app_added_alone(temp_db, tmp_path, _clean_overrides, signed_catalog, monkeypatch,
                                                    bearer):
    """A manager's own API key and an agent's session token are refused,
    and nothing moves."""
    _item, src = _member_app(tmp_path)
    before = dict(_row("bob"))
    v2, (reg, _ext) = _v2(tmp_path, src, manifest=WIDER)
    _signed(monkeypatch, signed_catalog, tmp_path / "v2")
    with reg, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock(return_value=[])):
        _as(_person(MANAGER, "member", "manager", **bearer))
        r = _update(v2, consent_scope="everyone")
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "This needs a person who is signed in, not an API key."
    assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.0.0"
    assert _row("bob")["release_path"] == before["release_path"]


@pytest.mark.parametrize("asks_the_owner, listed", [(False, True), (True, False)])
def test_the_store_says_who_approves_by_the_apps_own_manifest(temp_db, tmp_path, _clean_overrides,
                                                              asks_the_owner, listed):
    """The preview's word on who approves each member's copy is the rule the
    install and the update apply to the app's manifest, whatever the list
    says."""
    from tests.mcp.test_catalog_apps import CALLS
    _item, src = _member_app(tmp_path)
    v2, (reg, _ext) = _v2(tmp_path, src, manifest=CALLS if asks_the_owner else WIDER)
    v2["owner_approval"] = listed
    with reg:
        _as(_person(MANAGER, "member", "manager"))
        r = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}")
    assert r.status_code == 200, r.text
    assert r.json()["owner_approval"] is asks_the_owner


def test_the_store_promises_every_member_only_where_the_update_can_give_it(
        temp_db, tmp_path, _clean_overrides, signed_catalog, monkeypatch):
    from services.community import community_agents_catalog as ac
    _item, src = _member_app(tmp_path)
    v2, (reg, _ext) = _v2(tmp_path, src, manifest=WIDER)
    from auth.providers import UserContext
    from storage import database as db
    _agent("other-agent")
    _person(MANAGER, "member", "manager")
    db.add_user_agent(MANAGER, "other-agent", "manager", assigned_by="test")
    _as(UserContext(sub=MANAGER, email=f"{MANAGER}@test.com", name=MANAGER, role="member",
                    agents=[AGENT, "other-agent"], agent_roles={AGENT: "manager", "other-agent": "manager"}))
    with reg:
        assert _preview_scope() == "everyone"
        # The install form keeps the install's rule.
        assert _preview_scope("other-agent") == "own"
        monkeypatch.setattr(ac, "TARBALL_FALLBACK_URL", "https://mirror.example.com/agents.tar.gz")
        assert _preview_scope() == "own"


def test_a_store_update_that_promised_every_member_from_an_address_of_the_installs_own(
        temp_db, tmp_path, _clean_overrides, signed_catalog, monkeypatch):
    from services.community import catalog_apps
    _item, src = _member_app(tmp_path)
    before = dict(_row("bob"))
    v2, (reg, _ext) = _v2(tmp_path, src, manifest=WIDER)
    _signed(monkeypatch, signed_catalog, tmp_path / "v2", own=True)
    with reg, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person(MANAGER, "member", "manager"))
        r = _update(v2, consent_scope="everyone")
        assert r.status_code == 409 and r.json()["detail"] == catalog_apps.SCOPE_CHANGED
        assert _row("bob")["release_path"] == before["release_path"]
        assert db_catalog_apps.get(AGENT, "hiring-board")["version"] == "1.0.0"
        r = _update(v2, consent_scope="own")
    assert r.status_code == 200 and "hiring-board (bob)" in r.json()["pending_apps"], r.text
    assert db_catalog_apps.get(AGENT, "hiring-board")["consent"]["reach"] == "team"


def test_the_weekly_take_after_a_checked_update_carries_the_managers_team_yes(
        temp_db, tmp_path, _clean_overrides, signed_catalog, monkeypatch):
    from services.community import catalog_auto_update, template_app_seeder as seeder
    from tests.mcp.test_catalog_auto_update import NOW, _next, _page, _seen
    _item, src = _member_app(tmp_path)
    v2, (reg, _ext) = _v2(tmp_path, src, manifest=WIDER)
    _signed(monkeypatch, signed_catalog, tmp_path / "v2")
    with reg, patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person(MANAGER, "member", "manager"))
        assert _update(v2, consent_scope="everyone").status_code == 200
    v3, extract = _next(tmp_path, tmp_path / "v2" / "apps" / "hiring-board", _page, version="1.2.0")
    _seen("1.2.0")
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [], "apps": [v3]})), \
            patch("services.community.community_agents_catalog.fetch_and_extract_entry", new=extract), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock(return_value=[])):
        out = asyncio_run(catalog_auto_update.run(now=NOW))
    assert out["taken"] == [f"{AGENT}/hiring-board"], out
    consent = db_catalog_apps.get(AGENT, "hiring-board")["consent"]
    assert consent["reach"] == "team" and "checked" not in consent
    _person("carl-sub", "member", "viewer")
    status, why = asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))
    assert status == "pending" and "could not approve" in why
