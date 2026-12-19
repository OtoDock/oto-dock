"""A tool package whose manifest cannot be read at a boot (the registry's
scan, ``tool_envs``): the package is left out and the start goes on. It is
named on the health page and to the admins once, a session is told and a call
to it is refused, nothing of it is removed, and the next boot that reads it
puts it back. An install or an update still refuses such a manifest."""

import asyncio
import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import config
from services.infra import health_parts
from services.mcp import mcp_manifest_store, mcp_registry, mcp_venv_bootstrap, tool_envs
from storage.mcp import mcp_store

_SERVER = {"runtime": "python", "transport": "stdio", "command": "venv/bin/python", "args": ["server.py"]}


def _body(name: str, category: str) -> dict:
    return {"name": name, "label": name.title(), "description": f"{name} tools.", "version": "1.0.0",
            "category": category, "server": _SERVER, "credentials": {"type": "none"}}


def _too_deep(body: dict) -> str:
    return json.dumps(body)[:-1] + ', "deep": ' + "[" * 100_000 + "]" * 100_000 + "}"


# The three ways a manifest that is JSON stops the reader, and one that is not JSON.
BROKEN = {
    "a config row with no key": lambda body: json.dumps({**body, "config": [{"label": "Region"}]}),
    "a block of the wrong type": lambda body: json.dumps({**body, "server": "not a block"}),
    "JSON nested past the reader's limit": _too_deep,
    "not JSON": lambda body: "{nope",
}

# The kinds whose JSON does not load: the package is known by its folder alone.
_NOT_LOADED = {"JSON nested past the reader's limit", "not JSON"}

_INSTALLED = ("OtoDock could not read the tool {name}. "
              "No agent can use it until an admin installs it again.")
_BUNDLED = ("OtoDock could not read the tool {name}. "
            "It comes with OtoDock, and no agent can use it until an admin updates OtoDock.")


@pytest.fixture(autouse=True)
def _fresh():
    tool_envs.reset_for_tests()
    yield
    tool_envs.reset_for_tests()


def _write(root: Path, packages: dict[str, dict[str, str]]) -> None:
    for tree, folders in packages.items():
        for name, text in folders.items():
            (root / tree / name).mkdir(parents=True, exist_ok=True)
            (root / tree / name / "manifest.json").write_text(text)


def _scan(monkeypatch, root: Path, packages: dict[str, dict[str, str]]) -> dict:
    """``packages`` by tree, each a folder name and its manifest's text, read
    by the real scan over an MCPs folder of the test's own."""
    _write(root, packages)
    monkeypatch.setattr(config, "MCPS_DIR", root)
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {})
    monkeypatch.setattr(config, "PINNED_OTODOCK_VERSION", "0.0.0")
    return mcp_registry.scan_manifests()


@pytest.fixture
def told(monkeypatch):
    """Every notification the platform fires, as its keywords."""
    from services.notifications import notification_manager
    fired: list[dict] = []

    async def fire(**kw):
        fired.append(kw)
        return [{"id": "d1"}]
    monkeypatch.setattr(notification_manager, "fire_notification", fire)
    return fired


# ── 1 and 5: one list, named and told once, a bundled package the same way ──


# Where a package lives against its tool's name: its own folder, a folder of
# another name, and its own folder with a server name of its own.
_SHAPES = {"its own folder": ("broken-tool", ""), "another folder": ("broken-folder", ""),
           "a server name of its own": ("broken-tool", "broken-srv")}


