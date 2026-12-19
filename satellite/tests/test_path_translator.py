"""Tests for satellite-side sandbox-path translation.

The proxy emits sandbox-style virtual paths in MCP env vars (the same paths
local-bwrap-sandboxed agents see). The satellite has no bwrap, so it
rewrites them to its own ``{agent_dir}/...`` paths before subprocess spawn.
The rule itself is the vendored agent-tree leaf (``_vendored/layout.py``,
``host_of_virtual`` / ``user_of``) and is tested from the proxy suite
(``proxy/tests/core/test_layout.py``); this file covers the three shapes the
satellite applies it to.
"""

from pathlib import Path

import pytest

from satellite.host import path_translator


@pytest.fixture
def agent_dir(tmp_path):
    """A throwaway satellite agent dir."""
    return tmp_path / "agents" / "my-agent"


# ---------------------------------------------------------------------------
# expand_session_id
# ---------------------------------------------------------------------------


def test_expand_session_id_replaces_token():
    val = "/users/alice/workspace/.screenshots/{session_id}"
    assert path_translator.expand_session_id(val, "abc-123") == "/users/alice/workspace/.screenshots/abc-123"


def test_expand_session_id_idempotent_when_no_token():
    val = "/users/alice/workspace"
    assert path_translator.expand_session_id(val, "abc-123") == "/users/alice/workspace"


# ---------------------------------------------------------------------------
# translate_env
# ---------------------------------------------------------------------------


def test_translate_env_full_round_trip(agent_dir):
    env = {
        "PROXY_URL": "http://100.64.5.10:8400",
        "PROXY_API_KEY": "session-token-xyz",
        "IMAGE_SAVE_DIR": "/users/alice/workspace",
        "SCREENSHOTS_SESSION": "/users/alice/workspace/.screenshots/{session_id}",
        "MY_CREDS": "/users/alice/.my_creds",
        "RANDOM_KEY": "no-path-here",
        "AN_INT": 42,
    }
    result = path_translator.translate_env(
        env, agent_dir=agent_dir, username="alice", session_id="sid-abc",
    )
    # Path values rewritten
    assert result["IMAGE_SAVE_DIR"] == f"{agent_dir}/users/alice/workspace"
    assert result["SCREENSHOTS_SESSION"] == f"{agent_dir}/users/alice/workspace/.screenshots/sid-abc"
    assert result["MY_CREDS"] == f"{agent_dir}/users/alice/.my_creds"
    # Non-path values unchanged
    assert result["PROXY_URL"] == "http://100.64.5.10:8400"
    assert result["PROXY_API_KEY"] == "session-token-xyz"
    assert result["RANDOM_KEY"] == "no-path-here"
    assert result["AN_INT"] == 42


def test_translate_env_does_not_mutate_input(agent_dir):
    env = {"IMAGE_SAVE_DIR": "/users/alice/workspace"}
    path_translator.translate_env(
        env, agent_dir=agent_dir, username="alice", session_id="sid",
    )
    assert env == {"IMAGE_SAVE_DIR": "/users/alice/workspace"}


def test_translate_env_agent_scoped(agent_dir):
    env = {
        "IMAGE_SAVE_DIR": "/workspace",
        "SCREENSHOTS": "/workspace/.screenshots/{session_id}",
    }
    result = path_translator.translate_env(
        env, agent_dir=agent_dir, username="", session_id="sid-1",
    )
    assert result["IMAGE_SAVE_DIR"] == f"{agent_dir}/workspace"
    assert result["SCREENSHOTS"] == f"{agent_dir}/workspace/.screenshots/sid-1"


# ---------------------------------------------------------------------------
# translate_env: multi-value (separator-joined sandbox-path lists)
# ---------------------------------------------------------------------------


def test_translate_env_multivalue_allowed_file_dirs(agent_dir):
    """ALLOWED_FILE_DIRS: split, translate each, rejoin."""
    env = {
        "ALLOWED_FILE_DIRS": "/users/alice:/workspace:/config",
    }
    result = path_translator.translate_env(
        env,
        agent_dir=agent_dir,
        username="alice",
        session_id="s",
        multi_value_envs={"ALLOWED_FILE_DIRS": ":"},
    )
    expected = (
        f"{agent_dir}/users/alice:{agent_dir}/workspace:{agent_dir}/config"
    )
    assert result["ALLOWED_FILE_DIRS"] == expected


