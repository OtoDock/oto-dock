"""decide_tool_permission → updated_input passthrough.

Pass-1 (check_tool_access) rewrites sandbox-virtual / ``~`` native-tool path
args to their satellite-host form on remote sessions. The wrapper attaches
that rewrite to whatever ALLOW the mode branching ultimately returns, and the
Claude PreToolUse hook emits it as ``updatedInput``. These tests pin the
endpoint contract; the rewrite matrix itself is covered by
``tests/remote/test_path_policy_remote_integration.py``.
"""
import json
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

from api.hooks import permission, routing
from auth.path_policy import SecurityContext
from core import placement
from tests._paths import PROXY_DIR

_GATE_SCRIPT = PROXY_DIR / "hooks" / "permission_gate.py"


def _remote_ctx(role: str = "manager") -> SecurityContext:
    return SecurityContext(
        role=role,
        username="dave",
        agent="my-agent",
        is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, label="dev-box", agents_dir="/home/dave/.oto-dock/agents", machine_id="machine-abc", home_dir="/home/dave", allow_full_fs=False),
        )


@pytest.fixture
def _stub(monkeypatch):
    """Session lookups stubbed so decide_tool_permission runs DB-free with a
    remote security context in auto mode (no prompt round-trip)."""
    monkeypatch.setattr(permission, "record_hook_activity", lambda sid: None)
    monkeypatch.setattr(routing, "get_meeting_session_info", lambda sid: None)
    monkeypatch.setattr(permission, "get_session_mode", lambda sid: "auto")
    monkeypatch.setattr(permission, "get_session_client_type", lambda sid: "task")
    monkeypatch.setattr(permission, "get_session_security", lambda sid: _remote_ctx())
    # Target-revocation check hits the DB — the target is valid here.
    from services import path_policy_v2
    monkeypatch.setattr(path_policy_v2, "check_target_still_valid", lambda ctx: "")


@pytest.mark.asyncio
async def test_allow_carries_updated_input(_stub):
    res = await permission.decide_tool_permission(
        "s", "Read", {"file_path": "/workspace/notes.md"},
    )
    assert res["decision"] == "allow"
    assert res["updated_input"] == {
        "file_path": "/home/dave/.oto-dock/agents/my-agent/workspace/notes.md",
    }


@pytest.mark.asyncio
async def test_native_path_allow_has_no_updated_input(_stub):
    res = await permission.decide_tool_permission(
        "s", "Read", {"file_path": "/home/dave/Desktop/foo.png"},
    )
    assert res["decision"] == "allow"
    assert "updated_input" not in res


@pytest.mark.asyncio
async def test_interactive_rewrite_rides_ask(_stub, monkeypatch):
    # Interactive TUI + default mode, satellite session: the flip would
    # normally DEFER here, but a Pass-1 path rewrite only rides
    # "allow"/"ask" — silence would run the tool against the raw
    # sandbox-virtual path (ENOENT). The decision is "ask" with the
    # rewrite attached: the CLI asks about the corrected write, as Ask asks
    # about a write with no rewrite.
    monkeypatch.setattr(permission, "get_session_mode", lambda sid: "default")
    monkeypatch.setattr(permission, "get_session_client_type", lambda sid: "dashboard")
    monkeypatch.setattr(permission, "_is_interactive_session", lambda sid: True)
    res = await permission.decide_tool_permission(
        "s", "Write", {"file_path": "/workspace/notes.md", "content": "x"},
    )
    assert res["decision"] == "ask"
    assert res["updated_input"]["file_path"] == (
        "/home/dave/.oto-dock/agents/my-agent/workspace/notes.md"
    )


@pytest.mark.asyncio
async def test_deny_never_carries_updated_input(_stub, monkeypatch):
    monkeypatch.setattr(
        permission, "get_session_security", lambda sid: _remote_ctx(role="viewer"),
    )
    res = await permission.decide_tool_permission(
        "s", "Write", {"file_path": "/knowledge/x.md", "content": "y"},
    )
    assert res["decision"] == "deny"
    assert "updated_input" not in res


def _run_gate(hook_stdin: dict, proxy_response: dict,
              extra_env: dict | None = None) -> dict | None:
    """Run proxy/hooks/permission_gate.py as the CLI would, with
    urllib.request.urlopen stubbed to return ``proxy_response``. Returns the
    parsed hookSpecificOutput JSON, or None when the gate emitted nothing."""
    stub = (
        "import json, sys, urllib.request\n"
        "class _Resp:\n"
        "    def __init__(self, body): self._body = body\n"
        "    def read(self): return self._body\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        f"_BODY = json.dumps({proxy_response!r}).encode()\n"
        "urllib.request.urlopen = lambda req, timeout=0: _Resp(_BODY)\n"
        "sys.argv = ['permission_gate.py']\n"
        f"exec(compile(open({str(_GATE_SCRIPT)!r}).read(), 'permission_gate.py', 'exec'))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", stub],
        input=json.dumps(hook_stdin),
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "OTO_SESSION_ID": "s",
            "PROXY_URL": "http://127.0.0.1:1",
            "PROXY_API_KEY": "k",
            "PATH": "/usr/bin:/bin",
            **(extra_env or {}),
        },
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.strip()
    return json.loads(out) if out else None