@pytest.mark.parametrize("shape", list(_SHAPES))
@pytest.mark.parametrize("tree", ["community", "custom"])
@pytest.mark.parametrize("kind", list(BROKEN))
def test_a_package_that_cannot_be_read_is_left_out_named_and_told_once(
        temp_db, monkeypatch, tmp_path, caplog, told, tree, kind, shape):
    folder, server_name = _SHAPES[shape]
    good = _body("good-tool", tree)
    broken = {**_body("broken-tool", tree), **({"server_name": server_name} if server_name else {})}
    with caplog.at_level(logging.WARNING):
        found = _scan(monkeypatch, tmp_path, {tree: {"good-tool": json.dumps(good),
                                                     folder: BROKEN[kind](broken)}})
    # Known by the manifest's name when its JSON loads, by the folder when not.
    name = folder if kind in _NOT_LOADED else "broken-tool"
    assert set(found) == {"good-tool"} and mcp_registry.get_manifest("broken-tool") is None
    assert tool_envs.unreadable_names() == tool_envs.left_out() == {name}
    assert tool_envs.unreadable_folders() == {folder}
    if server_name and kind not in _NOT_LOADED:
        assert server_name in tool_envs.unreadable_keys()
    assert [r.levelno for r in caplog.records if folder in r.getMessage()] == [logging.WARNING]
    assert health_parts._tools() == health_parts.FAILED
    assert told == []                                  # the scan tells nobody: the start is not over
    assert asyncio.run(mcp_venv_bootstrap.tell_admins()) == "1 tools the start could not read named to the admins"
    # The tool by the name a person reads: its label when the JSON loads.
    tool = folder if kind in _NOT_LOADED else broken["label"]
    words = (_BUNDLED if tree == "custom" else _INSTALLED).format(name=tool)
    assert told == [{"title": "A tool could not be read", "body": words, "severity": "warning",
                     "scope": "admin", "source": "platform", "source_id": "tools/unreadable"}]

def test_every_package_left_out_is_named_on_the_health_page_and_in_one_notice(
        temp_db, monkeypatch, tmp_path, told):
    """A stranger reads one word for the tools, an admin reads their names,
    and the admins' one notice names each with what to do."""
    from app import app
    from auth.providers import create_session_jwt
    from core import drain
    from services.apps import app_compute
    from services.scheduler import scheduler
    health_parts.reset_for_tests()
    drain.reset_for_tests()
    monkeypatch.setattr(scheduler.get_scheduler(), "state", 1)
    monkeypatch.setattr(app_compute, "place", object)
    community = {"good-tool": json.dumps(_body("good-tool", "community"))}
    for i, kind in enumerate(BROKEN):
        community[f"left-{i}"] = BROKEN[kind](_body(f"left-{i}", "community"))
    bundled = {"bundled-left": BROKEN["a block of the wrong type"](_body("bundled-left", "custom"))}
    _scan(monkeypatch, tmp_path, {"custom": bundled, "community": community})

    client = TestClient(app)
    body = client.get("/health").json()
    assert (body["state"], body["ready"], body["parts"]["tools"]) == ("degraded", True, "failed")
    assert "left-0" not in client.get("/health").text, "a stranger reads no tool's name"
    admin = TestClient(app, cookies={"session": create_session_jwt(
        "user-admin", "admin@test.com", "Admin User", "admin")})
    parts = admin.get("/v1/admin/health").json()["parts"]
    assert (parts["tools"], parts["tools_failed"]) == (
        "failed", ["bundled-left", "left-0", "left-1", "left-2", "left-3"])
    assert asyncio.run(mcp_venv_bootstrap.tell_admins()) == "5 tools the start could not read named to the admins"
    (notice,) = told
    assert notice["body"] == (
        "OtoDock could not read these tools: Left-0, Left-1, left-2, left-3. "
        "No agent can use them until an admin installs them again. "
        + _BUNDLED.format(name="Bundled-Left"))
    health_parts.reset_for_tests()
    drain.reset_for_tests()


def test_a_package_read_again_at_the_next_boot_comes_back(temp_db, monkeypatch, tmp_path, told):
    broken = BROKEN["a config row with no key"](_body("broken-tool", "community"))
    _scan(monkeypatch, tmp_path, {"community": {"broken-tool": broken}})
    assert tool_envs.unreadable_names() == {"broken-tool"}
    found = _scan(monkeypatch, tmp_path, {"community": {"broken-tool": json.dumps(_body("broken-tool", "community"))}})
    assert set(found) == {"broken-tool"} and tool_envs.left_out() == frozenset()
    assert health_parts._tools() == health_parts.OK
    assert asyncio.run(mcp_venv_bootstrap.tell_admins()) is None and told == []


