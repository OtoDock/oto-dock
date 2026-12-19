"""Characterization of the MCP admin and agent routes over a fixture catalog:
the MCP Servers list as an admin and a creator see it, the answers of enable,
disable, the tool filter, network access and hosting mode (refusals with their
status and sentence), and what an agent is handed (its MCPs, its skills and its
SSH hosts), each answer recorded through FastAPI's client against real rows.
A module split moves these routes and their helpers to other modules, and every
answer here stays the same; a change of an answer records its golden again,
with the reason in the commit. Only the boundaries are faked, where they live:
Docker's container calls, the catalog's icon reads, the relay and the machines'
install ahead. The catalog is this file's own, never the shipped ``mcps/`` tree."""
import json
import struct
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
from api.mcp import mcps as mcps_api
from auth import oauth_providers
from auth.path_policy import SecurityContext
from auth.providers import UserContext, get_current_user
from core import placement
from core.config import deployment
from core.session import session_state
from services.community import community_icons
from services.mcp import (
    docker_manager,
    mcp_manifest_store,
    mcp_registry,
    mcp_session_filter,
    mcp_updater,
)
from services.remote import tools_ahead
from services.webhooks import relay_events
from storage.agents import agent_store
from storage.identity import credential_store
from storage.mcp import mcp_store
from tests.fixtures.characterization.golden_master import check_golden

AGENT = "char-mcps"
OTHER = "char-mcps-other"
_STDIO = {"runtime": "python", "transport": "stdio", "command": "venv/bin/python", "args": ["server.py"]}
_DOCKER = {"runtime": "docker", "transport": "http", "port": 8961,
           "url_template": "http://${docker_mcp_host}:${port}", "service_name": "char-docker-svc"}
_SSH_FIELDS = [{"key": "name", "label": "Host Name"}, {"key": "host", "label": "Host / IP", "required": True},
               {"key": "port", "label": "Port", "input_type": "number", "default": "22"},
               {"key": "username", "label": "Username"}, {"key": "key_name", "label": "SSH Key",
                                                          "input_type": "ssh_key_select"}]
_OAUTH = {
    "provider_id": "char-mcps-oauth", "flows": ["authorization_code"],
    "authorization_url": "https://auth.example.test/authorize", "token_url": "https://auth.example.test/token",
    "services": [{"key": "mail", "label": "Mail", "description": "d", "scopes": ["mail.read"]}],
}


def _m(label: str, category: str = "custom", **over) -> dict:
    return {"label": label, "description": f"{label} tools.", "version": "1.0.0", "category": category,
            "server": _STDIO, "credentials": {"type": "none"}, **over}


def _skill(skill_id: str, **kw) -> dict:
    return {"id": skill_id, "file": f"skills/{skill_id}.md", "description": f"About {skill_id}.", **kw}


