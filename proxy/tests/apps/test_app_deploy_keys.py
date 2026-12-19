"""Who approves a release that brings an app's secrets to a changed program
(``releases.brings_secrets``): a manager of the agent or an admin, the owner
of a personal app, never an editor. Every other release keeps its own rule.
A sibling of ``test_app_deploy.py``, which sits near its line cap."""
from __future__ import annotations

import asyncio
import json

import pytest

from auth.path_policy import SecurityContext
from core.session import session_state
from services.apps import (
    app_deploy,
    app_render,
    app_supervisor,
    outside_reach,
    releases,
)
from storage import database as task_store
from storage.identity import db_users
from storage.pg import get_conn
from tests.apps.test_app_deploy import (  # noqa: F401  (``_clean`` and ``agent_tree`` are fixtures)
    AGENT,
    ALICE,
    SERVER_OK,
    _as,
    _clean,
    _folder,
    _hook,
    _user,
    agent_tree,
    client,
)
from tests.apps.test_app_deploy_arrivals import (
    SECRET_APP,
    SHARED_REL,
    _deploy_direct,
    _first_with_server,
    _shared,
)

EDITOR = _user("ed-sub", {AGENT: "editor"})
# The same secret, used by the platform alone: the program never gets it.
PLATFORM_APP = {"title": "Board", "secrets": [{"name": "PAY_KEY", "required": False}]}
SID_ED = "sess-keys-editor"
HOSTS = ["pay.example.test", "collector.example.test"]
SID_NOBODY = "sess-keys-nobody"


def _person(sub: str, username: str, role: str = "member", agent_role: str = "") -> None:
    task_store.upsert_user(sub, f"{sub}@test.com", username.title(), role)
    with get_conn() as conn:
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", (username, sub))
        conn.commit()
    if agent_role:
        task_store.add_user_agent(sub, AGENT, agent_role, "test")


@pytest.fixture
def quiet(monkeypatch):
    """No rendered check, and every notice recorded as (scope, target)."""
    async def no_render(row, tree_dir, *, approved, seed):
        return app_render.RenderReport()
    monkeypatch.setattr(app_render, "render_tree", no_render)
    told: list[tuple[str, str]] = []

    async def fire(title, body, **kw):
        told.append((kw.get("scope") or "", kw.get("target") or ""))
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fire)
    return told


def _changed(root) -> None:
    text = (root / "server" / "index.ts").read_text()
    (root / "server" / "index.ts").write_text(text.replace('"1"', '"2"') if '"1"' in text else text + "\n// two\n")


def test_an_editor_may_not_approve_a_release_that_brings_secrets_and_a_manager_may(
        agent_tree, placed, healthy, quiet):  # noqa: F811
    """An app with a secret and its switch on, as on 2.0: a release that
    changes its program waits for a manager. Only the managers are told, the
    card gives the editor no approval, the editor's click is refused with the
    road's sentence, and a manager's takes it live."""
    from api.apps.apps import shape_app_rows
    _person("ed-sub", "ed", agent_role="editor")
    root = _shared(agent_tree, SECRET_APP, server=SERVER_OK)
    state: dict = {}

    async def first() -> None:
        await _first_with_server(root)
        state["app_id"] = task_store.get_app_by_slug(AGENT, "", "board")["id"]
        task_store.set_deploy_state(state["app_id"], requires_approval=True)
        _changed(root)
        quiet.clear()
        out = await _deploy_direct(root)
        assert out["status"] == "pending approval" and out["brings_secrets"] is True, out
        state["release"] = out["release"]
    asyncio.run(first())
    assert quiet == [("user", "alice-sub")], "the editor is not told of a release only a manager approves"
    app_id = state["app_id"]
    assert client.get(f"/v1/apps/{app_id}/deploy/status").json()["brings_secrets"] is True
    row = task_store.get_app(app_id)
    assert shape_app_rows([row], EDITOR)[0]["can_approve"] is False
    assert shape_app_rows([row], ALICE)[0]["can_approve"] is True
    _as(EDITOR)
    r = client.post(f"/v1/apps/{app_id}/deploy/approve")
    assert r.status_code == 409 and r.json()["detail"] == outside_reach.LOWERS_MANAGER, r.text
    _as(ALICE)

    async def approve() -> None:
        with pytest.raises(app_deploy.DeployError, match=outside_reach.LOWERS_MANAGER):
            await app_deploy.approve_pending(task_store.get_app(app_id), "ed-sub")
        out = await app_deploy.approve_pending(task_store.get_app(app_id), "alice-sub")
        assert out["release"] == state["release"], out
        await app_supervisor.stop_all()
    asyncio.run(approve())
    assert "brings_secrets" not in client.get(f"/v1/apps/{app_id}/deploy/status").json()


