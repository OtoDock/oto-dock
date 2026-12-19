"""The listing job: one server started for one agent, its labels recorded,
the server closed; nothing for a server placed on a machine or one that
does not start."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from auth.path_policy import SecurityContext
from core import background
from services.apps import headless_exec as hx
from services.mcp import mcp_manifest_store, mcp_permissions, tool_listing
from services.mcp.mcp_registry import CredentialConfig, McpManifest, ServerConfig
from tests._compute import placed, tools_run_here

AGENT = "listing-agent"
# The listing itself and its session's build, before a fixture replaces them.
_LIST_TOOLS = tool_listing.list_tools
_REAL_BUILD = hx._build_session_parts

# One tool labelled read-only, one labelled writing, one with no label.
FAKE_SERVER = """\
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

mcp = FastMCP("fake")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def look(q: str = "") -> str:
    return q


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def touch(q: str = "") -> str:
    return q


@mcp.tool()
def plain(q: str = "") -> str:
    return q


mcp.run()
"""


def _manifest(name: str, placement: str = "any") -> McpManifest:
    return McpManifest(
        name=name, label=name, description="", version="1.0.0", category="custom",
        server=ServerConfig(runtime="python", transport="stdio"),
        credentials=CredentialConfig(), config=[], env={}, agent_env={},
        exclude_from=[], skills=[], placement=placement,
        mcp_dir=Path(config.MCPS_DIR) / "custom" / name,
    )


@pytest.fixture
def fake_mcp(tmp_path, monkeypatch, temp_db):
    server = tmp_path / "fake_server.py"
    server.write_text(FAKE_SERVER)
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {
        "listing-mcp": {"type": "stdio", "command": sys.executable, "args": [str(server)]},
    }}))

    class _NoWrap:
        class cfg:
            username = ""
            role = "manager"
            # Every builder's config names its host config dir: the
            # credential exit's attach reads it.
            host_claude_dir = str(tmp_path)

        def get_env_overrides(self):
            return {}

        def describe(self):
            return SimpleNamespace(to_dict=lambda: {})

    seen: dict = {}

    def fake_build(agent, row, mcps, session_id="", phone=False, reach=hx.FULL):
        seen["prefix"] = session_id.split("-", 1)[0]
        seen["mcps"] = set(mcps)
        seen["phone"] = phone
        seen["row"] = dict(row)
        ctx = SecurityContext(role="manager", username="", agent=agent, is_admin_agent=False,
                              placement=placed())
        return cfg, {}, {}, _NoWrap(), ctx

    monkeypatch.setattr(hx, "_build_session_parts", fake_build)
    tools_run_here(monkeypatch)
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {
        "listing-mcp": _manifest("listing-mcp"),
        "on-a-machine": _manifest("on-a-machine", placement="satellite_only"),
    })
    mcp_permissions.reset_cache()
    yield seen
    mcp_permissions.reset_cache()


def test_the_listing_records_the_labels_and_closes_the_server(fake_mcp):
    async def main():
        assert not tool_listing.is_listed("listing-mcp")
        assert await tool_listing.list_tools(AGENT, "listing-mcp") is True
    asyncio.run(main())
    assert fake_mcp == {"prefix": "list", "mcps": {"listing-mcp"}, "phone": True, "row": {}}
    assert mcp_permissions.known_tools("listing-mcp") == ["look", "plain", "touch"]
    assert mcp_permissions.reads_only(mcp_permissions.tool_hints("listing-mcp", "look"))
    assert not mcp_permissions.reads_only(mcp_permissions.tool_hints("listing-mcp", "touch"))
    assert not mcp_permissions.reads_only(mcp_permissions.tool_hints("listing-mcp", "plain"))
    assert tool_listing.is_listed("listing-mcp")
    # Nothing stays in the app pool: the listing's manager is its own.
    assert not hx._pool


def test_a_listing_that_reads_no_function_is_not_listed(fake_mcp, monkeypatch, tmp_path):
    """A server with stored labels whose listing reads no function answers
    "not listed": the stored names are no read of this one."""
    mcp_permissions.record_tool_hints("listing-mcp", [("look", {"readOnlyHint": True})])
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"mcpServers": {}}))
    build = hx._build_session_parts

    def nothing_started(*a, **kw):
        _cfg, bundles, env, wrapper, ctx = build(*a, **kw)
        return empty, bundles, env, wrapper, ctx
    monkeypatch.setattr(hx, "_build_session_parts", nothing_started)
    assert asyncio.run(tool_listing.list_tools(AGENT, "listing-mcp")) is False
    assert mcp_permissions.known_tools("listing-mcp") == ["look"]


def test_a_server_on_a_machine_or_one_that_fails_is_left_unlisted(fake_mcp, monkeypatch):
    async def main():
        assert await tool_listing.list_tools(AGENT, "on-a-machine") is False
        assert await tool_listing.list_tools(AGENT, "unknown-mcp") is False

        def broken(agent, row, mcps, session_id=""):
            raise RuntimeError("no credentials")
        monkeypatch.setattr(hx, "_build_session_parts", broken)
        assert await tool_listing.list_tools(AGENT, "listing-mcp") is False
    asyncio.run(main())
    assert fake_mcp == {}
    assert not tool_listing.is_listed("listing-mcp")


def test_a_listing_refused_for_want_of_a_compute_machine_runs_at_its_sign_in(fake_mcp, monkeypatch):
    """A tool enabled while the compute machine is away is not left unlisted
    until somebody enables it again."""
    from core import placement
    monkeypatch.setattr(tool_listing, "_owed", set())
    ran: list[tuple] = []

    async def main():
        def no_machine(agent, row, mcps, session_id="", phone=False, reach=hx.FULL):
            raise placement.NoComputeMachine()
        monkeypatch.setattr(hx, "_build_session_parts", no_machine)
        assert await tool_listing.list_tools(AGENT, "listing-mcp") is False

        def other(agent, row, mcps, session_id="", phone=False, reach=hx.FULL):
            raise RuntimeError("no credentials")
        monkeypatch.setattr(hx, "_build_session_parts", other)
        assert await tool_listing.list_tools("another-agent", "listing-mcp") is False
        assert tool_listing._owed == {(AGENT, "listing-mcp", "")}

        monkeypatch.setattr(tool_listing, "_walk", ran.extend)
        assert tool_listing.retry_owed() == 1 and tool_listing.retry_owed() == 0
    asyncio.run(main())
    assert ran == [("listing-mcp", (AGENT,), "", True)]


def test_schedule_after_install_runs_the_listing_in_the_background(fake_mcp, monkeypatch):
    ran: list[str] = []

    async def fake_after(name):
        ran.append(name)
    monkeypatch.setattr(tool_listing, "after_install", fake_after)
    tool_listing.schedule_after_install("listing-mcp")   # no loop: nothing, nothing raised
    assert ran == []

    async def main():
        tool_listing.schedule_after_install("listing-mcp")
        await asyncio.gather(*background.running(tool_listing.OWNER))
    asyncio.run(main())
    assert ran == ["listing-mcp"]


def test_schedule_runs_on_the_loop_and_nowhere_else(fake_mcp, monkeypatch):
    ran: list[tuple[str, str]] = []

    async def fake_list(agent, mcp_name):
        ran.append((agent, mcp_name))
        return True
    monkeypatch.setattr(tool_listing, "list_tools", fake_list)
    # No loop: nothing is started, nothing raises.
    tool_listing.schedule(AGENT, "listing-mcp")
    assert ran == []

    async def main():
        tool_listing.schedule(AGENT, "listing-mcp")
        await asyncio.gather(*background.running(tool_listing.OWNER))
    asyncio.run(main())
    assert ran == [(AGENT, "listing-mcp")]
    assert not background.running(tool_listing.OWNER)


def test_the_listing_builds_with_an_outside_sessions_contexts(fake_mcp, monkeypatch):
    """The listing's manager is built as an outside session is, not as a
    task: a server a manifest keeps out of tasks is still listed."""
    async def main():
        await tool_listing.list_tools(AGENT, "listing-mcp")
    asyncio.run(main())
    assert fake_mcp["phone"] is True
    # Its session id names it as the listing's own (``session_served``).
    assert fake_mcp["prefix"] == tool_listing.LISTING_PREFIX


def test_the_managers_build_passes_the_phone_contexts(temp_db, monkeypatch):
    """``phone=True`` reaches the config build as ``phone_mode`` with
    ``task_mode`` off; an app button's build stays a task's."""
    from services.mcp import mcp_registry
    from storage.agents import agent_store
    if not agent_store.agent_exists(AGENT):
        agent_store.create_agent(AGENT, "Listing Agent")
    seen: list[dict] = []

    def fake_config(agent, sub, **kw):
        seen.append(kw)
        return None, {}, {}, {}, set()
    monkeypatch.setattr(mcp_registry, "build_session_mcp_config", fake_config)
    monkeypatch.setattr("core.sandbox.sandbox.resolve_sandbox_config",
                        lambda **kw: __import__("types").SimpleNamespace(**kw))
    monkeypatch.setattr("core.sandbox.sandbox.SandboxBuilder", lambda cfg: cfg)
    # A listing's tool starts on the compute machine that serves.
    from tests._compute import serve
    serve(monkeypatch)
    hx._build_session_parts(AGENT, {}, frozenset({"x"}), "list-1", phone=True)
    hx._build_session_parts(AGENT, {}, frozenset({"x"}), "appx-1")
    assert [(k["phone_mode"], k["task_mode"]) for k in seen] == [(True, False), (False, True)]


def test_a_listing_through_a_personal_only_agent_starts_where_its_sandbox_binds(temp_db, tmp_path,
                                                                                monkeypatch):
    """The listing runs in the agent's scope, which on a Personal only agent
    binds no /workspace: the program starts in a folder its sandbox binds or
    in its own home, else bwrap stops it before it lists (the setup's own
    assistant is Personal only)."""
    from core.sandbox import sandbox_render
    from services.mcp import mcp_registry
    from storage.agents import agent_store
    from tests._compute import serve
    agents = tmp_path / "agents"
    (agents / AGENT / "workspace").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "sessions")
    if not agent_store.agent_exists(AGENT):
        agent_store.create_agent(AGENT, "Listing Agent")
    agent_store.update_agent(AGENT, collaborative=False, default_scope="user")
    monkeypatch.setattr(mcp_registry, "build_session_mcp_config",
                        lambda agent, sub, **kw: (None, {}, {}, {}, set()))
    serve(monkeypatch)
    _cfg, _bundles, _env, builder, ctx = hx._build_session_parts(
        AGENT, {}, frozenset({"x"}), "list-1", phone=True)
    bound = [m.sandbox.rstrip("/") for m in builder.workspace_mount_table()]
    assert ctx.session_scope == "agent" and "/workspace" not in bound
    cwd = builder.describe().cwd
    assert cwd == sandbox_render.SESSION_HOME or any(cwd == b or cwd.startswith(b + "/") for b in bound), \
        (cwd, bound)


def test_after_install_lists_the_server_for_one_agent_that_has_it(fake_mcp, monkeypatch):
    """An update or a reinstall lists the server again through one agent
    that has it enabled (the labels are per server, so one listing serves
    every agent's picks); a skill package, an unknown name and a server no
    agent holds list nothing."""
    from services.mcp import mcp_registry
    from storage.agents import outside_store
    from storage.mcp import mcp_store
    scheduled: list[tuple[str, str]] = []
    monkeypatch.setattr(tool_listing, "schedule", lambda agent, mcp: scheduled.append((agent, mcp)))
    enabled = {"listing-mcp": [AGENT, "second-agent"]}
    monkeypatch.setattr(mcp_store, "get_mcp_agents", lambda mcp: list(enabled.get(mcp, [])))
    picking = {"listing-mcp": []}
    monkeypatch.setattr(outside_store, "agents_with_pick", lambda mcp: list(picking.get(mcp, [])))
    monkeypatch.setattr(mcp_registry, "get_agent_mcps_all_placements",
                        lambda agent: [_manifest("listing-mcp")] if agent in (AGENT, "second-agent") else [])
    mcp_manifest_store._manifests["skills-pack"] = _manifest("skills-pack")
    mcp_manifest_store._manifests["skills-pack"].category = "skill"

    async def main():
        await tool_listing.after_install("listing-mcp")
        await tool_listing.after_install("skills-pack")
        await tool_listing.after_install("unknown-mcp")
        # An agent whose picks name the tool comes first.
        picking["listing-mcp"] = ["second-agent"]
        await tool_listing.after_install("listing-mcp")
        # A pick on an agent that no longer holds the tool is skipped.
        picking["listing-mcp"] = ["gone-agent"]
        await tool_listing.after_install("listing-mcp")
        enabled["listing-mcp"] = []
        picking["listing-mcp"] = []
        await tool_listing.after_install("listing-mcp")
    asyncio.run(main())
    assert scheduled == [(AGENT, "listing-mcp"), ("second-agent", "listing-mcp"), (AGENT, "listing-mcp")]


@pytest.fixture
def boot(fake_mcp, monkeypatch):
    """A start of the platform: the listing's own state is fresh, one agent
    has the tool on (``enabled``, ``picking``), the platform's version is
    2.0.0, and ``seen`` holds the last program the listing built.
    ``restart(version)`` forgets what a process holds in memory."""
    from services.mcp import mcp_registry
    from storage.agents import outside_store
    from storage.mcp import mcp_store
    for name in ("_owed", "_running"):
        monkeypatch.setattr(tool_listing, name, set())
    monkeypatch.setattr(tool_listing, "_quiet", {})
    monkeypatch.setattr(tool_listing, "_pending", {})
    monkeypatch.setattr(tool_listing, "_walk_queue", [])
    monkeypatch.setattr(tool_listing, "_walking", False)
    state = SimpleNamespace(enabled=[AGENT], picking=[], seen=fake_mcp)
    monkeypatch.setattr(mcp_store, "get_mcp_agents", lambda mcp: list(state.enabled) if mcp == "listing-mcp" else [])
    monkeypatch.setattr(outside_store, "agents_with_pick",
                        lambda mcp: list(state.picking) if mcp == "listing-mcp" else [])
    monkeypatch.setattr(outside_store, "picked_mcp_names", lambda: ["listing-mcp"] if state.picking else [])
    monkeypatch.setattr(mcp_registry, "get_agent_mcps_all_placements",
                        lambda agent: [mcp_manifest_store._manifests["listing-mcp"]] if agent == AGENT else [])
    monkeypatch.setattr(config, "PINNED_OTODOCK_VERSION", "2.0.0")

    def restart(version: str) -> None:
        mcp_permissions.reset_cache()
        tool_listing._quiet.clear()
        tool_listing._owed.clear()
        monkeypatch.setattr(config, "PINNED_OTODOCK_VERSION", version)
    state.restart = restart
    return state


def _start() -> str | None:
    """One boot step, and the listings it leaves to the walker."""
    async def main():
        said = await tool_listing.relist_bundled_after_upgrade()
        while jobs := background.running(tool_listing.OWNER):
            await asyncio.gather(*jobs)
        return said
    return asyncio.run(main())


def _setting() -> str:
    from storage import database as task_store
    return task_store.get_platform_setting(tool_listing.BUNDLED_VERSIONS_KEY)


# Labels a read under 2.0.0 left: the tool's ``touch`` then said it only reads.
_OLD = [("look", {"readOnlyHint": True}), ("touch", {"readOnlyHint": True}), ("plain", None)]


def test_a_shipped_tool_is_listed_again_when_the_platform_version_moves(boot, tmp_path):
    """A pick names the tool. The platform moves from 2.0.0 to 2.1.0 and
    its program changes with it, while the tool's own version stays 1.0.0:
    the first start reads its labels again, and the new ones replace the
    old. Until then the stored labels count."""
    boot.picking = [AGENT]
    program = tmp_path / "fake_server.py"
    program.write_text(FAKE_SERVER.replace("ToolAnnotations(readOnlyHint=False, destructiveHint=True)",
                                           "ToolAnnotations(readOnlyHint=True)"))
    assert asyncio.run(tool_listing.list_tools(AGENT, "listing-mcp")) is True
    _start()
    program.write_text(FAKE_SERVER)
    boot.restart("2.1.0")
    assert mcp_permissions.reads_only(mcp_permissions.tool_hints("listing-mcp", "touch"))
    said = _start()
    assert not mcp_permissions.reads_only(mcp_permissions.tool_hints("listing-mcp", "touch"))
    assert mcp_permissions.reads_only(mcp_permissions.tool_hints("listing-mcp", "look"))
    assert said == "1 bundled tool(s) to list again"
    assert json.loads(_setting()) == {"listing-mcp": "1.0.0+2.1.0"}


def test_the_shipped_tools_with_labels_are_listed_again_when_their_version_moves(boot):
    """No pick names the tool. An installed (catalog) tool and a shipped one
    never listed are not walked; the shipped tool with labels is, once its
    own version moves."""
    installed = _manifest("installed-mcp")
    installed.mcp_dir = Path(config.MCPS_DIR) / "community" / "installed-mcp"
    mcp_manifest_store._manifests["installed-mcp"] = installed
    mcp_manifest_store._manifests["never-listed"] = _manifest("never-listed")
    mcp_permissions.record_tool_hints("installed-mcp", [("look", {"readOnlyHint": True})])
    mcp_permissions.record_tool_hints("listing-mcp", _OLD)
    boot.restart("2.0.0")
    assert _start() is None
    mcp_manifest_store._manifests["listing-mcp"].version = "1.0.1"
    boot.restart("2.0.0")
    assert _start() == "1 bundled tool(s) to list again"
    assert not mcp_permissions.reads_only(mcp_permissions.tool_hints("listing-mcp", "touch"))
    assert json.loads(_setting()) == {"listing-mcp": "1.0.1+2.0.0"}


def test_a_second_start_of_the_same_version_lists_nothing(boot):
    """The stamp is kept with the labels the read wrote: the next start of
    the same version starts no program."""
    mcp_permissions.record_tool_hints("listing-mcp", _OLD)
    boot.restart("2.1.0")
    assert _start() == "1 bundled tool(s) to list again"
    assert boot.seen["prefix"] == "list"
    boot.seen.clear()
    boot.restart("2.1.0")
    assert _start() is None
    assert boot.seen == {}


def test_the_setting_a_2_0_install_left_lists_each_shipped_tool_once(boot):
    """2.0.0 kept a manifest's version alone, for the tools a pick named:
    it differs from every stamp, so the tool is listed once at the first
    start and the stamp replaces it. Its labels count until then."""
    from storage import database as task_store
    from storage.mcp import mcp_store
    mcp_store.replace_tool_labels("listing-mcp", {"look": {"readOnlyHint": True}, "touch": {"readOnlyHint": True}})
    task_store.set_platform_setting(tool_listing.BUNDLED_VERSIONS_KEY, json.dumps({"listing-mcp": "1.0.0"}))
    boot.restart("2.1.0")
    assert mcp_permissions.reads_only(mcp_permissions.tool_hints("listing-mcp", "touch"))
    assert _start() == "1 bundled tool(s) to list again"
    assert json.loads(_setting()) == {"listing-mcp": "1.0.0+2.1.0"}
    assert not mcp_permissions.reads_only(mcp_permissions.tool_hints("listing-mcp", "touch"))
    boot.restart("2.1.0")
    assert _start() is None


def test_a_shipped_tool_a_pick_names_is_listed_once_per_version_with_no_labels(boot):
    """A shipped tool never listed is walked when a pick names it: listed at
    the start, then not again until the version moves. Named by nothing, it
    is not walked."""
    boot.restart("2.1.0")
    assert _start() is None
    boot.picking = [AGENT]
    assert _start() == "1 bundled tool(s) to list again"
    assert mcp_permissions.known_tools("listing-mcp") == ["look", "plain", "touch"]
    boot.restart("2.1.0")
    assert _start() is None


def test_the_rows_that_name_a_tool_for_the_walk_are_picks_and_read_only_limits(temp_db):
    """An outside pick of any kind and a Read only limit read the tool's
    labels; a Custom limit names its functions itself."""
    from storage.agents import agent_store, outside_store
    agent_store.create_agent("walk-a", "Walk", created_by="u")
    outside_store.update("walk-a", upsert_tools=[
        {"mcp_name": "picked-mcp", "access": "read_write", "functions": [], "granted": []},
        {"mcp_name": "limited-mcp", "access": "read_only", "functions": [], "granted": [], "governs": "chats"},
        {"mcp_name": "custom-mcp", "access": "custom", "functions": ["x"], "granted": [], "governs": "runs"},
    ])
    assert outside_store.picked_mcp_names() == ["limited-mcp", "picked-mcp"]
    outside_store.delete_agent_picks("walk-a")


def test_the_walk_names_what_it_can_list_and_takes_the_named_first(boot, monkeypatch):
    """A shipped tool placed on a machine is not walked, whatever its labels.
    A tool with no labels that a pick names is walked, and before a tool
    with labels that nothing names."""
    machine = _manifest("on-a-machine-too", placement="satellite_only")
    mcp_manifest_store._manifests["on-a-machine-too"] = machine
    mcp_manifest_store._manifests["aaa-labelled"] = _manifest("aaa-labelled")
    mcp_manifest_store._manifests["zzz-picked"] = _manifest("zzz-picked")
    mcp_permissions.record_tool_hints("on-a-machine-too", _OLD)
    mcp_permissions.record_tool_hints("aaa-labelled", _OLD)
    from storage.agents import outside_store
    monkeypatch.setattr(outside_store, "picked_mcp_names", lambda: ["zzz-picked"])
    boot.restart("2.1.0")
    assert tool_listing._relist_bundled() == ["zzz-picked", "aaa-labelled"]


def test_the_start_lists_one_tool_at_a_time_and_does_not_wait(boot, monkeypatch):
    """The boot step returns before any listing ends; the listings of the
    start and those a sign-in owes run one after another, in order."""
    for name in ("tool-a", "tool-b", "tool-c"):
        mcp_manifest_store._manifests[name] = _manifest(name)
        mcp_permissions.record_tool_hints(name, _OLD)
    boot.restart("2.1.0")
    monkeypatch.setattr(tool_listing, "_agent_for", lambda mcp, agents, person: AGENT)
    gate = asyncio.Event()
    state = SimpleNamespace(open=0, most=0, runs=[])

    async def fake_list(agent, mcp_name, *, person=""):
        state.open += 1
        state.most = max(state.most, state.open)
        state.runs.append((mcp_name, person))
        await gate.wait()
        state.open -= 1
        return True
    monkeypatch.setattr(tool_listing, "list_tools", fake_list)

    async def main():
        said = await asyncio.wait_for(tool_listing.relist_bundled_after_upgrade(), 5)
        await _until(lambda: state.runs, tries=50)
        started_before_any_ended = len(state.runs)
        tool_listing._owed.update({(AGENT, "owed-1", ""), (AGENT, "owed-2", "sub-1")})
        assert tool_listing.retry_owed() == 2
        for _ in range(20):
            await asyncio.sleep(0)
        assert state.open == 1
        gate.set()
        while jobs := background.running(tool_listing.OWNER):
            await asyncio.gather(*jobs)
        return said, started_before_any_ended
    said, started = asyncio.run(main())
    assert said == "3 bundled tool(s) to list again" and started == 1
    assert state.most == 1
    assert state.runs == [("tool-a", ""), ("tool-b", ""), ("tool-c", ""), ("owed-1", ""), ("owed-2", "sub-1")]


@pytest.fixture
def real_build(boot, monkeypatch, tmp_path):
    """The listing's session built by the real build (``headless_exec`` and
    the one exclusion rule) for ``listing-mcp``, which the manifest keeps out
    of calls and of tasks; only the assembly's slow parts are stubbed, its
    entry starts the fake server, and the sandbox wrapper is none. Answers
    the start's state with its ``manifest``."""
    from services.mcp import mcp_registry
    from storage.agents import agent_store
    from tests._compute import serve
    from tests.mcp.test_mcp_broker_activation import _stub_assembly
    manifest = mcp_manifest_store._manifests["listing-mcp"]
    manifest.exclude_from = ["phone", "task"]
    if not agent_store.agent_exists(AGENT):
        agent_store.create_agent(AGENT, "Listing")
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path / "agents")
    serve(monkeypatch)
    _stub_assembly(monkeypatch, [manifest], env_by_mcp={}, tmp_path=tmp_path, server_entries={
        "listing-mcp": {"type": "stdio", "command": sys.executable, "args": [str(tmp_path / "fake_server.py")]}})
    monkeypatch.setattr(mcp_registry, "get_agent_mcps", lambda *a, **kw: [manifest])
    def build(agent, row, mcps, session_id="", phone=False, reach=hx.FULL):
        cfg, bundles, env, builder, ctx = _REAL_BUILD(agent, row, mcps, session_id, phone=phone, reach=reach)
        no_wrap = SimpleNamespace(cfg=builder.cfg, get_env_overrides=dict,
                                  describe=lambda: SimpleNamespace(to_dict=dict))
        return cfg, bundles, env, no_wrap, ctx
    monkeypatch.setattr(hx, "_build_session_parts", build)
    boot.manifest = manifest
    return boot