# The tree a manifest sits in decides its scan order and its default state.
_CUSTOM = {
    "char-core": _m("Core One", "core", skills=[_skill("char-core-guide", default_exclude_from=["task"])]),
    "delegation-mcp": _m("Delegation", "core", skills=[_skill("delegation-guide", loading="always")]),
    "char-tools": _m(
        "Char Tools", author="Char Author", author_url="https://author.example.test",
        config=[{"key": "CHAR_MODE", "label": "Mode", "default": "fast"}, {"key": "CHAR_LIMIT", "default": 5}],
        tool_filter={"arg_name": "--enabled-tools"},
        network_targets=[{"source": "config", "host_key": "CHAR_HOST", "port_default": 9100}],
        skills=[_skill("char-guide"), _skill("char-phone-off", default_exclude_from=["phone"]),
                _skill("char-row-off")]),
    "char-docker": _m("Char Docker", server={**_DOCKER, "image": "char/docker:1.0"},
                      tool_filter={"arg_name": "--enabled-tools"}),
    "char-sleepy": _m("Char Sleepy", server={**_DOCKER, "port": 8962, "service_name": "char-sleepy-svc"}),
    "char-broken": _m("Char Broken", server={**_DOCKER, "port": 8963, "service_name": "char-broken-svc"}),
    "char-exit": _m("Char Exit", server={**_DOCKER, "port": 8964, "service_name": "char-exit-svc"},
                    network_exit=True),
    "char-infra": _m("Char Infra", credentials={"type": "infra", "label": "Infra Key", "fields": [
        {"key": "CHAR_TOKEN", "label": "Token", "input_type": "password"}, {"key": "CHAR_URL", "label": "URL"}]}),
    "char-peruser": _m("Char Per User", credentials={
        "type": "per_user", "label": "Per User", "service_account": True,
        "fields": [{"key": "USER_TOKEN", "label": "Token", "input_type": "password"}]},
        config=[{"key": "PER_SERVER", "label": "Server", "default": "https://per.example.test",
                 "user_overridable": True}, {"key": "PER_LIMIT", "label": "Limit", "default": "5"}]),
    "char-oauth": _m("Char OAuth", server={"runtime": "none", "transport": "streamable_http",
                                           "url_template": "https://vendor.example.test/mcp"},
                     credentials={"type": "per_user", "label": "OAuth Account", "oauth": _OAUTH}),
    "char-hosted": _m("Char Hosted", assignment_mode="explicit",
                      instances={"delivery": "env", "fields": [{"key": "VENDOR_KEY", "secret": True}]},
                      hosted={"oauth_app": {"available": True, "default_mode": "self_managed"}}),
    "char-explicit": _m("Char Explicit", assignment_mode="explicit", skills=[_skill("char-explicit-guide")],
                        instances={"delivery": "env", "max_instances": 2,
                                   "fields": [{"key": "INST_HOST", "label": "Host", "required": True},
                                              {"key": "INST_KEY", "label": "Key", "secret": True}]}),
    "char-unauth": _m("Char Unauthorized", assignment_mode="explicit",
                      instances={"delivery": "env", "fields": [{"key": "K"}]}),
    "char-cap-hidden": _m("Char Hidden", requires_capability="no_such_capability"),
    "ssh-hosts": _m("SSH", assignment_mode="explicit", instances={"delivery": "none", "fields": _SSH_FIELDS}),
}
_COMMUNITY = {
    "char-comm-icon": _m("Comm Icon", "community"),
    "char-comm-catalog": _m("Comm Catalog", "community"),
    "char-comm-plain": _m("Comm Plain", "community", assignment_mode="explicit",
                          instances={"delivery": "env", "fields": [{"key": "K"}]}),
}
_SKILLS = {
    "char-pkg": _m("Skill Package", "skill", server={"runtime": "none", "transport": "none"},
                   skills=[_skill("char-pkg-guide", loading="always")]),
    "char-pkg-free": _m("Skill Free", "skill", server={"runtime": "none", "transport": "none"},
                        skills=[_skill("char-free-guide", default_exclude_from=["external"])]),
}
CATALOG = {"custom": _CUSTOM, "community": _COMMUNITY, "skills": _SKILLS}

# What Docker answers per MCP: (the container's status, its running images).
_CONTAINERS = {"char-docker": ("running", ["char/docker:0.9"]), "char-sleepy": ("stopped", []),
               "char-exit": ("running", [])}
_START_FAILS = {"char-broken"}
# A 256x256 PNG's header: what the icon check reads.
_ICON = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0d" + b"IHDR" + struct.pack(">II", 256, 256) + b"\x08\x06\x00\x00\x00"

ADMIN = UserContext(sub="user-admin", email="admin@test.com", name="Admin User", role="admin")
CREATOR = UserContext(sub="user-manager", email="manager@test.com", name="Manager User", role="creator",
                      agents=[AGENT], agent_roles={AGENT: "manager"})
MANAGER = UserContext(sub="user-viewer", email="viewer@test.com", name="Viewer User", role="member",
                      agents=[AGENT], agent_roles={AGENT: "manager"})
VIEWER = UserContext(sub="user-viewer2", email="viewer2@test.com", name="Viewer Two", role="member",
                     agents=[AGENT], agent_roles={AGENT: "viewer"})
