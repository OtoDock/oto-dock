"""Integration tests for the un-short-circuit of
``check_tool_access`` and the per-tool target revocation check.

These verify the wiring between ``auth.path_policy.check_tool_access``
and ``services.path_policy_v2.resolve_path_for_session``: native tools
(Read / Edit / Glob) on remote sessions now go through the same path
policy as MCP tool args.
"""

import sys
from unittest.mock import patch

import pytest

from tests._paths import PROXY_DIR as _PROXY_DIR

if str(_PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(_PROXY_DIR))

from auth.path_policy import SecurityContext, _patch_files, check_tool_access
from core import placement
from services.path_policy_v2 import check_target_still_valid

# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

def _user_remote_ctx(
    *,
    allow_full_fs: bool = False,
    home_dir: str = "/home/dave",
    target_agents_dir: str = "/home/dave/.oto-dock/agents",
    machine_id: str = "machine-abc",
    agent: str = "my-agent",
    role: str = "manager",
) -> SecurityContext:
    return SecurityContext(
        role=role,
        username="dave",
        agent=agent,
        is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, label="MacBook Pro", agents_dir=target_agents_dir, machine_id=machine_id, home_dir=home_dir, allow_full_fs=allow_full_fs),
        )


def _user_remote_ctx_windows(
    *,
    allow_full_fs: bool = False,
    role: str = "manager",
    agent: str = "my-agent",
) -> SecurityContext:
    """Windows satellite ctx — agents_dir/home are drive-rooted so
    ``_infer_target_os`` resolves ``target_os == "windows"`` and the
    Windows-only native-tools nudge is exercised."""
    return SecurityContext(
        role=role,
        username="dave",
        agent=agent,
        is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, label="Windows laptop", agents_dir="C:/Users/frank/OtoDock/agents", machine_id="machine-win", home_dir="C:/Users/frank", allow_full_fs=allow_full_fs),
        )


def _admin_remote_ctx(
    *,
    allow_full_fs: bool = True,
    role: str = "admin",
) -> SecurityContext:
    return SecurityContext(
        role=role,
        username="dave",
        agent="ops-bot",
        is_admin_agent=True,
        placement=placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE, label="ops-vm", agents_dir="/home/svc/.oto-dock/agents", machine_id="machine-xyz", home_dir="/home/svc", allow_full_fs=allow_full_fs),
        )


def _local_ctx() -> SecurityContext:
    return SecurityContext(role="manager", username="dave", agent="my-agent", is_admin_agent=False,
                           placement=placement.PlacementCapabilities(kind=placement.KIND_LOCAL))


# ---------------------------------------------------------------------------
# check_tool_access delegates to path_policy_v2 on remote
# ---------------------------------------------------------------------------

class TestCheckToolAccessRemoteDelegation:
    def test_home_path_allowed_user_remote(self):
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access(
            "Read", {"file_path": "/home/dave/Desktop/foo.png"}, ctx,
        )
        assert decision.allowed

    def test_etc_rejected_home_only(self):
        ctx = _user_remote_ctx(allow_full_fs=False)
        decision, _ = check_tool_access(
            "Read", {"file_path": "/etc/hosts"}, ctx,
        )
        assert not decision.allowed
        assert "home" in decision.reason.lower()

    def test_etc_allowed_with_full_fs(self):
        ctx = _user_remote_ctx(allow_full_fs=True)
        decision, _ = check_tool_access(
            "Read", {"file_path": "/etc/hosts"}, ctx,
        )
        assert decision.allowed

    def test_admin_remote_system_path_allowed(self):
        # The early-return for is_admin_agent + admin role is REACHED
        # BEFORE the remote branch, so let's pick a manager on
        # admin_remote to exercise the new branch.
        ctx = _admin_remote_ctx(role="manager")
        # is_admin_agent stays True, but role!=admin → falls through
        # to remote branch.
        decision, _ = check_tool_access(
            "Read", {"file_path": "/var/log/syslog"}, ctx,
        )
        assert decision.allowed

    def test_admin_remote_no_full_fs_rejects_etc(self):
        ctx = _admin_remote_ctx(allow_full_fs=False, role="manager")
        decision, _ = check_tool_access(
            "Read", {"file_path": "/etc/sudoers"}, ctx,
        )
        assert not decision.allowed

    def test_empty_path_allows(self):
        # Empty path = tool will error naturally on its own; we don't
        # reject upstream.
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access("Read", {"file_path": ""}, ctx)
        assert decision.allowed

    def test_bash_on_remote_skipped(self):
        # Bash has its own checks earlier in check_tool_access; the
        # remote branch shouldn't second-guess.
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access(
            "Bash", {"command": "ls /home/dave"}, ctx,
        )
        # Bash's own check is what matters here — the test asserts the
        # remote branch didn't reject simply for being remote.
        # (Bash check may pass or deny based on its own rules; we just
        # verify the remote branch doesn't crash.)
        assert decision is not None

    def test_mcp_tool_on_remote_allowed(self):
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access(
            "mcp__display__display_images", {"images": []}, ctx,
        )
        assert decision.allowed

    def test_sandbox_virtual_inside_tree_still_rbac_checked(self):
        # Viewer asking to WRITE workspace should still be denied — the
        # role-based RBAC still applies inside the synced tree.
        ctx = _user_remote_ctx(role="viewer")
        decision, _ = check_tool_access(
            "Write",
            {"file_path": "/workspace/foo.md"},
            ctx,
        )
        # Viewer cannot write to /workspace/
        assert not decision.allowed

    def test_sandbox_virtual_workspace_read_allowed_viewer(self):
        ctx = _user_remote_ctx(role="viewer")
        decision, _ = check_tool_access(
            "Read",
            {"file_path": "/workspace/foo.md"},
            ctx,
        )
        # Viewer can read /workspace/
        assert decision.allowed

    def test_satellite_absolute_inside_synced_tree_uses_sandbox_rbac(self):
        # The LLM passes the satellite-host equivalent of /users/dave/...
        # The translator brings it back to sandbox-virtual; role-based
        # RBAC then applies.
        ctx = _user_remote_ctx(role="viewer")
        absolute = (
            "/home/dave/.oto-dock/agents/my-agent/"
            "users/dave/workspace/foo.md"
        )
        decision, _ = check_tool_access(
            "Read", {"file_path": absolute}, ctx,
        )
        # Viewer can read their own user dir
        assert decision.allowed


