"""What an install with shared links is told at an upgrade, each step once.

The first 2.0 start: one notice for the admins naming every app with a live
link, one per agent for its managers, one per owner of a personal app, the
links an app's folders now stop named on their own line. The first 2.1
start: the links 2.0's folder rule stops are removed, and each agent's
managers and each owner are told which apps have no list, so show outside
people nothing. Silent with nothing to say."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

import config
from services.apps import link_upgrade
from storage import database as task_store
from storage.agents import agent_store
from storage.sharing import share_store


def _link(app: dict) -> None:
    share_store.create_external_share(target_kind="app", target_id=app["id"], created_by="user-admin",
                                      token_hash=f"hash-{app['id']}", password_hash="", public=True,
                                      allow_actions=False, expires_at=None)


@pytest.mark.asyncio
async def test_every_app_with_a_live_link_is_named_once(temp_db, monkeypatch):
    agent_store.create_agent("links-a", "Links A", created_by="user-admin")
    agent_store.create_agent("links-b", "Links B", created_by="user-admin")
    board = task_store.upsert_app("links-a", "", None, "board", title="Team board",
                                  rel_path="workspace/apps/board", kind="folder")
    reports = task_store.upsert_app("links-a", "", None, "reports", title="Reports",
                                    rel_path="workspace/apps/reports", kind="folder",
                                    blocks={"files": json.dumps({"read": ["workspace/reports"]})})
    task_store.upsert_user("user-member", "member@test.com", "Member", "member")
    mine = task_store.upsert_app("links-b", "member", "user-member", "mine", title="My page",
                                 rel_path="users/member/workspace/apps/mine")
    task_store.upsert_app("links-b", "", None, "quiet", title="No link", rel_path="workspace/apps/quiet")
    for app in (board, reports, mine):
        _link(app)
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    assert await link_upgrade.shared_links_step() == "3 apps with a shared link told"
    calls = [c.kwargs for c in fired.call_args_list]
    assert [(c["scope"], c.get("target")) for c in calls] == [
        ("admin", None), ("agent", "links-a"), ("user", "user-member")]
    admin = calls[0]["body"]
    assert "Team board" in admin and "Reports" in admin and "My page" in admin and "No link" not in admin
    assert "external identities" in admin and "The links of these apps no longer open" in admin
    # The admins' list spans agents: each app with its agent. A manager's
    # list is one agent's.
    assert "Team board on Links A" in admin and "Reports on Links A" in admin
    assert "Team board on" not in calls[1]["body"]
    assert "reads a folder its visitors may not see: Reports on Links A." in admin
    assert calls[0]["title"] == link_upgrade.NOTICE_TITLE
    assert calls[1]["audience"] == "manager" and "My page" not in calls[1]["body"]
    assert "My page" in calls[2]["body"] and "Team board" not in calls[2]["body"]
    for c in calls:
        assert ";" not in c["body"] and "—" not in c["body"]
    assert task_store.get_platform_setting(link_upgrade.FLAG) == "1"
    fired.reset_mock()
    assert await link_upgrade.shared_links_step() is None
    fired.assert_not_called()


@pytest.mark.asyncio
async def test_an_install_with_no_link_is_told_nothing(temp_db, monkeypatch):
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    assert await link_upgrade.first_boot() is None
    fired.assert_not_called()
    for flag in (link_upgrade.FLAG, link_upgrade.LIST_FLAG):
        assert task_store.get_platform_setting(flag) == "1"


def test_the_boot_runs_the_step():
    import inspect

    import startup_jobs
    assert "link_upgrade.first_boot" in inspect.getsource(startup_jobs._boot_continue)


def _released(agent: str, slug: str, manifest: dict, *, username: str = "", owner: str | None = None,
              title: str = "") -> dict:
    """A folder app whose live release carries ``manifest``."""
    from services.apps import app_deploy, releases
    m = app_deploy.validate_app_json(manifest, agent, shared=not username)
    rel_path = f"users/{username}/workspace/apps/{slug}" if username else f"workspace/apps/{slug}"
    row = task_store.upsert_app(agent, username, owner, slug, title=title or slug.title(), rel_path=rel_path,
                                kind="folder", blocks=m.blocks(), actions_json=m.actions_json)
    src = config.AGENTS_DIR / agent / rel_path
    for rel, text in {"app.json": json.dumps(manifest), "client/index.html": "<p>x</p>"}.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    rel, sha, _n = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha)
    task_store.approve_app_actions(row["id"], task_store.manifest_sig(row), "user-admin")
    return task_store.get_app(row["id"])


@pytest.fixture
def agents_dir(tmp_path, monkeypatch):
    from services.apps import outside_reach
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    outside_reach.forget()
    yield tmp_path
    outside_reach.forget()


@pytest.mark.asyncio
async def test_the_first_2_1_start_removes_stopped_links_and_names_apps_with_no_list(temp_db, agents_dir,
                                                                                     monkeypatch):
    agent_store.create_agent("list-a", "List A", created_by="user-admin")
    task_store.upsert_user("user-admin", "admin@test.com", "Admin", "admin")
    task_store.add_user_agent("user-admin", "list-a", "manager", "test")
    films = _released("list-a", "films", {"files": {"read": ["workspace/films"]}}, title="Films")
    site = _released("list-a", "site", {}, title="Site")
    listed = _released("list-a", "shop", {"external": {"reach": {"routes": ["/shop"]}}}, title="Shop")
    task_store.upsert_user("user-member", "member@test.com", "Member", "member")
    mine = _released("list-a", "mine", {}, username="member", owner="user-member", title="My page")
    for app in (films, site, listed, mine):
        _link(app)
    # An app with no list whose only link has ended is named too: bringing
    # the link back is a person's step.
    ended = _released("list-a", "ended", {}, title="Ended")
    share_store.create_external_share(target_kind="app", target_id=ended["id"], created_by="user-admin",
                                      token_hash="hash-ended", public=True,
                                      expires_at="2026-01-01T00:00:00+00:00")
    # A sleeping link of such an app goes too: resumed or re-dated, it would
    # open the app again with no new choice by anyone.
    for n, state in enumerate(("expired", "paused")):
        share = share_store.create_external_share(
            target_kind="app", target_id=films["id"], created_by="user-admin", token_hash=f"hash-films-{n}",
            password_hash="", public=True, allow_actions=False,
            expires_at="2026-01-01T00:00:00+00:00" if state == "expired" else None)
        if state == "paused":
            share_store.set_share_state(share["id"], "suspended")
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    task_store.set_platform_setting(link_upgrade.FLAG, "1")
    said = await link_upgrade.first_boot()
    assert said == "3 apps with no list told, the stopped links of 1 apps removed"
    live = {link["app_id"] for link in share_store.live_app_links()}
    assert films["id"] not in live and {site["id"], listed["id"], mine["id"]} <= live
    assert share_store.list_target_shares("app", films["id"]) == []
    calls = [c.kwargs for c in fired.call_args_list]
    assert [(c["scope"], c.get("target")) for c in calls] == [("agent", "list-a"), ("user", "user-member")]
    team, own = calls[0]["body"], calls[1]["body"]
    assert calls[0]["audience"] == "manager" and calls[0]["title"] == link_upgrade.LIST_TITLE
    assert "Site" in team and "Films" in team and "Those links were removed." in team and "Shop" not in team
    assert "Ended" in team
    assert team.count("Films") == 1 and "The links of these apps had stopped" in team
    assert "They show them nothing now." in team and "Ask the agent to add the list" in team
    assert "My page" in own and "Site" not in own
    for c in calls:
        assert ";" not in c["body"] and "—" not in c["body"]
    fired.reset_mock()
    assert await link_upgrade.first_boot() is None
    fired.assert_not_called()


@pytest.mark.asyncio
async def test_an_app_whose_new_manifest_waits_on_the_plain_card_is_named_as_one_with_no_list(
        temp_db, agents_dir, monkeypatch):
    """What serves has no list: a manifest that waits for its approval
    changes nothing of that, and no roll back brought it back."""
    from services.apps import manifest as _mf, outside_reach
    agent_store.create_agent("list-d", "List D", created_by="user-admin")
    task_store.upsert_user("user-admin", "admin@test.com", "Admin", "admin")
    task_store.add_user_agent("user-admin", "list-d", "manager", "test")
    site = _released("list-d", "site", {}, title="Site")
    _link(site)
    waiting, err = _mf.validate_actions([{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}],
                                        "list-d", shared=True)
    assert waiting is not None, err
    task_store.upsert_app("list-d", "", None, "site", actions_json=waiting)
    row = task_store.get_app(site["id"])
    assert not task_store.app_actions_approved(row) and outside_reach.shut_by(row) == outside_reach.NOLIST
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    task_store.set_platform_setting(link_upgrade.FLAG, "1")
    await link_upgrade.first_boot()
    assert "Site" in fired.call_args.kwargs["body"]


@pytest.mark.asyncio
async def test_a_first_start_whose_notice_failed_keeps_every_link_made_since(temp_db, agents_dir, monkeypatch):
    """The step runs again at the next start when a notice failed: it
    removes no link made since its first run (a manager may open an app that
    reads a workspace folder in 2.1), and names the apps it removed then."""
    agent_store.create_agent("list-b", "List B", created_by="user-admin")
    task_store.upsert_user("user-admin", "admin@test.com", "Admin", "admin")
    task_store.add_user_agent("user-admin", "list-b", "manager", "test")
    films = _released("list-b", "films", {"files": {"read": ["workspace/films"]}}, title="Films")
    studio = _released("list-b", "studio", {"external": {"reach": {}}, "files": {"read": ["workspace/films"]}},
                       title="Studio")
    _link(films)
    task_store.set_platform_setting(link_upgrade.FLAG, "1")
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification",
                        AsyncMock(side_effect=RuntimeError("the notices are down")))
    with pytest.raises(RuntimeError):
        await link_upgrade.first_boot()
    assert task_store.get_platform_setting(link_upgrade.LIST_FLAG) == ""
    assert share_store.list_target_shares("app", films["id"]) == []
    # A manager opens an app that reads a workspace folder, then the next start.
    _link(studio)
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    await link_upgrade.first_boot()
    assert [s["app_id"] for s in share_store.live_app_links()] == [studio["id"]]
    body = fired.call_args.kwargs["body"]
    assert "had stopped because each app uses files visitors may not see: Films." in body
    assert "Studio" not in body
    assert task_store.get_platform_setting(link_upgrade.LIST_FLAG) == "1"


@pytest.mark.asyncio
async def test_the_owner_of_a_personal_app_is_never_told_to_make_a_new_link(temp_db, agents_dir, monkeypatch):
    agent_store.create_agent("list-c", "List C", created_by="user-admin")
    task_store.upsert_user("user-member", "member@test.com", "Member", "member")
    notes = _released("list-c", "notes", {"files": {"read": ["workspace/notes"]}}, username="member",
                      owner="user-member", title="My notes")
    _link(notes)
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    task_store.set_platform_setting(link_upgrade.FLAG, "1")
    await link_upgrade.first_boot()
    (call,) = [c.kwargs for c in fired.call_args_list]
    assert call["scope"] == "user" and call["target"] == "user-member"
    assert "had stopped because each app uses your own files: My notes." in call["body"]
    assert "A personal app that uses your own files cannot have a shared link." in call["body"]
    assert "Make a new link" not in call["body"]