SESSION = UserContext(sub="user-admin", email="", name="", role="admin", agents=[AGENT],
                      agent_roles={AGENT: "manager"}, is_api_key=True, session_id="sid-char-none", agent=AGENT)


def _write_catalog(root, trees: dict) -> None:
    for tree, manifests in trees.items():
        for name, body in manifests.items():
            folder = root / tree / name
            (folder / "skills").mkdir(parents=True)
            (folder / "manifest.json").write_text(json.dumps({"name": name, **body}))
            for skill in body.get("skills", []):
                (folder / skill["file"]).write_text(
                    f"---\nname: {skill['id']}\ndescription: indexed\n---\n\n# {skill['id']}\n\nBody.\n")


@pytest.fixture
def world(temp_db, monkeypatch, tmp_path):
    """The catalog scanned, two agents with their MCPs, rows behind each
    route, a client whose caller the test sets, and what the boundaries
    were asked."""
    root = tmp_path / "mcps"
    _write_catalog(root, CATALOG)
    (root / "community" / "char-comm-icon" / "icon.png").write_bytes(_ICON)
    (root / "skills" / "char-pkg" / "scripts").mkdir()
    (root / "skills" / "char-pkg" / "scripts" / "run.sh").write_text("echo run\n")
    monkeypatch.setattr(config, "MCPS_DIR", root)
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {})
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: False)
    mcp_registry.scan_manifests()

    told: list = []

    def _recorder(kind: str, answer=None):
        def _call(*args, **kwargs):
            told.append([kind, *args, *(f"{k}={v}" for k, v in sorted(kwargs.items()))])
            return answer
        return _call

    def _start(manifest, *, force_recreate: bool = False) -> bool:
        told.append(["start_container", manifest.name, f"force_recreate={force_recreate}"])
        return manifest.name not in _START_FAILS

    def _restart(manifest, *, start_exited: bool = False) -> bool:
        told.append(["restart_container", manifest.name, f"start_exited={start_exited}"])
        return True

    def _stop(manifest) -> bool:
        told.append(["stop_container", manifest.name])
        return True

    monkeypatch.setattr(docker_manager, "container_state",
                        lambda m: _CONTAINERS.get(m.name, (docker_manager.NOT_FOUND, [])))
    monkeypatch.setattr(docker_manager, "start_container", _start)
    monkeypatch.setattr(docker_manager, "restart_container", _restart)
    monkeypatch.setattr(docker_manager, "stop_container", _stop)
    # The open exits are the process's own: the route's change is undone.
    monkeypatch.setattr(mcp_session_filter, "_open_exits", mcp_session_filter._open_exits)
    monkeypatch.setattr(community_icons, "catalog_icon_known", lambda name: name == "char-comm-catalog")
    monkeypatch.setattr(community_icons, "warm_registry", _recorder("warm_registry"))
    monkeypatch.setattr(relay_events, "sync_providers_of_mcp_soon", _recorder("relay_sync"))
    monkeypatch.setattr(tools_ahead, "after_tool_change", _recorder("tools_ahead_tool_change"))

    # The agents' rows; their folders' history (the created hook's git work)
    # is no part of these answers.
    monkeypatch.setattr(agent_store, "_created_hooks", [])
    agent_store.create_agent(AGENT, "Char MCPs")
    agent_store.create_agent(OTHER, "Char MCPs Other")
    for name in ("char-comm-icon", "char-comm-catalog", "char-pkg", "char-pkg-free"):
        mcp_store.set_mcp_enabled(name, True)
    mcp_store.set_mcp_enabled("char-broken", False)
    mcp_store.set_manager_enabled_mcps(AGENT, [
        "char-core", "delegation-mcp", "char-tools", "char-docker", "char-infra", "char-peruser", "char-oauth",
        "char-explicit", "char-comm-icon", "char-pkg", "ssh-hosts", "char-hosted"])
    mcp_store.set_manager_enabled_mcps(OTHER, ["char-tools", "char-sleepy", "char-comm-catalog"])
    mcp_store.set_mcp_config_values("char-tools", {"CHAR_LIMIT": "9", "CHAR_HOST": "192.0.2.5"})
    mcp_store.set_tool_filter_regex("char-tools", "^safe_")
    mcp_store.set_agent_skill(AGENT, "char-row-off", enabled=False, exclude_from=[])
    mcp_store.set_agent_skill(AGENT, "char-guide", enabled=True, exclude_from=["task", "phone"])
    credential_store.set_infra_credentials("char-infra", {"CHAR_TOKEN": "infra-secret"})
    mcp_store.upsert_mcp_instance("char-explicit", {
        "instance_name": "own", "agents": [AGENT], "field_values": {"INST_HOST": "192.0.2.20", "INST_KEY": "k"}})
    mcp_store.upsert_mcp_instance("char-hosted", {
        "instance_name": "all", "assigned_to_all": True, "field_values": {"VENDOR_KEY": "v"}})
    mcp_store.upsert_mcp_instance("char-unauth", {
        "instance_name": "elsewhere", "agents": [OTHER], "field_values": {"K": "x"}})
    for inst_name, values, agents, to_all in (
        ("prod", {"name": "prod", "host": "192.0.2.10", "port": "2222", "username": "root",
                  "key_name": "prod_key"}, [AGENT], False),
        ("bare", {"host": " 192.0.2.11 "}, [], True),
        ("no-host", {"name": "nohost", "username": "x"}, [AGENT], False),
        ("other", {"name": "other", "host": "192.0.2.12"}, [OTHER], False),
    ):
        mcp_store.upsert_mcp_instance("ssh-hosts", {"instance_name": inst_name, "field_values": values,
                                                    "agents": agents, "assigned_to_all": to_all})

    caller = {"user": ADMIN}
    app = FastAPI()
    app.include_router(mcps_api.router)
    app.dependency_overrides[get_current_user] = lambda: caller["user"]
    client = TestClient(app)

    def call(method: str, path: str, user: UserContext = ADMIN, **kw) -> dict:
        caller["user"] = user
        resp = client.request(method, path, **kw)
        return {"status": resp.status_code, "body": resp.json()}

    told.clear()
    yield SimpleNamespace(call=call, told=told, tmp=str(tmp_path))
    oauth_providers.clear_manifest_cache()


