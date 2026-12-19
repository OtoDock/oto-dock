"""Pinned apps: pin/unpin/list hooks + cookie-authed serve route +
CRUD/approval/exec endpoints + registry cleanup.

The security-load-bearing assertions live here: the fixed slug-derived save
path (no caller path input), the sandbox CSP on EVERY serve branch, denied ==
missing on serve/CRUD (no oracle), the approval sig lifecycle (stale sig →
409; manifest mutation silently kills approval), the approver-authority rule
(approval delegates a task run to every viewer, so the approver must pass the
``/v1/tasks/{id}/run`` rule when they approve; the approval is the app's and
outlives its approver), fire_task target restrictions (scheduled/trigger
only, same agent, shared → agent-scope), and the verbatim fire (no
page-controlled prompt_override).
"""

from __future__ import annotations

import hashlib
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import config
from app import app
from auth.path_policy import SecurityContext
from auth.providers import UserContext, get_current_user
from core.session import session_state
from services.apps import manifest as _mf
from storage import database as task_store
from tests.conftest import live_session_token

client = TestClient(app)

SID = "sess-app-1"
SID_SHARED = "sess-app-shared"
AGENT = "apps-agent"
# A session token, as the MCP sidecars send: a body past 64 KB with a bearer
# that does not verify is refused before the route runs.
_BEARER = {"Authorization": f"Bearer {live_session_token(SID, AGENT, '')}"}


def _user(sub: str = "alice-sub", role: str = "member",
          agents: tuple[str, ...] = (AGENT,),
          agent_roles: dict[str, str] | None = None) -> UserContext:
    return UserContext(sub=sub, email=f"{sub}@test.com", name=sub, role=role,
                       agents=list(agents),
                       agent_roles=agent_roles or {AGENT: "manager"})


@pytest.fixture(autouse=True)
def authed():
    app.dependency_overrides[get_current_user] = _user
    yield
    app.dependency_overrides.pop(get_current_user, None)


def _as(user: UserContext | None) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


@pytest.fixture(autouse=True)
def _reset_fire_rate():
    from api.apps import apps as apps_api
    apps_api._fire_rate.clear()
    yield
    apps_api._fire_rate.clear()


@pytest.fixture
def agent_tree(tmp_path, monkeypatch):
    """Temp agents tree with alice (personal scope, SID) and an agent-scope
    session (SID_SHARED) registered, plus the matching users rows the
    owner_sub FK and the authority reconstruction need."""
    agents_root = tmp_path / "agents"
    (agents_root / AGENT / "users" / "alice" / "workspace").mkdir(parents=True)
    (agents_root / AGENT / "workspace").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents_root)
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", agents_root.resolve())
    task_store.upsert_user("alice-sub", "alice@test.com", "Alice", "member")
    # upsert_user derives its own username slug; the session ctx says
    # "alice", so align the row (ownership resolves via
    # get_user_sub_by_username).
    _set_username("alice-sub", "alice")
    task_store.add_user_agent("alice-sub", AGENT, "manager", "test")
    session_state.set_session_security(SID, SecurityContext(
        role="manager", username="alice", agent=AGENT, is_admin_agent=False))
    session_state.set_session_security(SID_SHARED, SecurityContext(
        role="manager", username="", agent=AGENT, is_admin_agent=False))
    yield agents_root / AGENT
    for sid in (SID, SID_SHARED):
        session_state._session_security.pop(sid, None)


def _set_username(sub: str, username: str) -> None:
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", (username, sub))
        conn.commit()


def _pin(payload: dict, sid: str = SID) -> object:
    payload.setdefault("session_id", sid)
    with patch("api.hooks.pins.verify_session_match_async"):
        return client.post("/v1/hooks/apps/pin", json=payload,
                           headers=_BEARER)


def _hook(op: str, payload: dict, sid: str = SID) -> object:
    payload.setdefault("session_id", sid)
    with patch("api.hooks.pins.verify_session_match_async"):
        return client.post(f"/v1/hooks/apps/{op}", json=payload,
                           headers=_BEARER)


def _mk_task(task_type: str = "trigger", scope: str = "agent",
             created_by: str = "alice-sub", agent: str = AGENT) -> str:
    task_id = str(uuid.uuid4())
    task_store.create_dynamic_task(
        task_id, agent, f"task-{task_type}", "do the thing", "auto",
        task_type, "0 9 * * *" if task_type == "scheduled" else None,
        None, None, 300, created_by, scope=scope, notification_mode="none",
    )
    return task_id


# ───────────────────────── POST /v1/hooks/apps/pin ──────────────────────────


def test_pin_validation(agent_tree):
    assert _pin({"slug": "Bad Slug", "html": "<p>x</p>"}).status_code == 400
    assert _pin({"slug": "-bad", "html": "<p>x</p>"}).status_code == 400
    assert _pin({"slug": "a" * 41, "html": "<p>x</p>"}).status_code == 400
    assert _pin({"slug": "ok", "html": "x" * (2 * 1024 * 1024 + 1)}).status_code == 400
    assert _pin({"slug": "ok", "html": "<p>x</p>", "title": "t" * 201}).status_code == 400
    # First pin requires html.
    r = _pin({"slug": "no-html"})
    assert r.status_code == 400 and "html is required" in r.json()["detail"]
    r = _pin({"slug": "ok", "html": "<p>x</p>", "session_id": "nope"})
    assert r.status_code == 400 and "unknown session" in r.json()["detail"]


def test_pin_personal_writes_fixed_path_and_registers(agent_tree):
    r = _pin({"slug": "brief", "title": "Morning brief", "html": "<p>hi</p>"})
    assert r.status_code == 200
    body = r.json()
    # Fixed slug-derived location in the CALLER's scope — never caller input.
    assert body["path"] == "/users/alice/workspace/apps/brief.html"
    assert body["scope"] == "personal"
    assert body["approval"] == "none"
    saved = agent_tree / "users/alice/workspace/apps/brief.html"
    assert saved.read_text() == "<p>hi</p>"  # raw content, wrapped at serve time

    row = task_store.get_app(body["app_id"])
    assert row["agent"] == AGENT and row["slug"] == "brief"
    assert row["username"] == "alice" and row["owner_sub"] == "alice-sub"
    assert row["rel_path"] == "users/alice/workspace/apps/brief.html"


def test_pin_agent_scope_session_is_shared(agent_tree):
    r = _pin({"slug": "board", "html": "<p>x</p>"}, sid=SID_SHARED)
    assert r.status_code == 200
    assert r.json()["scope"] == "shared"
    row = task_store.get_app(r.json()["app_id"])
    assert row["username"] == "" and row["owner_sub"] is None
    assert row["rel_path"] == "workspace/apps/board.html"


def test_pin_shared_viewer_human_rejected(agent_tree):
    """H3 (2026-08-11): a VIEWER's chat on a shared-only agent (agent-scope
    mount, human present) must not create, replace, or hard-delete the TEAM
    dashboard — the proxy writes the file itself, so the viewer's read-only
    workspace mount doesn't guard this path. Service sessions (no human)
    keep full authority: scheduled refresh tasks ARE the update path."""
    sid_viewer = "sid-viewer-shared"
    session_state.set_session_security(sid_viewer, SecurityContext(
        role="viewer", username="alice", agent=AGENT, is_admin_agent=False,
        session_scope="agent"))
    try:
        r = _pin({"slug": "team", "html": "<p>t</p>"}, sid=sid_viewer)
        assert r.status_code == 403
        assert "editor or manager" in r.json()["detail"]
        # An editor+ human on the same shared mount still pins…
        assert _pin({"slug": "team", "html": "<p>t</p>"},
                    sid=SID_SHARED).status_code == 200
        # …and the viewer cannot hard-delete the team dashboard either.
        assert _hook("unpin", {"slug": "team"},
                     sid=sid_viewer).status_code == 403
    finally:
        session_state._session_security.pop(sid_viewer, None)


def test_pin_upsert_and_metadata_only_update(agent_tree):
    first = _pin({"slug": "brief", "html": "<p>v1</p>", "title": "V1"}).json()
    again = _pin({"slug": "brief", "html": "<p>v2</p>"}).json()
    assert again["app_id"] == first["app_id"]
    saved = agent_tree / "users/alice/workspace/apps/brief.html"
    assert saved.read_text() == "<p>v2</p>"
    # Metadata-only update (no html) keeps the file.
    meta = _pin({"slug": "brief", "title": "V2"})
    assert meta.status_code == 200
    assert saved.read_text() == "<p>v2</p>"
    row = task_store.get_app(first["app_id"])
    assert row["title"] == "V2"


def test_pin_broadcasts_file_updated_on_html_write(agent_tree, monkeypatch):
    calls = []

    async def fake_broadcast(agent_slug, rel_path, **kw):
        calls.append((agent_slug, rel_path))

    monkeypatch.setattr(
        "services.notifications.notification_manager.broadcast_file_updated",
        fake_broadcast,
    )
    _pin({"slug": "brief", "html": "<p>x</p>"})
    assert calls == [(AGENT, "users/alice/workspace/apps/brief.html")]
    calls.clear()
    # Metadata-only updates don't rewrite the file but STILL broadcast — the
    # overlay refreshes its registry view on any apps/*.html file_updated
    # (that is how a revived soft-unpinned row reappears in open tabs).
    _pin({"slug": "brief", "title": "rename only"})
    assert calls == [(AGENT, "users/alice/workspace/apps/brief.html")]


def test_pin_actions_validation_matrix(agent_tree):
    trig = _mk_task("trigger", scope="agent")
    one_time = _mk_task("one_time", scope="agent")
    foreign = _mk_task("trigger", agent="other-agent")

    def pin_with(actions, sid=SID):
        return _pin({"slug": "b", "html": "<p>x</p>", "actions": actions}, sid=sid)

    ok = pin_with([{"id": "go", "label": "Go", "type": "fire_task", "task_id": trig}])
    assert ok.status_code == 200 and ok.json()["approval"] == "pending user approval"

    r = pin_with([{"id": "go", "label": "Go", "type": "fire_task", "task_id": one_time}])
    assert r.status_code == 400 and "scheduled or trigger" in r.json()["detail"]
    r = pin_with([{"id": "go", "label": "Go", "type": "fire_task", "task_id": foreign}])
    assert r.status_code == 400 and "another agent" in r.json()["detail"]
    r = pin_with([{"id": "go", "label": "Go", "type": "fire_task", "task_id": "nope"}])
    assert r.status_code == 400 and "not found" in r.json()["detail"]

    # A SHARED app cannot fire a user-scoped task.
    user_task = _mk_task("trigger", scope="user")
    r = pin_with(
        [{"id": "go", "label": "Go", "type": "fire_task", "task_id": user_task}],
        sid=SID_SHARED,
    )
    assert r.status_code == 400 and "agent-scoped" in r.json()["detail"]

    r = pin_with([{"id": "p", "label": "P", "type": "send_prompt", "prompt": ""}])
    assert r.status_code == 400
    r = pin_with([{"id": "p", "label": "P", "type": "nope"}])
    assert r.status_code == 400
    r = pin_with([{"id": "dup", "label": "A", "type": "send_prompt", "prompt": "x"},
                  {"id": "dup", "label": "B", "type": "send_prompt", "prompt": "y"}])
    assert r.status_code == 400 and "duplicate" in r.json()["detail"]


def test_pin_cap_per_scope(agent_tree, monkeypatch):
    monkeypatch.setattr(task_store, "MAX_APPS_PER_SCOPE", 2)
    monkeypatch.setattr("storage.apps.db_apps.MAX_APPS_PER_SCOPE", 2)
    assert _pin({"slug": "a1", "html": "<p>1</p>"}).status_code == 200
    assert _pin({"slug": "a2", "html": "<p>2</p>"}).status_code == 200
    r = _pin({"slug": "a3", "html": "<p>3</p>"})
    assert r.status_code == 400 and "limit" in r.json()["detail"]
    # Updates still allowed at the cap; other scopes unaffected.
    assert _pin({"slug": "a1", "html": "<p>1b</p>"}).status_code == 200
    assert _pin({"slug": "s1", "html": "<p>s</p>"}, sid=SID_SHARED).status_code == 200


