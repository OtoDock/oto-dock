"""The Outside people picks as a session's build reads them: the grants per
server key, the store roundtrip, and the notice when a tool's maker changes
what Read only gives."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from services.mcp import mcp_manifest_store, mcp_permissions, outside_picks
from services.mcp.mcp_manifest_types import CredentialConfig, McpManifest, ServerConfig
from storage.agents import agent_store, outside_store

_RO = {"readOnlyHint": True}
_WRITE = {"readOnlyHint": False, "destructiveHint": True}


def _mk(name, *, server_name=""):
    return McpManifest(
        name=name, label=name.title(), description="", version="1.0.0", category="custom",
        server=ServerConfig(runtime="python", transport="stdio"),
        credentials=CredentialConfig(), config=[], env={}, agent_env={},
        exclude_from=[], skills=[], server_name=server_name,
        mcp_dir=Path(config.MCPS_DIR) / "custom" / name,
    )


@pytest.fixture
def labels(monkeypatch):
    monkeypatch.setattr(mcp_permissions, "_hints", {
        "crm": {"find": _RO, "update": _WRITE, "bare": {}},
        "files-srv": {"read_document": _RO},
    })
    monkeypatch.setattr(mcp_permissions, "_hints_loaded", True)
    yield
    mcp_permissions.reset_cache()


def test_the_grants_per_server_key(labels):
    crm, files, calls, other = _mk("crm"), _mk("file-tools", server_name="files-srv"), _mk("call-control-mcp"), _mk("other")
    picks = outside_picks.OutsidePicks(
        tools={"crm": outside_picks.ToolPick("read_only"),
               "file-tools": outside_picks.ToolPick("custom", ("read_document", "list", "list")),
               "other": outside_picks.ToolPick("read_write")},
        channel=frozenset({"call-control-mcp"}),
    )
    rows = outside_picks.grants(picks, [crm, files, calls, other, _mk("unpicked")])
    assert rows == (("crm", ("find",)), ("files-srv", ("list", "read_document")),
                    ("call-control-mcp", None), ("other", None))
    assert outside_picks.allows(rows, "crm", "find") and not outside_picks.allows(rows, "crm", "update")
    assert not outside_picks.allows(rows, "crm", "bare")
    assert outside_picks.allows(rows, "other", "anything") and outside_picks.allows(rows, "call-control-mcp", "end_call")
    assert not outside_picks.allows(rows, "unpicked", "x") and outside_picks.granted(rows, "unpicked") == ()
    assert outside_picks.attached_keys(rows) == {"crm", "files-srv", "call-control-mcp", "other"}
    assert picks.admits("crm") and picks.admits("call-control-mcp") and not picks.admits("unpicked")
    # An unlisted server under Read only grants nothing.
    assert outside_picks.grants(picks, [_mk("other2")]) == ()
    picks2 = outside_picks.OutsidePicks(tools={"never-listed": outside_picks.ToolPick("read_only")})
    assert outside_picks.grants(picks2, [_mk("never-listed")]) == (("never-listed", ()),)


def test_a_label_never_opens_a_function_its_manifest_rule_holds(labels, monkeypatch):
    """The manifest names what changes something: a stored label "only
    reads" on a function its rule rates sensitive leaves the rule's tier,
    and Read only grants it to nobody, for the agent's people (a limit) and
    for the people outside (a pick). With no rule the label decides."""
    from services.mcp import tool_limits
    from services.mcp.mcp_manifest_types import PermissionRule, PermissionsBlock
    crm = _mk("crm")
    crm.permissions = PermissionsBlock(default_tier="standard",
                                       rules=[PermissionRule(tool="find", tier="sensitive")])
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {"crm": crm})
    assert mcp_permissions.reads_only(mcp_permissions.tool_hints("crm", "find"))
    assert mcp_permissions.resolve_tool_tier("crm", "find") == "sensitive"
    assert outside_picks.read_only_functions("crm") == []
    picks = outside_picks.OutsidePicks(tools={"crm": outside_picks.ToolPick("read_only")})
    rows = outside_picks.grants(picks, [crm])
    assert rows == (("crm", ()),) and not outside_picks.allows(rows, "crm", "find")
    limit = tool_limits.Limit("read_only", granted=("find",))
    assert tool_limits.names_of(limit, "crm") == ()
    crm.permissions = PermissionsBlock(default_tier="standard",
                                       rules=[PermissionRule(tool="find", tier="open")])
    assert outside_picks.read_only_functions("crm") == ["find"]
    assert tool_limits.names_of(limit, "crm") == ("find",)


def test_the_managers_notice_counts_no_function_its_manifest_rule_holds(labels, temp_db, monkeypatch):
    """A label change on a function its rule rates above ``open`` moves
    nothing Read only gives: the pick keeps its set and nobody is told."""
    from services.mcp.mcp_manifest_types import PermissionRule, PermissionsBlock
    crm = _mk("crm")
    crm.permissions = PermissionsBlock(default_tier="standard",
                                       rules=[PermissionRule(tool="update", tier="sensitive")])
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {"crm": crm})
    agent_store.create_agent("notice-a", "Notice", created_by="u")
    outside_store.update("notice-a", upsert_tools=[
        {"mcp_name": "crm", "access": "read_only", "functions": [], "granted": ["find"]}])
    told: list[dict] = []
    monkeypatch.setattr("services.notifications.notification_manager.fire_from_thread",
                        lambda **kw: told.append(kw))
    outside_picks.labels_changed("crm", {"find": _RO, "update": _WRITE}, {"find": _RO, "update": _RO})
    assert [granted for _a, _g, granted, _t in outside_store.read_only_picks_of("crm")] == [["find"]]
    assert told == []
    outside_store.delete_agent_picks("notice-a")


def test_an_installed_tools_glob_open_rule_keeps_its_reads_in_read_only(labels, monkeypatch):
    """The rail rates a catalog tool's glob ``open`` as ``standard`` for the
    tier; Read only reads the rule as written, so the reads it names stay."""
    from services.mcp.mcp_manifest_types import PermissionRule, PermissionsBlock
    installed = _mk("crm")
    installed.mcp_dir = Path(config.MCPS_DIR) / "community" / "crm"
    installed.permissions = PermissionsBlock(default_tier="standard",
                                             rules=[PermissionRule(tool="fin*", tier="open")])
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {"crm": installed})
    assert mcp_permissions.resolve_tool_tier("crm", "find") == "standard"
    assert outside_picks.read_only_functions("crm") == ["find"]


def test_nothing_admits_nothing():
    assert not outside_picks.NOTHING.admits("crm") and outside_picks.NOTHING.knowledge == ()
    assert outside_picks.grants(outside_picks.NOTHING, [_mk("crm")]) == ()


def test_load_reads_the_store(temp_db, labels):
    agent_store.create_agent("support", "Support", created_by="u")
    assert outside_picks.load("support") == outside_picks.NOTHING
    outside_store.update("support", upsert_tools=[
        {"mcp_name": "crm", "access": "read_only", "functions": [], "granted": ["find"]},
        {"mcp_name": "file-tools", "access": "custom", "functions": ["read_document"], "granted": []},
    ], files_access="read_write", web=True, add_knowledge=["faq"])
    picks = outside_picks.load("support", channel=["call-control-mcp"])
    assert picks.tools == {"crm": outside_picks.ToolPick("read_only"),
                           "file-tools": outside_picks.ToolPick("custom", ("read_document",))}
    assert picks.files_write and picks.web and picks.knowledge == ("faq",)
    assert picks.channel == {"call-control-mcp"}
    assert outside_store.read_only_picks_of("crm") == [("support", outside_store.OUTSIDE, ["find"], "")]


def test_a_label_change_marks_the_pick_and_tells_the_managers(temp_db, labels, monkeypatch):
    agent_store.create_agent("support", "Support", created_by="u")
    outside_store.update("support", upsert_tools=[
        {"mcp_name": "crm", "access": "read_only", "functions": [], "granted": ["find"]},
    ])
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {"crm": _mk("crm")})
    created: list[dict] = []
    monkeypatch.setattr("services.notifications.notification_manager.fire_from_thread",
                        lambda **kw: created.append(kw))
    # The same read-only set: nothing happens.
    outside_picks.labels_changed("crm", {"find": _RO}, {"find": _RO, "update": _WRITE})
    assert created == [] and outside_store.get_tool_picks("support")["crm"]["changed_at"] == ""
    # The maker marks update read-only and drops find: both sides are told.
    outside_picks.labels_changed("crm", {"find": _RO, "update": _WRITE}, {"find": _WRITE, "update": _RO})
    row = outside_store.get_tool_picks("support")["crm"]
    assert row["granted"] == ["update"] and row["changed_at"]
    assert len(created) == 1
    notice = created[0]
    assert notice["scope"] == "agent" and notice["target"] == "support" and notice["audience"] == "manager"
    assert "can use: update" in notice["body"] and "no longer use: find" in notice["body"]
    assert notice["title"] == outside_picks.OUTSIDE_CHANGE_NOTICE
    assert notice["agent_slug"] == "support" and notice["href"] == "/agents/support/config#external-identities"
    assert "Agent Settings, Configuration, External identities" in notice["body"]
    assert "outside people" not in (notice["title"] + notice["body"]).lower()
    # Recorded through record_tool_hints itself.
    mcp_permissions.record_tool_hints("crm", [("find", _RO), ("update", _RO)])
    assert outside_store.get_tool_picks("support")["crm"]["granted"] == ["find", "update"]
    assert len(created) == 2


def test_the_fake_manifest_shape_matches(labels):
    assert outside_picks.server_key(SimpleNamespace(name="a", server_name="")) == "a"
    assert outside_picks.server_key(SimpleNamespace(name="a", server_name="b")) == "b"


@pytest.mark.parametrize("pick,parts", [
    ("faq", ("faq",)),
    ("projects/alpha", ("projects", "alpha")),
    ("shared/brand/guides/2026", ("shared", "brand", "guides", "2026")),
    ("projects/memory-notes", ("projects", "memory-notes")),
])
def test_a_knowledge_pick_names_a_folder_inside_the_knowledge(pick, parts):
    assert outside_picks.knowledge_parts(pick) == parts


@pytest.mark.parametrize("pick", [
    "", "/", "/faq", "faq/", "a//b", "a/./b", "a/../b", "../outside", "..", ".",
    "memory", "memory/topic", "projects/memory", "shared/brand/memory",
    ".credentials", ".credentials/github", "projects/.hidden",
    "shared", "a\x00b", None, 3,
])
def test_a_knowledge_pick_never_names_the_memory_the_credentials_or_a_path_out(pick):
    assert outside_picks.knowledge_parts(pick) is None


def test_a_library_pick_lies_inside_an_attachment():
    attached = [{"source_agent": "brand", "subdir": "guides"}, ("ops", "", False)]
    assert outside_picks.library_of(("shared", "brand", "guides"), attached) == ("brand", "guides")
    assert outside_picks.library_of(("shared", "brand", "guides", "2026"), attached) == ("brand", "guides")
    assert outside_picks.library_of(("shared", "ops"), attached) == ("ops", "")
    assert outside_picks.library_of(("shared", "ops", "runbooks", "db"), attached) == ("ops", "")
    # The source's root when only a subfolder is attached, a sibling, a prefix
    # that is not a folder boundary, another source, and no source at all.
    assert outside_picks.library_of(("shared", "brand"), attached) is None
    assert outside_picks.library_of(("shared", "brand", "logos"), attached) is None
    assert outside_picks.library_of(("shared", "brand", "guides-old"), attached) is None
    assert outside_picks.library_of(("shared", "sales", "x"), attached) is None
    assert outside_picks.library_of(("shared",), attached) is None
    assert outside_picks.library_of(("faq",), attached) is None


def test_load_keeps_only_the_knowledge_picks_the_rule_and_the_attachments_admit(temp_db, monkeypatch):
    agent_store.create_agent("support", "Support", created_by="u")
    outside_store.update("support", add_knowledge=["faq", "projects/alpha", "shared/brand/guides/2026",
                                                    "shared/sales", "memory", ".credentials", "/faq"])
    monkeypatch.setattr("storage.knowledge.db_knowledge_libraries.attachments_for_consumer",
                        lambda agent: [{"source_agent": "brand", "subdir": "guides", "writable": False, "name": ""}])
    assert outside_picks.load("support").knowledge == ("faq", "projects/alpha", "shared/brand/guides/2026")


# ── apps opened to external identities ────────────────────────────────────

@pytest.fixture(autouse=True)
def _agents_dir(tmp_path, monkeypatch):
    import config
    from services.apps import outside_reach
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    outside_reach.forget()
    yield
    outside_reach.forget()


def _app(slug, *, agent="support", username="", kind="folder", methods=None, files=None, approve=True,
         external=None):
    """An app row of ``agent``: exported methods (name to floor) and a files
    block, approved by default; a folder app's live release carries the
    same manifest, since what outside people reach is read from it, and a
    list unless ``external`` says otherwise (``{}``: no list)."""
    import json

    import config
    from services.apps import releases
    from storage import database as task_store
    blocks = {}
    manifest: dict = {}
    if methods is not None:
        manifest["exports"] = {"methods": {
            m: ({"description": m, "min_role": f} if f else {"description": m}) for m, f in methods.items()}}
        blocks["exports"] = json.dumps(manifest["exports"])
    if files is not None:
        manifest["files"] = files
        blocks["files"] = json.dumps(files)
    if external is None and kind == "folder":
        external = {"reach": {}}
    if external:
        manifest["external"] = external
        blocks["external"] = json.dumps(external)
    row = task_store.upsert_app(agent, username, None, slug, title=slug.title(),
                                rel_path=f"workspace/apps/{slug}", kind=kind, blocks=blocks or None)
    if kind == "folder":
        src = config.AGENTS_DIR / agent / row["rel_path"]
        for rel, text in {"app.json": json.dumps(manifest), "client/index.html": "<p>x</p>"}.items():
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            (src / rel).write_text(text)
        rel, sha, _n = releases.cut_folder_release(row, src)
        row = task_store.set_app_release(row["id"], rel, sha)
    if approve:
        assert task_store.approve_app_actions(row["id"], task_store.manifest_sig(row), "u")
    return task_store.get_app(row["id"])


def test_an_app_is_on_offer_only_while_it_serves_external_identities(temp_db):
    agent_store.create_agent("support", "Support", created_by="u")
    agent_store.create_agent("other", "Other", created_by="u")
    booking = _app("booking", methods={"book": "external", "admin": "editor"})
    assert outside_picks.app_methods(booking) == ["book"]
    assert outside_picks.app_problem(booking, "support") == ""
    assert outside_picks.app_refusal(booking, "other") == "This app is not an app of this agent."
    mine = _app("mine", username="alice", methods={"book": "external"})
    assert "shared with the whole agent" in outside_picks.app_refusal(mine, "support")
    page = _app("page", kind="file")
    assert "no server" in outside_picks.app_refusal(page, "support")
    waiting = _app("waiting", methods={"book": "external"}, approve=False)
    assert outside_picks.app_problem(waiting, "support") == "This app waits for approval."
    members = _app("members", methods={"list": None})
    assert outside_picks.app_problem(members, "support") == "This app opens nothing to external identities yet."
    # With a list, a folder the card did not pick is the manager's rule, not
    # a refusal of the pick.
    reads = _app("reads", methods={"book": "external"}, files={"read": ["knowledge/faq/prices"]})
    assert outside_picks.app_problem(reads, "support") == ""
    assert outside_picks.app_refusal(None, "support") == "This app is not an app of this agent."


@pytest.mark.parametrize("files, knowledge, problem", [
    ({"read": ["workspace/reports"]}, ("faq",), ("workspace/reports",)),
    ({"read": ["knowledge/faq"]}, ("faq",), ()),
    ({"read": ["knowledge/faq/2026"]}, ("faq",), ()),
    ({"read": ["knowledge/faq"]}, ("faq/2026",), ("knowledge/faq",)),
    ({"read": ["knowledge/prices"]}, ("faq",), ("knowledge/prices",)),
    ({"read": ["knowledge/shared/lib-a/guides"]}, ("shared/lib-a",), ()),
    ({"read": ["knowledge/faq"], "write": ["workspace/out"]}, ("faq",), ("workspace/out",)),
    ({"read": ["workspace/a", "knowledge/prices"], "write": ["workspace/a"]}, ("faq",),
     ("workspace/a", "knowledge/prices")),
    ({}, (), ()),
])
def test_the_picks_admit_only_their_own_knowledge_folders(files, knowledge, problem):
    import json

    from services.apps import app_folders
    assert app_folders.folders_outside_picks({"files": json.dumps(files)}, knowledge) == problem


def test_load_keeps_the_app_picks_that_serve_and_rides_the_apps_tool(temp_db):
    agent_store.create_agent("support", "Support", created_by="u")
    booking = _app("booking", methods={"book": "external"})
    members = _app("members", methods={"list": None})
    assert outside_picks.load("support").apps == () and outside_picks.APPS_MCP not in outside_picks.load("support").channel
    outside_store.update("support", add_apps=[{"app_id": booking["id"], "methods": ["book"]},
                                              {"app_id": members["id"], "methods": []}])
    picks = outside_picks.load("support")
    assert picks.apps == (booking["id"],)
    assert outside_picks.APPS_MCP in picks.channel and picks.admits(outside_picks.APPS_MCP)
    grants = outside_picks.grants(picks, [_mk(outside_picks.APPS_MCP, server_name="outside-apps")])
    assert grants == (("outside-apps", None),)
    outside_store.update("support", remove_apps=[booking["id"]])
    assert outside_picks.load("support").apps == ()


def test_a_release_that_changes_an_apps_methods_tells_the_managers_once(temp_db, monkeypatch):
    import json

    from storage import database as task_store
    agent_store.create_agent("support", "Support", created_by="u")
    booking = _app("booking", methods={"book": "external"})
    outside_store.update("support", add_apps=[{"app_id": booking["id"], "methods": ["book"]}])
    created: list[dict] = []
    monkeypatch.setattr("services.notifications.notification_manager.fire_from_thread",
                        lambda **kw: created.append(kw))
    outside_picks.app_released(booking)
    assert created == []
    row = task_store.upsert_app("support", "", None, "booking", blocks={"exports": json.dumps({"methods": {
        "book": {"description": "b", "min_role": "external"},
        "cancel": {"description": "c", "min_role": "external"}}})})
    outside_picks.app_released(row)
    outside_picks.app_released(row)
    assert len(created) == 1
    notice = created[0]
    assert notice["title"] == outside_picks.OUTSIDE_APP_CHANGE_NOTICE and notice["audience"] == "manager"
    assert "can use: cancel" in notice["body"] and notice["href"] == "/agents/support/config#external-identities"
    assert outside_store.get_app_picks("support")[booking["id"]]["changed_at"]


def test_a_picked_app_soft_unpinned_from_the_agent_s_apps_says_so(temp_db):
    from storage import database as task_store
    agent_store.create_agent("support", "Support", created_by="u")
    reads = _app("reads", methods={"book": "external"})
    outside_store.update("support", add_apps=[{"app_id": reads["id"], "methods": ["book"]}])
    task_store.set_app_hidden(reads["id"], True)
    assert outside_picks.app_refusal(task_store.get_app(reads["id"]), "support") == \
        "This app was removed from the agent's apps."


def test_a_pick_serves_by_the_release_that_serves(temp_db, monkeypatch):
    """A listed app may read a workspace folder and still serve a caller; an
    app with no list serves nothing, whatever the install's version; a
    release that cannot be read serves nothing."""
    import config
    from services.apps import outside_reach, releases
    agent_store.create_agent("support", "Support", created_by="u")
    listed = _app("listed", methods={"book": "external"}, files={"read": ["workspace/films"]})
    assert outside_picks.app_problem(listed, "support") == ""
    listless = _app("listless", methods={"book": "external"}, external={})
    for version in ("2.0.0", "2.1.0", "9.9.9", ""):
        monkeypatch.setattr(config, "PINNED_OTODOCK_VERSION", version)
        assert "does not say what external identities may use" in outside_picks.app_problem(listless, "support")
    (releases.live_release_dir(listed) / "app.json").write_text("{broken")
    outside_reach.forget()
    assert outside_picks.app_problem(listed, "support") == \
        "This app has no release that can serve external identities right now."


def test_an_approval_that_takes_the_list_away_from_an_open_app_is_refused(temp_db):
    from api.sharing import external
    from services.apps import app_deploy, outside_reach
    from storage import database as task_store
    from storage.sharing import share_store
    agent_store.create_agent("support", "Support", created_by="u")
    row = _app("site", methods={"book": "external"}, external={"reach": {"routes": ["/slots"]}})
    waiting = app_deploy.validate_app_json({"exports": {"methods": {"book": {
        "description": "book", "min_role": "external"}}}}, "support", shared=True)
    row = task_store.upsert_app("support", "", None, "site", blocks=waiting.blocks(), actions_json=waiting.actions_json)
    row = task_store.set_deploy_state(row["id"], deploy_state=task_store.DEPLOY_PENDING, pending_release=9)
    assert outside_picks.approval_refusal(row, "u") == ""
    task_store.upsert_user("u", "u@test.com", "U", "member")
    share_store.create_external_share(target_kind="app", target_id=row["id"], created_by="u",
                                      token_hash=external.token_hash("picks-link"), public=True)
    assert outside_picks.approval_refusal(row, "u") == outside_reach.LIST_TAKEN_AWAY


def test_an_app_with_no_list_keeps_its_pick_serving_nothing_and_gains_none(temp_db):
    agent_store.create_agent("support", "Support", created_by="u")
    listless = _app("listless", methods={"book": "external"}, external={})
    listed = _app("listed", methods={"book": "external"})
    assert outside_picks.app_refusal(listless, "support") == outside_picks.NO_LIST_FOR_A_PICK
    assert outside_picks.app_refusal(listed, "support") == ""
    # Picked in 2.0, it stays picked and serves nothing, out of the caller's session.
    outside_store.update("support", add_apps=[{"app_id": listless["id"], "methods": ["book"]}])
    assert "does not say what external identities may use" in outside_picks.app_problem(listless, "support")
    assert outside_picks.load("support").apps == ()
