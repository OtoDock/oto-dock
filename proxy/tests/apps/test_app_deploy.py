"""Deploying folder apps.

Load-bearing: app.json is validated as a whole (the handlers, exports,
bindings and requires blocks by their shapes, egress public only, file
prefixes by the rules) and every block lands on the row; a deploy cuts a release
and viewers are served it; a manifest that is not approved (or the
per-app switch) parks the release as pending until a human approves it,
which also approves the manifest; a rejected release restores the live
manifest; a viewer's session cannot deploy a shared app; a broken server
leaves the previous release running; rollback restores the database copy
and keeps a snapshot of the current one; pin_app on a folder deploys.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import config
from app import app
from auth.path_policy import SecurityContext
from auth.providers import UserContext, get_current_user
from core.session import session_state
from services.apps import (
    app_deploy,
    app_sandbox,
    app_supervisor,
    outside_reach,
    releases,
)
from storage import database as task_store

client = TestClient(app)

AGENT = "deploy-agent"
SID = "sess-deploy-alice"
SID_SHARED = "sess-deploy-shared"
SID_VIEWER = "sess-deploy-bob"

SERVER_OK = """
const port = Number(process.env.PORT || 3000);
Bun.serve({ port, hostname: "0.0.0.0", fetch(req) {
  const u = new URL(req.url);
  if (u.pathname === "/_health") return new Response("ok");
  return new Response("v" + (process.env.APP_V || "1"));
}});
"""
SERVER_BROKEN = 'console.log("boom"); process.exit(5);\n'


def _user(sub: str = "alice-sub", agent_roles: dict[str, str] | None = None,
          is_api_key: bool = False) -> UserContext:
    roles = {AGENT: "manager"} if agent_roles is None else agent_roles
    return UserContext(sub=sub, email=f"{sub}@test.com", name=sub, role="member",
                       agents=list(roles.keys()), is_api_key=is_api_key, agent_roles=roles)


ALICE = _user()
BOB = _user("bob-sub", {AGENT: "viewer"})


def _as(user: UserContext | None) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


@pytest.fixture(autouse=True)
def _clean():
    from api.apps import apps as apps_api
    _as(ALICE)
    apps_api._fire_rate.clear()
    yield
    app.dependency_overrides.pop(get_current_user, None)
    app_supervisor._instances.clear()
    app_supervisor._locks.clear()


def _agent_tree(tmp_path, monkeypatch):
    """The deploy tests' agent folder, its two people and their sessions."""
    agents_root = tmp_path / "agents"
    (agents_root / AGENT / "users" / "alice" / "workspace").mkdir(parents=True)
    (agents_root / AGENT / "users" / "bob" / "workspace").mkdir(parents=True)
    (agents_root / AGENT / "workspace").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents_root)
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", agents_root.resolve())
    from storage.pg import get_conn
    for sub, name in (("alice-sub", "alice"), ("bob-sub", "bob")):
        task_store.upsert_user(sub, f"{sub}@test.com", name.title(), "member")
        with get_conn() as conn:
            conn.execute("UPDATE users SET username=%s WHERE sub=%s", (name, sub))
            conn.commit()
    task_store.add_user_agent("alice-sub", AGENT, "manager", "test")
    task_store.add_user_agent("bob-sub", AGENT, "viewer", "test")
    session_state.set_session_security(SID, SecurityContext(
        role="manager", username="alice", agent=AGENT, is_admin_agent=False))
    session_state.set_session_security(SID_SHARED, SecurityContext(
        role="manager", username="", agent=AGENT, is_admin_agent=False))
    session_state.set_session_security(SID_VIEWER, SecurityContext(
        role="viewer", username="bob", agent=AGENT, is_admin_agent=False,
        session_scope="agent"))
    yield agents_root / AGENT
    for sid in (SID, SID_SHARED, SID_VIEWER):
        session_state._session_security.pop(sid, None)


@pytest.fixture
def agent_tree(tmp_path, monkeypatch):
    yield from _agent_tree(tmp_path, monkeypatch)


def _hook(op: str, payload: dict, sid: str = SID):
    payload.setdefault("session_id", sid)
    with patch("api.hooks.app_deploy.verify_session_match_async"), \
            patch("api.hooks.pins.verify_session_match_async"):
        return client.post(f"/v1/hooks/apps/{op}", json=payload,
                           headers={"Authorization": "Bearer dummy"})


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def _folder(agent_tree: Path, slug: str = "board", *, username: str = "alice",
            manifest: dict | None = None, html: str = "<p>v1</p>", server: str | None = None) -> Path:
    root = agent_tree / (f"users/{username}/workspace" if username else "workspace") / "apps" / slug
    files = {"app.json": json.dumps(manifest if manifest is not None else {"title": "Board"}),
             "client/index.html": html}
    if server is not None:
        files["server/index.ts"] = server
    return _write(root, files)


def _served(app_id: str, **params) -> str:
    r = client.get(f"/v1/apps/{app_id}/html", params=params)
    assert r.status_code == 200, r.text
    return r.text


# ── app.json ────────────────────────────────────────────────────────────────


def test_app_json_is_validated_as_a_whole(agent_tree):
    v = lambda doc, shared=False: app_deploy.validate_app_json(doc, AGENT, shared)
    m = v({"title": "Board", "actions": [], "files": {"read": ["workspace/notes"]},
           "egress": ["api.example.com", "93.184.216.34"]})
    assert m.title == "Board" and m.actions_json == "[]"
    assert json.loads(m.files_json) == {"read": ["users/{owner}/workspace/notes"], "write": []}
    assert json.loads(m.egress_json) == ["api.example.com", "93.184.216.34"]
    assert v({"files": {"read": ["knowledge/docs"]}}, shared=True).files_json.startswith('{"read":["knowledge/docs"]')
    for bad in (
        {"catalog": {"feeds": ["sessions"]}},
        {"nope": 1},
        {"egress": ["10.0.0.5"]},
        {"egress": ["127.0.0.1"]},
        {"egress": ["*.example.com"]},
        {"egress": ["localhost"]},
        {"egress": ["example.com:443"]},
        {"files": {"read": ["../x"]}},
        {"files": {"read": ["config/x"]}},
        {"files": {"read": ["workspace/.credentials/x"]}},
        {"files": {"read": ["workspace/apps/board/data"]}},
        {"files": {"write": ["knowledge/docs"]}},
        {"files": {"read": [f"workspace/{i}" for i in range(9)]}},
        {"files": {"read": ["knowledge/docs"]}},   # personal: the owner's tree only
        {"deploy_requires_approval": "yes"},
        {"actions": [{"id": "x"}]},
        {"title": "x" * 201},
    ):
        with pytest.raises(app_deploy.DeployError):
            v(bad)
    with pytest.raises(app_deploy.DeployError):
        app_deploy.read_app_json(agent_tree)  # no app.json there


BLOCKS = {
    "bindings": [{"name": "crm", "agent": "sales", "app": "leads"}],
    "handlers": {
        "on_schedule": {"digest": {"cron": "0 7 * * 1-5"}},
        "on_trigger": ["github"],
        "on_event": {"refresh": ["task_finished", "app:crm:lead-created"]},
    },
    "exports": {
        "methods": {"summary": {"description": "the week in numbers", "min_role": "editor"}},
        "snapshots": {"board": {"description": "the board as JSON"}},
        "events": {"lead-created": {"description": "a lead landed"}},
    },
    "requires": {"mcps": ["github-mcp"], "providers": ["github"]},
}