def test_translate_env_multivalue_oto_allowed_roots(agent_dir):
    """OTO_ALLOWED_ROOTS uses the same splitter."""
    env = {
        "OTO_ALLOWED_ROOTS": "/users/alice:/workspace:/config",
    }
    result = path_translator.translate_env(
        env,
        agent_dir=agent_dir,
        username="alice",
        session_id="s",
        multi_value_envs={"OTO_ALLOWED_ROOTS": ":"},
    )
    expected = (
        f"{agent_dir}/users/alice:{agent_dir}/workspace:{agent_dir}/config"
    )
    assert result["OTO_ALLOWED_ROOTS"] == expected


def test_translate_env_multivalue_drops_empty_segments(agent_dir):
    """Empty segments (e.g. trailing separator) are dropped."""
    env = {"X": "/users/alice::/workspace"}
    result = path_translator.translate_env(
        env,
        agent_dir=agent_dir,
        username="alice",
        session_id="s",
        multi_value_envs={"X": ":"},
    )
    assert result["X"] == f"{agent_dir}/users/alice:{agent_dir}/workspace"


def test_translate_env_multivalue_custom_separator(agent_dir):
    env = {"PATHS_LIST": "/users/alice,/workspace,/config"}
    result = path_translator.translate_env(
        env,
        agent_dir=agent_dir,
        username="alice",
        session_id="s",
        multi_value_envs={"PATHS_LIST": ","},
    )
    assert (
        result["PATHS_LIST"]
        == f"{agent_dir}/users/alice,{agent_dir}/workspace,{agent_dir}/config"
    )


def test_translate_env_multivalue_pass_through_segment_unchanged(agent_dir):
    """Segments that don't match a sandbox prefix pass through unchanged."""
    env = {"X": "/users/alice:/some/random/abs/path"}
    result = path_translator.translate_env(
        env,
        agent_dir=agent_dir,
        username="alice",
        session_id="s",
        multi_value_envs={"X": ":"},
    )
    assert (
        result["X"] == f"{agent_dir}/users/alice:/some/random/abs/path"
    )


def test_translate_env_non_multi_with_colon_passes_through(agent_dir):
    """Env vars NOT listed in multi_value_envs that contain `:` aren't split."""
    env = {"PATH": "/usr/bin:/usr/local/bin"}
    result = path_translator.translate_env(
        env,
        agent_dir=agent_dir,
        username="alice",
        session_id="s",
        multi_value_envs={},
    )
    # PATH is treated as a single value; doesn't match any sandbox prefix → passes through.
    assert result["PATH"] == "/usr/bin:/usr/local/bin"


def test_translate_env_multivalue_with_session_id_token(agent_dir):
    """{session_id} expansion happens before split (idempotent across segments)."""
    env = {"X": "/users/alice/workspace/.screenshots/{session_id}:/workspace"}
    result = path_translator.translate_env(
        env,
        agent_dir=agent_dir,
        username="alice",
        session_id="sid-42",
        multi_value_envs={"X": ":"},
    )
    expected = (
        f"{agent_dir}/users/alice/workspace/.screenshots/sid-42:"
        f"{agent_dir}/workspace"
    )
    assert result["X"] == expected


def test_translate_env_multivalue_viewer_only_user_root(agent_dir):
    """Viewer's OTO_ALLOWED_ROOTS is just /users/{u}."""
    env = {"OTO_ALLOWED_ROOTS": "/users/viewer1"}
    result = path_translator.translate_env(
        env,
        agent_dir=agent_dir,
        username="viewer1",
        session_id="s",
        multi_value_envs={"OTO_ALLOWED_ROOTS": ":"},
    )
    assert result["OTO_ALLOWED_ROOTS"] == f"{agent_dir}/users/viewer1"


def test_translate_env_multivalue_agent_scoped(agent_dir):
    """Agent-scoped: only /workspace in the joined list."""
    env = {"OTO_ALLOWED_ROOTS": "/workspace"}
    result = path_translator.translate_env(
        env,
        agent_dir=agent_dir,
        username="",
        session_id="s",
        multi_value_envs={"OTO_ALLOWED_ROOTS": ":"},
    )
    assert result["OTO_ALLOWED_ROOTS"] == f"{agent_dir}/workspace"


def test_translate_env_multivalue_empty_value(agent_dir):
    """An empty multi-value env (no segments) stays empty."""
    env = {"X": ""}
    result = path_translator.translate_env(
        env,
        agent_dir=agent_dir,
        username="alice",
        session_id="s",
        multi_value_envs={"X": ":"},
    )
    assert result["X"] == ""