def _servers(phone: bool) -> set[str]:
    """The servers the real build hands the agent's own scope: the listing's
    (``phone``) or an app button's."""
    cfg, *_ = _REAL_BUILD(AGENT, {}, frozenset({"listing-mcp"}), f"appx-{phone}", phone=phone)
    return set(json.loads(Path(cfg).read_text())["mcpServers"]) if cfg else set()


def test_a_tool_kept_out_of_calls_is_read_at_the_start_and_stamped(real_build):
    """The walk reads a shipped tool whatever kind of session its manifest
    keeps it out of: the new labels replace the old and the stamp is kept.
    An app button's build of the same agent still leaves it out."""
    mcp_permissions.record_tool_hints("listing-mcp", _OLD)
    real_build.restart("2.1.0")
    assert _start() == "1 bundled tool(s) to list again"
    assert not mcp_permissions.reads_only(mcp_permissions.tool_hints("listing-mcp", "touch"))
    assert mcp_permissions.label_stamp("listing-mcp") == "1.0.0+2.1.0"
    assert _servers(phone=True) == {"listing-mcp"} and _servers(phone=False) == set()


def test_a_tool_a_read_only_limit_of_the_agents_runs_names_is_listed(real_build):
    """A shipped tool with no labels under a Read only limit of the agent's
    own runs, which leaves the tool out of those runs while it is unlisted:
    the listing reads it all the same, and the limit then has its functions."""
    from storage.agents import outside_store
    outside_store.update(AGENT, upsert_tools=[{"mcp_name": "listing-mcp", "access": "read_only",
                                                "functions": [], "granted": [], "governs": "runs"}])
    real_build.manifest.exclude_from = []
    real_build.picking = [AGENT]
    real_build.restart("2.1.0")
    assert _servers(phone=False) == set()
    assert _start() == "1 bundled tool(s) to list again"
    assert mcp_permissions.known_tools("listing-mcp") == ["look", "plain", "touch"]
    assert _servers(phone=False) == {"listing-mcp"}
    outside_store.delete_agent_picks(AGENT)


