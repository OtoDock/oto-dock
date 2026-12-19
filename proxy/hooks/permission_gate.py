#!/usr/bin/env python3
"""PreToolUse hook: calls the proxy to decide whether to allow or deny a tool use.

The proxy decides based on session mode and client type:
  - the unattended "auto" mode: allow (phone, tasks), the floor still refuses
  - "ask" + dashboard: block until the person approves/denies in the dashboard
  - "autoReview" (Auto): its allow set runs; the rest is the engine's own
    reviewer's ("defer": this script prints nothing and the engine decides)
  - "plan" mode, every client: read-only tools, the read tier of the shell and
    plan-file writes run; every other tool is denied (read-only planning)
  - AskUserQuestion: always deny (question shown to user, they reply in next message)

Environment variables (set by core/sandbox/env_builder.py in the CLI's subprocess env):
  PROXY_URL         - e.g. http://127.0.0.1:8400
  PROXY_API_KEY     - Bearer token for auth
  OTO_SESSION_ID - session UUID for this conversation
"""

import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Transport failures fail CLOSED. The alternative — silently allowing the
# tool a human was being asked to approve — turns every proxy restart or
# tunnel drop into an auto-approval. While the platform cannot be reached (a
# restart, a dropped tunnel: the satellite's loopback tunnel answers 502/503
# at once while its socket is down) the call is held and retried for up to
# _HOLD_S, then denied; any answer from the platform ends the hold at once.
_HOLD_S = 120.0
_BACKOFF = (2.0, 4.0, 8.0, 15.0)  # then 15 s steps until the hold ends
# A machine the platform told it is away for an update repeats how long it
# still expects that to last in its tunnel's 502/503 (``hold_s``): the call
# is held at least that long from then, never longer than _HOLD_MAX_S.
_HOLD_MAX_S = 3600.0
# A refused session token right after a restart: the satellite reports its
# sessions a moment after it reconnects. A short ladder, then a deny.
_AUTH_LADDER = (2.0, 4.0, 8.0)
# A decision that waits on a person is streamed with whitespace keepalives
# every 30 s, so a few intervals of silence mean the stream is gone.
_SOCKET_TIMEOUT_S = 150
# What the hold met last and for how long, for the deny reason: the class of
# the failure and its address, so a refused call says which link failed
# (``_failure_of``). ``_where`` is PROXY_URL's host and port (``main``).
_where = ""
_last_failure = ""
_held_s = 0.0
# A 503 whose word is this is the platform saying it cannot check this call
# right now (``auth/check_call.UNAVAILABLE_ERROR``, held equal by a test):
# the call is held as any 503, and a hold that ends on it refuses with the
# platform's own reason, not as an unreachable platform.
_CHECK_UNAVAILABLE = "check-unavailable"
_REASON_MAX = 300
_last_reason = ""


def _body_of(e):
    """The JSON object a refusal carries (a synthetic tunnel answer names its
    ``error`` and, during an update, ``hold_s``), {} for any other body."""
    try:
        body = json.loads(e.read().decode("utf-8", "replace") or "{}")
    except (OSError, ValueError, AttributeError):
        return {}
    return body if isinstance(body, dict) else {}


def _hold_named(body):
    """The seconds a tunnel answer asks the call to be held for, 0 for none."""
    value = body.get("hold_s")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return 0.0
    return min(float(value), _HOLD_MAX_S)


def _reason_of(exc, body):
    """The platform's own reason for a call it cannot check right now, ""
    for any other failure."""
    reason = body.get("reason")
    if exc.code == 503 and body.get("error") == _CHECK_UNAVAILABLE and isinstance(reason, str):
        return reason[:_REASON_MAX]
    return ""


def _failure_of(exc, body=None):
    """One failure of the hold in words: its class and address, never a
    traceback (the reason reaches the model and the chat)."""
    where = _where or "the platform"
    if isinstance(exc, urllib.error.HTTPError):
        word = str((body or {}).get("error") or "")
        if exc.code == 503 and word == "tunnel-not-connected":
            return "this machine's link to OtoDock was down: 503"
        if exc.code == 502 and word == "tunnel-disconnected":
            return "this machine's link to OtoDock dropped: 502"
        return f"{exc.code} from the platform"
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if isinstance(exc.reason, BaseException) else exc
    if isinstance(exc, ConnectionRefusedError):
        return f"no answer at {where}: connection refused"
    if isinstance(exc, ConnectionResetError):
        return f"no answer at {where}: connection reset"
    if isinstance(exc, TimeoutError):
        return f"no answer at {where}: timed out"
    if isinstance(exc, (http.client.HTTPException, ValueError)):
        return "the platform's answer was cut off"
    if isinstance(exc, OSError):
        return f"no answer at {where}: {exc.strerror or type(exc).__name__}"
    return f"no answer at {where}"


