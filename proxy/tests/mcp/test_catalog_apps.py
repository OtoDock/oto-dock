"""An agent's community catalog apps: the record of each app the agent
holds (``storage/apps/db_catalog_apps.py``), the move of 2.0's template
records into it, and the one install (``services/community/catalog_apps.py``)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import config
from app import app as _app
from auth.providers import UserContext, get_current_user
from storage.apps import db_catalog_apps
from storage.pg import get_conn

AGENT = "cat-agent"
FLAG = "catalog_apps_moved"

HOME = {"slug": "home", "title": "Home", "tree_sha": "t-home", "app_json_sha": "a-home",
        "app_json_masked_sha": "m-home", "sig": "s-home", "owner_approval": False,
        "auto_create_for_new_users": True, "roles": None}
BOARD = {"slug": "board", "title": "Board", "tree_sha": "t-board", "app_json_sha": "a-board",
         "app_json_masked_sha": "m-board", "sig": "s-board"}


def _agent(slug: str = AGENT, data: dict | None = None) -> None:
    from storage.agents import agent_store
    agent_store.create_agent(slug, slug.title(), collaborative=True)
    if data is not None:
        agent_store.set_community_template_data(slug, data)


def _record_20(**over) -> dict:
    """A template record as 2.0 wrote it, with its apps and their consent."""
    data = {"slug": "ops-team", "version": "1.4.0", "tasks": [], "triggers": [], "notifications": [],
            "dashboards": [], "apps": [dict(BOARD)], "user_apps": [dict(HOME)],
            "checks": [], "consent": {"apps": {"home": {"sig": "s-home", "by": "alice-sub", "at": "then"},
                                               "board": {"sig": "s-board", "by": "alice-sub", "at": "then",
                                                         "server": True}},
                                      "checks": {"lint": {"sig": "c", "by": "alice-sub", "at": "then"}}}}
    data.update(over)
    return data


def _migrate() -> None:
    from storage.apps.schema import migrate_catalog_apps
    with get_conn() as conn:
        migrate_catalog_apps(conn)
        conn.commit()


def _again() -> None:
    """The flag gone, as on a restored backup from before the move."""
    with get_conn() as conn:
        conn.execute("DELETE FROM platform_settings WHERE key = %s", (FLAG,))
        conn.commit()


def _data(slug: str = AGENT) -> dict:
    from storage.agents import agent_store
    return agent_store.get_community_template_data(slug) or {}


# ── the move of 2.0's template records ──────────────────────────────────────


def test_migration_moves_template_apps(temp_db):
    _agent(data=_record_20())
    _again()
    _migrate()
    home, board = db_catalog_apps.get(AGENT, "home"), db_catalog_apps.get(AGENT, "board")
    assert home and board
    assert (home["template"], home["entry"], home["kind"], home["version"]) == ("ops-team", "", "user", "1.4.0")
    assert (board["kind"], board["item"]) == ("agent", BOARD)
    assert home["item"] == HOME and home["consent"] == {"sig": "s-home", "by": "alice-sub", "at": "then"}
    assert board["consent"]["server"] is True
    data = _data()
    # What moved left the template's record; the checks' consent stayed.
    assert "apps" not in data and "user_apps" not in data
    assert data["consent"] == {"checks": {"lint": {"sig": "c", "by": "alice-sub", "at": "then"}}}
    assert data["slug"] == "ops-team" and data["version"] == "1.4.0"


def test_migration_twice(temp_db):
    _agent(data=_record_20())
    _again()
    _migrate()
    first = db_catalog_apps.list_for_agent(AGENT)
    _migrate()               # the flag stops it
    _again()
    _migrate()               # and without the flag nothing is left to move
    assert db_catalog_apps.list_for_agent(AGENT) == first


def test_the_move_keeps_an_item_whose_name_a_lone_app_holds(temp_db):
    """An agent whose move failed at a start, then a lone app of the same
    name, then the next start: the lone app's record stands, and the
    template's item stays in its record with its consent."""
    _agent(data=_record_20())
    db_catalog_apps.upsert(AGENT, "board", template="", entry="hiring-board", kind="agent", version="2.0.0",
                           item={"slug": "board", "title": "Theirs"}, consent={}, installed_by="ann-sub")
    _again()
    _migrate()
    board = db_catalog_apps.get(AGENT, "board")
    assert (board["template"], board["entry"], board["item"]["title"]) == ("", "hiring-board", "Theirs")
    assert db_catalog_apps.get(AGENT, "home")["template"] == "ops-team"
    data = _data()
    assert data["apps"] == [BOARD] and "user_apps" not in data
    assert set(data["consent"]["apps"]) == {"board"}


def test_migration_keeps_a_bad_item(temp_db):
    _agent(data=_record_20(user_apps=[dict(HOME), {"title": "no slug"}, "not an object"],
                           apps={"not": "a list"}))
    _again()
    _migrate()
    assert [r["slug"] for r in db_catalog_apps.list_for_agent(AGENT)] == ["home"]
    data = _data()
    # Only what moved left: the items it could not read stay, and so does a
    # list that is no list, and the consent of an app that did not move.
    assert data["user_apps"] == [{"title": "no slug"}, "not an object"]
    assert data["apps"] == {"not": "a list"}
    assert data["consent"]["apps"] == {"board": _record_20()["consent"]["apps"]["board"]}
    # An item left on purpose is no failure: the move is done.
    with get_conn() as conn:
        assert conn.execute("SELECT 1 FROM platform_settings WHERE key = %s", (FLAG,)).fetchone() is not None


def test_migration_one_agent_failing_moves_the_others(temp_db, monkeypatch):
    from storage.apps import schema
    _agent("cat-a", _record_20())
    _agent("cat-b", _record_20(slug="other"))
    _again()
    real = schema._move_template_apps

    def move(conn, agent, data, now):
        if agent == "cat-a":
            raise RuntimeError("boom")
        real(conn, agent, data, now)

    monkeypatch.setattr(schema, "_move_template_apps", move)
    _migrate()
    assert db_catalog_apps.list_for_agent("cat-a") == []
    assert "user_apps" in _data("cat-a")
    assert [r["template"] for r in db_catalog_apps.list_for_agent("cat-b")] == ["other", "other"]
    with get_conn() as conn:
        assert conn.execute("SELECT 1 FROM platform_settings WHERE key = %s", (FLAG,)).fetchone() is None
    # The next start, the fault gone, moves the agent that failed; the one
    # that moved is left as it is.
    monkeypatch.setattr(schema, "_move_template_apps", real)
    _migrate()
    assert sorted(r["slug"] for r in db_catalog_apps.list_for_agent("cat-a")) == ["board", "home"]
    assert "user_apps" not in _data("cat-a") and "apps" not in _data("cat-a")
    assert [r["template"] for r in db_catalog_apps.list_for_agent("cat-b")] == ["other", "other"]
    with get_conn() as conn:
        assert conn.execute("SELECT 1 FROM platform_settings WHERE key = %s", (FLAG,)).fetchone() is not None


def test_member_seed_after_migration(temp_db, monkeypatch):
    """A member who joins after the upgrade is queued their copy from the
    record, and a 2.0-shaped record left in place seeds nothing by itself."""
    from services.community import (
        community_agent_installer as inst,
        template_app_seeder as seeder,
    )
    _agent(data=_record_20())
    queued: list = []
    monkeypatch.setattr(seeder, "enqueue", lambda agent, sub, slug: queued.append((agent, sub, slug)) or True)
    with get_conn() as conn:
        conn.execute("UPDATE agents SET community_template = 'ops-team' WHERE slug = %s", (AGENT,))
        conn.commit()
    assert inst.on_user_added_to_agent(AGENT, "bob-sub", "viewer", seed_user_setup=False)["apps"] == 0
    assert queued == []
    _again()
    _migrate()
    assert inst.on_user_added_to_agent(AGENT, "bob-sub", "viewer", seed_user_setup=False)["apps"] == 1
    assert queued == [(AGENT, "bob-sub", "home")]


def test_an_agent_with_no_template_seeds_its_members_apps(temp_db, monkeypatch):
    """The attach hook seeds a member's catalog apps before its template
    guard: an app a manager added alone reaches an agent with no template."""
    from services.community import (
        community_agent_installer as inst,
        template_app_seeder as seeder,
    )
    _agent()
    db_catalog_apps.upsert(AGENT, "home", template="", entry="home-entry", kind="user", version="1.0.0",
                           item=dict(HOME), consent={}, installed_by="alice-sub")
    queued: list = []
    monkeypatch.setattr(seeder, "enqueue", lambda agent, sub, slug: queued.append(slug) or True)
    assert inst.on_user_added_to_agent(AGENT, "bob-sub", "viewer", seed_user_setup=False)["apps"] == 1
    assert queued == ["home"]
    # A role the app does not name gets none.
    db_catalog_apps.upsert(AGENT, "home", template="", entry="home-entry", kind="user", version="1.0.0",
                           item={**HOME, "roles": ["editor"]}, consent={}, installed_by="alice-sub")
    assert inst.on_user_added_to_agent(AGENT, "carol-sub", "viewer", seed_user_setup=False)["apps"] == 0


# ── the record ──────────────────────────────────────────────────────────────


def test_the_record_goes_with_its_agent(temp_db):
    from storage.agents import agent_store
    _agent()
    db_catalog_apps.upsert(AGENT, "home", template="t", entry="", kind="user", version="1",
                           item=dict(HOME), consent={}, installed_by="")
    agent_store.delete_agent(AGENT)
    assert db_catalog_apps.list_for_agent(AGENT) == []


def test_a_template_update_replaces_only_its_own_rows(temp_db):
    _agent()
    for slug, template in (("home", "ops-team"), ("old", "ops-team"), ("lone", "")):
        db_catalog_apps.upsert(AGENT, slug, template=template, entry="e" if not template else "", kind="agent",
                               version="1", item={"slug": slug}, consent={}, installed_by="")
    db_catalog_apps.replace_template_rows(AGENT, "ops-team", [
        {"slug": "home", "entry": "", "kind": "agent", "version": "2", "item": {"slug": "home"}, "consent": {}},
        {"slug": "lone", "entry": "", "kind": "agent", "version": "2", "item": {"slug": "lone"}, "consent": {}}])
    rows = {r["slug"]: r for r in db_catalog_apps.list_for_agent(AGENT)}
    assert set(rows) == {"home", "lone"}
    assert rows["home"]["version"] == "2"
    # A row another road holds is never taken over by a template.
    assert rows["lone"]["template"] == "" and rows["lone"]["version"] == "1"


def test_an_unknown_kind_is_refused(temp_db):
    _agent()
    with pytest.raises(ValueError):
        db_catalog_apps.upsert(AGENT, "x", template="", entry="e", kind="team", version="1",
                               item={}, consent={}, installed_by="")
    assert json.dumps(db_catalog_apps.list_for_agent(AGENT)) == "[]"