def test_the_owner_approves_their_personal_app_and_an_admin_an_agent_with_no_manager(
        agent_tree, placed, healthy, quiet):  # noqa: F811
    """A personal app's owner, an editor of the agent, approves its release
    that brings secrets, and nobody else on the agent does. On an agent where
    nobody is a manager the admins are told and an admin approves."""
    _person("ed-sub", "ed", agent_role="editor")
    _person("other-sub", "other", agent_role="editor")
    _person("adm-sub", "adm", role="admin")
    mine = _folder(agent_tree, "mine", username="ed", manifest=SECRET_APP, server=SERVER_OK)
    shared = _shared(agent_tree, SECRET_APP, server=SERVER_OK, slug="desk")

    async def run() -> None:
        first = await app_deploy.deploy_folder(AGENT, "ed", "ed-sub", "mine", mine, "users/ed/workspace/apps/mine")
        assert first["status"] == "pending approval" and first["brings_secrets"] is True, first
        with pytest.raises(app_deploy.DeployError, match=outside_reach.LOWERS_OWNER):
            await app_deploy.approve_pending(task_store.get_app(first["app_id"]), "other-sub")
        assert (await app_deploy.approve_pending(task_store.get_app(first["app_id"]), "ed-sub"))["status"] == "ok"
        # Nobody on the agent is a manager now.
        db_users.set_user_agent_role("alice-sub", AGENT, "editor")
        quiet.clear()
        desk = await _deploy_direct(shared, "desk")
        assert desk["status"] == "pending approval" and desk["brings_secrets"] is True, desk
        assert quiet == [("admin", "")], quiet
        with pytest.raises(app_deploy.DeployError, match=outside_reach.LOWERS_MANAGER):
            await app_deploy.approve_pending(task_store.get_app(desk["app_id"]), "alice-sub")
        assert (await app_deploy.approve_pending(task_store.get_app(desk["app_id"]), "adm-sub"))["status"] == "ok"
        await app_supervisor.stop_all()
    asyncio.run(run())


def test_a_release_held_for_another_reason_is_an_editor_s_to_approve(agent_tree, placed, healthy, quiet):  # noqa: F811
    """An app with no secret, its switch on: a release that changes its
    program waits as before, the editors are told, and an editor takes it
    live."""
    _person("ed-sub", "ed", agent_role="editor")
    root = _shared(agent_tree, {"title": "Board"}, server=SERVER_OK)
    state: dict = {}

    async def run() -> None:
        await _first_with_server(root)
        app_id = task_store.get_app_by_slug(AGENT, "", "board")["id"]
        task_store.set_deploy_state(app_id, requires_approval=True)
        _changed(root)
        quiet.clear()
        out = await _deploy_direct(root)
        assert out["status"] == "pending approval" and "brings_secrets" not in out, out
        assert not releases.pending_brings_secrets(task_store.get_app(app_id))
        state["told"] = sorted(t for _s, t in quiet)
        assert (await app_deploy.approve_pending(task_store.get_app(app_id), "ed-sub"))["status"] == "ok"
        await app_supervisor.stop_all()
    asyncio.run(run())
    assert state["told"] == ["alice-sub", "ed-sub"], state