def _check(world, name: str, value) -> None:
    """The golden compare, with the test's temp folder named."""
    check_golden(f"mcps-api/{name}", json.loads(json.dumps(value).replace(world.tmp, "<TMP>")))


def _refusal(answer: dict) -> list:
    return [answer["status"], answer["body"].get("detail")]


# ── the MCP Servers list ─────────────────────────────────────────────────────


def test_the_list_carries_the_tools_network_sentence_while_they_share_one(world):
    from services.containers import tool_network
    tool_network.reset_for_tests(own="")
    assert world.call("GET", "/v1/admin/mcps")["body"]["tools_network_notice"] == tool_network.SHARED_NOTICE
    tool_network.reset_for_tests(own="0123456789ab")
    assert world.call("GET", "/v1/admin/mcps")["body"]["tools_network_notice"] == ""


def test_the_list_as_an_admin(world, monkeypatch):
    got = {"answer": world.call("GET", "/v1/admin/mcps"), "told": list(world.told)}
    # A containerized install: an image-less container is the operator's, never probed.
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: True)
    got["containerized_docker_fields"] = {
        m["name"]: {k: v for k, v in m.items() if k.startswith("docker_")}
        for m in world.call("GET", "/v1/admin/mcps")["body"]["mcps"] if m["runtime"] == "docker"}
    _check(world, "list-admin", got)


def test_the_list_names_the_settings_each_person_may_set(world):
    """The admin's form says beside such a field that its value is a
    default, not a limit."""
    [m] = [m for m in world.call("GET", "/v1/admin/mcps")["body"]["mcps"] if m["name"] == "char-peruser"]
    assert {f["key"]: f["user_overridable"] for f in m["config_fields"]} == {
        "PER_SERVER": True, "PER_LIMIT": False}
    assert "server_config_fields" not in m