def test_the_manifest_blocks_are_validated_signed_and_carried(agent_tree):
    v = lambda doc, shared=True: app_deploy.validate_app_json(doc, AGENT, shared)
    m = v({"title": "Flow", **BLOCKS})
    for name in BLOCKS:
        assert json.loads(getattr(m, f"{name}_json")) == BLOCKS[name], name
    assert m.blocks()["requires"] == m.requires_json
    # Empty blocks canonicalise to nothing (the signature keeps the list form).
    e = v({"handlers": {}, "exports": {}, "bindings": [], "requires": {}})
    assert (e.handlers_json, e.exports_json, e.bindings_json, e.requires_json) == ("", "", "", "")
    for bad in (
        {"handlers": [{"on_schedule": "* * * * *"}]},
        {"handlers": {"on_schedule": {"Digest": {"cron": "0 7 * * *"}}}},
        {"handlers": {"on_schedule": {"digest": {"cron": "not a cron"}}}},
        {"handlers": {"on_schedule": {"digest": "0 7 * * *"}}},
        {"handlers": {"on_schedule": {"a": {"cron": "* * * * *"}}, "on_trigger": ["a"]}},
        {"handlers": {"on_event": {"r": ["nope"]}}},
        {"handlers": {"on_event": {"r": ["app:crm:x"]}}},            # no such binding
        {"handlers": {"on_event": {"r": []}}},
        {"handlers": {"on_trigger": [f"h{i}" for i in range(17)]}},
        {"handlers": {"on_event": {"r": ["notification_created"]}}},  # shared: never an inbox
        {"exports": {"x": {}}},
        {"exports": {"methods": {"m": {}}}},
        {"exports": {"methods": {"m": {"description": "x", "min_role": "admin"}}}},
        {"exports": {"methods": {"m": {"description": "x", "min_role": "none"}}}},
        {"exports": {"events": {"e": {"description": "x", "min_role": "editor"}}}},
        {"exports": {"methods": {"M": {"description": "x"}}}},
        {"bindings": [{"name": "x"}]},
        {"bindings": [{"name": "x", "agent": "A", "app": "b"}]},
        {"bindings": [{"name": "x", "agent": "a", "app": "b"}, {"name": "x", "agent": "c", "app": "d"}]},
        {"requires": {"tools": []}},
        {"requires": {"mcps": [""]}},
        {"requires": {"mcps": [f"m{i}" for i in range(17)]}},
    ):
        with pytest.raises(app_deploy.DeployError):
            v(bad)
    # A personal app may wake on its owner's notifications.
    assert "notification_created" in v({"handlers": {"on_event": {"r": ["notification_created"]}}},
                                       shared=False).handlers_json
    # Deployed: `requires` lands on the row without touching the signature
    # (an empty manifest goes live at once); the three signed blocks park
    # the release as pending; the list route carries every block and says
    # the manifest is not empty; the approval can be voided outright.
    _folder(agent_tree, "flow", username="", manifest={"title": "Flow", "requires": BLOCKS["requires"]})
    body = _hook("deploy", {"slug": "flow", "visibility": "agent"}, sid=SID_SHARED).json()
    assert body["status"] == "ok", body
    row = task_store.get_app(body["app_id"])
    assert json.loads(row["requires"]) == BLOCKS["requires"]
    assert task_store.canonical_manifest(row) == "[]" and task_store.app_actions_approved(row)
    (agent_tree / "workspace/apps/flow/app.json").write_text(json.dumps({"title": "Flow", **BLOCKS}))
    body = _hook("deploy", {"slug": "flow", "visibility": "agent"}, sid=SID_SHARED).json()
    assert body["status"] == "pending approval" and body["manifest_changed"] is True, body
    row = task_store.get_app(row["id"])
    assert not task_store.app_actions_approved(row)
    assert set(json.loads(task_store.canonical_manifest(row))) == {"actions", "handlers", "exports", "bindings"}
    _as(ALICE)
    listed = next(a for a in client.get(f"/v1/apps?agent={AGENT}").json()["apps"] if a["id"] == row["id"])
    assert listed["manifest_empty"] is False and listed["handlers"] == BLOCKS["handlers"]
    assert listed["exports"] == BLOCKS["exports"] and listed["bindings"] == BLOCKS["bindings"]
    assert listed["requires"] == BLOCKS["requires"]
    assert listed["requires_status"]["mcps"] == [{"name": "github-mcp", "label": "github-mcp", "assigned": False}]
    assert listed["requires_status"]["providers"] == [
        {"provider": "github", "mcp": "", "connected": False, "account": "", "identity": ""}]
    assert client.post(f"/v1/apps/{row['id']}/deploy/approve").status_code == 200
    row = task_store.get_app(row["id"])
    assert task_store.app_actions_approved(row)
    task_store.clear_app_approval(row["id"])
    row = task_store.get_app(row["id"])
    assert row["actions_approved_sig"] == "" and not task_store.app_actions_approved(row)


def test_an_export_floors_at_contributor_and_the_default_floor_is_never_stored(agent_tree):
    v = lambda exports: json.loads(app_deploy.validate_app_json(
        {"title": "T", "exports": exports}, AGENT, True).exports_json)
    assert v({"methods": {"m": {"description": "x", "min_role": "contributor"}}}) == {
        "methods": {"m": {"description": "x", "min_role": "contributor"}}}
    assert v({"methods": {"m": {"description": "x", "min_role": "viewer"}},
              "snapshots": {"s": {"description": "y", "min_role": "manager"}}}) == {
        "methods": {"m": {"description": "x"}}, "snapshots": {"s": {"description": "y", "min_role": "manager"}}}
    # The outside floor opens a method to outside people and is stored; a
    # snapshot cannot be one.
    assert v({"methods": {"book": {"description": "Book", "min_role": "external"}}}) == {
        "methods": {"book": {"description": "Book", "min_role": "external"}}}
    with pytest.raises(app_deploy.DeployError, match="only a method can be one"):
        v({"snapshots": {"s": {"description": "y", "min_role": "external"}}})


def test_the_shipped_templates_pass_the_validator_and_serve_what_they_declare():
    """The app-authoring templates are copied verbatim by authors and by
    community agents, so a block that no longer validates would ship as a
    broken app.json. Every template's manifest passes, and a declared
    handler has a route in the server that answers it."""
    root = config.MCPS_DIR / "custom" / "display-mcp" / "skills" / "app-authoring" / "templates"
    templates = sorted(p for p in root.iterdir() if p.is_dir())
    assert templates, root
    for tpl in templates:
        doc = json.loads((tpl / "app.json").read_text())
        m = app_deploy.validate_app_json(doc, AGENT, True)
        assert (tpl / "client" / "index.html").is_file(), tpl
        handlers = json.loads(m.handlers_json) if m.handlers_json else {}
        inbound = json.loads(m.inbound_json) if m.inbound_json else {}
        names = (list(handlers.get("on_trigger") or []) + list(handlers.get("on_schedule") or [])
                 + [spec["handler"] for spec in inbound.values()])
        if names:
            server = (tpl / "server" / "index.ts").read_text()
            assert "/_handler/" in server, tpl
            for name in names:
                assert f'"{name}"' in server, (tpl, name)
    # The kanban template is the worked example of an app built to be
    # shared: an exported read with no floor, a write at editor, both served.
    kanban = json.loads((root / "kanban" / "app.json").read_text())
    methods = kanban["exports"]["methods"]
    assert set(methods) == {"summary", "move"}
    assert "min_role" not in methods["summary"] and methods["move"]["min_role"] == "editor"
    server = (root / "kanban" / "server" / "index.ts").read_text()
    assert '"/api/summary"' in server and '"/api/move"' in server
    # The booking template is the worked example of secrets, inbound hooks
    # and external links: each of those blocks, a key that never enters
    # the sandbox, and every release a person's click.
    booking = json.loads((root / "booking" / "app.json").read_text())
    assert booking["deploy_requires_approval"] is True
    assert {s["name"] for s in booking["secrets"]} == {"STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET"}
    assert all(s["required"] for s in booking["secrets"])
    assert not any(s.get("env") for s in booking["secrets"])
    assert booking["inbound"]["stripe"] == {"verify": "stripe", "secret": "STRIPE_WEBHOOK_SECRET",
                                             "handler": "payment"}
    # What a visitor reaches is listed: the owner's /owner/* and the
    # callers' /api/* are not, so a link never reaches them.
    routes = ["/me", "/slots", "/register", "/login", "/logout", "/bookings", "/checkout", "/live"]
    assert booking["external"] == {"reach": {"routes": routes}, "links": ["checkout.stripe.com"],
                                   "challenge": ["/register"], "session_days": 30}
    assert app_deploy.validate_external(booking["external"])["reach"] == {"routes": routes}
    assert not any(r.startswith(("/owner", "/api")) for r in routes)
    assert [a["method"] for a in booking["actions"]] == ["notifications.create"]
    # Its caller half (2.0): the methods a caller's session reaches, each open
    # to external identities, served at /api/<method>.
    methods = booking["exports"]["methods"]
    assert set(methods) == {"slots", "book", "mine"}
    assert all(m["min_role"] == "external" for m in methods.values())
    server = (root / "booking" / "server" / "index.ts").read_text()
    for must in ("/egress/api.stripe.com/", "platform/notifications.create", "claim.session",
                 "Bun.password.hash", "x-forwarded-host", '"/api/book"', "claim.grant", "caller.verified"):
        assert must in server, must
    assert "process.env.STRIPE" not in server, "the key is the platform's, never the server's"
    page = (root / "booking" / "client" / "index.html").read_text()
    for must in ("otodock.session.set", "otodock.session.clear", "otodock.challenge", "otodock.openExternal",
                 "otodock.sharedLink", "X-OtoDock-Challenge"):
        assert must in page, must


def test_a_folder_without_its_page_never_deploys(agent_tree):
    # The check sits before any row is touched: a folder with an app.json
    # but no client/index.html is refused with the reason, not deployed
    # into a release that 404s.
    bare = agent_tree / "workspace" / "apps" / "bare"
    (bare / "server").mkdir(parents=True)
    (bare / "app.json").write_text('{"title": "Bare"}')
    with pytest.raises(app_deploy.DeployError, match="client/index.html"):
        asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "bare", bare, "workspace/apps/bare"))