def test_a_tool_with_an_open_exit_is_listed_as_before(real_build, monkeypatch):
    """No session kind's rule admits a tool with an open exit: the listing
    builds it with a call's contexts, as before, and still reads it."""
    from services.mcp import mcp_session_filter
    monkeypatch.setattr(mcp_session_filter, "_open_exits", frozenset({"listing-mcp"}))
    real_build.manifest.exclude_from = []
    assert _servers(phone=True) == {"listing-mcp"}


def test_a_tool_with_an_open_exit_is_listed_whatever_limit_the_agent_has(real_build, monkeypatch):
    """With no session kind's rule to admit it, the listing still loads no
    limit of the agent: a Read only limit of its runs on the unlisted tool
    keeps it out of those runs, never out of the listing."""
    from services.mcp import mcp_session_filter
    from storage.agents import outside_store
    monkeypatch.setattr(mcp_session_filter, "_open_exits", frozenset({"listing-mcp"}))
    real_build.manifest.exclude_from = []
    outside_store.update(AGENT, upsert_tools=[{"mcp_name": "listing-mcp", "access": "read_only",
                                                "functions": [], "granted": [], "governs": "runs"}])
    assert _servers(phone=False) == set()
    assert _servers(phone=True) == {"listing-mcp"}
    outside_store.delete_agent_picks(AGENT)