# ── an app entry of the catalog ─────────────────────────────────────────────


def _entry(root, slug: str = "hiring-board", *, kind: str = "agent", manifest: dict | None = None,
           entry: dict | None = None, blueprint: dict | None = None, server: bool = False):
    """An app entry's folder: entry.json, README.md and app/."""
    folder = root / "apps" / slug
    (folder / "app" / "client").mkdir(parents=True)
    (folder / "app" / "app.json").write_text(json.dumps(manifest or {"title": "Hiring board"}))
    if blueprint is not None:
        (folder / "app" / "blueprint.json").write_text(json.dumps(blueprint))
    if server:
        (folder / "app" / "server").mkdir()
        (folder / "app" / "server" / "index.ts").write_text(
            'Bun.serve({ port: Number(process.env.PORT), fetch: (req) => '
            'new URL(req.url).pathname === "/_handler/ping" && req.method === "POST" '
            '? new Response("ok") : new Response("", { status: 404 }) });\n')
    (folder / "app" / "client" / "index.html").write_text("<p>board</p>")
    (folder / "README.md").write_text("The hiring board.")
    (folder / "entry.json").write_text(json.dumps(
        entry if entry is not None else {"slug": slug, "version": "1.0.0", "kind": kind}))
    return folder


def test_an_entry_loads_with_the_signature_a_carried_copy_has(tmp_path):
    import shutil

    from services.community import community_agent_template_store as tpl
    entry = tpl.load_app_entry(_entry(tmp_path))
    assert (entry.slug, entry.version, entry.kind) == ("hiring-board", "1.0.0", "agent")
    assert entry.item.slug == "hiring-board" and entry.item.visibility == "agent"
    # The same app carried by a template signs the same: a consent binds one
    # signature whichever road the app takes.
    tdir = tmp_path / "tpl"
    shutil.copytree(tmp_path / "apps" / "hiring-board" / "app", tdir / "apps" / "hiring-board")
    from storage import catalog_schema
    schema = catalog_schema.load_schema(catalog_schema.TEMPLATE_SCHEMA)
    from services.community import template_sig
    document, problems = catalog_schema.template_document(tdir, schema, template_sig.read_file)
    assert not problems
    (carried,) = tpl._discover_apps(tdir, document)
    assert carried.sig == entry.item.sig and carried.tree_sha == entry.item.tree_sha


@pytest.mark.parametrize("entry, words", [
    ({"slug": "hiring-board", "version": "1.0.0"}, "kind"),
    ({"slug": "hiring-board", "version": "1.0.0", "kind": "team"}, "the kind is agent"),
    ({"slug": "other-board", "version": "1.0.0", "kind": "agent"}, "must be the folder's name"),
    ({"slug": "hiring-board", "version": "the first", "kind": "agent"}, "invalid release 'the first'"),
    ({"slug": "hiring-board", "version": "1.0.0", "kind": "agent", "description": "x" * 401},
     "the description is three or four short lines, at most 400 characters"),
])
def test_an_entry_says_what_is_wrong(tmp_path, entry, words):
    from services.community import community_agent_template_store as tpl
    with pytest.raises(tpl.TemplateValidationError, match=words):
        tpl.load_app_entry(_entry(tmp_path, entry=entry))


def test_an_entry_for_each_member_takes_a_member_apps_rules(tmp_path):
    from services.community import community_agent_template_store as tpl
    hooked = {"title": "Home", "handlers": {"on_inbound": ["x"]},
              "inbound": {"x": {"handler": "x", "scheme": "hmac-sha256", "secret": "s"}}}
    with pytest.raises(tpl.TemplateValidationError):
        tpl.load_app_entry(_entry(tmp_path, kind="user", manifest=hooked))
    assert tpl.load_app_entry(_entry(tmp_path / "b", kind="agent", manifest={"title": "Home"})).kind == "agent"


def test_a_schema_without_entries_refuses_every_entry(tmp_path):
    from storage import catalog_schema
    schema = catalog_schema.load_schema(catalog_schema.TEMPLATE_SCHEMA)
    older = {**schema, "$defs": {k: v for k, v in schema["$defs"].items() if k not in ("appEntry", "appEntryJson")}}
    document, _ = catalog_schema.app_entry_document(_entry(tmp_path), schema)
    assert catalog_schema.app_entry_problems(document, schema) == []
    assert catalog_schema.app_entry_problems(document, older) == ["App entries need the 2.1 schema."]


def test_a_registry_item_must_give_its_own_signature():
    from services.community import template_sig
    doc, bp = {"title": "Board"}, {"format": 1, "tasks": []}
    item = {"app_json": doc, "blueprint_json": bp, "tree_sha": "t", "sig": template_sig.template_app_sig(doc, bp, "t")}
    assert template_sig.registry_item_holds(item)
    assert not template_sig.registry_item_holds({**item, "app_json": {"title": "Board", "egress": ["x.example"]}})
    assert not template_sig.registry_item_holds({**item, "sig": ""})
    empty = {"app_json": doc, "blueprint_json": {}, "tree_sha": "t", "sig": template_sig.template_app_sig(doc, None, "t")}
    assert template_sig.registry_item_holds(empty)


# ── a manager adds an app alone ─────────────────────────────────────────────

client = TestClient(_app)
MANAGER = "mgr-sub"
EDITOR = "ed-sub"
OTHER = "other-sub"


@pytest.fixture
def _clean_overrides():
    yield
    _app.dependency_overrides.pop(get_current_user, None)


def _person(sub: str, role: str = "member", agent_role: str = "", **kw) -> UserContext:
    from storage import database as db
    db.upsert_user(sub, f"{sub}@test.com", sub.split("-")[0], role)
    if agent_role:
        db.add_user_agent(sub, AGENT, agent_role, assigned_by="test")
    return UserContext(sub=sub, email=f"{sub}@test.com", name=sub, role=role, agents=[AGENT] if agent_role else [],
                       agent_roles={AGENT: agent_role} if agent_role else {}, **kw)


def _as(user: UserContext) -> None:
    _app.dependency_overrides[get_current_user] = lambda: user


def _registry_item(folder) -> dict:
    """The registry's entry for an entry folder, as the generator writes it:
    the program's word from its entry files, the floor from ``entry.json``."""
    from services.apps import app_sandbox
    from services.community import community_agent_template_store as tpl
    loaded = tpl.load_app_entry(folder)
    doc = json.loads((folder / "app" / "app.json").read_text())
    item = {"slug": loaded.slug, "version": loaded.version, "kind": loaded.kind, "title": loaded.item.title,
            "app_json": doc, "blueprint_json": loaded.item.blueprint or None, "tree_sha": loaded.item.tree_sha,
            "sig": loaded.item.sig, "owner_approval": loaded.item.owner_approval,
            "has_server": bool(app_sandbox.server_entry(folder / "app")),
            "required_mcps": [{"name": n} for n in loaded.item.requires_mcps]}
    if loaded.platform_min_version:
        item["platform_min_version"] = loaded.platform_min_version
    return item


def _catalog(tmp_path, **kw):
    """An entry folder, its registry, and the two catalog reads patched."""
    import shutil
    folder = _entry(tmp_path / "src", **kw)
    item = _registry_item(folder)
    registry = {"agents": [], "apps": [item]}

    async def extract(slug):
        root = tmp_path / f"x{len(list(tmp_path.glob('x*')))}"
        shutil.copytree(folder.parent.parent, root)
        return root / "apps" / slug, None

    return item, (patch("services.community.community_agents_catalog.fetch_registry",
                        new=AsyncMock(return_value=registry)),
                  patch("services.community.community_agents_catalog.fetch_and_extract_entry", new=extract))


def _install(item, *, agent=AGENT, **over):
    body = {"entry": item["slug"], "sig": item["sig"], "kind": item["kind"], "approve": True, **over}
    return client.post(f"/v1/agents/{agent}/apps/from-community", json=body)


def test_install_needs_a_manager(temp_db, tmp_path, _clean_overrides):
    _agent()
    item, (reg, ext) = _catalog(tmp_path)
    with reg, ext:
        for who in (_person(EDITOR, "creator", "editor"), _person(OTHER, "admin" if False else "creator")):
            _as(who)
            r = _install(item)
            assert r.status_code == 403 and r.json()["detail"] == (
                "Only a manager of this agent adds, updates or removes a community app.")
        assert db_catalog_apps.get(AGENT, "hiring-board") is None
        _as(_person(EDITOR + "2", "member", "editor"))
        assert client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}").status_code == 403
        _as(_person(MANAGER, "member", "manager"))
        r = _install(item)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "seeded"
    record = db_catalog_apps.get(AGENT, "hiring-board")
    assert record["entry"] == "hiring-board" and record["template"] == "" and record["kind"] == "agent"
    assert record["consent"]["by"] == MANAGER and record["consent"]["sig"] == item["sig"]
    from storage import database as db
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    assert row and row["template_ref"] == "app:hiring-board:hiring-board" and db.app_actions_approved(row)


def test_session_never_consents(temp_db, tmp_path, _clean_overrides):
    """A bearer, a session token or an API key, never installs: the consent
    is a person's at the dashboard."""
    _agent()
    item, (reg, ext) = _catalog(tmp_path)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager", api_key_id="key-1"))
        assert _install(item).status_code in (401, 403)
    assert db_catalog_apps.get(AGENT, "hiring-board") is None


def test_kind_is_bound(temp_db, tmp_path, _clean_overrides):
    _agent()
    item, (reg, ext) = _catalog(tmp_path)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        r = _install(item, kind="user")
        assert r.status_code == 409 and r.json()["detail"] == "This app changed in the catalog. Open it again."
    # The registry says one kind and the folder another: refused too.
    item2, (reg2, ext2) = _catalog(tmp_path / "b", kind="user")
    item2 = {**item2, "kind": "agent"}
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"apps": [item2]})), ext2:
        r = _install(item2)
        assert r.status_code == 409, r.text
    assert db_catalog_apps.get(AGENT, "hiring-board") is None


def test_sig_is_bound(temp_db, tmp_path, _clean_overrides):
    _agent()
    item, (reg, ext) = _catalog(tmp_path)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item, sig="0" * 64).status_code == 409
    # The folder the tarball holds does not give the registry's signature.
    item2, (_reg, ext2) = _catalog(tmp_path / "b", manifest={"title": "Hiring board", "egress": ["x.example"]})
    forged = {**item2, "app_json": item["app_json"], "tree_sha": item["tree_sha"], "sig": item["sig"]}
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"apps": [forged]})), ext2:
        assert _install(forged).status_code == 409
    assert db_catalog_apps.get(AGENT, "hiring-board") is None


def test_a_newer_platforms_app_is_refused(temp_db, tmp_path, _clean_overrides):
    _agent()
    item, (_reg, ext) = _catalog(tmp_path)
    later = {**item, "platform_min_version": "99.0.0"}
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"apps": [later]})), ext:
        _as(_person(MANAGER, "member", "manager"))
        r = _install(later)
        assert r.status_code == 409 and r.json()["detail"] == "This app needs OtoDock 99.0.0."
        assert client.get("/v1/community/apps").json()["apps"][0]["platform_compat_ok"] is False
    assert db_catalog_apps.get(AGENT, "hiring-board") is None