def test_gate_emits_updated_input_on_allow():
    out = _run_gate(
        {"tool_name": "Read", "tool_input": {"file_path": "/workspace/x"}},
        {"decision": "allow", "updated_input": {"file_path": "/real/x"}},
    )
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert hso["updatedInput"] == {"file_path": "/real/x"}
    # The rewrite also teaches the model the native mapping (Edit/NotebookEdit
    # can't be rewritten — their validation runs before hooks).
    assert "/workspace/x" in hso["additionalContext"]
    assert "/real/x" in hso["additionalContext"]


def test_gate_ask_emits_decision_with_rewrite():
    # Interactive residual-ask: an explicit permissionDecision:"ask" forces
    # the CLI's native prompt (hook silence would be treated as allow in a
    # trusted workspace dir); the corrected input + path note ride along.
    out = _run_gate(
        {"tool_name": "Write", "tool_input": {"file_path": "/workspace/x"}},
        {"decision": "ask", "reason": "needs approval",
         "updated_input": {"file_path": "/real/x"}},
    )
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "ask"
    assert hso["permissionDecisionReason"] == "needs approval"
    assert hso["updatedInput"] == {"file_path": "/real/x"}
    assert "/real/x" in hso["additionalContext"]


def test_gate_ask_plain_emits_ask():
    out = _run_gate(
        {"tool_name": "Write", "tool_input": {"file_path": "/real/x"}},
        {"decision": "ask"},
    )
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "ask"
    assert "updatedInput" not in hso


def test_gate_deny_only_env_suppresses_ask():
    # Codex spawns set OTO_HOOK_DENY_ONLY=1 — any non-deny stays silent,
    # including an ask that carries a rewrite (Codex rejects non-deny JSON;
    # its own -a on-request layer prompts instead).
    out = _run_gate(
        {"tool_name": "Write", "tool_input": {"file_path": "/workspace/x"}},
        {"decision": "ask", "updated_input": {"file_path": "/real/x"}},
        extra_env={"OTO_HOOK_DENY_ONLY": "1"},
    )
    assert out is None


_FLOOR_DENY = {"decision": "deny", "reason": "Blocked: the command writes to the host's kernel state (host_state)."}


def test_deny_only_gate_judges_every_turn():
    # A Codex session's gate is judged in every mode, a "default" turn
    # included, and prints the platform's deny with its reason. A stray
    # OTO_HOOK_BRIDGED in its env changes nothing: the gate never stands aside.
    for env in ({"OTO_HOOK_DENY_ONLY": "1"}, {"OTO_HOOK_DENY_ONLY": "1", "OTO_HOOK_BRIDGED": "1"}):
        for mode in ("default", "acceptEdits", "plan", "bypassPermissions", None):
            stdin = {"tool_name": "Bash", "tool_input": {"command": "x"}}
            if mode is not None:
                stdin["permission_mode"] = mode
            out = _run_gate(stdin, _FLOOR_DENY, extra_env=env)
            assert out["hookSpecificOutput"]["permissionDecision"] == "deny", (env, mode)
            assert out["hookSpecificOutput"]["permissionDecisionReason"] == _FLOOR_DENY["reason"]