def test_a_single_file_pin_never_lands_on_a_folder_app(agent_tree):
    # A folder app's row serves a release tree: an html pin on its slug
    # would cut a single-file release into that tree and break the app.
    row = task_store.upsert_app(AGENT, "alice", "alice-sub", "board", title="Board",
                                rel_path="users/alice/workspace/apps/board", kind="folder")
    r = _pin({"slug": "board", "html": "<p>over</p>"})
    assert r.status_code == 400 and "folder app" in r.json()["detail"], r.text
    after = task_store.get_app(row["id"])
    assert after["kind"] == "folder" and after["rel_path"] == "users/alice/workspace/apps/board"
    assert not (agent_tree / "users/alice/workspace/apps/board.html").exists()


def test_a_session_reaches_the_apps_of_its_own_agent_only(agent_tree):
    # A session's bearer resolves to its user, who may belong to other
    # agents: the app routes still answer it for its own agent alone, as
    # the app API does (a prompt must not press another agent's buttons).
    shared = _pin({"slug": "team", "html": "<p>t</p>"}, sid=SID_SHARED).json()["app_id"]
    mine = _pin({"slug": "mine", "html": "<p>m</p>", "visibility": "user"}).json()["app_id"]

    def session(agent: str, role: str = "member") -> UserContext:
        return UserContext(sub="alice-sub", email="alice@test.com", name="alice", role=role,
                           agents=[AGENT, "other-agent"],
                           agent_roles={AGENT: "manager", "other-agent": "manager"},
                           is_api_key=True, session_id="s-x", agent=agent)

    for app_id in (shared, mine):
        _as(session("other-agent"))
        assert client.get(f"/v1/apps/{app_id}").status_code == 404
        assert client.get(f"/v1/apps/{app_id}/state").status_code == 404
        _as(session("other-agent", role="admin"))
        assert client.get(f"/v1/apps/{app_id}").status_code == 404
        _as(session(AGENT))
        assert client.get(f"/v1/apps/{app_id}").status_code == 200
    # The person at the keyboard still reaches both.
    _as(_user())
    assert client.get(f"/v1/apps/{shared}").status_code == 200


def test_make_default_renumbers_within_scope_only(agent_tree):
    a = _pin({"slug": "a", "html": "<p>a</p>"}).json()["app_id"]
    b = _pin({"slug": "b", "html": "<p>b</p>"}).json()["app_id"]
    s = _pin({"slug": "s", "html": "<p>s</p>"}, sid=SID_SHARED).json()["app_id"]
    _pin({"slug": "b", "make_default": True})
    rows = {r["id"]: r for r in task_store.list_apps(AGENT, "alice")}
    assert rows[b]["position"] == 0 and rows[a]["position"] == 1
    assert rows[s]["position"] == 0  # the shared list was never touched


def test_unpin_keeps_file(agent_tree):
    body = _pin({"slug": "brief", "html": "<p>x</p>"}).json()
    r = _hook("unpin", {"slug": "brief"})
    assert r.status_code == 200
    assert task_store.get_app(body["app_id"]) is None
    assert (agent_tree / "users/alice/workspace/apps/brief.html").exists()
    assert _hook("unpin", {"slug": "brief"}).status_code == 404


def test_list_hook_shows_merged_scope(agent_tree):
    _pin({"slug": "shared-app", "html": "<p>s</p>"}, sid=SID_SHARED)
    _pin({"slug": "mine", "html": "<p>m</p>"})
    r = _hook("list", {})
    slugs = [a["slug"] for a in r.json()["apps"]]
    assert slugs == ["shared-app", "mine"]  # shared group first
    r = _hook("list", {}, sid=SID_SHARED)
    assert [a["slug"] for a in r.json()["apps"]] == ["shared-app"]


def test_list_hook_shows_placed_apps_apart_with_role_and_methods(agent_tree):
    """An app a share placed in this agent rides a separate ``placed`` key
    (never the pinned order of ``apps``): the home pair with its id, the
    placement, the role this session acts at and the exported methods; a
    person's own placement shows to their user-scope session alone."""
    from core.session import visibility
    from storage.agents import agent_store
    from storage.sharing import share_store
    source = "apps-source"
    agent_store.create_agent(source, "Source Desk", created_by="alice-sub")
    exports = {"methods": {"status": {"description": "the status"},
                           "update-project": {"description": "write one", "min_role": "editor"}}}
    src = task_store.upsert_app(source, "", None, "register", title="Register",
                                rel_path="workspace/apps/register", kind="folder", actions_json="[]",
                                blocks={"exports": task_store.canonical_actions_json(exports)})
    task_store.approve_app_actions(src["id"], task_store.manifest_sig(src), "alice-sub")
    _pin({"slug": "mine", "html": "<p>m</p>"})
    assert "placed" in _hook("list", {}).json() and _hook("list", {}).json()["placed"] == []
    team = share_store.create_internal_share(
        target_kind="app", target_id=src["id"], created_by="alice-sub",
        grantee_kind=share_store.AGENT, grantee_agent=AGENT, role_cap="editor",
        decision=share_store.ACCEPTED, decided_by="alice-sub")
    body = _hook("list", {}).json()
    assert [a["slug"] for a in body["apps"]] == ["mine"]
    assert [(p["id"], p["agent"], p["slug"], p["title"], p["from_agent_name"], p["kind"], p["role"],
             p["placement"], p["actions_approved"], p["hidden_for_me"]) for p in body["placed"]] == [
        (src["id"], source, "register", "Register", "Source Desk", "folder", "editor",
         {"kind": "agent", "share_id": team["id"], "role_cap": "editor"}, True, False)]
    assert body["placed"][0]["exports"] == {"methods": exports["methods"]}
    # alice manages this agent: capped at editor; a session with no person
    # acts at the no-user word, which ranks below every floor.
    assert _hook("list", {}, sid=SID_SHARED).json()["placed"][0]["role"] == "agent"
    # carol, a viewer here, holds her own share at manager: her user-scope
    # session sees the merged row at manager (her own cap uncapped); her
    # Shared-only chat (the agent scope) sees the agent share at her row.
    task_store.upsert_user("carol-sub", "carol@test.com", "Carol", "member")
    _set_username("carol-sub", "carol")
    task_store.add_user_agent("carol-sub", AGENT, "viewer", "test")
    mine = share_store.create_internal_share(target_kind="app", target_id=src["id"],
                                             created_by="alice-sub", grantee_sub="carol-sub",
                                             role_cap="manager")
    share_store.set_decision(mine["id"], share_store.ACCEPTED, "carol-sub", placed_agent=AGENT)
    session_state.set_session_security("sess-carol", SecurityContext(
        role="viewer", username="carol", agent=AGENT, is_admin_agent=False,
        session_scope=visibility.SCOPE_USER))
    session_state.set_session_security("sess-carol-shared", SecurityContext(
        role="viewer", username="carol", agent=AGENT, is_admin_agent=False,
        session_scope=visibility.SCOPE_AGENT))
    try:
        placed = _hook("list", {}, sid="sess-carol").json()["placed"]
        assert [(p["placement"]["kind"], p["placement"]["role_cap"], p["role"]) for p in placed] == [
            ("agent", "manager", "manager")]
        placed = _hook("list", {}, sid="sess-carol-shared").json()["placed"]
        assert [(p["placement"]["kind"], p["placement"]["role_cap"], p["role"]) for p in placed] == [
            ("agent", "editor", "viewer")]
        share_store.set_placement_hidden(src["id"], AGENT, "carol-sub", True)
        assert _hook("list", {}, sid="sess-carol-shared").json()["placed"][0]["hidden_for_me"] is True
    finally:
        session_state._session_security.pop("sess-carol", None)
        session_state._session_security.pop("sess-carol-shared", None)
    assert [p["role"] for p in _hook("list", {}).json()["placed"]] == ["editor"]


# ───────────────────────── GET /v1/apps/{id}/html ───────────────────────────


def _csp_ok(resp) -> None:
    csp = resp.headers["content-security-policy"]
    assert "sandbox allow-scripts" in csp
    assert "script-src http://testserver 'unsafe-inline'" in csp
    assert resp.headers["x-frame-options"] == "SAMEORIGIN"


def test_serve_app_wraps_with_app_runtime(agent_tree):
    app_id = _pin({"slug": "brief", "html": "<p>hi</p>"}).json()["app_id"]
    r = client.get(f"/v1/apps/{app_id}/html")
    assert r.status_code == 200
    _csp_ok(r)
    assert "<p>hi</p>" in r.text
    assert "otodock-tokens.css" in r.text
    assert "window.otodock = { send:" in r.text          # base runtime
    assert "window.otodock.action = function" in r.text  # app extension


def test_serve_app_full_document_gets_runtime_injected(agent_tree):
    # Full-document apps keep their own markup but the byte-static
    # runtime (incl. the APP action extension) lands before </body> — a
    # full-document app otherwise silently loses actions, feeds and links.
    doc = "<!doctype html><html><body>raw</body></html>"
    app_id = _pin({"slug": "raw", "html": doc}).json()["app_id"]
    r = client.get(f"/v1/apps/{app_id}/html")
    assert r.status_code == 200
    assert "raw" in r.text
    assert "window.otodock = { send:" in r.text          # base runtime
    assert "window.otodock.action = function" in r.text  # app extension
    assert "otodock-tokens.css" not in r.text            # still opts out of kit
    assert r.text.index("window.otodock") < r.text.index("</body>")
    _csp_ok(r)


def test_serve_app_auth_and_404_parity(agent_tree):
    app_id = _pin({"slug": "brief", "html": "<p>x</p>"}).json()["app_id"]
    _as(None)
    r = client.get(f"/v1/apps/{app_id}/html")
    assert r.status_code == 401
    _csp_ok(r)  # the sandbox headers hold on EVERY branch

    # A different user cannot serve alice's personal app — and the body is
    # byte-identical to a missing id (no liveness oracle).
    _as(_user(sub="bob-sub", agent_roles={AGENT: "viewer"}))
    denied = client.get(f"/v1/apps/{app_id}/html")
    missing = client.get(f"/v1/apps/{uuid.uuid4()}/html")
    assert denied.status_code == missing.status_code == 404
    assert denied.text == missing.text
    _csp_ok(denied)


def test_serve_shared_app_any_agent_user(agent_tree):
    app_id = _pin({"slug": "board", "html": "<p>b</p>"}, sid=SID_SHARED).json()["app_id"]
    _as(_user(sub="bob-sub", agent_roles={AGENT: "viewer"}))
    assert client.get(f"/v1/apps/{app_id}/html").status_code == 200
    # No agent access → the same 404.
    _as(_user(sub="eve-sub", agents=(), agent_roles={}))
    assert client.get(f"/v1/apps/{app_id}/html").status_code == 404


def test_serve_app_missing_file(agent_tree):
    app_id = _pin({"slug": "brief", "html": "<p>x</p>"}).json()["app_id"]
    (agent_tree / "users/alice/workspace/apps/brief.html").unlink()
    # The release copy made at pin time keeps serving without the working
    # file...
    r = client.get(f"/v1/apps/{app_id}/html")
    assert r.status_code == 200 and "<p>x</p>" in r.text
    # ...and only with that gone too is the app really missing.
    (agent_tree / task_store.get_app(app_id)["release_path"]).unlink()
    r = client.get(f"/v1/apps/{app_id}/html")
    assert r.status_code == 404 and "deleted from the workspace" in r.text
    _csp_ok(r)