# ---------------------------------------------------------------------------
# Windows satellite — host paths pass through untouched (regression: the old
# deny-nudge fired on EVERY in-tree path, looping plan-mode writes with an
# unsatisfiable "use C:/x instead of C:/x" message). Sandbox-virtual paths are
# now REWRITTEN (updated_input) instead of denied — see
# TestNativeToolPathRewrite below.
# ---------------------------------------------------------------------------

class TestWindowsNativeToolsNudge:
    def test_host_plan_write_backslash_allowed(self):
        # Plan-mode plan file, satellite-host path with BACKSLASHES (the
        # form the CLI actually passes on Windows). Must be allowed.
        ctx = _user_remote_ctx_windows()
        path = (
            "C:\\Users\\frank\\OtoDock\\agents\\my-agent\\"
            "users\\dave\\.claude\\plans\\humming-weaving-gosling.md"
        )
        decision, _ = check_tool_access("Write", {"file_path": path}, ctx)
        assert decision.allowed, decision.reason

    def test_host_plan_write_forwardslash_allowed(self):
        ctx = _user_remote_ctx_windows()
        path = (
            "C:/Users/frank/OtoDock/agents/my-agent/"
            "users/dave/.claude/plans/humming-weaving-gosling.md"
        )
        decision, _ = check_tool_access("Write", {"file_path": path}, ctx)
        assert decision.allowed, decision.reason

    def test_host_workspace_write_allowed(self):
        # General in-tree host write (not just plans) is allowed on Windows.
        ctx = _user_remote_ctx_windows()
        path = "C:/Users/frank/OtoDock/agents/my-agent/workspace/out.txt"
        decision, _ = check_tool_access("Write", {"file_path": path}, ctx)
        assert decision.allowed, decision.reason

    def test_sandbox_virtual_rewritten_not_denied(self):
        # A sandbox-virtual path on Windows used to deny with an OS-native
        # steer (it would silently miswrite to a drive-rooted C:\users\...).
        # Now it's ALLOWED with the input rewritten to the satellite-host
        # form — the hook returns it as PreToolUse updatedInput.
        ctx = _user_remote_ctx_windows()
        decision, _ = check_tool_access(
            "Write",
            {"file_path": "/users/dave/.claude/plans/x.md", "content": "p"},
            ctx,
        )
        assert decision.allowed, decision.reason
        assert decision.updated_input == {
            "file_path": (
                "C:/Users/frank/OtoDock/agents/my-agent/"
                "users/dave/.claude/plans/x.md"
            ),
            "content": "p",
        }

    def test_host_write_viewer_still_rbac_denied(self):
        # Removing the spurious nudge must not bypass RBAC: a viewer writing
        # to /workspace/ (host form) is still denied by role policy.
        ctx = _user_remote_ctx_windows(role="viewer")
        path = "C:/Users/frank/OtoDock/agents/my-agent/workspace/out.txt"
        decision, _ = check_tool_access("Write", {"file_path": path}, ctx)
        assert not decision.allowed


# ---------------------------------------------------------------------------
# Native-tool path rewrite (sandbox-virtual / ~ → satellite-host) — the
# permission hook returns PathDecision.updated_input as PreToolUse
# updatedInput so the tool executes against the real path on the satellite.
# ---------------------------------------------------------------------------

class TestNativeToolPathRewrite:
    def test_workspace_read_rewritten_linux(self):
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access(
            "Read", {"file_path": "/workspace/notes.md"}, ctx,
        )
        assert decision.allowed, decision.reason
        assert decision.updated_input == {
            "file_path": "/home/dave/.oto-dock/agents/my-agent/workspace/notes.md",
        }

    def test_knowledge_read_rewritten(self):
        # Unmapped, `Read /knowledge/memory/dev-environment.md` ENOENT'd on a
        # Linux satellite and the agent had to guess the OS-native tree. Now
        # the input is rewritten to the synced path.
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access(
            "Read", {"file_path": "/knowledge/memory/dev-environment.md"}, ctx,
        )
        assert decision.allowed, decision.reason
        assert decision.updated_input == {
            "file_path": (
                "/home/dave/.oto-dock/agents/my-agent/"
                "knowledge/memory/dev-environment.md"
            ),
        }

    def test_other_input_keys_preserved(self):
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access(
            "Read",
            {"file_path": "/workspace/big.log", "offset": 100, "limit": 50},
            ctx,
        )
        assert decision.allowed
        assert decision.updated_input == {
            "file_path": "/home/dave/.oto-dock/agents/my-agent/workspace/big.log",
            "offset": 100,
            "limit": 50,
        }

    def test_glob_path_key_rewritten(self):
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access(
            "Glob", {"pattern": "**/*.md", "path": "/workspace/docs"}, ctx,
        )
        assert decision.allowed
        assert decision.updated_input == {
            "pattern": "**/*.md",
            "path": "/home/dave/.oto-dock/agents/my-agent/workspace/docs",
        }

    def test_tilde_expanded_for_file_tools(self):
        # `~` is shell syntax the native file tools don't expand — the
        # rewrite hands them the real home-rooted path.
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access(
            "Read", {"file_path": "~/Desktop/shot.png"}, ctx,
        )
        assert decision.allowed, decision.reason
        assert decision.updated_input == {
            "file_path": "/home/dave/Desktop/shot.png",
        }

    def test_satellite_host_path_not_rewritten(self):
        # An already-native path passes through untouched — no gratuitous
        # updatedInput echoes.
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access(
            "Read", {"file_path": "/home/dave/Desktop/foo.png"}, ctx,
        )
        assert decision.allowed
        assert decision.updated_input is None

    def test_denied_paths_carry_no_rewrite(self):
        # RBAC deny still wins — a viewer writing /knowledge gets a deny
        # with no updated_input attached.
        ctx = _user_remote_ctx(role="viewer")
        decision, _ = check_tool_access(
            "Write", {"file_path": "/knowledge/notes.md", "content": "x"}, ctx,
        )
        assert not decision.allowed
        assert decision.updated_input is None

    def test_notebook_path_policed_and_rewritten(self):
        # NotebookEdit names its path arg `notebook_path` — it now gets the
        # same remote policy + rewrite as Write/Edit.
        ctx = _user_remote_ctx()
        decision, _ = check_tool_access(
            "NotebookEdit",
            {"notebook_path": "/workspace/nb.ipynb", "new_source": "x"},
            ctx,
        )
        assert decision.allowed, decision.reason
        assert decision.updated_input == {
            "notebook_path": "/home/dave/.oto-dock/agents/my-agent/workspace/nb.ipynb",
            "new_source": "x",
        }

    def test_notebook_write_viewer_denied(self):
        ctx = _user_remote_ctx(role="viewer")
        decision, _ = check_tool_access(
            "NotebookEdit",
            {"notebook_path": "/workspace/nb.ipynb", "new_source": "x"},
            ctx,
        )
        assert not decision.allowed

    def test_local_sessions_never_rewrite(self):
        # Local sandbox mounts the virtual roots for real — the input must
        # pass through untouched.
        ctx = SecurityContext(
            role="manager", username="dave", agent="my-agent",
            is_admin_agent=False,
        )
        decision, _ = check_tool_access(
            "Read", {"file_path": "/workspace/notes.md"}, ctx,
        )
        assert decision.allowed
        assert decision.updated_input is None