def test_documents_are_proven(temp_db, tmp_path, _clean_overrides):
    """A card is drawn only from documents that give the entry's signature."""
    _agent()
    item, (_reg, ext) = _catalog(tmp_path)
    shown = {**item, "app_json": {"title": "Something else"}}
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"apps": [shown]})), ext:
        _as(_person(MANAGER, "member", "manager"))
        r = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}")
        assert r.status_code == 502 and "does not match" in r.json()["detail"]
        assert _install(shown).status_code == 502


def test_the_preview_names_the_agents_needs(temp_db, tmp_path, _clean_overrides):
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest={"title": "Hiring board", "requires": {"mcps": ["gmail-x"]}})
    from types import SimpleNamespace
    with reg, ext, patch("services.community.community_agents_catalog.mcp_plan",
                         new=AsyncMock(return_value=[{"name": "gmail-x", "needs_request": True}])) as plan, \
            patch("services.mcp.mcp_registry.get_manifest",
                  side_effect=lambda n: SimpleNamespace(label="Gmail") if n == "gmail-x" else None):
        _as(_person(MANAGER, "member", "manager"))
        r = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kind"] == "agent" and body["sig"] == item["sig"] and body["mode_ok"] and body["slug_free"]
    assert body["consent_scope"] == "own" and body["required_mcps"][0]["name"] == "gmail-x"
    # The tool by the name a person reads for it, from its installed manifest.
    assert body["row"]["requires_status"]["mcps"] == [{"name": "gmail-x", "label": "Gmail", "assigned": False}]
    assert plan.call_args.args[1] == AGENT


def test_a_tool_the_install_does_not_have_reads_by_its_catalog_name(temp_db, tmp_path, _clean_overrides):
    """A tool installed nowhere has no manifest: the dialog's row takes the
    name the tool list already has from the catalog (``mcp_plan``)."""
    _agent()
    _item, (reg, ext) = _catalog(tmp_path, manifest={"title": "Board", "requires": {"mcps": ["github-mcp"]}})
    with reg, ext, patch("services.community.community_agents_catalog.mcp_plan",
                         new=AsyncMock(return_value=[{"name": "github-mcp", "label": "GitHub",
                                                      "needs_request": True}])), \
            patch("services.mcp.mcp_registry.get_manifest", return_value=None):
        _as(_person(MANAGER, "member", "manager"))
        r = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}")
    assert r.status_code == 200, r.text
    assert r.json()["row"]["requires_status"]["mcps"] == [{"name": "github-mcp", "label": "GitHub", "assigned": False}]


def test_the_preview_says_whether_the_person_gets_a_copy(temp_db, tmp_path, _clean_overrides):
    """An admin who is no member of the agent gets no copy of an app for
    each member, so the dialog offers that admin no box of their own."""
    _agent()
    _item, (reg, ext) = _catalog(tmp_path, kind="user")
    with reg, ext:
        for who, own in ((_person("ann-sub", "admin"), False), (_person(MANAGER, "member", "manager"), True)):
            _as(who)
            r = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}")
            assert r.status_code == 200 and r.json()["own_copy"] is own, (who.sub, r.text)
            # The dialog names the agent, never by its slug.
            assert r.json()["agent_name"] == "Cat-Agent"


def test_first_copy_refused_leaves_no_record(temp_db, tmp_path, _clean_overrides):
    from services.apps import app_deploy
    from services.community import template_app_seeder as seeder
    _agent()
    item, (reg, ext) = _catalog(tmp_path)
    with reg, ext, patch.object(seeder, "seed_shared_copy", new=AsyncMock(return_value=("failed", "refused"))):
        _as(_person(MANAGER, "member", "manager"))
        r = _install(item)
    assert r.status_code == 200 and r.json()["status"] == "failed"
    assert db_catalog_apps.get(AGENT, "hiring-board") is None
    assert not seeder.seed_source_dir(AGENT, "hiring-board", "agent").exists()
    assert app_deploy is not None


def test_consent_reach_manager_and_admin(temp_db, tmp_path, _clean_overrides):
    """A manager's consent covers the team's copy and their own; another
    member's copy of an app for each member waits for that member, unless
    an admin approved it for everyone."""
    from services.community import template_app_seeder as seeder
    from storage import database as db
    manifest = {"title": "Board", "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}]}
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=manifest)
    bob = _person("bob-sub", "member", "viewer")
    with reg, ext, patch.object(seeder, "enqueue", return_value=True) as queued:
        _as(_person(MANAGER, "member", "manager"))
        r = _install(item)
    assert r.status_code == 200 and r.json()["status"] == "seeded", r.text
    assert ("cat-agent", "bob-sub", "hiring-board") in [c.args for c in queued.call_args_list]
    status, why = asyncio_run(seeder.seed_user_copy(AGENT, bob.sub, "hiring-board"))
    assert status == "pending" and "approve" in why
    row = db.get_app_by_slug(AGENT, "bob", "hiring-board")
    assert row is not None and not db.app_actions_approved(row)


ME = {"title": "Board", "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}]}


def test_a_consent_that_recorded_no_reach_counts_while_its_person_may_approve(temp_db, tmp_path,
                                                                              _clean_overrides):
    """A consent given before its reach was recorded keeps the line it had:
    once its person lost the role, it approves no copy."""
    from services.community import template_app_seeder as seeder
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=ME)
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person("ann-sub", "admin", "manager"))
        assert _install(item).json()["status"] == "seeded"
    _person("carl-sub", "member", "viewer")
    with get_conn() as conn:     # no longer an admin, and no longer on the agent
        conn.execute("UPDATE catalog_apps SET consent = consent - 'reach' WHERE slug = 'hiring-board'")
        conn.execute("UPDATE users SET role = 'member' WHERE sub = 'ann-sub'")
        conn.execute("DELETE FROM user_agents WHERE sub = 'ann-sub'")
        conn.commit()
    status, why = asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))
    assert status == "pending" and "may no longer approve" in why


def test_an_admins_consent_keeps_covering_every_copy_after_the_admin_left(temp_db, tmp_path, _clean_overrides):
    """A consent records the copies it reaches when it is given: an admin's
    every copy, also once the admin is gone. A new member's own copy then
    arrives approved, with no role recorded."""
    from services.community import template_app_seeder as seeder
    from storage import database as db
    from storage.identity import db_users
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=ME)
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person("ann-sub", "admin", "manager"))
        assert _install(item).json()["status"] == "seeded"
    assert db_catalog_apps.get(AGENT, "hiring-board")["consent"]["reach"] == "everyone"
    db_users.delete_user("ann-sub")
    _person("carl-sub", "member", "viewer")
    assert asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))[0] == "seeded"
    row = db.get_app_by_slug(AGENT, "carl", "hiring-board")
    assert db.app_actions_approved(row) and (row["approved_by"], row["approved_role"]) == ("ann-sub", "")


def _stored(kind: str = "user"):
    from services.community import template_app_seeder as seeder
    return seeder.seed_source_dir(AGENT, "hiring-board", kind)


def _with_a_button(folder) -> None:
    doc = json.loads((folder / "app.json").read_text())
    if all(a.get("id") != "extra" for a in doc.get("actions", [])):
        doc["actions"] = [*doc.get("actions", []), {"id": "extra", "label": "Extra", "type": "platform",
                                                    "method": "viewer.me"}]
    (folder / "app.json").write_text(json.dumps(doc))


def _written_during_import(stored):
    """The stored copy written while a copy is made."""
    from services.apps import app_blueprints
    real = app_blueprints.import_folder

    async def importing(*args, **kw):
        (stored / "client" / "index.html").write_text("<p>other</p>")
        _with_a_button(stored)
        return await real(*args, **kw)
    return patch.object(app_blueprints, "import_folder", new=importing)


def _written_after_its_check(write, fire_on: int = 1):
    """The stored copy written once, right after a copy's check: at the check's call number ``fire_on``."""
    from services.community import template_app_seeder as seeder
    real, calls = seeder.copy_matches, []

    def matches(item, folder):
        out = real(item, folder)
        calls.append(1)
        if len(calls) == fire_on:
            write()
        return out
    return patch.object(seeder, "copy_matches", new=matches)


def _other_version(folder, blueprint: bool = True):
    """A page, a button and a blueprint other than the consent names."""
    def write():
        (folder / "client" / "index.html").write_text("<p>other</p>")
        _with_a_button(folder)
        if blueprint:
            (folder / "blueprint.json").write_text(json.dumps(
                {"tasks": [{"slug": "other", "prompt": "x"}], "triggers": [{"slug": "other"}]}))
    return write


def _live_holds(row: dict, item: dict, html: str = "<p>board</p>", actions: list | None = None) -> None:
    from services.apps import releases
    from storage import database as db
    live = releases.app_release_dir(row) / str(releases.current_number(row))
    assert db.app_actions_approved(row) and not row.get("pending_release"), row
    assert (live / "client" / "index.html").read_text() == html
    assert releases.code_sha(live) == item["tree_sha"]
    assert json.loads(row["actions"]) == (actions if actions is not None else ME["actions"])


def _member_board(tmp_path) -> dict:
    from services.community import template_app_seeder as seeder
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=ME)
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person("ann-sub", "admin", "manager"))
        assert _install(item).json()["status"] == "seeded"
    _person("carl-sub", "member", "viewer")
    return item


def test_a_new_members_copy_is_the_version_its_consent_names(temp_db, tmp_path, _clean_overrides):
    """A member's copy approved under a consent holds the files of the
    version that consent names."""
    from services.community import template_app_seeder as seeder
    from storage import database as db
    item = _member_board(tmp_path)
    with _written_during_import(_stored()):
        status, _why = asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))
    assert status == "seeded"
    _live_holds(db.get_app_by_slug(AGENT, "carl", "hiring-board"), item)


def test_a_members_copy_is_judged_on_the_files_it_takes(temp_db, tmp_path, _clean_overrides):
    """A member's copy approved under a consent is judged on the files the
    import takes, not on the stored copy as it reads at another moment."""
    from services.community import template_app_seeder as seeder
    from services.infra import safe_fs
    from storage import database as db
    _member_board(tmp_path)
    page = _stored() / "client" / "index.html"
    original = page.read_bytes()
    real = safe_fs.copy_file_beneath

    def copying(src_root, src_rel, *args, **kw):
        if "config/community" in f"{src_root}/{src_rel}" and src_rel.endswith("client/index.html"):
            page.write_text("<p>other</p>")
            try:
                return real(src_root, src_rel, *args, **kw)
            finally:
                page.write_bytes(original)
        return real(src_root, src_rel, *args, **kw)

    with patch.object(safe_fs, "copy_file_beneath", new=copying):
        status, why = asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))
    assert (status, why) == ("pending", seeder.COPY_CHANGED)
    assert not db.app_actions_approved(db.get_app_by_slug(AGENT, "carl", "hiring-board"))