def test_translate_env_no_multi_value_arg_defaults_empty_dict(agent_dir):
    """Backwards-compat: omitting multi_value_envs treats all envs as single-value."""
    env = {"IMAGE_SAVE_DIR": "/users/alice/workspace"}
    result = path_translator.translate_env(
        env, agent_dir=agent_dir, username="alice", session_id="s",
    )
    assert result["IMAGE_SAVE_DIR"] == f"{agent_dir}/users/alice/workspace"


# ---------------------------------------------------------------------------
# translate_paths_in_text
# ---------------------------------------------------------------------------


def test_text_user_scoped_photo_path(agent_dir):
    """Sandbox-virtual photo path inside an injected attachment line is
    rewritten to satellite-absolute. This is the primary use case — the
    proxy ships `/users/{u}/workspace/uploads/photos/img.jpg` for chat-
    attached photos and the satellite must resolve it to a real path
    before the CLI subprocess tries to read it."""
    text = (
        "Hello\n\nThe user has attached 1 image(s). "
        "Read and analyze them using the Read tool:\n"
        "- /users/alice/workspace/uploads/photos/img_abc.jpg\n"
    )
    result = path_translator.translate_paths_in_text(
        text, agent_dir=agent_dir, username="alice",
    )
    assert (
        f"- {agent_dir}/users/alice/workspace/uploads/photos/img_abc.jpg"
        in result
    )
    # Plain text untouched
    assert "Hello" in result


def test_text_agent_scoped_workspace_path(agent_dir):
    """Agent-scoped sessions inject `/workspace/...` paths."""
    text = (
        "The user has attached 1 file(s):\n"
        "- /workspace/uploads/files/report.pdf (PDF document)\n"
    )
    result = path_translator.translate_paths_in_text(
        text, agent_dir=agent_dir, username="",
    )
    assert f"- {agent_dir}/workspace/uploads/files/report.pdf" in result


def test_text_multiple_paths(agent_dir):
    """Every sandbox-virtual path in the prompt is translated independently."""
    text = (
        "Read /users/alice/workspace/a.txt and "
        "/users/alice/workspace/b.txt then write to /workspace/out.md"
    )
    result = path_translator.translate_paths_in_text(
        text, agent_dir=agent_dir, username="alice",
    )
    assert f"{agent_dir}/users/alice/workspace/a.txt" in result
    assert f"{agent_dir}/users/alice/workspace/b.txt" in result
    assert f"{agent_dir}/workspace/out.md" in result


def test_text_url_with_users_segment_not_translated(agent_dir):
    """A URL containing `/users/...` must not be rewritten — the negative
    lookbehind on `[\\w./-]` excludes paths embedded after a domain."""
    text = "See https://github.com/users/alice/repo for details"
    result = path_translator.translate_paths_in_text(
        text, agent_dir=agent_dir, username="alice",
    )
    assert "https://github.com/users/alice/repo" in result


def test_text_no_paths_passes_through(agent_dir):
    """Strings without sandbox paths are returned unchanged."""
    text = "Just a regular chat message with no paths."
    result = path_translator.translate_paths_in_text(
        text, agent_dir=agent_dir, username="alice",
    )
    assert result == text


def test_text_empty_string(agent_dir):
    """Empty input returns empty (no regex search needed)."""
    result = path_translator.translate_paths_in_text(
        "", agent_dir=agent_dir, username="alice",
    )
    assert result == ""


def test_text_config_path_translated(agent_dir):
    """`/config/...` paths translate the same as `/users/...` and `/workspace/...`."""
    text = "Read /config/context/spec.md"
    result = path_translator.translate_paths_in_text(
        text, agent_dir=agent_dir, username="alice",
    )
    assert f"{agent_dir}/config/context/spec.md" in result


def test_text_claude_dir_path_translated(agent_dir):
    """`/.claude/...` paths translate to per-user (or workspace for agent-scoped)."""
    text = "Plan saved to /.claude/plans/myplan.md"
    result = path_translator.translate_paths_in_text(
        text, agent_dir=agent_dir, username="alice",
    )
    assert f"{agent_dir}/users/alice/.claude/plans/myplan.md" in result


def test_text_path_followed_by_punctuation(agent_dir):
    """Trailing punctuation (period, comma, parenthesis) breaks the path
    match cleanly so it doesn't get included in the translated path."""
    text = (
        "I read /users/alice/workspace/foo.txt, then wrote "
        "/users/alice/workspace/bar.md."
    )
    result = path_translator.translate_paths_in_text(
        text, agent_dir=agent_dir, username="alice",
    )
    # Period at end of first path — currently part of `foo.txt` (file ext)
    assert f"{agent_dir}/users/alice/workspace/foo.txt" in result
    # Comma terminates — `,` not in body chars, so `foo.txt` is the match
    # and the comma stays in the surrounding text.
    assert ", then wrote " in result
    assert f"{agent_dir}/users/alice/workspace/bar.md" in result