# ---------------------------------------------------------------------------
# Per-tool target revocation
# ---------------------------------------------------------------------------

class TestCheckTargetStillValid:
    def test_local_session_short_circuits(self):
        ctx = SecurityContext(
            role="manager", username="alice", agent="a", is_admin_agent=False,
        )
        # No DB access needed; local always valid.
        assert check_target_still_valid(ctx) == ""

    def test_remote_no_machine_id_short_circuits(self):
        # A session with target_kind set but no machine_id field
        # (transition state). Treat as valid to avoid false positives.
        ctx = SecurityContext(
            role="manager", username="a", agent="b", is_admin_agent=False,
            placement=placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id=""),
            )
        assert check_target_still_valid(ctx) == ""

    def test_remote_machine_exists_valid(self):
        ctx = _user_remote_ctx()
        with patch(
            "storage.remote_store.get_remote_machine",
            return_value={"id": "machine-abc", "name": "MacBook"},
        ):
            assert check_target_still_valid(ctx) == ""

    def test_remote_machine_missing_revoked(self):
        ctx = _user_remote_ctx()
        with patch(
            "storage.remote_store.get_remote_machine",
            return_value=None,
        ):
            reason = check_target_still_valid(ctx)
            assert reason
            assert "unpaired" in reason.lower() or "remote" in reason.lower()


class TestRemoteBashHonorsPolicy:
    """Remote Bash path args route through path_policy_v2 (home /
    full-FS for satellite-host, RBAC for in-tree) — NOT the proxy-local
    agent-tree check. So ``cat ~/Desktop/x`` behaves like ``Read ~/Desktop/x``.
    """

    def _bash(self, ctx, command):
        return check_tool_access("Bash", {"command": command}, ctx)[0]

    def test_home_path_allowed_when_full_fs_off(self):
        ctx = _user_remote_ctx(allow_full_fs=False)  # home=/home/dave
        assert self._bash(ctx, "cat /home/dave/Desktop/notes.txt").allowed

    def test_outside_home_denied_when_full_fs_off(self):
        ctx = _user_remote_ctx(allow_full_fs=False)
        d = self._bash(ctx, "cat /etc/passwd")
        assert not d.allowed
        assert "home" in d.reason.lower() or "full" in d.reason.lower()

    def test_outside_home_allowed_when_full_fs_on(self):
        ctx = _user_remote_ctx(allow_full_fs=True)
        assert self._bash(ctx, "cat /etc/passwd").allowed

    def test_workspace_path_allowed(self):
        ctx = _user_remote_ctx(allow_full_fs=False)
        assert self._bash(ctx, "cat /workspace/report.txt").allowed

    def test_windows_desktop_allowed_when_full_fs_off(self):
        # The exact bug from the user's log: C:/Users/frank/Desktop under home.
        ctx = _user_remote_ctx_windows(allow_full_fs=False)
        assert self._bash(
            ctx, 'cat "C:/Users/frank/Desktop/test-document.docx"',
        ).allowed

    def test_windows_outside_home_denied_when_full_fs_off(self):
        ctx = _user_remote_ctx_windows(allow_full_fs=False)
        assert not self._bash(
            ctx, "cat C:/Windows/System32/drivers/etc/hosts",
        ).allowed

    def test_write_redirect_outside_home_denied_when_full_fs_off(self):
        ctx = _user_remote_ctx(allow_full_fs=False)
        assert not self._bash(ctx, "echo hi > /etc/evil.conf").allowed

    def test_viewer_rbac_still_enforced_in_tree(self):
        # In-tree paths keep per-role RBAC even on remote: a viewer can't
        # write /knowledge (owner-only).
        ctx = _user_remote_ctx(allow_full_fs=False, role="viewer")
        assert not self._bash(
            ctx, "cp /workspace/a.txt /knowledge/b.txt",
        ).allowed