def test_a_listing_that_raises_does_not_stop_the_ones_behind_it(boot, monkeypatch):
    monkeypatch.setattr(tool_listing, "_agent_for", lambda mcp, agents, person: AGENT)
    ran: list[str] = []

    async def fake_list(agent, mcp_name, *, person=""):
        ran.append(mcp_name)
        if mcp_name == "tool-a":
            raise RuntimeError("the program stopped")
        return True
    monkeypatch.setattr(tool_listing, "list_tools", fake_list)
    asyncio.run(tool_listing._walk_through([("tool-a", (), "", False), ("tool-b", (), "", False)]))
    assert ran == ["tool-a", "tool-b"]
    assert not tool_listing._walking and tool_listing._walk_queue == []


def test_the_stamp_is_kept_only_once_the_labels_are_written(boot, monkeypatch):
    """A read whose labels cannot be written keeps no stamp, in memory or
    stored, so the next start lists the tool again; the next read that is
    written keeps it."""
    from storage.mcp import mcp_store
    boot.restart("2.1.0")
    write = mcp_store.replace_tool_labels

    def refused(server, tools):
        raise RuntimeError("the store is down")
    monkeypatch.setattr(mcp_store, "replace_tool_labels", refused)
    mcp_permissions.record_tool_hints("listing-mcp", _OLD)
    assert not _setting()
    assert tool_listing._relist_bundled() == ["listing-mcp"]
    monkeypatch.setattr(mcp_store, "replace_tool_labels", write)
    mcp_permissions.record_tool_hints("listing-mcp", _OLD)
    assert _setting() and json.loads(_setting()) == {"listing-mcp": "1.0.0+2.1.0"}
    assert tool_listing._relist_bundled() == []


def test_an_update_lists_the_server_again(fake_mcp, monkeypatch):
    """The update path (the admin's button and the weekly job share it)
    ends with the listing, so a maker's relabel reaches the picks and the
    managers' notice without waiting for a Direct LLM or Codex session."""
    from services.mcp import mcp_updater

    async def fake_update(name, manifest, *, settled_only=False):
        return {"status": "updated", "name": name, "version": "1.0.1"}
    monkeypatch.setattr(mcp_updater, "_update_node_python_mcp", fake_update)
    monkeypatch.setattr(mcp_updater, "_forget_check_result", lambda name: None)
    monkeypatch.setattr(mcp_updater, "_set_phase", lambda *a, **k: None)
    listed: list[str] = []
    monkeypatch.setattr(tool_listing, "schedule_after_install", listed.append)

    async def main():
        result = await mcp_updater.update_one("listing-mcp")
        assert result["status"] == "updated"
        monkeypatch.setattr(mcp_updater, "_update_node_python_mcp",
                            lambda name, manifest, *, settled_only=False: _waiting(name))
        await mcp_updater.update_one("listing-mcp", settled_only=True)

    async def _waiting(name):
        return {"status": "waiting", "name": name}
    asyncio.run(main())
    # A release that still waits lists nothing: the server did not change.
    assert listed == ["listing-mcp"]


@pytest.mark.asyncio
async def test_the_admins_upload_lists_an_updated_tool(fake_mcp, monkeypatch, tmp_path):
    """The ZIP upload route replaces an installed MCP in place: the route
    schedules the listing after the install, so a relabel shipped this way
    reaches the picks (a first install has no agent to list through, which
    ``after_install`` answers with nothing)."""
    from types import SimpleNamespace

    from api.mcp import mcps as mcps_api
    from auth.providers import UserContext
    from services.community import community_installer
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "manifest.json").write_text(json.dumps({"name": "weather-tools"}))

    async def fake_extract(file, tmp):
        return tmp_path
    monkeypatch.setattr(mcps_api, "_extract_upload_zip", fake_extract)
    outcomes = iter([{"status": "updated", "name": "weather-tools"},
                     {"status": "installed", "name": "weather-tools"}])

    async def fake_install(folder, **kw):
        assert folder == root
        return next(outcomes)
    monkeypatch.setattr(community_installer, "install_from_extracted_folder", fake_install)
    listed: list[str] = []
    monkeypatch.setattr(tool_listing, "schedule_after_install", listed.append)
    admin = UserContext(sub="user-admin", email="a@x", name="A", role="admin")
    upload = SimpleNamespace(filename="pkg.zip")
    assert (await mcps_api.install_mcp(file=upload, user=admin))["status"] == "updated"
    assert (await mcps_api.install_mcp(file=upload, user=admin))["status"] == "installed"
    assert listed == ["weather-tools", "weather-tools"]


# --- A tool listed again when its first usable key arrives --------------------

def _typed(name: str, fields: list[dict], *, transport: str = "stdio", oauth=None) -> McpManifest:
    m = _manifest(name)
    m.server = ServerConfig(runtime="python", transport=transport)
    m.credentials = CredentialConfig(type="per_user", fields=fields, oauth=oauth)
    return m


def _nextcloud_like() -> McpManifest:
    return _typed("nextcloud-like", [{"key": "HOST", "input_type": "url"}, {"key": "PW", "input_type": "password"}])


def test_a_package_a_person_types_an_address_for_is_listed_with_their_own_record(fake_mcp, monkeypatch):
    """Every tool runs from a package installed here or from its vendor's
    server at its manifest's own address: a member's own read keeps the
    labels, so a package whose record holds an address that person typed
    is listed in their scope with their record, as any other."""
    from storage import database as task_store
    mcp_manifest_store._manifests["nextcloud-like"] = _nextcloud_like()
    monkeypatch.setattr(task_store, "get_username_by_sub", {"sub-1": "alice"}.get)

    asyncio.run(tool_listing.list_tools(AGENT, "nextcloud-like", person="sub-1"))
    assert fake_mcp["row"] == {"username": "alice", "owner_sub": "sub-1"}
    assert fake_mcp["mcps"] == {"nextcloud-like"}


# Every value a tool's address may take, by whose it is
# (``mcp_templating._resolve_template``). None is a value a person saves.
_ADDRESS_VALUES = {
    "${platform_root}": "the platform's", "${proxy_url}": "the platform's", "${mcp_dir}": "the platform's",
    "${port}": "the platform's", "${docker_mcp_host}": "the platform's",
    "${platform.proxy_url_for_docker}": "the platform's", "${platform.wopi_base_url}": "the platform's",
    "${platform.collabora_frame_ancestors}": "the platform's", "${platform.collabora_service_root}": "the platform's",
    "${platform.collabora_ssl_termination}": "the platform's", "${platform.collabora_bind_ip}": "the platform's",
    "${platform.host_agents_dir}": "the platform's", "${platform.mcp_port}": "the platform's",
    "${platform.oauth_insecure_transport}": "the platform's",
    "${agent_name}": "a session's own", "${session.task_owner}": "a session's own",
    "${session.task_username}": "a session's own", "${session.task_scope}": "a session's own",
    "${session.chat_id}": "a session's own", "${session.call_ask_back}": "a session's own",
    "${config:": "an admin's setting",
    # Named only to be refused: the platform's own key is never a value.
    "${proxy_api_key}": "refused", "${platform.api_key}": "refused",
}
_LABELS_RULE = (
    "A value a person saves now reaches a tool's address. Build decision 35's rule with this change: such a tool "
    "keeps its labels only from a read with the agent's account, the platform's or a manager's own, and none "
    "from a member's read.")