def test_the_list_refuses_a_creator(world):
    _check(world, "list-creator", {
        "creator": _refusal(world.call("GET", "/v1/admin/mcps", CREATOR)),
        "member": _refusal(world.call("GET", "/v1/admin/mcps", MANAGER)),
        "session_token": _refusal(world.call("GET", "/v1/admin/mcps", SESSION)),
    })


# ── enable and disable ───────────────────────────────────────────────────────


def test_enable_answers_the_containers_start(world):
    got = {}
    for name in ("char-tools", "char-docker", "char-broken", "char-nobody"):
        got[name] = world.call("PATCH", f"/v1/admin/mcps/{name}/enable")
    got["creator"] = _refusal(world.call("PATCH", "/v1/admin/mcps/char-tools/enable", CREATOR))
    got["states"] = {n: mcp_store.get_mcp_state(n)["enabled"] for n in ("char-tools", "char-docker", "char-broken")}
    got["told"] = world.told
    _check(world, "enable", got)


def test_disable_refusals_and_answers(world):
    got = {
        "unknown": _refusal(world.call("PATCH", "/v1/admin/mcps/char-nobody/disable")),
        "core": _refusal(world.call("PATCH", "/v1/admin/mcps/char-core/disable")),
        "creator": _refusal(world.call("PATCH", "/v1/admin/mcps/delegation-mcp/disable", CREATOR)),
        "disableable_core": world.call("PATCH", "/v1/admin/mcps/delegation-mcp/disable"),
        "container": world.call("PATCH", "/v1/admin/mcps/char-docker/disable"),
    }
    got["states"] = {n: mcp_store.get_mcp_state(n)["enabled"] for n in ("char-core", "delegation-mcp", "char-docker")}
    got["told"] = world.told
    _check(world, "disable", got)


# ── the tool filter, network access and hosting mode ─────────────────────────


def test_the_tool_filter(world):
    put = "/v1/admin/mcps/{}/tool-filter"
    got = {
        "unknown": _refusal(world.call("PUT", put.format("char-nobody"), json={"regex": "x"})),
        "undeclared": _refusal(world.call("PUT", put.format("char-core"), json={"regex": "x"})),
        "line_break": _refusal(world.call("PUT", put.format("char-tools"), json={"regex": "a\nb"})),
        "odd_backslashes": _refusal(world.call("PUT", put.format("char-tools"), json={"regex": "a\\"})),
        "creator": _refusal(world.call("PUT", put.format("char-tools"), CREATOR, json={"regex": "x"})),
        "stdio": world.call("PUT", put.format("char-tools"), json={"regex": "  ^read_|^list_  "}),
        "container_cleared": world.call("PUT", put.format("char-docker"), json={"regex": ""}),
    }
    got["stored"] = {n: mcp_store.get_mcp_state(n)["tool_filter_regex"] for n in ("char-tools", "char-docker")}
    got["told"] = world.told
    _check(world, "tool-filter", got)


def test_network_access(world, monkeypatch):
    put = "/v1/admin/mcps/{}/network-access"
    got = {
        "unknown": _refusal(world.call("PUT", put.format("char-nobody"), json={"enabled": True})),
        "no_targets": _refusal(world.call("PUT", put.format("char-core"), json={"enabled": True})),
        "creator": _refusal(world.call("PUT", put.format("char-tools"), CREATOR, json={"enabled": True})),
        "config_word": _refusal(world.call("PUT", "/v1/admin/mcps/char-tools/config",
                                           json={"values": {"_network_access": "maybe"}})),
        "targets_off": world.call("PUT", put.format("char-tools"), json={"enabled": False}),
        "targets_on_by_config": world.call("PUT", "/v1/admin/mcps/char-tools/config",
                                           json={"values": {"_network_access": "true", "CHAR_MODE": "slow"}}),
    }
    # A network exit's container is recreated when it runs; refused while an update runs.
    got["exit_on"] = world.call("PUT", put.format("char-exit"), json={"enabled": True})
    got["exit_noted_open"] = "char-exit" in mcp_session_filter._open_exits
    got["exit_stored"] = mcp_store.get_mcp_config_values("char-exit")
    monkeypatch.setattr(mcp_updater, "update_running", lambda name: name == "char-exit")
    got["exit_while_updating"] = _refusal(world.call("PUT", put.format("char-exit"), json={"enabled": False}))
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    got["hosted_otodock"] = _refusal(world.call("PUT", put.format("char-tools"), json={"enabled": True}))
    got["stored"] = mcp_store.get_mcp_config_values("char-tools")
    got["told"] = world.told
    _check(world, "network-access", got)


