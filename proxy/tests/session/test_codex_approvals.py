"""Codex approval-request bridge (codex_approvals.py).

Pure translation + response-shaping, verified against the live codex 0.120.0
ServerRequest/response shapes:
  * exec approvals (legacy ``execCommandApproval`` Array<string> + v2
    ``item/commandExecution/requestApproval`` string command+cwd) → Bash gate.
  * patch approvals (legacy ``applyPatchApproval`` fileChanges + lean v2
    ``item/fileChange/requestApproval`` itemId-only) → Write gate.
  * escalation → synthetic CodexEscalation gate.
  * decision enums: legacy approved/denied; v2 accept/decline (honoring
    ``availableDecisions``); escalation GrantedPermissionProfile + scope.
  * the handler factory injects the decision authority and answers non-approval
    ServerRequests safely.

No daemon / no DB — pure logic.
"""

import sys

import pytest

from tests._paths import PROXY_DIR

_proxy_root = str(PROXY_DIR)
if _proxy_root not in sys.path:
    sys.path.insert(0, _proxy_root)

from core.layers.codex.codex_approvals import (
    APPROVAL_METHODS,
    approval_for_sandbox,
    approval_to_tool,
    build_response,
    build_sandbox_policy,
    make_server_request_handler,
)

# ─────────────────────────────────────────────────────────────────────────
# approval_to_tool
# ─────────────────────────────────────────────────────────────────────────


def test_exec_v2_carries_command_and_cwd():
    # The live shape (from the V4 probe): command is a string, cwd present.
    tn, ti = approval_to_tool(
        "item/commandExecution/requestApproval",
        {"command": "printf probe > /home/u/x.txt", "cwd": "/work", "itemId": "c1"},
    )
    assert tn == "Bash"
    assert ti == {"command": "printf probe > /home/u/x.txt", "cwd": "/work",
                  "_codex_command": "printf probe > /home/u/x.txt"}


def test_exec_v2_write_stdin_is_terminal_input_not_a_command():
    # Codex 0.158 turned terminal-input approvals on by default: the same
    # method with kind "writeStdin" asks before Codex types into a terminal
    # running with elevated permissions. The request carries the terminal's
    # command and the reason, never the text about to be typed, so the
    # bridge presents it as its own tool for a person to judge, not as a
    # Bash command the shell gate would re-judge.
    tn, ti = approval_to_tool(
        "item/commandExecution/requestApproval",
        {"kind": "writeStdin", "command": "sudo apt-get install -y x", "cwd": "/work",
         "itemId": "c1", "approvalId": "a1", "reason": "the command waits for input",
         "commandActions": [{"command": "sudo apt-get install -y x"}]},
    )
    assert tn == "CodexTerminalInput"
    assert ti == {"command": "sudo apt-get install -y x", "cwd": "/work",
                  "reason": "the command waits for input", "approval_id": "a1"}
    # The explicit default kind and a request without the field stay commands,
    # and so does a kind the bridge does not know: Codex 0.169's "humanCommand"
    # (a managed rule that wants a person, sent only to a client that declares
    # the capability, which the platform does not) reaches the command gate.
    for params in ({"kind": "command", "command": "ls", "cwd": "/w"}, {"command": "ls", "cwd": "/w"},
                   {"kind": "humanCommand", "command": "ls", "cwd": "/w"}):
        assert approval_to_tool("item/commandExecution/requestApproval", params)[0] == "Bash"
    # The answer shape is the method's, not the tool's.
    assert build_response("item/commandExecution/requestApproval", {"kind": "writeStdin"}, True) == {"decision": "accept"}
    assert build_response("item/commandExecution/requestApproval", {"kind": "writeStdin"}, False) == {"decision": "decline"}


def test_exec_legacy_joins_array_command():
    tn, ti = approval_to_tool(
        "execCommandApproval",
        {"command": ["/bin/bash", "-lc", "rm -rf /"], "cwd": "/work"},
    )
    assert tn == "Bash"
    assert ti["command"] == "/bin/bash -lc rm -rf /"
    assert ti["cwd"] == "/work"


def test_exec_v2_uses_unwrapped_command_actions():
    """0.120.0 sends `command` as the `bash -lc '<inner>'` wrapper PLUS the
    unwrapped inner in `commandActions[].command`. The bridge must hand
    decide_tool_permission the INNER command so the bash policy sees `curl`
    (extended tier → prompts) — NOT the outer `bash`, which isn't allow-listed
    and would hard-deny the call WITHOUT ever prompting."""
    tn, ti = approval_to_tool(
        "item/commandExecution/requestApproval",
        {
            "command": "/bin/bash -lc 'curl -sL https://example.com | head -n 1'",
            "cwd": "/tmp",
            "commandActions": [
                {"type": "unknown", "command": "curl -sL https://example.com | head -n 1"}
            ],
        },
    )
    assert tn == "Bash"
    assert ti["command"] == "curl -sL https://example.com | head -n 1"
    assert "bash" not in ti["command"]      # the wrapper is gone
    assert ti["cwd"] == "/tmp"