def test_no_step_follows_a_link_out_of_the_workspace(agent_tree, tmp_path):
    """``apps/<slug>`` (or ``apps/`` itself) swapped for a link a session
    planted: deploy, check, preview and export would read another user's
    or another agent's folder, and import would write through it. Every one
    of them refuses; the folder behind the link is neither served nor
    touched."""
    other = _write(tmp_path / "elsewhere", {"app.json": json.dumps({"title": "Theirs"}),
                                            "client/index.html": "<p>theirs</p>",
                                            "client/secret.txt": "not yours"})
    _folder(agent_tree)
    row = task_store.get_app(_hook("deploy", {"slug": "board"}).json()["app_id"])
    board = agent_tree / row["rel_path"]
    shutil.rmtree(board)
    board.symlink_to(other, target_is_directory=True)
    for op, payload in (("deploy", {"slug": "board"}), ("check", {"slug": "board"}),
                        ("preview", {"slug": "board"}), ("export", {"slug": "board"}),
                        ("screenshot", {"slug": "board", "source": "working"})):
        r = _hook(op, payload)
        assert r.status_code == 400 and "leads out of the workspace" in r.text, (op, r.text)
    assert task_store.get_app(row["id"])["release_sha256"] == row["release_sha256"]
    assert not (agent_tree / "users/alice/workspace/apps/board.otoapp").exists()
    # The whole apps/ directory as the link: an import would write into it.
    board.unlink()
    _folder(agent_tree)
    bundle = _hook("export", {"slug": "board"}).json()["path"].lstrip("/")
    shutil.copy(agent_tree / bundle, agent_tree / "users/alice/workspace/board.otoapp")
    apps_dir = agent_tree / "users/alice/workspace/apps"
    shutil.rmtree(apps_dir)
    apps_dir.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    before = sorted(p.name for p in (tmp_path / "elsewhere").rglob("*"))
    r = _hook("import", {"path": "board.otoapp", "slug": "copy"})
    assert r.status_code == 400 and "leads out of the workspace" in r.text, r.text
    assert sorted(p.name for p in (tmp_path / "elsewhere").rglob("*")) == before


# ── deploy, pending, approve, reject ────────────────────────────────────────


def test_deploy_cuts_a_release_viewers_are_served_and_files_are_verified(agent_tree):
    _folder(agent_tree, html="<p>v1</p><script src=\"app.js\"></script>")
    (agent_tree / "users/alice/workspace/apps/board/client/app.js").write_text("console.log(1)")
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "ok" and body["release"] == 1, body
    row = task_store.get_app(body["app_id"])
    assert row["kind"] == "folder" and row["title"] == "Board"
    assert row["release_path"] == f"app-releases/users/alice/{row['id']}/1"
    assert row["deploy_state"] == "idle" and row["pending_release"] == 0
    assert "<p>v1</p>" in _served(row["id"])
    assert "<p>v1</p>" in client.get(f"/v1/apps/{row['id']}/client/{row['release_sha256']}/").text
    assert client.get(f"/v1/apps/{row['id']}/client/{row['release_sha256']}/app.js").text == "console.log(1)"
    # The working tree changes; viewers keep the release until the next deploy.
    (agent_tree / row["rel_path"] / "client" / "index.html").write_text("<p>v2</p>")
    assert "<p>v1</p>" in _served(row["id"])
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["release"] == 2 and "<p>v2</p>" in _served(row["id"])
    shaped = client.get(f"/v1/apps/{row['id']}").json()
    assert shaped["release"] == 2 and shaped["has_previous_release"] is True
    assert shaped["kind"] == "folder" and shaped["has_server"] is False
    # A single-file slug is not converted.
    single = task_store.upsert_app(AGENT, "alice", "alice-sub", "single",
                                   rel_path="users/alice/workspace/apps/single.html")
    (agent_tree / single["rel_path"]).write_text("<p>s</p>")
    _folder(agent_tree, "single")
    assert "single-file" in _hook("deploy", {"slug": "single"}).json()["detail"]


def test_the_row_says_whether_the_release_that_waits_has_a_server(agent_tree):
    manifest = {"title": "Board", "actions": [
        {"id": "me", "label": "Who am I", "type": "platform", "method": "viewer.me"}]}
    _folder(agent_tree, manifest=manifest, server=SERVER_OK)
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "pending approval", body
    shaped = client.get(f"/v1/apps/{body['app_id']}").json()
    assert shaped["pending_release"] == 1 and shaped["has_server"] is False   # nothing is live yet
    assert shaped["pending_has_server"] is True                               # what the approval card judges
    _folder(agent_tree, "plain", manifest=manifest)
    plain = _hook("deploy", {"slug": "plain"}).json()
    assert client.get(f"/v1/apps/{plain['app_id']}").json()["pending_has_server"] is False


def test_a_release_that_names_a_tool_to_grade_waits_for_approval(agent_tree):
    """A ``setup.status`` action's ``mcps`` sit inside the signed actions: a
    release that adds a name, or drops one, waits for approval as any
    changed action does, while a need added to ``requires`` alone does not."""
    state = {"id": "s", "label": "State", "type": "platform", "method": "setup.status"}
    _folder(agent_tree, "home", manifest={"title": "Home", "actions": [state]})
    body = _hook("deploy", {"slug": "home"}).json()
    assert body["status"] == "pending approval", body
    assert client.post(f"/v1/apps/{body['app_id']}/deploy/approve").status_code == 200
    app_json = agent_tree / "users/alice/workspace/apps/home/app.json"
    app_json.write_text(json.dumps({"title": "Home", "actions": [state], "requires": {"mcps": ["schedules-mcp"]}}))
    body = _hook("deploy", {"slug": "home"}).json()
    assert body["status"] == "ok", body
    assert task_store.app_actions_approved(task_store.get_app(body["app_id"]))
    for names in (["schedules-mcp"], ["schedules-mcp", "google-workspace"], ["google-workspace"]):
        app_json.write_text(json.dumps({"title": "Home", "actions": [{**state, "mcps": names}]}))
        body = _hook("deploy", {"slug": "home"}).json()
        assert body["status"] == "pending approval" and body["manifest_changed"] is True, (names, body)
        row = task_store.get_app(body["app_id"])
        assert not task_store.app_actions_approved(row)
        assert json.loads(row["actions"])[0]["mcps"] == names
        assert client.post(f"/v1/apps/{row['id']}/deploy/approve").status_code == 200
    # A name an install never heard of deploys: it grades as not installed.
    app_json.write_text(json.dumps({"title": "Home", "actions": [{**state, "mcps": ["nowhere-mcp"]}]}))
    assert _hook("deploy", {"slug": "home"}).json()["status"] == "pending approval"


def test_a_new_manifest_waits_for_approval_which_also_approves_it(agent_tree):
    manifest = {"title": "Board", "actions": [
        {"id": "me", "label": "Who am I", "type": "platform", "method": "viewer.me"}]}
    _folder(agent_tree, manifest=manifest)
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "pending approval" and body["release"] == 1
    assert body["manifest_changed"] is True and body["live_release"] == 0
    row = task_store.get_app(body["app_id"])
    assert row["deploy_state"] == "pending" and row["pending_release"] == 1
    assert row["release_path"] == "" and not task_store.app_actions_approved(row)
    # Nothing serves yet; the status names the change; a viewer may not approve.
    assert client.get(f"/v1/apps/{row['id']}/html").status_code == 404
    st = client.get(f"/v1/apps/{row['id']}/deploy/status").json()
    assert st["pending_release"] == 1 and st["manifest_approved"] is False
    assert sorted(st["changes"]["added"]) == ["app.json", "client/index.html"]
    # A viewer cannot even see a personal row; a bearer principal (an agent
    # session) is never a human at the card.
    _as(BOB)
    assert client.post(f"/v1/apps/{row['id']}/deploy/approve").status_code == 404
    _as(_user(is_api_key=True))
    assert client.post(f"/v1/apps/{row['id']}/deploy/approve").status_code == 403
    _as(ALICE)
    r = client.post(f"/v1/apps/{row['id']}/deploy/approve")
    assert r.status_code == 200 and r.json()["release"] == 1, r.text
    row = task_store.get_app(row["id"])
    assert task_store.app_actions_approved(row) and row["approved_by"] == "alice-sub"
    assert row["pending_release"] == 0 and releases.current_number(row) == 1
    assert "<p>v1</p>" in _served(row["id"])
    # The same manifest deploys straight through; a second pending is refused
    # while one waits; the per-app switch parks even an unchanged manifest.
    assert _hook("deploy", {"slug": "board"}).json()["status"] == "ok"
    manifest["deploy_requires_approval"] = True
    (agent_tree / row["rel_path"] / "app.json").write_text(json.dumps(manifest))
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "pending approval" and body["manifest_changed"] is False
    assert body["release"] == 3 and body["superseded"] == 0
    # A deploy while one waits replaces the waiting copy (nothing of it went
    # live) under a new number; the answer says which release it replaced.
    (agent_tree / row["rel_path"] / "client" / "index.html").write_text("<p>v3b</p>")
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "pending approval" and body["release"] == 4 and body["superseded"] == 3
    row = task_store.get_app(row["id"])
    assert row["pending_release"] == 4 and not (releases.app_release_dir(row) / "3").exists()
    assert "<p>v3b</p>" in (releases.app_release_dir(row) / "4" / "client" / "index.html").read_text()
    assert client.post(f"/v1/apps/{row['id']}/rollback").status_code == 409
    # Reject: the copy goes, the live release and its manifest stay.
    r = client.post(f"/v1/apps/{row['id']}/deploy/reject")
    assert r.status_code == 200 and r.json()["release"] == 4
    row = task_store.get_app(row["id"])
    assert row["pending_release"] == 0 and not (releases.app_release_dir(row) / "4").exists()
    assert releases.current_number(row) == 2 and task_store.app_actions_approved(row)
    assert client.post(f"/v1/apps/{row['id']}/deploy/approve").status_code == 409


