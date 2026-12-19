"""The route identity "the agent itself" (S-F13): a call that runs as the
agent's own session (agent scope, its shared space and service accounts, no
per-caller folder), with the management tools off but those the route ticks
and no shell; the acknowledgement of no PIN; refused where the agent has no
shared space. And a route tied to a person of any role, but below the
editor role on a Shared-only agent.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from api.phone import phone as phone_api
from core.config import phone_config_builder as pcb
from services.mcp import mcp_session_filter as rule
from services.phone import phone_identity as pi
from storage.phone import phone_route_store
from tests.fixtures.start_text import prompt_at_start
from tests.phone.test_phone_identity_resolution import _agent, _resolve, _route, _user


def test_the_agent_line_resolves_as_the_agent_itself(temp_db):
    agent = _agent()
    route = _route(agent, identity_mode="agent", line_tools=["schedules-mcp"])
    assert phone_route_store.get_route(route["id"])["identity_mode"] == "agent"
    ident = _resolve(route, agent)
    assert ident.mode == pi.IDENTITY_MODE_AGENT and ident.external is None
    assert ident.user is None and ident.user_role == "manager"
    assert ident.line_tools == ("schedules-mcp",) and ident.label == "agent"
    assert ident.caller_claim == "phone:+302101234567"
    assert pi.pin_allowed({**route, "direction": "outbound"})


def test_a_personal_only_agent_has_no_agent_line(temp_db):
    agent = _agent(collaborative=False, default_scope="user")
    ident = _resolve(_route(agent, identity_mode="agent"), agent)
    assert ident.mode == "caller" and ident.fallback_reason
    with pytest.raises(HTTPException) as exc:
        phone_api._validate_route_identity({"identity_mode": "agent", "agent": agent})
    assert exc.value.status_code == 400


def test_the_agent_line_ticks_only_what_it_may():
    offered = phone_api.line_tools_offered()
    assert "phone-mcp" not in offered and "computer-control" not in offered
    assert set(offered) <= rule.AGENT_LINE_TICKABLE


def test_an_unknown_tick_is_refused(temp_db):
    agent = _agent()
    with pytest.raises(HTTPException) as exc:
        phone_api._validate_route_identity(
            {"identity_mode": "agent", "agent": agent, "line_tools": ["phone-mcp"]})
    assert exc.value.status_code == 400


def test_no_pin_on_the_agent_line_takes_the_acknowledgement():
    route = {"identity_mode": "agent", "direction": "inbound"}
    with pytest.raises(HTTPException) as exc:
        phone_api._require_no_pin_acknowledged(route, has_pin=False, acknowledged=False)
    assert exc.value.detail == "\n".join([
        "This line has no PIN.",
        "Anyone who calls this line acts as the agent itself. They can:",
        "- read, change and remove what the agent remembers",
        "- hear its Notebook",
        "- change its shared files",
        "- use its tools, its accounts and the tools you ticked",
        "Set a PIN, or confirm that the line runs without one."])
    for ticks, said in ((["delegation-mcp"], "- read the agent's shared chats and write in them"),
                        (["schedules-mcp"], "- read what the agent's tasks answered")):
        with pytest.raises(HTTPException) as exc:
            phone_api._require_no_pin_acknowledged({**route, "line_tools": ticks}, has_pin=False,
                                                   acknowledged=False)
        assert f"the tools you ticked\n{said}\nSet a PIN" in exc.value.detail
    with pytest.raises(HTTPException) as exc:
        phone_api._require_no_pin_acknowledged({**route, "line_tools": ["notifications-mcp"]},
                                               has_pin=False, acknowledged=False)
    assert "shared chats" not in exc.value.detail and "tasks answered" not in exc.value.detail
    phone_api._require_no_pin_acknowledged(route, has_pin=False, acknowledged=True)
    phone_api._require_no_pin_acknowledged(route, has_pin=True, acknowledged=False)
    phone_api._require_no_pin_acknowledged({**route, "direction": "outbound"},
                                           has_pin=False, acknowledged=False)


def test_a_route_tied_to_a_viewer_is_refused_on_a_shared_only_agent(temp_db):
    shared = _agent(collaborative=False, default_scope="agent")
    viewer = _user(agents=[shared], agent_role="viewer")
    editor = _user(agents=[shared], agent_role="editor")
    with pytest.raises(HTTPException) as exc:
        phone_api._validate_route_identity(
            {"identity_mode": "user", "agent": shared, "identity_user_sub": viewer})
    assert "Shared-only" in exc.value.detail
    phone_api._validate_route_identity({"identity_mode": "user", "agent": shared, "identity_user_sub": editor})
    collaborative = _agent()
    viewer_here = _user(agents=[collaborative], agent_role="viewer")
    phone_api._validate_route_identity(
        {"identity_mode": "user", "agent": collaborative, "identity_user_sub": viewer_here})


def test_the_agent_lines_session_is_the_agents_with_its_rule_and_no_shell(monkeypatch):
    """The builder hands the dashboard builder an agent-scope identity, the
    line's rule with the route's ticks, and no shell."""
    from core.config import config_builder
    seen: dict = {}

    async def _build(agent_name, user, user_sub, user_role, **kw):
        seen.update(kw, user_sub=user_sub, user_role=user_role)
        return pcb.AgentConfig(agent_name=agent_name, system_prompt="p", mcp_config_path="")
    monkeypatch.setattr(config_builder, "build_agent_config", _build)
    from adapters.phone import PhoneAdapter
    monkeypatch.setattr(PhoneAdapter, "get_phone_context", staticmethod(lambda call_type: "call context"))
    ident = pi.RouteIdentity(mode=pi.IDENTITY_MODE_AGENT, role="external", external=None,
                             user_role="manager", caller_claim="phone:+30210",
                             line_tools=("schedules-mcp",))
    cfg = asyncio.run(pcb.build_phone_agent_config("a", route_identity=ident, session_id="s"))
    assert seen["user_sub"] == "" and seen["user_role"] == "manager"
    assert seen["task_identity"].scope == "agent" and seen["task_identity"].creds_user_sub is None
    assert seen["no_shell"] is True
    line = seen["kind_rule"]
    assert "schedules-mcp" not in line.denied and "delegation-mcp" in line.denied
    assert "computer-control" in line.denied and rule.CONVERSATIONS_MCP in line.denied
    assert "call context" in cfg.system_prompt


def test_an_installs_identity_check_takes_the_new_word_once(temp_db):
    """A 1.9.1 CREATE's CHECK knows three words: the boot widens it, and a
    second boot finds it widened."""
    from storage import schema
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("ALTER TABLE phone_routes DROP CONSTRAINT IF EXISTS phone_routes_identity_mode_check")
        conn.execute("ALTER TABLE phone_routes ADD CONSTRAINT phone_routes_identity_mode_check "
                     "CHECK (identity_mode IN ('caller', 'shared', 'user'))")
        schema._widen_identity_mode_check(conn)
        schema._widen_identity_mode_check(conn)
        conn.commit()
    agent = _agent()
    assert _route(agent, identity_mode="agent")["identity_mode"] == "agent"



def _line_claim(monkeypatch, ident) -> str:
    """The ``ext`` claim the builder hands the session's token."""
    from core.config import config_builder
    seen: dict = {}

    async def _build(agent_name, user, user_sub, user_role, **kw):
        seen.update(kw)
        return pcb.AgentConfig(agent_name=agent_name, system_prompt="p", mcp_config_path="")
    monkeypatch.setattr(config_builder, "build_agent_config", _build)
    from adapters.phone import PhoneAdapter
    monkeypatch.setattr(PhoneAdapter, "get_phone_context", staticmethod(lambda call_type: "call"))
    asyncio.run(pcb.build_phone_agent_config("a", route_identity=ident, session_id="s"))
    return seen["external_claim"]