def test_exec_unwraps_bash_lc_string_fallback():
    """No commandActions → unwrap the `<shell> -…c '<inner>'` wrapper from the
    `command` string so decide still sees the real command."""
    _, ti = approval_to_tool(
        "item/commandExecution/requestApproval",
        {"command": "/bin/bash -lc 'git push origin main'", "cwd": "/work"},
    )
    assert ti["command"] == "git push origin main"


def test_exec_wrapper_naming_sh_reaches_the_check_whole():
    """A wrapper of ``sh``, ``dash`` or ``ash`` is the command the check is
    handed, its shell named: the check reads a string handed to one of them
    as that shell's too. The command matched with the hook's card stays the
    inner one, and a ``bash`` or ``zsh`` wrapper is unwrapped as before."""
    for shell in ("/bin/sh", "dash", "/usr/bin/ash"):
        wrapper = f"{shell} -lc '((cat x))'"
        _, ti = approval_to_tool(
            "item/commandExecution/requestApproval",
            {"command": wrapper, "cwd": "/work", "commandActions": [{"command": "((cat x))"}]},
        )
        assert ti["command"] == wrapper
        assert ti["_codex_command"] == "((cat x))"
    for shell in ("/bin/bash", "/bin/zsh", "zsh"):
        for actions in ([{"command": "((cat x))"}], None):
            params = {"command": f"{shell} -lc '((cat x))'", "cwd": "/work"}
            if actions:
                params["commandActions"] = actions
            _, ti = approval_to_tool("item/commandExecution/requestApproval", params)
            assert ti["command"] == ti["_codex_command"] == "((cat x))"


def test_exec_multiple_command_actions_joined():
    """Multiple commandActions are joined with `;` so _check_bash validates each
    segment (a pipeline / compound command)."""
    _, ti = approval_to_tool(
        "item/commandExecution/requestApproval",
        {"command": "/bin/bash -lc '...'",
         "commandActions": [{"command": "curl -sL https://x"},
                            {"command": "rm -rf /etc"}]},
    )
    assert ti["command"] == "curl -sL https://x ; rm -rf /etc"


def test_exec_bare_command_passes_through():
    """A non-wrapper command is left unchanged (no false unwrap)."""
    _, ti = approval_to_tool(
        "item/commandExecution/requestApproval",
        {"command": "curl -sL https://example.com", "cwd": "/work"},
    )
    assert ti["command"] == "curl -sL https://example.com"


def test_patch_legacy_extracts_paths():
    tn, ti = approval_to_tool(
        "applyPatchApproval",
        {"fileChanges": {"/etc/passwd": {}, "/work/ok.txt": {}}},
    )
    assert tn == "Write"
    assert ti["file_path"] == "/etc/passwd"  # first path is the representative
    assert set(ti["_codex_paths"]) == {"/etc/passwd", "/work/ok.txt"}


def test_patch_v2_lean_uses_item_paths():
    tn, ti = approval_to_tool(
        "item/fileChange/requestApproval",
        {"itemId": "fc1"},
        item_paths={"fc1": ["/home/u/outside.txt"]},
    )
    assert tn == "Write"
    assert ti["file_path"] == "/home/u/outside.txt"


def test_patch_v2_lean_without_correlation_is_pathless():
    # No item_paths → empty file_path, which the path rule refuses (below).
    tn, ti = approval_to_tool("item/fileChange/requestApproval", {"itemId": "fc1"})
    assert tn == "Write"
    assert ti["file_path"] == ""
    assert ti["_codex_paths"] == []


@pytest.mark.asyncio
async def test_a_change_with_no_path_to_it_is_declined_by_the_path_rule():
    """A lean approval the platform holds no paths for (it arrived in a
    replay's pause) names no file. The path rule refuses it for every
    session, so no write passes with its path unchecked."""
    from auth.path_policy import SecurityContext, check_tool_access
    reasons: list[str] = []

    async def decide(tool_name: str, tool_input: dict) -> dict:
        ctx = SecurityContext(role="admin", username="alice", agent="personal-assistant",
                              is_admin_agent=True)
        decision, _ = check_tool_access(tool_name, tool_input, ctx)
        reasons.append(decision.reason)
        return {"decision": "allow" if decision.allowed else "deny"}

    handler = make_server_request_handler(decide)
    res = await handler("item/fileChange/requestApproval", {"itemId": "fc-unknown"})
    assert res == {"decision": "decline"}
    assert reasons == ["Write denied: this change names no file, so it cannot be checked. Try it again."]


