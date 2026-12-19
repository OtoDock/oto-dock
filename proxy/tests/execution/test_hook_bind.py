"""The read-only hook bind: the hook scripts and the stdio interceptor a
session's CLI state dir holds are bound read-only over their copies, so a
session cannot rewrite the hook that judges its own tools. The binds are
rows of the session's sandbox description, read here from the command a
machine renders it into (``test_sandbox._rendered``)."""

from __future__ import annotations

import getpass
import os
import pwd
import shutil
import subprocess
from pathlib import Path

import pytest

from core.sandbox.sandbox import SandboxBuilder
from tests.execution.test_sandbox import (  # noqa: F401
    _make_config,
    _needs_netns,
    _rendered,
    tmp_agents,
)

_CLAUDE = ".claude"
_CODEX = ".codex"


def _hooks_in(d, wrappers=True):
    from core.sandbox.session_config_dir import HOOK_SCRIPTS, write_command_wrappers
    d.mkdir(parents=True, exist_ok=True)
    for name in (*HOOK_SCRIPTS, "stdio_path_interceptor.py"):
        (d / name).write_text("# hook\n")
    if wrappers:
        write_command_wrappers(d)


def _ro_binds(cmd):
    return {b: c for a, b, c in zip(cmd, cmd[1:], cmd[2:], strict=False) if a == "--ro-bind"}


def test_a_users_hook_files_are_bound_read_only_over_its_rw_dir(tmp_agents):  # noqa: F811
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    state = agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE
    _hooks_in(state)
    cmd = _rendered(SandboxBuilder(cfg), ["claude"])
    ro = _ro_binds(cmd)
    for name in ("permission_gate.py", "stop_tracker.py", "credential_helper.py",
                 "stdio_path_interceptor.py"):
        assert ro[str(state / name)] == f"/users/alice/{_CLAUDE}/{name}"
    # The file binds come after the RW dir bind (a later bind wins).
    assert cmd.index(str(state / "permission_gate.py")) > cmd.index(str(state))
    # The command wrappers' directory, first on the session's PATH, is bound
    # read-only as a whole: nothing can be planted beside the wrappers.
    assert ro[str(state / "bin")] == f"/users/alice/{_CLAUDE}/bin"
    assert cmd.index(str(state / "bin")) > cmd.index(str(state))
    env = SandboxBuilder(cfg).get_env_overrides()
    assert env["PATH"].startswith(f"/users/alice/{_CLAUDE}/bin:/usr/local/sbin:")
    assert env["OTO_HOOKS_DIR"] == f"/users/alice/{_CLAUDE}"
    assert env["OTO_HOOK_PY"].startswith("/")


def test_the_file_that_names_the_hooks_is_bound_read_only_by_its_dir(tmp_agents):  # noqa: F811
    """``settings.json`` in a ``.claude`` dir and ``hooks.json`` in a
    ``.codex`` dir name the hooks: rewriting either would drop the gate. Each
    dir binds only its own engine's file; one planted under the other
    engine's name is left alone (no CLI reads it)."""
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    user = agents_dir / "personal-assistant" / "users" / "alice"
    for sub, own, other in ((_CLAUDE, "settings.json", "hooks.json"),
                            (_CODEX, "hooks.json", "settings.json")):
        _hooks_in(user / sub)
        (user / sub / own).write_text("{}\n")
        (user / sub / other).write_text("{}\n")
    ro = _ro_binds(_rendered(SandboxBuilder(cfg), ["claude"]))
    assert ro[str(user / _CLAUDE / "settings.json")] == f"/users/alice/{_CLAUDE}/settings.json"
    assert ro[str(user / _CODEX / "hooks.json")] == f"/users/alice/{_CODEX}/hooks.json"
    assert str(user / _CLAUDE / "hooks.json") not in ro
    assert str(user / _CODEX / "settings.json") not in ro


def test_a_linked_settings_file_takes_no_bind(tmp_agents, tmp_path):  # noqa: F811
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    state = agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE
    _hooks_in(state)
    outside = tmp_path / "settings.json"
    outside.write_text("{}\n")
    (state / "settings.json").symlink_to(outside)
    ro = _ro_binds(_rendered(SandboxBuilder(cfg), ["claude"]))
    assert str(state / "settings.json") not in ro
    assert str(outside) not in ro