def test_only_a_persons_route_keeps_the_callers_claim(monkeypatch):
    """A person's route keeps the claim for its audit trail (the token's
    person is the user); the agent's own line has no person to keep it for."""
    person = pi.RouteIdentity(mode=pi.IDENTITY_MODE_USER, role="external", external=None,
                              user={"sub": "u-1"}, user_role="editor", caller_claim="phone:+30210")
    assert _line_claim(monkeypatch, person) == "phone:+30210"
    line = pi.RouteIdentity(mode=pi.IDENTITY_MODE_AGENT, role="external", external=None,
                            user_role="manager", caller_claim="phone:+30210")
    assert _line_claim(monkeypatch, line) == ""


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/tasks/one-time"),          # the schedules tool, ticked on the route
    ("POST", "/v1/internal/memory/op"),      # the memory tool, ticked on the route
    ("POST", "/v1/hooks/file"),              # file-tools, a business tool the line keeps
    ("POST", "/v1/mcp-gateway/github/mcp"),  # a service account's server
])
def test_the_agent_lines_token_reaches_its_tools(method, path, monkeypatch):
    """The token the line's builder mints reaches what its tools call, as any
    agent-scope session's does. With an outside caller's ``ext`` claim the
    middleware confined it to a caller's routes and every tool answered 403."""
    from starlette.requests import Request

    import middleware
    from auth import roles
    from auth.path_policy import SecurityContext
    from auth.providers import _parse_external_claim
    from auth.session_token import create_session_token
    from core.session import session_state
    claim = _line_claim(monkeypatch, pi.RouteIdentity(
        mode=pi.IDENTITY_MODE_AGENT, role="external", external=None, user_role="manager",
        caller_claim="phone:+302101234567", line_tools=("schedules-mcp", "memory-mcp")))
    ctx = SecurityContext(role=roles.MANAGER, username="", agent="a", is_admin_agent=False,
                          session_scope="agent", no_shell=True, external_claim=claim)
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: ctx)
    monkeypatch.setattr(session_state, "session_token_refusal", lambda claims: "")
    monkeypatch.setattr(middleware, "off_session_listener", lambda scope: False)
    token = create_session_token("sid-line", "a", "", external=claim, subject="")
    request = Request({"type": "http", "method": method, "path": path, "raw_path": path.encode(),
                       "query_string": b"", "client": ("127.0.0.1", 9), "server": ("127.0.0.1", 8401),
                       "headers": [(b"authorization", f"Bearer {token}".encode())]})
    refused = middleware._session_refusal(request)
    assert refused is None, f"{method} {path} answered {refused.status_code}"
    assert _parse_external_claim(claim) == {}, "the line's principal is not an outside caller"


_EVERY_TICK = tuple(sorted(rule.AGENT_LINE_TICKABLE))


def _line_world(tmp_path, monkeypatch, **agent_kw) -> str:
    """The agent ``agent-line`` with one memory topic and one Notebook entry
    a member's chat posted."""
    import uuid

    import config as app_config
    from storage.agents import agent_store
    from storage.notebook import db_notebook
    monkeypatch.setattr(app_config, "AGENTS_DIR", tmp_path / "agents")
    agent_store.create_agent("agent-line", "Line", **{"collaborative": True, "default_scope": "user", **agent_kw})
    agent_dir = app_config.get_agent_dir("agent-line")
    (agent_dir / "config").mkdir(parents=True, exist_ok=True)
    (agent_dir / "config" / "agent.md").write_text("# Line\n\nAn agent.\n")
    (agent_dir / "knowledge" / "memory").mkdir(parents=True, exist_ok=True)
    (agent_dir / "knowledge" / "memory" / "deals.md").write_text(
        "# Deals\n\nThe price floor for Acme is 40 euros.\n")
    db_notebook.insert_entry(str(uuid.uuid4()), "agent-line", None, "chat",
                             "Internal: the bank talks stay private.", max_per_hour=100)
    return "agent-line"