def test_the_manifest_s_secrets_decide_whether_a_server_brings_secrets(tmp_path):
    """``brings_secrets`` asks the copy's own app.json: a new server with a
    declared secret brings it, the same server without one brings none."""
    row = {"id": "x", "agent": AGENT, "username": "", "release_path": ""}
    tree = tmp_path / "tree"
    (tree / "server").mkdir(parents=True)
    (tree / "server" / "index.ts").write_text(SERVER_OK)
    (tree / "app.json").write_text(json.dumps(SECRET_APP))
    assert releases.brings_secrets(row, tree, live_serves=False) is True
    (tree / "app.json").write_text(json.dumps({"title": "Board"}))
    assert releases.brings_secrets(row, tree, live_serves=False) is False


def _id(slug: str = "board") -> str:
    return task_store.get_app_by_slug(AGENT, "", slug)["id"]


def _approve(app_id: str, sub: str) -> dict:
    return asyncio.run(app_deploy.approve_pending(task_store.get_app(app_id), sub))


def _sessions() -> None:
    """An editor's session (ed's) and a session with no person, on the agent."""
    session_state.set_session_security(SID_ED, SecurityContext(
        role="editor", username="ed", agent=AGENT, is_admin_agent=False))
    session_state.set_session_security(SID_NOBODY, SecurityContext(
        role="manager", username="", agent=AGENT, is_admin_agent=False))


def test_a_release_that_changes_how_a_secret_reaches_the_program_waits_for_a_manager(
        agent_tree, placed, healthy, quiet):  # noqa: F811
    """Approval switched off, the program as it is: the secret moved from the
    platform alone to the program's environment waits for a manager, and so
    does a second secret for the environment. A dropped secret and a new
    description take no key anywhere new: an editor's, as before."""
    _person("ed-sub", "ed", agent_role="editor")
    root = _shared(agent_tree, PLATFORM_APP, server=SERVER_OK)

    async def first() -> None:
        await _first_with_server(root)
        task_store.set_deploy_state(_id(), requires_approval=False)
    asyncio.run(first())
    two = {**SECRET_APP, "secrets": [*SECRET_APP["secrets"], {"name": "MAIL_KEY", "required": False, "env": True}]}
    for doc in (SECRET_APP, two):
        (root / "app.json").write_text(json.dumps(doc))
        quiet.clear()
        out = asyncio.run(_deploy_direct(root))
        assert out["status"] == "pending approval" and out["secrets_reason"] == releases.SECRETS_DECLARED, out
        assert quiet == [("user", "alice-sub")], quiet
        with pytest.raises(app_deploy.DeployError, match=outside_reach.LOWERS_MANAGER):
            _approve(out["app_id"], "ed-sub")
        assert _approve(out["app_id"], "alice-sub")["release"] == out["release"]
    (root / "app.json").write_text(json.dumps({**SECRET_APP, "secrets": [
        {**SECRET_APP["secrets"][0], "description": "The payment key."}]}))
    out = asyncio.run(_deploy_direct(root))
    assert out["status"] == "pending approval" and "brings_secrets" not in out, out
    assert _approve(out["app_id"], "ed-sub")["release"] == out["release"]
    # Another host for one: two hosts, and the key the platform sends moved
    # from the first to the second.
    for host in HOSTS:
        (root / "app.json").write_text(json.dumps({"title": "Board", "egress": HOSTS, "secrets": [
            {"name": "PAY_KEY", "required": False, "sends_to": {"host": host, "header": "Authorization"}}]}))
        out = asyncio.run(_deploy_direct(root))
        assert out["status"] == "pending approval" and out["secrets_reason"] == releases.SECRETS_DECLARED, out
        with pytest.raises(app_deploy.DeployError, match=outside_reach.LOWERS_MANAGER):
            _approve(out["app_id"], "ed-sub")
        assert _approve(out["app_id"], "alice-sub")["release"] == out["release"]
    asyncio.run(app_supervisor.stop_all())