# ---------------------------------------------------------------------------
# translate_path / file_inside (one path, e.g. a recording a turn hands Codex)
# ---------------------------------------------------------------------------


def test_one_path_translated_as_the_text_would(agent_dir):
    """A paired computer's single path: the same rule as the text's."""
    virtual = "/users/alice/workspace/uploads/files/note.m4a"
    out = path_translator.translate_path(virtual, agent_dir=agent_dir, username="alice")
    assert out == f"{agent_dir}/users/alice/workspace/uploads/files/note.m4a"
    assert out == path_translator.translate_paths_in_text(virtual, agent_dir=agent_dir, username="alice")
    assert path_translator.translate_path(
        "/workspace/uploads/files/n.mp3", agent_dir=agent_dir, username="") == (
        f"{agent_dir}/workspace/uploads/files/n.mp3")
    assert path_translator.translate_path("/etc/passwd", agent_dir=agent_dir, username="alice") == "/etc/passwd"


def test_a_file_inside_the_folder_is_named_resolved(agent_dir):
    folder = agent_dir / "users" / "alice"
    (folder / "workspace" / "uploads" / "files").mkdir(parents=True)
    note = folder / "workspace" / "uploads" / "files" / "note.m4a"
    note.write_bytes(b"\0" * 16)
    assert path_translator.file_inside(str(note), folder) == note.resolve()
    via_dots = f"{folder}/workspace/uploads/../uploads/files/note.m4a"
    assert path_translator.file_inside(via_dots, folder) == note.resolve()


def test_a_path_outside_the_folder_is_refused(agent_dir, tmp_path):
    """Out by ``..``, by a link inside the folder that points out, or a
    sibling folder whose name begins the same: no file."""
    folder = agent_dir / "users" / "alice"
    (folder / "workspace").mkdir(parents=True)
    outside = tmp_path / "secret.wav"
    outside.write_bytes(b"\0" * 16)
    other = agent_dir / "users" / "alice2"
    other.mkdir(parents=True)
    (other / "n.wav").write_bytes(b"\0" * 16)
    (folder / "workspace" / "link.wav").symlink_to(outside)
    assert path_translator.file_inside(f"{folder}/../../../../secret.wav", folder) is None
    assert path_translator.file_inside(str(folder / "workspace" / "link.wav"), folder) is None
    assert path_translator.file_inside(str(outside), folder) is None
    assert path_translator.file_inside(str(other / "n.wav"), folder) is None


def test_a_missing_file_a_folder_or_a_relative_path_is_refused(agent_dir, monkeypatch):
    folder = agent_dir / "users" / "alice"
    (folder / "workspace").mkdir(parents=True)
    (folder / "workspace" / "n.wav").write_bytes(b"\0")
    assert path_translator.file_inside(str(folder / "workspace" / "gone.wav"), folder) is None
    assert path_translator.file_inside(str(folder / "workspace"), folder) is None
    assert path_translator.file_inside(f"{folder}/workspace/n\0.wav", folder) is None
    monkeypatch.chdir(folder)
    assert path_translator.file_inside("workspace/n.wav", folder) is None


def test_the_folder_is_compared_as_the_system_compares_names(agent_dir, monkeypatch):
    """The containment is ``auth_paths.is_path_under_root``'s: where the
    system folds case (Windows' ``normcase``, stood in for here), a folder
    named in another case holds the file."""
    from satellite.host import auth_paths
    folder = agent_dir / "users" / "alice"
    (folder / "workspace").mkdir(parents=True)
    note = folder / "workspace" / "n.wav"
    note.write_bytes(b"\0")
    monkeypatch.setattr(auth_paths.os.path, "normcase", str.lower)
    assert path_translator.file_inside(str(note), agent_dir / "USERS" / "Alice") == note.resolve()


# ---------------------------------------------------------------------------
# translate_satellite_to_virtual_in_text (REVERSE: in-tree satellite-host
# absolute → sandbox-virtual). Used by the HTTP tunnel on outgoing Docker-MCP
# request bodies so a proxy-hosted MCP (file-tools, camoufox) receives the
# sandbox-virtual form it understands. These lock the "file inside the agent
# folder, addressed by its real absolute path, must resolve on the FIRST try"
# behavior. Inputs use consistent case so the assertions are platform-stable
# (os.path.normcase only loosens matching on case-insensitive FS).
# ---------------------------------------------------------------------------