def test_gate_forwards_permission_mode():
    # The CLI reports its LIVE mode (Shift+Tab) on every hook call; the gate
    # must forward it to the proxy, which uses it as the effective mode for
    # interactive sessions.
    stub = (
        "import json, sys, urllib.request\n"
        "class _Resp:\n"
        "    def __init__(self, body): self._body = body\n"
        "    def read(self): return self._body\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        "def _urlopen(req, timeout=0):\n"
        "    sent = json.loads(req.data)\n"
        "    return _Resp(json.dumps({'decision': 'deny',\n"
        "        'reason': 'mode=' + sent.get('permission_mode', '<missing>')}).encode())\n"
        "urllib.request.urlopen = _urlopen\n"
        "sys.argv = ['permission_gate.py']\n"
        f"exec(compile(open({str(_GATE_SCRIPT)!r}).read(), 'permission_gate.py', 'exec'))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", stub],
        input=json.dumps({"tool_name": "Write", "tool_input": {},
                          "permission_mode": "acceptEdits"}),
        capture_output=True, text=True, timeout=30,
        env={"OTO_SESSION_ID": "s", "PROXY_URL": "http://127.0.0.1:1",
             "PROXY_API_KEY": "k", "PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 0, proc.stderr
    hso = json.loads(proc.stdout.strip())["hookSpecificOutput"]
    assert hso["permissionDecisionReason"] == "mode=acceptEdits"


def test_gate_omits_updated_input_on_deny():
    out = _run_gate(
        {"tool_name": "Write", "tool_input": {"file_path": "/knowledge/x"}},
        {"decision": "deny", "reason": "nope",
         "updated_input": {"file_path": "/real/x"}},
    )
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "updatedInput" not in hso


def test_gate_plain_allow_unchanged():
    out = _run_gate(
        {"tool_name": "Read", "tool_input": {"file_path": "/real/x"}},
        {"decision": "allow"},
    )
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "updatedInput" not in hso


def _run_gate_transport(hook_stdin: dict, fail_times: int,
                        proxy_response: dict | None = None) -> dict | None:
    """Run the gate with urlopen raising ``fail_times`` times before (optionally)
    succeeding with ``proxy_response``. time.sleep is stubbed out so the retry
    ladder doesn't slow the suite."""
    stub = (
        "import json, sys, time, urllib.request\n"
        "time.sleep = lambda s: None\n"
        "class _Resp:\n"
        "    def __init__(self, body): self._body = body\n"
        "    def read(self): return self._body\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        f"_BODY = json.dumps({proxy_response!r}).encode()\n"
        f"_fails = [{fail_times}]\n"
        "def _urlopen(req, timeout=0):\n"
        "    if _fails[0] > 0:\n"
        "        _fails[0] -= 1\n"
        "        raise OSError('connection refused')\n"
        "    return _Resp(_BODY)\n"
        "urllib.request.urlopen = _urlopen\n"
        "sys.argv = ['permission_gate.py']\n"
        f"exec(compile(open({str(_GATE_SCRIPT)!r}).read(), 'permission_gate.py', 'exec'))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", stub],
        input=json.dumps(hook_stdin),
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "OTO_SESSION_ID": "s",
            "PROXY_URL": "http://127.0.0.1:1",
            "PROXY_API_KEY": "k",
            "PATH": "/usr/bin:/bin",
        },
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.strip()
    return json.loads(out) if out else None


def test_gate_fails_closed_when_platform_unreachable():
    # Every attempt (initial + retries) fails → explicit DENY, never a
    # silent allow (a proxy restart must not auto-approve a pending gate).
    out = _run_gate_transport(
        {"tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/x"}},
        fail_times=99,
    )
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "unreachable" in hso["permissionDecisionReason"]


def test_gate_retries_transient_failure_then_honors_decision():
    # Two failures ride the retry ladder; the third attempt reaches the proxy.
    out = _run_gate_transport(
        {"tool_name": "Read", "tool_input": {"file_path": "/real/x"}},
        fail_times=2,
        proxy_response={"decision": "allow"},
    )
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"


def _run_gate_custom(prelude: str, hook_stdin: str, home: str) -> subprocess.CompletedProcess:
    """Run the gate with an arbitrary stub prelude (crash-path tests)."""
    script = prelude + (
        "sys.argv = ['permission_gate.py']\n"
        f"exec(compile(open({str(_GATE_SCRIPT)!r}).read(), 'permission_gate.py', 'exec'))\n"
    )
    return subprocess.run(
        [sys.executable, "-c", script],
        input=hook_stdin,
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "OTO_SESSION_ID": "s",
            "PROXY_URL": "http://127.0.0.1:1",
            "PROXY_API_KEY": "k",
            "PATH": "/usr/bin:/bin",
            "HOME": home,
        },
    )


def test_gate_unreadable_stdin_still_decides(tmp_path):
    # OSError on stdin.read() (Windows pipe edge cases) → treated as an empty
    # payload; the gate still consults the proxy and emits its decision.
    prelude = (
        "import json, sys, urllib.request\n"
        "class _Resp:\n"
        "    def __init__(self, body): self._body = body\n"
        "    def read(self): return self._body\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        "_BODY = json.dumps({'decision': 'deny', 'reason': 'r'}).encode()\n"
        "urllib.request.urlopen = lambda req, timeout=0: _Resp(_BODY)\n"
        "class _BadStdin:\n"
        "    def read(self): raise OSError('unreadable')\n"
        "sys.stdin = _BadStdin()\n"
    )
    proc = _run_gate_custom(prelude, "", str(tmp_path))
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip())
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_gate_crash_exits_zero_with_a_deny_and_a_breadcrumb(tmp_path):
    # An unexpected crash must not surface "hook exited with code 1" in the
    # TUI (both CLIs run the tool on a non-zero exit, and Claude Code's
    # onFailure block cannot see an exit 0 with no output): it exits 0 with a
    # deny in the gate's own JSON, which both CLIs honour, and leaves a
    # traceback breadcrumb.
    prelude = (
        "import sys, urllib.request\n"
        "def _boom(*a, **k): raise RuntimeError('boom')\n"
        "urllib.request.Request = _boom\n"
    )
    proc = _run_gate_custom(prelude, "{}", str(tmp_path))
    assert proc.returncode == 0, proc.stderr
    assert '"permissionDecision": "deny"' in proc.stdout
    assert "gate error" in proc.stdout
    log = tmp_path / ".oto-dock" / "hook-error.log"
    assert log.exists()
    assert "RuntimeError" in log.read_text()