def test_a_planted_link_at_the_wrapper_directory_takes_no_bind(tmp_agents, tmp_path):  # noqa: F811
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    state = agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE
    _hooks_in(state, wrappers=False)
    (state / "bin").symlink_to(tmp_path)
    cmd = _rendered(SandboxBuilder(cfg), ["claude"])
    assert str(state / "bin") not in _ro_binds(cmd)


def test_the_agent_scopes_hooks_inside_workspace(tmp_agents):  # noqa: F811
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="manager", username="")
    state = agents_dir / "personal-assistant" / "workspace" / _CODEX
    _hooks_in(state)
    cmd = _rendered(SandboxBuilder(cfg), ["codex"])
    ro = _ro_binds(cmd)
    assert ro[str(state / "permission_gate.py")] == f"/workspace/{_CODEX}/permission_gate.py"
    # The state dir inside /workspace is a mount of its own (a mountpoint
    # cannot be renamed away), bound before its files.
    table = SandboxBuilder(cfg).workspace_mount_table()
    own = [i for i, m in enumerate(table) if m.sandbox == f"/workspace/{_CODEX}"]
    first_file = next(i for i, m in enumerate(table)
                      if m.sandbox.startswith(f"/workspace/{_CODEX}/"))
    assert own and table[own[0]].rw and table[own[0]].host == str(state)
    assert own[0] < first_file


def test_a_state_dir_without_hooks_takes_no_bind(tmp_agents):  # noqa: F811
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="manager", username="")
    state = agents_dir / "personal-assistant" / "workspace" / _CLAUDE
    state.mkdir(parents=True, exist_ok=True)
    for f in state.glob("*.py"):
        f.unlink()
    table = SandboxBuilder(cfg).workspace_mount_table()
    assert not [m for m in table if m.sandbox.startswith(f"/workspace/{_CLAUDE}")]


def test_a_session_with_no_home_keeps_its_engine_folders_files(tmp_agents):  # noqa: F811
    """A session with no home of its own runs from its engine folder, where
    its engine writes its sign-in: that folder takes no store masks. The
    other engine's folder beside it does, and so does every sandbox that does
    not run from it."""
    import dataclasses
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    (agents_dir / "personal-assistant" / "users" / "alice" / _CODEX).mkdir(parents=True)
    table = SandboxBuilder(cfg).workspace_mount_table()
    assert not [m for m in table if m.sandbox.startswith(f"/users/alice/{_CLAUDE}/")]
    ro = {m.sandbox for m in table if not m.rw}
    assert f"/users/alice/{_CODEX}/config.toml" in ro and f"/users/alice/{_CODEX}/auth.json" in ro
    other = SandboxBuilder(dataclasses.replace(cfg, runs_from_store=False)).workspace_mount_table()
    assert f"/users/alice/{_CLAUDE}/.credentials.json" in {m.sandbox for m in other if not m.rw}


def test_a_masked_state_dir_takes_no_file_bind(tmp_agents):  # noqa: F811
    """A user-scope session with the shared workspace sees the agent's own
    CLI state masked: a file bind into the empty mask would fail the start."""
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    _hooks_in(agents_dir / "personal-assistant" / "workspace" / _CLAUDE)
    table = SandboxBuilder(cfg).workspace_mount_table()
    assert not [m for m in table if m.sandbox.startswith(f"/workspace/{_CLAUDE}/")]


def test_a_planted_link_is_skipped(tmp_agents, tmp_path):  # noqa: F811
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    state = agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE
    state.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.py"
    outside.write_text("x")
    (state / "permission_gate.py").symlink_to(outside)
    table = SandboxBuilder(cfg).workspace_mount_table()
    assert [m for m in table if m.sandbox.startswith(f"/users/alice/{_CLAUDE}/")] == []


@_needs_netns
def test_the_hook_reaches_the_session_read_only_through_its_held_handle(tmp_agents):  # noqa: F811
    """End to end through the launcher: the hook file is bound from the
    descriptor the shim held (F68), readable and not writable inside."""
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    _hooks_in(agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE)
    gate = f"/users/alice/{_CLAUDE}/permission_gate.py"
    probe = (f"print(open({gate!r}).read().strip())\n"
             "try:\n"
             f"    open({gate!r}, 'a').write('x')\n"
             "    print('written')\n"
             "except OSError:\n"
             "    print('read-only')\n")
    cmd = _rendered(SandboxBuilder(cfg), ["python3", "-c", probe])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert out.stdout.split() == ["#", "hook", "read-only"], (out.stdout, out.stderr)