def test_a_package_of_one_tree_read_in_a_later_one_is_not_left_out(temp_db, monkeypatch, tmp_path):
    """The first tree that holds a name wins, as it always did for a
    manifest that is not JSON: a later readable one is used, and nothing is
    named."""
    found = _scan(monkeypatch, tmp_path, {
        "custom": {"twin-tool": BROKEN["a block of the wrong type"](_body("twin-tool", "custom"))},
        "community": {"twin-tool": json.dumps(_body("twin-tool", "community"))}})
    assert found["twin-tool"].category == "community" and tool_envs.left_out() == frozenset()



@pytest.mark.parametrize(("credentials", "provider"), [
    ({"type": "oauth2", "oauth": {"provider_id": "notion"}}, "notion"),
    ({"type": "none"}, ""),
    ("not a block", ""),
])
def test_a_left_out_package_keeps_the_provider_its_manifest_names(tmp_path, credentials, provider):
    """The sign-ins a left-out tool shares are of its own provider: the
    record keeps the one its manifest names, none when it names none, and
    cannot tell one when the JSON does not load."""
    path = tmp_path / "kept-tool" / "manifest.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"name": "kept-tool", "server": "not a block", "credentials": credentials}))
    assert mcp_manifest_store._left_out_package(path, "kept-tool", bundled=False).provider == provider
    path.write_text("{nope")
    assert mcp_manifest_store._left_out_package(path, "kept-tool", bundled=False).provider is None


def test_a_package_whose_json_does_not_load_is_known_by_its_folder(temp_db, monkeypatch, tmp_path):
    """With no JSON to read, nothing tells the scan the tool's own name: the
    folder names it, and a tool whose folder is not its name is not matched
    to its rows (the docs say so)."""
    _scan(monkeypatch, tmp_path, {"custom": {"x-mcp": "{nope"}})
    assert tool_envs.unreadable_names() == tool_envs.unreadable_folders() == {"x-mcp"}
    assert tool_envs.unreadable_reason("x-mcp").startswith("OtoDock could not read the tool x-mcp. ")

# ── 2: left out is not uninstalled ──────────────────────────────────────────


_AGENT = "left-out-agent"


# Where the left-out tool ``kept-tool`` lives: its own folder, a community
# folder of another name, and a bundled one (``custom/browser-mcp`` holds
# ``browser-control``): the readers compare the tool's name, a machine its
# folder.
_PLACES = [("community", "kept-tool"), ("community", "kept-folder"), ("custom", "kept-mcp")]


def _kept_world(monkeypatch, tmp_path, tree="community", folder="kept-tool") -> dict:
    """What an earlier boot left for ``kept-tool``, then a boot whose scan
    cannot read it: its state row, its agent's assignment, a person's stored
    account, a relayed subscription, its hosted instance, a machine's copy
    and a GitHub App's token file."""
    from services.oauth import github_apps
    from storage.agents import agent_store
    from storage.automation import webhook_subscription_store
    from storage.identity import credential_store
    agent_store.create_agent(_AGENT, "Left Out Agent")
    (config.AGENTS_DIR / _AGENT / "config").mkdir(parents=True, exist_ok=True)
    mcp_store.ensure_mcp_state("kept-tool", True)
    mcp_store.set_manager_enabled_mcps(_AGENT, ["kept-tool"])
    credential_store.set_user_credentials("user-admin", "kept-tool", {"KEPT_KEY": "v"}, "Work")
    sub = webhook_subscription_store.create_subscription(
        scope="user", owner="user-admin", agent=None, mcp_name="kept-tool", provider_id="kept-prov",
        account_label="Work", vendor_target="t", selected_events=["push"], selected_subevents={},
        signing_secret="s", created_by="user-admin", delivery_mode="relay")
    mcp_store.upsert_mcp_instance("kept-tool", {
        "instance_name": "Hosted by OtoDock", "field_values": {}, "agents": [], "assigned_to_all": True,
        "hosted_mode": "hosted", "managed_by": "system"})
    token_file = github_apps.app_token_dir("kept-prov") / "42.json"
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(json.dumps({"access_token": "t", "extra": {"installation_id": "42"}}))
    kept = {**_body("kept-tool", tree), "server_name": "kept"}
    trees: dict[str, dict[str, str]] = {"community": {"good-tool": json.dumps(_body("good-tool", "community"))}}
    trees.setdefault(tree, {})[folder] = BROKEN["a block of the wrong type"](kept)
    _scan(monkeypatch, tmp_path, trees)
    assert tool_envs.unreadable_names() == {"kept-tool"} and tool_envs.unreadable_folders() == {folder}
    return {"subscription": sub["id"], "token_file": token_file, "folder": folder, "tree": tree}


