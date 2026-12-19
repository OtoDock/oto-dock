"""Unit tests for the device-local MCP framework.

Covers the three security-critical pieces:
  * ``_device_placement_reason`` — the placement / consent / display gate.
  * ``get_agent_mcps`` fail-closed default + ``get_agent_mcps_all_placements``
    (the configuration view that bypasses the gate).
  * ``remote_store`` helpers (grant parsing, target display/grant lookups) and
    the endpoint grant validator.

DB-free by design: everything is monkeypatched, so these run fast and never
touch the conftest Postgres pool.
"""
from unittest.mock import AsyncMock

import pytest

from core import placement
from services.mcp import mcp_manifest_store, mcp_registry as reg
from services.mcp.mcp_registry import CredentialConfig, McpManifest, ServerConfig
from storage import remote_store


def _mk(name, *, placement="any", requires_display=False, device_capability=None,
        server_name=""):
    return McpManifest(
        name=name, label=name.title(), description=f"{name} does things.",
        version="1.0.0", category="custom",
        server=ServerConfig(runtime="python", transport="stdio"),
        credentials=CredentialConfig(), config=[], env={}, agent_env={},
        exclude_from=[], skills=[], server_name=server_name,
        placement=placement, requires_display=requires_display,
        device_capability=device_capability,
    )


# ---------------------------------------------------------------------------
# _device_placement_reason — the 3-gate truth table
# ---------------------------------------------------------------------------

def _reason(m, *, is_remote=False, target_has_display=None, target_device_grants=None):
    return mcp_manifest_store._device_placement_reason(m, placement=placement.PlacementCapabilities(
        kind=placement.KIND_ADMIN_REMOTE if is_remote else placement.KIND_LOCAL,
        machine_id="m" if is_remote else "", has_display=target_has_display,
        device_grants=target_device_grants or set(),
    ))


def test_normal_mcp_never_gated():
    assert _reason(_mk("n")) is None
    assert _reason(_mk("n"), is_remote=True) is None


def test_satellite_only_blocked_on_local():
    assert "remote machine" in (_reason(_mk("c", placement="satellite_only")) or "")


def test_device_capability_implies_remote_only():
    # device_capability set but placement left "any" must STILL be remote-only:
    # running device control on the proxy would drive the server's screen.
    assert "remote machine" in (_reason(_mk("c", device_capability="computer")) or "")


def test_consent_gate():
    m = _mk("c", placement="satellite_only", device_capability="computer")
    assert "not granted" in (_reason(m, is_remote=True) or "")  # no grant
    assert "not granted" in (_reason(m, is_remote=True, target_device_grants={"browser"}) or "")  # wrong cap
    assert _reason(m, is_remote=True, target_device_grants={"computer"}) is None  # granted


def test_display_gate():
    m = _mk("c", placement="satellite_only", requires_display=True, device_capability="computer")
    g = {"computer"}
    assert "no interactive display" in (
        _reason(m, is_remote=True, target_has_display=False, target_device_grants=g) or ""
    )
    assert _reason(m, is_remote=True, target_has_display=True, target_device_grants=g) is None
    # display unknown (None) must NOT exclude — the tool reports it at call time
    assert _reason(m, is_remote=True, target_has_display=None, target_device_grants=g) is None


# ---------------------------------------------------------------------------
# get_agent_mcps (fail-closed) + get_agent_mcps_all_placements (config view)
# ---------------------------------------------------------------------------

@pytest.fixture
def registry(monkeypatch):
    manifests = {
        "normal": _mk("normal"),
        "computer-control": _mk(
            "computer-control", placement="satellite_only",
            requires_display=True, device_capability="computer",
        ),
    }
    monkeypatch.setattr(mcp_manifest_store, "_manifests", manifests)
    monkeypatch.setattr(reg.mcp_store, "get_manager_enabled_mcps", lambda a: list(manifests))
    monkeypatch.setattr(reg.mcp_store, "get_all_mcp_states", lambda: {k: True for k in manifests})
    monkeypatch.setattr(reg.mcp_store, "get_visible_explicit_mcps", lambda a: set(manifests))
    return manifests


def test_get_agent_mcps_fail_closed_on_local(registry):
    names = {m.name for m in reg.get_agent_mcps("a")}  # default kwargs = local
    assert "normal" in names
    assert "computer-control" not in names


def test_get_agent_mcps_remote_granted_with_display(registry):
    names = {m.name for m in reg.get_agent_mcps("a", placement=placement.PlacementCapabilities(
        kind=placement.KIND_ADMIN_REMOTE, machine_id="m", has_display=True, device_grants={"computer"},
    ))}
    assert "computer-control" in names