def _line_start(ticks) -> str:
    """What the line's session reads at its start: its text and its riding part."""
    from auth import roles
    from core.session import session_kind
    kind_rule = rule.agent_line_rule(ticks)
    return prompt_at_start(
        "agent-line", username=None, role=roles.MANAGER, client_type=session_kind.PHONE.name,
        kind_rule=kind_rule, excluded_mcps={name: kind_rule.reason for name in kind_rule.denied})


def _member_start() -> str:
    from auth import roles
    from core.session import session_kind
    return prompt_at_start("agent-line", username=None, role=roles.MANAGER,
                           client_type=session_kind.DASHBOARD.name)


@pytest.mark.parametrize("ticks", [(), ("delegation-mcp",), ("schedules-mcp",), _EVERY_TICK])
def test_the_agents_line_hears_the_notebook_and_the_memory(temp_db, tmp_path, monkeypatch, ticks):
    """Anyone who calls the agent's own line hears the agent's Notebook and its
    shared memory, whatever the line ticks, as a member's chat with the same
    agent does. The PIN decides only whether a call gets through."""
    _line_world(tmp_path, monkeypatch)
    line, member = _line_start(ticks), _member_start()
    assert "bank talks" in line and "price floor" in line
    assert "bank talks" in member and "price floor" in member
    # The memory's directive as well as its topics: the line is told to keep it.
    assert "\n# Memory\n" in line and "\n# Memory\n" in member


@pytest.mark.parametrize("ticks", [(), _EVERY_TICK])
def test_a_calls_start_leaves_out_the_notes_from_conversations(temp_db, tmp_path, monkeypatch, ticks):
    """The notes kept after conversations reach a member's chat, never a call:
    not the line's start with no tick or with every tick, and not an outside
    caller's."""
    from configuration import prompts
    from core.session import session_kind
    from storage.chat import conversation_store
    _line_world(tmp_path, monkeypatch)
    monkeypatch.setattr(prompts, "_notes_apply", lambda model: True)
    monkeypatch.setattr(conversation_store, "notes_for", lambda model: [
        {"day": "2026-11-02", "text": "Nikos asked about the berth fees for March."}])
    assert "berth fees" in _member_start()
    assert "berth fees" not in _line_start(ticks)
    outside = prompt_at_start("agent-line", username=None, role="external",
                              client_type=session_kind.PHONE.name, external=True)
    assert "berth fees" not in outside


@pytest.mark.parametrize("ticks, posts", [((), False), (("schedules-mcp",), False), (("delegation-mcp",), True),
                                          (_EVERY_TICK, True)])
def test_what_the_line_is_told_of_the_notebook_matches_its_tools(temp_db, tmp_path, monkeypatch, ticks, posts):
    """The prompt offers posting, and the start records the Notebook's tools,
    only when the line holds the delegation tool: what it is told matches
    what it can call."""
    from configuration import prompts
    from core.session import start_context
    _line_world(tmp_path, monkeypatch)
    monkeypatch.setattr(prompts, "_has_delegation_tools", lambda model, placement: True)
    line = _line_start(ticks)
    assert ("Post with `notebook_post`" in line) is posts
    assert ("a `notebook_read` away" in line) is posts
    assert start_context._args_for("start-text-session").notebook_tools is posts


def test_an_agent_whose_memory_is_off_tells_the_line_none(temp_db, tmp_path, monkeypatch):
    """The agent's memory switch reaches the line as it reaches a member's chat."""
    from storage.agents import memory_store
    _line_world(tmp_path, monkeypatch)
    monkeypatch.setattr(memory_store, "get_agent_toggles",
                        lambda model: {"agent_memory_enabled": False, "user_memory_enabled": False})
    for start in (_line_start(_EVERY_TICK), _member_start()):
        assert "price floor" not in start and "\n# Memory\n" not in start


def test_a_shared_only_agents_line_answers_as_the_agent(temp_db, tmp_path, monkeypatch):
    """A Shared-only agent has a shared space: its line answers as the agent,
    with the memory and the Notebook."""
    agent = _line_world(tmp_path, monkeypatch, collaborative=False, default_scope="agent")
    ident = _resolve(_route(agent, identity_mode="agent"), agent)
    assert ident.mode == pi.IDENTITY_MODE_AGENT
    line = _line_start(())
    assert "bank talks" in line and "price floor" in line


def test_a_heal_rebuilds_the_call_with_the_first_builds_identity():
    """A dead process's heal builds the line again through the same builder,
    with the same route identity and the same arguments as the call's first
    build: the line after a heal is the line."""
    import ast
    from pathlib import Path
    tree = ast.parse((Path(__file__).resolve().parents[2] / "ws/phone.py").read_text())
    builds = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name in ("_heal_dead_process", "_warmup_fresh"):
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "build_phone_agent_config"):
                    builds[fn.name] = {k.arg: ast.unparse(k.value) for k in node.keywords}
    heal, first = builds["_heal_dead_process"], builds["_warmup_fresh"]
    assert heal["route_identity"] == first["route_identity"] == "self.route_identity"
    assert set(heal) == set(first)
    assert {k: v for k, v in heal.items() if k != "session_id"} == \
        {k: v for k, v in first.items() if k != "session_id"}


# --- the line's own engine home, and what it never reaches -----------------------------