@pytest.mark.asyncio
async def test_patch_approval_gates_every_file_through_the_decision_authority():
    """A multi-file change reaches the gate as one Write carrying every path
    in ``_codex_paths``; the path policy checks each of them, so a file the
    session may not write denies the whole change even when the first path
    is fine."""
    from auth.path_policy import SecurityContext, check_tool_access
    ctx = SecurityContext(role="manager", username="alice", agent="personal-assistant",
                          is_admin_agent=False)
    seen: list[tuple[str, dict]] = []

    async def decide(tool_name: str, tool_input: dict) -> dict:
        seen.append((tool_name, tool_input))
        decision, _ = check_tool_access(tool_name, tool_input, ctx)
        return {"decision": "allow" if decision.allowed else "deny"}

    handler = make_server_request_handler(decide)
    changes = {"/users/alice/workspace/a.md": {}, "/users/bob/workspace/b.md": {}}
    res = await handler("applyPatchApproval", {"fileChanges": changes})
    assert res == {"decision": "denied"}
    assert seen[-1][0] == "Write" and set(seen[-1][1]["_codex_paths"]) == set(changes)
    res = await handler("applyPatchApproval", {"fileChanges": {
        "/users/alice/workspace/a.md": {}, "/users/alice/workspace/b.md": {}}})
    assert res == {"decision": "approved"}


def test_escalation_maps_to_synthetic_tool():
    tn, ti = approval_to_tool(_esc := "item/permissions/requestApproval",
                              {"reason": "wants network"})
    assert tn == "CodexEscalation"
    assert ti["reason"] == "wants network"


def test_non_approval_returns_none():
    assert approval_to_tool("item/tool/call", {}) is None
    assert approval_to_tool("account/chatgptAuthTokens/refresh", {}) is None
    assert approval_to_tool("turn/completed", {}) is None


# ─────────────────────────────────────────────────────────────────────────
# build_response
# ─────────────────────────────────────────────────────────────────────────


def test_legacy_decision_enum():
    assert build_response("execCommandApproval", {}, True) == {"decision": "approved"}
    assert build_response("applyPatchApproval", {}, False) == {"decision": "denied"}


def test_v2_command_decision_enum():
    assert build_response("item/commandExecution/requestApproval", {}, True) == {"decision": "accept"}
    assert build_response("item/commandExecution/requestApproval", {}, False) == {"decision": "decline"}


def test_v2_command_deny_always_declines_never_cancels():
    # The real daemon advertises only accept-variants + "cancel" (['accept',
    # {acceptWithExecpolicyAmendment: …}, 'cancel']) — it does NOT list a
    # continue-style deny. A per-command Deny MUST send "decline" (reject this
    # command, CONTINUE the turn), never the advertised "cancel" (which aborts the
    # whole turn — the model gets no rejection and stops). The difference: decline
    # → model talks back; cancel → 0 further events. So the decision must NOT
    # depend on availableDecisions for the deny path.
    real = {"availableDecisions": ["accept",
                                    {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["curl"]}},
                                    "cancel"]}
    assert build_response("item/commandExecution/requestApproval", real, False) == {"decision": "decline"}
    # Even when "cancel" is the only deny-ish value offered, never send it.
    assert build_response("item/commandExecution/requestApproval", {"availableDecisions": ["accept", "cancel"]}, False) == {"decision": "decline"}
    # Allow is always plain "accept" — never acceptWithExecpolicyAmendment (a
    # one-shot Allow must not persist an allow-rule for the command pattern).
    assert build_response("item/commandExecution/requestApproval", real, True) == {"decision": "accept"}


def test_v2_filechange_decision_enum():
    assert build_response("item/fileChange/requestApproval", {}, True) == {"decision": "accept"}
    assert build_response("item/fileChange/requestApproval", {}, False) == {"decision": "decline"}


def test_escalation_response_grants_on_allow_only():
    req = {"permissions": {"network": None, "fileSystem": None}}
    allow = build_response("item/permissions/requestApproval", req, True)
    assert allow == {"permissions": {"network": None, "fileSystem": None}, "scope": "turn"}
    deny = build_response("item/permissions/requestApproval", req, False)
    assert deny == {"permissions": {}, "scope": "turn"}