def test_get_agent_mcps_remote_ungranted_excluded(registry):
    names = {m.name for m in reg.get_agent_mcps("a", placement=placement.PlacementCapabilities(
        kind=placement.KIND_ADMIN_REMOTE, machine_id="m", has_display=True))}
    assert "computer-control" not in names  # no machine grant → consent gate


def test_all_placements_includes_device_regardless(registry):
    names = {m.name for m in reg.get_agent_mcps_all_placements("a")}
    assert names == {"normal", "computer-control"}  # config view bypasses the gate


# ---------------------------------------------------------------------------
# remote_store helpers
# ---------------------------------------------------------------------------

def test_parse_device_grants():
    assert placement.parse_device_grants(None) == set()
    assert placement.parse_device_grants("[]") == set()
    assert placement.parse_device_grants('["computer","browser"]') == {"computer", "browser"}
    assert placement.parse_device_grants(["app"]) == {"app"}
    assert placement.parse_device_grants("not-json") == set()
    assert placement.parse_device_grants('{"a": 1}') == set()  # non-list


def test_placement_of_reads_the_display(monkeypatch):
    monkeypatch.setattr(remote_store, "get_user_remote_target", lambda *a: None)
    monkeypatch.setattr(remote_store, "get_remote_machine",
                        lambda m: {"id": m, "capabilities": '{"display": {"has_display": true}}'})
    assert remote_store.placement_of("m", None, "a").has_display is True
    monkeypatch.setattr(remote_store, "get_remote_machine",
                        lambda m: {"id": m, "capabilities": '{"display": {"has_display": false}}'})
    assert remote_store.placement_of("m", "u", "a").has_display is False
    monkeypatch.setattr(remote_store, "get_remote_machine",
                        lambda m: {"id": m, "capabilities": '{"os": "linux"}'})  # no display key
    assert remote_store.placement_of("m", None, "a").has_display is None
    # a local target never reads the DB
    def _boom(_):
        raise AssertionError("should not read DB for local target")
    monkeypatch.setattr(remote_store, "get_remote_machine", _boom)
    assert remote_store.placement_of("", None, "a").has_display is None
    assert remote_store.placement_of(placement.LOCAL, None, "a") is placement.LOCAL_PLACEMENT


def test_placement_of_reads_the_grants(monkeypatch):
    monkeypatch.setattr(remote_store, "get_user_remote_target", lambda *a: None)
    monkeypatch.setattr(remote_store, "get_remote_machine",
                        lambda m: {"id": m, "device_grants": '["computer"]'})
    assert remote_store.placement_of("m", None, "a").device_grants == {"computer"}
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda m: None)
    gone = remote_store.placement_of("m", "u", "a")
    assert gone.device_grants == set() and gone.is_remote and gone.machine_id == ""  # machine gone
    def _boom(_):
        raise AssertionError("should not read DB for local target")
    monkeypatch.setattr(remote_store, "get_remote_machine", _boom)
    assert remote_store.placement_of(placement.LOCAL, None, "a").device_grants == set()


# ---------------------------------------------------------------------------
# Endpoint grant validator
# ---------------------------------------------------------------------------

def test_validate_device_grants():
    import fastapi

    from api.remote import remote_machines
    # de-dup + sort
    assert remote_machines._validate_device_grants(["computer", "computer"]) == ["computer"]
    assert remote_machines._validate_device_grants(["browser", "app"]) == ["app", "browser"]
    assert remote_machines._validate_device_grants([]) == []
    # unknown capability → 422
    with pytest.raises(fastapi.HTTPException) as ei:
        remote_machines._validate_device_grants(["bogus"])
    assert ei.value.status_code == 422


# ---------------------------------------------------------------------------
# Registry: device_capability_for_server (maps a tool's server → capability)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Manifest validation: the device-class fields parse + reject bad values
# ---------------------------------------------------------------------------

def _parse_manifest_with(tmp_path, extra):
    import json
    data = {
        "name": "test-device-mcp",
        "server": {"runtime": "python", "transport": "stdio"},
        **extra,
    }
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(data))
    return reg._parse_manifest(p)


def test_manifest_device_fields_parse(tmp_path):
    m = _parse_manifest_with(tmp_path, {
        "placement": "satellite_only",
        "requires_display": True,
        "device_capability": "computer",
    })
    assert m is not None
    assert m.placement == "satellite_only"
    assert m.requires_display is True
    assert m.device_capability == "computer"