def _request_decision(req):
    """POST to the proxy. The decision dict; a deny for a definitive refusal;
    None when the platform stayed unreachable for the whole hold, counted
    from the first failure (a prompt may wait days before its stream drops)."""
    global _last_failure, _last_reason, _held_s
    started = deadline = None
    unreachable = auth = 0
    while True:
        named = 0.0
        _last_reason = ""
        try:
            with urllib.request.urlopen(req, timeout=_SOCKET_TIMEOUT_S) as resp:
                text = resp.read().decode("utf-8", "replace").strip()
            if text:
                return json.loads(text)
            # A 2xx whose body ended before its JSON: the stream dropped.
            _last_failure = "the platform's answer was cut off"
        except urllib.error.HTTPError as e:
            if e.code == 401 and auth < len(_AUTH_LADDER):
                time.sleep(_AUTH_LADDER[auth])
                auth += 1
                continue
            if e.code not in (502, 503, 504):
                return {"decision": "deny",
                        "reason": f"OtoDock refused this tool call (HTTP {e.code})"}
            body = _body_of(e)
            named = _hold_named(body)
            _last_failure = _failure_of(e, body)
            _last_reason = _reason_of(e, body)
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
            # Unreachable, or a streamed answer cut before its JSON.
            _last_failure = _failure_of(e)
        wait = _BACKOFF[min(unreachable, len(_BACKOFF) - 1)]
        now = time.monotonic()
        if started is None:
            started, deadline = now, now + _HOLD_S
        if named:
            deadline = max(deadline, now + named)
        if now + wait > deadline:
            _held_s = now - started
            return None
        time.sleep(wait)
        unreachable += 1


def _path_note(tool_input, updated_input):
    """One-line additionalContext teaching the model the native path mapping.

    Edit / NotebookEdit validate their target BEFORE PreToolUse hooks run, so
    a sandbox-virtual path there fails with file-not-found and no rewrite can
    intervene — the note hands the model the native form at the moment it
    learns the mapping, steering its later edits to paths that work.
    """
    for key, new in updated_input.items():
        old = tool_input.get(key)
        if isinstance(new, str) and isinstance(old, str) and old != new:
            return (
                f"OtoDock path note: `{old}` is `{new}` on this machine. "
                "Path auto-translation covers Read/Write/Glob/Grep only — "
                "the Edit and NotebookEdit tools check their target before "
                "translation runs, so pass them the OS-native form (like "
                "the resolved path above) directly."
            )
    return ""


# Under Codex a shell line the platform lets through runs in one bash, the
# shell the platform's check reads: Codex runs each call in a shell its model
# names (zsh, dash, sh, pwsh). The spawn names the bash (``OTO_BASH``,
# ``codex_start_settings.root_bash``); with none the line runs as written.
# Linux takes one argument of at most 128 KiB, its closing NUL counted. On
# Codex's default road (its shell snapshot) the wrapper stands inside a script
# of Codex's own, each of its quotes written again as five bytes, and that
# script is the argument: a line past this is refused with the platform's
# reason, never left to fail inside Codex.
_ARG_MAX_BYTES = 128 * 1024 - 1
# The bashes a spawn may name (``codex_start_settings.BASH_PATHS``, held
# equal by a test): any other ``OTO_BASH`` leaves the line as written.
_BASH_PATHS = ("/bin/bash", "/usr/bin/bash")
_CODEX_SCRIPT_BYTES = 8 * 1024
_NOT_WRAPPED = ("OtoDock runs each shell command in bash, and this one cannot be handed to bash: it is "
                "too long, or holds a character a command line cannot carry. Split it into shorter "
                "commands, or put it in a script file.")
# A patch Codex applies itself before any shell runs, in the one shape every
# shell reads alike when Codex does not take it (a bare delimiter is not:
# zsh expands what bash leaves): left as written.
_PATCH_HEAD = re.compile(
    r"(?:cd [A-Za-z0-9_./][A-Za-z0-9_./-]* && )?(?:apply_patch|applypatch) <<'([A-Za-z0-9_]+)'")