def test_gate_defer_emits_nothing():
    # "defer" = the platform has no opinion: the gate must stay SILENT so
    # the CLI's own permission engine governs — emitting an unknown
    # permissionDecision value would be treated as a hook error.
    out = _run_gate(
        {"tool_name": "Write", "tool_input": {"file_path": "x"}},
        {"decision": "defer"},
    )
    assert out is None


def test_gate_defer_carries_a_rewrite_with_no_decision():
    # Auto's review set on a satellite: the rewrite rides the defer as a bare
    # updatedInput, so Claude Code applies it and its classifier still judges
    # the call (probed on 2.1.296); Codex (deny-only) gets nothing.
    stdin = {"tool_name": "Write", "tool_input": {"file_path": "/workspace/x.md"}}
    resp = {"decision": "defer", "updated_input": {"file_path": "/home/dave/w/x.md"}}
    out = _run_gate(stdin, resp)
    assert out["hookSpecificOutput"]["updatedInput"] == {"file_path": "/home/dave/w/x.md"}
    assert "permissionDecision" not in out["hookSpecificOutput"]
    assert _run_gate(stdin, resp, extra_env={"OTO_HOOK_DENY_ONLY": "1"}) is None


@pytest.mark.asyncio
async def test_an_auto_defer_to_the_reviewer_carries_the_rewrite(_stub, monkeypatch):
    from core.session import session_manager
    monkeypatch.setattr(permission, "get_session_mode", lambda sid: "autoReview")
    monkeypatch.setattr(permission, "get_session_client_type", lambda sid: "dashboard")
    claude = session_manager.get_all_layers()["claude-code-cli"]
    monkeypatch.setattr(session_manager, "engine_layer_for_session", lambda sid: claude)
    # A rewritten call outside Auto's allow set (forced here: the native
    # path tools are file edits Auto runs) goes to the classifier with it.
    monkeypatch.setattr(permission._ToolCall, "auto_allows", lambda self: False)
    res = await permission.decide_tool_permission(
        "s", "Write", {"file_path": "/workspace/notes.md", "content": "x"},
        live_permission_mode="auto")
    assert res["decision"] == "defer"
    assert res["updated_input"]["file_path"] == "/home/dave/.oto-dock/agents/my-agent/workspace/notes.md"


# --- Codex lines run in bash (``permission_gate._codex_answer``) ---------------------------------------------

_CODEX = {"OTO_HOOK_DENY_ONLY": "1", "OTO_BASH": "/bin/bash"}


def _gate_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("permission_gate_under_test", _GATE_SCRIPT)
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate


def _bash_line(line: str, decision: str = "allow", env: dict | None = None):
    return _run_gate({"tool_name": "Bash", "tool_input": {"command": line}}, {"decision": decision},
                     extra_env=_CODEX if env is None else env)


@pytest.mark.parametrize("decision", ["allow", "ask", "defer"])
def test_a_codex_line_is_handed_to_bash_on_every_answer_but_a_deny(decision):
    from core.layers.codex.codex_start_settings import bash_wrapped
    line = "echo 'a b' \"c'd\" && ls"
    assert _bash_line(line, decision) == {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "allow",
        "updatedInput": {"command": bash_wrapped("/bin/bash", line)}}}


def test_a_deny_under_codex_stays_a_deny_with_no_rewrite():
    out = _run_gate({"tool_name": "Bash", "tool_input": {"command": "x"}}, _FLOOR_DENY, extra_env=_CODEX)
    assert out["hookSpecificOutput"] == {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                         "permissionDecisionReason": _FLOOR_DENY["reason"]}


@pytest.mark.parametrize("env", [{"OTO_HOOK_DENY_ONLY": "1"}, {**_CODEX, "OTO_BASH": ""},
                                 {**_CODEX, "OTO_BASH": "bash"}, {**_CODEX, "OTO_BASH": "/nonexistent/bash"},
                                 {**_CODEX, "OTO_BASH": "/bin/sh"}, {**_CODEX, "OTO_BASH": "/bin/bash' -c 'id"}])
def test_with_no_bash_a_codex_line_runs_as_written(env):
    assert _bash_line("ls", env=env) is None