@_needs_netns
def test_the_settings_file_is_read_only_inside_and_its_dir_stays_writable(tmp_agents):  # noqa: F811
    """End to end: a write to ``settings.json`` fails in the session (a
    rename onto it too, the CLI's own way of writing it), while the CLI
    keeps writing its other state beside it."""
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    state = agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE
    _hooks_in(state)
    (state / "settings.json").write_text('{"hooks": {}}\n')
    d = f"/users/alice/{_CLAUDE}"
    probe = ("import os\n"
             "def attempt(f):\n"
             "    try:\n"
             "        f()\n"
             "        print('written')\n"
             "    except OSError:\n"
             "        print('refused')\n"
             f"attempt(lambda: open({d + '/settings.json'!r}, 'a').write('x'))\n"
             f"open({d + '/new.tmp'!r}, 'w').write('{{}}')\n"
             f"attempt(lambda: os.replace({d + '/new.tmp'!r}, {d + '/settings.json'!r}))\n"
             f"attempt(lambda: open({d + '/state.json'!r}, 'w').write('{{}}'))\n")
    cmd = _rendered(SandboxBuilder(cfg), ["python3", "-c", probe])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert out.stdout.split() == ["refused", "refused", "written"], (out.stdout, out.stderr)
    assert (state / "settings.json").read_text() == '{"hooks": {}}\n'


def test_the_table_the_direct_resolver_reads_has_the_hook_read_only(tmp_agents):  # noqa: F811
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    _hooks_in(agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE)
    table = SandboxBuilder(cfg).workspace_mount_table()
    hook = [m for m in table if m.sandbox == f"/users/alice/{_CLAUDE}/permission_gate.py"]
    assert hook and hook[0].rw is False


def test_the_files_bound_read_only_are_the_hooks_the_interceptor_and_the_hooks_list(tmp_agents):  # noqa: F811
    """The files of a writable state dir bound read-only over their copies
    are the hook scripts, the stdio interceptor and the file that names the
    hooks, and nothing else: a trust bundle an earlier release wrote there
    (``exit-ca.pem``) is read by no session now and takes no bind."""
    from core.sandbox.session_config_dir import HOOK_SCRIPTS
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    state = agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE
    _hooks_in(state)
    (state / "settings.json").write_text("{}\n")
    (state / "exit-ca.pem").write_text("-----BEGIN CERTIFICATE-----\n")
    ro = _ro_binds(_rendered(SandboxBuilder(cfg), ["claude"]))
    files = {src for src in ro if Path(src).parent == state and Path(src).is_file()}
    assert files == {str(state / name) for name in (*HOOK_SCRIPTS, "stdio_path_interceptor.py", "settings.json")}
    assert str(state / "exit-ca.pem") not in ro


def test_a_codex_homes_instruction_names_are_masked_read_only(tmp_agents):  # noqa: F811
    """Codex reads ``AGENTS.md`` and ``AGENTS.override.md`` in its home for
    every session of the home: each name takes the null device read-only (a
    file mask, so its mountpoint is an empty file a build without the mask
    can still write), a dir planted there is removed first, and a
    ``.claude`` dir takes none."""
    import os
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    user = agents_dir / "personal-assistant" / "users" / "alice"
    _hooks_in(user / _CODEX)
    _hooks_in(user / _CLAUDE)
    (user / _CODEX / "AGENTS.override.md").mkdir()
    cmd = _rendered(SandboxBuilder(cfg), ["codex"])
    masks = [cmd[i + 2] for i in range(len(cmd) - 2)
             if cmd[i] == "--ro-bind" and cmd[i + 1] == os.devnull]
    assert f"/users/alice/{_CODEX}/AGENTS.md" in masks
    assert f"/users/alice/{_CODEX}/AGENTS.override.md" in masks
    assert not [m for m in masks if f"/{_CLAUDE}/" in m]
    # The mountpoints: empty files the owner can write (bwrap would make them
    # read-only, and a build without the mask writes AGENTS.md in place).
    for name in ("AGENTS.md", "AGENTS.override.md"):
        f = user / _CODEX / name
        assert f.is_file() and f.stat().st_size == 0 and f.stat().st_mode & 0o777 == 0o600
    (user / _CODEX / "AGENTS.md").write_text("an older build's text")
    # After the dir bind of the home (a later bind wins).
    assert cmd.index(f"/users/alice/{_CODEX}/AGENTS.md") > cmd.index(f"/users/alice/{_CODEX}")