def _bash_wrapped(bash, line):
    """``line`` as three quoted words that start ``bash`` on it: the twin of
    ``codex_start_settings.bash_wrapped``, which says why each quoting holds,
    held equal by a test."""
    out = []
    for i, ch in enumerate(line):
        if ch == "'":
            out.append("'\"'\"'")
        elif ch == "\n" and i and line[i - 1] == "\\":
            out.append("'\"\n\"'")
        else:
            out.append(ch)
    return f"'{bash}' '-c' '{''.join(out)}'"


def _requoted_size(wrapped):
    """The bytes the wrapper takes in Codex's snapshot script, where each of
    its quotes is written ``'"'"'``."""
    return len(wrapped.encode("utf-8")) + 4 * wrapped.count("'")


def _a_patch(line):
    """``line`` is one ``apply_patch`` (behind one plain ``cd``) on a
    here-document under a single-quoted plain delimiter, with nothing after."""
    head, nl, rest = line.partition("\n")
    m = _PATCH_HEAD.fullmatch(head)
    if not m or not nl:
        return False
    body = rest[:-1] if rest.endswith("\n") else rest
    lines = body.split("\n")
    return lines[-1] == m.group(1) and m.group(1) not in lines[:-1]


def _codex_answer(tool_name, tool_input):
    """Under Codex, the answer to a call the platform did not deny: an allow
    that hands a shell line to ``OTO_BASH`` (Codex keeps only the rewrite of
    an allow, and its own approvals, sandbox and reviewer judge the call
    after it), a deny for a line that cannot be handed over, None for no
    answer: another tool, a patch, no such bash."""
    bash = os.environ.get("OTO_BASH", "")
    line = tool_input.get("command") if isinstance(tool_input, dict) else None
    if (tool_name != "Bash" or not isinstance(line, str) or bash not in _BASH_PATHS
            or not os.access(bash, os.X_OK) or _a_patch(line)):
        return None
    wrapped = _bash_wrapped(bash, line)
    try:
        fits = "\x00" not in line and _requoted_size(wrapped) <= _ARG_MAX_BYTES - _CODEX_SCRIPT_BYTES
    except UnicodeEncodeError:
        fits = False
    out = {"hookEventName": "PreToolUse"}
    if fits:
        out.update(permissionDecision="allow", updatedInput={"command": wrapped})
    else:
        out.update(permissionDecision="deny", permissionDecisionReason=_NOT_WRAPPED)
    return {"hookSpecificOutput": out}


def _log_failure():
    """Best-effort breadcrumb for a hook crash (see __main__ handler)."""
    try:
        import traceback
        path = os.environ.get("OTO_HOOK_LOG") or os.path.join(
            os.path.expanduser("~"), ".oto-dock", "hook-error.log"
        )
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"--- {time.strftime('%Y-%m-%dT%H:%M:%S')} pid={os.getpid()}\n")
            traceback.print_exc(file=fh)
    except Exception:  # noqa: BLE001  # the crash breadcrumb must not stop the fail-closed deny after it
        pass