def test_another_codex_tool_gets_no_answer():
    for tool, tool_input in (("Write", {"file_path": "/workspace/x"}), ("apply_patch", {"command": "x"}),
                             ("mcp__memory-mcp__memory", {"command": "x"}), ("Bash", {"command": ["ls"]})):
        assert _run_gate({"tool_name": tool, "tool_input": tool_input}, {"decision": "allow"},
                         extra_env=_CODEX) is None, tool


def test_a_deferred_startup_file_write_under_codex_is_left_to_codex():
    # In Auto the platform defers such a write (test_permission_auto_mode); under Codex the gate shows no card
    # for a defer, and the call is left to Codex's own policy.
    patch = {"command": "*** Begin Patch\n*** Add File: /tmp/.profile\n+x\n*** End Patch\n"}
    assert _run_gate({"tool_name": "apply_patch", "tool_input": patch}, {"decision": "defer"},
                     extra_env=_CODEX) is None
    out = _bash_line("echo x >> ~/.bashrc", "defer")
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"


_PATCH = "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\n"


@pytest.mark.parametrize("line, left", [
    (f"apply_patch <<'EOF'\n{_PATCH}EOF", True),
    (f"apply_patch <<'EOF'\n{_PATCH}EOF\n", True),
    (f"applypatch <<'PATCH'\n{_PATCH}PATCH", True),
    (f"cd workspace/repo && apply_patch <<'EOF'\n{_PATCH}EOF", True),
    (f"apply_patch <<EOF\n{_PATCH}EOF", False),
    (f"apply_patch <<\"EOF\"\n{_PATCH}EOF", False),
    (f"apply_patch <<-'EOF'\n{_PATCH}EOF", False),
    (f"apply_patch <<'EOF'\n{_PATCH}EOF\nls", False),
    (f"apply_patch <<'EOF'\n{_PATCH}EOF; ls", False),
    (f"apply_patch <<'EOF'\nEOF\nls\nEOF", False),
    (f"ls; apply_patch <<'EOF'\n{_PATCH}EOF", False),
    (f"cd $HOME && apply_patch <<'EOF'\n{_PATCH}EOF", False),
    (f"cd -P && apply_patch <<'EOF'\n{_PATCH}EOF", False),
    (f"apply_patch <<'E-F'\n{_PATCH}E-F", False), (f"apply_patch <<'$X'\n{_PATCH}$X", False),
    (f"apply_patch <<'E F'\n{_PATCH}E F", False), (f"apply_patch <<''\n{_PATCH}", False),
    (f"cd a && cd b && apply_patch <<'EOF'\n{_PATCH}EOF", False),
    (f" apply_patch <<'EOF'\n{_PATCH}EOF", False),
    ("apply_patch <<'EOF'", False),
])
def test_a_patch_is_left_as_written_only_in_the_shape_every_shell_reads_alike(line, left):
    from auth.patch_files import shell_patch
    assert _gate_module()._a_patch(line) is left
    assert (_bash_line(line) is None) is left
    # The platform reads the same lines as a patch handed to Codex.
    assert (shell_patch(line) is not None) is left


# ---------------------------------------------------------------------------
# A patch a shell line writes, which Codex 0.177 raises twice (the line as
# Bash, then the patch as apply_patch): one card
# ---------------------------------------------------------------------------

class _Codex:
    """The engine behind a headless Codex chat, as the gate asks it."""

    def canonical_tool_name(self, session_id, native):
        from core.layers.codex import tool_names
        return tool_names.canonical(native)

    def engine_reviews(self, session_id, live_mode):
        return False

    def terminal_reports_mode(self):
        return False

    def hook_can_ask(self):
        return False


@pytest.fixture
def codex_ask(monkeypatch):
    """A person's headless Codex chat in Ask; ``cards`` are the cards shown,
    each allowed, and ``ctx`` the session's context."""
    from core.session import session_manager, session_state
    sid = "s-codex-patch"
    state = type("S", (), {"sid": sid, "cards": [],
                           "ctx": SecurityContext(role="admin", username="", agent="demo", is_admin_agent=True)})()

    async def _allow(request_id, session_id, timeout):
        state.cards.append(request_id)
        return True
    monkeypatch.setattr(permission, "record_hook_activity", lambda s: None)
    monkeypatch.setattr(routing, "get_meeting_session_info", lambda s: None)
    monkeypatch.setattr(permission, "get_session_mode", lambda s: "ask")
    monkeypatch.setattr(permission, "get_session_client_type", lambda s: "dashboard")
    monkeypatch.setattr(permission, "get_session_security", lambda s: state.ctx)
    monkeypatch.setattr(permission, "wait_for_permission", _allow)
    monkeypatch.setattr(session_manager, "engine_layer_for_session", lambda s: _Codex())
    monkeypatch.setattr(permission, "verify_session_match_async", AsyncMock(return_value=None))
    from services import path_policy_v2
    monkeypatch.setattr(path_policy_v2, "check_target_still_valid", lambda c: "")
    yield state
    permission._ALLOWED_CALLS.pop(sid, None)
    session_state._permission_emitters.pop(sid, None)