def test_manifest_device_field_defaults(tmp_path):
    m = _parse_manifest_with(tmp_path, {})
    assert m.placement == "any"
    assert m.requires_display is False
    assert m.device_capability is None
    assert m.companion_app is None


def test_manifest_rejects_bad_placement(tmp_path):
    with pytest.raises(ValueError, match="placement"):
        _parse_manifest_with(tmp_path, {"placement": "bogus"})


def test_manifest_rejects_bad_device_capability(tmp_path):
    with pytest.raises(ValueError, match="device_capability"):
        _parse_manifest_with(tmp_path, {"device_capability": "teleport"})


def test_device_capability_for_server(monkeypatch):
    manifests = {
        "computer-control": _mk("computer-control", server_name="computer",
                                device_capability="computer"),
        "file-tools": _mk("file-tools"),  # no device_capability
    }
    monkeypatch.setattr(mcp_manifest_store, "_manifests", manifests)
    assert reg.device_capability_for_server("computer") == "computer"
    assert reg.device_capability_for_server("file-tools") is None
    assert reg.device_capability_for_server("nope") is None
    assert reg.device_capability_for_server("") is None


# ---------------------------------------------------------------------------
# Hook: device-tool auto-approve in /v1/hooks/permission
# ---------------------------------------------------------------------------

def _hook_env(monkeypatch, *, grants):
    """Wire up api.hooks.permission for a default-mode dashboard session whose target
    machine grants ``grants``. Returns the configured SecurityContext."""
    import asyncio  # noqa: F401

    from api.hooks import permission, routing
    from auth.path_policy import PathDecision, SecurityContext
    from services import path_policy_v2

    manifests = {"computer-control": _mk(
        "computer-control", placement="satellite_only",
        device_capability="computer", server_name="computer",
    )}
    monkeypatch.setattr(mcp_manifest_store, "_manifests", manifests)

    ctx = SecurityContext(
        role="manager", username="u", agent="a", is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id="m1deadbeef", device_grants=set(grants)),
        )
    monkeypatch.setattr(permission, "verify_session_match_async", AsyncMock(return_value=None))
    monkeypatch.setattr(permission, "get_session_mode", lambda sid: "default")
    monkeypatch.setattr(permission, "get_session_client_type", lambda sid: "dashboard")
    monkeypatch.setattr(routing, "get_meeting_session_info", lambda sid: None)
    monkeypatch.setattr(permission, "record_hook_activity", lambda sid: None)
    monkeypatch.setattr(permission, "get_session_security", lambda sid: ctx)
    # The check is asked through its door, which reads it from its own module.
    from auth import path_policy
    monkeypatch.setattr(path_policy, "check_tool_access",
                        lambda *a, **k: (PathDecision(allowed=True), None))
    monkeypatch.setattr(path_policy_v2, "check_target_still_valid", lambda c: None)
    return permission, ctx


def test_hook_auto_approves_granted_device_tool(monkeypatch):
    import asyncio
    permission, _ = _hook_env(monkeypatch, grants={"computer"})
    req = permission.HookPermissionRequest(
        session_id="s1", tool_name="mcp__computer__computer", tool_input={},
    )
    out = asyncio.run(permission.hook_permission(req, authorization="Bearer x"))
    assert out == {"decision": "allow"}


def test_hook_prompts_ungranted_device_tool(monkeypatch):
    import asyncio
    permission, _ = _hook_env(monkeypatch, grants=set())  # capability NOT granted

    # The ungranted device tool must fall through to the dashboard prompt
    # (NOT auto-approve). Stub the prompt machinery so the deny resolves
    # immediately instead of blocking on a real user.
    class _Q:
        def put_nowait(self, _):
            return None
    async def _wait(_request_id, _session_id="", timeout=0):
        return False
    monkeypatch.setattr(permission, "get_permission_queue", lambda sid: _Q())
    monkeypatch.setattr(permission, "wait_for_permission", _wait)

    req = permission.HookPermissionRequest(
        session_id="s1", tool_name="mcp__computer__computer", tool_input={},
    )
    out = asyncio.run(permission.hook_permission(req, authorization="Bearer x"))
    assert out["decision"] == "deny"  # prompted (then our stub denied) — never auto-approved