# ─────────────────────────────────────────────────────────────────────────
# make_server_request_handler
# ─────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_handler_allows_via_decide():
    calls = []

    async def decide(tool_name, tool_input):
        calls.append((tool_name, tool_input))
        return {"decision": "allow"}

    handler = make_server_request_handler(decide)
    resp = await handler(
        "item/commandExecution/requestApproval",
        {"command": "ls", "cwd": "/work"},
    )
    assert resp == {"decision": "accept"}
    assert calls == [("Bash", {"command": "ls", "cwd": "/work", "_codex_command": "ls"})]


@pytest.mark.asyncio
async def test_handler_denies_via_decide():
    async def decide(tool_name, tool_input):
        return {"decision": "deny", "reason": "outside scope"}

    handler = make_server_request_handler(decide)
    resp = await handler("execCommandApproval", {"command": ["rm", "-rf", "/"]})
    assert resp == {"decision": "denied"}


@pytest.mark.asyncio
async def test_handler_passes_item_paths_for_lean_filechange():
    seen = {}

    async def decide(tool_name, tool_input):
        seen.update(tool_input)
        return {"decision": "deny"}

    handler = make_server_request_handler(
        decide, get_item_paths=lambda: {"fc1": ["/secret"]},
    )
    resp = await handler("item/fileChange/requestApproval", {"itemId": "fc1"})
    assert resp == {"decision": "decline"}
    assert seen["file_path"] == "/secret"


@pytest.mark.asyncio
async def test_handler_non_approval_safe_answers():
    async def decide(tool_name, tool_input):
        raise AssertionError("decide must not be called for non-approvals")

    handler = make_server_request_handler(decide)
    assert await handler("item/tool/requestUserInput", {"questions": []}) == {"answers": {}}
    assert await handler("item/tool/call", {"tool": "x"}) == {"contentItems": [], "success": False}


@pytest.mark.asyncio
async def test_handler_unanswerable_raises_for_error_response():
    async def decide(tool_name, tool_input):
        return {"decision": "allow"}

    handler = make_server_request_handler(decide)
    # Auth-token refresh + elicitation have no safe in-protocol answer → raise,
    # which the AppServerClient turns into a JSON-RPC error (daemon won't hang).
    with pytest.raises(KeyError):
        await handler("account/chatgptAuthTokens/refresh", {})


# ─────────────────────────────────────────────────────────────────────────
# Sandbox / approval policy — shared by local layer + satellite
# ─────────────────────────────────────────────────────────────────────────


def test_approval_for_sandbox():
    assert approval_for_sandbox("danger-full-access") == "never"
    assert approval_for_sandbox("workspace-write") == "on-request"
    assert approval_for_sandbox("read-only") == "on-request"


def test_auto_runs_on_codexs_reviewer_every_other_mode_on_the_bridge():
    """Auto runs ``on-request`` with Codex's own reviewer: its sandbox
    crossings go to the reviewer, never to a card. Every other mode keeps
    the sandbox's policy and the bridge (a person through the platform);
    the PreToolUse hook judges every call in every mode, so no mode needs
    the retired ``untrusted`` policy."""
    from core.layers.codex.codex_approvals import (
        approval_policy,
        approvals_reviewer,
        tui_reviewer_flags,
    )
    assert approval_policy("autoReview", "workspace-write") == "on-request"
    for mode, sandbox, policy in [
        ("ask", "workspace-write", "on-request"), ("ask", "danger-full-access", "never"),
        ("plan", "read-only", "on-request"), ("dontAsk", "danger-full-access", "never"),
        ("auto", "danger-full-access", "never"), ("judge", "read-only", "on-request"),
    ]:
        assert approval_policy(mode, sandbox) == policy, mode
    assert approvals_reviewer("autoReview") == "auto_review"
    assert {approvals_reviewer(m) for m in ("ask", "plan", "dontAsk", "auto", "judge", "")} == {"user"}
    assert tui_reviewer_flags("autoReview") == ["-c", 'approvals_reviewer="auto_review"']
    # Every other mode names the person's prompt: a resumed thread keeps the
    # reviewer it was saved with unless the terminal says otherwise.
    for mode in ("ask", "plan", "dontAsk", "auto", ""):
        assert tui_reviewer_flags(mode) == ["-c", 'approvals_reviewer="user"'], mode


def test_the_untrusted_policy_is_gone():
    import core.layers.codex.codex_approvals as approvals
    assert not [name for name in dir(approvals) if "untrusted" in name.lower()]


def test_sandbox_policy_danger_full_access():
    assert build_sandbox_policy("danger-full-access", "/work") == {"type": "dangerFullAccess"}