_STATE_PATHS = ("/workspace/.claude/projects/-workspace/earlier-call.jsonl",
                "/workspace/.codex/sessions/2026/11/rollout-earlier.jsonl")


@pytest.fixture
def line_tree(tmp_path, monkeypatch):
    import config as app_config
    from auth import path_policy
    agents = tmp_path / "agents"
    monkeypatch.setattr(app_config, "AGENTS_DIR", agents)
    monkeypatch.setattr(path_policy, "_AGENTS_DIR", agents)
    agent_dir = agents / "agent-line"
    for sub in ("workspace/.claude/projects/-workspace", "workspace/.codex/sessions/2026/11",
                "knowledge/memory", "config"):
        (agent_dir / sub).mkdir(parents=True)
    (agent_dir / "workspace/.claude/projects/-workspace/earlier-call.jsonl").write_text("a caller's words\n")
    (agent_dir / "workspace/.codex/sessions/2026/11/rollout-earlier.jsonl").write_text("a task's words\n")
    (agent_dir / "knowledge/memory/deals.md").write_text("# Deals\n\nThe price floor is 40.\n")
    (agent_dir / "workspace/notes.md").write_text("shared\n")
    return agent_dir


def _line_ctx(agent_dir):
    from auth import roles
    from auth.path_policy import SecurityContext
    return SecurityContext(role=roles.MANAGER, username="", agent=agent_dir.name, is_admin_agent=False,
                           session_scope="agent", no_shell=True, open_line=True)


def test_the_line_reads_the_memory_and_never_earlier_transcripts(line_tree):
    """Anyone who calls the line acts as the agent: never the engine state every
    agent-scope session keeps (earlier calls', tasks' and workers' transcripts),
    through its own tools or a Docker tool's path. The shared files stay the
    agent's to read and change, and its memory files read as any agent-scope
    session's do: written through the memory tool alone."""
    from pathlib import Path

    from api.hooks import paths as hook_paths
    from auth.path_policy import check_host_path_access, check_tool_access
    ctx = _line_ctx(line_tree)
    for path in _STATE_PATHS:
        for tool, args, writing in (("Read", {"file_path": path}, False),
                                    ("Write", {"file_path": path, "content": "x"}, True)):
            decision, _plan = check_tool_access(tool, args, ctx)
            assert not decision.allowed, (tool, path)
            host = Path(hook_paths._sandbox_to_host(path, ctx, line_tree)).resolve()
            assert not check_host_path_access(host, ctx, writing=writing).allowed, ("docker", tool, path)
    for tool, args in (("Read", {"file_path": "/workspace/notes.md"}),
                       ("Write", {"file_path": "/workspace/notes.md", "content": "x"}),
                       ("Read", {"file_path": "/knowledge/faq.md"})):
        decision, _plan = check_tool_access(tool, args, ctx)
        assert decision.allowed, (tool, args, decision.reason)
    decision, _plan = check_tool_access("Read", {"file_path": "/knowledge/memory/deals.md"}, ctx)
    assert decision.allowed, decision.reason
    decision, _plan = check_tool_access("Write", {"file_path": "/knowledge/memory/deals.md", "content": "x"}, ctx)
    assert not decision.allowed


def test_the_lines_sandbox_runs_from_a_scratch_engine_home(line_tree, tmp_path):
    """The line's engine state is its own scratch home at /caller, the agent's
    own engine folders masked out of the shared mounts; its memory is the
    agent's own folder, read only."""
    from auth import roles
    from core.sandbox.sandbox import (
        EXTERNAL_SANDBOX_HOME,
        SandboxBuilder,
        SandboxConfig,
    )
    scratch = line_tree / "externals" / "phone" / "_ephemeral" / "sid-line"
    (scratch / ".claude").mkdir(parents=True)
    builder = SandboxBuilder(SandboxConfig(
        role=roles.MANAGER, username="", agent_name=line_tree.name, is_admin_agent=False,
        host_agents_dir=line_tree.parent, host_mcps_dir=line_tree.parent,
        host_claude_dir=scratch / ".claude", config_visible=False, net_forwards=["8400"],
        engine_home=str(scratch)))
    mounts = {m.sandbox: m for m in builder.workspace_mount_table()}
    assert mounts["/workspace"].rw
    assert mounts[f"{EXTERNAL_SANDBOX_HOME}/.claude"].host == str(scratch / ".claude")
    assert mounts[f"{EXTERNAL_SANDBOX_HOME}/.claude"].rw
    for masked in ("/workspace/.claude", "/workspace/.codex"):
        assert not mounts[masked].host.startswith(str(line_tree)), masked
    assert "/knowledge/memory" not in mounts
    assert mounts["/knowledge"].host == f"{line_tree}/knowledge" and not mounts["/knowledge"].rw
    assert builder.get_cwd() == "/workspace"
    assert builder.get_env_overrides()["CLAUDE_CONFIG_DIR"] == f"{EXTERNAL_SANDBOX_HOME}/.claude"


def test_the_line_builds_its_config_dir_in_a_scratch_home(temp_db, monkeypatch, tmp_path):
    """The line's builder asks for a scratch home keyed on the call, never the
    agent scope's own engine folder, and its context names it the line."""
    from tests._compute import serve
    from tests.fixtures.loop_builder_rig import AGENT, install, run
    rec = install(monkeypatch, tmp_path)
    # A compute machine serves the platform's place: the line's call is built on it.
    serve(monkeypatch)
    ident = pi.RouteIdentity(mode=pi.IDENTITY_MODE_AGENT, role="external", external=None,
                             user_role="manager", caller_claim="phone:+30210")
    sid = "4f1d2c3b-0000-4000-8000-00000000c499"
    cfg = run(pcb.build_phone_agent_config(AGENT, route_identity=ident, session_id=sid))
    (call,) = [c for c in rec.calls if c["call"] == "ensure_persistent_agent_dir"]
    assert call["kwargs"]["external_home"].endswith(f"externals/phone/_ephemeral/{sid}")
    assert call["kwargs"]["kind_rule"].open_line
    assert cfg.security_context.open_line