def test_a_members_copy_seeds_the_tasks_and_triggers_its_consent_names(temp_db, tmp_path, _clean_overrides):
    """The tasks and triggers a member's copy seeds are those of the version
    its consent names, whatever the stored copy holds after it is read."""
    from services.apps import app_blueprints
    from services.community import template_app_seeder as seeder
    from storage import database as db
    item = _member_board(tmp_path)
    seen: dict = {}
    real_import = app_blueprints.import_folder

    async def importing(*args, **kw):
        seen.update(tasks=kw.get("tasks") or [], triggers=kw.get("triggers") or [])
        return await real_import(*args, **kw)

    with _written_after_its_check(_other_version(_stored())), \
            patch.object(app_blueprints, "import_folder", new=importing):
        assert asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))[0] == "seeded"
    assert not [t for t in seen["tasks"] + seen["triggers"] if t.get("slug") == "other"], seen
    _live_holds(db.get_app_by_slug(AGENT, "carl", "hiring-board"), item)


def test_a_stored_copy_that_differs_from_its_consent_waits_on_the_card(temp_db, tmp_path, _clean_overrides):
    from services.community import template_app_seeder as seeder
    from storage import database as db
    _member_board(tmp_path)
    (_stored() / "client" / "index.html").write_text("<p>other</p>")
    status, why = asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))
    assert (status, why) == ("pending", seeder.COPY_CHANGED)
    assert not db.app_actions_approved(db.get_app_by_slug(AGENT, "carl", "hiring-board"))


def test_a_restored_copy_is_the_version_its_consent_names(temp_db, tmp_path, _clean_overrides):
    from services.community import template_app_seeder as seeder
    from storage import database as db
    item = _member_board(tmp_path)
    assert asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))[0] == "seeded"
    row = db.get_app_by_slug(AGENT, "carl", "hiring-board")
    db.set_template_state(row["id"], "opted_out", hidden=True)
    with _written_during_import(_stored()):
        asyncio_run(seeder.restore(db.get_app_by_slug(AGENT, "carl", "hiring-board")))
    _live_holds(db.get_app_by_slug(AGENT, "carl", "hiring-board"), item)
    db.set_template_state(db.get_app_by_slug(AGENT, "carl", "hiring-board")["id"], "opted_out", hidden=True)
    (_stored() / "client" / "index.html").write_text("<p>board</p>")
    (_stored() / "app.json").write_text(json.dumps(ME))
    with _written_after_its_check(_other_version(_stored())):
        asyncio_run(seeder.restore(db.get_app_by_slug(AGENT, "carl", "hiring-board")))
    _live_holds(db.get_app_by_slug(AGENT, "carl", "hiring-board"), item)


def test_a_teams_copy_brought_back_is_the_version_its_consent_names(temp_db, tmp_path, _clean_overrides):
    import shutil

    from services.community import template_app_seeder as seeder
    from storage import database as db
    from storage.apps import db_apps
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=ME)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).json()["status"] == "seeded"
    db_apps.delete_app(db.get_app_by_slug(AGENT, "", "hiring-board")["id"])
    shutil.rmtree(config.get_agent_dir(AGENT) / "workspace" / "apps" / "hiring-board")
    with _written_after_its_check(_other_version(_stored("agent"), blueprint=False)), \
            _written_during_import(_stored("agent")):
        status, _detail = asyncio_run(seeder.heal_shared_copy(AGENT, "hiring-board"))
    assert status == "seeded"
    _live_holds(db.get_app_by_slug(AGENT, "", "hiring-board"), item)


def test_a_stored_copy_that_grows_while_it_is_copied_is_not_taken(temp_db, tmp_path, _clean_overrides,
                                                                  monkeypatch, caplog):
    """The private copy counts what it copies against the app's size limit,
    and the log says why no copy was taken."""
    from services.apps import releases
    from services.community import template_app_seeder as seeder
    from services.infra import safe_fs
    _member_board(tmp_path)
    item = seeder.item_of(db_catalog_apps.get(AGENT, "hiring-board"))
    walked = sum(f.stat().st_size for f in _stored().rglob("*") if f.is_file())
    monkeypatch.setattr(releases, "MAX_RELEASE_BYTES", walked + 100)
    page = _stored() / "client" / "index.html"
    real = safe_fs.copy_file_beneath

    def copying(src_root, src_rel, *args, **kw):
        if src_rel.endswith("client/index.html"):
            page.write_text("<p>board</p>" + " " * 1000)
        return real(src_root, src_rel, *args, **kw)

    with patch.object(safe_fs, "copy_file_beneath", new=copying), caplog.at_level("WARNING"):
        assert seeder.matched_copy(item, _stored()) is None
    assert "larger than an app may be" in caplog.text


def test_every_copy_taken_for_an_import_is_removed(temp_db, tmp_path, _clean_overrides, monkeypatch):
    """The private copies go on every road, a failed import too."""
    import tempfile

    from services.apps import app_blueprints
    from services.community import template_app_seeder as seeder
    _member_board(tmp_path)
    own = tmp_path / "tmp"
    own.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(own))
    with patch.object(app_blueprints, "import_folder", new=AsyncMock(side_effect=RuntimeError("no room"))), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        assert asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))[0] == "failed"
    assert list(own.iterdir()) == []
    assert asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))[0] == "seeded"
    assert list(own.iterdir()) == []
    # The consent's read raising drops the copy too, at the seed and at the restore.
    from storage import database as db
    _person("dee-sub", "member", "viewer")
    with patch.object(seeder, "admits", side_effect=RuntimeError("no database")), pytest.raises(RuntimeError):
        asyncio_run(seeder.seed_user_copy(AGENT, "dee-sub", "hiring-board"))
    assert list(own.iterdir()) == []
    row = db.get_app_by_slug(AGENT, "carl", "hiring-board")
    db.set_template_state(row["id"], "opted_out", hidden=True)
    with patch.object(seeder, "admits", side_effect=RuntimeError("no database")), pytest.raises(RuntimeError):
        asyncio_run(seeder.restore(db.get_app_by_slug(AGENT, "carl", "hiring-board")))
    assert list(own.iterdir()) == []


def test_a_consent_with_its_reach_judges_a_copys_targets_alone_once_its_person_lost_the_role(
        temp_db, tmp_path, _clean_overrides):
    """A consent that holds the reach it was given with covers a new
    member's copy whoever its person is now: a demoted admin's as a removed
    admin's, the copy's targets judged alone, as a press judges them."""
    from services.apps import manifest
    from services.community import template_app_seeder as seeder
    from storage import database as db
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=ME)
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person("ann-sub", "admin", "manager"))
        assert _install(item).json()["status"] == "seeded"
    with get_conn() as conn:     # still on the install, no longer an admin nor on the agent
        conn.execute("UPDATE users SET role = 'member' WHERE sub = 'ann-sub'")
        conn.execute("DELETE FROM user_agents WHERE sub = 'ann-sub'")
        conn.commit()
    _person("carl-sub", "member", "viewer")
    judged: list = []
    real = manifest._manifest_target_error

    def spy(row, u):
        judged.append(u)
        return real(row, u)
    with patch.object(manifest, "_manifest_target_error", spy):
        assert asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))[0] == "seeded"
    assert judged == [None]
    row = db.get_app_by_slug(AGENT, "carl", "hiring-board")
    assert db.app_actions_approved(row) and (row["approved_by"], row["approved_role"]) == ("ann-sub", "")


def test_a_managers_consent_keeps_the_team_copy_and_their_own_after_they_left(temp_db, tmp_path,
                                                                             _clean_overrides):
    """A manager's consent reaches the team's copy and their own, also once
    they left the agent, and never another member's own copy; a consent
    whose person could approve no team app reaches their own copy alone."""
    from services.community import template_app_seeder as seeder
    from storage import database as db
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=ME)
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).json()["status"] == "seeded"
    record = db_catalog_apps.get(AGENT, "hiring-board")
    entry = record["consent"]
    assert entry["reach"] == "team"
    db.set_user_agents(MANAGER, [], "test")
    _person("dee-sub", "member", "viewer")
    status, why = asyncio_run(seeder.seed_user_copy(AGENT, "dee-sub", "hiring-board"))
    assert status == "pending" and why == "the person who consented could not approve this copy"
    team = seeder.item_of({**record, "kind": "agent"})
    assert seeder.admits(team, entry, AGENT, "", None) == (MANAGER, "")
    mine = seeder.item_of(record)
    assert seeder.admits(mine, entry, AGENT, "mgr", MANAGER) == (MANAGER, "")
    own = {**entry, "reach": "own"}
    assert seeder.admits(team, own, AGENT, "", None)[0] == ""
    assert seeder.admits(mine, own, AGENT, "mgr", MANAGER) == (MANAGER, "")
    assert seeder.admits(mine, own, AGENT, "dee", "dee-sub")[0] == ""


def test_remove_ends_the_consent(temp_db, tmp_path, _clean_overrides):
    from services.community import template_app_seeder as seeder
    from storage import database as db
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user")
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).json()["status"] == "seeded"
    _as(_person(EDITOR, "member", "editor"))
    r = client.delete(f"/v1/agents/{AGENT}/apps/from-community/hiring-board")
    assert r.status_code == 403
    assert r.json()["detail"] == "Only a manager of this agent adds, updates or removes a community app."
    _as(_person(MANAGER, "member", "manager"))
    r = client.delete(f"/v1/agents/{AGENT}/apps/from-community/hiring-board")
    assert r.status_code == 200 and r.json()["copies"] == 1
    assert db_catalog_apps.get(AGENT, "hiring-board") is None
    assert not seeder.seed_source_dir(AGENT, "hiring-board", "user").exists()
    row = db.get_app_by_slug(AGENT, "mgr", "hiring-board")
    assert row is not None and row["template_ref"] == "" and row["follows"] == ""
    # No further member gets one.
    _person("dan-sub", "member", "viewer")
    assert seeder.member_records(db_catalog_apps.list_for_agent(AGENT), "viewer") == []
    # A template's app is the template's.
    db_catalog_apps.upsert(AGENT, "home", template="ops-team", entry="", kind="user", version="1",
                           item=dict(HOME), consent={}, installed_by="")
    r = client.delete(f"/v1/agents/{AGENT}/apps/from-community/home")
    assert r.status_code == 409 and r.json()["detail"] == "This app came with the agent's template."