def test_sandbox_policy_read_only():
    p = build_sandbox_policy("read-only", "/work")
    assert p["type"] == "readOnly"
    assert p["access"] == {"type": "fullAccess"}
    assert p["networkAccess"] is False


def test_sandbox_policy_workspace_write_sets_writable_root():
    p = build_sandbox_policy("workspace-write", "/work/agent/u")
    assert p["type"] == "workspaceWrite"
    assert p["writableRoots"] == ["/work/agent/u"]
    assert p["readOnlyAccess"] == {"type": "fullAccess"}
    assert p["networkAccess"] is False
    assert p["excludeTmpdirEnvVar"] is False
    assert p["excludeSlashTmp"] is False


def test_sandbox_policy_workspace_write_empty_root():
    assert build_sandbox_policy("workspace-write", "")["writableRoots"] == []


# ─────────────────────────────────────────────────────────────────────────
# MCP tool-call gate via mcpServer/elicitation/request (Codex has NO per-MCP-
# tool approval method — this elicitation IS the gate)
# ─────────────────────────────────────────────────────────────────────────


def _elicitation(server="testmcp", tool="ping", kind="mcp_tool_call"):
    meta = {"persist": ["session", "always"], "tool_params": {}}
    if kind is not None:
        meta["codex_approval_kind"] = kind
    return {
        "serverName": server, "mode": "form", "_meta": meta,
        "message": f'Allow the {server} MCP server to run tool "{tool}"?',
        "requestedSchema": {"type": "object", "properties": {}},
    }


@pytest.mark.asyncio
async def test_elicitation_mcp_tool_call_allow_accepts():
    seen = []

    async def decide(tool_name, tool_input):
        seen.append(tool_name)
        return {"decision": "allow"}

    handler = make_server_request_handler(decide)
    resp = await handler("mcpServer/elicitation/request", _elicitation())
    assert resp == {"action": "accept", "content": None, "_meta": None}
    assert seen == ["mcp__testmcp__ping"]   # routed through decide as mcp__server__tool


@pytest.mark.asyncio
async def test_elicitation_mcp_tool_call_deny_declines():
    async def decide(tool_name, tool_input):
        return {"decision": "deny"}

    handler = make_server_request_handler(decide)
    resp = await handler("mcpServer/elicitation/request", _elicitation(tool="list_notifications"))
    assert resp == {"action": "decline", "content": None, "_meta": None}


@pytest.mark.asyncio
async def test_elicitation_passes_tool_params_as_input():
    seen = {}

    async def decide(tool_name, tool_input):
        seen["name"] = tool_name
        seen["input"] = tool_input
        return {"decision": "allow"}

    e = _elicitation(server="schedules-mcp", tool="create_task")
    e["_meta"]["tool_params"] = {"title": "x"}
    handler = make_server_request_handler(decide)
    await handler("mcpServer/elicitation/request", e)
    assert seen["name"] == "mcp__schedules-mcp__create_task"
    assert seen["input"] == {"title": "x"}


@pytest.mark.asyncio
async def test_elicitation_non_tool_call_declines_without_deciding():
    async def decide(tool_name, tool_input):
        raise AssertionError("decide must not run for a non-tool-call elicitation")

    # A genuine elicitation (server asking the user for form input) has no
    # mcp_tool_call marker — we decline rather than surface that UI.
    handler = make_server_request_handler(decide)
    resp = await handler("mcpServer/elicitation/request", _elicitation(kind=None))
    assert resp == {"action": "decline", "content": None, "_meta": None}


def test_approval_methods_constant():
    assert "item/commandExecution/requestApproval" in APPROVAL_METHODS
    assert "execCommandApproval" in APPROVAL_METHODS
    assert "item/fileChange/requestApproval" in APPROVAL_METHODS
    assert "item/permissions/requestApproval" in APPROVAL_METHODS
    assert "turn/completed" not in APPROVAL_METHODS


# ─────────────────────────────────────────────────────────────────────────
# request_user_input question bridge (item/tool/requestUserInput)
# ─────────────────────────────────────────────────────────────────────────


_QS = [{"id": "color_theme", "header": "Theme",
        "question": "Which theme?",
        "options": [{"label": "Dark"}, {"label": "Light"}]}]


@pytest.mark.asyncio
async def test_request_user_input_surfaces_and_wraps_answers():
    """With ask_question wired, the question set is surfaced and the returned
    answers MAP (keyed by the verbatim question id) is wrapped in {"answers": …}."""
    seen = {}

    async def ask(questions):
        seen["questions"] = questions
        return {"color_theme": {"answers": ["Dark"]}}

    async def decide(tool_name, tool_input):
        raise AssertionError("decide must not run for a question")

    handler = make_server_request_handler(decide, ask_question=ask)
    resp = await handler("item/tool/requestUserInput", {"questions": _QS})
    assert resp == {"answers": {"color_theme": {"answers": ["Dark"]}}}
    assert seen["questions"] == _QS


