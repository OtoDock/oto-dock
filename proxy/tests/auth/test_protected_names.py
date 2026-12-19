"""The engine folders' names hold in any case: the disks of Windows and of
most Macs open a folder by any case of its name. The judge's answers for
paired computers of each family (``services/path_roles.py`` behind
``services/path_policy_v2.py``).

Run: cd proxy && venv/bin/pytest tests/auth/test_protected_names.py -v
"""

from __future__ import annotations

import re

import pytest

from core import placement
from core.layers.codex import session_text
from services import path_roles
from services.path_policy_v2 import PathPolicyContext, ResolveItem, resolve_path_batch
from services.path_roles import (
    command_references_protected_agent_config,
    command_references_protected_path,
    in_session_state_dir,
)

_HOMES = {"linux": "/home/dave", "darwin": "/Users/dave", "windows": "C:/Users/dave"}


def _ctx(os_name: str) -> PathPolicyContext:
    home = _HOMES[os_name]
    folder = "/OtoDock/agents" if os_name == "windows" else "/.oto-dock/agents"
    return PathPolicyContext(
        agent_slug="my-agent", role="manager", relative_anchor="/users/dave",
        placement=placement.PlacementCapabilities(
            kind=placement.KIND_USER_REMOTE, machine_id="m", home_dir=home, os=os_name,
            agents_dir=home + folder, allow_full_fs=True))


_PROTECTED = ["/users/dave/.claude/settings.json", "/users/dave/.codex/auth.json", "/users/dave/.codex/config.toml",
              "/workspace/.claude/mcp-config.json", "/knowledge/.codex/auth.json",
              "/users/dave/.claude/own/0f0f0f0f-aaaa-bbbb-cccc-0123456789ab/settings.json"]
_PROTECTED_WRITES = ["/users/dave/.claude/permission_gate.py", "/workspace/.codex", "/users/dave/.claude/dev-mods/a/b.js",
                     "/users/dave/.claude/json/__init__.py",
                     "/users/dave/.claude/own/0f0f0f0f-aaaa-bbbb-cccc-0123456789ab/dev-mods/a/b.js"]


@pytest.mark.parametrize("ctx", [_ctx("darwin"), _ctx("windows"), _ctx("linux")],
                         ids=["mac", "windows", "linux"])
@pytest.mark.parametrize("value, write", [(v, w) for v in _PROTECTED for w in (False, True)]
                         + [(v, True) for v in _PROTECTED_WRITES])
def test_a_protected_name_is_refused_in_any_case(ctx, value, write):
    head, rest = value[1:].split("/", 1)
    for text in (value, f"/{head}/{rest.upper()}", f"/{head}/{rest.title()}", value.replace(".c", ".C")):
        answer = resolve_path_batch(ctx, [ResolveItem(raw_path=text, write=write)])[0]
        assert not answer.allowed, text


@pytest.mark.parametrize("os_name", sorted(_HOMES))
@pytest.mark.parametrize("value, write", [
    ("/users/dave/.codex/conf\u0131g.toml", False), ("/users/dave/.codex/conf\u0131g.toml", True),
    ("/users/dave/.claude/perm\u0131ss\u0131on_gate.py", True), ("/users/dave/.claude/\u017fettings.json", False),
    ("/users/dave/.claude/own/0f0f0f0f-aaaa-bbbb-cccc-0123456789ab/sett\u0131ngs.json", False),
])
def test_a_letter_windows_folds_onto_another_is_that_letter(os_name, value, write):
    assert not resolve_path_batch(_ctx(os_name), [ResolveItem(raw_path=value, write=write)])[0].allowed


@pytest.mark.parametrize("ctx", [_ctx("darwin"), _ctx("windows")], ids=["mac", "windows"])
@pytest.mark.parametrize("value", ["/workspace/repo/.claude/settings.json", "/workspace/repo/.Codex/config.toml",
                                   "/users/dave/workspace/Claude/settings.json"])
def test_a_repositorys_own_folder_of_that_name_stays_open(ctx, value):
    assert resolve_path_batch(ctx, [ResolveItem(raw_path=value, write=True)])[0].allowed