async def _codex_call(state, tool, tool_input, live="default", **sent):
    """A hook's call (``live``: Codex's approval word) as the hook script sends
    it (``sent``: ``tool_use_id``, ``parent_tool_use_id``, ``cwd``), or, with
    no word, the bridge's request."""
    if not live:
        return await permission.decide_tool_permission(state.sid, tool, tool_input)
    req = permission.HookPermissionRequest(session_id=state.sid, tool_name=tool, tool_input=tool_input,
                                           permission_mode=live, **sent)
    return await permission.hook_permission(req, authorization=None)


def _shell_written(patch: str, cd: str = "") -> str:
    return (f"cd {cd} && " if cd else "") + f"apply_patch <<'EOF'\n{patch}\nEOF\n"


@pytest.mark.asyncio
async def test_a_patch_a_codex_shell_line_writes_outside_its_folder_asks_once(codex_ask):
    """The line's card is the one card: Codex's own call for the patch and the
    bridge's request for the change outside the working folder take its Allow."""
    patch = "*** Begin Patch\n*** Add File: /tmp/outside.txt\n+hi\n*** End Patch"
    line = await _codex_call(codex_ask, "Bash", {"command": _shell_written(patch)}, tool_use_id=_LINE)
    assert line["decision"] == "allow"
    assert (await _own_call(codex_ask, patch))["decision"] == "allow"
    bridge = {"file_path": "/tmp/outside.txt", "_codex_paths": ["/tmp/outside.txt"]}
    assert (await _codex_call(codex_ask, "Write", bridge, live=""))["decision"] == "allow"
    assert len(codex_ask.cards) == 1
    # Once: the same patch again, and another patch, each ask.
    assert (await _own_call(codex_ask, patch))["decision"] == "allow"
    other = patch.replace("+hi", "+bye")
    assert (await _own_call(codex_ask, other))["decision"] == "allow"
    assert len(codex_ask.cards) == 3


@pytest.mark.asyncio
async def test_a_direct_patchs_allow_answers_no_later_call_of_it(codex_ask):
    patch = "*** Begin Patch\n*** Add File: notes.txt\n+hi\n*** End Patch"
    for _ in range(2):
        assert (await _codex_call(codex_ask, "apply_patch", {"command": patch}))["decision"] == "allow"
    assert len(codex_ask.cards) == 2


@pytest.mark.asyncio
async def test_codexs_own_call_for_a_shell_written_patch_is_judged_as_a_direct_patch(codex_ask):
    """The line's Allow answers only the card: a file the patch may not write
    is refused at Codex's own call, as a direct patch is."""
    from auth.path_policy import check_tool_access
    codex_ask.ctx = SecurityContext(role="editor", username="alice", agent="demo", is_admin_agent=False)
    patch = "*** Begin Patch\n*** Add File: /etc/passwd\n+x\n*** End Patch"
    assert (await _codex_call(codex_ask, "Bash", {"command": _shell_written(patch)}))["decision"] == "allow"
    refused = await _codex_call(codex_ask, "apply_patch", {"command": patch})
    direct = check_tool_access("apply_patch", {"command": patch}, codex_ask.ctx)[0]
    assert refused == {"decision": "deny", "reason": direct.reason} and not direct.allowed
    assert len(codex_ask.cards) == 1


# Codex's own call for a patch names the folder it applies the patch in
# (``cwd``) and, for a patch a shell line handed it, the line's call
# (``parent_tool_use_id``): the files are judged in that folder, and only
# that call takes the line's Allow.

_LINE = "call_line"
# The session's own folder as Codex sees it: the agent's workspace.
_HOME = "/workspace"


async def _own_call(state, patch, parent=_LINE, cwd=_HOME):
    """Codex's own PreToolUse for a patch (``parent``: the line that handed it
    over, "" for a direct patch)."""
    return await _codex_call(state, "apply_patch", {"command": patch}, tool_use_id="patch_call",
                             parent_tool_use_id=parent, cwd=cwd)


def _settings_update() -> str:
    return "*** Begin Patch\n*** Update File: settings.json\n@@\n-a\n+b\n*** End Patch"