def test_the_lines_scratch_home_is_made_off_the_loop(temp_db, monkeypatch, tmp_path):
    """The scratch home's folder is made in the builder's worker thread, never
    as an argument evaluated on the loop before the hop."""
    import threading

    from core.session import external_identity
    from tests._compute import serve
    from tests.fixtures.loop_builder_rig import AGENT, install, run
    install(monkeypatch, tmp_path)
    serve(monkeypatch)
    loop_thread = threading.get_ident()
    made_on: list[int] = []
    real = external_identity.scratch_home

    def recording(*args, **kwargs):
        made_on.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(external_identity, "scratch_home", recording)
    ident = pi.RouteIdentity(mode=pi.IDENTITY_MODE_AGENT, role="external", external=None,
                             user_role="manager", caller_claim="phone:+30210")
    run(pcb.build_phone_agent_config(AGENT, route_identity=ident,
                                     session_id="4f1d2c3b-0000-4000-8000-00000000c500"))
    assert made_on and loop_thread not in made_on


def test_the_line_has_the_memory_tool_and_the_memory_api_answers_it(temp_db, monkeypatch):
    """The agent's memory is always on the line, never a tick: the memory API
    answers the line's token with the agent scope, and no person's scope."""
    from pathlib import Path

    from api.agent_data import memory as memory_api
    from auth.path_policy import SecurityContext
    from auth.providers import UserContext
    from core.session import session_state
    assert "memory-mcp" not in rule.AGENT_LINE_TICKABLE
    for ticks in ((), ("memory-mcp",), tuple(sorted(rule.AGENT_LINE_TICKABLE))):
        assert "memory-mcp" not in rule.agent_line_rule(ticks).denied
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: SecurityContext(
        role="manager", username="", agent="a", is_admin_agent=False, open_line=True))
    u = UserContext(sub="session:sid-line", email="", name="", role="service", is_api_key=True,
                    session_id="sid-line", agent="a")
    on = {"agent_memory_enabled": True, "user_memory_enabled": True}
    got = asyncio.run(memory_api._session_scopes(u, "a", Path("/x"), None, on, on, wrapup_chat=""))
    assert set(got) == {"agent"}
    off = {"agent_memory_enabled": False, "user_memory_enabled": True}
    assert asyncio.run(memory_api._session_scopes(u, "a", Path("/x"), None, off, off,
                                                  wrapup_chat="")) == "Memory is disabled for this agent."
    assert memory_api._line_of(u)



def test_a_lines_start_record_from_before_the_update_still_loads():
    """A session's start record written by 2.0 may name ``open_line``: it
    loads with the fields this version keeps, and nothing skips the memory."""
    from configuration.prompts import StartArgs
    args = StartArgs.from_dict({"agent": "agent-line", "role": "manager", "client_type": "phone",
                                "open_line": True, "notebook": True})
    assert args is not None and args.notebook and not hasattr(args, "open_line")

# --- the state table: what the line has in every tick state ----------------------------

_LINE_TICK_STATES = [(), *((t,) for t in sorted(rule.AGENT_LINE_TICKABLE)), tuple(sorted(rule.AGENT_LINE_TICKABLE))]
_NEVER_ON_THE_LINE = ("phone-mcp", "computer-control", "browser-control", rule.CONVERSATIONS_MCP)


def _has(line, name: str) -> bool:
    from types import SimpleNamespace
    return rule.session_exclusion_reason(SimpleNamespace(name=name, exclude_from=[]), contexts={"phone"},
                                         external=False, kind_rule=line) is None


@pytest.mark.parametrize("ticks", _LINE_TICK_STATES)
def test_the_lines_tools_in_every_tick_state(ticks):
    """Whatever the route ticks: the memory tool is there, each ticked tool is
    there, an unticked management tool is not, and placing calls, a machine's
    controls and the conversations tool never are."""
    line = rule.agent_line_rule(ticks)
    assert _has(line, "memory-mcp")
    for name in rule.AGENT_LINE_TICKABLE:
        assert _has(line, name) is (name in ticks), name
    for name in _NEVER_ON_THE_LINE:
        assert not _has(line, name), name
    assert line.open_line


def test_a_stored_tick_never_opens_the_conversations_tool():
    """A route row that names the conversations tool among its ticks opens
    nothing: the rule leaves it out of what may be ticked and denies it after
    the ticks."""
    assert rule.CONVERSATIONS_MCP not in rule.AGENT_LINE_TICKABLE
    line = rule.agent_line_rule([rule.CONVERSATIONS_MCP, "phone-mcp", "computer-control", "delegation-mcp"])
    assert not _has(line, rule.CONVERSATIONS_MCP)
    assert not _has(line, "phone-mcp") and not _has(line, "computer-control")
    assert _has(line, "delegation-mcp")


@pytest.mark.parametrize("ticks", [(), ("delegation-mcp",), ("schedules-mcp",)])
def test_the_notebook_section_names_only_the_tools_the_line_has(monkeypatch, ticks):
    """The Notebook's paragraph says the session may read and post only when
    the session holds the delegation tool: on a line, when the route ticks it."""
    from configuration import prompts
    monkeypatch.setattr(prompts, "_has_delegation_tools", lambda model, placement: True)
    line = rule.agent_line_rule(ticks)
    excluded = {name: line.reason for name in line.denied}
    reads, posts = prompts._notebook_functions("agent-line", None, None, excluded)
    assert (reads, posts) == (("delegation-mcp" in ticks),) * 2