def test_hosting_mode(world):
    put = "/v1/admin/mcps/{}/hosted-service-mode"
    got = {
        "unknown": _refusal(world.call("PUT", put.format("char-nobody"), json={"mode": "hosted"})),
        "no_hosted_block": _refusal(world.call("PUT", put.format("char-tools"), json={"mode": "hosted"})),
        "bad_mode": _refusal(world.call("PUT", put.format("char-hosted"), json={"mode": "relay"})),
        "creator": _refusal(world.call("PUT", put.format("char-hosted"), CREATOR, json={"mode": "hosted"})),
        "hosted": world.call("PUT", put.format("char-hosted"), json={"mode": "hosted"}),
    }
    got["stored"] = mcp_store.get_mcp_config_values("char-hosted")
    got["listed_mode"] = next(m.get("hosted_oauth_mode") for m in world.call("GET", "/v1/admin/mcps")["body"]["mcps"]
                              if m["name"] == "char-hosted")
    _check(world, "hosting-mode", got)


# ── what an agent is handed ──────────────────────────────────────────────────


def test_the_agents_mcps(world):
    path = f"/v1/agents/{AGENT}/mcps"
    got = {
        "admin": world.call("GET", path),
        "admin_with_unauthorized": world.call("GET", path, params={"include_unauthorized": "true"}),
        "creator_manager": world.call("GET", path, CREATOR),
        "member_manager_with_unauthorized": world.call("GET", path, MANAGER, params={"include_unauthorized": "true"}),
        "viewer": _refusal(world.call("GET", path, VIEWER)),
        "told": world.told,
    }
    _check(world, "agent-mcps", got)


def test_the_agents_skills(world):
    _check(world, "agent-skills", {
        "admin": world.call("GET", f"/v1/agents/{AGENT}/skills"),
        "other_agent": world.call("GET", f"/v1/agents/{OTHER}/skills"),
        "viewer": _refusal(world.call("GET", f"/v1/agents/{AGENT}/skills", VIEWER)),
    })


def test_the_agents_ssh_hosts(world, monkeypatch):
    path = f"/v1/agents/{AGENT}/ssh-hosts"
    # A live session of the agent, judged on the person's acting role, on the
    # Windows computer it names.
    windows = placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id="m",
                                              satellite_version="0.5.215", os="windows")
    monkeypatch.setitem(session_state._session_security, "sid-char-live", SecurityContext(
        role="editor", username="viewer", agent=AGENT, is_admin_agent=False, placement=windows))

    def _session(role: str) -> UserContext:
        return UserContext(sub="user-viewer", email="", name="", role="member", agents=[AGENT],
                           agent_roles={AGENT: role}, is_api_key=True, session_id="sid-char-live", agent=AGENT)

    _check(world, "ssh-hosts", {
        "live_editor_session": world.call("GET", path, _session("editor"), params={"target_os": "windows"}),
        "live_viewer_session": _refusal(world.call("GET", path, _session("viewer"))),
        "linux": world.call("GET", path),
        "windows": world.call("GET", path, params={"target_os": "windows"}),
        "darwin": world.call("GET", path, params={"target_os": "darwin"}),
        "unknown_os": world.call("GET", path, params={"target_os": "plan9"}),
        "not_enabled": _refusal(world.call("GET", f"/v1/agents/{OTHER}/ssh-hosts")),
        "viewer": _refusal(world.call("GET", path, VIEWER)),
        "session_with_no_live_context": _refusal(world.call("GET", path, SESSION)),
    })
