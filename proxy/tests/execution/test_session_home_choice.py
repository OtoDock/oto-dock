"""Which sessions run from a home of their own
(``session_config_dir.session_home_for``) and the key the pool reads them by
(``pool_bindings.scope_key_for``)."""

from types import SimpleNamespace

import pytest

from core import placement
from core.sandbox.session_config_dir import session_home_for
from services.engines import pool_bindings

SID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
STORE = "/agents/a/workspace/.claude"


BOTH = frozenset({".claude", ".codex"})


def _ctx(kind=placement.KIND_USER_REMOTE, homes=BOTH, **extra):
    pl = placement.PlacementCapabilities(kind=kind, machine_id="m-1", session_homes=frozenset(homes or ()))
    return SimpleNamespace(placement=pl, external_home="", wrapup="", open_line=False,
                           read_only=False, **extra)


def test_a_machine_that_makes_homes_gives_one():
    for kind in (placement.KIND_USER_REMOTE, placement.KIND_ADMIN_REMOTE, placement.KIND_COMPUTE):
        assert session_home_for(STORE, SID, execution_path="claude-code-cli",
                                ctx=_ctx(kind)) == f"{STORE}/own/{SID}"


@pytest.mark.parametrize("why, ctx, path, sid", [
    ("a satellite that makes no home", _ctx(homes=()), "claude-code-cli", SID),
    ("the platform's own sandbox", _ctx(placement.KIND_LOCAL), "claude-code-cli", SID),
    ("a Codex session on a machine that makes Claude Code's homes alone", _ctx(homes={".claude"}), "codex-cli", SID),
    ("no engine folder at all", _ctx(), "direct-llm", SID),
    ("a session id a home cannot carry", _ctx(), "claude-code-cli", "sess-1"),
])
def test_no_home(why, ctx, path, sid):
    assert session_home_for(STORE, sid, execution_path=path, ctx=ctx) == "", why


@pytest.mark.parametrize("field, value", [
    ("external_home", "/agents/a/externals/phone/x"), ("wrapup", "after"), ("open_line", True)])
def test_a_scratch_home_gets_none(field, value):
    ctx = _ctx()
    setattr(ctx, field, value)
    assert session_home_for(STORE, SID, execution_path="claude-code-cli", ctx=ctx) == ""


def test_the_key_is_the_homes_when_there_is_one():
    assert pool_bindings.scope_key_for("m-1", STORE) == f"m-1:{STORE}"
    assert pool_bindings.scope_key_for("m-1", STORE, f"{STORE}/own/{SID}") == f"m-1:{STORE}/own/{SID}"
    assert pool_bindings.scope_key_for("", STORE) == f"local:{STORE}"
    # Two sessions of one scope with homes never share a key: no pin, no group.
    other = "11111111-2222-3333-4444-555555555555"
    assert (pool_bindings.scope_key_for("m-1", STORE, f"{STORE}/own/{SID}")
            != pool_bindings.scope_key_for("m-1", STORE, f"{STORE}/own/{other}"))


def test_the_machines_report_reaches_its_placement():
    """The engine folders a satellite makes homes in: its ``session_home_dirs``,
    else none (every program at the floor reports the list)."""
    def homes(kind, caps):
        return placement.from_machine(kind, {"id": "m-1", "name": "laptop", "capabilities": caps}).session_homes
    assert homes(placement.KIND_USER_REMOTE, '{"os": "linux", "session_homes": true}') == frozenset()
    assert homes(placement.KIND_USER_REMOTE,
                 '{"session_homes": true, "session_home_dirs": [".claude", ".codex"]}') == BOTH
    assert homes(placement.KIND_USER_REMOTE, '{"os": "linux"}') == frozenset()
    assert homes(placement.KIND_USER_REMOTE, '{"session_homes": "yes"}') == frozenset()
    assert homes(placement.KIND_USER_REMOTE, '{"session_home_dirs": ".codex"}') == frozenset()
    assert homes(placement.KIND_COMPUTE, '{"compute": true, "session_homes": true}') == frozenset()
    assert homes(placement.KIND_COMPUTE, '{"session_home_dirs": [".claude", ".codex"]}') == BOTH
    assert homes(placement.KIND_COMPUTE, "{") == frozenset()


def test_a_machine_makes_homes_only_in_the_engine_folders_it_reports():
    """A satellite that makes Claude Code's homes alone (0.5.191 and older) runs
    every other engine from the scope's folder: the start asks no home of it."""
    claude_only, codex_only = _ctx(homes={".claude"}), _ctx(homes={".codex"})
    assert session_home_for(STORE, SID, execution_path="claude-code-cli", ctx=claude_only) == f"{STORE}/own/{SID}"
    assert session_home_for(STORE, SID, execution_path="claude-code-cli", ctx=codex_only) == ""


def test_every_program_the_platform_admits_makes_both_homes():
    """The platform asks a home of a machine by its report, never by its
    version: the lowest program it admits is past 0.5.191, the last that
    reported Claude Code's homes alone, and the program reports both engine
    folders. So no admitted computer runs a Codex session from its store."""
    from satellite.sessions import session_homes
    from ws import satellite as ws_satellite

    def version(text):
        return tuple(int(part) for part in text.split("."))
    assert version(ws_satellite.MIN_SATELLITE_VERSION) > (0, 5, 191)
    assert set(session_homes.ENGINE_DIRS) == BOTH


# Every builder that starts a Claude Code or Codex session, by its module.
_BUILDERS = ("core/config/config_builder.py", "core/config/task_config_builder.py",
             "services/meetings/meeting_context.py", "services/scheduler/wake_session.py")


def test_every_builder_hands_its_session_the_home_the_choice_made():
    """The chat, a task, a meeting participant and the one-shot wake each ask
    the choice for their session's home, and the config each returns carries
    that home: on a machine that makes homes no Claude Code or Codex session
    runs from its scope's folder beside sessions in homes. The store's masks
    rest on it, and so does the folder a session with no home keeps
    (``SandboxConfig.runs_from_store``). A new builder joins the list."""
    import ast
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    callers = subprocess.run(["git", "grep", "-l", "session_home_for(", "--", "core", "services", "api", "ws"],
                             cwd=root, capture_output=True, text=True, check=True).stdout.split()
    assert sorted(c for c in callers if not c.endswith("session_config_dir.py")) == sorted(_BUILDERS)
    for rel in _BUILDERS:
        tree = ast.parse((root / rel).read_text())
        asks = [(f, n) for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                for n in f.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
                and getattr(n.value.func, "id", "") == "session_home_for"]
        assert len(asks) == 1, rel
        func, ask = asks[0]
        name = ask.targets[0].id
        built = [c for c in ast.walk(func) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "AgentConfig"]
        assert built, rel
        for call in built:
            home = [k.value for k in call.keywords if k.arg == "session_home"]
            assert home and isinstance(home[0], ast.Name) and home[0].id == name, rel