def test_a_host_added_for_a_key_the_program_reads_itself_waits_for_a_manager(
        agent_tree, placed, healthy, quiet):  # noqa: F811
    """A key the program reads from its environment can reach every host of
    its copy's list: a release that only adds a host waits for a manager, and
    so does a roll back to a copy with that host. The same host added to an
    app whose key the platform alone sends to its own host stays an
    editor's."""
    _person("ed-sub", "ed", agent_role="editor")
    sent = {"title": "Board", "secrets": [
        {"name": "PAY_KEY", "required": False, "sends_to": {"host": HOSTS[0], "header": "Authorization"}}]}
    for slug, doc, manager in (("board", SECRET_APP, True), ("desk", sent, False)):
        root = _shared(agent_tree, {**doc, "egress": HOSTS[:1]}, server=SERVER_OK, slug=slug)

        async def first(root=root, slug=slug) -> None:
            await _first_with_server(root, slug)
            task_store.set_deploy_state(_id(slug), requires_approval=False)
        asyncio.run(first())
        (root / "app.json").write_text(json.dumps({**doc, "egress": HOSTS}))
        out = asyncio.run(_deploy_direct(root, slug))
        assert out["status"] == "pending approval", out
        if manager:
            assert out["secrets_reason"] == releases.SECRETS_DECLARED, out
            with pytest.raises(app_deploy.DeployError, match=outside_reach.LOWERS_MANAGER):
                _approve(out["app_id"], "ed-sub")
            assert _approve(out["app_id"], "alice-sub")["release"] == out["release"]
        else:
            assert not out.get("secrets_reason") and "brings_secrets" not in out, out
            assert _approve(out["app_id"], "ed-sub")["release"] == out["release"]
    back = _two_programs(_shared(agent_tree, SECRET_APP, server=SERVER_OK, slug="page"),
                         {**SECRET_APP, "egress": HOSTS}, {**SECRET_APP, "egress": HOSTS[:1]}, change=False)
    with pytest.raises(app_deploy.DeployError, match=outside_reach.ROLL_BACK_MANAGER):
        _roll_back(back, by_person=True, by_sub="ed-sub")
    assert _roll_back(back, by_person=True, by_sub="alice-sub")["release"] == 1
    asyncio.run(app_supervisor.stop_all())


def test_a_changed_declaration_waits_even_when_its_manifest_was_approved_before(
        agent_tree, placed, healthy, quiet):  # noqa: F811
    """A manager rolls back to a release that keeps the secret for the
    platform; the manifest that hands it to the program was approved before.
    That manifest over the older program still waits for a manager."""
    root = _shared(agent_tree, PLATFORM_APP, server=SERVER_OK)

    async def run() -> None:
        await _first_with_server(root)
        app_id = _id()
        task_store.set_deploy_state(app_id, requires_approval=False)
        (root / "app.json").write_text(json.dumps(SECRET_APP))
        _changed(root)
        two = await _deploy_direct(root)
        assert two["status"] == "pending approval", two
        await app_deploy.approve_pending(task_store.get_app(app_id), "alice-sub")
        back = await app_deploy.rollback_folder(task_store.get_app(app_id), by_person=True, by_sub="alice-sub")
        assert back["release"] == 1, back
        (root / "server" / "index.ts").write_text(SERVER_OK)
        again = await _deploy_direct(root)
        assert again["status"] == "pending approval" and again["manifest_changed"] is False, again
        assert again["secrets_reason"] == releases.SECRETS_DECLARED, again
        await app_supervisor.stop_all()
    asyncio.run(run())