def test_a_removal_keeps_a_copys_link_to_another_agents_app(temp_db, tmp_path, _clean_overrides):
    """The removal clears the catalog's mark, never a link the copy's people
    made to another agent's app."""
    from storage import database as db
    _agent()
    item, (reg, ext) = _catalog(tmp_path)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).json()["status"] == "seeded"
    link = json.dumps({"agent": "other-agent", "app": "board", "release": 3})
    with get_conn() as conn:
        conn.execute("UPDATE pinned_apps SET follows = %s WHERE agent = %s AND slug = 'hiring-board'", (link, AGENT))
        conn.commit()
    assert client.delete(f"/v1/agents/{AGENT}/apps/from-community/hiring-board").status_code == 200
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    assert row["template_ref"] == "" and row["follows"] == link


def test_the_store_lists_entries_and_who_holds_them(temp_db, tmp_path, _clean_overrides):
    _agent()
    item, (reg, ext) = _catalog(tmp_path)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).status_code == 200
        r = client.get("/v1/community/apps")
        assert r.status_code == 200, r.text
        (listed,) = r.json()["apps"]
        assert listed["slug"] == "hiring-board" and listed["installed"][0]["agent_slug"] == AGENT
        assert listed["installed"][0]["agent_name"] == AGENT.title()
        assert listed["installed"][0]["can_remove"] is True and listed["installed"][0]["update_available"] is False
        assert listed["installed"][0]["can_update"] is True
        _as(_person("vic-sub", "member"))
        assert client.get("/v1/community/apps").status_code == 403


def test_an_admins_consent_covers_every_members_copy(temp_db, tmp_path, _clean_overrides):
    from services.community import template_app_seeder as seeder
    from storage import database as db
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=ME)
    _person("bob-sub", "member", "viewer")
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person("ann-sub", "admin", "manager"))
        r = _install(item)
        assert r.status_code == 200 and r.json()["status"] == "seeded", r.text
    assert asyncio_run(seeder.seed_user_copy(AGENT, "bob-sub", "hiring-board"))[0] == "seeded"
    assert db.app_actions_approved(db.get_app_by_slug(AGENT, "bob", "hiring-board"))


def test_a_lone_apps_copies_carry_its_mark(temp_db, tmp_path, _clean_overrides):
    """A copy of an app a manager added alone is a seeded copy like a
    template's: a membership removal pauses its triggers and hides it."""
    from services.community import template_app_seeder as seeder
    from storage import database as db
    from storage.automation import trigger_store
    manifest = {"title": "Board", "handlers": {"on_trigger": ["ping"]},
                "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}]}
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=manifest, server=True,
                                blueprint={"format": 1, "triggers": [
                                    {"slug": "ping", "handler": "ping", "description": "Ping"}]})
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person(MANAGER, "member", "manager"))
        r = _install(item)
        assert r.status_code == 200 and r.json()["status"] != "failed", r.text
    row = db.get_app_by_slug(AGENT, "mgr", "hiring-board")
    assert row is not None, r.json()
    assert row["template_ref"] == "app:hiring-board:hiring-board" and row["from_template"] == "app:hiring-board"
    (trig,) = trigger_store.list_triggers_for_app(row["id"])
    assert trig["community_template"] == "app:hiring-board" and trig["enabled"]
    assert asyncio_run(seeder.on_user_removed(AGENT, MANAGER)) == 1
    (trig,) = trigger_store.list_triggers_for_app(row["id"])
    assert not trig["enabled"] and trig["last_error"] == seeder.REMOVED_MARK
    assert db.get_app_by_slug(AGENT, "mgr", "hiring-board")["template_state"] == "removed"


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)


def test_the_card_names_the_agent_a_binding_reaches_to_who_may_see_it(temp_db):
    from services.apps import binding_target
    _agent()
    row = {"agent": AGENT, "bindings": json.dumps([{"name": "money", "agent": "finance", "app": "board"}])}
    assert binding_target.reached(row, lambda a: True) == {"money": "finance"}
    assert binding_target.reached(row, lambda a: False) == {}
    assert binding_target.reached({"agent": AGENT, "bindings": ""}, lambda a: True) == {}


def test_the_tools_notice_names_the_app_and_the_agent(temp_db, monkeypatch):
    from services.community import mcp_request_notices as notices
    from services.notifications import notification_manager
    from storage.mcp import mcp_request_store
    rows = [{"mcp_name": "gmail-x", "reason": "", "requested_by_name": "Mia", "requested_by_email": "m@x"}]
    monkeypatch.setattr(mcp_request_store, "list_requests_by_batch", lambda batch: rows)
    monkeypatch.setattr(notices, "_list_admin_subs", lambda: ["admin-1"])
    sent: list = []

    async def fire(**kw):
        sent.append(kw)

    monkeypatch.setattr(notification_manager, "fire_notification", fire)

    async def _registry():
        return {"mcps": []}
    from services.community import community_catalog
    monkeypatch.setattr(community_catalog, "fetch_registry", _registry)
    asyncio_run(notices.notify_batch_created("b1", "mgr", AGENT, "", app_title="Hiring board"))
    assert sent[0]["title"] == "Community app install: 1 MCP needs approval"
    assert "Mia wants to add the community app Hiring board to cat-agent. 1 tool needs an admin:" in sent[0]["body"]


def test_the_pictures_cache_holds_a_bound(monkeypatch):
    """Every fetch meets the suite's catalog client, which answers as an
    install with no network."""
    from services.community import community_agents_catalog as cat

    monkeypatch.setattr(cat, "_picture_cache", {})
    for n in range(cat._PICTURE_CACHE_MAX + 20):
        assert asyncio_run(cat.fetch_picture("", f"app-{n}")) is None
    assert len(cat._picture_cache) == cat._PICTURE_CACHE_MAX
    assert "apps/app-0/picture.png" not in cat._picture_cache
    assert cat.picture_path("", "board") == "apps/board/picture.png"
    assert cat.picture_path("tpl", "board") == "tpl/pictures/board.png"
    assert cat.picture_path("tpl", "../x") is None and cat.picture_path("", "a/b") is None


def test_the_entry_picture_is_for_the_stores_readers(temp_db, _clean_overrides):
    with patch("services.community.community_agents_catalog.fetch_picture",
               new=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nxx")):
        _as(_person("vic-sub", "member"))
        assert client.get("/v1/community/apps/board/picture.png").status_code == 403
        _agent()
        _as(_person(MANAGER, "member", "manager"))
        r = client.get("/v1/community/apps/board/picture.png")
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"


def test_a_manifest_that_is_a_list_is_a_sentence_not_an_error(tmp_path):
    from fastapi import HTTPException

    from services.community import catalog_apps, mcp_install_rules, skills_installer
    from services.community.community_agent_template_store import AppItem
    (tmp_path / "manifest.json").write_text("[1, 2]")
    with pytest.raises(HTTPException) as caught:
        mcp_install_rules._check_incoming_tree(tmp_path)
    assert caught.value.status_code == 400 and caught.value.detail == "manifest.json must hold an object"
    with pytest.raises(HTTPException) as caught:
        asyncio_run(skills_installer.install_skill_package_from_extracted(tmp_path))
    assert caught.value.status_code == 400 and caught.value.detail == (
        "The skill package's manifest.json must hold a JSON object.")
    # A copy whose app.json became a list reads as an edited copy.
    from services.apps import releases
    from services.community import template_sig
    (tmp_path / "manifest.json").unlink()
    (tmp_path / "app.json").write_text("[1]")
    (tmp_path / "client").mkdir()
    (tmp_path / "client" / "index.html").write_text("x")
    tree = template_sig.tree_sha(tmp_path, [rel for rel, _ in releases.walk_tree(tmp_path)])
    old = AppItem(slug="a", dir=None, tree_sha=tree, app_json_sha="x")
    assert catalog_apps._tree_unchanged(tmp_path, old, {"actions": []}) is False


def test_the_service_holds_the_manager_rule_too(temp_db, tmp_path):
    """The service refuses a person who does not manage the agent, whoever
    calls it."""
    from services.community import catalog_apps
    _agent()
    item, (_reg, ext) = _catalog(tmp_path)
    with ext, pytest.raises(catalog_apps.CatalogAppRefused) as refused:
        asyncio_run(catalog_apps.install_entry(
            {"apps": [item]}, item["slug"], agent=AGENT, sig=item["sig"], kind=item["kind"], approve=True,
            approve_server=False, u=_person(EDITOR, "creator", "editor")))
    assert refused.value.status == 403 and db_catalog_apps.get(AGENT, "hiring-board") is None


def test_a_registry_that_moved_ahead_of_its_tarball_is_refused(temp_db, tmp_path, _clean_overrides):
    """The dialog's signature and kind are checked against the registry
    before the fetch: a tarball that still holds the version the dialog
    showed never installs once the registry names another."""
    _agent()
    shown, (_reg, ext) = _catalog(tmp_path)
    newer, _ = _catalog(tmp_path / "newer", manifest={"title": "Hiring board", "egress": ["x.example"]})
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"apps": [newer]})), ext:
        _as(_person(MANAGER, "member", "manager"))
        r = _install(shown)
        assert r.status_code == 409, r.text
    # The registry says another kind than the dialog showed, the folder the same as the dialog.
    other_kind = {**shown, "kind": "user"}
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"apps": [other_kind]})), ext:
        assert _install(shown).status_code == 409
    assert db_catalog_apps.get(AGENT, "hiring-board") is None


def test_a_copy_that_acts_as_its_owner_waits_for_its_owner(temp_db, tmp_path, _clean_overrides):
    """Even an admin's consent never approves another member's copy of an
    app whose buttons act as their owner."""
    from services.community import template_app_seeder as seeder
    from storage import database as db
    manifest = {"title": "Board", "actions": [{"id": "go", "label": "Go", "type": "fire_task", "task": "report"}]}
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=manifest,
                                blueprint={"format": 1, "tasks": [{"slug": "report", "description": "R",
                                                                   "prompt": "do it"}]})
    assert item["owner_approval"] is True
    _person("bob-sub", "member", "viewer")
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person("ann-sub", "admin", "manager"))
        r = _install(item)
        assert r.status_code == 200 and r.json()["status"] == "seeded", r.text
    status, why = asyncio_run(seeder.seed_user_copy(AGENT, "bob-sub", "hiring-board"))
    assert status == "pending" and "the owner approves" in why
    assert not db.app_actions_approved(db.get_app_by_slug(AGENT, "bob", "hiring-board"))


CALLS = {"title": "Board", "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}],
         "bindings": [{"name": "crm", "agent": "sales", "app": "leads"}]}


def _board_with_calls(tmp_path, kind: str = "user") -> dict:
    from services.community import template_app_seeder as seeder
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind=kind, manifest=CALLS)
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person("ann-sub", "admin", "manager"))
        r = _install(item)
        assert r.status_code == 200 and r.json()["status"] == "seeded", r.text
    return item