def _values_an_address_may_take() -> set[str]:
    import ast
    import inspect
    import re
    import textwrap

    from services.mcp import mcp_templating
    fn = ast.parse(textwrap.dedent(inspect.getsource(mcp_templating._resolve_template))).body[0]
    assert isinstance(fn, ast.FunctionDef)
    body = fn.body[1:] if ast.get_docstring(fn) else fn.body
    found: set[str] = set()
    for node in body:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                found.update(re.findall(r"\$\{[^}]*\}", sub.value))
                found.update("${" + name + ":" for name in re.findall(r"\\\$\\\{(\w+):", sub.value))
    return found


def test_no_value_a_person_saves_reaches_a_tools_address(monkeypatch):
    """The labels of a tool are kept from every read because no value a
    person types or saves reaches the address OtoDock reaches for the tool.
    The values its address may take are a closed list, and a remote tool's
    address in a built session is the same for two people whose saved
    records differ in every field."""
    found = _values_an_address_may_take()
    assert found == set(_ADDRESS_VALUES), f"{_LABELS_RULE} New: {sorted(found - set(_ADDRESS_VALUES))}"

    from services.mcp import mcp_server_resolve
    from storage.identity import bearer_allowlist
    monkeypatch.setattr(bearer_allowlist, "is_host_allowed", lambda key, host: True)
    m = _manifest("a-remote-tool")
    m.server = ServerConfig(runtime="", transport="streamable-http", source="remote:mcp.vendor.example",
                            url_template="https://mcp.vendor.example/mcp")
    m.credentials = CredentialConfig(
        type="per_user",
        fields=[{"key": "HOST", "input_type": "url"}, {"key": "USER", "input_type": "text"},
                {"key": "MAIL", "input_type": "email"}, {"key": "TOKEN", "input_type": "password"}],
        api_key_header={"name": "X-Key", "value_from": "TOKEN", "proposed_hosts": ["mcp.vendor.example"]})
    saved = {
        "sub-ann": {"HOST": "https://ann.example", "USER": "ann", "MAIL": "ann@ann.example", "TOKEN": "key-ann"},
        "sub-bob": {"HOST": "http://10.0.0.9:8123", "USER": "bob", "MAIL": "bob@bob.example", "TOKEN": "key-bob"},
    }
    reached = {}
    for person, record in saved.items():
        entry = mcp_server_resolve.resolve_server_config(m, AGENT, session_ctx={"task_scope": "user"})
        cred, why = mcp_server_resolve.gateway_entry(
            entry, m, srv_key=m.name, user_sub=person, agent_name=AGENT, task_scope="user", bundle_env=record)
        assert why is None and cred is not None
        reached[person] = (cred.upstream, cred.path, entry["url"])
    assert reached["sub-ann"] == reached["sub-bob"], _LABELS_RULE
    assert reached["sub-ann"][:2] == ("https://mcp.vendor.example", "/mcp"), _LABELS_RULE


def test_a_setting_each_person_may_set_never_reaches_a_tools_address(monkeypatch):
    """The fact the mark rests on: a template reads the admin's rows, never a
    session's values. Two people set their own value for a marked setting
    a template names (the install rule refuses such a mark; it is built here
    past the rule) and both reach one address, the admin's."""
    from services.mcp import mcp_registry, mcp_server_resolve
    from services.mcp.mcp_manifest_types import ConfigField
    from storage.identity import bearer_allowlist
    from storage.mcp import mcp_store
    monkeypatch.setattr(bearer_allowlist, "is_host_allowed", lambda key, host: True)
    m = _manifest("a-marked-tool")
    m.server = ServerConfig(runtime="", transport="streamable-http", source="remote:mcp.vendor.example",
                            url_template="https://${config:a-marked-tool:TOOL_HOST}/mcp")
    m.config = [ConfigField(key="TOOL_HOST", label="Host", user_overridable=True)]
    m.credentials = CredentialConfig(
        type="per_user", fields=[{"key": "TOKEN", "input_type": "password"}],
        api_key_header={"name": "X-Key", "value_from": "TOKEN", "proposed_hosts": ["admin.example"]})
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda name: m if name == m.name else None)
    monkeypatch.setattr(mcp_store, "get_mcp_config_values",
                        lambda name: {"TOOL_HOST": "admin.example"} if name == m.name else {})
    saved = {"sub-ann": {"TOKEN": "key-ann", "TOOL_HOST": "ann.example"},
             "sub-bob": {"TOKEN": "key-bob", "TOOL_HOST": "bob.example"}}
    reached = {}
    for person, record in saved.items():
        entry = mcp_server_resolve.resolve_server_config(m, AGENT, session_ctx={"task_scope": "user"})
        cred, why = mcp_server_resolve.gateway_entry(
            entry, m, srv_key=m.name, user_sub=person, agent_name=AGENT, task_scope="user", bundle_env=record)
        assert why is None and cred is not None
        reached[person] = (cred.upstream, cred.path, entry["url"])
    assert reached["sub-ann"] == reached["sub-bob"]
    assert reached["sub-ann"][:2] == ("https://admin.example", "/mcp")


def test_a_person_scope_listing_builds_as_that_person(fake_mcp, monkeypatch):
    """The person's own record, as a personal app's button reads it: the row
    names their username and sub. A person with no username is refused
    before anything starts (an empty username would build at the agent's
    scope)."""
    from storage import database as task_store
    names = {"sub-1": "alice"}
    monkeypatch.setattr(task_store, "get_username_by_sub", names.get)

    async def main():
        assert await tool_listing.list_tools(AGENT, "listing-mcp", person="sub-gone") is False
        assert fake_mcp == {}
        assert await tool_listing.list_tools(AGENT, "listing-mcp", person="sub-1") is True
    asyncio.run(main())
    assert fake_mcp["row"] == {"username": "alice", "owner_sub": "sub-1"}


def test_a_listing_with_no_tool_says_the_builds_own_reason(fake_mcp, monkeypatch, tmp_path, caplog):
    """The build knows why it left a tool out: the listing's line says it,
    and a tool the build kept that answered nothing says that instead."""
    from services.mcp import mcp_session_config
    # The kept answers are the process's own: another test's build may have left one.
    monkeypatch.setattr(mcp_session_config, "_left_out", {})
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"mcpServers": {}}))
    inner = hx._build_session_parts

    def left_out(agent, row, mcps, session_id="", phone=False, reach=hx.FULL):
        out = inner(agent, row, mcps, session_id, phone, reach)
        mcp_session_config._note_left_out(session_id, agent, {"listing-mcp": "No service account configured"})
        return (empty, *out[1:])
    monkeypatch.setattr(hx, "_build_session_parts", left_out)
    caplog.set_level("INFO", logger="otodock.mcp")

    async def main():
        assert await tool_listing.list_tools(AGENT, "listing-mcp") is False
    asyncio.run(main())
    assert f"listing-mcp of agent {AGENT} gets no tool yet: No service account configured" in caplog.text
    assert not mcp_session_config._left_out


def test_the_builds_left_out_answer_is_kept_bounded_and_read_once():
    from services.mcp import mcp_session_config as msc
    msc._left_out.clear()
    for i in range(msc._LEFT_OUT_KEPT + 5):
        msc._note_left_out(f"s-{i}", AGENT, {"t": "why"})
    msc._note_left_out("", AGENT, {"t": "why"})
    msc._note_left_out("s-none", AGENT, {})
    assert len(msc._left_out) == msc._LEFT_OUT_KEPT
    assert msc.left_out("s-0") == {}
    assert msc.left_out(f"s-{msc._LEFT_OUT_KEPT + 4}") == {"t": "why"}
    assert msc.left_out(f"s-{msc._LEFT_OUT_KEPT + 4}") == {}
    msc._left_out.clear()