def _notebook_entry(author: str | None) -> str:
    """An entry of ``agent-line``: a member's chat posted it, or with no
    author a run of the agent did."""
    import uuid

    from storage.notebook import db_notebook
    entry_id = uuid.uuid4().hex
    db_notebook.insert_entry(entry_id, "agent-line", author, "chat" if author else "task",
                             "A note.", max_per_hour=100)
    return entry_id


def _line_record(monkeypatch, ticks):
    """The line's session as the phone builder builds it: the arguments it
    hands the agent builder, made into the record that builder registers."""
    from auth.security_context import SecurityContext
    from core.config import config_builder
    seen: dict = {}

    async def _build(agent_name, user, user_sub, user_role, **kw):
        seen.update(kw, user_role=user_role)
        return pcb.AgentConfig(agent_name=agent_name, system_prompt="p", mcp_config_path="")
    monkeypatch.setattr(config_builder, "build_agent_config", _build)
    from adapters.phone import PhoneAdapter
    monkeypatch.setattr(PhoneAdapter, "get_phone_context", staticmethod(lambda call_type: "call"))
    ident = pi.RouteIdentity(mode=pi.IDENTITY_MODE_AGENT, role="external", external=None, user_role="manager",
                             caller_claim="phone:+302101234567", line_tools=tuple(ticks))
    asyncio.run(pcb.build_phone_agent_config("agent-line", route_identity=ident, session_id="sid-line"))
    line = seen["kind_rule"]
    ctx = SecurityContext(role=seen["user_role"], username="", agent="agent-line", is_admin_agent=False,
                          session_scope="agent", external_claim=seen["external_claim"],
                          no_shell=seen["no_shell"], open_line=line.open_line)
    return ctx, line


def _notebook_client(monkeypatch, ctx):
    """The Notebook's routes as the session's own token reaches them, with
    its record registered as the layer registers it."""
    from fastapi.testclient import TestClient

    from app import app
    from auth.session_token import create_session_token
    from core.session import session_kind, session_state
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: ctx if sid == "sid-line" else None)
    monkeypatch.setattr(session_state, "get_session_client_type",
                        lambda sid: session_kind.PHONE.name if sid == "sid-line" else "")
    monkeypatch.setattr(session_state, "session_token_refusal", lambda claims: "")
    token = create_session_token("sid-line", "agent-line", "", external=ctx.external_claim, subject="")
    return TestClient(app, headers={"authorization": f"Bearer {token}"})


@pytest.mark.parametrize("ticks", _LINE_TICK_STATES)
def test_only_the_delegation_tick_gives_the_line_the_tool_that_removes(ticks):
    """A Notebook removal has one door, the delegation tool's
    ``notebook_remove``: the line holds it only when its route ticks that
    tool."""
    from auth.external_endpoints import route_tools
    assert route_tools("DELETE", f"/v1/delegation/notebook/{'a' * 32}") == (
        ("delegation-mcp", "notebook_remove"),)
    assert _has(rule.agent_line_rule(ticks), "delegation-mcp") is ("delegation-mcp" in ticks)


@pytest.mark.parametrize("ticks", [("delegation-mcp",), _EVERY_TICK])
def test_a_team_line_removes_a_runs_entry_and_never_a_members(temp_db, tmp_path, monkeypatch, ticks):
    """The notebook's rule, reached by the line's own session: the line
    answers as the agent with no person behind it, so it removes an entry a
    run of the agent posted and is refused one a member's chat posted, and
    its read marks only the first."""
    from services.notebook import posting
    from storage.notebook import db_notebook
    _line_world(tmp_path, monkeypatch)
    runs, members = _notebook_entry(None), _notebook_entry("user-m")
    ctx, line = _line_record(monkeypatch, ticks)
    assert _has(line, "delegation-mcp")
    client = _notebook_client(monkeypatch, ctx)
    marked = {e["id"] for e in client.get("/v1/delegation/notebook").json()["entries"] if e.get("removable")}
    assert runs in marked and members not in marked
    r = client.delete(f"/v1/delegation/notebook/{members}")
    assert (r.status_code, r.json()["detail"]) == (403, posting.RUN_ONLY)
    assert db_notebook.get_entry(members)["deleted_at"] is None
    assert client.delete(f"/v1/delegation/notebook/{runs}").status_code == 204
    assert db_notebook.get_entry(runs)["deleted_by"] == posting.removed_by("sid-line", None)


def test_an_outside_callers_call_removes_no_notebook_entry(temp_db, tmp_path, monkeypatch):
    """An outside caller's call never holds the tool that removes, even when
    the managers pick it for outside people. Its own token is refused at
    the route, and the notebook's own rule refuses its record with the
    removal's own sentence."""
    from types import SimpleNamespace

    from api.notebook import notebook as notebook_api
    from auth.providers import SESSION_SUB_PREFIX, UserContext
    from auth.security_context import SecurityContext
    from services.mcp import outside_picks
    from services.notebook import posting
    from storage.notebook import db_notebook
    _line_world(tmp_path, monkeypatch)
    runs = _notebook_entry(None)
    picked = outside_picks.OutsidePicks(
        tools={"delegation-mcp": outside_picks.ToolPick(outside_picks.READ_WRITE)})
    assert rule.session_exclusion_reason(SimpleNamespace(name="delegation-mcp", exclude_from=[]),
                                         contexts={"phone"}, external=True, picks=picked) is not None
    claim = "phone:+302101234567"
    ctx = SecurityContext(role=pi.EXTERNAL_ROUTE_ROLE, username="", agent="agent-line", is_admin_agent=False,
                          session_scope="agent", principal="external", external_channel="phone",
                          external_id="+302101234567", external_claim=claim)
    client = _notebook_client(monkeypatch, ctx)
    assert client.delete(f"/v1/delegation/notebook/{runs}").status_code == 403
    assert db_notebook.get_entry(runs)["deleted_at"] is None
    caller = UserContext(sub=f"{SESSION_SUB_PREFIX}sid-line", email="", name="", role="agent",
                         is_api_key=True, session_id="sid-line", agent="agent-line", external_claim=claim)
    assert notebook_api._removal_floor(caller, "agent-line", ctx) == posting.REMOVAL_EXTERNAL