def test_a_file_apps_working_file_is_never_read_through_a_link(agent_tree, tmp_path):
    """D2-N1: a single-file app's working copy (the owner's preview, a row
    with no release) and its release cut are only ever read from a regular
    file inside the agent's tree; a link there serves the placeholder and a
    pin without html refuses to cut it."""
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET-CONTENT")
    app_id = _pin({"slug": "brief", "html": "<p>x</p>"}).json()["app_id"]
    working = agent_tree / "users/alice/workspace/apps/brief.html"
    working.unlink()
    working.symlink_to(secret)
    r = client.get(f"/v1/apps/{app_id}/html", params={"preview": 1})
    assert r.status_code == 404 and "SECRET-CONTENT" not in r.text, r.text
    assert "not a regular file" in r.text
    _csp_ok(r)
    task_store.clear_app_release(app_id)
    r = client.get(f"/v1/apps/{app_id}/html")
    assert r.status_code == 404 and "SECRET-CONTENT" not in r.text
    r = _pin({"slug": "brief", "html": ""})
    assert r.status_code == 400 and "SECRET-CONTENT" not in r.text, r.text


def test_an_oversize_working_file_is_named_by_its_size(agent_tree):
    """A single-file app grown past the 8 MB a release and the working-copy
    serve take: the re-pin and the owner's preview frame say so."""
    app_id = _pin({"slug": "brief", "html": "<p>x</p>"}).json()["app_id"]
    working = agent_tree / "users/alice/workspace/apps/brief.html"
    working.write_bytes(b"<p>" + b"x" * (9 * 1024 * 1024) + b"</p>")
    r = _pin({"slug": "brief", "html": ""})
    assert r.status_code == 400 and "brief.html is larger than 8 MB" in r.json()["detail"], r.text
    r = client.get(f"/v1/apps/{app_id}/html", params={"preview": 1})
    assert r.status_code == 404 and "is larger than 8 MB" in r.text, r.text
    assert "not a regular file" not in r.text
    _csp_ok(r)


# ───────────────────────── CRUD: list / approve / exec ──────────────────────


def test_list_api_scoping_and_order(agent_tree):
    _pin({"slug": "shared-app", "html": "<p>s</p>"}, sid=SID_SHARED)
    _pin({"slug": "mine", "html": "<p>m</p>"})
    # Another user's personal app must not leak into alice's list.
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    _set_username("bob-sub", "bob")
    task_store.upsert_app(AGENT, "bob", "bob-sub", "bobs",
                          title="B", rel_path="users/bob/workspace/apps/bobs.html")
    r = client.get(f"/v1/apps?agent={AGENT}")
    apps = r.json()["apps"]
    assert [(a["slug"], a["scope"]) for a in apps] == [
        ("shared-app", "shared"), ("mine", "personal"),
    ]
    assert all(a["can_manage"] for a in apps)  # alice is manager + owner


def test_approve_sig_lifecycle(agent_tree):
    trig = _mk_task("trigger", scope="agent", created_by="alice-sub")
    body = _pin({"slug": "b", "html": "<p>x</p>", "actions": [
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": trig},
    ]}).json()
    app_id = body["app_id"]
    listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]
    assert listed["actions_approved"] is False and listed["can_approve"] is True
    sig = listed["actions_sig"]

    # Stale sig (manifest mutated after the card rendered) → 409.
    r = client.post(f"/v1/apps/{app_id}/approve", json={"sig": "0" * 64})
    assert r.status_code == 409

    assert client.post(f"/v1/apps/{app_id}/approve", json={"sig": sig}).status_code == 200
    listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]
    assert listed["actions_approved"] is True

    # Re-pinning a CHANGED manifest silently breaks the approval.
    _pin({"slug": "b", "actions": [
        {"id": "go", "label": "Go now", "type": "fire_task", "task_id": trig},
    ]})
    listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]
    assert listed["actions_approved"] is False


def test_an_approval_records_the_role_it_was_given_with_and_never_lowers_it(agent_tree):
    """The approve route records the person's role on the agent as the store
    reads it; an approval of the same signature by a lower role keeps the
    recorded approver and role, a new signature records its own, and the
    void clears it."""
    app_id = _pin({"slug": "r", "html": "<p>x</p>", "actions": [
        {"id": "ask", "label": "Ask", "type": "send_prompt", "prompt": "hi"}]},
        sid=SID_SHARED).json()["app_id"]
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    task_store.add_user_agent("bob-sub", AGENT, "editor", "test")

    def recorded() -> tuple[str, str]:
        row = task_store.get_app(app_id)
        return row["approved_by"], row["approved_role"]

    _approve(app_id)
    assert recorded() == ("alice-sub", "manager")
    _as(_user(sub="bob-sub", agent_roles={AGENT: "editor"}))
    _approve(app_id)
    assert recorded() == ("alice-sub", "manager")
    task_store.upsert_app(AGENT, "", None, "r", actions_json=task_store.canonical_actions_json(
        [{"id": "ask", "label": "Ask now", "type": "send_prompt", "prompt": "hi"}]))
    _approve(app_id)
    assert recorded() == ("bob-sub", "editor")
    task_store.clear_app_approval(app_id)
    assert recorded() == ("", "")


def test_the_role_column_arrives_empty_on_approved_rows_and_a_second_start_changes_nothing(agent_tree):
    """An install from before the role was recorded: every approved row gets
    an empty role, which grants no script anything, whoever approved it;
    the next start changes no row."""
    from auth import roles
    from storage.apps.schema import migrate_apps
    from storage.pg import get_conn
    app_id = _pin({"slug": "old", "html": "<p>x</p>", "actions": [
        {"id": "ask", "label": "Ask", "type": "send_prompt", "prompt": "hi"}]},
        sid=SID_SHARED).json()["app_id"]
    _approve(app_id)
    # One transaction, rolled back: the table keeps its shape for the
    # statements other connections hold prepared.
    with get_conn() as conn:
        conn.execute("ALTER TABLE pinned_apps DROP COLUMN approved_role")
        migrate_apps(conn)
        first = [dict(r) for r in conn.execute(
            "SELECT id, approved_by, approved_role FROM pinned_apps WHERE actions_approved_sig <> ''")]
        migrate_apps(conn)
        second = [dict(r) for r in conn.execute(
            "SELECT id, approved_by, approved_role FROM pinned_apps WHERE actions_approved_sig <> ''")]
        conn.rollback()
    assert any(r["id"] == app_id and r["approved_by"] == "alice-sub" for r in first)
    assert all(not roles.can_manage(r["approved_role"]) for r in first)
    assert second == first


def test_at_the_update_a_dock_app_whose_approver_holds_no_right_on_it_asks_for_approval_once(agent_tree):
    """A database as 2.0 holds it: a Dock app approved by a person who
    holds no right on it (a viewer of a team row's agent, a person who is
    not a personal row's owner, a person who is gone) is unapproved at the
    first start; one approved by an admin, its own owner or an editor of
    its agent stays approved, as does a standing team app whose approver
    was demoted; a second start, after the editor too was demoted, changes
    nothing."""
    from storage.apps.schema import migrate_apps
    from storage.pg import get_conn
    for sub, name, role in (("bob-sub", "bob", "member"), ("carol-sub", "carol", "member"),
                            ("dan-sub", "dan", "admin")):
        task_store.upsert_user(sub, f"{name}@test.com", name, role)
        _set_username(sub, name)
    task_store.add_user_agent("bob-sub", AGENT, "editor", "test")
    task_store.add_user_agent("carol-sub", AGENT, "viewer", "test")
    rows = {  # id: (owner, approver, chat, project, approved after the update)
        "dock-viewer": (None, "carol-sub", "c-1", None, False),
        "dock-gone": (None, "gone-sub", None, "p-1", False),
        "dock-not-owner": ("alice-sub", "bob-sub", "c-2", None, False),
        "dock-admin": (None, "dan-sub", "c-3", None, True),
        "dock-own": ("alice-sub", "alice-sub", "c-4", None, True),
        "dock-editor": (None, "bob-sub", "c-5", None, True),
        "standing-demoted": (None, "carol-sub", None, None, True),
    }

    def approved(conn) -> dict[str, bool]:
        return {r["id"]: bool(r["actions_approved_sig"]) for r in conn.execute(
            "SELECT id, actions_approved_sig FROM pinned_apps WHERE id = ANY(%s)", (list(rows),))}

    # One transaction, rolled back: the table keeps its shape for the
    # statements other connections hold prepared.
    with get_conn() as conn:
        conn.execute("ALTER TABLE pinned_apps DROP COLUMN approved_role")
        for app_id, (owner, approver, chat, project, _kept) in rows.items():
            conn.execute(
                "INSERT INTO pinned_apps (id, agent, owner_sub, username, slug, rel_path, actions_approved_sig, "
                "approved_by, actions_approved_at, scope_chat_id, scope_project_id, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'sig', %s, 'then', %s, %s, 'then', 'then')",
                (app_id, AGENT, owner, "alice" if owner else "", app_id, f"apps/{app_id}.html", approver,
                 chat, project))
        migrate_apps(conn)
        first = approved(conn)
        gone = [dict(r) for r in conn.execute(
            "SELECT approved_by, actions_approved_at FROM pinned_apps WHERE actions_approved_sig = '' "
            "AND id = ANY(%s)", (list(rows),))]
        conn.execute("UPDATE user_agents SET agent_role='viewer' WHERE sub='bob-sub' AND agent=%s", (AGENT,))
        migrate_apps(conn)
        second = approved(conn)
        conn.rollback()
    assert first == {app_id: row[4] for app_id, row in rows.items()}
    assert gone == [{"approved_by": "", "actions_approved_at": ""}] * 3
    assert second == first


def test_approve_requires_task_run_authority(agent_tree):
    # bob (editor) approving an app whose fire_task targets an agent-scope
    # task ALICE created → editor-not-creator fails the run rule → 403.
    trig = _mk_task("trigger", scope="agent", created_by="alice-sub")
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    _set_username("bob-sub", "bob")
    task_store.add_user_agent("bob-sub", AGENT, "editor", "test")
    app_id = _pin({"slug": "b", "html": "<p>x</p>", "actions": [
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": trig},
    ]}, sid=SID_SHARED).json()["app_id"]

    _as(_user(sub="bob-sub", agent_roles={AGENT: "editor"}))
    listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]
    assert listed["can_approve"] is False
    r = client.post(f"/v1/apps/{app_id}/approve", json={"sig": listed["actions_sig"]})
    assert r.status_code == 403 and "run authority" in r.json()["detail"]

    # A viewer lacks even the app surface.
    _as(_user(sub="bob-sub", agent_roles={AGENT: "viewer"}))
    r = client.post(f"/v1/apps/{app_id}/approve", json={"sig": listed["actions_sig"]})
    assert r.status_code == 403


def test_approve_is_human_only(agent_tree):
    """The session JWT every sandbox holds resolves to its owner's real
    role, so on the role alone an editor-owned agent session could pin a
    manifest and approve it itself. Every bearer principal gets 403 — the
    owner's own session token, a no-user agent session, the master key —
    and the approval stays unset until the human cookie approves."""
    trig = _mk_task("trigger", scope="agent", created_by="alice-sub")
    app_id = _pin({"slug": "b", "html": "<p>x</p>", "actions": [
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": trig},
    ]}, sid=SID_SHARED).json()["app_id"]
    sig = client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]["actions_sig"]

    bearers = [
        # alice's own session token: same sub, same manager role, bearer.
        UserContext(sub="alice-sub", email="alice@test.com", name="alice",
                    role="member", agents=[AGENT], agent_roles={AGENT: "manager"},
                    is_api_key=True, session_id=SID_SHARED, agent=AGENT),
        UserContext(sub=f"session:{SID_SHARED}", email="session@internal",
                    name="Session Token", role="agent", is_api_key=True,
                    session_id=SID_SHARED, agent=AGENT),
        UserContext(sub="api-key", email="api@internal", name="API Key",
                    role="admin", is_api_key=True),
    ]
    for principal in bearers:
        _as(principal)
        r = client.post(f"/v1/apps/{app_id}/approve", json={"sig": sig})
        assert r.status_code == 403, principal.sub
        assert not task_store.app_actions_approved(task_store.get_app(app_id))

    _as(_user())
    assert client.post(f"/v1/apps/{app_id}/approve", json={"sig": sig}).status_code == 200
    assert task_store.app_actions_approved(task_store.get_app(app_id))