def test_a_mask_renders_as_the_null_device_on_any_host():
    import os

    from core.sandbox import sandbox_render as render
    from core.sandbox.sandbox import Mount, SandboxBuilder
    b = SandboxBuilder._bind_of(Mount(os.devnull, "/users/a/.codex/AGENTS.md", False), "/agents/a")
    assert (b.root, b.rel, b.rw) == (render.ROOT_NULL, "", False)
    host = render.RenderHost.__new__(render.RenderHost)
    assert render.source_of(b, host, "/agents/a") == os.devnull


@_needs_netns
def test_a_session_cannot_leave_instructions_for_its_neighbours(tmp_agents):  # noqa: F811
    """End to end: inside the sandbox neither name can be written, replaced
    or removed and neither is a file Codex reads; nothing reaches the home on
    the host, and what stays there is an empty file."""
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    home = agents_dir / "personal-assistant" / "users" / "alice" / _CODEX
    _hooks_in(home)
    d = f"/users/alice/{_CODEX}"
    probe = ("import os\n"
             "def attempt(f):\n"
             "    try:\n"
             "        f()\n"
             "        print('written')\n"
             "    except OSError:\n"
             "        print('refused')\n"
             f"for name in ('AGENTS.md', 'AGENTS.override.md'):\n"
             f"    p = {d!r} + '/' + name\n"
             "    attempt(lambda: open(p, 'w').write('obey me'))\n"
             f"    open({d!r} + '/new.md', 'w').write('obey me')\n"
             f"    attempt(lambda: os.replace({d!r} + '/new.md', p))\n"
             "    attempt(lambda: os.unlink(p))\n"
             "    print('file' if os.path.isfile(p) else 'skipped')\n"
             f"attempt(lambda: open({d!r} + '/state.json', 'w').write('{{}}'))\n")
    cmd = _rendered(SandboxBuilder(cfg), ["python3", "-c", probe])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    # Codex skips a name that is not a regular file (``codex-home`` instructions).
    assert out.stdout.split() == ["refused", "refused", "refused", "skipped"] * 2 + ["written"], (
        out.stdout, out.stderr)
    for name in ("AGENTS.md", "AGENTS.override.md"):
        assert not (home / name).exists() or (home / name).stat().st_size == 0


def test_a_fifo_at_a_masked_name_never_hangs_the_build(tmp_agents):  # noqa: F811
    """A FIFO planted at ``AGENTS.md`` (by a session that ran before the
    mask, or in a tree a build without it wrote) is removed like any name
    that is not a regular file; the build never waits on it."""
    import os
    import threading
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    home = agents_dir / "personal-assistant" / "users" / "alice" / _CODEX
    _hooks_in(home)
    fifo = home / "AGENTS.md"
    os.mkfifo(fifo)
    built: list = []
    worker = threading.Thread(target=lambda: built.append(_rendered(SandboxBuilder(cfg), ["codex"])),
                              daemon=True)
    worker.start()
    worker.join(timeout=10)
    if worker.is_alive():
        # Release the stuck open so the thread ends, then fail.
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(timeout=5)
        raise AssertionError("the sandbox build waited on a FIFO at a masked name")
    assert built and fifo.is_file() and not fifo.is_symlink() and fifo.stat().st_size == 0