def test_an_approval_names_the_manifest_the_card_showed(agent_tree):
    # A deploy while a release waits replaces the waiting copy AND its
    # manifest: the click approves only the pair the card rendered, never
    # what the agent shipped after it was drawn.
    manifest = {"title": "Board", "actions": [
        {"id": "me", "label": "Who am I", "type": "platform", "method": "viewer.me"}]}
    _folder(agent_tree, manifest=manifest)
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "pending approval"
    shown = task_store.get_app(body["app_id"])
    shown_sig = task_store.manifest_sig(shown)
    manifest["egress"] = ["api.example.com"]
    (agent_tree / shown["rel_path"] / "app.json").write_text(json.dumps(manifest))
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "pending approval" and body["superseded"] == 1 and body["release"] == 2
    row = task_store.get_app(shown["id"])
    assert task_store.manifest_sig(row) != shown_sig
    r = client.post(f"/v1/apps/{row['id']}/deploy/approve", json={"release": 2, "sig": shown_sig})
    assert r.status_code == 409, r.text
    row = task_store.get_app(row["id"])
    assert not task_store.app_actions_approved(row) and row["pending_release"] == 2
    assert client.post(f"/v1/apps/{row['id']}/deploy/approve",
                       json={"release": 1, "sig": task_store.manifest_sig(row)}).status_code == 409
    r = client.post(f"/v1/apps/{row['id']}/deploy/approve",
                    json={"release": 2, "sig": task_store.manifest_sig(row)})
    assert r.status_code == 200 and r.json()["release"] == 2, r.text
    assert task_store.app_actions_approved(task_store.get_app(row["id"]))


def test_a_code_only_replacement_never_rides_the_cards_approval(agent_tree):
    # The per-app switch parks every deploy, and a replacement that keeps
    # the manifest carries the same signature: only its number tells the
    # card's release from the one waiting now.
    _folder(agent_tree, manifest={"title": "Board", "deploy_requires_approval": True})
    body = _hook("deploy", {"slug": "board"}).json()
    shown, sig = body["release"], task_store.manifest_sig(task_store.get_app(body["app_id"]))
    app_id = body["app_id"]
    row = task_store.get_app(app_id)
    (agent_tree / row["rel_path"] / "client" / "index.html").write_text("<p>not shown</p>")
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "pending approval" and body["superseded"] == shown
    assert body["release"] != shown and task_store.manifest_sig(task_store.get_app(app_id)) == sig
    r = client.post(f"/v1/apps/{app_id}/deploy/approve", json={"release": shown, "sig": sig})
    assert r.status_code == 409, r.text
    assert task_store.get_app(app_id)["release_path"] == ""
    r = client.post(f"/v1/apps/{app_id}/deploy/approve", json={"release": body["release"], "sig": sig})
    assert r.status_code == 200 and "<p>not shown</p>" in _served(app_id), r.text


def test_a_folder_app_counts_against_the_app_cap(agent_tree, monkeypatch):
    # A folder row is a tab on the same strip as a single-file pin, so a new
    # one meets the same cap; a redeploy of one that exists never does.
    monkeypatch.setattr(task_store, "MAX_APPS_PER_SCOPE", 2)
    monkeypatch.setattr("storage.apps.db_apps.MAX_APPS_PER_SCOPE", 2)
    for slug in ("one", "two", "three"):
        _folder(agent_tree, slug)
    assert _hook("deploy", {"slug": "one"}).json()["status"] == "ok"
    assert _hook("deploy", {"slug": "two"}).json()["status"] == "ok"
    r = _hook("deploy", {"slug": "three"})
    assert "the limit of 2 apps is reached" in r.text and task_store.get_app_by_slug(AGENT, "alice", "three") is None, r.text
    assert "the limit of 2 apps is reached" in _hook("pin", {"slug": "three"}).text
    assert _hook("deploy", {"slug": "one"}).json()["status"] == "ok"
    assert task_store.count_apps(AGENT, "alice") == 2


def test_an_approval_reads_the_release_again_under_the_lock(agent_tree):
    # The click names what the person was shown (by default the row the
    # route judged): a deploy that replaced the waiting manifest since is
    # refused, never taken live unapproved.
    manifest = {"title": "Board", "actions": [
        {"id": "me", "label": "Who am I", "type": "platform", "method": "viewer.me"}]}
    _folder(agent_tree, manifest=manifest)
    body = _hook("deploy", {"slug": "board"}).json()
    shown = task_store.get_app(body["app_id"])
    manifest["egress"] = ["api.example.com"]
    (agent_tree / shown["rel_path"] / "app.json").write_text(json.dumps(manifest))
    assert _hook("deploy", {"slug": "board"}).json()["status"] == "pending approval"
    with pytest.raises(app_deploy.DeployError, match="changed"):
        asyncio.run(app_deploy.approve_pending(shown, "alice-sub"))
    row = task_store.get_app(shown["id"])
    assert releases.current_number(row) == 0 and row["pending_release"] and not task_store.app_actions_approved(row)


def test_a_deploy_waiting_on_an_approval_never_replaces_what_it_took_live(agent_tree):
    # An approval holds the deploy lock and takes the waiting release live;
    # a deploy that read the row before and waited for the lock must not
    # treat that release as its waiting copy to replace.
    manifest = {"title": "Board", "actions": [
        {"id": "me", "label": "Who am I", "type": "platform", "method": "viewer.me"}]}
    src = _folder(agent_tree, manifest=manifest)
    body = _hook("deploy", {"slug": "board"}).json()
    app_id, n = body["app_id"], body["release"]
    manifest["egress"] = ["api.example.com"]
    (src / "app.json").write_text(json.dumps(manifest))
    (src / "client" / "index.html").write_text("<p>v2</p>")

    async def race() -> dict:
        lock = app_deploy._deploy_lock(app_id)
        await lock.acquire()
        # The approval has approved the manifest it was shown ...
        shown = task_store.get_app(app_id)
        assert task_store.approve_app_actions(app_id, task_store.manifest_sig(shown), "alice-sub")
        deploy = asyncio.create_task(app_deploy.deploy_folder(
            AGENT, "alice", "alice-sub", "board", src, "users/alice/workspace/apps/board", cold=True))
        for _ in range(500):
            if lock._waiters:
                break
            await asyncio.sleep(0.01)
        # ... and takes its release live while the deploy waits.
        await app_deploy.go_live(shown, n, start=False)
        lock.release()
        return await deploy

    out = asyncio.run(race())
    row = task_store.get_app(app_id)
    assert releases.current_number(row) == n and out["release"] != n, out
    assert row["pending_release"] == out["release"] and out["superseded"] == 0
    live = releases.live_release_dir(row)
    assert (live / "client" / "index.html").read_text() == "<p>v1</p>"


def test_a_viewer_session_cannot_deploy_a_shared_app_and_pin_app_aliases_deploy(agent_tree):
    _folder(agent_tree, "team", username="")
    r = _hook("deploy", {"slug": "team", "visibility": "agent"}, sid=SID_VIEWER)
    assert r.status_code == 403
    body = _hook("deploy", {"slug": "team", "visibility": "agent"}, sid=SID_SHARED).json()
    assert body["status"] == "ok" and body["scope"] == "shared"
    row = task_store.get_app(body["app_id"])
    assert row["username"] == "" and row["release_path"].startswith("app-releases/shared/")
    # pin_app on the folder is the same deploy; its html/actions do not apply.
    (agent_tree / "workspace/apps/team/client/index.html").write_text("<p>t2</p>")
    body = _hook("pin", {"slug": "team", "visibility": "agent", "actions": []}, sid=SID_SHARED).json()
    assert body["release"] == 2 and "app.json" in body.get("note", "")
    assert "<p>t2</p>" in _served(row["id"])
    # The server's log is for who manages the app, as on the dashboard.
    assert _hook("logs", {"slug": "team", "visibility": "agent"}, sid=SID_VIEWER).status_code == 403
    assert _hook("logs", {"slug": "team", "visibility": "agent"}, sid=SID_SHARED).status_code == 200
    # A missing folder is a clear refusal.
    assert "no folder" in _hook("deploy", {"slug": "ghost"}).json()["detail"]


def test_rollback_restores_the_database_copy_and_keeps_a_snapshot(agent_tree):
    _folder(agent_tree)
    row = task_store.get_app(_hook("deploy", {"slug": "board"}).json()["app_id"])
    # The app wrote a row before release 2 went live.
    db = releases.app_data_dir(row) / "app.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE cards (id INTEGER PRIMARY KEY, t TEXT)")
    con.execute("INSERT INTO cards (t) VALUES ('one')")
    con.commit()
    con.close()
    (agent_tree / row["rel_path"] / "client" / "index.html").write_text("<p>v2</p>")
    assert _hook("deploy", {"slug": "board"}).json()["release"] == 2
    assert releases.db_before_path(row, 2).is_file()
    # More writes after release 2; a rollback keeps them in a snapshot and
    # restores the copy taken before release 2.
    con = sqlite3.connect(db)
    con.execute("INSERT INTO cards (t) VALUES ('two')")
    con.commit()
    con.close()
    r = client.post(f"/v1/apps/{row['id']}/rollback")
    assert r.status_code == 200 and r.json()["release"] == 1 and r.json()["db_restored"] is True
    snaps = list(releases.app_release_dir(row).glob("rollback-*.sqlite"))
    assert len(snaps) == 1 and r.json()["snapshot"] == snaps[0].name
    assert sqlite3.connect(snaps[0]).execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 2
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 1
    assert not Path(str(db) + "-wal").exists()
    assert "<p>v1</p>" in _served(row["id"])
    assert client.post(f"/v1/apps/{row['id']}/rollback").status_code == 409