def test_sat_to_virtual_windows_forward_slash_in_tree():
    """The exact reported case: a Windows in-tree file passed as a
    forward-slash absolute path folds back to /users/<u>/workspace/..."""
    agents_dir = Path("C:/Users/alice/OtoDock/agents")
    body = (
        '{"path": "C:/Users/alice/OtoDock/agents/personal-assistant/'
        'users/bob/workspace/test-document.docx"}'
    )
    out = path_translator.translate_satellite_to_virtual_in_text(
        body, agents_dir=agents_dir,
    )
    assert out == '{"path": "/users/bob/workspace/test-document.docx"}'


def test_sat_to_virtual_windows_escaped_backslash_in_tree():
    """Same file with Windows escaped-backslash JSON separators (\\\\)."""
    agents_dir = Path("C:/Users/alice/OtoDock/agents")
    body = (
        '{"path": "C:\\\\Users\\\\alice\\\\OtoDock\\\\agents\\\\'
        'personal-assistant\\\\users\\\\bob\\\\workspace\\\\'
        'test-document.docx"}'
    )
    out = path_translator.translate_satellite_to_virtual_in_text(
        body, agents_dir=agents_dir,
    )
    assert out == '{"path": "/users/bob/workspace/test-document.docx"}'


def test_sat_to_virtual_workspace_subtree():
    """Agent-scoped /workspace files fold back too (not just /users)."""
    agents_dir = Path("C:/Users/alice/OtoDock/agents")
    body = '{"source": "C:/Users/alice/OtoDock/agents/pa/workspace/screenshots/x.png"}'
    out = path_translator.translate_satellite_to_virtual_in_text(
        body, agents_dir=agents_dir,
    )
    assert out == '{"source": "/workspace/screenshots/x.png"}'


def test_sat_to_virtual_outside_tree_passes_through():
    """A Desktop file OUTSIDE the agent tree is left unchanged — it takes the
    full-FS host-pull path on the proxy, not the agent-tree fold."""
    agents_dir = Path("C:/Users/alice/OtoDock/agents")
    body = '{"source": "C:/Users/alice/Desktop/logo.png"}'
    out = path_translator.translate_satellite_to_virtual_in_text(
        body, agents_dir=agents_dir,
    )
    assert out == body


def test_sat_to_virtual_posix_in_tree():
    """A POSIX (Linux/macOS) satellite folds its in-tree absolute back too."""
    agents_dir = Path("/home/alice/.oto-dock/agents")
    body = "Read /home/alice/.oto-dock/agents/pa/users/bob/workspace/a.txt please"
    out = path_translator.translate_satellite_to_virtual_in_text(
        body, agents_dir=agents_dir,
    )
    assert "/users/bob/workspace/a.txt" in out
    assert "/home/alice/.oto-dock/agents" not in out


def test_sat_to_virtual_empty_inputs():
    """Empty text or missing agents_dir is a no-op (defensive)."""
    agents_dir = Path("C:/Users/alice/OtoDock/agents")
    assert path_translator.translate_satellite_to_virtual_in_text(
        "", agents_dir=agents_dir,
    ) == ""


def test_sat_to_virtual_linear_on_long_unbroken_runs():
    """A long run with no break character is one match, never a rescan per
    ``/`` — the lazy-body + lookahead shape the scanner flagged as
    quadratic is gone, and the output is untouched."""
    import time
    agents_dir = Path("/home/alice/.oto-dock/agents")
    body = "/" + "/!" * 50_000
    t0 = time.perf_counter()
    out = path_translator.translate_satellite_to_virtual_in_text(
        body, agents_dir=agents_dir,
    )
    assert out == body
    assert time.perf_counter() - t0 < 2.0


@pytest.mark.parametrize("tail", [
    "", " next", ",", ";", ":", "'", '"', "`", ")", "(", "{", "}", "[", "]", "\n",
])
def test_sat_to_virtual_stops_at_every_break_char(tail):
    """The greedy body stops exactly where the lookahead used to: at each
    break character and at the end of input."""
    agents_dir = Path("/home/alice/.oto-dock/agents")
    body = f"/home/alice/.oto-dock/agents/pa/workspace/a.txt{tail}"
    out = path_translator.translate_satellite_to_virtual_in_text(
        body, agents_dir=agents_dir,
    )
    assert out == f"/workspace/a.txt{tail}"