@pytest.mark.parametrize("ctx", [_ctx("darwin"), _ctx("windows")], ids=["mac", "windows"])
def test_a_persons_home_is_not_the_agents_users_folder(ctx):
    """``/Users/<name>`` is the home of the computer's own user: what a person
    keeps there is theirs to open. A twin of a folder of the agent's tree is
    no place of the session."""
    home, tree = ctx.placement.home_dir, f"{ctx.placement.agents_dir}/my-agent"
    own = resolve_path_batch(ctx, [ResolveItem(raw_path=f"{home}/.claude/settings.json")])[0]
    assert own.allowed and own.access_path.lower() == f"{home}/.claude/settings.json".lower()
    for twin in ("Users/dave", "USERS/dave", "Workspace", "KNOWLEDGE"):
        for text in (f"{tree}/{twin}/.claude/settings.json", f"{tree}/{twin}/a.md"):
            answer = resolve_path_batch(ctx, [ResolveItem(raw_path=text)])[0]
            assert not answer.allowed and "OtoDock folder" in answer.error, text


@pytest.mark.parametrize("value", _PROTECTED)
def test_the_shells_raw_text_and_the_files_api_know_the_name_in_any_case(value):
    head, rest = value[1:].split("/", 1)
    for text in (value, f"/{head}/{rest.upper()}", f"/{head}/{rest.title()}"):
        assert command_references_protected_agent_config(f"cat {text}"), text
        assert in_session_state_dir(text.lstrip("/")), text
    assert not command_references_protected_agent_config("cat /Users/dave/.claude/settings.json")


@pytest.mark.parametrize("os_name", sorted(_HOMES))
def test_an_oauth_folders_name_holds_in_any_case(monkeypatch, os_name):
    from services.mcp import mcp_registry
    monkeypatch.setattr(mcp_registry, "get_protected_credentials_subpaths", lambda: frozenset({"some-tokens"}))
    for name in ("some-tokens", "Some-Tokens", "SOME-TOKENS"):
        answer = resolve_path_batch(_ctx(os_name), [ResolveItem(raw_path=f"/workspace/{name}/a.json")])[0]
        assert not answer.allowed and "OAuth" in answer.error, name
        assert command_references_protected_path(f"cat /workspace/{name}/a.json"), name
    assert not command_references_protected_path("cat /workspace/my-some-tokens/a.json")
    assert resolve_path_batch(_ctx(os_name), [ResolveItem(raw_path="/workspace/my-some-tokens/a.json")])[0].allowed


_HOME_ID = "0b0e6a52-2c55-4f43-9d0c-6f4b1d2a9e31"
# Below one scope root: the files the judge refuses to read, then near names it reads.
_STATE_FILES = (
    ".claude/settings.json", ".claude/mcp-config.json", f".claude/own/{_HOME_ID}/.credentials.json",
    ".codex/config.toml", ".codex/auth.json", f".codex/{_HOME_ID}.session.json", ".codex/cli-1.config.toml",
    f".codex/{_HOME_ID}.text-sha256", f".codex/own/{_HOME_ID}/auth.json", ".claude.json",
    ".claude/skills/a/SKILL.md", ".claude/projects/p/s.jsonl", ".claude/permission_gate.py",
    ".codex/hooks.json", ".codex/skills/a.md", f".claude/own/{_HOME_ID}/projects/p/s.jsonl",
    "repo/.claude/settings.json", "repo/.codex/auth.json", "notes.json",
    f".claude/own/{_HOME_ID}/settings.json", f".claude/own/{_HOME_ID}/.claude.json",
    f".codex/own/{_HOME_ID}/config.toml", f".codex/own/{_HOME_ID}/models.json",
    f".claude/own/{_HOME_ID}/skills/s/reference.md", f".claude/own/{_HOME_ID}/plans/p.md",
    f".codex/own/{_HOME_ID}/sessions/2026/r.jsonl",
    # The account record's backups, in a home and in the store a session
    # without a home runs from, and a near name.
    f".claude/own/{_HOME_ID}/.claude.json.backup", f".claude/own/{_HOME_ID}/backups/.claude.json.backup.1",
    ".claude/.claude.json.backup", ".claude/backups/.claude.json.backup.1", ".claude/backup-notes.md",
    # A home's own folder, which a read lists like any folder.
    f".claude/own/{_HOME_ID}", f".codex/own/{_HOME_ID}",
)
# Every suffix the judge's own pattern knows for a session's files and records.
_SESSION_SUFFIXES = tuple(re.sub(r"\\(.)", r"\1", alt) for alt in
                          session_text.SESSION_FILE_RE.pattern.rsplit("(", 1)[1].rstrip(")").split("|"))
_STATE_FILES += tuple(f".codex/cli-2{suffix}" for suffix in _SESSION_SUFFIXES)
# A home's direct file that no engine declares (its own history): the judge's alone.
_UNDECLARED_HOME_FILE = f".claude/own/{_HOME_ID}/history.jsonl"