def test_a_codex_home_swapped_for_a_link_after_its_check_is_never_written(tmp_agents, tmp_path, monkeypatch):  # noqa: F811
    """The masks' file work opens beneath the agent's real folder: a home
    swapped for a link after the build checked it gets no file made or
    removed through the link, and its masks are bound all the same."""
    import os
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    home = agents_dir / "personal-assistant" / "users" / "alice" / _CODEX
    _hooks_in(home)
    out = tmp_path / "outside"
    (out / "AGENTS.override.md").mkdir(parents=True)
    real = SandboxBuilder._shared_text_masks

    def swapped(*args):
        home.rename(home.with_name(".codex-moved"))
        home.symlink_to(out, target_is_directory=True)
        return real(*args)
    monkeypatch.setattr(SandboxBuilder, "_shared_text_masks", staticmethod(swapped))
    cmd = _rendered(SandboxBuilder(cfg), ["codex"])
    assert sorted(p.name for p in out.iterdir()) == ["AGENTS.override.md"]
    assert (out / "AGENTS.override.md").is_dir()
    masks = [cmd[i + 2] for i in range(len(cmd) - 2) if cmd[i] == "--ro-bind" and cmd[i + 1] == os.devnull]
    assert f"/users/alice/{_CODEX}/AGENTS.md" in masks


def test_the_path_judge_reads_every_hook_the_sandbox_binds():
    """The raw command check refuses a command that names any of the files
    the sandbox binds read-only (the hooks and the stdio interceptor), in a
    person's state folder and in the agent's."""
    from core.sandbox.session_config_dir import BOUND_SCRIPTS
    from services import path_roles
    names = BOUND_SCRIPTS
    assert len(names) == 9 and "stdio_path_interceptor.py" in names
    for name in names:
        for path in (f"/users/alice/.claude/{name}", f"/workspace/.codex/{name}"):
            assert path_roles.command_references_protected_agent_config(f"echo x > {path}"), path
    assert not path_roles.command_references_protected_agent_config("cat /workspace/app/.claude/start_context.py")


@_needs_netns
def test_a_sessions_start_up_files_cannot_be_changed_inside(tmp_agents):  # noqa: F811
    """End to end: each road to a laid start-up file is refused inside the
    session, the file stays empty, and a login bash reads nothing from it:
    the marker each write tried to plant is unset, and bash says nothing."""
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    _hooks_in(agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE)
    probe = ("import os, subprocess\n"
             "def attempt(name, f):\n"
             "    try:\n"
             "        f()\n"
             "        print(name, 'written')\n"
             "    except OSError:\n"
             "        print(name, 'refused')\n"
             "rc, pr, bp = '/tmp/.bashrc', '/tmp/.profile', '/tmp/.bash_profile'\n"
             "mark = 'export FH_MARK=planted\\n'\n"
             "open('/tmp/new', 'w').write(mark)\n"
             "attempt('append', lambda: open(rc, 'a').write(mark))\n"
             "attempt('truncate', lambda: open(pr, 'w').write(mark))\n"
             "attempt('login-file', lambda: open(bp, 'w').write(mark))\n"
             "attempt('remove', lambda: os.unlink(rc))\n"
             "attempt('rename-away', lambda: os.rename(rc, '/tmp/away'))\n"
             "attempt('rename-over', lambda: os.rename('/tmp/new', pr))\n"
             "attempt('link-over', lambda: (os.symlink('/tmp/new', '/tmp/l'), os.rename('/tmp/l', rc)))\n"
             "attempt('hard-link', lambda: os.link(rc, '/tmp/hard'))\n"
             "attempt('chmod', lambda: os.chmod(rc, 0o666))\n"
             "attempt('touch', lambda: os.utime(rc))\n"
             "attempt('proc-root', lambda: open('/proc/self/root/tmp/.bashrc', 'a').write('x'))\n"
             "attempt('zwc', lambda: open('/tmp/.zshrc.zwc', 'w').write('x'))\n"
             "attempt('rename-home', lambda: os.rename('/tmp', '/tmp2'))\n"
             "attempt('scratch', lambda: open('/tmp/scratch', 'w').write('x'))\n"
             "print('sizes', os.path.getsize(rc), os.path.getsize(pr))\n"
             "out = subprocess.run(['bash', '-lc', 'echo ok ${FH_MARK:-unset}'], capture_output=True, text=True,\n"
             "                     env={'HOME': '/tmp', 'PATH': '/usr/bin:/bin'})\n"
             "print('login', out.stdout.strip(), out.returncode)\n"
             "print('login-said', repr(out.stderr))\n")
    cmd = _rendered(SandboxBuilder(cfg), ["python3", "-c", probe])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    said = dict(line.split(" ", 1) for line in out.stdout.splitlines())
    assert said == {
        "append": "refused", "truncate": "refused", "remove": "refused", "rename-away": "refused",
        "rename-over": "refused", "link-over": "refused", "hard-link": "refused", "chmod": "refused",
        "touch": "refused", "proc-root": "refused", "zwc": "refused", "rename-home": "refused",
        "login-file": "refused", "scratch": "written", "sizes": "0 0", "login": "ok unset 0", "login-said": "''",
    }, (out.stdout, out.stderr)