def _agents_own(state, remote: bool) -> tuple[str, str]:
    """The agent's own session (an editor's chat on the shared workspace), on
    the platform's sandbox or on a paired computer: the session's folder and
    its engine folder, as Codex names them."""
    where = _remote_ctx().placement if remote else placement.PlacementCapabilities()
    state.ctx = SecurityContext(role="editor", username="dave", agent="my-agent", is_admin_agent=False,
                                session_scope="agent", placement=where)
    home = "/home/dave/.oto-dock/agents/my-agent/workspace" if remote else _HOME
    return home, home + "/.claude"


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True], ids=["platform", "paired"])
async def test_a_patch_behind_a_cd_is_judged_in_the_folder_codex_names(codex_ask, remote):
    """The line's card is allowed; Codex's own call names the file bare and its
    folder beside it, and a protected file there is refused at that call."""
    home, engine_folder = _agents_own(codex_ask, remote)
    patch = _settings_update()
    line = await _codex_call(codex_ask, "Bash", {"command": _shell_written(patch, engine_folder)},
                             tool_use_id=_LINE)
    assert line["decision"] == "allow" and len(codex_ask.cards) == 1
    refused = await _own_call(codex_ask, patch, cwd=engine_folder)
    assert refused["decision"] == "deny" and "protected" in refused["reason"]
    assert len(codex_ask.cards) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True], ids=["platform", "paired"])
async def test_a_patch_in_the_sessions_folder_asks_once(codex_ask, remote):
    """With no ``cd`` the same patch is judged in the session's folder: the
    line's card is the one card."""
    home, _engine_folder = _agents_own(codex_ask, remote)
    patch = _settings_update()
    line = await _codex_call(codex_ask, "Bash", {"command": _shell_written(patch)}, tool_use_id=_LINE)
    assert line["decision"] == "allow"
    assert (await _own_call(codex_ask, patch, cwd=home))["decision"] == "allow"
    assert len(codex_ask.cards) == 1


@pytest.mark.asyncio
async def test_a_direct_patch_of_the_lines_text_asks(codex_ask):
    """A patch no line handed over (no parent) asks, whatever line was allowed
    before it with the same text."""
    patch = _settings_update()
    line = await _codex_call(codex_ask, "Bash", {"command": _shell_written(patch)}, tool_use_id=_LINE)
    assert line["decision"] == "allow"
    assert (await _own_call(codex_ask, patch, parent=""))["decision"] == "allow"
    assert len(codex_ask.cards) == 2


@pytest.mark.asyncio
async def test_a_patch_handed_over_by_another_call_does_not_take_the_lines_allow(codex_ask):
    patch = _settings_update()
    line = await _codex_call(codex_ask, "Bash", {"command": _shell_written(patch)}, tool_use_id=_LINE)
    assert line["decision"] == "allow"
    assert (await _own_call(codex_ask, patch, parent="call_other"))["decision"] == "allow"
    assert len(codex_ask.cards) == 2
    # The line's own call still takes it, once.
    assert (await _own_call(codex_ask, patch))["decision"] == "allow"
    assert len(codex_ask.cards) == 2


@pytest.mark.asyncio
async def test_a_line_with_no_call_id_keeps_no_allow_for_a_patch(codex_ask):
    patch = _settings_update()
    assert (await _codex_call(codex_ask, "Bash", {"command": _shell_written(patch)}))["decision"] == "allow"
    assert (await _own_call(codex_ask, patch, parent=""))["decision"] == "allow"
    assert len(codex_ask.cards) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cwd", ["", "/workspace\x00/sub"])
async def test_a_patch_whose_folder_cannot_be_read_is_refused(codex_ask, cwd):
    patch = "*** Begin Patch\n*** Add File: notes.txt\n+hi\n*** End Patch"
    refused = await _own_call(codex_ask, patch, parent="", cwd=cwd)
    assert refused["decision"] == "deny" and not codex_ask.cards