def test_a_members_copy_of_an_app_that_calls_other_apps_waits_for_that_member(temp_db, tmp_path, _clean_overrides):
    """Under an admin's yes too; the member's own approval takes it live."""
    from services.apps import releases
    from services.community import template_app_seeder as seeder
    from storage import database as db
    item = _board_with_calls(tmp_path)
    assert item["owner_approval"] is True
    _person("carl-sub", "member", "viewer")
    status, why = asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))
    assert status == "pending" and "the owner approves" in why
    row = db.get_app_by_slug(AGENT, "carl", "hiring-board")
    assert not db.app_actions_approved(row)
    _as(_person("carl-sub", "member", "viewer"))
    r = client.post(f"/v1/apps/{row['id']}/deploy/approve")
    assert r.status_code == 200, r.text
    row = db.get_app_by_slug(AGENT, "carl", "hiring-board")
    assert db.app_actions_approved(row) and releases.current_number(row) >= 1


def test_a_teams_app_that_calls_other_apps_takes_the_consent_as_before(temp_db, tmp_path, _clean_overrides):
    from storage import database as db
    item = _board_with_calls(tmp_path, kind="agent")
    assert item["owner_approval"] is False
    assert db.app_actions_approved(db.get_app_by_slug(AGENT, "", "hiring-board"))


def test_a_record_written_before_reads_the_copys_own_manifest(temp_db, tmp_path, _clean_overrides, monkeypatch):
    """A copy approved under the record's older mark stays approved; a
    member who joins later waits for their own approval."""
    from services.community import template_app_seeder as seeder, template_sig
    from storage import database as db
    monkeypatch.setattr(template_sig, "OWNER_BLOCKS", ("handlers", "steps", "inbound", "secrets"))
    _board_with_calls(tmp_path)
    _person("carl-sub", "member", "viewer")
    assert asyncio_run(seeder.seed_user_copy(AGENT, "carl-sub", "hiring-board"))[0] == "seeded"
    assert db_catalog_apps.get(AGENT, "hiring-board")["item"]["owner_approval"] is False
    monkeypatch.undo()
    assert db.app_actions_approved(db.get_app_by_slug(AGENT, "carl", "hiring-board"))
    _person("dee-sub", "member", "viewer")
    status, why = asyncio_run(seeder.seed_user_copy(AGENT, "dee-sub", "hiring-board"))
    assert status == "pending" and "the owner approves" in why
    assert not db.app_actions_approved(db.get_app_by_slug(AGENT, "dee", "hiring-board"))


def test_a_restore_over_a_record_written_before_waits_for_its_owner(
        temp_db, tmp_path, _clean_overrides, monkeypatch):
    """The restore reads the copy's own manifest too: a copy that waits for
    its member, hidden and brought back under a record whose mark was
    written under the older list, still waits."""
    from services.community import template_app_seeder as seeder, template_sig
    from storage import database as db
    monkeypatch.setattr(template_sig, "OWNER_BLOCKS", ("handlers", "steps", "inbound", "secrets"))
    _board_with_calls(tmp_path)
    assert db_catalog_apps.get(AGENT, "hiring-board")["item"]["owner_approval"] is False
    monkeypatch.undo()
    _person("dee-sub", "member", "viewer")
    status, why = asyncio_run(seeder.seed_user_copy(AGENT, "dee-sub", "hiring-board"))
    assert status == "pending" and "the owner approves" in why
    row = db.get_app_by_slug(AGENT, "dee", "hiring-board")
    db.set_template_state(row["id"], "opted_out", hidden=True)
    asyncio_run(seeder.restore(db.get_app_by_slug(AGENT, "dee", "hiring-board")))
    assert not db.app_actions_approved(db.get_app_by_slug(AGENT, "dee", "hiring-board"))


def test_the_reach_a_check_lets_a_manager_give(temp_db, _clean_overrides, monkeypatch):
    """A manager of the agent reaches every copy over a checked version;
    an editor, a capped dialog and a person with no seat do not; an
    admin's reach stays the admin's; a person with no standing keeps their
    own, capped or not."""
    from services.community import catalog_apps as ca
    _agent()
    _person(MANAGER, "member", "manager")
    _person(EDITOR, "creator", "editor")
    _person("ann-sub", "admin", "manager")
    _person("vee-sub", "member", "viewer")
    assert ca.given_reach(MANAGER, AGENT) == ca.REACH_TEAM
    assert ca.given_reach(MANAGER, AGENT, proven=True) == ca.REACH_CHECKED
    assert ca.given_reach(MANAGER, AGENT, proven=True, capped=True) == ca.REACH_TEAM
    assert ca.given_reach(EDITOR, AGENT, proven=True) == ca.REACH_TEAM
    assert ca.given_reach("ann-sub", AGENT, proven=True) == ca.REACH_EVERYONE
    assert ca.given_reach("ann-sub", AGENT, proven=True, capped=True) == ca.REACH_TEAM
    # A capped dialog never lifts a person who may not approve the team's apps.
    assert [ca.given_reach("vee-sub", AGENT, **kw) for kw in ({"capped": True}, {"proven": True},
                                                            {"proven": True, "capped": True})] == [ca.REACH_OWN] * 3
    assert [ca.consent_scope(r) for r in (ca.REACH_EVERYONE, ca.REACH_CHECKED, ca.REACH_TEAM, ca.REACH_OWN)] == [
        "everyone", "everyone", "own", "own"]
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    with get_conn() as conn:
        conn.execute("UPDATE users SET seat_locked_at=%s WHERE sub=%s", ("2026-01-01T00:00:00+00:00", MANAGER))
        conn.commit()
    assert ca.given_reach(MANAGER, AGENT, proven=True) == ca.REACH_OWN


def test_a_checked_consent_admits_every_copy_while_its_key_is_trusted(temp_db, monkeypatch):
    from services.community import (
        catalog_apps as ca,
        catalog_trust as ct,
        template_app_seeder as seeder,
    )
    from services.community.community_agent_template_store import AppItem
    _agent()
    _person(MANAGER, "member", "manager")
    _person("bob-sub", "member", "viewer")
    monkeypatch.setattr(ct, "CATALOG_KEYS", {"k" * 16: "x"})
    item = AppItem(slug="board", dir=None, visibility="user", sig="s")
    entry = {"sig": "s", "by": MANAGER, "reach": ca.REACH_CHECKED, "checked": {"key_id": "k" * 16, "sequence": 3}}
    assert seeder.admits(item, entry, AGENT, "bob", "bob-sub") == (MANAGER, "")
    assert seeder.admits(item, entry, AGENT, "", None) == (MANAGER, "")
    owner_only = AppItem(slug="board", dir=None, visibility="user", sig="s", owner_approval=True)
    assert seeder.admits(owner_only, entry, AGENT, "bob", "bob-sub")[0] == ""
    monkeypatch.setattr(ct, "CATALOG_KEYS", {"j" * 16: "x"})
    assert seeder.admits(item, entry, AGENT, "bob", "bob-sub")[0] == ""
    assert seeder.admits(item, entry, AGENT, "", None) == (MANAGER, "")
    assert seeder.consent_reach(item, entry, None)["consent_recorded"] is True


# ── every refusal before any write ──────────────────────────────────────────

NEEDS_A_TOOL = {"title": "Hiring board", "requires": {"mcps": ["gmail-x"]}}


def _taken_by(case: str) -> None:
    """The agent as each refusal finds it."""
    from storage import database as db
    from storage.agents import agent_store
    if case == "mode":
        agent_store.create_agent(AGENT, "Cat", collaborative=False, default_scope="user")
        return
    _agent()
    shared = config.get_agent_dir(AGENT) / "workspace" / "apps" / "hiring-board"
    if case == "row":
        db.upsert_app(AGENT, "", None, "hiring-board", title="Theirs", rel_path="workspace/apps/hiring-board")
    elif case == "folder":
        (shared / "data").mkdir(parents=True)
        (shared / "data" / "theirs.json").write_text("{}")
    elif case == "record":
        db_catalog_apps.upsert(AGENT, "hiring-board", template="ops-team", entry="", kind="agent", version="1",
                               item={"slug": "hiring-board"}, consent={}, installed_by="")
    elif case == "entry":
        # A template named the entry under its own slug, one copy for each
        # member, and no member holds a copy now.
        db_catalog_apps.upsert(AGENT, "hiring", template="ops-team", entry="hiring-board", kind="user",
                               version="1.0.0", item={"slug": "hiring", "title": "Hiring"}, consent={},
                               installed_by="")


@pytest.mark.parametrize("case, words", [
    ("row", "This agent already has an app named hiring-board."),
    ("folder", "This agent already has an app named hiring-board."),
    ("record", "This agent already has an app named hiring-board."),
    ("entry", "This agent already has this app, called Hiring."),
    ("mode", "This agent has no shared space, so it cannot take an app for the team."),
])
def test_each_refusal_writes_nothing(temp_db, tmp_path, _clean_overrides, case, words):
    """A taken name (an app row, a folder with no row, a record), the entry
    the agent already holds under another name and of the other kind, and a
    mode without the kind are refused before anything is written: no record,
    no stored copy, the folder as it was, no tool asked for. The preview
    says the same."""
    from services.community import catalog_apps, template_app_seeder as seeder
    from storage import database as db
    _taken_by(case)
    record_before = db_catalog_apps.get(AGENT, "hiring-board")
    item, (reg, ext) = _catalog(tmp_path, manifest=NEEDS_A_TOOL)
    with reg, ext, patch.object(catalog_apps, "_cascade_missing", new=AsyncMock()) as tools, \
            patch("services.community.community_agents_catalog.mcp_plan", new=AsyncMock(return_value=[])):
        _as(_person(MANAGER, "member", "manager"))
        preview = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}").json()
        r = _install(item)
    assert r.status_code == 409 and r.json()["detail"] == words
    assert (preview["mode_ok"], preview["slug_free"]) == \
        {"mode": (False, True), "entry": (True, True)}.get(case, (True, False))
    assert preview["held_as"] == ("Hiring" if case == "entry" else "")
    tools.assert_not_awaited()
    assert db_catalog_apps.get(AGENT, "hiring-board") == record_before
    assert not seeder.seed_source_dir(AGENT, "hiring-board", "agent").exists()
    row = db.get_app_by_slug(AGENT, "", "hiring-board")
    assert (row is not None and row["title"] == "Theirs") if case == "row" else row is None
    if case == "folder":
        assert (config.get_agent_dir(AGENT) / "workspace" / "apps" / "hiring-board" / "data" / "theirs.json").is_file()


def test_only_the_stores_install_asks_for_the_entry(temp_db, tmp_path):
    """A template's own apps never ask whether the agent holds the entry: a
    template may name it under its own slug. The store's install asks, under
    any slug."""
    import asyncio

    from services.community import catalog_apps
    from services.community.community_agent_template_store import load_app_entry
    _taken_by("entry")
    assert catalog_apps.install_refusal(AGENT, "hiring-board", "agent", "") is None
    refused = catalog_apps.install_refusal(AGENT, "hiring-board", "agent", "", entry="hiring-board")
    assert refused is not None and (refused.status, refused.detail) == (
        409, "This agent already has this app, called Hiring.")
    assert catalog_apps.install_refusal(AGENT, "board", "agent", "", entry="other-entry") is None
    item = load_app_entry(_entry(tmp_path)).item
    asked: list[str] = []

    def spy(agent, slug, kind, owner, *, entry=""):
        asked.append(entry)
        return catalog_apps.CatalogAppRefused(409, "stop")

    with patch.object(catalog_apps, "install_refusal", new=spy):
        for lone in (False, True):
            with pytest.raises(catalog_apps.CatalogAppRefused):
                asyncio.run(catalog_apps.install_app(
                    AGENT, item, template="" if lone else "ops-team", entry="hiring-board", version="1.0.0",
                    consent={}, by_sub="", owner_sub=None, lone=lone))
    assert asked == ["", "hiring-board"]