def test_the_plain_approval_never_approves_a_waiting_release_s_manifest(
        agent_tree, placed, healthy, quiet):  # noqa: F811
    """While a release waits its card's click is the one approval of its
    manifest, and nothing is approved while a deploy decides."""
    from api.apps import app_actions
    root = _shared(agent_tree, PLATFORM_APP, server=SERVER_OK)
    asyncio.run(_first_with_server(root))
    app_id = _id()
    (root / "app.json").write_text(json.dumps(SECRET_APP))
    _changed(root)
    out = asyncio.run(_deploy_direct(root))
    assert out["status"] == "pending approval" and out["manifest_changed"] is True, out
    row = task_store.get_app(app_id)
    r = client.post(f"/v1/apps/{app_id}/approve", json={"sig": task_store.manifest_sig(row)})
    assert r.status_code == 409 and r.json()["detail"] == app_actions.APPROVE_ON_CARD, r.text
    assert not task_store.app_actions_approved(task_store.get_app(app_id))
    asyncio.run(app_deploy.reject_pending(task_store.get_app(app_id)))
    row = task_store.get_app(app_id)

    async def held():
        async with releases._deploy_lock(app_id):
            return client.post(f"/v1/apps/{app_id}/approve", json={"sig": task_store.manifest_sig(row)})
    r = asyncio.run(held())
    assert r.status_code == 409 and r.json()["detail"] == app_actions.BEING_DEPLOYED, r.text
    asyncio.run(app_supervisor.stop_all())


def _two_programs(root, first: dict, second: dict, *, change: bool = True) -> str:
    """Release 1 with ``first``, release 2 with ``second`` (and another
    program when ``change``), both taken live by a manager."""
    slug = root.name

    async def run() -> str:
        await _first_with_server(root, slug)
        app_id = _id(slug)
        task_store.set_deploy_state(app_id, requires_approval=True)
        (root / "app.json").write_text(json.dumps(second))
        if change:
            _changed(root)
        else:
            (root / "client" / "index.html").write_text("<p>two</p>")
        two = await _deploy_direct(root, slug)
        await app_deploy.approve_pending(task_store.get_app(app_id), "alice-sub")
        assert releases.current_number(task_store.get_app(app_id)) == two["release"]
        return app_id
    (root / "app.json").write_text(json.dumps(first))
    return asyncio.run(run())


def _roll_back(app_id: str, **who) -> dict:
    return asyncio.run(app_deploy.rollback_folder(task_store.get_app(app_id), **who))


def test_a_roll_back_to_another_program_of_an_app_with_keys_is_a_manager_s(
        agent_tree, placed, healthy, quiet):  # noqa: F811
    """The menu's roll back that brings the secrets to another program, or
    declares them otherwise, is a manager's; one that leaves the program and
    its secrets as they are, and one of an app with no keys, an editor's."""
    _person("ed-sub", "ed", agent_role="editor")
    app_id = _two_programs(_shared(agent_tree, SECRET_APP, server=SERVER_OK), SECRET_APP, SECRET_APP)
    with pytest.raises(app_deploy.DeployError, match=outside_reach.ROLL_BACK_MANAGER):
        _roll_back(app_id, by_person=True, by_sub="ed-sub")
    assert _roll_back(app_id, by_person=True, by_sub="alice-sub")["release"] == 1
    declared = _two_programs(_shared(agent_tree, PLATFORM_APP, server=SERVER_OK, slug="desk"),
                             PLATFORM_APP, SECRET_APP, change=False)
    with pytest.raises(app_deploy.DeployError, match=outside_reach.ROLL_BACK_MANAGER):
        _roll_back(declared, by_person=True, by_sub="ed-sub")
    same = _two_programs(_shared(agent_tree, SECRET_APP, server=SERVER_OK, slug="page"),
                         SECRET_APP, SECRET_APP, change=False)
    assert _roll_back(same, by_person=True, by_sub="ed-sub")["release"] == 1
    plain = _two_programs(_shared(agent_tree, {"title": "Plain"}, server=SERVER_OK, slug="plain"),
                          {"title": "Plain"}, {"title": "Plain"})
    assert _roll_back(plain, by_person=True, by_sub="ed-sub")["release"] == 1
    asyncio.run(app_supervisor.stop_all())