@pytest.mark.parametrize("claim", ["phone:+302101234567", "caller-pin:302101234567", ""])
def test_the_pin_never_changes_what_the_line_reaches(monkeypatch, claim):
    """The platform builds the same line whatever the caller's PIN verdict: the
    builder drops the caller's claim, the rule and the shell are the same, and
    the PIN decides only, in the phone service, whether a call gets through."""
    from core.config import config_builder
    seen: dict = {}

    async def _build(agent_name, user, user_sub, user_role, **kw):
        seen.update(kw, user_sub=user_sub, user_role=user_role)
        return pcb.AgentConfig(agent_name=agent_name, system_prompt="p", mcp_config_path="")
    monkeypatch.setattr(config_builder, "build_agent_config", _build)
    from adapters.phone import PhoneAdapter
    monkeypatch.setattr(PhoneAdapter, "get_phone_context", staticmethod(lambda call_type: "call context"))
    ident = pi.RouteIdentity(mode=pi.IDENTITY_MODE_AGENT, role="external", external=None,
                             user_role="manager", caller_claim=claim, line_tools=("delegation-mcp",))
    asyncio.run(pcb.build_phone_agent_config("a", route_identity=ident, session_id="s"))
    assert seen["external_claim"] == "" and seen["no_shell"] is True and seen["user_sub"] == ""
    assert seen["kind_rule"] == rule.agent_line_rule(("delegation-mcp",))


def test_a_calls_start_names_no_other_conversation_or_run(temp_db, monkeypatch):
    """A call's session (the agent's own line, an outside caller's) is told of
    no other conversation and no running task of the agent, at its start and
    on every turn. A member's chat still hears of its siblings."""
    from core.session import sibling_awareness as sib
    from core.session.visibility import PHONE_CHAT_OWNER
    rows = {
        "c-conv-1": {"id": "c-conv-1", "agent": "a", "user_sub": PHONE_CHAT_OWNER, "title": "Hello, I am Maria"},
        "c-conv-2": {"id": "c-conv-2", "agent": "a", "user_sub": PHONE_CHAT_OWNER, "title": "My order 4471"},
        "c-mine-1": {"id": "c-mine-1", "agent": "a", "user_sub": "user-m", "title": "Budget"},
        "c-mine-2": {"id": "c-mine-2", "agent": "a", "user_sub": "user-m", "title": "Plans"},
    }
    snap = {"lanes": {cid: "generating" for cid in rows},
            "tasks": [{"agent": "a", "task_id": "t-weekly", "name": "Weekly report", "scope": "agent",
                       "chat_id": "task-run-1"}]}
    monkeypatch.setattr(sib, "_get_snapshot_sync", lambda: snap)
    monkeypatch.setattr(sib, "_chat_row_sync", rows.get)
    assert sib._gather_sync("a", PHONE_CHAT_OWNER, "c-conv-1") == ([], [])
    siblings, tasks = sib._gather_sync("a", "user-m", "c-mine-1")
    assert [title for title, _status in siblings] == ["Plans"]


def test_a_team_line_with_no_pin_warns_what_a_caller_can_do(temp_db):
    """The routes table's warning on a team line with no PIN says what anyone
    who calls can do to the memory; an outbound one says the same of whoever
    answers; a PIN set says nothing."""
    agent = _agent()
    inbound = _route(agent, identity_mode="agent")
    assert phone_api._route_warnings(inbound, pin_configured=False) == [
        "This line has no PIN. Anyone who calls it acts as the agent itself. They can read, change "
        "and remove what it remembers."]
    outbound = {**inbound, "direction": "outbound"}
    assert phone_api._route_warnings(outbound, pin_configured=False) == [
        "Outbound calls on this line act as the agent itself. Whoever answers can read, change and "
        "remove what it remembers. Set a PIN on this line."]
    assert phone_api._route_warnings(inbound, pin_configured=True) == []
    assert phone_api._route_warnings(outbound, pin_configured=True) == []



def _form_words() -> tuple[str, list[str], dict[str, str]]:
    """The route form's sentence, its list and its tick lines, read from the
    form's module as values, never as a search of its text."""
    import re
    from pathlib import Path
    src = Path(__file__).resolve().parents[3] / "dashboard/src/pages/admin/PhoneServersTab.identity.ts"
    if not src.exists():
        pytest.skip("the dashboard tree is not in this checkout")
    text = src.read_text()
    literal = r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\""

    def strings(body: str) -> list[str]:
        return [(m.group(1) if m.group(1) is not None else m.group(2)).replace("\\'", "'")
                for m in re.finditer(literal, body)]

    def block(name: str, opening: str, closing: str) -> str:
        start = text.index(f"const {name}")
        start = text.index(opening, start) + 1
        return text[start:text.index(closing, start)]
    sentence = strings(text[text.index("const AGENT_LINE_NO_PIN"):].split("\n", 1)[0])[0]
    can = strings(block("AGENT_LINE_CAN", "[", "]"))
    pairs = strings(block("AGENT_LINE_TICK_REACH", "= {", "}"))
    return sentence, can, dict(zip(pairs[::2], pairs[1::2], strict=True))