@pytest.mark.parametrize("held_by, refused", [("moved", True), ("moved_other_slug", False), ("fresh", True)])
def test_a_template_record_with_no_entry_holds_the_entry_its_template_names(
        temp_db, tmp_path, _clean_overrides, held_by, refused):
    """An install that comes from 2.0 holds its template's apps as records
    with no entry (the move of its template record). Where the catalog's
    version of that template names an entry under the record's slug, the
    store sees the entry held and refuses its install; under another slug
    it does not. A record a 2.1 install wrote holds its entry as before."""
    from services.community import catalog_apps, template_app_seeder as seeder
    if held_by == "fresh":
        _agent()
        db_catalog_apps.upsert(AGENT, "home", template="ops-team", entry="hiring-board", kind="user",
                               version="1.0.0", item={"slug": "home", "title": "Home"}, consent={},
                               installed_by="alice-sub")
    else:
        _agent(data=_record_20())
        _again()
        _migrate()
        assert db_catalog_apps.get(AGENT, "home")["entry"] == ""
    item, (_reg, ext) = _catalog(tmp_path, kind="user")
    slug = "notes" if held_by == "moved_other_slug" else "home"
    registry = {"agents": [{"slug": "ops-team", "apps": [{"slug": slug, "entry": "hiring-board"}]}],
                "apps": [item]}
    with patch("services.community.community_agents_catalog.fetch_registry", new=AsyncMock(return_value=registry)), \
            ext, patch.object(catalog_apps, "_cascade_missing", new=AsyncMock()), \
            patch.object(seeder, "enqueue", return_value=True), \
            patch("services.community.community_agents_catalog.mcp_plan", new=AsyncMock(return_value=[])), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        _as(_person(MANAGER, "member", "manager"))
        preview = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}").json()
        r = _install(item)
    if refused:
        assert preview["held_as"] == "Home"
        assert r.status_code == 409 and r.json()["detail"] == "This agent already has this app, called Home."
        assert db_catalog_apps.get(AGENT, "hiring-board") is None
    else:
        assert preview["held_as"] == ""
        assert r.status_code == 200, r.text
        assert db_catalog_apps.get(AGENT, "hiring-board") is not None


def test_a_removed_app_frees_its_entry(temp_db, tmp_path, _clean_overrides):
    """A manager's removal of an app added alone takes its record, so the
    entry no longer counts as held (the copy left behind keeps its name,
    which the name rule still asks about)."""
    _agent()
    item, (reg, ext) = _catalog(tmp_path)
    with reg, ext, patch("services.community.community_agents_catalog.mcp_plan", new=AsyncMock(return_value=[])):
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).status_code == 200
        held = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}").json()
        assert held["held_as"] == "Hiring board" and not held["slug_free"]
        assert _install(item).json()["detail"] == "This agent already has this app, called Hiring board."
        assert client.delete(f"/v1/agents/{AGENT}/apps/from-community/hiring-board").status_code == 200
        free = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}").json()
        assert free["held_as"] == ""


def test_a_tool_the_page_only_looks_at_is_never_asked_for(temp_db, tmp_path, _clean_overrides):
    """The store's install of an app whose setup page grades a tool it does
    not need switches nothing on, asks for nothing and refuses nothing,
    though no install knows the tool; the preview lists no such tool among
    what it asks for, and its card names it."""
    from services.community import catalog_apps
    _agent()
    manifest = {"title": "Home", "actions": [{"id": "s", "label": "State", "type": "platform",
                                              "method": "setup.status", "mcps": ["gmail-x"]}]}
    item, (reg, ext) = _catalog(tmp_path, manifest=manifest)
    plan = AsyncMock(return_value=[])
    with reg, ext, patch.object(catalog_apps, "_cascade_missing",
                                new=AsyncMock(return_value={"created_requests": [], "ready_mcps": []})) as asked, \
            patch.object(catalog_apps, "_tools_first", new=AsyncMock()) as first, \
            patch("services.community.community_agents_catalog.mcp_plan", new=plan):
        _as(_person(MANAGER, "member", "manager"))
        preview = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}").json()
        r = _install(item)
    assert r.status_code == 200 and r.json()["status"] == "seeded", r.text
    assert (r.json()["created_requests"], r.json()["ready_mcps"]) == ([], [])
    asked.assert_not_awaited()
    first.assert_not_awaited()
    assert plan.call_args.args[0] == {"required_mcps": []} and preview["required_mcps"] == []
    action = preview["row"]["actions"][0]
    assert (action["mcps"], action["mcp_labels"]) == (["gmail-x"], {"gmail-x": "gmail-x"})


def test_a_malformed_list_of_graded_tools_names_nothing(temp_db, tmp_path, _clean_overrides):
    """A catalog document no validator read: a list of graded tools that is
    a number or a text gives the card no names, and the preview answers."""
    _agent()
    for odd in (5, "schedules-mcp"):
        manifest = {"title": "Home", "actions": [{"id": "s", "label": "State", "type": "platform",
                                                  "method": "setup.status", "mcps": odd}]}
        item, (reg, ext) = _catalog(tmp_path / str(odd)[:4], manifest=manifest)
        with reg, ext, patch("services.community.community_agents_catalog.mcp_plan",
                             new=AsyncMock(return_value=[])):
            _as(_person(MANAGER, "member", "manager"))
            r = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}")
        assert r.status_code == 200, r.text
        assert "mcp_labels" not in r.json()["row"]["actions"][0]


def test_the_tools_wait_for_a_first_copy(temp_db, tmp_path, _clean_overrides):
    """The tools an app needs are asked for only once its first copy did not
    fail: a failed copy files no request and sends no notice; a seeded one
    asks."""
    from services.community import (
        catalog_apps,
        community_installer,
        template_app_seeder as seeder,
    )
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=NEEDS_A_TOOL)
    asked = AsyncMock(return_value={"created_requests": [{"name": "gmail-x"}], "ready_mcps": []})
    with reg, ext, patch.object(catalog_apps, "_cascade_missing", new=asked), \
            patch.object(community_installer, "notify_batch_created", new=AsyncMock()) as told:
        _as(_person(MANAGER, "member", "manager"))
        with patch.object(seeder, "seed_shared_copy", new=AsyncMock(return_value=("failed", "refused"))):
            r = _install(item)
        assert r.status_code == 200 and r.json()["status"] == "failed" and r.json()["created_requests"] == []
        asked.assert_not_awaited()
        told.assert_not_awaited()
        r = _install(item)
    assert r.status_code == 200 and r.json()["status"] == "seeded", r.text
    assert r.json()["created_requests"] == [{"name": "gmail-x"}]
    asked.assert_awaited_once()
    told.assert_awaited_once()


@pytest.mark.parametrize("over", [{"has_server": True}, {"platform_min_version": "2.0.0"}, {"guide": "Other words."}])
def test_the_registry_words_outside_the_signature_match_the_folder(temp_db, tmp_path, _clean_overrides, over):
    """The dialog's line about the app's own program and its floor come from
    the registry, outside the signature: the install compares both with the
    folder and refuses a difference."""
    _agent()
    item, (_reg, ext) = _catalog(tmp_path)
    shown = {**item, **over}
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"apps": [shown]})), ext:
        _as(_person(MANAGER, "member", "manager"))
        r = _install(shown)
    assert r.status_code == 502 and r.json()["detail"] == "The catalog's page for this app does not match the app. Try again later."
    assert db_catalog_apps.get(AGENT, "hiring-board") is None



def test_a_removal_frees_the_name_of_a_copy_its_person_emptied(temp_db, tmp_path, _clean_overrides):
    """A copy its person removed and left empty (opted out, no folder, no
    release) goes with the app, so a second install lands; a copy with files
    stays as its person's own app."""
    from services.apps import app_lifecycle
    from services.community import template_app_seeder as seeder
    from storage import database as db
    _agent()
    item, (reg, ext) = _catalog(tmp_path, kind="user")
    with reg, ext, patch.object(seeder, "enqueue", return_value=True):
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).json()["status"] == "seeded"
        mine = db.get_app_by_slug(AGENT, "mgr", "hiring-board")
        assert asyncio_run(app_lifecycle.purge(mine))["opted_out"] is True
        r = client.delete(f"/v1/agents/{AGENT}/apps/from-community/hiring-board")
        assert r.status_code == 200 and r.json()["copies"] == 0
        assert db.get_app_by_slug(AGENT, "mgr", "hiring-board") is None
        assert _install(item).json()["status"] == "seeded"


# ── a tool a button calls, and the agent's app limit ────────────────────────

BUTTON = {"title": "Hiring board", "requires": {"mcps": ["gmail-x"]},
          "actions": [{"id": "go", "label": "Deploy", "type": "mcp_tool", "mcp": "deploy-x", "tool": "run"}]}
BUTTON_WAITS = ("This app's buttons use deploy-x, which this agent does not have yet. An admin was asked for it. "
                "Add the app again when it is on.")


@pytest.fixture
def _tools_on_the_agent(monkeypatch):
    """What a tool button may call: the tools switched on for the agent, as
    its row says, every one of them uninstalled on this test's platform."""
    from storage.mcp import mcp_store
    monkeypatch.setattr("services.apps.manifest.assigned_mcp_keys",
                        lambda agent: {n: n for n in mcp_store.get_manager_enabled_mcps(agent)})
    monkeypatch.setattr("services.mcp.mcp_registry.get_manifest", lambda name: None)


def _requests() -> list[str]:
    from storage.mcp import mcp_request_store
    return sorted(r["mcp_name"] for r in mcp_request_store.list_requests_for_agent(AGENT))


def test_an_admins_press_switches_a_buttons_tool_on_and_lands_the_app(temp_db, tmp_path, _clean_overrides,
                                                                      _tools_on_the_agent):
    from services.community import (
        community_agent_installer as inst,
        community_installer,
    )
    from storage import database as db
    from storage.mcp import mcp_request_store, mcp_store

    async def installed(*, mcp_name, target_slug, **_kw):
        mcp_store.add_agent_mcp(target_slug, mcp_name)
        return {"mcp_name": mcp_name, "status": mcp_request_store.INSTALLED}

    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=BUTTON)
    with reg, ext, patch.object(inst, "_admin_inline_install", new=AsyncMock(side_effect=installed)), \
            patch.object(community_installer, "notify_batch_created", new=AsyncMock()):
        _as(_person("ann-sub", "admin", "manager"))
        r = _install(item)
    assert r.status_code == 200 and r.json()["status"] == "seeded", r.text
    assert {"deploy-x", "gmail-x"} <= set(mcp_store.get_manager_enabled_mcps(AGENT))
    assert db.get_app_by_slug(AGENT, "", "hiring-board") is not None