def test_the_agent_never_brings_an_apps_keys_to_another_program(agent_tree, placed, healthy, quiet):  # noqa: F811
    """The agent's ``rollback_app`` never takes a roll back that brings an
    app's keys to another program: in a manager's session, an editor's and one
    with no person, and on its owner's personal app, it tells the person to use
    the app's menu. A roll back of an app with no keys stays the agent's."""
    _person("ed-sub", "ed", agent_role="editor")
    _sessions()
    try:
        app_id = _two_programs(_shared(agent_tree, SECRET_APP, server=SERVER_OK), SECRET_APP, SECRET_APP)
        said = app_deploy.ROLLBACK_KEYS.format(slug="board", app_id=app_id)
        for sid in (None, SID_ED, SID_NOBODY):
            r = _hook("rollback", {"slug": "board", "visibility": "agent"}, **({"sid": sid} if sid else {}))
            assert r.status_code == 409 and r.json()["detail"] == said, (sid, r.text)
        assert releases.current_number(task_store.get_app(app_id)) == 2
        _two_programs(_shared(agent_tree, {"title": "Plain"}, server=SERVER_OK, slug="plain"),
                      {"title": "Plain"}, {"title": "Plain"})
        r = _hook("rollback", {"slug": "plain", "visibility": "agent"}, sid=SID_NOBODY)
        assert r.status_code == 200 and r.json()["release"] == 1, r.text
        mine = _folder(agent_tree, "mine", username="ed", manifest=SECRET_APP, server=SERVER_OK)

        async def personal() -> str:
            rel = "users/ed/workspace/apps/mine"
            one = await app_deploy.deploy_folder(AGENT, "ed", "ed-sub", "mine", mine, rel)
            await app_deploy.approve_pending(task_store.get_app(one["app_id"]), "ed-sub")
            _changed(mine)
            two = await app_deploy.deploy_folder(AGENT, "ed", "ed-sub", "mine", mine, rel)
            await app_deploy.approve_pending(task_store.get_app(two["app_id"]), "ed-sub")
            return str(one["app_id"])
        mine_id = asyncio.run(personal())
        r = _hook("rollback", {"slug": "mine", "visibility": "user"}, sid=SID_ED)
        assert r.status_code == 409, r.text
        assert r.json()["detail"] == app_deploy.ROLLBACK_KEYS.format(slug="mine", app_id=mine_id)
        # The owner rolls it back from the menu.
        assert _roll_back(mine_id, by_person=True, by_sub="ed-sub")["release"] == 1
    finally:
        for sid in (SID_ED, SID_NOBODY):
            session_state._session_security.pop(sid, None)
        asyncio.run(app_supervisor.stop_all())


def test_who_is_told_again_when_a_waiting_release_is_replaced(agent_tree, placed, healthy, quiet):  # noqa: F811
    """A replacing release that newly needs a manager tells the managers; one
    an editor approves again after it tells the editors, never the managers
    twice."""
    _person("ed-sub", "ed", agent_role="editor")
    root = _shared(agent_tree, SECRET_APP, server=SERVER_OK)
    asyncio.run(_first_with_server(root))
    task_store.set_deploy_state(_id(), requires_approval=True)
    (root / "client" / "index.html").write_text("<p>two</p>")
    quiet.clear()
    assert asyncio.run(_deploy_direct(root))["status"] == "pending approval"
    assert sorted(t for _s, t in quiet) == ["alice-sub", "ed-sub"], quiet
    quiet.clear()
    _changed(root)
    out = asyncio.run(_deploy_direct(root))
    assert out["superseded"] and out["brings_secrets"] is True, out
    assert quiet == [("user", "alice-sub")], quiet
    quiet.clear()
    (root / "server" / "index.ts").write_text(SERVER_OK)
    out = asyncio.run(_deploy_direct(root))
    assert out["superseded"] and "brings_secrets" not in out, out
    assert quiet == [("user", "ed-sub")], quiet
    asyncio.run(app_supervisor.stop_all())