def _bound_to_the_left_out(names, installation_id, *, reach=None):
    """A standing binding of the installation for ``kept-tool`` alone."""
    return [{"mcp_name": "kept-tool"}] if "kept-tool" in names else []


@pytest.mark.parametrize(("tree", "folder"), _PLACES)
def test_a_package_left_out_keeps_everything_it_had(temp_db, monkeypatch, tmp_path, tree, folder):
    """Each pass that runs after the scan and reads by the registry, with
    the package the scan could not read: none deletes or revokes what
    belongs to its name. The next boot that reads it finds it all."""
    from app import app
    from auth.providers import create_session_jwt
    from services.billing import hosted_instances, relay_client
    from services.mcp import mcp_sync
    from services.oauth import github_apps
    from services.webhooks import relay_events
    from storage.automation import webhook_subscription_store
    from storage.identity import credential_store
    world = _kept_world(monkeypatch, tmp_path, tree, folder)

    # The hosted instances, with the relay on (the boot's subscriptions step).
    monkeypatch.setattr(relay_client, "system_relay_active", lambda: True)
    hosted_instances.reconcile_otodock_system_instances()
    # The relay's kinds: its keys cannot be read, so every kind comes on.
    assert relay_events.relay_kinds("kept-prov") is None
    # A machine's copy at a session start (and at an admin's sync).
    held = {folder: {"category": tree}, "old-tool": {"category": "community"}}
    assert mcp_sync._gone(held) == {"old-tool"} and mcp_sync._gone(held, gc=True) == {"old-tool"}
    # The GitHub App's token file, at the refresh worker's tick and at a reap.
    monkeypatch.setattr(github_apps, "standing_bindings", _bound_to_the_left_out)
    raw = json.loads(world["token_file"].read_text())
    assert github_apps.remint_file(world["token_file"], raw, provider_id="kept-prov") is None
    assert github_apps.reap_if_orphan("kept-prov", 42) is False
    # A manager saves the agent's tools while it is out.
    admin = TestClient(app, cookies={"session": create_session_jwt(
        "user-admin", "admin@test.com", "Admin User", "admin")})
    assert admin.put(f"/v1/agents/{_AGENT}/mcps", json={"mcps": []}).status_code == 200

    assert (mcp_store.get_mcp_state("kept-tool") or {}).get("enabled") is True
    assert mcp_store.get_manager_enabled_mcps(_AGENT) == ["kept-tool"]
    assert [a["account_label"] for a in credential_store.list_user_accounts("user-admin", "kept-tool")] == ["Work"]
    assert webhook_subscription_store.get_subscription(world["subscription"]) is not None
    assert mcp_store.get_system_instance("kept-tool") is not None
    assert world["token_file"].is_file()


def test_without_the_left_out_list_those_passes_remove_what_a_gone_tool_had(temp_db, monkeypatch, tmp_path):
    """The guards' control: a tool the platform no longer has at all is
    still cleaned up as before."""
    from services.billing import hosted_instances, relay_client
    from services.mcp import mcp_sync
    from services.oauth import github_apps
    from services.webhooks import relay_events
    world = _kept_world(monkeypatch, tmp_path)
    tool_envs.reset_for_tests()
    monkeypatch.setattr(relay_client, "system_relay_active", lambda: True)
    hosted_instances.reconcile_otodock_system_instances()
    assert mcp_store.get_system_instance("kept-tool") is None
    assert relay_events.relay_kinds("kept-prov") == []
    assert mcp_sync._gone({"kept-tool": {"category": "community"}}) == {"kept-tool"}
    monkeypatch.setattr(github_apps, "standing_bindings", _bound_to_the_left_out)
    raw = json.loads(world["token_file"].read_text())
    assert github_apps.remint_file(world["token_file"], raw, provider_id="kept-prov") is None
    assert not world["token_file"].is_file()