class TestLiveAllowFullFsRefresh:
    """Flipping allow_full_fs refreshes the cached SecurityContext of
    live sessions on that machine (frozen dataclass → dataclasses.replace)."""

    def test_refresh_updates_only_matching_machine(self):
        from core.session import session_state
        on_machine = _user_remote_ctx(allow_full_fs=False, machine_id="m-live")
        other_machine = _user_remote_ctx(allow_full_fs=False, machine_id="m-other")
        session_state.set_session_security("sess-live", on_machine)
        session_state.set_session_security("sess-other", other_machine)
        try:
            n = session_state.refresh_target_allow_full_fs("m-live", True)
            assert n == 1
            assert session_state.get_session_security("sess-live").placement.allow_full_fs is True
            # Untouched: different machine.
            assert session_state.get_session_security("sess-other").placement.allow_full_fs is False
            # Idempotent: re-applying the same value updates nothing.
            assert session_state.refresh_target_allow_full_fs("m-live", True) == 0
        finally:
            session_state._session_security.pop("sess-live", None)
            session_state._session_security.pop("sess-other", None)


# ---------------------------------------------------------------------------
# Codex apply_patch on a satellite: the paths resolve like Write/Edit's
# ---------------------------------------------------------------------------

TREE = "/home/dave/.oto-dock/agents/my-agent"


def _patch(*files: tuple[str, str]) -> str:
    lines = ["*** Begin Patch"]
    for kind, path in files:
        lines.append(f"*** {kind}: {path}")
        lines.append("+x" if kind == "Add File" else "@@\n-x\n+y")
    lines.append("*** End Patch")
    return "\n".join(lines)