def _approve(app_id: str) -> None:
    listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"]
    row = next(a for a in listed if a["id"] == app_id)
    assert client.post(f"/v1/apps/{app_id}/approve",
                       json={"sig": row["actions_sig"]}).status_code == 200


def test_fire_task_exec_verbatim_and_rate_limit(agent_tree, monkeypatch):
    trig = _mk_task("trigger", scope="agent", created_by="alice-sub")
    app_id = _pin({"slug": "b", "html": "<p>x</p>", "actions": [
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": trig},
        {"id": "ask", "label": "Ask", "type": "send_prompt", "prompt": "hi"},
    ]}, sid=SID_SHARED).json()["app_id"]

    fired = []

    async def fake_trigger(task_def, trigger_type="manual", trigger_source=None,
                           prompt_override=None, trigger_payload=None):
        fired.append((task_def.id, trigger_type, trigger_source,
                      prompt_override, trigger_payload))
        return "run-1"

    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", fake_trigger)

    # Unapproved → 409, nothing fires.
    r = client.post(f"/v1/apps/{app_id}/actions/go")
    assert r.status_code == 409 and fired == []

    _approve(app_id)
    r = client.post(f"/v1/apps/{app_id}/actions/go")
    assert r.status_code == 200 and r.json()["run_id"] == "run-1"
    # VERBATIM: no page-controlled prompt_override / payload, ever.
    assert fired == [(trig, "app_action", "b:go", None, None)]

    # Immediate second click → 429 (min-interval).
    assert client.post(f"/v1/apps/{app_id}/actions/go").status_code == 429

    # send_prompt actions never execute over REST.
    r = client.post(f"/v1/apps/{app_id}/actions/ask")
    assert r.status_code == 400 and "chat" in r.json()["detail"]
    assert client.post(f"/v1/apps/{app_id}/actions/nope").status_code == 404


def test_a_press_that_makes_a_chat_is_asked_first_and_takes_no_rate_slot(agent_tree, monkeypatch):
    """The host asks before it makes a chat for a prompt button: the press's
    own gate answers, so a refused press leaves no chat behind, and the ask
    takes nothing of the window the door that delivers takes. The asks have a
    window of their own, with the same numbers."""
    from core import drain
    from ws import artifact_interactions as ai
    app_id = _pin({"slug": "r", "html": "<p>x</p>", "actions": [
        {"id": "ask", "label": "Ask", "type": "send_prompt", "prompt": "hi {{n}}", "new_chat": True},
    ]}, sid=SID_SHARED).json()["app_id"]
    route = f"/v1/apps/{app_id}/actions/ask/route"

    def ask(path=route, **body):
        ai._rate.pop(("route:alice-sub", f"app:{app_id}"), None)
        return client.post(path, **body).json()
    assert ask(json={"args": {"n": 1}}) == {"ok": False, "reason": "actions not approved"}
    _approve(app_id)
    assert ask(json={"args": {"n": 1}}) == {"ok": True, "where": "new"}
    assert ask(f"/v1/apps/{app_id}/actions/nope/route") == {"ok": False, "reason": "unknown action"}
    monkeypatch.setattr(drain, "holding", lambda: True)
    assert ask() == {"ok": False, "reason": "updating"}
    monkeypatch.setattr(drain, "holding", lambda: False)
    from core import work_gate
    from storage.files import disk_floor
    monkeypatch.setattr(disk_floor, "full", lambda now=None: True)
    assert ask() == {"ok": False, "reason": work_gate.DISK_FULL}
    monkeypatch.setattr(disk_floor, "full", lambda now=None: False)
    assert ask()["ok"] is True
    assert client.post(route).json() == {"ok": False, "reason": "rate limited"}, "an ask a second later"
    assert ai.check_app_press("c-1", "alice-sub", app_id), "the asks took no slot of the window"
    assert client.post("/v1/apps/no-such-app/actions/ask/route").status_code == 404


def test_a_team_apps_buttons_outlive_their_approver(agent_tree, fake_mcps, monkeypatch):
    """An approval is the app's: a team app's task and tool buttons work for
    the presser after the editor who approved them is demoted, removed from
    the agent and (hosted) has no seat, and the list never flags it. Who may
    press is still the button's floor, judged on the presser; a task gone
    since the approval refuses the press and stales the approval."""
    from storage.pg import get_conn
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    _set_username("bob-sub", "bob")
    task_store.add_user_agent("bob-sub", AGENT, "editor", "test")
    trig = _mk_task("trigger", scope="agent", created_by="bob-sub")
    app_id = _pin({"slug": "c", "html": "<p>x</p>", "actions": [
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": trig},
        _mcp_action(),
        _mcp_action(id="floored", min_role="editor"),
    ]}, sid=SID_SHARED).json()["app_id"]
    _as(_user(sub="bob-sub", agent_roles={AGENT: "editor"}))
    _approve(app_id)
    assert task_store.get_app(app_id)["approved_by"] == "bob-sub"

    fired: list = []
    ran: list = []

    async def fire(task_def, **kw):
        fired.append(task_def.id)
        return "run-1"

    async def tool(row, action, merged, reach=None, payer=None, follow=False, presser=""):
        ran.append(action["id"])
        return {"status": "done", "result": "out"}

    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", fire)
    monkeypatch.setattr("services.apps.headless_exec.execute_app_tool", tool)

    def works() -> None:
        from api.apps import apps as apps_api
        apps_api._fire_rate.clear()
        _as(_user())
        assert client.post(f"/v1/apps/{app_id}/actions/go").status_code == 200
        assert client.post(f"/v1/apps/{app_id}/actions/run", json={"args": {"text": "x"}}).status_code == 200
        listed = next(a for a in client.get(f"/v1/apps?agent={AGENT}").json()["apps"] if a["id"] == app_id)
        assert listed["actions_approved"] is True and listed["approval_stale"] is False

    works()
    task_store.set_user_agents("bob-sub", [AGENT], "test", agent_roles={AGENT: "viewer"})
    works()
    task_store.set_user_agents("bob-sub", [], "test")
    works()
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    with get_conn() as conn:
        conn.execute("UPDATE users SET seat_locked_at=%s WHERE sub=%s", ("2026-01-01T00:00:00+00:00", "bob-sub"))
        conn.commit()
    works()
    assert fired == [trig] * 4 and ran == ["run"] * 4

    # The floor is the presser's: a viewer meets the default floor only.
    task_store.upsert_user("vic-sub", "vic@test.com", "Vic", "member")
    _as(_user(sub="vic-sub", agent_roles={AGENT: "viewer"}))
    r = client.post(f"/v1/apps/{app_id}/actions/floored", json={"args": {"text": "x"}})
    assert r.status_code == 403 and r.json()["detail"] == "this action needs the editor role"
    _as(_user())
    assert client.post(f"/v1/apps/{app_id}/actions/floored", json={"args": {"text": "y"}}).status_code == 200

    async def boom(*a, **k):  # a fire reaching the scheduler would be the bug
        raise AssertionError("must not fire")

    monkeypatch.setattr(scheduler, "trigger_task_now", boom)
    task_store.delete_dynamic_task(trig)
    from api.apps import apps as apps_api
    apps_api._fire_rate.clear()
    r = client.post(f"/v1/apps/{app_id}/actions/go")
    assert r.status_code == 409 and r.json()["detail"] == "fire_task target not found"
    listed = next(a for a in client.get(f"/v1/apps?agent={AGENT}").json()["apps"] if a["id"] == app_id)
    assert listed["approval_stale"] is True and listed["actions_approved"] is False


def test_a_members_own_app_runs_the_agents_task_on_an_admins_approval(agent_tree, monkeypatch):
    """A member's own app with a button on one of the agent's tasks, which
    the member may not run themselves: an admin's approval lends the run,
    and the press and the approval give the same answers after that admin
    is removed."""
    from storage.identity import db_users
    trig = _mk_task("trigger", scope="agent", created_by="alice-sub")
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    _set_username("bob-sub", "bob")
    task_store.add_user_agent("bob-sub", AGENT, "viewer", "test")
    actions = task_store.canonical_actions_json(
        [{"id": "go", "label": "Go", "type": "fire_task", "task_id": trig}])
    row = task_store.upsert_app(AGENT, "bob", "bob-sub", "week", title="Week",
                                rel_path="users/bob/workspace/apps/week.html", actions_json=actions)
    sig = task_store.manifest_sig(row)
    fired: list = []

    async def fire(task_def, **kw):
        fired.append(task_def.id)
        return "run-1"

    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", fire)
    bob = _user(sub="bob-sub", agent_roles={AGENT: "viewer"})

    def answers(admin: str) -> tuple[int, bool, int]:
        from api.apps import apps as apps_api
        apps_api._fire_rate.clear()
        _as(bob)
        pressed = client.post(f"/v1/apps/{row['id']}/actions/go").status_code
        listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"]
        stale = next(a for a in listed if a["id"] == row["id"])["approval_stale"]
        task_store.upsert_user(admin, f"{admin}@test.com", admin, "admin")
        _as(UserContext(sub=admin, email=f"{admin}@test.com", name=admin, role="admin"))
        return pressed, stale, client.post(f"/v1/apps/{row['id']}/approve", json={"sig": sig}).status_code

    task_store.upsert_user("ann-sub", "ann@test.com", "Ann", "admin")
    _as(UserContext(sub="ann-sub", email="ann@test.com", name="Ann", role="admin"))
    assert client.post(f"/v1/apps/{row['id']}/approve", json={"sig": sig}).status_code == 200
    assert answers("cleo-sub") == (200, False, 200)
    db_users.delete_user("cleo-sub")
    assert answers("dora-sub") == (200, False, 200) and fired == [trig] * 2


def test_an_admins_approval_of_a_personal_app_runs_its_owners_own_task(agent_tree, monkeypatch):
    """The owner's own personal task, for the owner's press: an approval an
    admin gave. Another person's task under the same button is refused at the
    approval, and an approval that stands reads stale."""
    own = _mk_task("trigger", scope="user", created_by="alice-sub")
    app_id = _pin({"slug": "mine", "html": "<p>x</p>", "actions": [
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": own},
    ]}).json()["app_id"]
    sig = client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]["actions_sig"]
    admin = UserContext(sub="user-admin", email="a@t.com", name="Admin", role="admin")
    _as(admin)
    assert client.post(f"/v1/apps/{app_id}/approve", json={"sig": sig}).status_code == 200
    assert task_store.get_app(app_id)["approved_by"] == "user-admin"

    fired: list = []

    async def fire(task_def, **kw):
        fired.append(task_def.id)
        return "run-1"

    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", fire)
    _as(_user())
    listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]
    assert listed["actions_approved"] is True and listed["approval_stale"] is False
    assert listed["can_approve"] is True
    from api.apps.apps import shape_app_rows
    assert shape_app_rows([task_store.get_app(app_id)], admin)[0]["can_approve"] is True
    assert client.post(f"/v1/apps/{app_id}/actions/go").status_code == 200 and fired == [own]

    # The task's creator is somebody else now: no approval of an admin's stands.
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET created_by='user-viewer' WHERE id=%s", (own,))
        conn.commit()
    listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]
    assert listed["approval_stale"] is True and listed["can_approve"] is False
    r = client.post(f"/v1/apps/{app_id}/actions/go")
    assert r.status_code == 409 and r.json()["detail"] == _mf.OWNER_MAY_NOT_RUN
    _as(admin)
    r = client.post(f"/v1/apps/{app_id}/approve", json={"sig": sig})
    assert r.status_code == 403 and "run authority" in r.json()["detail"]