@pytest.fixture
def arrivals(monkeypatch, temp_db):
    """The arrival door with the listing replaced: each listing records its
    agent and person and answers what ``answers`` holds (labels written when
    True). Two agents hold the tool; the person is assigned to the first."""
    from services.mcp import account_context, mcp_registry
    from storage import database as task_store
    from storage.agents import outside_store
    from storage.mcp import mcp_store
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {
        "listing-mcp": _manifest("listing-mcp"),
        "on-a-machine": _manifest("on-a-machine", placement="satellite_only"),
    })
    for name in ("_owed", "_running", "_quiet"):
        monkeypatch.setattr(tool_listing, name, set() if name != "_quiet" else {})
    monkeypatch.setattr(tool_listing, "_pending", {})
    mcp_permissions.reset_cache()
    state = SimpleNamespace(runs=[], answers=[], shared=set(), assigned={"sub-1": [AGENT]},
                            labelled=set(), clock=[1000.0], gate=None)
    monkeypatch.setattr(tool_listing, "_monotonic", lambda: state.clock[0])
    monkeypatch.setattr(mcp_store, "get_mcp_agents", lambda mcp: [AGENT, "second-agent"])
    monkeypatch.setattr(outside_store, "agents_with_pick", lambda mcp: [])
    monkeypatch.setattr(mcp_registry, "get_agent_mcps_all_placements",
                        lambda agent: [_manifest("listing-mcp")] if agent in (AGENT, "second-agent") else [])
    monkeypatch.setattr(task_store, "get_user_agents", lambda sub: list(state.assigned.get(sub, [])))
    monkeypatch.setattr(account_context, "people_use_agents_accounts", lambda agent: agent in state.shared)
    monkeypatch.setattr(mcp_permissions, "known_tools",
                        lambda server: ["look"] if server in state.labelled else [])

    async def fake_list(agent, mcp_name, *, person=""):
        state.runs.append((agent, person))
        if state.gate is not None:
            await state.gate.wait()
        listed = state.answers.pop(0) if state.answers else False
        if listed:
            state.labelled.add(mcp_name)
        return listed
    monkeypatch.setattr(tool_listing, "list_tools", fake_list)
    yield state
    mcp_permissions.reset_cache()


def _arrive(*calls) -> None:
    async def main():
        for mcp, kw in calls:
            await tool_listing._arrived(mcp, tuple(kw.get("agents", ())), kw.get("person", ""),
                                        kw.get("or_agent", False), kw.get("agent_after", False))
    asyncio.run(main())


def test_an_arrival_lists_a_tool_with_no_labels_once_in_its_scope(arrivals):
    """An admin's instance or a manager's account lists in the agent's scope,
    a person's key in theirs; a tool with labels, an unknown tool and one
    placed on a machine list nothing."""
    arrivals.answers = [True]
    _arrive(("listing-mcp", {"agents": ("second-agent",)}), ("listing-mcp", {}),
            ("unknown-mcp", {}), ("on-a-machine", {}))
    assert arrivals.runs == [("second-agent", "")]
    arrivals.labelled.clear()
    arrivals.answers = [True]
    _arrive(("listing-mcp", {"person": "sub-1"}))
    assert arrivals.runs[-1] == (AGENT, "sub-1")


def test_a_persons_key_lists_only_where_their_own_record_is_what_the_agent_uses(arrivals):
    """Never on an agent the person is not assigned to (an admin's role does
    not widen it), nor on a Shared-only agent or one whose team account is
    on: there the agent's sessions use the agent's accounts. A session's own
    door lists in the agent's scope there instead."""
    _arrive(("listing-mcp", {"agents": ("second-agent",), "person": "sub-1"}),
            ("listing-mcp", {"person": "sub-unassigned"}))
    assert arrivals.runs == []
    arrivals.shared = {AGENT}
    _arrive(("listing-mcp", {"person": "sub-1"}))
    assert arrivals.runs == []
    _arrive(("listing-mcp", {"agents": (AGENT,), "person": "sub-1", "or_agent": True}))
    assert arrivals.runs == [(AGENT, "")]


def test_a_scope_whose_listing_got_no_tool_waits_out_its_cool_down(arrivals):
    """Saving again and again starts one listing per cool-down for that
    scope; another scope runs at once."""
    _arrive(("listing-mcp", {"person": "sub-1"}), ("listing-mcp", {"person": "sub-1"}))
    assert arrivals.runs == [(AGENT, "sub-1")]
    _arrive(("listing-mcp", {}))
    assert arrivals.runs == [(AGENT, "sub-1"), (AGENT, "")]
    arrivals.clock[0] += tool_listing.COOL_DOWN_S + 1
    _arrive(("listing-mcp", {"person": "sub-1"}))
    assert arrivals.runs[-1] == (AGENT, "sub-1") and len(arrivals.runs) == 3


def test_an_arrival_during_a_listing_waits_and_runs_if_that_one_got_no_tool(arrivals):
    """One listing at a time per server; the latest arrival meanwhile waits
    as the one pending, and runs when the running listing ends with no
    labels. After one that wrote labels it runs nothing."""
    async def main(first_lists: bool):
        arrivals.runs.clear()
        arrivals.labelled.clear()
        tool_listing._quiet.clear()
        arrivals.answers = [first_lists, True]
        arrivals.gate = asyncio.Event()
        running = asyncio.create_task(tool_listing._arrived("listing-mcp", (AGENT,), "", False))
        # An arrival's steps wait on threads, and on a loaded box a later
        # arrival's thread can answer first: wait until this one's listing runs.
        await _until(lambda: arrivals.runs)
        await tool_listing._arrived("listing-mcp", (), "sub-gone", False)
        await tool_listing._arrived("listing-mcp", (), "sub-1", False)
        assert arrivals.runs == [(AGENT, "")]
        arrivals.gate.set()
        await running
        assert not tool_listing._running and not tool_listing._pending
    asyncio.run(main(False))
    assert arrivals.runs == [(AGENT, ""), (AGENT, "sub-1")]
    asyncio.run(main(True))
    assert arrivals.runs == [(AGENT, "")]


def test_the_running_mark_is_released_when_a_listing_fails(arrivals, monkeypatch):
    async def broken(agent, mcp_name, *, person=""):
        raise RuntimeError("the build failed")
    monkeypatch.setattr(tool_listing, "list_tools", broken)

    async def main():
        with pytest.raises(RuntimeError):
            await tool_listing._arrived("listing-mcp", (), "", False)
    asyncio.run(main())
    assert not tool_listing._running


async def _until(cond, tries: int = 200) -> None:
    for _ in range(tries):
        if cond():
            return
        await asyncio.sleep(0.01)


def test_two_arrivals_raised_together_start_one_listing(arrivals):
    """The running server is checked and marked with no await between: two
    sessions that answer at the same instant (tasks fired on the same
    minute) start one listing, and the second waits behind it."""
    async def main() -> int:
        arrivals.gate = asyncio.Event()
        both = asyncio.gather(tool_listing._arrived("listing-mcp", (AGENT,), "", False),
                              tool_listing._arrived("listing-mcp", (), "sub-1", False))
        await _until(lambda: len(arrivals.runs) > 1, tries=50)
        at_once = len(arrivals.runs)
        arrivals.gate.set()
        await both
        return at_once
    assert asyncio.run(main()) == 1
    assert arrivals.runs == [(AGENT, ""), (AGENT, "sub-1")]


def test_a_listing_refused_for_want_of_a_compute_machine_cools_nothing(arrivals, monkeypatch):
    """It is owed, not answered: the machine's sign-in within the minute runs
    it in its scope, which no cool-down holds back."""
    async def no_machine(agent, mcp_name, *, person=""):
        arrivals.runs.append((agent, person))
        tool_listing._owed.add((agent, mcp_name, person))
        return False
    monkeypatch.setattr(tool_listing, "list_tools", no_machine)

    async def main():
        await tool_listing._arrived("listing-mcp", (), "sub-1", False)
        assert tool_listing.retry_owed() == 1
        await asyncio.gather(*background.running(tool_listing.OWNER))
    asyncio.run(main())
    assert arrivals.runs == [(AGENT, "sub-1"), (AGENT, "sub-1")]
    assert not tool_listing._quiet


def test_a_waiting_arrival_of_the_same_scope_runs_once_and_what_waits_behind_it_cools(arrivals, monkeypatch):
    """A wrong key saved, then the right one while the first listing runs:
    the waiting arrival runs once after a listing with no labels, past that
    scope's cool-down. A third arrival, waiting behind the second, meets it."""
    gates: list[asyncio.Event] = []
    opened = [False]

    async def gated(agent, mcp_name, *, person=""):
        arrivals.runs.append((agent, person))
        gate = asyncio.Event()
        gates.append(gate)
        if not opened[0]:
            await gate.wait()
        return False
    monkeypatch.setattr(tool_listing, "list_tools", gated)

    async def main():
        first = asyncio.create_task(tool_listing._arrived("listing-mcp", (), "sub-1", False))
        await _until(lambda: gates)
        await tool_listing._arrived("listing-mcp", (), "sub-1", False)
        gates[0].set()
        await _until(lambda: len(gates) == 2)
        await tool_listing._arrived("listing-mcp", (), "sub-1", False)
        opened[0] = True
        for gate in gates:
            gate.set()
        await first
    asyncio.run(main())
    assert arrivals.runs == [(AGENT, "sub-1"), (AGENT, "sub-1")]