class TestRemoteApplyPatch:
    def _d(self, ctx, text):
        return check_tool_access("apply_patch", {"command": text}, ctx)[0]

    def test_satellite_host_path_in_tree_takes_rbac(self):
        # The reported case: an absolute host path inside the agent's own
        # workspace was denied because the local resolver never matched it.
        ctx = _user_remote_ctx()
        assert self._d(ctx, _patch(("Add File", f"{TREE}/users/dave/workspace/x.md"))).allowed
        assert self._d(ctx, _patch(("Add File", f"{TREE}/workspace/x.md"))).allowed
        viewer = _user_remote_ctx(role="viewer")
        d = self._d(viewer, _patch(("Add File", f"{TREE}/knowledge/x.md")))
        assert not d.allowed
        assert "knowledge/x.md" in d.reason and "OS user's home" in d.reason

    def test_home_band_and_full_fs(self):
        home_only = _user_remote_ctx(allow_full_fs=False)
        assert self._d(home_only, _patch(("Add File", "/home/dave/notes/x.md"))).allowed
        d = self._d(home_only, _patch(("Add File", "/etc/x.md")))
        assert not d.allowed and "/etc/x.md" in d.reason and "home" in d.reason
        assert self._d(_user_remote_ctx(allow_full_fs=True),
                       _patch(("Add File", "/etc/x.md"))).allowed

    def test_virtual_and_tilde_forms_are_denied_with_the_host_path(self):
        # The patch text cannot be rewritten, so the deny names the path
        # Codex must use instead.
        ctx = _user_remote_ctx()
        d = self._d(ctx, _patch(("Add File", "/workspace/x.md")))
        assert not d.allowed and f"state the path as {TREE}/workspace/x.md" in d.reason
        d = self._d(ctx, _patch(("Add File", "~/x.md")))
        assert not d.allowed and "state the path as /home/dave/x.md" in d.reason

    def test_relative_paths_anchor_at_the_session_root(self):
        ctx = _user_remote_ctx()
        assert self._d(ctx, _patch(("Add File", "workspace/x.md"))).allowed
        d = self._d(ctx, _patch(("Add File", "../bob/x.md")))
        assert not d.allowed and "absolute path" in d.reason

    def test_a_relative_name_is_judged_in_the_folder_codexs_call_names(self):
        ctx = _user_remote_ctx(role="editor")

        def d(path, cwd, kind="Add File"):
            return check_tool_access("apply_patch", {"command": _patch((kind, path))}, ctx, cwd=cwd)[0]
        assert d("workspace/x.md", f"{TREE}/users/dave").allowed
        refused = d("workspace/x.md", f"{TREE}/users/bob")
        assert not refused.allowed and f"{TREE}/users/bob/workspace/x.md" in refused.reason
        refused = d("settings.json", f"{TREE}/users/dave/.claude", "Update File")
        assert not refused.allowed and "protected" in refused.reason
        refused = d("x.conf", "/etc")
        assert not refused.allowed and "home" in refused.reason
        # An absolute name is the name it is, whatever the folder.
        assert d(f"{TREE}/users/dave/workspace/x.md", f"{TREE}/users/bob").allowed
        assert not d("/etc/x.conf", f"{TREE}/users/dave").allowed
        # A '..' behind the folder is refused: the computer walks it, not the text.
        assert not d("../../bob/workspace/x.md", f"{TREE}/users/dave/workspace").allowed
        # A relative folder is judged as the relative name it makes.
        assert d("x.md", "workspace").allowed
        assert not d("x.md", "../bob").allowed

    def test_a_relative_name_is_judged_in_the_folder_on_windows(self):
        ctx = _user_remote_ctx_windows(role="editor")
        tree = "C:\\Users\\frank\\OtoDock\\agents\\my-agent\\users\\dave"

        def d(path, cwd, kind="Add File"):
            return check_tool_access("apply_patch", {"command": _patch((kind, path))}, ctx, cwd=cwd)[0]
        assert d("workspace\\x.md", tree).allowed
        refused = d("settings.json", tree + "\\.claude", "Update File")
        assert not refused.allowed and "protected" in refused.reason
        refused = d("workspace\\x.md", tree.replace("dave", "bob"))
        assert not refused.allowed

    # Codex does not expand '~' in a patch's file name: behind a folder the
    # file lands in a folder named '~' there, so that is the path judged.
    @staticmethod
    def _tilde(ctx, path, cwd):
        return check_tool_access("apply_patch", {"command": _patch(("Add File", path))}, ctx, cwd=cwd)[0]

    def test_on_the_platforms_sandbox_a_tilde_name_is_joined_to_the_folder(self):
        ctx = _local_ctx()
        assert self._tilde(ctx, "~/x.md", "/users/dave/workspace").allowed
        refused = self._tilde(ctx, "~/x.md", "/users/bob/workspace")
        assert not refused.allowed and "/users/bob/workspace/~/x.md" in refused.reason
        # With no folder named, a '~' name is the home's, as before.
        assert self._tilde(ctx, "~/x.md", None).allowed

    def test_on_a_paired_computer_a_tilde_name_is_joined_to_the_folder(self):
        ctx = _user_remote_ctx(role="editor")
        assert self._tilde(ctx, "~/x.md", f"{TREE}/users/dave/workspace").allowed
        refused = self._tilde(ctx, "~/x.md", f"{TREE}/users/bob/workspace")
        assert not refused.allowed and f"{TREE}/users/bob/workspace/~/x.md" in refused.reason
        assert not self._tilde(ctx, "~/x.md", None).allowed

    def test_on_windows_a_tilde_name_is_joined_to_the_folder(self):
        ctx = _user_remote_ctx_windows(role="editor")
        tree = "C:\\Users\\frank\\OtoDock\\agents\\my-agent\\users\\dave"
        assert self._tilde(ctx, "~\\x.md", tree + "\\workspace").allowed
        assert not self._tilde(ctx, "~\\x.md", tree.replace("dave", "bob") + "\\workspace").allowed

    @pytest.mark.parametrize("cwd", ["", "/home/dave\x00/x"])
    def test_a_folder_that_cannot_be_read_is_refused(self, cwd):
        for ctx in (_user_remote_ctx(), _admin_remote_ctx(), _local_ctx()):
            for path in ("workspace/x.md", f"{TREE}/users/dave/workspace/x.md"):
                d = check_tool_access("apply_patch", {"command": _patch(("Add File", path))}, ctx, cwd=cwd)[0]
                assert not d.allowed and "folder" in d.reason

    def test_on_the_platforms_sandbox_a_relative_name_is_judged_in_the_folder(self):
        ctx = _local_ctx()

        def d(path, cwd, kind="Add File"):
            return check_tool_access("apply_patch", {"command": _patch((kind, path))}, ctx, cwd=cwd)[0]
        assert d("workspace/x.md", "/users/dave").allowed
        assert not d("workspace/x.md", "/users/bob").allowed
        refused = d("settings.json", "/users/dave/.claude", "Update File")
        assert not refused.allowed and "protected" in refused.reason
        assert d("/users/dave/workspace/x.md", "/users/bob").allowed

    def test_update_needs_read_and_write(self):
        ctx = _user_remote_ctx()
        d = self._d(ctx, _patch(("Update File", f"{TREE}/users/dave/.codex/config.toml")))
        assert not d.allowed and "protected" in d.reason
        assert self._d(ctx, _patch(("Update File", f"{TREE}/users/dave/workspace/x.md"))).allowed

    def test_every_file_of_the_patch_is_checked(self):
        ctx = _user_remote_ctx()
        d = self._d(ctx, _patch(("Add File", f"{TREE}/users/dave/workspace/a.md"),
                                ("Add File", "/etc/b.md")))
        assert not d.allowed and "/etc/b.md" in d.reason

    def test_admin_on_admin_agent_keeps_its_reach_but_not_the_protected_set(self):
        ctx = _admin_remote_ctx(allow_full_fs=False)
        assert self._d(ctx, _patch(("Add File", "/etc/x.md"))).allowed
        d = self._d(ctx, _patch(("Add File", "/home/svc/.oto-dock/agents/ops-bot/users/dave/.codex/auth.json")))
        assert not d.allowed and "protected" in d.reason

    def test_bridge_extra_paths_take_the_remote_policy(self):
        # The approval bridge sends one Write for a multi-file change; every
        # listed path is gated, not only the first.
        ctx = _user_remote_ctx(allow_full_fs=False)
        d, _ = check_tool_access("Write", {
            "file_path": "/home/dave/notes/a.md",
            "_codex_paths": ["/home/dave/notes/a.md", "/etc/b.md"],
        }, ctx)
        assert not d.allowed and "/etc/b.md" in d.reason
        d, _ = check_tool_access("Write", {
            "file_path": "/home/dave/notes/a.md",
            "_codex_paths": ["/home/dave/notes/a.md", "/home/dave/notes/b.md"],
        }, ctx)
        assert d.allowed


    def test_a_file_header_is_read_without_the_white_space_before_it(self):
        ctx = _user_remote_ctx()
        for space in (" ", "\t", "   ", "\xa0", "\r"):
            text = _patch(("Add File", f"{TREE}/users/dave/workspace/a.md"), ("Add File", "/etc/b.md"))
            d = self._d(ctx, text.replace("*** Add File: /etc", f"{space}*** Add File: /etc"))
            assert not d.allowed and "/etc/b.md" in d.reason, repr(space)
            d = self._d(_admin_remote_ctx(), _patch(("Update File", "/home/svc/.oto-dock/satellite.conf")).replace(
                "*** Update", f"{space}*** Update"))
            assert not d.allowed and "OtoDock folder" in d.reason, repr(space)

    def test_a_line_of_a_files_text_is_no_header(self):
        text = _patch(("Add File", f"{TREE}/users/dave/workspace/a.md")).replace("+x", "+*** Add File: /etc/b.md")
        assert self._d(_user_remote_ctx(), text).allowed

    def test_a_context_line_of_an_update_is_no_header(self):
        """A patch to a page that shows a patch: Codex reads the line as the
        file's own text, and the patch touches one file."""
        page = f"{TREE}/users/dave/workspace/page.md"
        for shown in ("Add File", "Update File", "Delete File", "Move to"):
            text = _patch(("Update File", page)).replace("@@\n", f"@@\n *** {shown}: /etc/b.md\n")
            assert [f[1] for f in _patch_files({"command": text})] == [page], shown
            assert self._d(_user_remote_ctx(), text).allowed, shown

    def test_the_header_after_an_update_is_read(self):
        page = f"{TREE}/users/dave/workspace/page.md"
        for kind in ("Add File", "Update File", "Delete File"):
            text = _patch(("Update File", page), (kind, "/etc/b.md"))
            d = self._d(_user_remote_ctx(), text)
            assert not d.allowed and "/etc/b.md" in d.reason, kind
        moved = _patch(("Update File", page)).replace("@@\n", "*** Move to: /etc/b.md\n@@\n *** Add File: /etc/c.md\n")
        assert [f[:2] for f in _patch_files(moved)] == [("Update File", page), ("Move to", "/etc/b.md")]
        assert [f[2] for f in _patch_files(moved)] == [(False, True), (True,)]
        # The next file's part ends the update: its lines are read as before.
        after = _patch(("Update File", page), ("Delete File", page)).replace(
            "*** End", "  *** Add File: /etc/d.md\n*** End")
        assert [f[1] for f in _patch_files(after)] == [page, page, "/etc/d.md"]

    def test_an_updates_own_text_begins_with_a_space_alone(self):
        page = f"{TREE}/users/dave/workspace/page.md"
        for space in ("\t", "\xa0", "\r", "\u2003"):
            text = _patch(("Update File", page)).replace("@@\n", f"@@\n{space}*** Delete File: /etc/b.md\n")
            assert [f[1] for f in _patch_files(text)] == [page, "/etc/b.md"], repr(space)
            assert not self._d(_user_remote_ctx(), text).allowed

    def test_a_move_reads_an_updates_text_inside_an_update_alone(self):
        page = f"{TREE}/users/dave/workspace/page.md"
        for kind in ("Add File", "Delete File"):
            text = f"*** Begin Patch\n*** {kind}: {page}\n*** Move to: {page}\n *** Delete File: /etc/b.md\n*** End Patch"
            assert [f[1] for f in _patch_files(text)] == [page, page, "/etc/b.md"], kind
            assert not self._d(_user_remote_ctx(), text).allowed

    PATCHES_OF_THE_PIN = (
        "*** Begin Patch\n*** Add File: {w}/a.md\n+# A\n+*** Note: a line of the file\n*** End Patch",
        "*** Begin Patch\n*** Update File: {w}/a.md\n@@ def f():\n a\n-b\n+c\n *** Note: kept\n@@\n-*** Old: x\n"
        "+*** New: y\n*** End of File\n*** End Patch",
        "*** Begin Patch\n*** Delete File: {w}/a.md\n*** End Patch",
        "*** Begin Patch\n*** Update File: {w}/a.md\n*** Move to: {w}/b.md\n@@\n-a\n+b\n*** End Patch",
        "*** Begin Patch\n*** Update File: {w}/a.md\n-a\n+b\n\n*** Add File: {w}/c.md\n+c\n*** Delete File: {w}/d.md\n"
        "*** End Patch\n",
    )

    @pytest.mark.parametrize("text", PATCHES_OF_THE_PIN)
    def test_the_patches_codex_writes_pass(self, text):
        for ctx, where in ((_user_remote_ctx(), f"{TREE}/users/dave/workspace"), (_admin_remote_ctx(), "/home/svc/work")):
            for key in ("command", "patch", "input", "patch_text"):
                d = check_tool_access("apply_patch", {key: text.format(w=where)}, ctx)[0]
                assert d.allowed, (key, d.reason)

    @pytest.mark.parametrize("text", ["", "*** Begin Patch\n*** End Patch", "a b c", "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b",
                                      "*** Begin Patch\n*** Update File:\n@@\n-a\n+b\n*** End Patch"])
    def test_a_patch_with_no_file_is_refused_on_a_computer(self, text):
        for ctx in (_user_remote_ctx(), _user_remote_ctx(allow_full_fs=True), _user_remote_ctx_windows(), _admin_remote_ctx()):
            d = self._d(ctx, text)
            assert not d.allowed and "Name each file with '*** Add File: '" in d.reason, text
        assert self._d(_local_ctx(), text).allowed

    @pytest.mark.parametrize("line", ["*** Copy File: /etc/b.md", "*** Environment ID: other", "*** Rename: a", "\t*** Link to: b",
                                      "*** Update File:/etc/b.md", "*** add file: /etc/b.md"])
    def test_a_header_of_a_kind_the_platform_does_not_know_is_refused_on_a_computer(self, line):
        page = f"{TREE}/users/dave/workspace/page.md"
        for text in (_patch(("Add File", page)).replace("*** End", f"{line}\n*** End"),
                     _patch(("Update File", page)).replace("*** End", f"{line}\n*** End"),
                     _patch(("Add File", page)).replace("*** Begin Patch\n", f"*** Begin Patch\n{line}\n")):
            for ctx in (_user_remote_ctx(), _user_remote_ctx(allow_full_fs=True), _admin_remote_ctx()):
                d = self._d(ctx, text)
                assert not d.allowed and "is no file header the platform knows. Name each file with" in d.reason, text

    def test_a_path_keeps_what_stands_before_it(self):
        """Codex takes the path as it follows the marker, so a path with white
        space in front is another file than the one without."""
        for ctx in (_user_remote_ctx(), _admin_remote_ctx(), _local_ctx()):
            for path in (" /workspace/a.md", "\t/home/dave/a.md", "  a.md"):
                d = self._d(ctx, _patch(("Add File", path)))
                assert not d.allowed and "begins or ends with white space" in d.reason, path
        assert _patch_files(_patch(("Add File", "a.md  ")))[0][1] == "a.md"