def _folder_app(slug: str, actions: list[dict], **blocks: dict) -> dict:
    return task_store.upsert_app(
        AGENT, "", None, slug, title=slug.title(), rel_path=f"workspace/apps/{slug}", kind="folder",
        actions_json=task_store.canonical_actions_json(actions),
        blocks={k: task_store.canonical_actions_json(v) for k, v in blocks.items()} or None)


def test_reorder_authority(agent_tree):
    s1 = _pin({"slug": "s1", "html": "<p>1</p>"}, sid=SID_SHARED).json()["app_id"]
    s2 = _pin({"slug": "s2", "html": "<p>2</p>"}, sid=SID_SHARED).json()["app_id"]
    m = _pin({"slug": "mine", "html": "<p>m</p>"}).json()["app_id"]

    # Owner/manager reorders everything.
    r = client.put("/v1/apps/order", json={"agent": AGENT, "ids": [s2, s1, m]})
    assert r.status_code == 200
    assert [a["slug"] for a in client.get(f"/v1/apps?agent={AGENT}").json()["apps"]] == \
        ["s2", "s1", "mine"]

    # A viewer may not move the shared rows…
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    _set_username("bob-sub", "bob")
    _as(_user(sub="bob-sub", agent_roles={AGENT: "viewer"}))
    r = client.put("/v1/apps/order", json={"agent": AGENT, "ids": [s1, s2]})
    assert r.status_code == 403
    # …but reordering their own personal rows (shared subsequence unchanged) works.
    b1 = task_store.upsert_app(AGENT, "bob", "bob-sub", "b1", title="1",
                               rel_path="users/bob/workspace/apps/b1.html")["id"]
    b2 = task_store.upsert_app(AGENT, "bob", "bob-sub", "b2", title="2",
                               rel_path="users/bob/workspace/apps/b2.html")["id"]
    r = client.put("/v1/apps/order", json={"agent": AGENT, "ids": [s2, s1, b2, b1]})
    assert r.status_code == 200

    # Stale/incomplete id list → 409.
    r = client.put("/v1/apps/order", json={"agent": AGENT, "ids": [s2, s1, b2]})
    assert r.status_code == 409 and r.json()["detail"] == "The list is stale. Refresh it and try again."


def test_unpin_endpoint_authority(agent_tree):
    shared = _pin({"slug": "s", "html": "<p>s</p>"}, sid=SID_SHARED).json()["app_id"]
    _as(_user(sub="bob-sub", agent_roles={AGENT: "viewer"}))
    assert client.delete(f"/v1/apps/{shared}").status_code == 403
    _as(_user(sub="bob-sub", agent_roles={AGENT: "editor"}))
    assert client.delete(f"/v1/apps/{shared}").status_code == 200


def test_dashboard_unpin_is_soft_and_pin_restores(agent_tree):
    """The X only HIDES: manifest + approval survive, every viewer surface
    404s, the agent list flags the slug, and pin_app(slug) alone restores
    the app exactly as approved (the accidental-unpin recovery path)."""
    action = {"id": "go", "label": "Go", "type": "send_prompt", "prompt": "hi"}
    body = _pin({"slug": "brief", "html": "<p>x</p>", "actions": [action]}).json()
    app_id = body["app_id"]
    sig = task_store.actions_sig(task_store.get_app(app_id)["actions"])
    assert task_store.approve_app_actions(app_id, sig, "alice-sub")

    assert client.delete(f"/v1/apps/{app_id}").status_code == 200
    row = task_store.get_app(app_id)
    assert row is not None and row["hidden"] is True
    assert client.get(f"/v1/apps?agent={AGENT}").json()["apps"] == []
    assert client.get(f"/v1/apps/{app_id}/html").status_code == 404
    assert client.post(f"/v1/apps/{app_id}/approve",
                       json={"sig": sig}).status_code == 404
    assert client.delete(f"/v1/apps/{app_id}").status_code == 404
    listed = _hook("list", {}).json()["apps"]
    assert listed[0]["slug"] == "brief" and "unpinned" in listed[0]

    r = _pin({"slug": "brief"})
    assert r.status_code == 200 and "restored" in r.json()
    assert r.json()["actions_approved"] is True
    row = task_store.get_app(app_id)
    assert row["hidden"] is False and task_store.app_actions_approved(row)
    assert [a["id"] for a in client.get(f"/v1/apps?agent={AGENT}").json()["apps"]] \
        == [app_id]


def test_shared_only_human_chat_pins_shared(agent_tree):
    """A Shared-only agent's human chat keeps ctx.username for attribution
    but its MOUNT scope is the agent — pins must land as SHARED rows in the
    shared workspace, never in a per-user dir (that mode has none)."""
    sid = "sess-app-shared-only"
    session_state.set_session_security(sid, SecurityContext(
        role="manager", username="alice", agent=AGENT, is_admin_agent=False,
        session_scope="agent"))
    try:
        r = _pin({"slug": "ops", "html": "<p>x</p>"}, sid=sid)
        assert r.status_code == 200
        body = r.json()
        assert body["scope"] == "shared"
        assert body["path"] == "/workspace/apps/ops.html"
        assert (agent_tree / "workspace/apps/ops.html").exists()
        assert not (agent_tree / "users/alice/workspace/apps/ops.html").exists()
        row = task_store.get_app(body["app_id"])
        assert row["username"] == "" and row["owner_sub"] is None
    finally:
        session_state._session_security.pop(sid, None)


def test_pin_reuses_existing_file_after_hard_unpin(agent_tree):
    """After the agent's own unpin_app (hard delete) the workspace file
    survives at the fixed path — a slug-only re-pin registers over it
    instead of demanding the html again."""
    _pin({"slug": "brief", "html": "<p>keep me</p>"})
    assert _hook("unpin", {"slug": "brief"}).status_code == 200
    r = _pin({"slug": "brief"})
    assert r.status_code == 200 and "reused_file" in r.json()
    saved = agent_tree / "users/alice/workspace/apps/brief.html"
    assert saved.read_text() == "<p>keep me</p>"
    row = task_store.get_app(r.json()["app_id"])
    assert row is not None and row["hidden"] is False


def test_htmlless_pin_reads_the_file_through_from_the_satellite(agent_tree):
    """2026-09-05: a slug-only re-pin from a REMOTE session pulls
    apps/<slug>.html from the satellite first (its edit reaches the
    platform tree only at the turn boundary), so the served bytes and the
    file_updated refresh carry the current version. A pin WITH html never
    pulls. The satellite held v1 before its edit (the base), and answers the
    read's probe: a read pulls only over the copy the two last held."""
    from pathlib import Path
    from unittest.mock import AsyncMock, MagicMock

    from core.remote import remote_file_flow
    from storage.files import sync_state_store

    _pin({"slug": "brief", "html": "<p>v1</p>"})
    saved = agent_tree / "users/alice/workspace/apps/brief.html"
    assert saved.read_text() == "<p>v1</p>"
    sync_state_store.record_one("m-1", AGENT, "users/alice/workspace/apps/brief.html",
                                "sha256:" + hashlib.sha256(b"<p>v1</p>").hexdigest(), saved.stat().st_mtime)

    class _Info:
        machine_id = "m-1"
        agent_name = AGENT

    pulls: list[str] = []

    async def _pull(machine_id, ref, dest_path, *, agent_slug="", timeout=180.0, hash_out=None, replaces=None, came_out=None,
                    mtime=None, read=False):
        pulls.append(ref.value)
        data = b"<p>v2 edited on the satellite</p>"
        Path(dest_path).write_bytes(data)  # noqa: ASYNC240  # a test's own temporary files
        if hash_out is not None:   # the real pull hands back the committed bytes' hash
            hash_out.update(hash="sha256:" + hashlib.sha256(data).hexdigest(), size=len(data))
        return True

    cm = MagicMock()
    async def _stat(machine_id, ref, *, agent_slug=""):
        if ref.value == "users/alice/workspace/apps/brief.html":
            return {"exists": True, "size": 33, "mtime_ns": 1_795_000_000_000_000_000}
        return {"exists": False}

    cm.stat_file = AsyncMock(side_effect=_stat)
    cm.pull_file_to_path = AsyncMock(side_effect=_pull)
    cm.get_connected_machines.return_value = []
    with patch.object(remote_file_flow, "_get_remote_session_info", return_value=_Info()), \
            patch("core.remote.satellite_connection.get_connection_manager", return_value=cm):
        r = _pin({"slug": "brief"})
        assert r.status_code == 200, r.text
        assert pulls == ["users/alice/workspace/apps/brief.html"]
        assert saved.read_text() == "<p>v2 edited on the satellite</p>"
        # html in the call is authoritative: no pull, the file is rewritten.
        r = _pin({"slug": "brief", "html": "<p>v3</p>"})
        assert r.status_code == 200, r.text
        assert pulls == ["users/alice/workspace/apps/brief.html"]
        assert saved.read_text() == "<p>v3</p>"


def test_soft_unpin_frees_a_cap_slot_and_bounds_hidden_rows(agent_tree, monkeypatch):
    """The pin cap counts VISIBLE rows (its "unpin one first" advice must
    free a slot now that the X hides) and the parked hidden set has its own
    bound — oldest pruned on each hide."""
    monkeypatch.setattr(task_store, "MAX_APPS_PER_SCOPE", 2)
    monkeypatch.setattr("storage.apps.db_apps.MAX_APPS_PER_SCOPE", 2)
    a = _pin({"slug": "a", "html": "<p>a</p>"}).json()["app_id"]
    b = _pin({"slug": "b", "html": "<p>b</p>"}).json()["app_id"]
    r = _pin({"slug": "c", "html": "<p>c</p>"})
    assert r.status_code == 400 and "app limit" in r.json()["detail"]
    assert client.delete(f"/v1/apps/{a}").status_code == 200
    c = _pin({"slug": "c", "html": "<p>c</p>"}).json()["app_id"]
    assert client.delete(f"/v1/apps/{b}").status_code == 200
    assert client.delete(f"/v1/apps/{c}").status_code == 200
    hidden = [x["slug"] for x in
              task_store.list_apps(AGENT, "alice", include_hidden=True)
              if x["hidden"]]
    assert sorted(hidden) == ["b", "c"]  # "a" (oldest hidden) was pruned


# ───────────────────────── mcp_tool: manifest + schema ──────────────────────


@pytest.fixture
def fake_mcps(monkeypatch):
    """Pretend 'test-mcp' is assigned+local for every agent (the registry has
    no manifests in the test env). The manifest name 'test-mcp-manifest' maps
    to the same canonical server key, mirroring assigned_mcp_keys."""
    monkeypatch.setattr(
        "services.apps.manifest.assigned_mcp_keys",
        lambda agent: {"test-mcp": "test-mcp", "test-mcp-manifest": "test-mcp"},
    )


def _mcp_action(**over) -> dict:
    a = {"id": "run", "label": "Run", "type": "mcp_tool",
         "mcp": "test-mcp", "tool": "echo", "fixed_args": {"flag": True},
         "args_schema": {"type": "object", "properties": {
             "text": {"type": "string", "maxLength": 100}}}}
    a.update(over)
    return a