# ── 3: a new session is told ────────────────────────────────────────────────


@pytest.mark.parametrize(("tree", "folder"), _PLACES)
def test_a_session_of_an_agent_that_has_the_tool_is_told_why_it_is_missing(
        temp_db, monkeypatch, tmp_path, tree, folder):
    _kept_world(monkeypatch, tmp_path, tree, folder)
    mcp_store.ensure_mcp_state("good-tool", True)
    mcp_store.set_mcp_enabled("good-tool", True)
    mcp_store.set_manager_enabled_mcps(_AGENT, ["good-tool", "kept-tool"])
    (config.AGENTS_DIR / _AGENT / "config" / "agent.md").write_text("You are a test agent.")
    _path, _env, excluded, _bundles, _keys = mcp_registry.build_session_mcp_config(_AGENT, "user-admin")
    words = (_BUNDLED.format(name="Kept-Tool").replace(", and no agent can use it until an admin updates",
                                                       ", so an admin needs to update")
             if tree == "custom" else _INSTALLED.format(name="Kept-Tool").replace(
                 "No agent can use it until an admin installs it again.", "An admin needs to install it again."))
    assert excluded == {"kept-tool": words} == {"kept-tool": tool_envs.unreadable_reason("kept-tool")}
    prompt = config.build_agent_prompt(_AGENT, username="ada", role="manager", excluded_mcps=excluded) or ""
    assert "# Unavailable Tools" in prompt and f"- **kept-tool**: {words}" in prompt
    # An agent that does not have it is told nothing of it.
    mcp_store.set_manager_enabled_mcps(_AGENT, ["good-tool"])
    assert mcp_registry.build_session_mcp_config(_AGENT, "user-admin")[2] == {}



def test_a_session_is_told_nothing_of_a_left_out_tool_the_platform_switched_off(temp_db, monkeypatch, tmp_path):
    """An admin's off holds for a tool left out too: no session is told of
    it, and the relay asks for nothing on its behalf."""
    from services.webhooks import relay_events
    _kept_world(monkeypatch, tmp_path)
    mcp_store.set_mcp_enabled("kept-tool", False)
    (config.AGENTS_DIR / _AGENT / "config" / "agent.md").write_text("You are a test agent.")
    assert mcp_registry.build_session_mcp_config(_AGENT, "user-admin")[2] == {}
    assert relay_events.relay_kinds("kept-prov") == []


@pytest.mark.parametrize("picked", [True, False])
def test_an_outside_person_is_told_of_a_left_out_tool_only_when_it_was_picked_for_them(
        temp_db, monkeypatch, tmp_path, picked):
    """The sentence says what state the install is in, and the tool can be a
    company's own: an outside person reads it only for a tool a manager
    picked for outside people."""
    from services.mcp.outside_picks import OutsidePicks, ToolPick
    _kept_world(monkeypatch, tmp_path)
    (config.AGENTS_DIR / _AGENT / "config" / "agent.md").write_text("You are a test agent.")
    picks = OutsidePicks(tools={"kept-tool": ToolPick(access="read")} if picked else {})
    excluded = mcp_registry.build_session_mcp_config(_AGENT, None, external=True, outside_picks=picks)[2]
    assert ("kept-tool" in excluded) is picked

# ── 4: a session taken back is told ─────────────────────────────────────────