def test_the_check_refuses_a_release_with_no_list_while_a_link_lives(agent_tree):
    """check_app refuses what the deploy refuses: an app with a shared link
    says what visitors reach in every release."""
    from api.sharing import external
    from storage.sharing import share_store
    _folder(agent_tree)
    row = task_store.get_app(_hook("deploy", {"slug": "board"}).json()["app_id"])
    assert _hook("check", {"slug": "board"}).json()["status"] == "ok"
    share_store.create_external_share(target_kind="app", target_id=row["id"], created_by="alice-sub",
                                      token_hash=external.token_hash("check-link-token"), public=True)
    body = _hook("check", {"slug": "board"}).json()
    assert body["status"] == "invalid" and "must say what visitors reach" in body["reason"]
    (agent_tree / row["rel_path"] / "app.json").write_text(json.dumps({"title": "Board", "external": {"reach": {}}}))
    assert _hook("check", {"slug": "board"}).json()["status"] == "ok"


def test_the_install_s_own_name_is_never_an_egress_host(monkeypatch):
    """An app reaches the platform through its own routes: the install's own
    public name is refused as an egress host at the check and the deploy, by
    the one reader the egress route asks too."""
    from api.apps import app_egress
    from services.apps import app_json
    monkeypatch.setattr(config, "get_platform_public_url", lambda: "agents.example.com")
    with pytest.raises(app_deploy.DeployError, match="is this install itself"):
        app_json.validate_egress(["api.vendor.example", "Agents.Example.com."])
    assert app_json.validate_egress(["api.vendor.example"]) == ["api.vendor.example"]
    assert app_egress._own_host() == "agents.example.com"
    monkeypatch.setattr(config, "get_platform_public_url", lambda: "")
    assert app_json.validate_egress(["agents.example.com"]) == ["agents.example.com"]


def test_the_check_reads_the_steps_as_a_deploy_does(agent_tree):
    """The check validates app.json with its folder, as a deploy does: a
    step whose script is not in the folder is refused at the check."""
    manifest = {"title": "Board", "handlers": {"on_schedule": {"digest": {"cron": "0 7 * * 1-5"}}},
                "steps": {"digest": {"run": "steps/digest.sh"}}}
    root = _folder(agent_tree, "board", manifest=manifest)
    body = _hook("check", {"slug": "board"}).json()
    assert body["status"] == "invalid" and "steps/digest.sh is not a file in the app folder" in body["reason"], body
    _write(root, {"steps/digest.sh": "#!/bin/sh\necho ok\n"})
    assert _hook("check", {"slug": "board"}).json()["status"] != "invalid"


def test_check_and_preview_never_touch_the_live_release(agent_tree):
    _folder(agent_tree)
    row = task_store.get_app(_hook("deploy", {"slug": "board"}).json()["app_id"])
    (agent_tree / row["rel_path"] / "client" / "index.html").write_text("<p>draft</p>")
    body = _hook("check", {"slug": "board"}).json()
    assert body["status"] == "ok" and body["server"] == "none" and body["files"] == 2
    # The ack says which blocks parsed, so a block dropped for a typo shows
    # here and not on the approval card.
    assert body["manifest"] == {"actions": 0, "files": False, "egress": False,
                                "handlers": False, "exports": False, "bindings": False,
                                "requires": False, "steps": False, "secrets": False,
                                "inbound": False, "external": False}
    (agent_tree / row["rel_path"] / "app.json").write_text(json.dumps({
        "title": "Board", "handlers": {"on_trigger": ["gh"]},
        "exports": {"snapshots": {"board": {"description": "the columns and their cards"}}},
        "requires": {"mcps": ["github-mcp"]}}))
    assert _hook("check", {"slug": "board"}).json()["manifest"] == {
        "actions": 0, "files": False, "egress": False, "handlers": True,
        "exports": True, "bindings": False, "requires": True, "steps": False, "secrets": False,
        "inbound": False, "external": False}
    (agent_tree / row["rel_path"] / "app.json").write_text('{"handlers": [1]}')
    assert _hook("check", {"slug": "board"}).json()["status"] == "invalid"
    (agent_tree / row["rel_path"] / "app.json").write_text('{"title": "Board"}')
    # A preview copy with its own hash and its own data; the release is untouched.
    db = releases.app_data_dir(row) / "app.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(db).execute("CREATE TABLE t (x)").connection.commit()
    body = _hook("preview", {"slug": "board"}).json()
    assert body["status"] == "ok" and body["url"] == f"/apps/{row['id']}?preview=1"
    assert (releases.preview_dir(row) / "data" / "app.db").is_file()
    assert client.get(f"/v1/apps/{row['id']}").json()["preview_sha"] == body["sha"]
    assert "<p>draft</p>" in client.get(f"/v1/apps/{row['id']}/client/{body['sha']}/?preview=1").text
    assert "<p>v1</p>" in _served(row["id"])
    _as(BOB)
    assert client.get(f"/v1/apps/{row['id']}").status_code == 404  # personal row


async def _may_write_back(session_id, agent, rel_path):
    return True


def _entries(paths: list[str]) -> list[dict]:
    """The listing as ``list_remote_entries`` shapes it."""
    return [{"path": p, "size": 1} for p in paths]


def test_pull_folder_brings_the_satellite_tree_within_the_caps(agent_tree, monkeypatch):
    from core.remote import remote_file_flow as rff
    listing = ["users/alice/workspace/apps/board/app.json",
               "users/alice/workspace/apps/board/client/index.html",
               "users/alice/workspace/apps/board/data/app.db",
               "users/alice/workspace/apps/board/.env",
               "users/alice/workspace/apps/board/server/node_modules/x.js"]
    pulled: list[str] = []

    async def fake_list(sid, prefix, *, report_skipped=False):
        return _entries(listing)

    async def fake_pull(sid, rel, clash=None):
        pulled.append(rel)
        p = agent_tree / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}" if rel.endswith("app.json") else "<p>r</p>")
        return p

    class Info:
        agent_name = AGENT

    monkeypatch.setattr(rff, "list_remote_entries", fake_list)
    monkeypatch.setattr(rff, "pull_through", fake_pull)
    monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: Info())
    monkeypatch.setattr(rff, "write_back_allowed", _may_write_back)
    root = agent_tree / "users/alice/workspace/apps/board"
    _write(root, {"client/stale.js": "gone on the satellite"})
    n = asyncio.run(app_deploy.pull_folder("sid", "users/alice/workspace/apps/board"))
    assert n == 2 and pulled == listing[:2]
    assert not (root / "client" / "stale.js").exists()
    # A link left in the platform copy is the rule's refusal, never an error
    # page (the check hook never answers 500).
    (root / "client" / "linked.js").symlink_to(root / "app.json")
    with pytest.raises(app_deploy.DeployError, match="symlink not allowed in an app"):
        asyncio.run(app_deploy.pull_folder("sid", "users/alice/workspace/apps/board"))
    (root / "client" / "linked.js").unlink()
    monkeypatch.setattr(app_deploy, "PULL_MAX_FILES", 1)
    with pytest.raises(app_deploy.DeployError):
        asyncio.run(app_deploy.pull_folder("sid", "users/alice/workspace/apps/board"))


@pytest.mark.parametrize("listing", [
    [],
    # Only what a pull never takes: the folder has no app file on the machine.
    ["users/alice/workspace/apps/board/data/app.db",
     "users/alice/workspace/apps/board/.env"],
])
def test_pull_folder_refuses_a_missing_or_empty_folder_and_keeps_the_copy(
        agent_tree, monkeypatch, listing):
    from core.remote import remote_file_flow as rff

    async def fake_list(sid, prefix, *, report_skipped=False):
        return _entries(listing)

    async def fake_pull(sid, rel, clash=None):
        raise AssertionError("nothing is pulled from an empty folder")

    class Info:
        agent_name = AGENT

    monkeypatch.setattr(rff, "list_remote_entries", fake_list)
    monkeypatch.setattr(rff, "pull_through", fake_pull)
    monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: Info())
    root = agent_tree / "users/alice/workspace/apps/board"
    _write(root, {"app.json": '{"title": "Board"}', "client/index.html": "<p>v1</p>"})
    with pytest.raises(app_deploy.DeployError, match="missing or empty on your machine"):
        asyncio.run(app_deploy.pull_folder("sid", "users/alice/workspace/apps/board"))
    assert (root / "app.json").is_file() and (root / "client" / "index.html").is_file()


def test_pull_folder_never_drops_data_dotfiles_or_node_modules(agent_tree, monkeypatch):
    from core.remote import remote_file_flow as rff
    listing = ["users/alice/workspace/apps/board/app.json"]

    async def fake_list(sid, prefix, *, report_skipped=False):
        return _entries(listing)

    async def fake_pull(sid, rel, clash=None):
        p = agent_tree / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}")
        return p

    class Info:
        agent_name = AGENT

    monkeypatch.setattr(rff, "list_remote_entries", fake_list)
    monkeypatch.setattr(rff, "pull_through", fake_pull)
    monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: Info())
    monkeypatch.setattr(rff, "write_back_allowed", _may_write_back)
    root = agent_tree / "users/alice/workspace/apps/board"
    kept = {"data/app.db": "db", "server/data/cache.json": "{}", ".env": "K=v",
            "server/node_modules/x.js": "x"}
    _write(root, kept)
    assert asyncio.run(app_deploy.pull_folder("sid", "users/alice/workspace/apps/board")) == 1
    for rel in kept:
        assert (root / rel).is_file(), rel