def test_pin_mcp_tool_matrix(agent_tree, fake_mcps):
    def pin_with(action):
        return _pin({"slug": "m", "html": "<p>x</p>", "actions": [action]})

    ok = pin_with(_mcp_action())
    assert ok.status_code == 200 and ok.json()["approval"] == "pending user approval"

    r = pin_with(_mcp_action(mcp="other-mcp"))
    assert r.status_code == 400 and "not available" in r.json()["detail"]
    # The manifest NAME normalizes to the canonical server key (the tool
    # namespace segment) — exec builds mcp__<key>__<tool> from the stored value.
    ok = pin_with(_mcp_action(mcp="test-mcp-manifest"))
    assert ok.status_code == 200
    stored = _mf.parse_actions(task_store.get_app(ok.json()["app_id"]))[0]
    assert stored["mcp"] == "test-mcp"
    r = pin_with(_mcp_action(tool="bad tool!"))
    assert r.status_code == 400 and "tool name" in r.json()["detail"]
    r = pin_with(_mcp_action(fixed_args={"text": "shadowed"}))
    assert r.status_code == 400 and "overlap" in r.json()["detail"]
    r = pin_with(_mcp_action(fixed_args=[1]))
    assert r.status_code == 400 and "fixed_args" in r.json()["detail"]


def test_args_schema_bounds(agent_tree, fake_mcps):
    def pin_schema(s, fixed=None):
        return _pin({"slug": "m2", "html": "<p>x</p>", "actions": [
            _mcp_action(args_schema=s, fixed_args=fixed or {})]})

    def schema(props, **root):
        s = {"type": "object", "properties": props}
        s.update(root)
        return s

    # Strings must be length-bounded (maxLength or enum).
    assert pin_schema(schema({"t": {"type": "string"}})).status_code == 400
    assert pin_schema(schema({"t": {"type": "string", "enum": ["a", "b"]}})).status_code == 200
    # No escape hatches: unknown root keys, nested types, bad names, dangling required.
    assert pin_schema({**schema({"t": {"type": "string", "maxLength": 5}}),
                       "$defs": {}}).status_code == 400
    assert pin_schema(schema({"t": {"type": "object"}})).status_code == 400
    assert pin_schema(schema({"t": {"type": "array"}})).status_code == 400
    assert pin_schema(schema({"bad name": {"type": "boolean"}})).status_code == 400
    assert pin_schema(schema({"t": {"type": "boolean"}}, required=["x"])).status_code == 400
    assert pin_schema(schema({"t": {"type": "string", "maxLength": 99999}})).status_code == 400
    assert pin_schema(schema({"t": {"type": "boolean", "maximum": 4}})).status_code == 400
    # additionalProperties is FORCED false in the stored manifest.
    ok = pin_schema(schema({"t": {"type": "string", "maxLength": 5}},
                           additionalProperties=True))
    assert ok.status_code == 200
    stored = _mf.parse_actions(task_store.get_app(ok.json()["app_id"]))[0]
    assert stored["args_schema"]["additionalProperties"] is False


def test_validate_args_matrix():
    schema, err = _mf.validate_args_schema({"type": "object", "properties": {
        "text": {"type": "string", "maxLength": 5},
        "n": {"type": "integer", "minimum": 0, "maximum": 10},
        "pick": {"type": "string", "enum": ["a", "b"]},
        "flag": {"type": "boolean"},
    }, "required": ["text"]})
    assert err == ""

    def check(args):
        return _mf.validate_args(schema, args)

    assert check({"text": "hi"}) == ({"text": "hi"}, "")
    assert "missing required" in check({})[1]
    assert "missing required" in check(None)[1]
    assert "unknown args" in check({"text": "x", "zzz": 1})[1]
    assert "too long" in check({"text": "toolong"})[1]
    # bool is NOT an integer (Python isinstance quirk must not leak through).
    assert "must be an integer" in check({"text": "x", "n": True})[1]
    assert "above maximum" in check({"text": "x", "n": 11})[1]
    assert "not in enum" in check({"text": "x", "pick": "c"})[1]
    assert "must be a boolean" in check({"text": "x", "flag": 1})[1]
    assert "must be an object" in check([1])[1]


def test_mcp_tool_exec_endpoint(agent_tree, fake_mcps, monkeypatch):
    app_id = _pin({"slug": "m", "html": "<p>x</p>",
                   "actions": [_mcp_action()]}).json()["app_id"]
    calls = []

    async def fake_exec(row, action, merged, reach=None, payer=None, follow=False, presser=""):
        calls.append(merged)
        return {"status": "done", "result": "out"}

    monkeypatch.setattr("services.apps.headless_exec.execute_app_tool", fake_exec)

    # Unapproved → 409, nothing runs.
    r = client.post(f"/v1/apps/{app_id}/actions/run", json={"args": {"text": "hi"}})
    assert r.status_code == 409 and calls == []
    _approve(app_id)

    # Schema violations → 400 before any execution.
    assert client.post(f"/v1/apps/{app_id}/actions/run",
                       json={"args": {"text": "x" * 101}}).status_code == 400
    assert client.post(f"/v1/apps/{app_id}/actions/run",
                       json={"args": {"zzz": 1}}).status_code == 400
    assert calls == []

    # Success: validated args merged UNDER the declared fixed_args.
    r = client.post(f"/v1/apps/{app_id}/actions/run", json={"args": {"text": "hi"}})
    assert r.status_code == 200 and r.json() == {"status": "done", "result": "out"}
    assert calls == [{"text": "hi", "flag": True}]

    # Immediate IDENTICAL repeat → 429 (a toggle double-press must not
    # fire twice)…
    assert client.post(f"/v1/apps/{app_id}/actions/run",
                       json={"args": {"text": "hi"}}).status_code == 429
    # …but the SAME declared action with DIFFERENT args is an independent
    # widget (one parameterized action serving a whole control panel).
    r = client.post(f"/v1/apps/{app_id}/actions/run", json={"args": {"text": "b"}})
    assert r.status_code == 200
    assert calls[-1] == {"text": "b", "flag": True}


def test_a_press_that_chooses_runs_at_the_pressers_reach(agent_tree, fake_mcps, monkeypatch):
    """As whom a press acts: a viewer's own text runs in the agent
    scope at the viewer's role; a press that chooses nothing, and a manager's
    choice, run as the app. The executor is told which, and no caller can
    leave it out."""
    from auth.path_policy import PRESS_MEMBER
    from services.apps import headless_exec as hx
    reaches = []

    async def fake_exec(row, action, merged, *, reach, payer=None, follow=False, presser=""):
        reaches.append(reach)
        return {"status": "done", "result": "out"}

    monkeypatch.setattr("services.apps.headless_exec.execute_app_tool", fake_exec)
    app_id = _pin({"slug": "r", "html": "<p>x</p>",
                   "actions": [_mcp_action(), _mcp_action(id="plain", args_schema=None)]},
                  sid=SID_SHARED).json()["app_id"]
    _approve(app_id)
    assert client.post(f"/v1/apps/{app_id}/actions/run", json={"args": {"text": "a"}}).status_code == 200
    task_store.upsert_user("vic-sub", "vic@test.com", "Vic", "member")
    _as(_user(sub="vic-sub", agent_roles={AGENT: "viewer"}))
    assert client.post(f"/v1/apps/{app_id}/actions/run", json={"args": {"text": "b"}}).status_code == 200
    assert client.post(f"/v1/apps/{app_id}/actions/plain", json={}).status_code == 200
    assert reaches == [hx.FULL, (PRESS_MEMBER, "viewer"), hx.FULL]


def test_mcp_tool_exec_recheck_and_list_flags(agent_tree, fake_mcps, monkeypatch):
    app_id = _pin({"slug": "s", "html": "<p>x</p>",
                   "actions": [_mcp_action(fixed_args={})]},
                  sid=SID_SHARED).json()["app_id"]
    _approve(app_id)

    # Reaching the executor would be the bug.
    async def boom(row, action, merged, reach=None, payer=None, follow=False, presser=""):
        raise AssertionError("must not run")

    monkeypatch.setattr("services.apps.headless_exec.execute_app_tool", boom)

    # MCP unassigned since approval → 409 at click time; the list flags it.
    monkeypatch.setattr("services.apps.manifest.assigned_mcp_keys", lambda agent: {})
    r = client.post(f"/v1/apps/{app_id}/actions/run", json={"args": {"text": "x"}})
    assert r.status_code == 409 and "no longer available" in r.json()["detail"]
    listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"]
    row = next(a for a in listed if a["id"] == app_id)
    assert row["actions"][0]["mcp_available"] is False
    assert row["can_approve"] is False

    # The tool back: the approval stands, whatever its approver holds now.
    monkeypatch.setattr("services.apps.manifest.assigned_mcp_keys",
                        lambda agent: {"test-mcp": "test-mcp"})
    task_store.set_user_agents("alice-sub", [AGENT], "test",
                               agent_roles={AGENT: "viewer"})
    listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"]
    row = next(a for a in listed if a["id"] == app_id)
    assert row["approval_stale"] is False and row["actions_approved"] is True


def test_fire_task_parameterized(agent_tree, monkeypatch):
    trig = _mk_task("trigger", scope="agent")
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET prompt=%s WHERE id=%s",
                     ("Analyze the {{month}} report", trig))
        conn.commit()
    app_id = _pin({"slug": "p", "html": "<p>x</p>", "actions": [
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": trig,
         "args_schema": {"type": "object",
                         "properties": {"month": {"type": "string", "maxLength": 20}},
                         "required": ["month"]}},
        {"id": "plain", "label": "Plain", "type": "fire_task", "task_id": trig},
    ]}, sid=SID_SHARED).json()["app_id"]
    _approve(app_id)

    fired = []

    async def fake_trigger(task_def, trigger_type="manual", trigger_source=None,
                           prompt_override=None, trigger_payload=None):
        fired.append((trigger_source, prompt_override))
        return "run-1"

    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", fake_trigger)

    # Schema-validated args substitute into the task prompt.
    r = client.post(f"/v1/apps/{app_id}/actions/go", json={"args": {"month": "July"}})
    assert r.status_code == 200
    assert fired == [("p:go", "Analyze the July report")]

    # Missing required / bad args → 400, nothing fires.
    assert client.post(f"/v1/apps/{app_id}/actions/go", json={"args": {}}).status_code == 400
    # A SCHEMA-LESS fire_task refuses args outright (verbatim contract).
    r = client.post(f"/v1/apps/{app_id}/actions/plain", json={"args": {"month": "July"}})
    assert r.status_code == 400 and "no arguments" in r.json()["detail"]
    # …and still fires verbatim without them.
    r = client.post(f"/v1/apps/{app_id}/actions/plain", json={})
    assert r.status_code == 200
    assert fired[-1] == ("p:plain", None)



def test_fire_task_args_from_a_link_visitor_are_fenced(agent_tree, monkeypatch):
    """F54: an external link's visitor is an outside party, so the values
    they pass are fenced in the task prompt; a signed-in person's are not."""
    import asyncio

    from api.apps import app_actions
    from services.infra import external_data
    from storage import database as task_store
    trig = _mk_task("trigger", scope="agent")
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET prompt=%s WHERE id=%s",
                     ("Analyze the {{month}} report", trig))
        conn.commit()
    app_id = _pin({"slug": "q", "html": "<p>x</p>", "actions": [
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": trig,
         "min_role": "external",
         "args_schema": {"type": "object",
                         "properties": {"month": {"type": "string", "maxLength": 20}},
                         "required": ["month"]}},
    ]}, sid=SID_SHARED).json()["app_id"]
    _approve(app_id)
    fired = []

    async def fake_trigger(task_def, trigger_type="manual", trigger_source=None,
                           prompt_override=None, trigger_payload=None):
        fired.append(prompt_override)
        return "run-1"

    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", fake_trigger)
    row = task_store.get_app(app_id)
    asyncio.run(app_actions._run_action(row, "go", {"month": "<July>"}, None, actor="share:s1"))
    assert fired[-1] == external_data.with_note(
        f"Analyze the {external_data.fence('<July>')} report")
    # A handler woken by a trigger delivery passes the sender's values too.
    asyncio.run(app_actions._run_action(row, "go", {"month": "<Aug>"}, None,
                                        actor="delivery:d1", handler="on_event"))
    assert fired[-1] == external_data.with_note(
        f"Analyze the {external_data.fence('<Aug>')} report")