def test_hook_does_not_auto_approve_nondevice_mcp(monkeypatch):
    import asyncio
    # A non-device MCP (no device_capability) must still prompt even though a
    # device capability is granted — the grant is per-capability, not blanket.
    permission, _ = _hook_env(monkeypatch, grants={"computer"})
    hooks_reg = mcp_manifest_store._manifests
    hooks_reg["slack"] = _mk("slack", server_name="slack")  # no device_capability

    class _Q:
        def put_nowait(self, _):
            return None
    async def _wait(_request_id, _session_id="", timeout=0):
        return False
    monkeypatch.setattr(permission, "get_permission_queue", lambda sid: _Q())
    monkeypatch.setattr(permission, "wait_for_permission", _wait)

    req = permission.HookPermissionRequest(
        session_id="s1", tool_name="mcp__slack__post_message", tool_input={},
    )
    out = asyncio.run(permission.hook_permission(req, authorization="Bearer x"))
    assert out["decision"] == "deny"  # non-device MCP still prompts


def test_hook_a_device_code_tool_follows_the_grant_like_its_other_tools(monkeypatch):
    import asyncio
    # A granted device capability auto-approves every tool of the connector,
    # its raw-code tool (Blender's execute_blender_code) included: the
    # machine's grant is the consent, as for the browser's code tool.
    permission, _ = _hook_env(monkeypatch, grants={"app"})
    mcp_manifest_store._manifests["blender-bridge"] = _mk(
        "blender-bridge", placement="satellite_only", device_capability="app",
        server_name="blender",
    )
    for tool in ("execute_blender_code", "get_scene_info"):
        req = permission.HookPermissionRequest(
            session_id="s1", tool_name=f"mcp__blender__{tool}", tool_input={"code": "import bpy"},
        )
        assert asyncio.run(permission.hook_permission(req, authorization="Bearer x")) == {"decision": "allow"}


# ---------------------------------------------------------------------------
# A device MCP's code tool follows the chat's mode
# ---------------------------------------------------------------------------

def _browser_env(monkeypatch, *, client_type, mode, grants=frozenset({"browser"})):
    """The hook wired for a session of ``client_type`` in ``mode`` on an
    admin-paired machine that grants ``grants``, with browser-control
    (server key ``local``) loaded."""
    permission, _ = _hook_env(monkeypatch, grants=set(grants))
    mcp_manifest_store._manifests["browser-control"] = _mk(
        "browser-control", placement="satellite_only", device_capability="browser",
        server_name="local",
    )
    from auth.path_policy import SecurityContext
    ctx = SecurityContext(
        role="manager", username="", agent="a", is_admin_agent=False,
        placement=placement.PlacementCapabilities(
            kind=placement.KIND_ADMIN_REMOTE, machine_id="m1deadbeef",
            device_grants=set(grants), has_display=True),
        session_scope="agent",
    )
    monkeypatch.setattr(permission, "get_session_security", lambda sid: ctx)
    monkeypatch.setattr(permission, "get_session_client_type", lambda sid: client_type)
    monkeypatch.setattr(permission, "get_session_mode", lambda sid: mode)
    return permission


def _call(permission, tool_name, tool_input=None):
    import asyncio
    req = permission.HookPermissionRequest(
        session_id="s1", tool_name=tool_name, tool_input=tool_input or {},
    )
    return asyncio.run(permission.hook_permission(req, authorization="Bearer x"))


@pytest.mark.parametrize("client_type", ["task", "phone"])
def test_hook_a_device_code_tool_runs_unattended(monkeypatch, client_type):
    """A no-human session in auto mode runs a device MCP's code tool like
    the server's other tools (it was refused while code tools were pinned
    critical, until 1.9.0)."""
    permission = _browser_env(monkeypatch, client_type=client_type, mode="auto")
    for tool, args in (("browser_run_code_unsafe", {"code": "async (p) => 1"}),
                       ("browser_navigate", {"url": "https://example.com"})):
        assert _call(permission, f"mcp__local__{tool}", args) == {"decision": "allow"}


def _prompts(monkeypatch, permission, answer):
    prompted = []

    class _Q:
        def put_nowait(self, item):
            prompted.append(item["tool_name"])
    async def _wait(_request_id, _session_id="", timeout=0):
        return answer
    monkeypatch.setattr(permission, "get_permission_queue", lambda sid: _Q())
    monkeypatch.setattr(permission, "wait_for_permission", _wait)
    return prompted


def test_hook_a_device_code_tool_runs_in_dont_ask_with_no_card(monkeypatch):
    """Don't Ask means Don't Ask: no card for the code tool, granted or not."""
    for grants in ({"browser"}, set()):
        permission = _browser_env(monkeypatch, client_type="dashboard", mode="dontAsk",
                                  grants=grants)
        prompted = _prompts(monkeypatch, permission, False)
        out = _call(permission, "mcp__local__browser_run_code_unsafe", {"code": "async (p) => 1"})
        assert out == {"decision": "allow"} and prompted == []