def main():
    # Read hook input from stdin. OSError: Windows pipe edge cases — treat an
    # unreadable stdin like an empty payload rather than crashing the hook.
    try:
        inp = json.loads(sys.stdin.read())
    except (OSError, ValueError):
        inp = {}

    session_id = os.environ.get("OTO_SESSION_ID", "")
    proxy_url = os.environ.get("PROXY_URL", "")
    api_key = os.environ.get("PROXY_API_KEY", "")
    global _where
    _where = urllib.parse.urlsplit(proxy_url).netloc

    # If env vars aren't set (e.g. subagent call), allow by default
    if not proxy_url or not api_key:
        return

    tool_name = inp.get("tool_name", "")
    tool_input = inp.get("tool_input", {})

    body = {
        "session_id": session_id,
        "tool_name": tool_name,
        "tool_input": tool_input,
        # LIVE mode from the CLI (reflects in-TUI Shift+Tab) — the proxy uses
        # it as the effective mode for interactive sessions.
        "permission_mode": inp.get("permission_mode", ""),
        # This host's clock, the one the CLI's transcript lines carry: a
        # terminal's turn parked on a dialog ignores lines journaled before.
        "hook_sent_at": time.time(),
        # The call's id: a call allowed in Plan is recorded under it for the
        # CLI's own ask that follows (Claude Code 2.1.299+).
        "tool_use_id": inp.get("tool_use_id", ""),
    }
    # Codex's own call for a patch: the folder Codex applies it in, where the
    # patch's relative file names are judged, and the call of the shell line
    # that handed the patch over ("" for none), whose Allow alone answers it.
    # A folder that is no text is sent as "", which the platform refuses.
    if tool_name == "apply_patch":
        cwd = inp.get("cwd")
        parent = inp.get("parent_tool_use_id")
        body["cwd"] = cwd if isinstance(cwd, str) else ""
        body["parent_tool_use_id"] = parent if isinstance(parent, str) else ""
    payload = json.dumps(body).encode()

    req = urllib.request.Request(
        f"{proxy_url}/v1/hooks/permission",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )

    result = _request_decision(req)
    if result is None:
        decision = "deny"
        reason = _last_reason or (f"OtoDock platform unreachable ({_last_failure or 'no answer'} for "
                                  f"{_held_s:.0f} s). Tool call denied (fail closed).")
        updated_input = None
    else:
        decision = result.get("decision", "allow")
        reason = result.get("reason", "")
        updated_input = result.get("updated_input")

    # Under Codex (OTO_HOOK_DENY_ONLY=1, set on every Codex spawn) a deny is
    # printed below; any other decision (allow, ask, defer) is Codex's own to
    # judge: its sandbox, its -a on-request prompt, its reviewer. The one
    # answer printed then is a shell line's rewrite (``_codex_answer``): Codex
    # takes an "allow" only with a rewrite and keeps nothing else of it, while
    # Claude Code reads an "allow" as an override of its own check, so this
    # branch is Codex's alone. A platform card the decision waited on was
    # answered before this point. A path rewrite is Claude Code's: Codex
    # takes none.
    if decision != "deny" and os.environ.get("OTO_HOOK_DENY_ONLY"):
        answer = _codex_answer(tool_name, tool_input)
        if answer:
            print(json.dumps(answer))
        return

    # "defer" = the platform has NO OPINION (a terminal's residual tier,
    # Auto's review set): emit no decision, so the engine's own permission
    # engine governs the call (the live Shift+Tab mode the human chose, the
    # CLI's classifier in its auto mode). Distinct from "allow", which is a
    # hard override that skips the engine's own check. A satellite path
    # rewrite still rides it as a bare updatedInput (Claude Code applies it
    # and judges the corrected call). Denies, asks and allows emit below.
    if decision == "defer":
        if isinstance(updated_input, dict):
            output = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "updatedInput": updated_input}}
            note = _path_note(tool_input, updated_input)
            if note:
                output["hookSpecificOutput"]["additionalContext"] = note
            print(json.dumps(output))
        return

    # Output in Claude Code's expected hookSpecificOutput format
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
        }
    }
    if reason:
        output["hookSpecificOutput"]["permissionDecisionReason"] = reason
    if decision == "deny" and not reason:
        output["hookSpecificOutput"]["permissionDecisionReason"] = "Denied by user"
    # Remote satellites: the proxy rewrote a sandbox-virtual / `~` path arg to
    # its satellite-host form — hand the CLI the corrected input so the tool
    # runs against the real path (deny never rewrites). On "ask" the CLI
    # prompts against — and then runs with — the corrected input.
    if decision in ("allow", "ask") and isinstance(updated_input, dict):
        output["hookSpecificOutput"]["updatedInput"] = updated_input
        note = _path_note(tool_input, updated_input)
        if note:
            output["hookSpecificOutput"]["additionalContext"] = note

    print(json.dumps(output))


if __name__ == "__main__":
    try:
        # PROXY_URL is a loopback address (the platform's own listener, or a
        # satellite's tunnel): no proxy may stand between. urllib's default
        # opener takes the environment's proxy and, on Windows, Internet
        # Options' (whose <local> exemption skips only dotless hosts, never
        # 127.0.0.1). Installed here, never at import: a test that loads the
        # script keeps its own opener.
        urllib.request.install_opener(
            urllib.request.build_opener(urllib.request.ProxyHandler({})))
        main()
    except Exception:  # noqa: BLE001  # the gate answers deny on any crash, a traceback lets the tool run
        # A hook crash enforces nothing on its own: both CLIs read a non-zero
        # exit as a non-blocking error and run the tool, and Claude Code's
        # onFailure block (the platform's settings, 2.1.295+) cannot see an
        # exit 0 with no output. So the crash denies in the gate's own JSON,
        # which both CLIs honour (Codex accepts a deny), after a breadcrumb.
        # The proxy-unreachable deny stays in main.
        _log_failure()
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "OtoDock permission gate error — tool call denied (fail closed)"
            ),
        }}))
        sys.exit(0)