# ───────────────────────── data_feed: manifest + runtime ────────────────────


def test_data_feed_manifest_runtime_and_no_exec(agent_tree):
    """Feeds are DECLARED (approval covers them), allowlisted, served with
    the otodock.feed bridge — and never execute over REST (the host page
    answers subscriptions from the viewer's own context)."""
    ok = _pin({"slug": "live", "html": "<p>x</p>", "actions": [
        {"id": "lanes", "label": "Live lanes", "type": "data_feed",
         "feed": "project_lanes"},
        {"id": "act", "label": "Active", "type": "data_feed",
         "feed": "active_chats"},
    ]})
    assert ok.status_code == 200
    assert ok.json()["approval"] == "pending user approval"

    r = _pin({"slug": "bad", "html": "<p>x</p>", "actions": [
        {"id": "x", "label": "X", "type": "data_feed", "feed": "secrets"},
    ]})
    assert r.status_code == 400 and "unknown feed" in r.json()["detail"]

    app_id = ok.json()["app_id"]
    html = client.get(f"/v1/apps/{app_id}/html")
    assert "window.otodock.feed = function" in html.text
    assert "feed_update" in html.text

    _approve(app_id)
    r = client.post(f"/v1/apps/{app_id}/actions/lanes")
    assert r.status_code == 400 and "host page" in r.json()["detail"]


# ───────────────────────── registry cleanup ─────────────────────────────────


def test_delete_agent_removes_app_rows(agent_tree):
    from storage.agents import agent_store
    _pin({"slug": "s", "html": "<p>s</p>"}, sid=SID_SHARED)
    _pin({"slug": "m", "html": "<p>m</p>"})
    agent_store.create_agent(AGENT, AGENT)
    assert agent_store.delete_agent(AGENT)
    assert task_store.list_apps(AGENT, "alice") == []


def test_user_delete_cascades_personal_rows(agent_tree):
    personal = _pin({"slug": "m", "html": "<p>m</p>"}).json()["app_id"]
    shared = _pin({"slug": "s", "html": "<p>s</p>"}, sid=SID_SHARED).json()["app_id"]
    task_store.delete_user("alice-sub")
    assert task_store.get_app(personal) is None      # FK CASCADE
    assert task_store.get_app(shared) is not None    # shared rows survive


# ───────────────── S1: explicit visibility (ownership) ──────────────────────


def test_pin_visibility_agent_from_human_chat(agent_tree):
    """An editor+ human chat (user mount) pins the TEAM dashboard with an
    explicit visibility="agent" — the S1 fix for "multi-user dashboards
    need an agent-scope session"."""
    r = _pin({"slug": "team-brief", "html": "<p>t</p>", "visibility": "agent"})
    assert r.status_code == 200
    body = r.json()
    assert body["scope"] == "shared"
    assert body["path"] == "/workspace/apps/team-brief.html"
    row = task_store.get_app(body["app_id"])
    assert row["username"] == "" and row["owner_sub"] is None


def test_pin_visibility_agent_viewer_rejected(agent_tree):
    sid = "sid-viewer-vis"
    session_state.set_session_security(sid, SecurityContext(
        role="viewer", username="alice", agent=AGENT, is_admin_agent=False))
    try:
        r = _pin({"slug": "team-v", "html": "<p>t</p>", "visibility": "agent"},
                 sid=sid)
        assert r.status_code == 403
        assert "editor or manager" in r.json()["detail"]
    finally:
        session_state._session_security.pop(sid, None)


def test_pin_visibility_user_needs_a_user(agent_tree):
    r = _pin({"slug": "solo", "html": "<p>x</p>", "visibility": "user"},
             sid=SID_SHARED)
    assert r.status_code == 400
    assert "needs a session with a user" in r.json()["detail"]


def test_pin_visibility_mode_gate(agent_tree):
    """A Personal-only agent's mode offers no "agent" visibility."""
    from storage.agents import agent_store
    agent_store.create_agent("apps-personal-only", "PO",
                             collaborative=False, default_scope="user")
    sid = "sid-po"
    session_state.set_session_security(sid, SecurityContext(
        role="manager", username="alice", agent="apps-personal-only",
        is_admin_agent=False))
    try:
        r = _pin({"slug": "nope", "html": "<p>x</p>", "visibility": "agent"},
                 sid=sid)
        assert r.status_code == 400
        assert "does not offer" in r.json()["detail"]
    finally:
        session_state._session_security.pop(sid, None)


def test_default_visibility_follows_mode(agent_tree):
    """No visibility arg: an editor+ chat on an agent-FIRST collaborative
    agent defaults to the shared pin (the mode default); a viewer on the
    same agent stays personal (the clamp)."""
    from storage.agents import agent_store
    agent_store.create_agent("apps-agent-first", "AF",
                             collaborative=True, default_scope="agent")
    sid_m, sid_v = "sid-af-m", "sid-af-v"
    session_state.set_session_security(sid_m, SecurityContext(
        role="manager", username="alice", agent="apps-agent-first",
        is_admin_agent=False))
    session_state.set_session_security(sid_v, SecurityContext(
        role="viewer", username="alice", agent="apps-agent-first",
        is_admin_agent=False))
    try:
        r = _pin({"slug": "af-brief", "html": "<p>x</p>"}, sid=sid_m)
        assert r.status_code == 200 and r.json()["scope"] == "shared"
        r = _pin({"slug": "af-mine", "html": "<p>x</p>"}, sid=sid_v)
        assert r.status_code == 200 and r.json()["scope"] == "personal"
    finally:
        for s in (sid_m, sid_v):
            session_state._session_security.pop(s, None)


def test_pin_same_slug_both_visibilities(agent_tree):
    a = _pin({"slug": "dual", "html": "<p>team</p>", "visibility": "agent"}).json()
    b = _pin({"slug": "dual", "html": "<p>mine</p>", "visibility": "user"}).json()
    assert a["app_id"] != b["app_id"]
    assert a["path"] == "/workspace/apps/dual.html"
    assert b["path"] == "/users/alice/workspace/apps/dual.html"
    # Unpin needs disambiguation when both namespaces hold the slug…
    r = _hook("unpin", {"slug": "dual"})
    assert r.status_code == 400
    assert "both shared and personal" in r.json()["detail"]
    # …and takes it.
    assert _hook("unpin", {"slug": "dual", "visibility": "user"}).status_code == 200
    assert _hook("unpin", {"slug": "dual"}).status_code == 200  # now unambiguous


# ───────────────────────── S2: per-user hides ───────────────────────────────


def test_hide_for_me_is_per_user(agent_tree):
    app_id = _pin({"slug": "team-hide", "html": "<p>x</p>",
                   "visibility": "agent"}).json()["app_id"]
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    task_store.add_user_agent("bob-sub", AGENT, "viewer", "test")
    bob = _user(sub="bob-sub", agent_roles={AGENT: "viewer"})
    _as(bob)
    assert client.post(f"/v1/apps/{app_id}/hide").status_code == 200
    apps = {a["id"]: a for a in client.get(f"/v1/apps?agent={AGENT}").json()["apps"]}
    assert apps[app_id]["hidden_for_me"] is True
    # The row still RETURNS (the hidden affordance restores from it), and
    # bob — a viewer — needed no manage rights to park it.
    _as(_user())
    apps = {a["id"]: a for a in client.get(f"/v1/apps?agent={AGENT}").json()["apps"]}
    assert apps[app_id]["hidden_for_me"] is False   # alice unaffected
    _as(bob)
    assert client.post(f"/v1/apps/{app_id}/unhide").status_code == 200
    apps = {a["id"]: a for a in client.get(f"/v1/apps?agent={AGENT}").json()["apps"]}
    assert apps[app_id]["hidden_for_me"] is False


def test_hide_personal_row_rejected(agent_tree):
    app_id = _pin({"slug": "mine-hide", "html": "<p>x</p>",
                   "visibility": "user"}).json()["app_id"]
    r = client.post(f"/v1/apps/{app_id}/hide")
    assert r.status_code == 400
    assert "Only a shared app can be hidden for you." in r.json()["detail"]


def test_hide_rows_cascade_on_hard_delete(agent_tree):
    app_id = _pin({"slug": "gone", "html": "<p>x</p>",
                   "visibility": "agent"}).json()["app_id"]
    assert client.post(f"/v1/apps/{app_id}/hide").status_code == 200
    _hook("unpin", {"slug": "gone", "visibility": "agent"})
    from storage.pg import get_conn
    with get_conn() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM pinned_app_user_hides WHERE app_id=%s",
            (app_id,),
        ).fetchone()["c"]
    assert n == 0


# ───────────────────────── batch / warm / single read ───────────────────────


def _batch(app_id: str, calls: list[dict]) -> tuple[int, list[dict]]:
    r = client.post(f"/v1/apps/{app_id}/actions/batch", json={"calls": calls})
    if r.status_code != 200:
        return r.status_code, []
    return 200, [__import__("json").loads(line) for line in r.text.splitlines() if line]


def test_batch_shape_validation(agent_tree):
    app_id = _pin({"slug": "b", "html": "<p>x</p>"}).json()["app_id"]
    assert _batch(app_id, [])[0] == 400
    assert _batch(app_id, [{"call_id": str(i), "action_id": "x"}
                           for i in range(33)])[0] == 400
    assert _batch(app_id, [{"call_id": str(i), "action_id": "x"}
                           for i in range(32)])[0] == 200
    from api.apps import apps as apps_api
    apps_api._fire_rate.clear()
    assert _batch(app_id, [{"call_id": "a", "action_id": "x"},
                           {"call_id": "a", "action_id": "y"}])[0] == 400
    assert _batch(app_id, [{"call_id": "", "action_id": "x"}])[0] == 400
    assert client.post(f"/v1/apps/{uuid.uuid4()}/actions/batch",
                       json={"calls": [{"call_id": "a", "action_id": "x"}]}).status_code == 404


def test_batch_streams_one_line_per_call_with_per_entry_refusals(
        agent_tree, fake_mcps, monkeypatch):
    """A refusal never fails the batch: each entry is its own line with the
    single route's status and reason; one fire_task per batch; unknown ids,
    chat-delivered prompts and stale approval are all per-entry."""
    trig = _mk_task("trigger", scope="agent", created_by="alice-sub")
    app_id = _pin({"slug": "b", "html": "<p>x</p>", "actions": [
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": trig},
        {"id": "ask", "label": "Ask", "type": "send_prompt", "prompt": "hi"},
        _mcp_action(),
    ]}, sid=SID_SHARED).json()["app_id"]

    async def fake_exec(row, action, merged, reach=None, payer=None, follow=False, presser=""):
        return {"status": "done", "result": f"out:{merged['text']}"}

    async def fake_trigger(task_def, **kw):
        return "run-7"

    monkeypatch.setattr("services.apps.headless_exec.execute_app_tool", fake_exec)
    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", fake_trigger)

    # Unapproved: the batch is accepted, every entry is denied 409.
    code, lines = _batch(app_id, [{"call_id": "c1", "action_id": "run",
                                   "args": {"text": "a"}}])
    assert code == 200
    assert lines == [{"call_id": "c1", "action_id": "run", "status": "denied",
                      "reason": "Actions not approved", "code": 409}]
    _approve(app_id)
    from api.apps import apps as apps_api
    apps_api._fire_rate.clear()

    code, lines = _batch(app_id, [
        {"call_id": "t1", "action_id": "run", "args": {"text": "a"}},
        {"call_id": "t2", "action_id": "run", "args": {"text": "b"}},
        {"call_id": "f1", "action_id": "go"},
        {"call_id": "f2", "action_id": "go"},
        {"call_id": "p1", "action_id": "ask"},
        {"call_id": "u1", "action_id": "nope"},
    ])
    assert code == 200
    by_id = {line["call_id"]: line for line in lines}
    assert set(by_id) == {"t1", "t2", "f1", "f2", "p1", "u1"}
    assert by_id["t1"] == {"call_id": "t1", "action_id": "run",
                           "status": "done", "result": "out:a"}
    assert by_id["t2"]["result"] == "out:b"
    assert by_id["f1"] == {"call_id": "f1", "action_id": "go",
                           "status": "ok", "run_id": "run-7"}
    assert by_id["f2"]["status"] == "denied" and by_id["f2"]["code"] == 429
    assert "per batch" in by_id["f2"]["reason"]
    assert by_id["p1"]["status"] == "denied" and by_id["p1"]["code"] == 400
    assert by_id["u1"]["status"] == "denied" and by_id["u1"]["code"] == 404

    # A second batch inside the window → 429 for the batch itself.
    assert _batch(app_id, [{"call_id": "x", "action_id": "run",
                            "args": {"text": "c"}}])[0] == 429