@pytest.mark.asyncio
async def test_request_user_input_declines_without_ask():
    """No ask_question wired (autonomous task run / old satellite) → decline
    empty so the held turn unwinds instead of hanging."""
    async def decide(tool_name, tool_input):
        return {"decision": "allow"}

    handler = make_server_request_handler(decide)   # no ask_question
    assert await handler("item/tool/requestUserInput", {"questions": _QS}) == {"answers": {}}


@pytest.mark.asyncio
async def test_request_user_input_empty_questions_declines():
    async def ask(questions):
        raise AssertionError("ask must not run with no questions")

    handler = make_server_request_handler(lambda *a: None, ask_question=ask)
    assert await handler("item/tool/requestUserInput", {"questions": []}) == {"answers": {}}


@pytest.mark.asyncio
async def test_request_user_input_ask_failure_never_hangs():
    """A surface/transport failure declines empty rather than propagating —
    the codex turn must never hang on a question we couldn't answer."""
    async def ask(questions):
        raise RuntimeError("tunnel down")

    handler = make_server_request_handler(lambda *a: None, ask_question=ask)
    assert await handler("item/tool/requestUserInput", {"questions": _QS}) == {"answers": {}}


# ─────────────────────────────────────────────────────────────────────────
# The network inside Codex's own box, on the platform's sandbox
# ─────────────────────────────────────────────────────────────────────────

def test_a_machines_policy_is_the_vendored_one_with_the_network_off():
    """A machine's session takes ``build_sandbox_policy`` as the satellite
    vendors it, the network off (each turn sends it:
    ``satellite/tests/test_codex_session.py``, ``TestTurnParams``)."""
    from tests._paths import PROXY_DIR
    vendored = PROXY_DIR.parent / "satellite" / "_vendored" / "codex_approvals.py"
    if not vendored.exists():
        pytest.skip("the satellite is not in this tree")
    assert vendored.read_text() == (
        PROXY_DIR / "core" / "layers" / "codex" / "codex_approvals.py").read_text()
    assert build_sandbox_policy("workspace-write", "/home/u/agent")["networkAccess"] is False


@pytest.mark.parametrize("mode", ["ask", "autoReview", "plan", "dontAsk", "auto"])
def test_a_codex_terminals_box_has_no_network_in_any_mode(mode):
    """In a terminal the platform's hook does not judge a command and Codex
    asks only when a command crosses its box. So the terminal's box keeps
    the network off in every mode, Ask included, and the terminal's own
    prompt judges a crossing. Read from the argv the terminal starts with."""
    from core.layers.codex.helpers import permission_to_sandbox
    from core.layers.codex.layer import _tui_flags
    flags = _tui_flags(sandbox_mode=permission_to_sandbox(mode), cwd="/users/u", model="gpt-6.1-sol",
                       permission_mode=mode, effort="high")
    pairs = list(zip(flags, flags[1:], strict=False))
    assert ("-c", "sandbox_workspace_write.network_access=false") in pairs
    assert not [f for f in flags if "network_access=true" in f]
    # The rest of the argv, as it was.
    assert flags[:2] == ["--no-alt-screen", "-s"] and flags[2] == permission_to_sandbox(mode)
    assert ("-C", "/users/u") in pairs and ("-m", "gpt-6.1-sol") in pairs
    assert "--dangerously-bypass-hook-trust" in flags and "--no-daemon" in flags
    reviewer = "auto_review" if mode == "autoReview" else "user"
    assert ("-c", f'approvals_reviewer="{reviewer}"') in pairs
    assert ("-c", 'model_reasoning_effort="high"') in pairs


def test_a_codex_session_reads_how_to_cross_its_box_once():
    """Left alone in Auto the model reported a blocked network call and
    never asked to cross. The note tells it to ask, on every placement, and
    is appended once however often the prompt is rebuilt."""
    from core.layers.codex.helpers import BOX_NETWORK_NOTE, with_box_network_note
    text = with_box_network_note("You are an agent.")
    assert text.startswith("You are an agent.\n\n# Your shell")
    assert "handed to bash" in text and "bash 3.2" in text
    assert "with escalated" in text and text.endswith(BOX_NETWORK_NOTE + "\n")
    # Once, and a second failure is reported: a host that is down is not
    # asked for twice.
    assert "again, once," in text and text.rstrip().endswith("If it fails again, say so.")
    assert with_box_network_note(text) == text
    assert with_box_network_note("") == BOX_NETWORK_NOTE + "\n"
    # A persona's own heading of the same words hides nothing.
    persona = "You are an agent.\n\n# Your shell\n\nUse fish."
    assert with_box_network_note(persona).endswith(BOX_NETWORK_NOTE + "\n")