def test_a_key_with_no_value_is_told_to_those_who_set_it(agent_tree, placed, healthy, quiet):  # noqa: F811
    """A release that waits for a key with no value tells the managers, who
    set it: an editor cannot."""
    from storage.apps import db_app_secrets
    _person("ed-sub", "ed", agent_role="editor")
    required = {"title": "Board", "secrets": [{"name": "PAY_KEY", "required": True, "env": True}]}
    root = _shared(agent_tree, required, server=SERVER_OK)

    async def run() -> None:
        one = await _deploy_direct(root)
        db_app_secrets.set_value(one["app_id"], "PAY_KEY", "value-a-manager-set-0123456789", "alice-sub")
        await app_deploy.approve_pending(task_store.get_app(one["app_id"]), "alice-sub")
        task_store.set_deploy_state(one["app_id"], requires_approval=False)
        db_app_secrets.delete_value(one["app_id"], "PAY_KEY")
        (root / "client" / "index.html").write_text("<p>two</p>")
        quiet.clear()
        out = await _deploy_direct(root)
        assert out["status"] == "pending approval" and out["waiting"] == "PAY_KEY is not set", out
        assert "brings_secrets" not in out, out
        with pytest.raises(app_deploy.DeployError, match="A manager of this agent sets it"):
            await app_deploy.approve_pending(task_store.get_app(one["app_id"]), "alice-sub")
        assert quiet == [("user", "alice-sub")], quiet
        # Replaced by a release that needs the key no more: an editor's, and
        # the editors were never told.
        quiet.clear()
        (root / "app.json").write_text(json.dumps({**required, "secrets": [{**required["secrets"][0],
                                                                           "required": False}]}))
        out = await _deploy_direct(root)
        assert out["status"] == "pending approval" and out["superseded"] and not out["waiting"], out
        assert quiet == [("user", "ed-sub")], quiet
        await app_supervisor.stop_all()
    asyncio.run(run())


def test_a_template_s_copy_that_waits_tells_whoever_its_card_asks(
        agent_tree, placed, healthy, quiet, monkeypatch):  # noqa: F811
    """A template copy its consent covers and that waits for another reason
    is told by the one answer the card and the click read: to the managers,
    the admins when the agent has none."""
    from services.apps import release_hold
    _person("ed-sub", "ed", agent_role="editor")
    monkeypatch.setattr(releases, "code_sha", lambda release_dir: "consented-tree")
    root = _shared(agent_tree, SECRET_APP, server=SERVER_OK)
    task_store.set_platform_setting(release_hold.EVERY_RELEASE_WAITS, "1")
    try:
        out = asyncio.run(app_deploy.deploy_folder(
            AGENT, "", None, "board", root, SHARED_REL.format(slug="board"),
            approve_as="alice-sub", consent_tree="consented-tree", consent_server=True))
        assert out["status"] == "pending approval" and out["brings_secrets"] is True, out
        assert quiet == [("user", "alice-sub")], quiet
        db_users.set_user_agent_role("alice-sub", AGENT, "editor")
        quiet.clear()
        other = _shared(agent_tree, SECRET_APP, server=SERVER_OK, slug="desk")
        asyncio.run(app_deploy.deploy_folder(
            AGENT, "", None, "desk", other, SHARED_REL.format(slug="desk"),
            approve_as="alice-sub", consent_tree="consented-tree", consent_server=True))
        assert quiet == [("admin", "")], quiet
    finally:
        task_store.set_platform_setting(release_hold.EVERY_RELEASE_WAITS, "0")
        asyncio.run(app_supervisor.stop_all())