def test_a_paced_press_and_a_paced_batch_say_how_long_to_wait(agent_tree, fake_mcps, monkeypatch):
    """The two gaps a press meets: one batch a second for a person on an
    app, whatever its buttons, and one second between two identical tool
    calls. Each refusal names the rest of its gap, so the host sends the
    call again then."""
    app_id = _pin({"slug": "b", "html": "<p>x</p>", "actions": [_mcp_action()]},
                  sid=SID_SHARED).json()["app_id"]
    _approve(app_id)

    async def fake_exec(row, action, merged, reach=None, payer=None, follow=False, presser=""):
        return {"status": "done", "result": "ok"}

    monkeypatch.setattr("services.apps.headless_exec.execute_app_tool", fake_exec)
    from api.apps import apps as apps_api
    apps_api._fire_rate.clear()
    call = {"call_id": "a", "action_id": "run", "args": {"text": "same"}}
    assert _batch(app_id, [call])[0] == 200
    # Another batch inside the second, another button: refused whole.
    r = client.post(f"/v1/apps/{app_id}/actions/batch",
                    json={"calls": [{"call_id": "b", "action_id": "run", "args": {"text": "other"}}]})
    assert r.status_code == 429 and r.headers["retry-after"] == "1"
    assert r.json()["detail"] == "Too fast — try again in a moment"
    assert 0 < r.json()["retry_after_ms"] <= 1000
    # The same tool call inside its second, in a batch that passes.
    apps_api._fire_rate.pop((app_id, "\x00batch", "alice-sub"))
    code, lines = _batch(app_id, [call, {"call_id": "c", "action_id": "run", "args": {"text": "other"}}])
    by_id = {line["call_id"]: line for line in lines}
    assert code == 200 and by_id["c"]["status"] == "done"
    assert by_id["a"]["status"] == "denied" and by_id["a"]["code"] == 429
    assert 0 < by_id["a"]["retry_after_ms"] <= 1000
    # The single route says it in its header.
    r = client.post(f"/v1/apps/{app_id}/actions/run", json={"args": {"text": "other"}})
    assert r.status_code == 429 and r.headers["retry-after"] == "1"


def test_a_task_pressed_twice_inside_its_gap_names_no_wait(agent_tree, fake_mcps, monkeypatch):
    """A task's gap is the guard against a double press: its refusal line
    names no wait, so no host sends it again (a run costs an agent turn)."""
    trig = _mk_task("trigger", scope="agent", created_by="alice-sub")
    app_id = _pin({"slug": "b", "html": "<p>x</p>", "actions": [
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": trig}, _mcp_action(),
    ]}, sid=SID_SHARED).json()["app_id"]
    _approve(app_id)

    async def fake_trigger(task_def, **kw):
        return "run-1"

    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", fake_trigger)
    from api.apps import apps as apps_api
    apps_api._fire_rate.clear()
    assert _batch(app_id, [{"call_id": "a", "action_id": "go"}])[1][0]["status"] == "ok"
    apps_api._fire_rate.pop((app_id, "\x00batch", "alice-sub"))
    code, lines = _batch(app_id, [{"call_id": "b", "action_id": "go"}])
    assert code == 200 and lines[0]["code"] == 429 and "retry_after_ms" not in lines[0]


def test_batch_entries_run_concurrently(agent_tree, fake_mcps, monkeypatch):
    app_id = _pin({"slug": "b", "html": "<p>x</p>", "actions": [_mcp_action()]},
                  sid=SID_SHARED).json()["app_id"]
    _approve(app_id)
    from api.apps import apps as apps_api
    apps_api._fire_rate.clear()
    import asyncio as _aio
    gate = {"started": 0}

    async def slow_exec(row, action, merged, reach=None, payer=None, follow=False, presser=""):
        gate["started"] += 1
        # Both entries must have started before either finishes.
        for _ in range(50):
            if gate["started"] >= 2:
                break
            await _aio.sleep(0.02)
        return {"status": "done", "result": str(gate["started"])}

    monkeypatch.setattr("services.apps.headless_exec.execute_app_tool", slow_exec)
    code, lines = _batch(app_id, [
        {"call_id": "1", "action_id": "run", "args": {"text": "a"}},
        {"call_id": "2", "action_id": "run", "args": {"text": "b"}},
    ])
    assert code == 200 and all(line["result"] == "2" for line in lines)


def test_a_batch_entry_that_raises_is_its_own_line(agent_tree, fake_mcps, monkeypatch):
    # Every call gets exactly one line: an unexpected failure in one entry
    # answers that entry and never ends the stream on its siblings.
    app_id = _pin({"slug": "b", "html": "<p>x</p>", "actions": [_mcp_action()]},
                  sid=SID_SHARED).json()["app_id"]
    _approve(app_id)
    from api.apps import apps as apps_api
    apps_api._fire_rate.clear()

    async def flaky_exec(row, action, merged, reach=None, payer=None, follow=False, presser=""):
        if merged["text"] == "boom":
            raise RuntimeError("tool manager fell over")
        return {"status": "done", "result": merged["text"]}

    monkeypatch.setattr("services.apps.headless_exec.execute_app_tool", flaky_exec)
    code, lines = _batch(app_id, [
        {"call_id": "1", "action_id": "run", "args": {"text": "boom"}},
        {"call_id": "2", "action_id": "run", "args": {"text": "fine"}},
    ])
    by_id = {line["call_id"]: line for line in lines}
    assert code == 200 and set(by_id) == {"1", "2"}, lines
    assert by_id["1"]["status"] == "denied" and by_id["1"]["code"] == 500
    assert by_id["2"] == {"call_id": "2", "action_id": "run", "status": "done", "result": "fine"}


def test_warm_endpoint(agent_tree, fake_mcps, monkeypatch):
    warmed = []

    async def fake_warm(row, reach=None):
        warmed.append(row["id"])
        return True

    monkeypatch.setattr("services.apps.headless_exec.warm", fake_warm)

    # No tool buttons → nothing to build.
    plain = _pin({"slug": "p", "html": "<p>x</p>"}).json()["app_id"]
    assert client.post(f"/v1/apps/{plain}/warm").status_code == 204

    app_id = _pin({"slug": "m", "html": "<p>x</p>", "actions": [_mcp_action()]},
                  sid=SID_SHARED).json()["app_id"]
    # Unapproved → nothing to build either.
    assert client.post(f"/v1/apps/{app_id}/warm").status_code == 204
    _approve(app_id)
    r = client.post(f"/v1/apps/{app_id}/warm")
    assert r.status_code == 202
    # The build is scheduled on the app's loop; give it a moment to run.
    import time as _t
    for _ in range(50):
        if warmed:
            break
        _t.sleep(0.02)
    assert warmed == [app_id]
    # Asked again inside the window → 204, no second build.
    assert client.post(f"/v1/apps/{app_id}/warm").status_code == 204
    assert warmed == [app_id]

    # A viewer of the agent may warm a shared app; a stranger gets 404.
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    _as(_user(sub="bob-sub", agent_roles={AGENT: "viewer"}))
    assert client.post(f"/v1/apps/{app_id}/warm").status_code == 202
    _as(_user(sub="eve-sub", agents=(), agent_roles={}))
    assert client.post(f"/v1/apps/{app_id}/warm").status_code == 404


def test_warm_endpoint_on_a_freshly_booted_host(agent_tree, fake_mcps, monkeypatch):
    # The monotonic clock starts at boot: a key never seen must not read as
    # "fired at zero", or the first warm after a reboot is refused for the
    # whole interval (CI runners are minutes old when the suite reaches here).
    from types import SimpleNamespace

    from api.apps import apps as apps_api
    monkeypatch.setattr(apps_api, "time", SimpleNamespace(monotonic=lambda: 12.0))

    async def fake_warm(row, reach=None):
        return True

    monkeypatch.setattr("services.apps.headless_exec.warm", fake_warm)
    app_id = _pin({"slug": "m", "html": "<p>x</p>", "actions": [_mcp_action()]},
                  sid=SID_SHARED).json()["app_id"]
    _approve(app_id)
    assert client.post(f"/v1/apps/{app_id}/warm").status_code == 202
    assert client.post(f"/v1/apps/{app_id}/warm").status_code == 204   # asked recently


def test_read_single_app(agent_tree):
    app_id = _pin({"slug": "mine", "html": "<p>m</p>", "title": "Mine"}).json()["app_id"]
    r = client.get(f"/v1/apps/{app_id}")
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == app_id and body["agent"] == AGENT and body["chat_id"] == ""
    assert body["scope"] == "personal" and body["title"] == "Mine"
    for key in ("actions", "actions_sig", "actions_approved", "can_manage"):
        assert key in body
    # Another member never sees alice's personal app: same 404 as missing.
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    _as(_user(sub="bob-sub", agent_roles={AGENT: "viewer"}))
    assert client.get(f"/v1/apps/{app_id}").status_code == 404
    assert client.get(f"/v1/apps/{uuid.uuid4()}").status_code == 404
    _as(_user())
    task_store.set_app_hidden(app_id, True)
    assert client.get(f"/v1/apps/{app_id}").status_code == 404


def test_pin_shared_contributor_human_rejected(agent_tree):
    """A contributor writes the shared workspace, but a shared dashboard acts
    as the agent (like an agent-scope task): the editor tier stays the bar,
    on the shared mount and for an explicit team visibility alike."""
    sid = "sid-contributor-shared"
    session_state.set_session_security(sid, SecurityContext(
        role="contributor", username="alice", agent=AGENT, is_admin_agent=False,
        session_scope="agent"))
    try:
        r = _pin({"slug": "team-c", "html": "<p>t</p>"}, sid=sid)
        assert r.status_code == 403
        assert "editor or manager" in r.json()["detail"]
        # An editor+ pins the team dashboard; the contributor cannot remove it.
        assert _pin({"slug": "team", "html": "<p>t</p>"}, sid=SID_SHARED).status_code == 200
        assert _hook("unpin", {"slug": "team"}, sid=sid).status_code == 403
    finally:
        session_state._session_security.pop(sid, None)
    sid = "sid-contributor-vis"
    session_state.set_session_security(sid, SecurityContext(
        role="contributor", username="alice", agent=AGENT, is_admin_agent=False))
    try:
        r = _pin({"slug": "team-cv", "html": "<p>t</p>", "visibility": "agent"}, sid=sid)
        assert r.status_code == 403
        # Their pins default to themselves.
        r = _pin({"slug": "mine-c", "html": "<p>m</p>"}, sid=sid)
        assert r.status_code == 200
        assert r.json()["path"] == "/users/alice/workspace/apps/mine-c.html"
    finally:
        session_state._session_security.pop(sid, None)