# ─────────────────────────────────────────────────────────────────────────
# Codex lines run in bash: the wrapper (codex_start_settings.bash_wrapped)
# and the exact strip (platform_line)
# ─────────────────────────────────────────────────────────────────────────

NL, BS = "\n", "\\"
#: Quotes, two quotes in a row, a line of quotes alone, a backslash before a
#: newline, a newline, a here-document, ``$'…'``, text beyond ASCII, a quoted
#: separator, the empty line, a line that starts with a dash.
WRAPPER_LINES = (
    "echo hi", "echo 'a b' \"c'd\"", "''", "'x'", "echo ''''", "echo a" + BS + NL + " b",
    "echo 'a" + BS + NL + "b'", "echo a" + NL + "echo b", "cat <<'EOF'" + NL + "it's" + NL + "EOF",
    "echo " + BS + BS + " " + BS + "' " + BS + "$x", "echo $'a" + BS + "'b'", "echo \"" + BS + "\"q" + BS + "\"\"",
    "echo 'ends with" + BS + "'" + BS + NL, "echo é '—' ✓", "x='; touch M2; '; echo \"$x\"",
    "echo '; touch M2; '", "echo \"'; touch M2; '\"", "", "echo a " + BS + NL + BS + NL + " b",
    "echo 'x" + BS + "'" + NL + "echo y", "echo x" + BS, "printf '%s' 'a" + BS + NL + "b' c" + BS + NL + "d", "-s",
)


def _strings():
    """Every string of up to four of a quote, a backslash, a newline and a
    letter."""
    import itertools
    for n in range(5):
        yield from ("".join(p) for p in itertools.product("'" + BS + NL + "a", repeat=n))


def _codex_quoted(word: str) -> list[str]:
    """``word`` in the two quotings Codex's word joiner writes: single quotes
    with a quote as ``'\''``, and double quotes with their four escapes."""
    import shlex
    double = '"' + "".join(BS + c if c in '$`"' + BS else c for c in word) + '"'
    return [shlex.quote(word), double]


def test_the_strip_gives_back_every_line_the_gate_wrapped():
    from core.layers.codex.codex_approvals import platform_line
    from core.layers.codex.codex_start_settings import BASH_PATHS, bash_wrapped
    for bash in BASH_PATHS:
        for line in (*WRAPPER_LINES, *_strings()):
            wrapped = bash_wrapped(bash, line)
            assert platform_line(wrapped) == line, repr(line)
            for outer in _codex_quoted(wrapped):
                for shell in ("/bin/zsh -lc", "/bin/bash -lc", "sh -c", "/usr/bin/dash -c", "/bin/bash -c",
                              "/usr/bin/bash -c", "bash -c"):
                    assert platform_line(f"{shell} {outer}") == line, (shell, repr(line))


@pytest.mark.parametrize("text", [
    "ls -la", "/bin/bash -c 'rm x'", "'/bin/bash' '-c' 'rm x' 'y'", "'/opt/bash' '-c' 'rm x'",
    "'/bin/bash' '-c' 'a'" + BS + "''b'", "'/bin/bash' '-c' \"a'b\"", "'/bin/bash' '-lc' 'rm x'",
    "'/bin/bash' '-c' 'a'\"'\"", "/bin/zsh -lc \"'/bin/bash' '-c' 'echo a$y'\"",
    "/bin/zsh -lc \"'/bin/bash' '-c' 'echo `id`'\"", "/*/zsh -lc \"'/bin/bash' '-c' 'x'\"",
    "~/zsh -lc \"'/bin/bash' '-c' 'x'\"", "/bin/zsh -n \"'/bin/bash' '-c' 'x'\"", "/bin/sh -nc \"'/bin/bash' '-c' 'x'\"",
    "echo -c \"'/bin/bash' '-c' 'x'\"", "/bin/zsh -lc \"'/bin/bash' '-c' 'x'\" -c y",
    "/bin/zsh -lc \"'/bin/bash' '-c' '\"$x\"'\"", "/bin/zsh -lc \"'/bin/bash' '-c' '\"*\"'\"",
    "/bin/zsh -lc 'ls' extra", "pwsh -Command \"'/bin/bash' '-c' 'x'\"", "'/bin/bash' '-c' '*'x", "",
])
def test_a_text_the_gate_did_not_write_is_shown_as_it_came(text):
    from core.layers.codex.codex_approvals import platform_line
    assert platform_line(text) == text