def test_pull_folder_refuses_a_folder_the_session_may_not_write_back(agent_tree, monkeypatch):
    """The pulls replace platform files and the step after them removes the
    ones the machine lacks, so a folder the session may not write back
    (the turn-end sync's own rule) refuses before either."""
    from core.remote import remote_file_flow as rff

    async def fake_list(sid, prefix, *, report_skipped=False):
        return _entries(["workspace/apps/board/app.json", "workspace/apps/board/client/index.html"])

    async def fake_pull(sid, rel, clash=None):
        raise AssertionError("nothing is pulled into a folder the session may not write")

    async def held(session_id, agent, rel_path):
        return False

    class Info:
        agent_name = AGENT

    monkeypatch.setattr(rff, "list_remote_entries", fake_list)
    monkeypatch.setattr(rff, "pull_through", fake_pull)
    monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: Info())
    monkeypatch.setattr(rff, "write_back_allowed", held)
    root = agent_tree / "workspace/apps/board"
    _write(root, {"app.json": '{"title": "Board"}', "client/old.js": "kept"})
    with pytest.raises(app_deploy.DeployError, match="may not copy files from your machine"):
        asyncio.run(app_deploy.pull_folder("sid", "workspace/apps/board"))
    assert (root / "app.json").is_file() and (root / "client" / "old.js").is_file()


def test_pull_folder_removes_only_what_the_session_may_write_back(agent_tree, monkeypatch):
    """A removal is a write-back of the machine's absence: each removed
    path is judged by the same gate as the pulls."""
    from core.remote import remote_file_flow as rff

    async def fake_list(sid, prefix, *, report_skipped=False):
        return _entries(["users/alice/workspace/apps/board/app.json"])

    async def fake_pull(sid, rel, clash=None):
        return agent_tree / rel

    async def gate(session_id, agent, rel_path):
        return not rel_path.endswith("keep.js")

    class Info:
        agent_name = AGENT

    monkeypatch.setattr(rff, "list_remote_entries", fake_list)
    monkeypatch.setattr(rff, "pull_through", fake_pull)
    monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: Info())
    monkeypatch.setattr(rff, "write_back_allowed", gate)
    root = agent_tree / "users/alice/workspace/apps/board"
    _write(root, {"app.json": "{}", "client/keep.js": "held", "client/gone.js": "x"})
    assert asyncio.run(app_deploy.pull_folder("sid", "users/alice/workspace/apps/board")) == 1
    assert (root / "client" / "keep.js").is_file() and not (root / "client" / "gone.js").exists()


def test_pull_folder_keeps_what_the_machine_could_not_read(agent_tree, monkeypatch):
    """A file the machine cannot read, and everything under a folder it
    cannot list, is neither pulled nor taken for gone; a folder above the
    deploy's own that it cannot read refuses the deploy."""
    from core.remote import remote_file_flow as rff
    board = "users/alice/workspace/apps/board"
    listing = [{"path": f"{board}/app.json", "size": 1},
               {"path": f"{board}/client/locked.js", "size": 0, "skipped": "unreadable"},
               {"path": f"{board}/server", "size": 0, "skipped": "unreadable_dir", "dir": True}]

    async def fake_list(sid, prefix, *, report_skipped=False):
        assert report_skipped is True
        return listing

    async def fake_pull(sid, rel, clash=None):
        p = agent_tree / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}")
        return p

    class Info:
        agent_name = AGENT

    monkeypatch.setattr(rff, "list_remote_entries", fake_list)
    monkeypatch.setattr(rff, "pull_through", fake_pull)
    monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: Info())
    monkeypatch.setattr(rff, "write_back_allowed", _may_write_back)
    root = agent_tree / board
    _write(root, {"client/locked.js": "locked", "client/stale.js": "gone", "server/index.ts": "kept",
                  "server/lib/x.ts": "kept"})
    assert asyncio.run(app_deploy.pull_folder("sid", board)) == 1
    assert (root / "client" / "locked.js").read_text() == "locked"
    assert (root / "server" / "index.ts").is_file() and (root / "server" / "lib" / "x.ts").is_file()
    assert not (root / "client" / "stale.js").exists()
    listing.append({"path": "users/alice/workspace/apps", "size": 0, "skipped": "unreadable_dir", "dir": True})
    with pytest.raises(app_deploy.DeployError, match="cannot read the folder"):
        asyncio.run(app_deploy.pull_folder("sid", board))
    assert (root / "app.json").is_file()


def test_a_broken_server_leaves_the_previous_release_running(agent_tree, placed, healthy):
    """The pipeline itself, against the compute machine: a release whose
    server the machine cannot start is refused and removed while the
    previous one keeps serving, and a good one switches blue/green."""
    src = _folder(agent_tree, server=SERVER_OK)
    rel_dir = "users/alice/workspace/apps/board"
    answers = placed.answer

    def release_of(frame: dict) -> str:
        return next(b["rel"] for b in frame["sandbox"]["binds"] if b["sandbox"] == "/app")

    async def run() -> None:
        first = await app_deploy.deploy_folder(AGENT, "alice", "alice-sub", "board", src, rel_dir)
        assert first["status"] == "pending approval" and first["adds_server"] is True, first
        body = await app_deploy.approve_pending(task_store.get_app(first["app_id"]), "alice-sub")
        assert body["status"] == "ok" and body["release"] == 1, body
        row = task_store.get_app(body["app_id"])
        inst = app_supervisor.get(row["id"])
        assert inst is not None and inst.state == "up"
        [first] = placed.of("app_server_start")
        assert first["instance"] == "live" and release_of(first).endswith("/1")
        # A broken server: refused with the reason, release 1 keeps serving
        # on the same instance, the failed copy is gone.
        (src / "server" / "index.ts").write_text(SERVER_BROKEN)
        placed.answer = lambda msg: (
            RuntimeError("Satellite command error: The app server exited at once.\nboom")
            if msg["type"] == "app_server_start" else answers(msg))
        with pytest.raises(app_deploy.DeployError) as e:
            await app_deploy.deploy_folder(AGENT, "alice", "alice-sub", "board", src, rel_dir)
        assert "previous one keeps serving" in str(e.value) and "boom" in str(e.value)
        row = task_store.get_app(row["id"])
        assert releases.current_number(row) == 1 and releases.release_numbers(row) == [1]
        assert app_supervisor.get(row["id"]) is inst and inst.state == "up" and inst.proc.returncode is None
        assert release_of(placed.of("app_server_start")[-1]).endswith("/2") and not placed.of("app_server_stop")
        # A good server switches blue/green: the machine starts the new
        # release, the old server is stopped, the row points at the new one.
        placed.answer = answers
        (src / "server" / "index.ts").write_text(SERVER_OK.replace('"1"', '"2"'))
        body = await app_deploy.deploy_folder(AGENT, "alice", "alice-sub", "board", src, rel_dir)
        assert body["status"] == "ok" and body["release"] == 2  # the failed copy left no number behind
        fresh = app_supervisor.get(row["id"])
        assert fresh is not inst and fresh.state == "up" and inst.proc.returncode is not None
        assert release_of(placed.of("app_server_start")[-1]).endswith("/2")
        assert [m["server_id"] for m in placed.of("app_server_stop")] == [first["server_id"]]
        assert app_deploy.status(task_store.get_app(row["id"]))["server"] == "up"
        await app_supervisor.stop_all()

    asyncio.run(run())


# ── the static checks ────────────────────────────────────────────────────────


def test_a_page_the_sandbox_would_refuse_never_deploys(agent_tree):
    # The lint sits before the row: a raw fetch, a form and an undeclared
    # feed are refused by deploy, check and pin_app alike, with the file
    # and the line, and no app is registered.
    bad = '<form><input></form><script>fetch("/api/x"); otodock.feed("tasks", f);</script>'
    _folder(agent_tree, "lintbad", html=bad)
    body = _hook("deploy", {"slug": "lintbad"}).json()
    assert body["status"] == "refused" and body["problems"] == 3, body
    rules = sorted(f["rule"] for f in body["findings"])
    assert rules == ["client.form", "client.raw-fetch", "client.undeclared-feed"]
    assert all(f["file"] == "client/index.html" and f["line"] >= 1 for f in body["findings"])
    assert task_store.get_app_by_slug(AGENT, "alice", "lintbad") is None
    body = _hook("check", {"slug": "lintbad"}).json()
    assert body["status"] == "refused" and body["problems"] == 3
    body = _hook("pin", {"slug": "lintbad", "html": ""}).json()
    assert body["status"] == "refused"
    # A warning rides along with a deploy that went through.
    _folder(agent_tree, "lintwarn", html='<script src="/ui-kit/tailwind.js"></script><script>alert("hi")</script>')
    body = _hook("deploy", {"slug": "lintwarn"}).json()
    assert body["status"] == "ok" and body["problems"] == 0 and body["warnings"] == 1, body
    assert body["findings"][0]["rule"] == "client.modal"