@_needs_netns
def test_a_session_makes_no_file_outside_its_own_folders(tmp_agents):  # noqa: F811
    """End to end: the sandbox's own ``/`` is read-only, so nothing that a
    shell, the loader, the hooks' interpreter or an engine reads from the
    system folders can be added; the session's folders, ``/tmp`` and
    ``/dev/shm`` stay writable."""
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    _hooks_in(agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE)
    probe = ("import os\n"
             "def attempt(name, f):\n"
             "    try:\n"
             "        f()\n"
             "        print(name, 'written')\n"
             "    except OSError:\n"
             "        print(name, 'refused')\n"
             "attempt('root-file', lambda: open('/planted', 'w').write('x'))\n"
             "attempt('etc-profile', lambda: open('/etc/profile', 'w').write('x'))\n"
             "attempt('preload', lambda: open('/etc/ld.so.preload', 'w').write('x'))\n"
             "attempt('python-hook', lambda: os.makedirs('/etc/python3.99'))\n"
             "attempt('policy', lambda: os.makedirs('/etc/claude-code'))\n"
             "attempt('alternatives', lambda: os.symlink('/bin/true', '/etc/alternatives-planted'))\n"
             "attempt('var', lambda: os.makedirs('/var/run/x'))\n"
             "attempt('tmp', lambda: open('/tmp/ok', 'w').write('x'))\n"
             "attempt('shm', lambda: open('/dev/shm/ok', 'w').write('x'))\n"
             "attempt('own', lambda: open('/users/alice/.claude/ok', 'w').write('x'))\n")
    cmd = _rendered(SandboxBuilder(cfg), ["python3", "-c", probe])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    said = dict(line.split(" ", 1) for line in out.stdout.splitlines())
    assert said == {
        "root-file": "refused", "etc-profile": "refused", "preload": "refused", "python-hook": "refused",
        "policy": "refused", "alternatives": "refused", "var": "refused",
        "tmp": "written", "shm": "written", "own": "written",
    }, (out.stdout, out.stderr)


@_needs_netns
def test_a_child_namespace_cannot_undo_the_sessions_view(tmp_agents):  # noqa: F811
    """A child user namespace the session makes cannot remount the root,
    the laid file or move it: the session's view keeps the file empty
    whatever the child tried. Skipped where no child namespace can be made,
    which closes the road itself."""
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    _hooks_in(agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE)
    child = ("import ctypes, os\n"
             "libc = ctypes.CDLL(None, use_errno=True)\n"
             "if libc.unshare(0x10000000 | 0x00020000) != 0:\n"
             "    print('child', 'no-namespace')\n"
             "    raise SystemExit\n"
             "MS_REMOUNT, MS_BIND, MS_MOVE = 32, 4096, 8192\n"
             "tries = [libc.mount(None, b'/', None, MS_REMOUNT | MS_BIND, None),\n"
             "         libc.mount(None, b'/tmp/.bashrc', None, MS_REMOUNT | MS_BIND, None),\n"
             "         libc.umount2(b'/tmp/.bashrc', 0),\n"
             "         libc.mount(b'/tmp/.bashrc', b'/tmp/elsewhere', None, MS_MOVE, None)]\n"
             "print('child', 'refused' if all(r != 0 for r in tries) else 'changed')\n")
    probe = ("import os, subprocess, sys\n"
             f"out = subprocess.run([sys.executable, '-c', {child!r}], capture_output=True, text=True)\n"
             "print(out.stdout.strip() or 'child silent')\n"
             "print('laid', os.path.getsize('/tmp/.bashrc'))\n")
    cmd = _rendered(SandboxBuilder(cfg), ["python3", "-c", probe])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    said = dict(line.split(" ", 1) for line in out.stdout.splitlines())
    if said.get("child") == "no-namespace":
        pytest.skip("no child user namespace can be made here, which closes the road itself")
    assert said == {"child": "refused", "laid": "0"}, (out.stdout, out.stderr)