def test_an_arrival_during_a_scheduled_listing_starts_no_second_listing(arrivals):
    """A turn-on's listing holds the server's mark an arrival takes: the
    arrival meanwhile waits behind it and runs once after it, when it got no
    tool, never beside it."""
    async def main():
        arrivals.gate = asyncio.Event()
        tool_listing.schedule(AGENT, "listing-mcp")
        await _until(lambda: arrivals.runs)
        tool_listing.credential_arrived("listing-mcp", agents=(AGENT,), person="sub-1")
        await _until(lambda: tool_listing._pending)
        assert arrivals.runs == [(AGENT, "")] and set(tool_listing._pending) == {"listing-mcp"}
        arrivals.gate.set()
        while jobs := background.running(tool_listing.OWNER):
            await asyncio.gather(*jobs)
    asyncio.run(main())
    assert arrivals.runs == [(AGENT, ""), (AGENT, "sub-1")]
    assert not tool_listing._running and not tool_listing._pending


def test_an_arrival_behind_a_scheduled_listing_that_got_a_tool_lists_nothing(arrivals):
    async def main():
        arrivals.gate = asyncio.Event()
        arrivals.answers = [True]
        tool_listing.schedule(AGENT, "listing-mcp")
        await _until(lambda: arrivals.runs)
        tool_listing.credential_arrived("listing-mcp", agents=(AGENT,), person="sub-1")
        await _until(lambda: tool_listing._pending)
        arrivals.gate.set()
        while jobs := background.running(tool_listing.OWNER):
            await asyncio.gather(*jobs)
    asyncio.run(main())
    assert arrivals.runs == [(AGENT, "")]


def test_the_stop_ends_a_scheduled_listing_and_the_arrival_behind_it(arrivals, monkeypatch):
    """Both are the starter's: the stop sees both, gives the listing its
    grace, cancels it, and the arrival waiting behind it lists nothing (the
    platform is stopping, as the lifespan marks it before its stop)."""
    from core import drain
    monkeypatch.setattr(drain, "_stopping", True)

    async def main():
        arrivals.gate = asyncio.Event()
        tool_listing.schedule(AGENT, "listing-mcp")
        tool_listing.credential_arrived("listing-mcp", agents=(AGENT,), person="sub-1")
        names = sorted(t.get_name() for t in background.running(tool_listing.OWNER))
        await _until(lambda: tool_listing._pending)
        cut = await background.cancel_all(grace=0.05, timeout=1.0)
        return names, cut, background.running(tool_listing.OWNER)
    names, cut, left = asyncio.run(main())
    assert names == ["tool-listing:arrival", "tool-listing:schedule"]
    assert (cut, left, arrivals.runs) == (1, [], [(AGENT, "")])


def test_a_scheduled_listings_mark_is_released_when_it_fails_or_is_cancelled(arrivals, monkeypatch):
    async def broken(agent, mcp_name, *, person=""):
        raise RuntimeError("the build failed")
    monkeypatch.setattr(tool_listing, "list_tools", broken)

    async def fails():
        with pytest.raises(RuntimeError):
            await tool_listing._scheduled(AGENT, "listing-mcp")
    asyncio.run(fails())
    assert not tool_listing._running

    async def hangs(agent, mcp_name, *, person=""):
        await asyncio.sleep(3600)
    monkeypatch.setattr(tool_listing, "list_tools", hangs)

    async def cancelled():
        task = asyncio.create_task(tool_listing._scheduled(AGENT, "listing-mcp"))
        await _until(lambda: tool_listing._running)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(cancelled())
    assert not tool_listing._running


def _first_listing_held(monkeypatch) -> tuple[list[tuple[str, str]], dict]:
    """Each listing recorded; the first waits for the scene's ``go`` and then
    raises, or hangs until it is cancelled; the next ones get no tool."""
    from core import drain
    monkeypatch.setattr(drain, "_stopping", False)
    calls: list[tuple[str, str]] = []
    scene: dict = {}

    async def listing(agent, mcp_name, *, person=""):
        calls.append((agent, person))
        if len(calls) == 1:
            scene["go"] = asyncio.Event()
            await scene["go"].wait()
            raise RuntimeError("the build failed")
        return False
    monkeypatch.setattr(tool_listing, "list_tools", listing)
    return calls, scene


async def _settle_listings() -> None:
    while jobs := background.running(tool_listing.OWNER):
        await asyncio.gather(*jobs, return_exceptions=True)


@pytest.mark.parametrize("how", ["raises", "is cancelled"])
def test_an_arrival_behind_a_scheduled_listing_that_raises_or_is_cancelled_still_lists(arrivals, monkeypatch,
                                                                                      how):
    calls, scene = _first_listing_held(monkeypatch)

    async def main():
        tool_listing.schedule(AGENT, "listing-mcp")
        await _until(lambda: "go" in scene)
        tool_listing.credential_arrived("listing-mcp", agents=(AGENT,), person="sub-1")
        await _until(lambda: tool_listing._pending)
        if how == "raises":
            scene["go"].set()
        else:
            background.live(tool_listing.OWNER, "schedule").cancel()
        await _settle_listings()
    asyncio.run(main())
    assert calls == [(AGENT, ""), (AGENT, "sub-1")]
    assert not tool_listing._running and not tool_listing._pending


def test_an_arrival_behind_an_arrival_whose_listing_raises_still_lists(arrivals, monkeypatch):
    calls, scene = _first_listing_held(monkeypatch)

    async def main():
        tool_listing.credential_arrived("listing-mcp", agents=(AGENT,))
        await _until(lambda: "go" in scene)
        tool_listing.credential_arrived("listing-mcp", agents=(AGENT,), person="sub-1")
        await _until(lambda: tool_listing._pending)
        scene["go"].set()
        await _settle_listings()
    asyncio.run(main())
    assert calls == [(AGENT, ""), (AGENT, "sub-1")]
    assert not tool_listing._running and not tool_listing._pending


def _every_listing_raises(monkeypatch) -> tuple[list[tuple[str, str]], dict]:
    """Each listing recorded; the first waits for the scene's ``go``; every one raises."""
    from core import drain
    monkeypatch.setattr(drain, "_stopping", False)
    calls: list[tuple[str, str]] = []
    scene: dict = {}

    async def listing(agent, mcp_name, *, person=""):
        calls.append((agent, person))
        if len(calls) == 1:
            scene["go"] = asyncio.Event()
            await scene["go"].wait()
        raise RuntimeError("the build failed")
    monkeypatch.setattr(tool_listing, "list_tools", listing)
    return calls, scene


@pytest.mark.parametrize("first", ["a scheduled listing", "an arrival"])
def test_an_arrival_behind_a_listing_is_listed_once_when_every_listing_raises(arrivals, monkeypatch, first):
    """A hand-over empties the server's waiting slot: an arrival is handed
    over once, and a listing that raises every time ends the chain there."""
    calls, scene = _every_listing_raises(monkeypatch)

    async def main():
        if first == "a scheduled listing":
            tool_listing.schedule(AGENT, "listing-mcp")
        else:
            tool_listing.credential_arrived("listing-mcp", agents=(AGENT,))
        await _until(lambda: "go" in scene)
        tool_listing.credential_arrived("listing-mcp", agents=(AGENT,), person="sub-1")
        await _until(lambda: tool_listing._pending)
        scene["go"].set()
        await _until(lambda: not background.running(tool_listing.OWNER))
        return len(calls)
    assert asyncio.run(main()) == 2
    assert calls[:2] == [(AGENT, ""), (AGENT, "sub-1")]
    assert not tool_listing._running and not tool_listing._pending


@pytest.mark.parametrize("first", ["a scheduled listing", "an arrival"])
def test_an_arrival_in_its_cool_down_behind_a_listing_that_raised_still_lists(arrivals, monkeypatch, first):
    """A wrong key, then the right one while a listing that raises runs: the
    arrival handed over runs past its scope's cool-down, on both roads."""
    calls, scene = _first_listing_held(monkeypatch)
    tool_listing._quiet[("listing-mcp", AGENT, "sub-1")] = arrivals.clock[0] + tool_listing.COOL_DOWN_S

    async def main():
        if first == "a scheduled listing":
            tool_listing.schedule(AGENT, "listing-mcp")
        else:
            tool_listing.credential_arrived("listing-mcp", agents=(AGENT,))
        await _until(lambda: "go" in scene)
        tool_listing.credential_arrived("listing-mcp", agents=(AGENT,), person="sub-1")
        await _until(lambda: tool_listing._pending)
        scene["go"].set()
        await _settle_listings()
    asyncio.run(main())
    assert calls == [(AGENT, ""), (AGENT, "sub-1")]


def test_an_arrival_in_its_cool_down_behind_a_scheduled_listing_with_no_tool_still_lists(arrivals):
    """A wrong key, then the right one while a turn-on's listing runs: the
    waiting arrival runs once past its scope's cool-down, as it does behind
    an arrival's listing."""
    tool_listing._quiet[("listing-mcp", AGENT, "sub-1")] = arrivals.clock[0] + tool_listing.COOL_DOWN_S

    async def main():
        arrivals.gate = asyncio.Event()
        tool_listing.schedule(AGENT, "listing-mcp")
        await _until(lambda: arrivals.runs)
        tool_listing.credential_arrived("listing-mcp", agents=(AGENT,), person="sub-1")
        await _until(lambda: tool_listing._pending)
        arrivals.gate.set()
        await _settle_listings()
    asyncio.run(main())
    assert arrivals.runs == [(AGENT, ""), (AGENT, "sub-1")]