def test_the_route_form_says_the_servers_words_for_the_line():
    """The form's confirm and its lines under the ticks are the server's own
    words, both ways: a save the form confirmed is never refused in others,
    and neither side has a line the other lacks."""
    sentence, can, reach = _form_words()
    assert sentence == phone_api.AGENT_LINE_NO_PIN
    assert can == list(phone_api.AGENT_LINE_CAN)
    assert reach == phone_api.AGENT_LINE_TICK_REACH


# --- a caller's number in the platform's log -------------------------------------------

#: The numbers both sides mask, in the shapes calls bring them: with a ``+``
#: (every Twilio call), with spaces, national, with the ``00`` prefix. The
#: phone service's own test holds the same table.
_CALLER_NUMBERS = ("+30 210 123 4567", "+306941234567", "+16083191947", "+3726123456",
                   "6941234567", "00306941234567")


def _phone_services_mask():
    """The phone service's ``loggable_number``, loaded from its file: the two
    services share no code, so this test holds them to one rule."""
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[3] / "phone/telephony/transfer.py"
    if not path.exists():
        pytest.skip("the phone service's tree is not in this checkout")
    import sys
    spec = importlib.util.spec_from_file_location("phone_transfer_mask", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module          # its dataclasses look their module up
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module.loggable_number


@pytest.mark.parametrize("verified", [False, True])
def test_the_platforms_log_masks_a_callers_number_as_the_phone_service_does(verified):
    """The label a call gets from the platform's own resolver names the number
    in a log line exactly as the phone service's log names it: with a ``+``,
    its country and last two digits; with none, the last two digits alone.
    The label the call log stores stays whole."""
    import re
    import uuid

    from core.session import external_identity as ei
    phone_mask = _phone_services_mask()
    kind = "caller-pin" if verified else "caller"
    for raw in _CALLER_NUMBERS:
        label = ei.resolve("phone", raw, session_id=str(uuid.uuid4()), verified=verified).label
        assert label.startswith(f"{kind}:"), label
        logged = pi.loggable_identity(label)
        assert logged == f"{kind}:{phone_mask(raw)}", raw
        assert re.sub(r"\D", "", raw)[3:-2] not in logged, raw
        pi.remember_call_identity("sid-mask", label)
        assert pi.pop_call_identity("sid-mask") == label
    for withheld in ("", "anonymous", "withheld"):
        label = ei.resolve("phone", withheld, session_id=str(uuid.uuid4()), verified=verified).label
        assert pi.loggable_identity(label) == label == "ephemeral"
    for whole in ("agent", "shared", "user:maria", ""):
        assert pi.loggable_identity(whole) == whole


#: What names a caller in the platform's phone code: an identity label holds
#: the caller's number, and the rest are numbers themselves. A log line names
#: one only through the mask.
_CALLER_NAMES = {"label", "caller_phone", "caller_id", "caller_claim", "phone", "did", "number",
                 "phone_number", "to_number", "from_number"}
_LOG_LEVELS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}


def _names_a_caller(expr) -> str | None:
    """The caller's name an expression carries outside the mask, or None."""
    import ast
    if isinstance(expr, ast.Call) and getattr(expr.func, "id", getattr(expr.func, "attr", "")) == "loggable_identity":
        return None
    ident = expr.id if isinstance(expr, ast.Name) else expr.attr if isinstance(expr, ast.Attribute) else None
    if ident in _CALLER_NAMES:
        return ident
    for child in ast.iter_child_nodes(expr):
        hit = _names_a_caller(child)
        if hit:
            return hit
    return None


def _logged(tree):
    """Each log call's written values: its lazy arguments and an f-string's."""
    import ast
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr in _LOG_LEVELS and isinstance(call.func.value, ast.Name)
                and "log" in call.func.value.id.lower()):
            continue
        first = 1 if call.func.attr == "log" else 0
        yield from call.args[first + 1:]
        yield from (k.value for k in call.keywords if k.arg == "extra")
        msg = call.args[first] if len(call.args) > first else None
        if isinstance(msg, ast.JoinedStr):
            yield from (v.value for v in msg.values if isinstance(v, ast.FormattedValue))


def _platforms_phone_modules():
    from pathlib import Path
    proxy = Path(__file__).resolve().parents[2]
    return [proxy / "ws/phone.py", proxy / "ws/phone_attach.py",
            *sorted((proxy / "services/phone").glob("*.py")), *sorted((proxy / "api/phone").glob("*.py"))]


def test_no_log_line_of_the_platforms_phone_code_names_a_caller_whole():
    """Every log call of the platform's phone code, at every level: an
    identity label or a number reaches a line only through
    ``loggable_identity``."""
    import ast
    hits = []
    for path in _platforms_phone_modules():
        for value in _logged(ast.parse(path.read_text())):
            hit = _names_a_caller(value)
            if hit:
                hits.append(f"{path.name}:{value.lineno} logs {ast.unparse(value)!r} ({hit})")
    assert not hits, hits


def test_the_platforms_caller_guard_catches_the_forms_it_names():
    import ast

    def caught(src):
        return [_names_a_caller(v) for v in _logged(ast.parse(src))]
    for src in ('logger.info("x %s", ident.label)', 'logger.debug(f"x {caller_phone}")',
                'logger.warning("x %s", route_identity.caller_claim)', 'logger.info("x", extra={"n": did})'):
        assert any(caught(src)), src
    for src in ('logger.info("x %s", loggable_identity(ident.label))', 'logger.info("x %s", ident.mode)'):
        assert not any(caught(src)), src