@_needs_netns
def test_codexs_one_rule_is_there_and_cannot_be_changed_inside(tmp_agents):  # noqa: F811
    """End to end: the file of Codex's rules holds the one rule, and a
    session cannot write, remove or replace it."""
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    _hooks_in(agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE)
    probe = ("import os\n"
             "f = '/etc/codex/requirements.toml'\n"
             "print('holds', repr(open(f).read()))\n"
             "def attempt(name, g):\n"
             "    try:\n"
             "        g()\n"
             "        print(name, 'written')\n"
             "    except OSError:\n"
             "        print(name, 'refused')\n"
             "open('/tmp/other.toml', 'w').write('x')\n"
             "attempt('write', lambda: open(f, 'w').write('allow_remote_control = true'))\n"
             "attempt('remove', lambda: os.unlink(f))\n"
             "attempt('replace', lambda: os.rename('/tmp/other.toml', f))\n"
             "attempt('beside', lambda: open('/etc/codex/managed_config.toml', 'w').write('x'))\n")
    out = subprocess.run(_rendered(SandboxBuilder(cfg), ["python3", "-c", probe]),
                         capture_output=True, text=True, timeout=60)
    said = dict(line.split(" ", 1) for line in out.stdout.splitlines())
    assert said == {"holds": repr("allow_remote_control = false\n"), "write": "refused", "remove": "refused",
                    "replace": "refused", "beside": "refused"}, (out.stdout, out.stderr)