@pytest.fixture
def listing_sessions(monkeypatch):
    """A listing's own session reads as the agent's scope, as its build
    makes it; the server's manifest is the arrivals' tool."""
    from core.session import session_state
    monkeypatch.setattr(session_state, "get_session_security",
                        lambda sid: SimpleNamespace(agent=AGENT, username="", session_scope="agent"))
    monkeypatch.setattr(mcp_permissions, "manifest_for_server", lambda server: _manifest("listing-mcp"))


def test_a_listings_own_handshake_raises_no_arrival(arrivals, listing_sessions):
    """The gateway serves the listing's own ``initialize`` too: that is no
    arrival, so it neither replaces the arrival waiting behind the listing
    nor queues one of its own."""
    async def main():
        arrivals.gate = asyncio.Event()
        first = asyncio.create_task(tool_listing._arrived("listing-mcp", (AGENT,), "", False))
        await _until(lambda: arrivals.runs)
        await tool_listing._arrived("listing-mcp", (), "sub-1", False)
        tool_listing.session_served("list-0a1b2c3d4e5f", "listing-mcp")
        await asyncio.gather(*background.running(tool_listing.OWNER))
        arrivals.gate.set()
        await first
    asyncio.run(main())
    assert arrivals.runs == [(AGENT, ""), (AGENT, "sub-1")]


def test_a_server_that_answers_its_handshake_and_offers_no_function_is_listed_once_per_cool_down(
        arrivals, listing_sessions, monkeypatch):
    """The pair that keeps the bounds: the waiting arrival passes the cool-down
    once, and the listing's own handshake raises none, so such a server's own
    answer never starts the next listing."""
    async def handshake(agent, mcp_name, *, person=""):
        arrivals.runs.append((agent, person))
        before = set(background.running(tool_listing.OWNER))
        tool_listing.session_served(f"list-{len(arrivals.runs):012x}", "listing-mcp")
        started = set(background.running(tool_listing.OWNER)) - before
        if started:
            await asyncio.wait(started)
        return False
    monkeypatch.setattr(tool_listing, "list_tools", handshake)

    async def arrive():
        await tool_listing._arrived("listing-mcp", (AGENT,), "", False)
        await asyncio.gather(*background.running(tool_listing.OWNER))
    asyncio.run(arrive())
    asyncio.run(arrive())
    assert arrivals.runs == [(AGENT, "")]
    arrivals.clock[0] += tool_listing.COOL_DOWN_S + 1
    asyncio.run(arrive())
    assert arrivals.runs == [(AGENT, "")] * 2


def test_a_person_scope_listing_refused_for_no_compute_machine_is_retried_in_that_scope(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(tool_listing, "_owed", {(AGENT, "listing-mcp", "sub-1"), (AGENT, "listing-mcp", "")})
    monkeypatch.setattr(tool_listing, "_walk", sent.extend)
    assert tool_listing.retry_owed() == 2
    assert sent == [("listing-mcp", (AGENT,), "", True), ("listing-mcp", (AGENT,), "sub-1", True)]


def test_an_owed_persons_listing_checks_their_access_again(arrivals, monkeypatch):
    """A person no longer assigned to the agent when the machine signs in
    is not listed in their own scope: the agent's scope lists instead."""
    monkeypatch.setattr(tool_listing, "_walk_queue", [])
    monkeypatch.setattr(tool_listing, "_walking", False)
    arrivals.assigned = {}

    async def main():
        await tool_listing._walk_through([("listing-mcp", (AGENT,), "sub-1", True)])
    asyncio.run(main())
    assert arrivals.runs == [(AGENT, "")]


def test_keep_maps_a_username_to_its_person_and_anyone_else_to_the_agent(monkeypatch, temp_db):
    from storage import database as task_store
    monkeypatch.setattr(task_store, "get_user_sub_by_username", {"alice": "sub-1"}.get)
    assert tool_listing._sub_of("alice") == "sub-1"
    assert tool_listing._sub_of("") == ""
    assert tool_listing._sub_of(tool_listing.outside_person("phone", "+30")) == ""
    assert tool_listing._sub_of(tool_listing.PLATFORM_PERSON) == ""
    assert tool_listing._sub_of("nobody") == ""


def test_an_arrival_raised_on_a_worker_thread_runs_on_the_platforms_loop(monkeypatch):
    """``keep`` runs in a worker thread, where no loop runs: the arrival hops
    onto the loop the boot bound, and with none nothing runs."""
    ran: list[tuple] = []

    async def fake_arrived(mcp, agents, person, or_agent=False, agent_after=False):
        ran.append((mcp, agents, person, or_agent, agent_after))
    monkeypatch.setattr(tool_listing, "_arrived", fake_arrived)
    background.unbind_loop()
    tool_listing.credential_arrived("listing-mcp")
    assert ran == []

    async def main():
        background.bind_loop()
        await asyncio.to_thread(tool_listing.credential_arrived, "listing-mcp", agents=(AGENT,), person="s")
        for _ in range(20):
            if ran:
                break
            await asyncio.sleep(0.01)
        await asyncio.gather(*background.running(tool_listing.OWNER))
    asyncio.run(main())
    assert ran == [("listing-mcp", (AGENT,), "s", False, False)]


def test_a_sessions_served_initialize_lists_a_remote_tool_with_no_labels(monkeypatch):
    """A remote tool in a Claude Code or Codex session reaches no ``keep``:
    its served ``initialize`` is the session's door, in the scope it runs
    in. A tool with labels costs nothing more than a read from memory."""
    from core.session import session_state
    ctx = SimpleNamespace(agent=AGENT, username="alice")
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: ctx if sid == "s-1" else None)
    monkeypatch.setattr(mcp_permissions, "manifest_for_server", lambda server: _manifest("ledger-mcp"))
    monkeypatch.setattr(tool_listing, "_sub_of", lambda person: {"alice": "sub-1"}.get(person, ""))
    labelled: set[str] = set()
    monkeypatch.setattr(mcp_permissions, "known_tools", lambda server: ["x"] if server in labelled else [])
    ran: list[tuple] = []

    async def fake_arrived(mcp, agents, person, or_agent=False):
        ran.append((mcp, agents, person, or_agent))
    monkeypatch.setattr(tool_listing, "_arrived", fake_arrived)

    async def main():
        tool_listing.session_served("s-1", "ledger-mcp")
        tool_listing.session_served("s-gone", "ledger-mcp")
        labelled.add("ledger-mcp")
        tool_listing.session_served("s-1", "ledger-mcp")
        await asyncio.gather(*background.running(tool_listing.OWNER))
    asyncio.run(main())
    assert ran == [("ledger-mcp", (AGENT,), "sub-1", True)]


def test_a_session_in_the_agents_space_lists_in_the_agents_scope(monkeypatch):
    """A person's chat in the agent's space runs on the agent's accounts
    (``account_context.credential_identity``): its served ``initialize``
    lists in the agent's scope, never with that person's own account."""
    from core.session import session_state
    ctx = SimpleNamespace(agent=AGENT, username="alice", session_scope="agent")
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: ctx)
    monkeypatch.setattr(mcp_permissions, "manifest_for_server", lambda server: _manifest("ledger-mcp"))
    monkeypatch.setattr(mcp_permissions, "known_tools", lambda server: [])
    monkeypatch.setattr(tool_listing, "_sub_of", lambda person: {"alice": "sub-1"}.get(person, ""))
    ran: list[tuple] = []

    async def fake_arrived(mcp, agents, person, or_agent=False, agent_after=False):
        ran.append((mcp, agents, person))
    monkeypatch.setattr(tool_listing, "_arrived", fake_arrived)

    async def main():
        tool_listing.session_served("s-1", "ledger-mcp")
        await asyncio.gather(*background.running(tool_listing.OWNER))
    asyncio.run(main())
    assert ran == [("ledger-mcp", (AGENT,), "")]


def test_a_door_that_does_not_know_the_sessions_scope_follows_a_persons_listing_with_the_agents(arrivals):
    """``keep`` holds the saved answer's key alone: a person's listing that got
    no tool is followed once by the agent's, where such a session ran."""
    arrivals.answers = [False, True]
    _arrive(("listing-mcp", {"agents": (AGENT,), "person": "sub-1", "or_agent": True, "agent_after": True}))
    assert arrivals.runs == [(AGENT, "sub-1"), (AGENT, "")]
    arrivals.runs.clear()
    arrivals.labelled.clear()
    tool_listing._quiet.clear()
    arrivals.answers = [False]
    _arrive(("listing-mcp", {"agents": (AGENT,), "person": "sub-1"}))
    assert arrivals.runs == [(AGENT, "sub-1")]