@pytest.mark.parametrize(("tree", "folder"), _PLACES)
def test_a_call_to_a_tool_left_out_is_refused_and_no_credential_is_handed_out(
        temp_db, monkeypatch, tmp_path, tree, folder):
    from core.credentials import mcp_gateway
    looked_up: list = []
    monkeypatch.setattr(mcp_gateway, "credential", lambda sid, mcp: looked_up.append(mcp))
    _kept_world(monkeypatch, tmp_path, tree, folder)
    for key in ("kept-tool", "kept"):                  # its name, and its server's name in a config
        out = asyncio.run(mcp_gateway.prepare_forward("s-1", key, "POST", "/mcp", b"", []))
        assert out == mcp_gateway.Refusal("unreadable", tool_envs.unreadable_reason("kept-tool")), key
        assert "Kept-Tool" in out.detail
    assert looked_up == []
    asyncio.run(mcp_gateway.prepare_forward("s-1", "good-tool", "POST", "/mcp", b"", []))
    assert looked_up == ["good-tool"]



@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "client"), [
    ("dontAsk", "dashboard"), ("autoReview", "dashboard"), ("plan", "dashboard"), ("ask", "dashboard"),
    ("auto", "task"), ("auto", "phone"),
])
async def test_the_hook_refuses_a_left_out_tools_function_before_any_tier(mode, client, monkeypatch):
    """A session a paired computer kept through a restart still runs the
    tool's program, past the gateway: the permission hook refuses each of
    its functions with the same sentence, in every mode and with nobody to
    ask, before it reads a tier (with no manifest no tier would hold)."""
    import uuid

    from api.hooks.hooks import decide_tool_permission
    from auth.path_policy import SecurityContext
    from core.session import session_state
    from services.mcp import mcp_permissions
    read: list = []
    monkeypatch.setattr(mcp_permissions, "resolve_tool_tier", lambda *a: read.append(a) or "open")
    tool_envs.note_unreadable([tool_envs.Unreadable(name="kept-tool", folder="kept-mcp", label="Kept Tool",
                                                    keys=frozenset({"kept-tool", "kept-srv"}))])
    sid = str(uuid.uuid4())
    session_state.register_session_state(sid, mode, SecurityContext(
        role="manager", username="alice", agent="support", is_admin_agent=False, session_scope="user"))
    session_state._sessions.setdefault(sid, {"created": True, "message_count": 0})["client_type"] = client
    try:
        for tool in ("mcp__kept-tool__read_mail", "mcp__kept-srv__read_mail", "mcp__kept_srv__read_mail"):
            decision = await decide_tool_permission(sid, tool, {"q": "x"})
            assert decision == {"decision": "deny", "reason": tool_envs.unreadable_reason("kept-tool")}, tool
        assert read == []
    finally:
        session_state.cleanup_session_permission_state(sid)
        session_state._sessions.pop(sid, None)


@pytest.mark.asyncio
async def test_the_hooks_refusal_leaves_every_other_tool_to_its_tier(monkeypatch):
    """With one package left out, a function of another tool is not refused
    by that gate: its tier is read and decides, as with nothing left out."""
    import uuid

    from api.hooks.hooks import decide_tool_permission
    from auth.path_policy import SecurityContext
    from core.session import session_state
    from services.mcp import mcp_permissions
    read: list = []
    monkeypatch.setattr(mcp_permissions, "resolve_tool_tier", lambda *a: read.append(a) or "open")
    tool_envs.note_unreadable([tool_envs.Unreadable(name="kept-tool", folder="kept-mcp", label="Kept Tool",
                                                    keys=frozenset({"kept-tool", "kept-srv"}))])
    sid = str(uuid.uuid4())
    session_state.register_session_state(sid, "dontAsk", SecurityContext(
        role="manager", username="alice", agent="support", is_admin_agent=False, session_scope="user"))
    session_state._sessions.setdefault(sid, {"created": True, "message_count": 0})["client_type"] = "dashboard"
    try:
        decision = await decide_tool_permission(sid, "mcp__other-tool__read_mail", {"q": "x"})
        assert decision["decision"] == "allow", decision
        assert read and read[0][0] == "other-tool"
    finally:
        session_state.cleanup_session_permission_state(sid)
        session_state._sessions.pop(sid, None)


