"""A session's start names only folders inside its agent's folder: both
doors, both engines, and every join of a value of the start."""

import ast
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from satellite.config import SatelliteConfig
from satellite.sessions.session_manager import SessionManager


@pytest.fixture
def sat_config(tmp_path):
    return SatelliteConfig(
        machine_id="test-machine",
        machine_secret="test-secret",
        platform_url="ws://localhost:8400/v1/satellite",
        agents_dir=tmp_path / "agents",
        mcps_dir=tmp_path / "mcps",
    )


class _CapturingWS:
    def __init__(self):
        self.sent = []

    async def enqueue_send(self, msg):
        self.sent.append(msg)


_SESSION_CLASSES = {
    ("claude-code-cli", "headless"): "satellite.sessions.cli_session.CLISession",
    ("codex-cli", "headless"): "satellite.sessions.codex_session.CodexSession",
    ("claude-code-cli", "terminal"): "satellite.terminal.pty_session.PtySession",
    ("codex-cli", "terminal"): "satellite.terminal.codex_pty_session.CodexPtySession",
}
_CONFIG_KEY = {"claude-code-cli": "claude_dir_relative", "codex-cli": "codex_dir_relative"}
_CONFIG_DIR = {"claude-code-cli": ".claude", "codex-cli": ".codex"}


async def _start(sm, door, engine, config):
    """One start through the door the platform uses, its ack and whether a
    session was made."""
    ws = _CapturingWS()
    made = AsyncMock()
    made.pid, made.thread_id, made.resume_refused = 7, "", False
    msg = {"session_id": "s-f", "command_id": "c-f", "agent_slug": "test-agent",
           "execution_path": engine, "config": config}
    with patch(_SESSION_CLASSES[(engine, door)], return_value=made) as cls:
        await (sm.start_session(msg, ws) if door == "headless" else sm.pty_open(msg, ws))
    return next(m for m in ws.sent if m["type"] == "ack"), cls.called


class TestStartFolders:
    """Every folder a start names lies inside the agent's folder, on both
    engines and both doors, or the start is refused before anything is made."""

    _OUTSIDE = {
        "an absolute path": "/etc",
        "a name that climbs out": "users/../../x",
        "a drive": "C:/x",
        "a NUL": "users/a\x00b",
        "an empty part": "users//.claude",
        "a value that is not text": ["users", "a"],
    }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("door", ["headless", "terminal"])
    @pytest.mark.parametrize("engine", ["claude-code-cli", "codex-cli"])
    @pytest.mark.parametrize("key", ["cwd_relative", "config dir", "a later engine's key"])
    @pytest.mark.parametrize("kind", sorted(_OUTSIDE))
    async def test_a_start_with_a_folder_outside_the_agent_is_refused(self, sat_config, door, engine, key, kind):
        sm = SessionManager(sat_config)
        name = {"config dir": _CONFIG_KEY[engine], "a later engine's key": "cache_dir_relative"}.get(key, key)
        config = {"cwd_relative": "users/ann", _CONFIG_KEY[engine]: "users/ann/.claude", name: self._OUTSIDE[kind]}
        ack, made = await _start(sm, door, engine, config)
        assert ack["status"] == "error" and name in ack["error"]
        assert not made
        assert not sat_config.agents_dir.exists() or not any(sat_config.agents_dir.rglob("*"))
        assert "s-f" not in sm.sessions and "s-f" not in sm.pty_sessions

    @pytest.mark.asyncio
    @pytest.mark.parametrize("door", ["headless", "terminal"])
    @pytest.mark.parametrize("engine", ["claude-code-cli", "codex-cli"])
    async def test_the_platforms_folders_pass(self, sat_config, door, engine):
        """A person's folder, the shared workspace, their engine folders, and
        an empty config folder (the platform keeps that engine home outside
        the agent's folder) all start."""
        for config in ({"cwd_relative": "users/ann", _CONFIG_KEY[engine]: f"users/ann/{_CONFIG_DIR[engine]}"},
                       {"cwd_relative": "workspace", _CONFIG_KEY[engine]: f"workspace/{_CONFIG_DIR[engine]}"},
                       {"cwd_relative": "users/ann", _CONFIG_KEY[engine]: ""}):
            sm = SessionManager(sat_config)
            ack, made = await _start(sm, door, engine, config)
            assert ack["status"] == "ok", (config, ack)
            assert made



def _start_value_key(node):
    """The key a read of the start's config names (``config[k]``,
    ``config.get(k)``, ``self.config`` and ``payload`` alike), or None."""
    if isinstance(node, ast.Subscript):
        base, key = node.value, node.slice
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        base, key = node.func.value, node.args[0]
    else:
        return None
    named = (isinstance(base, ast.Name) and base.id in ("config", "payload")) or (
        isinstance(base, ast.Attribute) and base.attr == "config"
        and isinstance(base.value, ast.Name) and base.value.id == "self")
    if not named:
        return None
    return key.value if isinstance(key, ast.Constant) else "<not a constant>"


def _start_joins(root):
    """Every key of the start's config whose value is joined to a folder with
    ``/`` under ``root``'s sessions and terminal code: as the join's operand,
    through a local name, or through a function that joins its parameter."""
    trees = {f: ast.parse(f.read_text()) for d in ("sessions", "terminal") for f in sorted((root / d).rglob("*.py"))}

    def keys_in(node, names):
        found = [k for n in ast.walk(node) if (k := _start_value_key(n)) is not None]
        return found + [k for n in ast.walk(node) if isinstance(n, ast.Name) for k in names.get(n.id, ())]

    functions = [fn for tree in trees.values() for fn in ast.walk(tree)
                 if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))]
    joined_params = {}
    for fn in functions:
        params = [a.arg for a in fn.args.args]
        divs = [n.right for n in ast.walk(fn) if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)]
        joined = {i for i, a in enumerate(params) if any(
            isinstance(x, ast.Name) and x.id == a for d in divs for x in ast.walk(d))}
        if joined:
            joined_params[fn.name] = (params, joined)
    joins = set()
    for f, tree in trees.items():
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            names = {}
            for n in ast.walk(fn):
                if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                    names.setdefault(n.targets[0].id, []).extend(keys_in(n.value, {}))
            for n in ast.walk(fn):
                if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div):
                    joins |= {(f.name, k) for k in keys_in(n.right, names)}
                elif isinstance(n, ast.Call):
                    callee = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                    if callee in joined_params:
                        params, joined = joined_params[callee]
                        args = {i: a for i, a in enumerate(n.args)} | {
                            params.index(k.arg): k.value for k in n.keywords if k.arg in params}
                        joins |= {(f.name, k) for i in joined if i in args for k in keys_in(args[i], names)}
    return joins


class TestStartFolderGuard:
    def test_every_folder_a_start_joins_is_checked_at_its_door(self):
        """The door checks every key that ends in ``_relative``, so a value of
        the start's config joined to a folder comes from such a key."""
        joins = _start_joins(Path(__file__).resolve().parents[1])
        assert {k for _f, k in joins if not k.endswith("_relative")} == set(), sorted(joins)
        # The joins the guard must see, or it proves nothing.
        assert {("cli_session.py", "cwd_relative"), ("cli_session.py", "claude_dir_relative"),
                ("codex_session.py", "codex_dir_relative"), ("pty_session.py", "claude_dir_relative"),
                ("codex_pty_session.py", "codex_dir_relative"), ("pty_session_base.py", "cwd_relative"),
                ("sandbox_host.py", "claude_dir_relative")} <= joins