def _sent_by_gate(hook_stdin: dict) -> dict:
    """What the hook script sends the platform for ``hook_stdin``."""
    stub = (
        "import json, sys, urllib.request\n"
        "class _Resp:\n"
        "    def __init__(self, body): self._body = body\n"
        "    def read(self): return self._body\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        "def _urlopen(req, timeout=0):\n"
        "    return _Resp(json.dumps({'decision': 'deny', 'reason': req.data.decode()}).encode())\n"
        "urllib.request.urlopen = _urlopen\n"
        "sys.argv = ['permission_gate.py']\n"
        f"exec(compile(open({str(_GATE_SCRIPT)!r}).read(), 'permission_gate.py', 'exec'))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", stub], input=json.dumps(hook_stdin), capture_output=True, text=True, timeout=30,
        env={"OTO_SESSION_ID": "s", "PROXY_URL": "http://127.0.0.1:1", "PROXY_API_KEY": "k",
             "PATH": "/usr/bin:/bin", "OTO_HOOK_DENY_ONLY": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(json.loads(proc.stdout.strip())["hookSpecificOutput"]["permissionDecisionReason"])


def test_the_gate_sends_the_folder_of_codexs_own_patch_call():
    patch = {"command": _settings_update()}
    sent = _sent_by_gate({"tool_name": "apply_patch", "tool_input": patch, "tool_use_id": "p",
                          "cwd": "/w/.claude", "workspace_cwd": "/w"})
    assert (sent["cwd"], sent["tool_use_id"]) == ("/w/.claude", "p")
    # A patch call with no folder sends one that cannot be read: it is refused.
    for stdin in ({"tool_name": "apply_patch", "tool_input": patch},
                  {"tool_name": "apply_patch", "tool_input": patch, "cwd": 3}):
        assert _sent_by_gate(stdin)["cwd"] == ""
    # Another tool's call sends none.
    assert "cwd" not in _sent_by_gate({"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": "/w"})


def test_the_gate_sends_the_line_of_codexs_own_patch_call():
    patch = {"command": _settings_update()}
    sent = _sent_by_gate({"tool_name": "apply_patch", "tool_input": patch, "tool_use_id": "p",
                          "parent_tool_use_id": _LINE, "cwd": "/w"})
    assert (sent["parent_tool_use_id"], sent["tool_use_id"]) == (_LINE, "p")
    # A direct patch names no line, nor does a value that is no text.
    for stdin in ({"tool_name": "apply_patch", "tool_input": patch, "cwd": "/w"},
                  {"tool_name": "apply_patch", "tool_input": patch, "cwd": "/w", "parent_tool_use_id": 3}):
        assert _sent_by_gate(stdin)["parent_tool_use_id"] == ""
    sent = _sent_by_gate({"tool_name": "Bash", "tool_input": {"command": "ls"}, "parent_tool_use_id": "x"})
    assert "parent_tool_use_id" not in sent


# The fourth row fits as plain bytes and not as Codex's snapshot writes it again.
@pytest.mark.parametrize("line", ["x" * (128 * 1024), "echo '" + "'" * 30_000 + "'", "echo a\x00b", "echo \ud800",
                                  "echo 'a' " * 4_000])
def test_a_codex_line_that_cannot_be_handed_to_bash_is_refused_with_its_reason(line):
    hso = _bash_line(line)["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny" and "updatedInput" not in hso
    assert "put it in a script file" in hso["permissionDecisionReason"]


@pytest.mark.parametrize("fill", ["x", "'"])
def test_a_codex_line_at_the_limit_is_handed_over(fill):
    # Counted as Codex's snapshot script writes the wrapper again: a quote at
    # five bytes, the script's own room left.
    gate = _gate_module()
    room = gate._ARG_MAX_BYTES - gate._CODEX_SCRIPT_BYTES
    lo, hi = 0, room
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if gate._requoted_size(gate._bash_wrapped("/bin/bash", fill * mid)) <= room else (lo, mid - 1)
    line = fill * lo
    assert _bash_line(line)["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert _bash_line(line + fill)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux's limit for one argument")
def test_the_limit_is_the_systems_limit_for_one_argument():
    # A real program takes an argument of the gate's limit, and refuses one
    # byte more: the constant is the system's, not its own.
    gate = _gate_module()
    assert subprocess.run(["/bin/true", "x" * gate._ARG_MAX_BYTES], check=False).returncode == 0
    with pytest.raises(OSError) as raised:
        subprocess.run(["/bin/true", "x" * (gate._ARG_MAX_BYTES + 1)], check=False)
    assert raised.value.errno == 7  # E2BIG


def test_under_claude_code_a_named_bash_changes_no_answer():
    # The allow with a rewrite is Codex's alone: Claude Code reads an allow
    # as an override of its own check.
    env = {"OTO_BASH": "/bin/bash"}
    assert _bash_line("ls", "defer", env) is None
    out = _run_gate({"tool_name": "Write", "tool_input": {"file_path": "/workspace/x.md"}},
                    {"decision": "defer", "updated_input": {"file_path": "/home/dave/w/x.md"}}, extra_env=env)
    assert "permissionDecision" not in out["hookSpecificOutput"]
    assert _bash_line("ls", "allow", env)["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse", "permissionDecision": "allow"}
    assert _bash_line("ls", "ask", env)["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_the_gates_wrapper_is_the_start_settings_wrapper():
    from core.layers.codex.codex_start_settings import BASH_PATHS, bash_wrapped
    from tests.session.test_codex_approvals import WRAPPER_LINES, _strings
    gate = _gate_module()
    assert gate._BASH_PATHS == BASH_PATHS
    for line in (*WRAPPER_LINES, *_strings(), "\\\n", "'\\\n'", "\n\\", "a\\\\\nb"):
        assert gate._bash_wrapped("/usr/bin/bash", line) == bash_wrapped("/usr/bin/bash", line), repr(line)