@pytest.mark.asyncio
async def test_an_install_over_a_left_out_package_keeps_its_folder_and_its_switch(temp_db, monkeypatch, tmp_path):
    """The admins' notice says to install the tool again: that install takes
    the tool's own folder (none is left broken beside the new one) and keeps
    the switch an admin set, as an update would."""
    from services.community import community_installer
    _scan(monkeypatch, tmp_path, {"community": {
        "kept-folder": BROKEN["a block of the wrong type"](_body("kept-tool", "community"))}})
    mcp_store.ensure_mcp_state("kept-tool", False)
    mcp_store.set_mcp_enabled("kept-tool", False)             # an admin's off
    incoming = tmp_path / "upload" / "kept-tool"
    incoming.mkdir(parents=True)
    (incoming / "README.md").write_text("Kept.\n")
    (incoming / "manifest.json").write_text(json.dumps({
        "name": "kept-tool", "label": "Kept Tool", "description": "Kept tools.", "version": "2.0.0",
        "category": "community", "server": {"runtime": "none", "transport": "none"}, "skills": []}))
    await community_installer.install_from_extracted_folder(incoming)
    assert sorted(p.name for p in (tmp_path / "community").iterdir()) == ["kept-folder"]
    assert mcp_registry.get_manifest("kept-tool").version == "2.0.0"
    assert (mcp_store.get_mcp_state("kept-tool") or {}).get("enabled") is False
    assert tool_envs.left_out() == frozenset()


@pytest.mark.asyncio
async def test_an_install_over_a_left_out_package_that_never_had_a_switch_switches_it_on(
        temp_db, monkeypatch, tmp_path):
    """A first install cut short leaves a folder the start cannot read and
    no state row: the next install switches the tool on, as a first install
    does."""
    from services.community import community_installer
    _scan(monkeypatch, tmp_path, {"community": {
        "kept-folder": BROKEN["a block of the wrong type"](_body("kept-tool", "community"))}})
    assert mcp_store.get_mcp_state("kept-tool") is None
    incoming = tmp_path / "upload" / "kept-tool"
    incoming.mkdir(parents=True)
    (incoming / "README.md").write_text("Kept.\n")
    (incoming / "manifest.json").write_text(json.dumps({
        "name": "kept-tool", "label": "Kept Tool", "description": "Kept tools.", "version": "2.0.0",
        "category": "community", "server": {"runtime": "none", "transport": "none"}, "skills": []}))
    await community_installer.install_from_extracted_folder(incoming)
    assert sorted(p.name for p in (tmp_path / "community").iterdir()) == ["kept-folder"]
    assert (mcp_store.get_mcp_state("kept-tool") or {}).get("enabled") is True

# ── 6: an install or an update still refuses it ─────────────────────────────


@pytest.mark.parametrize("kind", list(BROKEN))
def test_an_install_still_refuses_a_manifest_that_cannot_be_read(temp_db, monkeypatch, tmp_path, kind):
    """The guard is the boot's scan alone: the install refuses each kind
    before a file moves, and the package check says no."""
    from services.community import community_installer, package_check
    monkeypatch.setattr(config, "MCPS_DIR", tmp_path / "mcps")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    (incoming / "manifest.json").write_text(BROKEN[kind](_body("broken-tool", "community")))
    (incoming / "server.py").write_text("print('hi')\n")
    with pytest.raises(Exception) as refused:
        asyncio.run(community_installer.install_from_extracted_folder(incoming))
    assert type(refused.value).__name__ in _INSTALL_REFUSES[kind]
    assert not (tmp_path / "mcps" / "community" / "broken-tool").exists()
    try:
        checked = package_check.check_package(incoming)
    except Exception as exc:  # noqa: BLE001  # a raise is the check's refusal too
        checked = {"ok": False, "raised": type(exc).__name__}
    assert checked["ok"] is False


# How the install refuses each kind today (the route answers the exception).
_INSTALL_REFUSES = {
    "a config row with no key": {"HTTPException"},
    "a block of the wrong type": {"HTTPException"},
    "JSON nested past the reader's limit": {"RecursionError"},
    "not JSON": {"HTTPException"},
}