def test_a_managers_press_asks_for_a_buttons_tool_and_writes_nothing_else(temp_db, tmp_path, _clean_overrides,
                                                                          _tools_on_the_agent):
    """The request is filed and the admins are told; the tool the app only
    names as a need waits for a first copy, so it is not asked for."""
    from services.community import community_installer, template_app_seeder as seeder
    from storage import database as db
    _agent()
    item, (reg, ext) = _catalog(tmp_path, manifest=BUTTON)
    with reg, ext, patch.object(community_installer, "notify_batch_created", new=AsyncMock()) as told:
        _as(_person(MANAGER, "member", "manager"))
        r = _install(item)
    assert r.status_code == 409 and r.json()["detail"] == BUTTON_WAITS
    assert _requests() == ["deploy-x"]
    told.assert_awaited_once()
    assert db_catalog_apps.get(AGENT, "hiring-board") is None
    assert not seeder.seed_source_dir(AGENT, "hiring-board", "agent").exists()
    assert db.get_app_by_slug(AGENT, "", "hiring-board") is None
    assert not (config.get_agent_dir(AGENT) / "workspace" / "apps" / "hiring-board").exists()


def test_the_preview_names_a_tool_only_a_button_calls(temp_db, tmp_path, _clean_overrides, _tools_on_the_agent):
    _agent()
    item, (reg, _ext) = _catalog(tmp_path, manifest=BUTTON)
    with reg:
        _as(_person(MANAGER, "member", "manager"))
        r = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}")
    assert r.status_code == 200, r.text
    assert sorted(m["name"] for m in r.json()["required_mcps"]) == ["deploy-x", "gmail-x"]


def _seeded_tasks() -> list[str]:
    from storage import database as db
    return sorted(t["id"] for t in db.list_dynamic_tasks(agent=AGENT) if t.get("community_template"))


REPORT = {"format": 1, "tasks": [{"slug": "report", "description": "R", "prompt": "do it"}]}


def test_an_agent_at_its_app_limit_refuses_before_any_write(temp_db, tmp_path, _clean_overrides, monkeypatch):
    """The limit is asked with the other refusals, the preview says it, and
    once a place is free the same press lands."""
    from services.community import template_app_seeder as seeder
    from storage import database as db
    monkeypatch.setattr(db, "MAX_APPS_PER_SCOPE", 1)
    _agent()
    db.upsert_app(AGENT, "", None, "theirs", title="Theirs", rel_path="workspace/apps/theirs")
    item, (reg, ext) = _catalog(tmp_path, blueprint=REPORT)
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        preview = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}").json()
        r = _install(item)
        assert r.status_code == 409 and r.json()["detail"] == "This agent holds as many apps as it can. Remove one first."
        assert preview["room_ok"] is False
        assert db_catalog_apps.get(AGENT, "hiring-board") is None and _seeded_tasks() == []
        assert not seeder.seed_source_dir(AGENT, "hiring-board", "agent").exists()
        assert not (config.get_agent_dir(AGENT) / "workspace" / "apps" / "hiring-board").exists()
        db.delete_app(db.get_app_by_slug(AGENT, "", "theirs")["id"])
        r = _install(item)
    assert r.status_code == 200 and r.json()["status"] == "seeded", r.text


def test_a_first_copy_the_deploy_refuses_takes_back_its_folder_and_tasks(temp_db, tmp_path, _clean_overrides,
                                                                         monkeypatch):
    """Two presses at once pass the limit's question together, and the deploy
    refuses the second: what that import cut goes with it, so the name is
    free again."""
    from services.community import catalog_apps
    from storage import database as db
    monkeypatch.setattr(db, "MAX_APPS_PER_SCOPE", 1)
    _agent()
    db.upsert_app(AGENT, "", None, "theirs", title="Theirs", rel_path="workspace/apps/theirs")
    item, (reg, ext) = _catalog(tmp_path, blueprint=REPORT)
    with reg, ext, patch.object(catalog_apps, "install_refusal", return_value=None):
        _as(_person(MANAGER, "member", "manager"))
        r = _install(item)
    assert r.status_code == 200 and r.json()["status"] == "failed", r.text
    assert db_catalog_apps.get(AGENT, "hiring-board") is None and _seeded_tasks() == []
    assert not (config.get_agent_dir(AGENT) / "workspace" / "apps" / "hiring-board").exists()
    assert catalog_apps.install_refusal(AGENT, "hiring-board", "agent", "") is not None
    assert not catalog_apps.name_taken(AGENT, "hiring-board", "agent", "")


def test_an_apps_guide_is_signed_with_its_tree_and_held_to_4_kb(tmp_path):
    from services.community.community_agent_template_store import (
        TemplateValidationError,
        load_app_entry,
    )
    plain = load_app_entry(_entry(tmp_path / "a"))
    folder = _entry(tmp_path / "b")
    (folder / "app" / "GUIDE.md").write_text("The board shows who applied.\n")
    guided = load_app_entry(folder)
    assert (plain.item.guide, guided.item.guide) == ("", "The board shows who applied.")
    assert guided.item.sig != plain.item.sig
    (folder / "app" / "GUIDE.md").write_text("x" * 4097)
    with pytest.raises(TemplateValidationError, match="GUIDE.md is larger than 4 KB."):
        load_app_entry(folder)
    (folder / "app" / "GUIDE.md").write_bytes(b"\xff\xfe not text")
    with pytest.raises(TemplateValidationError, match="GUIDE.md is not plain text."):
        load_app_entry(folder)


# ── Agent Settings' Apps panel and the admin's panel ─────────────────────────


def test_agent_settings_lists_the_agents_community_apps_with_what_the_viewer_may_do(temp_db, tmp_path,
                                                                                     _clean_overrides):
    """A manager of the agent sees each app it holds with its kind, version,
    the catalog's newer version and Update and Remove for an app added
    alone; a template's app updates with its template; anyone else is
    refused."""
    _agent()
    item, (reg, ext) = _catalog(tmp_path)
    db_catalog_apps.upsert(AGENT, "board", template="ops-team", entry="", kind="agent", version="1.4.0",
                           item={"slug": "board", "title": "Board"}, consent={}, installed_by="")
    newer = {**item, "version": "1.1.0", "icon_url": "./apps/hiring-board/icon.png", "summary": "A board."}
    with reg, ext:
        _as(_person(MANAGER, "member", "manager"))
        assert _install(item).status_code == 200
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"agents": [], "apps": [newer]})):
        r = client.get(f"/v1/agents/{AGENT}/community-apps")
        assert r.status_code == 200, r.text
        rows = {a["slug"]: a for a in r.json()["apps"]}
        assert rows["hiring-board"] == {
            "slug": "hiring-board", "entry": "hiring-board", "kind": "agent", "version": "1.0.0",
            "title": "Hiring board", "summary": "A board.", "has_icon": True, "with_template": "",
            "catalog_version": "1.1.0", "update_available": True, "can_update": True, "can_remove": True}
        assert (rows["board"]["with_template"], rows["board"]["update_available"], rows["board"]["can_update"],
                rows["board"]["can_remove"]) == ("ops-team", False, False, False)
        _as(_person(EDITOR, "member", "editor"))
        assert client.get(f"/v1/agents/{AGENT}/community-apps").status_code == 403


def test_the_admins_panel_lists_every_agent_with_its_community_apps(temp_db, tmp_path, _clean_overrides):
    _agent()
    _agent("bare-agent")
    item, (reg, ext) = _catalog(tmp_path)
    with reg, ext:
        _as(_person("ann-sub", "admin", "manager"))
        assert _install(item).status_code == 200
        r = client.get("/v1/admin/community-apps")
        assert r.status_code == 200, r.text
        by = {a["agent_slug"]: a for a in r.json()["agents"]}
        assert [x["slug"] for x in by[AGENT]["apps"]] == ["hiring-board"] and by["bare-agent"]["apps"] == []
        assert by[AGENT]["agent_name"] == AGENT.title() and by[AGENT]["apps"][0]["can_remove"] is True
        _as(_person(MANAGER, "member", "manager"))
        r = client.get("/v1/admin/community-apps")
        assert r.status_code == 403 and r.json()["detail"] == "Admin access required"


def test_an_entrys_icon_is_served_to_the_stores_readers(temp_db, _clean_overrides):
    from services.community import community_agents_catalog as catalog
    png = catalog._PNG_MAGIC + b"icon"
    with patch.object(catalog, "fetch_picture", new=AsyncMock(return_value=None)), \
            patch.object(catalog, "fetch_png", new=AsyncMock(return_value=png)) as fetched:
        _as(_person(MANAGER, "member", "manager"))
        r = client.get("/v1/community/apps/hiring-board/icon.png")
        assert r.status_code == 200 and r.content == png
        assert fetched.await_args.args[0] == "apps/hiring-board/icon.png"
        _as(_person("vic-sub", "member"))
        assert client.get("/v1/community/apps/hiring-board/icon.png").status_code == 403


def test_the_preview_carries_the_cards_words_and_icon(temp_db, tmp_path, _clean_overrides):
    _agent()
    item, (_reg, _ext) = _catalog(tmp_path)
    shown = {**item, "icon_url": "./apps/hiring-board/icon.png", "description": "Two lines.\nOf words.",
             "highlights": [{"icon": "board", "text": "A board for each job post"}]}
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"apps": [shown]})):
        _as(_person(MANAGER, "member", "manager"))
        body = client.get(f"/v1/community/apps/hiring-board/preview?agent={AGENT}").json()
    assert (body["has_icon"], body["description"]) == (True, "Two lines.\nOf words.")
    assert body["highlights"] == [{"icon": "board", "text": "A board for each job post"}]


def test_an_admin_who_is_no_member_gets_no_copy_of_an_app_for_each_member(temp_db, tmp_path, _clean_overrides):
    """From the admin's panel over every agent: the record and the members'
    copies, none of the admin's own."""
    from services.community import template_app_seeder as seeder
    from storage import database as db
    _agent()
    _person("bob-sub", "member", "viewer")
    item, (reg, ext) = _catalog(tmp_path, kind="user", manifest=ME)
    with reg, ext, patch.object(seeder, "enqueue", return_value=True) as queued:
        _as(_person("ann-sub", "admin"))
        r = _install(item)
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text
    assert db_catalog_apps.get(AGENT, "hiring-board") is not None
    assert db.get_app_by_slug(AGENT, "ann", "hiring-board") is None
    assert [c.args[1] for c in queued.call_args_list] == ["bob-sub"]