def test_a_single_file_pin_gets_the_client_rules(agent_tree):
    body = _hook("pin", {"slug": "single-lint", "html": "<form><input></form>", "actions": []}).json()
    assert body["status"] == "refused" and body["findings"][0]["rule"] == "client.form"
    assert task_store.get_app_by_slug(AGENT, "alice", "single-lint") is None
    body = _hook("pin", {"slug": "single-lint", "html": "<p>fine</p>", "actions": []}).json()
    assert body.get("status") != "refused" and task_store.get_app_by_slug(AGENT, "alice", "single-lint")
    assert "findings" not in body
    # A warning rides a pin that goes through, for the agent to fix.
    body = _hook("pin", {"slug": "single-lint", "html": "<p>fine</p><script>alert(1);</script>",
                         "actions": []}).json()
    assert body["status"] == "ok" and body["problems"] == 0 and body["warnings"] == 1
    assert [f["rule"] for f in body["findings"]] == ["client.modal"]
    # The pin's own answer keys stay beside the warnings.
    assert body["approval"] == "none" and body["release"] >= 1 and body["path"] == "/users/alice/workspace/apps/single-lint.html"


@pytest.mark.parametrize("op", ["deploy", "check", "preview", "export"])
def test_the_deploy_hooks_refuse_a_token_whose_holder_is_gone(agent_tree, op):
    """D1-to-verifier-owners: the folder-app hooks judge the session token's
    holder like the session routes: a person who no longer exists is refused
    before the hook runs, a living person's token reaches it."""
    from auth import token_holder
    from tests.conftest import live_session_token
    _folder(agent_tree)
    token_holder.reset_for_tests()
    try:
        ghost = live_session_token(SID, AGENT, "ghost-sub")
        r = client.post(f"/v1/hooks/apps/{op}", json={"session_id": SID, "slug": "board"},
                        headers={"Authorization": f"Bearer {ghost}"})
        assert r.status_code == 401, r.text
        alive = live_session_token(SID, AGENT, "alice-sub")
        with patch("api.hooks.pins.verify_session_match_async"):
            r = client.post(f"/v1/hooks/apps/{op}", json={"session_id": SID, "slug": "board"},
                            headers={"Authorization": f"Bearer {alive}"})
        assert r.status_code != 401, r.text
    finally:
        token_holder.reset_for_tests()


def test_a_deploy_never_turns_the_approval_switch_off(agent_tree, monkeypatch):
    """A deploy may raise ``deploy_requires_approval``, never
    lower it: a release whose app.json says false on a row with the switch
    on parks and says so, and only a person's approval of that release
    lowers the switch, once the release is live; an absent key keeps it."""
    manifest = {"title": "Board", "deploy_requires_approval": True}
    root = _folder(agent_tree, "board", username="", manifest=manifest)
    body = _hook("deploy", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED).json()
    assert body["status"] == "pending approval", body
    app_id = body["app_id"]
    assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code == 200
    assert task_store.get_app(app_id)["deploy_requires_approval"] is True
    # A service session ships new code with the switch set false: it parks.
    manifest["deploy_requires_approval"] = False
    (root / "app.json").write_text(json.dumps(manifest))
    (root / "client" / "index.html").write_text("<p>v2</p>")
    body = _hook("deploy", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED).json()
    assert body["status"] == "pending approval" and body["lowers_approval"] is True, body
    assert body["reason"] == "turns off approval for every deploy"
    assert task_store.get_app(app_id)["deploy_requires_approval"] is True
    assert client.get(f"/v1/apps/{app_id}/deploy/status").json()["lowers_approval"] is True
    # A release that fails to start lowers nothing.
    async def _broken(*a, **kw):
        raise app_sandbox.AppStartError("boom")

    (root / "server").mkdir()
    (root / "server" / "index.ts").write_text(SERVER_BROKEN)
    body = _hook("deploy", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED).json()
    assert body["status"] == "pending approval", body
    with monkeypatch.context() as m:
        m.setattr(app_supervisor, "start", _broken)
        assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code != 200
    assert task_store.get_app(app_id)["deploy_requires_approval"] is True
    # A pending copy whose app.json can no longer be read is not the card's:
    # nothing is approved and the switch stays on.
    (root / "server" / "index.ts").unlink()
    (root / "server").rmdir()
    body = _hook("deploy", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED).json()
    assert body["status"] == "pending approval" and body["lowers_approval"] is True, body
    row = task_store.get_app(app_id)
    (releases.app_release_dir(row) / str(body["release"]) / "app.json").unlink()
    r = client.post(f"/v1/apps/{app_id}/deploy/approve")
    assert r.status_code == 409 and r.json()["detail"] == outside_reach.COPY_NOT_CARD
    assert task_store.get_app(app_id)["deploy_requires_approval"] is True
    assert client.post(f"/v1/apps/{app_id}/deploy/reject").status_code == 200
    # A person's approval of the lowering release lowers the switch; the
    # next code-only deploy goes live.
    (root / "client" / "index.html").write_text("<p>v2b</p>")
    body = _hook("deploy", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED).json()
    assert body["status"] == "pending approval" and body["lowers_approval"] is True, body
    assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code == 200
    row = task_store.get_app(app_id)
    assert row["deploy_requires_approval"] is False
    assert client.get(f"/v1/apps/{app_id}/deploy/status").json().get("lowers_approval") is not True
    (root / "client" / "index.html").write_text("<p>v3</p>")
    assert _hook("deploy", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED).json()["status"] == "ok"
    # An absent key keeps the switch: the release parks, nothing is lowered.
    manifest = {"title": "Other", "deploy_requires_approval": True}
    root2 = _folder(agent_tree, "other", username="", manifest=manifest)
    body = _hook("deploy", {"slug": "other", "visibility": "agent"}, sid=SID_SHARED).json()
    other = body["app_id"]
    assert client.post(f"/v1/apps/{other}/deploy/approve").status_code == 200
    (root2 / "app.json").write_text(json.dumps({"title": "Other"}))
    body = _hook("deploy", {"slug": "other", "visibility": "agent"}, sid=SID_SHARED).json()
    assert body["status"] == "pending approval" and not body.get("lowers_approval"), body
    assert client.post(f"/v1/apps/{other}/deploy/approve").status_code == 200
    assert task_store.get_app(other)["deploy_requires_approval"] is True


def test_the_company_default_starts_a_new_app_waiting_and_a_manager_lowers_its_switch(agent_tree):
    """With the admin's company default on, a new app's row starts with the
    switch on and its first release waits; an app made before keeps its
    switch off. A release that turns the switch off waits, an editor's
    approval of it is refused with the sentence, a manager's lowers it."""
    from api.apps.apps import shape_app_rows
    from services.apps import release_hold
    editor = _user("ed-sub", {AGENT: "editor"})
    task_store.upsert_user("ed-sub", "ed-sub@test.com", "Ed", "member")
    task_store.add_user_agent("ed-sub", AGENT, "editor", "test")
    before = _folder(agent_tree, "before", username="", manifest={"title": "Before"})
    assert _hook("deploy", {"slug": "before", "visibility": "agent"}, sid=SID_SHARED).json()["status"] == "ok"
    task_store.set_platform_setting(release_hold.EVERY_RELEASE_WAITS, "1")
    try:
        (before / "client" / "index.html").write_text("<p>v2</p>")
        body = _hook("deploy", {"slug": "before", "visibility": "agent"}, sid=SID_SHARED).json()
        assert body["status"] == "ok" and not task_store.get_app(body["app_id"])["deploy_requires_approval"]
        root = _folder(agent_tree, "board", username="", manifest={"title": "Board"})
        body = _hook("deploy", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED).json()
        assert body["status"] == "pending approval" and not body.get("lowers_approval"), body
        app_id = body["app_id"]
        assert task_store.get_app(app_id)["deploy_requires_approval"] is True
        _as(editor)
        assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code == 200
        assert task_store.get_app(app_id)["deploy_requires_approval"] is True
        (root / "app.json").write_text(json.dumps({"title": "Board", "deploy_requires_approval": False}))
        body = _hook("deploy", {"slug": "board", "visibility": "agent"}, sid=SID_SHARED).json()
        assert body["status"] == "pending approval" and body["lowers_approval"] is True, body
        row = task_store.get_app(app_id)
        assert shape_app_rows([row], editor)[0]["can_approve"] is False
        assert shape_app_rows([row], ALICE)[0]["can_approve"] is True
        r = client.post(f"/v1/apps/{app_id}/deploy/approve")
        assert r.status_code == 409 and r.json()["detail"] == outside_reach.LOWERS_MANAGER
        assert task_store.get_app(app_id)["deploy_requires_approval"] is True
        _as(ALICE)
        assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code == 200
        assert task_store.get_app(app_id)["deploy_requires_approval"] is False
        # Every other release stays the editor's to approve.
        (root / "app.json").write_text(json.dumps({"title": "Board", "deploy_requires_approval": True}))
        assert _hook("deploy", {"slug": "board", "visibility": "agent"},
                     sid=SID_SHARED).json()["status"] == "pending approval"
        _as(editor)
        assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code == 200
    finally:
        task_store.set_platform_setting(release_hold.EVERY_RELEASE_WAITS, "0")