def _engine_refuses(rules: list[str], path: str) -> bool:
    """The engine's reading of its ``Read(//...)`` rules: ``*`` and ``?``
    never cross a slash, ``[...]`` is one of its letters, a backslash makes
    the next letter plain, and a path is refused when it or any folder above
    it matches a rule."""
    parts = path.split("/")
    return any(_matches(rules, "/".join(parts[:end])) for end in range(2, len(parts) + 1))


def _matches(rules: list[str], path: str) -> bool:
    for rule in rules:
        assert rule.startswith("Read(//") and rule.endswith(")"), rule
        glob, pattern, i = rule[6:-1], "", 0
        while i < len(glob):
            letter = glob[i]
            if letter == "\\":
                pattern, i = pattern + re.escape(glob[i + 1]), i + 2
                continue
            special = {"*": "[^/]*", "?": "[^/]", "[": "[", "]": "]"}
            pattern += special.get(letter, re.escape(letter))
            i += 1
        if re.fullmatch(pattern, path):
            return True
    return False


_COMPUTER_ROOTS = ("workspace", "knowledge", "users/dave", "externals/phone/c-1", "externals/phone/_ephemeral/s-1")


@pytest.mark.parametrize("agent_root, roots", [
    ("", ("/workspace", "/knowledge", "/users/alice", "/caller", "/tmp")),
    ("/home/dave/.oto-dock/agents/my-agent", _COMPUTER_ROOTS),
    ("/Users/dave/.oto-dock/agents/my-agent/", _COMPUTER_ROOTS),
    ("C:\\Users\\dave\\OtoDock\\agents\\my agent [2]", _COMPUTER_ROOTS),
])
def test_the_engine_refuses_to_read_what_the_judge_refuses_in_a_sessions_state(agent_root, roots):
    """Below each scope root of the sandbox or of a computer's agent folder,
    an outside caller's included, the engine's own rules refuse to read
    exactly the files the path judge refuses, and a file below a home's
    folders stays readable. A home's name is one the platform makes (a UUID);
    a home's direct file that no engine declares, and a lookalike state
    folder outside these roots, are the judge's alone."""
    rules = path_roles.engine_read_denials(agent_root)
    folder = agent_root.replace("\\", "/").rstrip("/")
    seen_folder = f"/c{folder[2:]}" if folder[1:2] == ":" else folder
    for root in roots:
        for name in _STATE_FILES:
            judged = f"{folder}/{root}/{name}" if folder else f"{root}/{name}"
            seen = f"{seen_folder}/{root}/{name}" if folder else judged
            assert _engine_refuses(rules, seen) == path_roles.is_protected_agent_config_path(judged), judged
        judged = f"{folder}/{root}/{_UNDECLARED_HOME_FILE}" if folder else f"{root}/{_UNDECLARED_HOME_FILE}"
        assert path_roles.is_protected_agent_config_path(judged)
        assert not _engine_refuses(rules, f"{seen_folder}/{root}/{_UNDECLARED_HOME_FILE}" if folder else judged)


@pytest.mark.parametrize("state", [".claude", ".codex"])
def test_a_homes_own_folder_is_answered_in_every_place(state):
    """The guard answers for a home's own folder: a read of it is not the
    guard's (its files are), a write is, and a Read or a Glob on it gets an
    answer in every place."""
    from auth import path_policy
    from tests.auth.test_floor_corpus import _matrix
    home = f"/users/alice/{state}/own/{_HOME_ID}"
    assert path_roles.is_protected_agent_config_path(home) is False
    assert path_roles.is_protected_agent_config_path(home, writing=True) is True
    for name, ctx in _matrix().items():
        for tool, tool_input in (("Read", {"file_path": home}), ("Glob", {"pattern": "*", "path": home}),
                                 ("Glob", {"pattern": f"{home}/*"})):
            assert path_policy.check_tool_access(tool, tool_input, ctx) is not None, (name, tool, tool_input)


@pytest.mark.parametrize("root", ["/users/alice", "/workspace", "/tmp"])
def test_the_account_records_backups_are_the_sessions_in_a_home_and_in_the_store(root):
    """The engine keeps a backup beside the account record and a folder of
    them: both are the session's, read and written by nobody else, in a
    home and in the store a session without a home runs from."""
    for name in (f".claude/own/{_HOME_ID}/.claude.json.backup", f".claude/own/{_HOME_ID}/backups/.claude.json.backup.1",
                 ".claude/.claude.json.backup", ".claude/backups/.claude.json.backup.1"):
        for writing in (False, True):
            assert path_roles.is_protected_agent_config_path(f"{root}/{name}", writing=writing), (name, writing)
    assert not path_roles.is_protected_agent_config_path(f"{root}/.claude/backup-notes.md")
    assert not path_roles.is_protected_agent_config_path("/workspace/repo/.claude/backups/a")