# ---------------------------------------------------------------------------
# A file tool's path without the white space its engine drops
# ---------------------------------------------------------------------------


class TestAPathWithWhiteSpaceAtAnEnd:
    """An engine's file tool opens a path without the white space around it,
    so a path with any is refused: it is judged as it is opened."""

    SENTENCE = "The path begins or ends with white space. Write it without."
    SPACES = (" ", "\n", "\t", "\xa0", "\x85", "\x1c", "\u2003", "\ufeff", " \ufeff ")
    TOOLS = (("Read", "file_path"), ("Write", "file_path"), ("Edit", "file_path"), ("NotebookEdit", "notebook_path"),
             ("Glob", "path"), ("Grep", "path"), ("view_image", "path"))

    def _contexts(self):
        return (_user_remote_ctx(), _user_remote_ctx(allow_full_fs=True), _user_remote_ctx_windows(),
                _admin_remote_ctx(), _local_ctx())

    def test_it_is_refused_for_every_file_tool_the_admin_floor_included(self):
        for ctx in self._contexts():
            for tool, key in self.TOOLS:
                for space in self.SPACES:
                    for path in (f"{space}/workspace/a.md", f"/workspace/a.md{space}", f"{space}a.md", space):
                        d, _ = check_tool_access(tool, {key: path}, ctx)
                        assert not d.allowed and d.reason == self.SENTENCE, (tool, repr(path))

    def test_the_codex_bridges_other_paths_are_judged_the_same(self):
        d, _ = check_tool_access("Write", {
            "file_path": "/home/dave/a.md", "_codex_paths": ["/home/dave/a.md", "/home/dave/b.md\n"],
        }, _user_remote_ctx())
        assert not d.allowed and d.reason == self.SENTENCE

    def test_an_answer_with_white_space_at_an_end_is_refused(self):
        for path in ("/workspace/a.md /.", "~/a.md\ufeff/", "/users/dave/workspace/x /"):
            d, _ = check_tool_access("Read", {"file_path": path}, _user_remote_ctx())
            assert not d.allowed and d.reason == self.SENTENCE, path

    def test_white_space_inside_a_path_stays(self):
        for ctx in self._contexts()[:2]:
            for path in ("/home/dave/My Documents/a b.md", "/workspace/a b.md"):
                d, _ = check_tool_access("Read", {"file_path": path}, ctx)
                assert d.allowed, path

    BACKSLASH = "A backslash is a letter of a name on this computer. Write / between the folders of the path."

    def test_a_backslash_is_refused_where_it_is_a_letter_of_a_name(self):
        mac = _user_remote_ctx(home_dir="/Users/dave", target_agents_dir="/Users/dave/.oto-dock/agents")
        for ctx in (_user_remote_ctx(), _user_remote_ctx(allow_full_fs=True), _admin_remote_ctx(), mac):
            for tool, key in self.TOOLS:
                for path in ("/workspace/a\\b.md", "a\\b/c.md", "\\a.md", "/workspace/a.md\\"):
                    d, _ = check_tool_access(tool, {key: path}, ctx)
                    assert not d.allowed and d.reason == self.BACKSLASH, (tool, path)
            for kind in ("Add File", "Update File", "Delete File", "Move to"):
                d, _ = check_tool_access("apply_patch", {"command": _patch((kind, "a\\b/c.md"))}, ctx)
                assert not d.allowed and self.BACKSLASH in d.reason, kind

    def test_a_backslash_stays_a_separator_on_windows_and_a_letter_in_the_sandbox(self):
        for ctx in (_user_remote_ctx_windows(), _user_remote_ctx_windows(allow_full_fs=True)):
            d, _ = check_tool_access("Read", {"file_path": "C:\\Users\\frank\\a.md"}, ctx)
            assert d.allowed
        d, _ = check_tool_access("Read", {"file_path": "/workspace/a\\b.md"}, _local_ctx())
        assert d.allowed

    def test_a_windows_name_in_the_own_tree_is_refused_to_a_file_tool(self):
        windows = _user_remote_ctx_windows(allow_full_fs=True)
        admin = SecurityContext(
            role="admin", username="dave", agent="my-agent", is_admin_agent=True, placement=windows.placement)
        tree = "C:/Users/frank/OtoDock/agents/my-agent"
        for ctx in (windows, admin):
            for tool, key in self.TOOLS:
                for path in ("/workspace/a.", "/workspace/a /b.md", "/workspace/a.md::$DATA", "REPORT~1.TXT",
                             f"{tree}/workspace/nul", f"{tree}/workspace/a./b.md", "/workspace/b:c.md"):
                    d, _ = check_tool_access(tool, {key: path}, ctx)
                    assert not d.allowed and "the path component" in d.reason, (tool, path)
            for path in (f"{tree}/workspace/a.", "workspace/a.", "workspace/b:c.md", "nul"):
                for kind in ("Add File", "Update File", "Delete File", "Move to"):
                    d, _ = check_tool_access("apply_patch", {"command": _patch((kind, path))}, ctx)
                    assert not d.allowed and "the path component" in d.reason, (kind, path)
            d, _ = check_tool_access("Read", {"file_path": f"{tree}/workspace/a b.md"}, ctx)
            assert d.allowed
        d, _ = check_tool_access("Read", {"file_path": "/workspace/a."}, _user_remote_ctx())
        assert d.allowed

    def test_a_shells_words_are_judged_as_they_are(self):
        for command in ('cut -d " " -f1 /home/dave/a.txt', 'sort -t " " /home/dave/a.txt', 'cat "/home/dave/a.txt "'):
            d, _ = check_tool_access("Bash", {"command": command}, _user_remote_ctx())
            assert d.allowed, command