def test_a_linked_manifest_or_entry_page_is_never_read(agent_tree, tmp_path):
    """An app's ``app.json`` or ``client/`` that is a link is
    refused by the check and the deploy with the rule's own sentence, before
    anything is read through it: nothing of the target reaches the answer
    and no release is cut."""
    outside = tmp_path / "outside"
    (outside / "client").mkdir(parents=True)
    (outside / "keys.json").write_text(json.dumps({"db_password": "x", "smtp_key": "y"}))
    (outside / "client" / "index.html").write_text("<p>elsewhere</p>")
    leak = _folder(agent_tree, "leak")
    (leak / "app.json").unlink()
    (leak / "app.json").symlink_to(outside / "keys.json")
    for op in ("check", "deploy"):
        r = _hook(op, {"slug": "leak"})
        assert "db_password" not in r.text and "smtp_key" not in r.text, r.text
        assert "symlink not allowed in an app: app.json" in r.text, r.text
    page = _folder(agent_tree, "page")
    import shutil as _sh
    _sh.rmtree(page / "client")
    (page / "client").symlink_to(outside / "client")
    for op in ("check", "deploy"):
        r = _hook(op, {"slug": "page"})
        assert "symlink not allowed in an app: client/index.html" in r.text, r.text
    assert task_store.get_app_by_slug(AGENT, "alice", "leak") is None
    assert task_store.get_app_by_slug(AGENT, "alice", "page") is None


def test_a_link_in_a_registered_working_tree_is_a_refusal_on_render(agent_tree, monkeypatch):
    """A registered app's working tree that holds a link to a file answers
    the screenshot with the rule's sentence (400), never an error page; and
    a file swapped for a link between the check's walk and its copy is the
    same refusal on the check."""
    from services.apps import app_render
    src = _folder(agent_tree, "shot")
    assert _hook("deploy", {"slug": "shot"}).json()["status"] == "ok"
    (src / "client" / "linked.js").symlink_to(src / "app.json")
    r = _hook("screenshot", {"slug": "shot", "source": "working"})
    assert r.status_code == 400, r.text
    assert "symlink not allowed in an app: client/linked.js" in r.text, r.text
    (src / "client" / "linked.js").unlink()

    def swapped(row, source_dir):
        raise releases.ReleaseInvalid("symlink not allowed in an app: client/late.js")

    monkeypatch.setattr(app_render, "copy_working_tree", swapped)
    r = _hook("check", {"slug": "shot"})
    assert r.status_code == 400, r.text
    assert "symlink not allowed in an app: client/late.js" in r.text, r.text


def test_the_check_smoke_starts_a_copy_of_the_working_tree(agent_tree, monkeypatch):
    """A check that smoke-starts a server runs a copy of the working tree,
    never the folder a session can still change, and removes the copy, its
    stub's release root and what the registry kept for the stub's id."""
    from services.apps import app_tokens
    seen: list = []

    async def fake_smoke(row, tree_dir):
        seen.append((row["id"], tree_dir, (tree_dir / "server" / "index.ts").is_file()))
        # What a start keeps per id: its lock and its derived key.
        app_supervisor._lock((row["id"], app_supervisor.CHECK))
        app_tokens.public_key_b64(row["id"])
        return {"ok": True, "server": "up"}

    monkeypatch.setattr(app_supervisor, "smoke", fake_smoke)
    src = _folder(agent_tree, "smoky", server=SERVER_OK)
    body = _hook("check", {"slug": "smoky"}).json()
    assert body["status"] == "ok", body
    assert len(seen) == 1 and seen[0][2] is True
    stub_id, tree = seen[0][0], seen[0][1]
    assert tree.resolve() != src.resolve() and not tree.exists()
    assert tree.parent.name == stub_id and not tree.parent.exists()
    assert not any(key[0] == stub_id for key in app_supervisor._locks)
    assert stub_id not in app_tokens._keys


def test_two_checks_of_one_undeployed_slug_keep_their_own_copies(agent_tree, monkeypatch):
    """Each check of a slug with no row runs on its own stub (its own
    release root and supervisor key): the one that ends first removes its
    own copy and leaves the other's server tree in place."""
    from api.hooks import app_deploy as hook
    _folder(agent_tree, "smoky", server=SERVER_OK)
    started: list = []
    first_running = asyncio.Event()
    release_first = asyncio.Event()

    async def fake_smoke(row, tree_dir):
        started.append((row["id"], tree_dir))
        if len(started) == 1:
            first_running.set()
            await release_first.wait()
        return {"ok": tree_dir.is_dir() and (tree_dir / "server" / "index.ts").is_file(), "server": "up"}

    monkeypatch.setattr(app_supervisor, "smoke", fake_smoke)

    async def main():
        req = hook.HookAppDeployRequest(session_id=SID, slug="smoky")
        first = asyncio.create_task(hook.hook_app_check(req, authorization="Bearer dummy"))
        await first_running.wait()
        second = await hook.hook_app_check(req, authorization="Bearer dummy")
        alive = started[0][1].is_dir()
        release_first.set()
        return await first, second, alive

    with patch("api.hooks.app_deploy.verify_session_match_async"):
        first, second, alive = asyncio.run(main())
    assert first["status"] == "ok" and second["status"] == "ok", (first, second)
    (id1, tree1), (id2, tree2) = started
    assert id1 != id2 and id1.startswith("check-smoky-") and id2.startswith("check-smoky-")
    assert len(id1) == len("check-smoky-") + 8
    assert alive and tree1.parent != tree2.parent
    assert not tree1.parent.exists() and not tree2.parent.exists()


def test_the_deploys_render_and_the_preview_take_live_data_only_when_unreviewed_code_would_go_live(
        agent_tree, monkeypatch):
    """The copy a deploy renders before it goes live, and the preview of the
    working tree, run on a copy of the live database only when the release
    would go live without a person (the manifest approved, the approval
    switch off); else on empty data."""
    from services.apps import app_render
    seeds: list = []

    async def recording(row, tree_dir, *, approved, seed):
        seeds.append(seed)
        return app_render.RenderReport()

    monkeypatch.setattr(app_render, "render_tree", recording)
    _folder(agent_tree, "board")
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "ok", body
    row = task_store.get_app(body["app_id"])
    data = releases.app_data_dir(row)
    data.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data / "app.db")
    con.execute("CREATE TABLE t (x)")
    con.commit()
    con.close()
    assert _hook("deploy", {"slug": "board"}).json()["status"] == "ok"
    assert asyncio.run(app_deploy.cut_preview(row, agent_tree / row["rel_path"]))
    assert (releases.preview_dir(row) / "data" / "app.db").is_file()
    switched = task_store.set_deploy_state(row["id"], requires_approval=True)
    assert _hook("deploy", {"slug": "board"}).json()["status"] == app_deploy.RESULT_PENDING_APPROVAL
    asyncio.run(app_deploy.cut_preview(switched, agent_tree / row["rel_path"]))
    assert not (releases.preview_dir(row) / "data" / "app.db").exists()
    assert seeds == [True, True, False], seeds


def test_a_preview_of_a_tree_a_deploy_would_hold_for_a_person_runs_on_empty_data(agent_tree):
    """The preview runs the working tree's code: a copy whose own app.json
    adds an action nobody approved, or turns the approval switch on, or
    would not deploy at all, gets no copy of the live database."""
    _folder(agent_tree, "board")
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "ok", body
    row = task_store.get_app(body["app_id"])
    data = releases.app_data_dir(row)
    data.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data / "app.db")
    con.execute("CREATE TABLE t (x)")
    con.commit()
    con.close()
    src = agent_tree / row["rel_path"]
    seeded = releases.preview_dir(row) / "data" / "app.db"
    asyncio.run(app_deploy.cut_preview(row, src))
    assert seeded.is_file()
    me = {"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}
    for doc in ({"title": "Board", "actions": [me]}, {"title": "Board", "deploy_requires_approval": True},
                {"title": "Board", "unknown_key": 1}):
        (src / "app.json").write_text(json.dumps(doc))
        asyncio.run(app_deploy.cut_preview(row, src))
        assert not seeded.exists(), doc
    (src / "app.json").write_text(json.dumps({"title": "Board"}))
    asyncio.run(app_deploy.cut_preview(row, src))
    assert seeded.is_file()


def test_the_restore_validates_off_the_loop(agent_tree, monkeypatch):
    """Putting the live manifest back runs the validation (whose step
    check starts a parser) on a worker thread, never the event loop's."""
    import threading
    _folder(agent_tree, "board")
    body = _hook("deploy", {"slug": "board"}).json()
    assert body["status"] == "ok", body
    row = task_store.get_app(body["app_id"])
    task_store.upsert_app(AGENT, "alice", "alice-sub", "board",
                          blocks={"egress": task_store.canonical_actions_json(["api.example.com"])})
    row = task_store.get_app(row["id"])
    assert not task_store.app_actions_approved(row)
    threads: list[bool] = []
    real = app_deploy.validate_app_json

    def recording(*a, **kw):
        threads.append(threading.current_thread() is threading.main_thread())
        return real(*a, **kw)

    monkeypatch.setattr(app_deploy, "validate_app_json", recording)
    asyncio.run(app_deploy._restore_live_manifest(row))
    assert threads == [False]
