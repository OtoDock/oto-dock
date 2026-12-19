"""The files of a compute machine that the render binds read-only into a
session's sandbox: the empty file a session's start-up files are laid over,
and the file of Codex's one rule. The satellite makes each in its state
folder, and makes it again when anything else is at its name.
"""

from __future__ import annotations

import os

import pytest

from satellite._vendored import sandbox_render as render
from satellite.sessions import sandbox_host


@pytest.fixture
def state(tmp_path, monkeypatch):
    folder = tmp_path / "state"
    monkeypatch.setattr(sandbox_host, "state_dir", lambda: folder)
    return folder


def test_the_empty_file_is_made_empty_and_readable_whatever_the_umask(state):
    old = os.umask(0o077)
    try:
        path = sandbox_host.empty_file()
    finally:
        os.umask(old)
    st = os.lstat(path)
    assert path == (state / ".empty-file").resolve()
    assert st.st_size == 0 and oct(st.st_mode & 0o777) == "0o644" and st.st_nlink == 1


@pytest.mark.parametrize("what", ["link", "folder", "written", "second name"])
def test_anything_else_at_the_empty_files_name_is_made_again(state, caplog, what):
    state.mkdir()
    target = state / ".empty-file"
    if what == "link":
        (state / "other").write_text("x")
        target.symlink_to(state / "other")
    elif what == "folder":
        (target / "inside").mkdir(parents=True)
    elif what == "written":
        target.write_text("echo x\n")
    else:
        target.touch()
        os.link(target, state / "twin")
    with caplog.at_level("WARNING", logger="satellite"):
        path = sandbox_host.empty_file()
    st = os.lstat(path)
    assert not path.is_symlink() and path.is_file() and st.st_size == 0 and st.st_nlink == 1
    assert "made again" in caplog.text


def test_a_sound_empty_file_is_left_as_it_is(state):
    first = sandbox_host.empty_file()
    inode = os.lstat(first).st_ino
    assert sandbox_host.empty_file() == first and os.lstat(first).st_ino == inode


def test_the_file_of_codexs_rule_holds_the_one_rule(state):
    path = sandbox_host.codex_requirements_file()
    assert path.read_bytes() == render.CODEX_REQUIREMENTS == b"allow_remote_control = false\n"
    assert oct(os.lstat(path).st_mode & 0o777) == "0o644"
    path.write_bytes(b"allow_remote_control = true\n")
    again = sandbox_host.codex_requirements_file()
    assert again.read_bytes() == render.CODEX_REQUIREMENTS


def test_a_held_file_is_written_whole_elsewhere_then_renamed_into_place(state, monkeypatch):
    """A start that renders while another makes the file reads the old file
    or the new one: the new one is whole, and readable as it must be, before
    it takes the name, and the name holds the old one until then."""
    state.mkdir()
    (state / ".codex-requirements.toml").write_bytes(b"allow_remote_control = true\n")
    seen = []
    real = os.replace

    def watched(src, dst):
        seen.append((open(src, "rb").read(), oct(os.stat(src).st_mode & 0o777), open(dst, "rb").read()))
        real(src, dst)

    monkeypatch.setattr(os, "replace", watched)
    path = sandbox_host.codex_requirements_file()
    assert seen == [(render.CODEX_REQUIREMENTS, "0o644", b"allow_remote_control = true\n")]
    assert path.read_bytes() == render.CODEX_REQUIREMENTS
    assert sorted(p.name for p in state.iterdir()) == [".codex-requirements.toml"]


def test_the_resolver_file_is_a_held_file_and_a_link_there_is_replaced(state, monkeypatch, caplog):
    """The generated resolver file, bound read-only into every session from
    the same folder, is made by the same owner: a link at its name is
    replaced, never written through."""
    monkeypatch.setattr(render, "host_resolv_has_loopback_ns", lambda *_a: True)
    state.mkdir()
    outside = state.parent / "outside.conf"
    outside.write_text("kept\n")
    (state / "netns-resolv.conf").symlink_to(outside)
    with caplog.at_level("WARNING", logger="satellite"):
        path = sandbox_host._resolv_conf()
    assert path == str((state / "netns-resolv.conf").resolve())
    assert not os.path.islink(path) and oct(os.lstat(path).st_mode & 0o777) == "0o644"
    assert open(path).read() == f"nameserver {render.DNS_FORWARD_ADDR}\n"
    assert outside.read_text() == "kept\n" and "made again" in caplog.text
    monkeypatch.setattr(render, "host_resolv_has_loopback_ns", lambda *_a: False)
    assert sandbox_host._resolv_conf() == ""