class TestRemoteApplyPatchIsRefusedTheMachinesOwnState:
    """The machine's own OtoDock folder and agents root are refused to a
    patch as to a file tool, on every pairing."""

    def _d(self, ctx, text):
        return check_tool_access("apply_patch", {"command": text}, ctx)[0]

    def test_home_only_and_full_fs_and_the_admin_floor(self):
        for ctx in (_user_remote_ctx(), _user_remote_ctx(allow_full_fs=True),
                    _admin_remote_ctx(allow_full_fs=True)):
            home = ctx.placement.home_dir
            d = self._d(ctx, _patch(("Update File", f"{home}/.oto-dock/satellite.conf")))
            assert not d.allowed and "OtoDock folder" in d.reason
            d = self._d(ctx, _patch(("Add File", f"{home}/.oto-dock/agents/other/workspace/x.md")))
            assert not d.allowed and "OtoDock folder" in d.reason
        assert self._d(_user_remote_ctx(), _patch(("Add File", f"{TREE}/workspace/x.md"))).allowed


class TestAgentChecksFolderOnAComputer:
    """On a paired computer no sandbox runs: the path judge refuses a write
    under the agent's ``config/checks`` for every role, an admin on an admin
    agent included, in the sandbox's form and in the computer's (a Windows
    one's with backslashes, a Mac's and a Windows one's with other capitals).
    A read stays allowed, and a project's own ``config/checks`` is no match."""

    @staticmethod
    def _sentence() -> str:
        from services import path_roles
        return path_roles.AGENT_CHECKS_REFUSED

    @staticmethod
    def _mac(**kw) -> SecurityContext:
        return _user_remote_ctx(home_dir="/Users/dave", target_agents_dir="/Users/dave/.oto-dock/agents", **kw)

    def _cases(self):
        """Each computer's contexts, with the forms of the folder it writes."""
        linux = (f"{TREE}/config/checks/lint/check.json", f"{TREE}/config/checks")
        mac_tree = "/Users/dave/.oto-dock/agents/my-agent"
        mac = (f"{mac_tree}/config/checks/lint/check.json", f"{mac_tree}/CONFIG/Checks/lint/check.json")
        win_tree = "C:/Users/frank/OtoDock/agents/my-agent"
        win = (f"{win_tree}/config/checks/lint/run.py", win_tree.replace("/", "\\") + "\\config\\checks\\lint\\run.py",
               "C:\\USERS\\frank\\otodock\\Agents\\my-agent\\Config\\CHECKS\\lint\\run.py")
        admin_tree = "/home/svc/.oto-dock/agents/ops-bot"
        roles = ("viewer", "contributor", "editor", "manager", "admin")
        yield [_user_remote_ctx(role=r) for r in roles] + [_user_remote_ctx(allow_full_fs=True)], linux
        yield [self._mac(role=r) for r in roles], mac
        yield [_user_remote_ctx_windows(role=r) for r in roles], win
        yield [_admin_remote_ctx(), _admin_remote_ctx(allow_full_fs=False)], (f"{admin_tree}/config/checks/x.json",)

    def test_a_write_is_refused_for_every_role_in_each_form(self):
        for contexts, forms in self._cases():
            for ctx in contexts:
                for path in (*forms, "/config/checks/lint/check.json", "/config/checks"):
                    for tool in ("Write", "Edit"):
                        d, _ = check_tool_access(tool, {"file_path": path}, ctx)
                        assert not d.allowed and self._sentence() in d.reason, (tool, ctx.role, path, d.reason)
                d, _ = check_tool_access("apply_patch", {"command": _patch(("Add File", forms[0]))}, ctx)
                assert not d.allowed and self._sentence() in d.reason, (ctx.role, d.reason)

    def test_a_shell_write_is_refused_the_admin_floor_included(self):
        for ctx in (_user_remote_ctx(), _user_remote_ctx(role="admin"), _admin_remote_ctx()):
            tree = f"{ctx.placement.agents_dir}/{ctx.agent}"
            for target in (f"{tree}/config/checks/lint/check.json", "/config/checks/lint/check.json"):
                d, _ = check_tool_access("Bash", {"command": f"echo x > {target}"}, ctx)
                assert not d.allowed and self._sentence() in d.reason, (ctx.role, target, d.reason)

    def test_a_copy_into_the_config_folder_that_names_no_check_is_allowed(self):
        # The target folder of a copy or an extraction is no check: as on master.
        for ctx in (_user_remote_ctx(), _user_remote_ctx(role="admin")):
            tree = f"{ctx.placement.agents_dir}/{ctx.agent}"
            for command in (f"cp {tree}/workspace/notes.md {tree}/config/", f"cp {tree}/workspace/notes.md /config/",
                            f"tar -xzf {tree}/workspace/ctx.tgz -C {tree}/config"):
                d, _ = check_tool_access("Bash", {"command": command}, ctx)
                assert d.allowed, (ctx.role, command, d.reason)

    def test_the_resolver_marks_it_protected_for_a_write_alone(self):
        from services import path_policy_v2 as v2
        for ctx in (_user_remote_ctx(), _user_remote_ctx_windows(), _admin_remote_ctx()):
            policy = v2.context_from_security(ctx)
            tree = f"{ctx.placement.agents_dir}/{ctx.agent}"
            for path in ("/config/checks/lint/check.json", f"{tree}/config/checks/lint/check.json"):
                res = v2.resolve_path_for_session(policy, path, writing=True)
                assert not res.allowed and res.protected and res.error == self._sentence(), path
                assert v2.resolve_path_for_session(policy, path, writing=False).allowed, path

    def test_a_read_is_allowed(self):
        for ctx in (_user_remote_ctx(), self._mac(), _user_remote_ctx_windows(), _admin_remote_ctx()):
            tree = f"{ctx.placement.agents_dir}/{ctx.agent}"
            for path in ("/config/checks/lint/check.json", f"{tree}/config/checks/lint/check.json"):
                d, _ = check_tool_access("Read", {"file_path": path}, ctx)
                assert d.allowed, (ctx.role, path, d.reason)

    def test_a_projects_own_checks_folder_is_writable(self):
        for ctx in (_user_remote_ctx(), _user_remote_ctx(role="editor"), self._mac(), _user_remote_ctx_windows(),
                    _admin_remote_ctx()):
            tree = f"{ctx.placement.agents_dir}/{ctx.agent}"
            home = ctx.placement.home_dir
            for path in ("/workspace/app/config/checks/lint/check.json", f"{tree}/workspace/app/config/checks/x.py",
                         f"{home}/projects/app/config/checks/x.py"):
                d, _ = check_tool_access("Write", {"file_path": path}, ctx)
                assert d.allowed, (ctx.role, path, d.reason)