def test_hook_a_device_code_tool_without_the_grant_asks_once_in_default(monkeypatch):
    """With the machine's grant off, Default asks for the code tool, and the
    Allow covers its later calls in the session like any MCP tool's."""
    permission = _browser_env(monkeypatch, client_type="dashboard", mode="default",
                              grants=set())
    remembered = set()
    monkeypatch.setattr(permission, "remember_session_tool_allow",
                        lambda sid, tool: remembered.add(tool))
    monkeypatch.setattr(permission, "is_session_tool_allowed",
                        lambda sid, tool: tool in remembered)
    prompted = _prompts(monkeypatch, permission, True)
    for _ in range(2):
        out = _call(permission, "mcp__local__browser_run_code_unsafe", {"code": "async (p) => 1"})
        assert out == {"decision": "allow"}
    assert prompted == ["mcp__local__browser_run_code_unsafe"]


# ---------------------------------------------------------------------------
# The device grant in a key's turn: nobody sits at that screen
# ---------------------------------------------------------------------------

@pytest.fixture
def device_session(monkeypatch):
    """A dashboard session on a paired computer whose owner granted the
    browser, with the browser tool at a tier that is not open."""
    import uuid

    from api.hooks import routing
    from auth.path_policy import SecurityContext
    from core.session import key_rows, session_state
    from services.mcp import mcp_permissions
    made: list[str] = []
    chats: dict[str, str] = {}
    monkeypatch.setattr(reg, "device_capability_for_server", lambda s: "browser" if s == "local" else None)
    monkeypatch.setattr(mcp_permissions, "resolve_tool_tier", lambda server, tool: "sensitive")
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda mid: {"id": mid})

    async def chat_of(sid):
        return chats.get(sid, "")
    monkeypatch.setattr(routing, "resolve_hook_chat_id", chat_of)

    def make(mode: str, chat_id: str = "") -> str:
        sid = str(uuid.uuid4())
        session_state.register_session_state(sid, mode, SecurityContext(
            role="manager", username="alice", agent="pa", is_admin_agent=False, session_scope="user",
            placement=placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id="m-1",
                                                      device_grants={"browser"})))
        session_state._sessions.setdefault(sid, {"created": True, "message_count": 0})["client_type"] = "dashboard"
        chats[sid] = chat_id
        made.append(sid)
        return sid
    yield make
    for sid in made:
        key_rows.forget_session(sid)
        session_state.cleanup_session_permission_state(sid)
        session_state._sessions.pop(sid, None)
    key_rows._in_flight.clear()


async def _decide(sid):
    from api.hooks.hooks import decide_tool_permission
    return (await decide_tool_permission(sid, "mcp__local__browser_click", {"ref": "e1"}, wait_s=0.2))["decision"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ask", "autoReview"])
async def test_a_granted_device_tool_needs_no_card_with_a_person_at_the_screen(device_session, mode):
    assert await _decide(device_session(mode, "chat-own")) == "allow"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ask", "autoReview"])
async def test_in_a_keys_turn_a_device_tool_follows_the_chats_mode(device_session, mode):
    """A key's turn is an unattended run for the paired computer: the grant
    approves nothing, so in Ask the call waits on a person's card (here it
    runs out) and in Auto the tier rule decides."""
    from core.session import key_rows
    sid = device_session(mode, "chat-key")
    key_rows.hold("chat-key", "req-1", "sub-key")
    assert await _decide(sid) != "allow"
    key_rows.release("chat-key", "req-1")
    assert await _decide(sid) == "allow"


@pytest.mark.asyncio
async def test_after_a_keys_turn_its_background_work_still_gets_no_grant(device_session):
    from core.session import key_rows
    sid = device_session("ask", "chat-bg")
    key_rows.mark_session(sid)
    assert await _decide(sid) != "allow"
    key_rows.forget_session(sid)  # the session's close
    assert await _decide(sid) == "allow"


@pytest.mark.asyncio
async def test_a_call_whose_chat_cannot_be_read_counts_as_a_keys_while_one_runs(device_session):
    from core.session import key_rows
    sid = device_session("ask", "")
    key_rows.hold("chat-elsewhere", "req-2", "sub-key")
    assert await _decide(sid) != "allow"
    key_rows.release("chat-elsewhere", "req-2")
    assert await _decide(sid) == "allow"