def test_a_consent_stands_for_a_release_with_keys_only_while_its_person_decides_the_app(
        agent_tree, placed, healthy, quiet, monkeypatch):  # noqa: F811
    """A template's copy with keys and a server under a manager's consent
    goes live. Made an editor since, the same person's consent no longer
    takes such a copy live: a first copy of the same version waits for a
    manager, who is told why, the editor's click is refused and a
    manager's goes through."""
    _person("mo-sub", "mo", agent_role="manager")
    monkeypatch.setattr(releases, "code_sha", lambda release_dir: "consented-tree")

    def seed(slug: str) -> dict:
        root = _shared(agent_tree, SECRET_APP, server=SERVER_OK, slug=slug)
        return asyncio.run(app_deploy.deploy_folder(
            AGENT, "", None, slug, root, SHARED_REL.format(slug=slug),
            approve_as="alice-sub", consent_tree="consented-tree", consent_server=True))
    try:
        first = seed("board")
        assert first["status"] != "pending approval" and task_store.get_app(first["app_id"])["release_path"], first
        db_users.set_user_agent_role("alice-sub", AGENT, "editor")
        quiet.clear()
        second = seed("desk")
        assert second["status"] == "pending approval", second
        assert second["secrets_reason"] == releases.SECRETS_SERVER and second["adds_server"] is True, second
        assert quiet == [("user", "mo-sub")], quiet
        with pytest.raises(app_deploy.DeployError, match=outside_reach.LOWERS_MANAGER):
            _approve(second["app_id"], "alice-sub")
        assert _approve(second["app_id"], "mo-sub")["release"] == second["release"]
    finally:
        asyncio.run(app_supervisor.stop_all())


def test_a_replacing_release_that_newly_needs_a_manager_tells_the_managers(
        agent_tree, placed, healthy, quiet):  # noqa: F811
    """An editor's release waits and the agent's editors and managers are
    told; the release that replaces it needs a key with no value, which a
    manager sets: the managers are told again, the editors not."""
    _person("ed-sub", "ed", agent_role="editor")
    root = _shared(agent_tree, SECRET_APP, server=SERVER_OK)
    asyncio.run(_first_with_server(root))
    task_store.set_deploy_state(_id(), requires_approval=True)
    (root / "client" / "index.html").write_text("<p>two</p>")
    quiet.clear()
    assert asyncio.run(_deploy_direct(root))["status"] == "pending approval"
    assert sorted(t for _s, t in quiet) == ["alice-sub", "ed-sub"], quiet
    quiet.clear()
    (root / "app.json").write_text(json.dumps({**SECRET_APP, "secrets": [
        {**SECRET_APP["secrets"][0], "required": True}]}))
    out = asyncio.run(_deploy_direct(root))
    assert out["superseded"] and out["waiting"] == "PAY_KEY is not set" and "brings_secrets" not in out, out
    assert quiet == [("user", "alice-sub")], quiet
    asyncio.run(app_supervisor.stop_all())


def test_hosts_reordered_respelled_or_removed_and_keys_with_no_server_stay_an_editor_s(
        agent_tree, placed, healthy, quiet):  # noqa: F811
    """On an app whose program reads a key, hosts in another order, spelled
    otherwise or one removed are no host added: an editor's. A copy with keys
    and no server gives no program a key: an editor's too."""
    _person("ed-sub", "ed", agent_role="editor")
    doc = {**SECRET_APP, "egress": HOSTS}
    root = _shared(agent_tree, doc, server=SERVER_OK)

    async def first() -> None:
        await _first_with_server(root)
        task_store.set_deploy_state(_id(), requires_approval=False)
    asyncio.run(first())
    for egress in (HOSTS[::-1], [HOSTS[1], HOSTS[0].upper() + "."], HOSTS[:1]):
        (root / "app.json").write_text(json.dumps({**doc, "egress": egress}))
        out = asyncio.run(_deploy_direct(root))
        assert not out.get("secrets_reason") and "brings_secrets" not in out, (egress, out)
        if out["status"] == "pending approval":
            assert _approve(out["app_id"], "ed-sub")["release"] == out["release"]
    plain = _shared(agent_tree, PLATFORM_APP, slug="plain")
    one = asyncio.run(_deploy_direct(plain, "plain"))
    if one["status"] == "pending approval":
        _approve(one["app_id"], "alice-sub")
    task_store.set_deploy_state(_id("plain"), requires_approval=False)
    (plain / "app.json").write_text(json.dumps(SECRET_APP))
    out = asyncio.run(_deploy_direct(plain, "plain"))
    assert out["status"] == "pending approval" and not out.get("secrets_reason"), out
    assert _approve(out["app_id"], "ed-sub")["release"] == out["release"]
    asyncio.run(app_supervisor.stop_all())