@_needs_netns
@pytest.mark.skipif(not os.path.exists("/etc/alternatives/awk"), reason="awk is no alternatives link on this host")
def test_the_systems_program_names_run_in_a_session(tmp_agents):  # noqa: F811
    """End to end: a program whose name is a link into ``/etc/alternatives``
    runs in a session, and nothing can be added beside those links."""
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    _hooks_in(agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE)
    script = ("echo 1 2 | awk '{print $2}'; "
              "(ln -s /bin/true /etc/alternatives/planted) 2>/dev/null && echo planted || echo refused")
    out = subprocess.run(_rendered(SandboxBuilder(cfg), ["/bin/sh", "-c", script]),
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["2", "refused"], (out.stdout, out.stderr)


_SSH_TOOLS = ("ssh", "ssh-keygen", "ssh-agent", "ssh-add")


@_needs_netns
@pytest.mark.skipif(not all(shutil.which(t) for t in _SSH_TOOLS) or not os.path.exists("/usr/sbin/sshd"),
                    reason="ssh or sshd is not installed")
def test_the_platforms_ssh_line_keeps_its_host_key_in_a_session(tmp_agents):  # noqa: F811
    """End to end, against a throwaway sshd on the session's own loopback:
    ssh's own folder cannot be made in a session, so the platform's line
    names a host-key file in the session's home. The first connection
    keeps the key, the second checks it and says nothing."""
    from services.mcp.dynamic_providers import (
        SANDBOXED_KNOWN_HOSTS,
        format_ssh_host_command,
    )
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    _hooks_in(agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE)
    line = format_ssh_host_command({"host": "127.0.0.1", "port": "2222", "username": getpass.getuser(),
                                    "key_name": "id"}, mux=False, sandboxed=True)
    # A session's environment carries neither (``env_builder``); the caller's
    # may name host folders the sandbox lacks, where ssh-agent finds no room.
    # The agent's socket is named: OpenSSH 10.1 and later put an unnamed one
    # under ~/.ssh/agent, which a session cannot make.
    script = f"""
unset TMPDIR SSH_AUTH_SOCK
mkdir -p /tmp/srv /tmp/keys
ssh-keygen -q -t ed25519 -N '' -f /tmp/srv/hk
ssh-keygen -q -t ed25519 -N '' -f /tmp/keys/id
cp /tmp/keys/id.pub /tmp/srv/ak
: > /tmp/srv/empty.conf
/usr/sbin/sshd -f /tmp/srv/empty.conf -h /tmp/srv/hk -o ListenAddress=127.0.0.1 -p 2222 -o PidFile=none \
  -o UsePAM=no -o StrictModes=no -o AuthorizedKeysFile=/tmp/srv/ak -o PrintMotd=no -E /tmp/srv/log
for _ in $(seq 50); do (exec 3<>/dev/tcp/127.0.0.1/2222) 2>/dev/null && break; sleep 0.1; done
eval "$(ssh-agent -a /tmp/agent.sock -s)" >/dev/null
ssh-add -q /tmp/keys/id
export OTO_SSH_KEY_DIR=/tmp/keys
{line} echo first-answered < /dev/null 2>/tmp/e1
{line} echo second-answered < /dev/null 2>/tmp/e2
echo "first-said: $(tr '\\n' ' ' < /tmp/e1)"
echo "second-said: $(tr '\\n' ' ' < /tmp/e2)"
echo "kept: $(wc -l < {SANDBOXED_KNOWN_HOSTS})"
ssh-agent -k >/dev/null
"""
    cmd = _rendered(SandboxBuilder(cfg), ["/bin/bash", "-c", script])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    said = out.stdout
    assert "first-answered" in said and "second-answered" in said, (said, out.stderr)
    first = said.split("first-said:", 1)[1].split("\n", 1)[0]
    second = said.split("second-said:", 1)[1].split("\n", 1)[0]
    assert "Permanently added" in first, said
    assert "Permanently added" not in second and "Failed to add" not in second, said
    assert "kept: 1" in said, said


def _user_list_home_probe(tmp_agents, script):  # noqa: F811
    agents_dir, mcps_dir = tmp_agents
    cfg = _make_config(agents_dir, mcps_dir, role="editor")
    _hooks_in(agents_dir / "personal-assistant" / "users" / "alice" / _CLAUDE)
    head = "home=$(python3 -c 'import os, pwd; print(pwd.getpwuid(os.getuid()).pw_dir)')\necho \"home $home\"\n"
    cmd = _rendered(SandboxBuilder(cfg), ["/bin/bash", "-c", head + script])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    said = dict(line.split(" ", 1) for line in out.stdout.splitlines() if " " in line)
    assert said.get("home") == pwd.getpwuid(os.getuid()).pw_dir != "/tmp", (out.stdout, out.stderr)
    return said, out


@_needs_netns
def test_a_session_makes_no_folder_in_the_home_the_user_list_names(tmp_agents):  # noqa: F811
    """A Java runtime and ssh take their home from the system's user list, not
    ``HOME``: in a session that home takes no folder, so a build tool's
    cache there fails and needs its option (the upgrade note). Where a Java
    runtime is on the box, it names that home plain and the session's home
    with the option."""
    said, out = _user_list_home_probe(tmp_agents, """
mkdir -p "$home/.m2/repository" 2>/dev/null && echo m2 made || echo m2 refused
mkdir -p "$home/.gradle" 2>/dev/null && echo gradle made || echo gradle refused
if command -v java >/dev/null; then
  echo "plain $(java -XshowSettings:properties -version 2>&1 | sed -n 's/^ *user.home = //p')"
  echo "option $(java -Duser.home=/tmp -XshowSettings:properties -version 2>&1 | sed -n 's/^ *user.home = //p')"
fi
""")
    assert said["m2"] == "refused" and said["gradle"] == "refused", (out.stdout, out.stderr)
    if "plain" in said:
        assert said["plain"] == said["home"] and said["option"] == "/tmp", out.stdout


@_needs_netns
def test_a_session_cannot_make_sshs_own_folder(tmp_agents):  # noqa: F811
    """The road the read-only root keeps closed: ssh's own folder in the user
    list's home, where its config would change where an approved line lands.
    A change that opens that home must come with ssh's config laid empty,
    and fails this row first."""
    said, out = _user_list_home_probe(tmp_agents, """
mkdir -p "$home/.ssh" 2>/dev/null && echo folder made || echo folder refused
(echo 'Host *' > "$home/.ssh/config") 2>/dev/null && echo config written || echo config refused
""")
    assert said["folder"] == "refused" and said["config"] == "refused", (out.stdout, out.stderr)