@pytest.mark.parametrize("line", ["printf '%s' \"$HOME\" > out.txt", "echo 'a b' > workspace/o"])
@pytest.mark.parametrize("shell", ["/bin/zsh -lc", "/bin/sh -lc", "/bin/bash -c", "/usr/bin/bash -c", "/bin/bash -lc"])
def test_the_bridge_judges_and_keys_a_wrapped_line_as_the_model_wrote_it(shell, line):
    # The key meets the hook's card for the same line: one crossing, one ask.
    from api.hooks.permission import _call_key
    from core.events import tool_roles
    from core.layers.codex.codex_start_settings import bash_wrapped
    for outer in _codex_quoted(bash_wrapped("/bin/bash", line)):
        params = {"command": f"{shell} {outer}", "cwd": "/w",
                  "commandActions": [{"type": "unknown", "command": "/bin/bash -c 'x'"}]}
        tool, tool_input = approval_to_tool("item/commandExecution/requestApproval", params)
        assert (tool, tool_input) == ("Bash", {"command": line, "cwd": "/w", "_codex_command": line})
        assert _call_key(tool_roles.SHELL, tool, tool_input) == _call_key(tool_roles.SHELL, "Bash", {"command": line})


def test_a_wrapped_command_item_shows_the_line():
    from core.layers.codex.codex_start_settings import bash_wrapped
    from core.layers.codex.translator import _as_written
    line = "echo 'a b'"
    wrapped = "/bin/zsh -lc " + _codex_quoted(bash_wrapped("/bin/bash", line))[0]
    item = {"type": "commandExecution", "id": "i1", "command": wrapped}
    assert _as_written(item) == {**item, "command": line}
    assert _as_written({"type": "commandExecution", "command": "ls"}) == {"type": "commandExecution", "command": "ls"}
    assert _as_written({"type": "fileChange", "command": wrapped})["command"] == wrapped


def _shells():
    """The shells Codex can start for a call that this computer has, each
    as it is asked: zsh also with its two quoting options, PowerShell as
    Codex runs it."""
    import shutil
    zsh = shutil.which("zsh")
    found = [("bash", [shutil.which("bash"), "-c"]), ("sh", [shutil.which("sh"), "-c"]),
             ("dash", [shutil.which("dash"), "-c"]), ("zsh", [zsh, "-c"]),
             ("zsh-rc-quotes", [zsh, "-o", "rcquotes", "-c"]),
             ("zsh-csh-junkie-quotes", [zsh, "-o", "cshjunkiequotes", "-c"]),
             ("pwsh", [shutil.which("pwsh"), "-NoProfile", "-Command"])]
    return [(name, argv) for name, argv in found if argv[0]]


@pytest.mark.parametrize("name, argv", _shells(), ids=[n for n, _ in _shells()])
def test_every_shell_hands_bash_the_line_byte_for_byte_or_runs_nothing(name, argv, tmp_path):
    """The wrapper as Codex hands it to the outer shell: bash writes the text
    it was handed to a file, compared byte for byte; a quoted separator of a
    line never runs in the outer shell."""
    import os
    import subprocess

    from core.layers.codex.codex_start_settings import bash_wrapped, root_bash
    bash = root_bash() or pytest.skip("no root-owned bash on this computer")
    probe = "printf '%s' \"$BASH_EXECUTION_STRING\" > got; "
    for n, line in enumerate(WRAPPER_LINES):
        run = tmp_path / str(n)
        run.mkdir()
        subprocess.run([*argv, bash_wrapped(bash, probe + line)], cwd=run, capture_output=True, timeout=60,
                       stdin=subprocess.DEVNULL, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(run)})
        got = run / "got"
        assert not (run / "M2").exists(), (name, repr(line))
        if name == "pwsh" or (name == "zsh-csh-junkie-quotes" and NL in line):
            assert not got.exists(), (name, repr(line))
        else:
            assert got.read_bytes() == (probe + line).encode(), (name, repr(line))
    # A line that starts with a dash is bash's own options: nothing runs.
    for line in ("-s touch M2", "-O extglob -c 'touch M2'", "--rcfile M2"):
        subprocess.run([*argv, bash_wrapped(bash, line)], cwd=tmp_path, capture_output=True, timeout=60,
                       stdin=subprocess.DEVNULL, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
        assert not (tmp_path / "M2").exists(), (name, line)
