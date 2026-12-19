"""A path on a paired computer names its place from the root: another name the
computer's own system gives a place is refused to a declared argument, a file
tool, a patch and a shell word alike (``services/path_policy_v2._second_name``),
a Mac's path on a disk is judged with the disk and without it (``_below_disk``),
and the same place written from the root meets the rules it always met.

Run: cd proxy && venv/bin/pytest tests/remote/test_second_names.py -v
"""

from __future__ import annotations

import dataclasses

import pytest

from auth.path_policy import SecurityContext, check_tool_access
from core import placement
from services.path_policy_v2 import (
    DOTDOT_REFUSED,
    LINUX_NAME_REFUSED,
    MAC_NAME_REFUSED,
    STREAM_REFUSED,
    WINDOWS_NAME_REFUSED,
    ResolveItem,
    context_from_security,
    resolve_path_batch,
    resolve_path_for_session,
)

_HOMES = {"linux": "/home/dave", "darwin": "/Users/dave", "windows": "C:/Users/dave"}


def _ctx(os_name: str, *, full: bool = True, role: str = "manager", admin_agent: bool = False,
         home: str = "") -> SecurityContext:
    home = home or _HOMES[os_name]
    folder = "/OtoDock/agents" if os_name == "windows" else "/.oto-dock/agents"
    return SecurityContext(
        role=role, username="dave", agent="my-agent", is_admin_agent=admin_agent,
        placement=placement.PlacementCapabilities(
            kind=placement.KIND_USER_REMOTE, machine_id="m", home_dir=home, os=os_name,
            agents_dir=home + folder, allow_full_fs=full))


def _admin(os_name: str, **kw) -> SecurityContext:
    return _ctx(os_name, role="admin", admin_agent=True, **kw)


def _declared(ctx: SecurityContext, path: str) -> list[tuple[str, bool, str]]:
    answers = [resolve_path_batch(context_from_security(ctx), [ResolveItem(raw_path=path, write=write)])[0]
               for write in (False, True)]
    return [(f"declared write={i == 1}", a.allowed, a.error) for i, a in enumerate(answers)]


def _engine(ctx: SecurityContext, path: str) -> list[tuple[str, bool, str]]:
    out = []
    for tool, key in (("Read", "file_path"), ("Write", "file_path"), ("Edit", "file_path"),
                      ("Glob", "path"), ("Grep", "path"), ("view_image", "path")):
        d = check_tool_access(tool, {key: path}, ctx)[0]
        out.append((tool, d.allowed, d.reason))
    # A patch's header is one line.
    for kind in ("Add File", "Update File", "Delete File", "Move to") if "\n" not in path else ():
        d = check_tool_access("apply_patch", {"command": f"*** Begin Patch\n*** {kind}: {path}\n*** End Patch"}, ctx)[0]
        out.append((kind, d.allowed, d.reason))
    return out


def _answers(ctx: SecurityContext, path: str) -> list[tuple[str, bool, str]]:
    """``(door, allowed, why)`` for a declared read and write, the file tools
    and a patch."""
    return _declared(ctx, path) + _engine(ctx, path)


def _shell(ctx: SecurityContext, command: str) -> bool:
    return check_tool_access("Bash", {"command": command}, ctx)[0].allowed


# ───────────────────────── the names ────────────────────────────────────────


_MAC = [
    "/System/Volumes/Data/Users/dave/notes/a.md", "/System/Volumes/Data", "/system/VOLUMES/data/a.md",
    "/\u017fystem/Volumes/Data/a.md", "/.vol/16777233/2/a.md", "/.VOL/1/2", "/.vol", "/.nofollow/Users/dave/a.md",
    "/.resolve/1/Users/dave/a.md", "/Volumes/A/System/Volumes/Data/a.md", "/Volumes/A/.vol/1/2",
    "/Users/dave/a.md/..namedfork/data", "/Users/dave/a.md/..NamedFork/rsrc", "/Volumes/A/a.md/..namedfork/data",
    "/Users/dave/a\nb/..namedfork/data", "/Volumes/A\nB/.vol/1/2",
]
_LINUX = [
    "/proc/self/root/home/dave/a.md", "/proc/self/root", "/proc/1/cwd", "/proc/self/cwd/a.md", "/proc/77/map_files/a",
    "/proc/77/fd/3/a.md", "/proc/self/task/78/root/a.md", "/proc/77/task/78/cwd", "/dev/fd/3/a.md",
]


@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
@pytest.mark.parametrize("path", _MAC)
def test_a_mac_path_is_written_from_the_root(path, full):
    for door, allowed, why in _answers(_ctx("darwin", full=full), path):
        assert not allowed and MAC_NAME_REFUSED in why, (door, why)


@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
@pytest.mark.parametrize("path", _LINUX)
def test_a_linux_path_is_written_from_the_root(path, full):
    for door, allowed, why in _answers(_ctx("linux", full=full), path):
        assert not allowed and LINUX_NAME_REFUSED in why, (door, why)
        assert "pwdx" in why


@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
@pytest.mark.parametrize("path", [
    "C:/Documents and Settings/dave/notes/a.md", "c:\\documents AND settings\\dave", "D:/Documents and Settings/a.md",
    "/Documents and Settings/dave/a.md", "C:/Users/../Documents and Settings/dave/a.md",
    "C:/Documents and Sett\u0131ngs/dave/a.md"])
def test_a_windows_path_is_written_from_users(path, full):
    for door, allowed, why in _answers(_ctx("windows", full=full), path):
        assert not allowed and WINDOWS_NAME_REFUSED in why, (door, why)


@pytest.mark.parametrize("path", ["a.md/..namedfork/data", "/workspace/a.md/..namedfork/rsrc", "~/a.md/..namedfork/data"])
def test_a_files_fork_is_no_place_in_the_agents_folder_either(path):
    for door, allowed, why in _answers(_ctx("darwin"), path):
        assert not allowed and MAC_NAME_REFUSED in why, (door, why)


@pytest.mark.parametrize("os_name, path", [("darwin", _MAC[0]), ("darwin", _MAC[4]), ("darwin", _MAC[12]),
                                           ("linux", _LINUX[0]), ("linux", _LINUX[4])])
def test_an_admin_on_an_admin_agent_writes_it_from_the_root_too(os_name, path):
    sentence = MAC_NAME_REFUSED if os_name == "darwin" else LINUX_NAME_REFUSED
    for full in (True, False):
        for door, allowed, why in _answers(_admin(os_name, full=full), path):
            assert not allowed and sentence in why, (door, why)


@pytest.mark.parametrize("os_name, path", [
    ("darwin", "/System/Volumes"), ("darwin", "/System/Volumes/VM/a.md"), ("darwin", "/System/Volumes/Database/a.md"),
    ("darwin", "/Users/dave/System/Volumes/Data/b.md"), ("darwin", "/System/Library/Fonts/a.ttf"),
    ("darwin", "/opt/.vol/a.md"), ("darwin", "/proc/self/root/a.md"), ("darwin", "/dev/fdx"), ("darwin", "/dev/stdinx"),
    ("linux", "/proc/cpuinfo"), ("linux", "/proc/self/status"), ("linux", "/proc/1/cmdline"), ("linux", "/proc/self"),
    ("linux", "/proc/sys/kernel/hostname"), ("linux", "/proc/self/task/78/comm"), ("linux", "/proc/self/fdinfo/1"),
    ("linux", "/proc/self/task"), ("linux", "/proc/sys/kernel/root"), ("linux", "/proc/self/task/78/net/cwd"),
    ("linux", "/home/dave/proc/self/root/a.md"), ("linux", "/Proc/self/root/a.md"),
    ("linux", "/dev/null"), ("linux", "/dev/fd0"), ("linux", "/dev/stdinx"), ("linux", "/System/Volumes/Data/a.md"),
    ("linux", "/volumes/a/proc/self/root/a.md"), ("linux", "/volumes/a/dev/fd/3/a.md"),
    ("linux", "/Volumes/A/Users/a.md"), ("linux", "/Volumes/A/home/dave/.oto-dock/satellite.conf"),
    ("linux", "/workspace/proc/self/root/a.md"), ("linux", "proc/self/cwd/a.md"),
    ("linux", "dev/stdin"), ("windows", "C:/proc/self/root/a.md"), ("windows", "C:/System/Volumes/Data/a.md"),
    ("windows", "C:/Users/dave/Documents and Settings/a.md"), ("windows", "C:/Documents/a.md"),
    ("linux", "/Documents and Settings/a.md"), ("windows", "Documents and Settings/a.md"),
])
def test_an_ordinary_name_stays(os_name, path):
    for door, allowed, why in _declared(_ctx(os_name), path):
        assert allowed, (door, why)
    assert check_tool_access("Read", {"file_path": path}, _ctx(os_name))[0].allowed


# ───────────────────────── a Mac's disks ────────────────────────────────────


@pytest.mark.parametrize("path", [
    "/Volumes/Old Mac/Users/erin/a.md", "/volumes/old mac/USERS/erin/a.md", "/Volumes/USB/photos/a.png", "/Volumes/USB",
    "/Volumes", "/Volumes/USB/workspace/a.md", "/Volumes/USB/users/erin/a.md", "/Volumes/USB/config/a.md",
    "/Volumes/Macintosh HD/Users/dave/notes/a.md", "/Volumes/A/Volumes/B/c.md", "/Users/dave/Volumes/A/Users/b.md",
])
def test_another_disks_ordinary_files_stay(path):
    for door, allowed, why in _answers(_ctx("darwin"), path):
        # A patch and a write at a disk's own root are the policy's, not the name's.
        assert allowed or path.count("/") < 3, (door, why)
    assert _shell(_ctx("darwin"), f"cat '{path}'")


_OWN = [
    "{home}/.oto-dock/satellite.conf", "{home}/.oto-dock/agents/other/workspace/a.md", "{home}/.oto-dock",
    "{home}/.oto-dock/agents/my-agent/workspace/a.md", "{home}/.oto-dock/agents/my-agent/users/bob/workspace/a.md",
]


@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
@pytest.mark.parametrize("disk", ["/Volumes/Macintosh HD", "/volumes/MACINTOSH hd", "/Volumes/A/Volumes/Macintosh HD",
                                  "/Volumes/Mac\nintosh", "/Volumes/A/Volumes/B/Volumes/C"])
@pytest.mark.parametrize("home", ["/Users/dave", "/var/root"])
@pytest.mark.parametrize("place", _OWN)
def test_a_protected_place_is_refused_by_a_disks_name_too(full, disk, home, place):
    path = disk + place.format(home=home)
    for ctx in (_ctx("darwin", full=full, home=home), _admin("darwin", full=full, home=home)):
        for door, allowed, why in _answers(ctx, path):
            assert not allowed and why, (door, path)
        if "\n" not in path:
            assert not _shell(ctx, f"cat '{path}'"), path
    if full:
        for door, _allowed, why in _answers(_admin("darwin", home=home), path):
            assert "OtoDock folder" in why or MAC_NAME_REFUSED in why, (door, why)


_SESSIONS = [dict(role=role, username=name, kind=kind, is_admin_agent=admin_agent)
             for role in ("viewer", "contributor", "editor", "manager", "admin")
             for name in ("dave", "alice", "")
             for kind in (placement.KIND_USER_REMOTE, placement.KIND_ADMIN_REMOTE)
             for admin_agent in (False, True)]


def _session(os_name: str, full: bool, kw: dict, home: str = "") -> SecurityContext:
    ctx = _ctx(os_name, full=full, home=home)
    return dataclasses.replace(
        ctx, role=kw["role"], username=kw["username"], is_admin_agent=kw["is_admin_agent"],
        placement=dataclasses.replace(ctx.placement, kind=kw["kind"]))


@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
@pytest.mark.parametrize("kw", _SESSIONS, ids=lambda kw: "-".join(str(v) for v in kw.values()))
def test_a_path_in_the_sessions_form_gets_what_it_gets_on_linux(full, kw):
    """Every kind of session, every folder of the agent: a Mac answers as a
    computer whose disk keeps case, where the text has one reading."""
    mac, linux = _session("darwin", full, kw), _session("linux", full, kw)
    paths = [f"{head}{rest}" for head in ("/workspace", "/knowledge", "/config", "/users/dave", "/users/alice",
                                          "/users/dave/workspace", "/users/alice/workspace", "/users/dave/context")
             for rest in ("", "/a.md", "/x/b.md", "/.hidden/c.md", "/oto-dock/d.md")]
    for path in paths:
        for write in (False, True):
            got, want = (resolve_path_for_session(context_from_security(c), path, writing=write) for c in (mac, linux))
            assert (got.allowed, got.error, got.protected, got.sandbox_relative) == (
                want.allowed, want.error, want.protected, want.sandbox_relative), path
            assert got.access_path.replace("/Users/dave/", "/home/dave/") == want.access_path, path
        for tool in ("Read", "Write"):
            got, want = (check_tool_access(tool, {"file_path": path}, c) for c in (mac, linux))
            assert got[0].allowed == want[0].allowed, (tool, path)
        assert _shell(mac, f"cat {path}") == _shell(linux, f"cat {path}"), path


@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
def test_a_terminals_session_gets_for_a_path_in_the_sessions_form_what_it_gets_on_linux(full):
    """A session an ``otodock`` command started in a folder of the computer."""
    answers = []
    for os_name in ("darwin", "linux"):
        home = _HOMES[os_name]
        policy = dataclasses.replace(context_from_security(_ctx(os_name, full=full)), work_cwd=f"{home}/project",
                                     session_allowed_roots=(f"{home}/project",))
        answers.append([
            (a.allowed, a.error, a.protected, a.sandbox_relative, a.access_path.replace(home, "~"))
            for path in ("/workspace/a.md", "/users/dave/workspace/a.md", "/users/dave/a.md", "/users/bob/workspace/a.md",
                         "/knowledge/a.md", "/config/a.md", "a.md", "../a.md", f"{home}/project/a.md")
            for a in (resolve_path_for_session(policy, path, writing=w) for w in (False, True))])
    assert answers[0] == answers[1]


@pytest.mark.parametrize("place", ["{home}/.oto-dock", "{home}/.oto-dock/satellite.conf", "{home}/.OTO-dock/a.md",
                                   "{home}/.oto-dock/agents/other/workspace/a.md",
                                   "{home}/.oto-dock/agents/my-agent/workspace/a.md",
                                   "{home}/.oto-dock/agents/my-agent/users/bob/workspace/a.md"])
@pytest.mark.parametrize("home", ["/users/dave", "/users/DAVE"])
@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
def test_a_text_that_is_also_a_macs_own_protected_place_is_refused(full, home, place):
    path = place.format(home=home)
    for ctx in (*(_ctx("darwin", full=full, role=r) for r in ("viewer", "contributor", "editor", "manager", "admin")),
                _admin("darwin", full=full)):
        for door, allowed, why in _answers(ctx, path):
            assert not allowed and why, (door, why)
        assert not _shell(ctx, f"cat '{path}'"), path


def test_a_macs_agents_root_and_mcp_folder_are_read_wherever_they_are():
    ctx = _ctx("darwin")
    ctx = dataclasses.replace(ctx, placement=dataclasses.replace(
        ctx.placement, agents_dir="/Users/dave/agents-root", mcps_dir="/Users/dave/mcp-folder"))
    for path in ("/users/dave/agents-root/other/workspace/a.md", "/users/dave/agents-root", "/users/dave/mcp-folder/x/a.py",
                 "/Users/dave/agents-root/other/workspace/a.md", "/Users/dave/mcp-folder/x/a.py"):
        answer = resolve_path_for_session(context_from_security(ctx), path)
        assert not answer.allowed and answer.protected, path
    for path in ("/users/dave/workspace/a.md", "/users/dave/agents-rooted/a.md", "/workspace/agents-root/a.md"):
        assert resolve_path_for_session(context_from_security(ctx), path).allowed, path


def test_a_linux_home_named_as_a_folder_of_the_session_keeps_the_agents_own_tree_to_a_shell():
    """A disk that keeps case has one reading of the text."""
    ctx = _ctx("linux", home="/workspace")
    path = "/workspace/.oto-dock/agents/my-agent/workspace/a.md"
    assert _shell(ctx, f"cat {path}")
    answer = resolve_path_for_session(context_from_security(ctx), path)
    assert answer.allowed and answer.sandbox_relative == path


_OWN_STATE = "the machine's own OtoDock folder and agents root are not available to sessions"


@pytest.mark.parametrize("os_name, path", [
    ("linux", "/home/dave/.oto-dock/satellite.conf"), ("windows", "C:/Users/dave/OtoDock/satellite.conf"),
    ("darwin", "/Users/dave/.oto-dock/satellite.conf"), ("darwin", "/users/dave/.oto-dock/satellite.conf"),
    ("darwin", "/Users/dave/.oto-dock/agents/other/workspace/a.md"),
])
def test_the_programs_folder_is_refused_by_one_sentence(os_name, path):
    for ctx in (_ctx(os_name), _ctx(os_name, full=False), _admin(os_name)):
        answer = resolve_path_for_session(context_from_security(ctx), path)
        assert (answer.allowed, answer.error) == (False, _OWN_STATE), path


def test_the_sessions_own_folder_by_a_macs_other_spelling_names_the_way_to_write_it():
    d = check_tool_access("Read", {"file_path": "/users/dave/.oto-dock/agents/my-agent/workspace/a.md"}, _admin("darwin"))[0]
    assert MAC_NAME_REFUSED in d.reason
    d = check_tool_access("Read", {"file_path": "/users/dave/.oto-dock/satellite.conf"}, _admin("darwin"))[0]
    assert "OtoDock folder" in d.reason
    # Another agent's tree is no place to write from the root.
    for path in ("/users/dave/.oto-dock/agents/other/workspace/a.md", "/users/dave/.oto-dock/agents/my-agent-2/a.md"):
        answer = resolve_path_for_session(context_from_security(_ctx("darwin")), path)
        assert answer.error == _OWN_STATE, path
    # The same texts on a disk that keeps case are a place in the session's own folder.
    assert resolve_path_for_session(context_from_security(_ctx("linux")), "/users/dave/.oto-dock/a.md").sandbox_relative


def test_a_disks_name_is_read_for_every_refusal_on_a_whole_disk(monkeypatch):
    """A rule that refuses the place without the disk, whatever it is."""
    from services import path_policy_v2 as ppv2
    monkeypatch.setattr(ppv2, "_protected_path_denial", lambda p, writing, **_: "no" if p == "/notes/a.md" else "")
    assert not ppv2.resolve_path_for_session(context_from_security(_ctx("darwin")), "/Volumes/A/notes/a.md").allowed
    assert ppv2.resolve_path_for_session(context_from_security(_ctx("darwin")), "/Volumes/A/notes/b.md").allowed


def test_a_disks_name_is_read_as_the_write_it_is(monkeypatch):
    """A rule that refuses the place to a write alone."""
    from services import path_policy_v2 as ppv2
    monkeypatch.setattr(ppv2, "_protected_path_denial", lambda p, writing, **_: "no" if writing and p == "/notes/a.md" else "")
    ctx = context_from_security(_ctx("darwin"))
    assert [ppv2.resolve_path_for_session(ctx, "/Volumes/A/notes/a.md", writing=w).allowed for w in (False, True)] == [
        True, False]


def test_a_disks_name_is_read_once_for_each_disk():
    ctx = _ctx("darwin")
    for path in ("/Volumes/A/.ssh/id_ed25519", "/Volumes/A/Volumes/B/Users/dave/.oto-dock/satellite.conf"):
        for _door, allowed, why in _answers(ctx, path):
            assert not allowed, why


def _refused_before_it_is_read_again(paths: list[str], full: bool, monkeypatch) -> None:
    from services import path_policy_v2 as ppv2
    readings = []
    below = ppv2._below_disk
    monkeypatch.setattr(ppv2, "_below_disk", lambda *a: readings.append(a) or below(*a))
    for path in paths:
        for ctx in (_ctx("darwin", full=full), _admin("darwin", full=full)):
            for door, allowed, why in _answers(ctx, path):
                assert not allowed and MAC_NAME_REFUSED in why, (door, why)
            assert not _shell(ctx, f"cat {path}")
    assert readings == []


@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
def test_a_path_of_many_disks_is_refused_before_it_is_read_again(full, monkeypatch):
    _refused_before_it_is_read_again(["".join(f"/Volumes/d{i}" for i in range(disks)) + "/a.md" for disks in (9, 10)],
                                     full, monkeypatch)
    eight = "".join(f"/Volumes/d{i}" for i in range(8))
    for path in (f"{eight}/a.md", f"{eight}/x/Volumes/d8/a.md", eight):
        assert resolve_path_for_session(context_from_security(_ctx("darwin")), path).allowed, path
    assert not resolve_path_for_session(context_from_security(_ctx("darwin")),
                                        f"{eight}/Users/dave/.oto-dock/satellite.conf").allowed
    assert resolve_path_for_session(context_from_security(_ctx("linux")), "/volumes/d" * 20).allowed


def _every_name(pattern) -> list[str]:
    """Every text a names' pattern matches, its any-part written as NUL."""
    import re._constants as op
    from re import _parser

    def expand(items) -> list[str]:
        texts = [""]
        for kind, arg in items:
            if kind is op.LITERAL:
                got = [chr(arg)]
            elif kind is op.IN:
                assert all(k is op.LITERAL for k, _v in arg), arg
                got = [chr(v) for _k, v in arg]
            elif kind is op.BRANCH:
                got = [t for branch in arg[1] for t in expand(branch)]
            elif kind is op.SUBPATTERN:
                got = expand(arg[3])
            elif kind is op.MAX_REPEAT and arg[:2] == (0, 1):
                got = ["", *expand(arg[2])]
            else:
                # A part of any letters, and no other repeat.
                assert kind is op.MAX_REPEAT and arg[0] == 1 and arg[1] is op.MAXREPEAT, (kind, arg)
                assert list(arg[2]) == [(op.NOT_LITERAL, ord("/"))], arg
                got = ["\0"]
            texts = [t + g for t in texts for g in got]
        return texts
    return expand(_parser.parse(pattern))


def test_no_name_is_deeper_or_longer_than_the_walk_reads():
    from services import path_policy_v2 as ppv2
    names = {family: _every_name(pattern.pattern) for family, (pattern, _why) in ppv2._SECOND_NAMES.items()}
    assert {family: len(texts) for family, texts in names.items()} == {"darwin": 8, "linux": 12, "windows": 1}
    parts = [text.split("/")[1:] for texts in names.values() for text in texts]
    assert max(map(len, parts)) == ppv2._NAME_PARTS
    assert max(len(word) for p in parts for word in p) < ppv2._NAME_LETTERS
    for family, texts in names.items():
        for text in texts:
            path = text.replace("\0", "x" * 100)
            for spelled in (path, path + "/a" * 50, path.replace("/", "//./") if family != "windows" else path):
                assert resolve_path_for_session(context_from_security(_ctx(family)), spelled).allowed is False, spelled


@pytest.mark.parametrize("os_name", ["linux", "darwin", "windows"])
def test_a_long_part_is_no_name_by_how_it_begins(os_name):
    """The walk keeps a part's first letters alone."""
    names = {"linux": "/proc/1/{0}", "darwin": "/{0}", "windows": "C:/{0}"}[os_name]
    for word in ("cwd", "root", ".vol", "documents and settings", "dev"):
        path = names.format(word + "x" * 200)
        assert resolve_path_for_session(context_from_security(_ctx(os_name)), path).allowed, path
    assert resolve_path_for_session(context_from_security(_ctx("linux")), f"/proc/{'9' * 200}/status").allowed
    assert not resolve_path_for_session(context_from_security(_ctx("linux")), f"/proc/{'9' * 200}/cwd/a").allowed


@pytest.mark.parametrize("os_name, path", [
    ("linux", "/home/dave" + "/a" * 20000), ("darwin", "/Users/dave" + "/a" * 20000),
    ("windows", "C:/Users/dave" + "/a" * 20000), ("darwin", "/Volumes/d" * 8 + "/a" * 5000),
    ("linux", "/" + "a" * 1000000 + "/b/.." * 20000), ("darwin", "/" + "a" * 1000000 + "/b/.." * 20000),
], ids=["linux", "mac", "windows", "mac-eight-disks", "linux-long-name", "mac-long-name"])
def test_the_walk_takes_no_longer_than_the_path_grows(os_name, path):
    """The best of three, by the process's own clock: about 50 ms each."""
    import time
    policy, took = context_from_security(_ctx(os_name)), []
    for _ in range(3):
        start = time.process_time()
        resolve_path_for_session(policy, path)
        took.append(time.process_time() - start)
    assert min(took) < 0.8, took


def test_a_files_fork_is_read_by_its_own_part_at_any_depth():
    for path in ("/Users/dave" + "/a" * 40 + "/..namedfork", "/Users/dave/a.md/..NAMEDFORK/data/x/y/z",
                 "/Volumes/d" * 8 + "/a" * 40 + "/..namedfork/rsrc", "a/b/c/d/e/f/..namedfork/data",
                 "a/..namedfork/../b.md", "~/a/..namedfork/../b.md", "/Volumes/A/a.md/..namedfork/../b.md"):
        answer = resolve_path_for_session(context_from_security(_ctx("darwin")), path)
        assert not answer.allowed and answer.error == MAC_NAME_REFUSED, path
    for path in ("/Users/dave/a..namedfork", "/Users/dave/..namedforks/a", "/Users/dave/..namedfork.txt"):
        assert resolve_path_for_session(context_from_security(_ctx("darwin")), path).allowed, path
    for os_name, path in (("linux", "/home/dave/a/..namedfork/data"), ("windows", "C:/Users/dave/a/..namedfork/data")):
        assert resolve_path_for_session(context_from_security(_ctx(os_name)), path).allowed, path


def test_a_mac_whose_home_is_on_another_disk_keeps_it():
    """The computer names its own folders by that disk. Another disk's
    ordinary files stay, and its own folders stay refused by every name."""
    for full in (True, False):
        ctx = _ctx("darwin", full=full, home="/Volumes/Big Disk/Users/dave")
        for path in ("/Volumes/Big Disk/Users/dave/notes/a.md", "/volumes/big disk/users/dave/notes/a.md",
                     "/workspace/a.md", "~/notes/a.md"):
            assert check_tool_access("Read", {"file_path": path}, ctx)[0].allowed, path
        refused = [f"{ctx.placement.agents_dir}/other/workspace/a.md", f"{ctx.placement.home_dir}/.oto-dock/satellite.conf"]
        for path in (*refused, *(f"/Volumes/Macintosh HD{p}" for p in refused)):
            d = check_tool_access("Read", {"file_path": path}, ctx)[0]
            assert not d.allowed, path
        assert check_tool_access("Write", {"file_path": f"{ctx.placement.agents_dir}/my-agent/workspace/a.md"}, ctx)[0].allowed
    ctx = _ctx("darwin", home="/Volumes/Big Disk/Users/dave")
    assert check_tool_access("Read", {"file_path": "/Volumes/Other/Users/erin/a.md"}, ctx)[0].allowed


@pytest.mark.parametrize("os_name", ["linux", "darwin", "windows"])
@pytest.mark.parametrize("role, place, read, write", [
    ("manager", "{home}/notes/a.md", True, True),
    ("manager", "{tree}/workspace/a.md", True, True),
    ("manager", "{tree}/users/bob/workspace/a.md", False, False),
    ("manager", "{agents}/other/workspace/a.md", False, False),
    ("editor", "{tree}/config/a.md", False, False),
    ("viewer", "{tree}/knowledge/a.md", True, False),
])
def test_the_place_written_from_the_root_is_judged_as_it_was(os_name, role, place, read, write):
    ctx = _ctx(os_name, role=role)
    agents = ctx.placement.agents_dir
    path = place.format(home=ctx.placement.home_dir, agents=agents, tree=f"{agents}/my-agent")
    assert check_tool_access("Read", {"file_path": path}, ctx)[0].allowed is read
    assert check_tool_access("Write", {"file_path": path}, ctx)[0].allowed is write


# ───────────────────────── a '..' before the fold ───────────────────────────


@pytest.mark.parametrize("os_name", ["linux", "darwin"])
@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
@pytest.mark.parametrize("path", ["{home}/a/../b.md", "{home}/..", "/var/run/../home/a.md", "/workspace/a/../b.md",
                                  "/{home}/a/..//b.md", "/usr/../{home}/a.md"])
def test_a_file_tools_and_a_patchs_path_from_the_root_holds_no_dotdot(os_name, full, path):
    path = path.replace("{home}", _HOMES[os_name])
    for ctx in (_ctx(os_name, full=full), _admin(os_name, full=full)):
        for door, allowed, why in _engine(ctx, path):
            assert not allowed and DOTDOT_REFUSED in why, (door, why)


@pytest.mark.parametrize("os_name", ["linux", "darwin", "windows"])
@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
@pytest.mark.parametrize("path", ["~/a/../b.md", "~/..", "~/../x/a.png", "~/a/..//b.md", "~/./../b.md", "~dave/../b.md"])
def test_a_file_tools_and_a_patchs_path_from_the_home_holds_no_dotdot(os_name, full, path):
    ctxs = [_ctx(os_name, full=full, role=role) for role in ("viewer", "contributor", "editor", "manager", "admin")]
    for ctx in (*ctxs, _admin(os_name, full=full)):
        for door, allowed, why in _engine(ctx, path):
            assert not allowed and DOTDOT_REFUSED in why, (door, why)


@pytest.mark.parametrize("path", ["~\\a\\..\\b.md", "~/a\\../b.md", "~\\..\\b.md"])
def test_a_windows_path_from_the_home_holds_no_dotdot_by_its_own_separator(path):
    for ctx in (_ctx("windows"), _ctx("windows", full=False), _admin("windows")):
        for door, allowed, why in _engine(ctx, path):
            assert not allowed and DOTDOT_REFUSED in why, (door, why)


def test_a_path_from_the_home_with_no_dotdot_stays():
    for os_name in ("linux", "darwin", "windows"):
        for path in ("~/notes/a.md", "~/a..b/c.md", "~/..a/c.md", "~/.config/a.md"):
            assert check_tool_access("Read", {"file_path": path}, _ctx(os_name))[0].allowed, (os_name, path)
    local = SecurityContext(role="manager", username="dave", agent="my-agent", is_admin_agent=False)
    assert DOTDOT_REFUSED not in check_tool_access("Read", {"file_path": "~/a/../b.md"}, local)[0].reason


def test_a_relative_path_and_a_declared_value_keep_their_dotdot():
    for os_name in ("linux", "darwin"):
        home = _HOMES[os_name]
        ctx = _ctx(os_name)
        assert all(allowed for _door, allowed, _why in _declared(ctx, f"{home}/notes/../a.md"))
        assert check_tool_access("Read", {"file_path": "notes/../a.md"}, ctx)[0].allowed
        assert resolve_path_batch(context_from_security(ctx), [ResolveItem(raw_path="~/notes/../a.md")])[0].access_path == (
            f"{home}/a.md")
        assert resolve_path_batch(context_from_security(ctx), [ResolveItem(raw_path=f"{home}/notes/../a.md")])[0].access_path == (
            f"{home}/a.md")
    for os_name, path in (("windows", "C:/Users/dave/notes/../a.md"), ("windows", "/Users/dave/notes/../a.md")):
        assert check_tool_access("Read", {"file_path": path}, _ctx(os_name))[0].allowed, path
    local = SecurityContext(role="manager", username="dave", agent="my-agent", is_admin_agent=False)
    assert check_tool_access("Read", {"file_path": "/workspace/a/../b.md"}, local)[0].allowed


@pytest.mark.parametrize("os_name", ["linux", "darwin", "windows"])
@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
def test_a_dotdot_that_folds_into_the_programs_folder_is_refused_at_both_doors(os_name, full):
    for ctx in (_ctx(os_name, full=full), _admin(os_name, full=full)):
        agents = ctx.placement.agents_dir
        for path in (f"{agents}/../satellite.conf", f"{agents}/my-agent/../../satellite.conf",
                     f"{agents}/my-agent/workspace/../../../satellite.conf"):
            for door, allowed, why in _answers(ctx, path):
                assert not allowed and why, (door, why)
            for door, allowed, why in _declared(ctx, path):
                assert not allowed and "OtoDock folder" in why, (door, why)


@pytest.mark.parametrize("os_name, path", [
    ("darwin", "/System/Library/../Volumes/Data/a.md"), ("darwin", "/Users/dave/../../System/Volumes/Data/a.md"),
    ("darwin", "/dev/shm/../stdin"), ("darwin", "/dev/shm/../fd/3/a.md"), ("linux", "/dev/shm/../stdout"),
    ("linux", "/dev/shm/../fd/3"), ("darwin", "/Volumes/A/../Users/dave/a.md"), ("darwin", "/Volumes/A/b/../../c"), ("darwin", "/Volumes/A/b/../.vol/1"),
    ("linux", "/proc/self/root/../a.md"), ("linux", "/proc/self/../77/root/a.md"), ("linux", "/proc/net/../root/a.md"),
    ("linux", "/proc/thread-self/../../a.md"), ("linux", "/home/dave/../../proc/self/cwd/a.md"),
    ("linux", "//proc/../proc/self/cwd"),
])
def test_a_dotdot_past_a_systems_link_is_read_as_it_is_walked(os_name, path):
    sentence = MAC_NAME_REFUSED if os_name == "darwin" else LINUX_NAME_REFUSED
    for ctx in (_ctx(os_name), _ctx(os_name, full=False), _admin(os_name)):
        for door, allowed, why in _declared(ctx, path):
            assert not allowed and sentence in why, (door, why)
        assert not _shell(ctx, f"cat {path}")


def test_a_dotdot_deeper_on_a_macs_disk_stays():
    for path, place in (("/Volumes/A/b/../c.md", "/Volumes/A/c.md"), ("/Volumes/A/b/c/../../d.md", "/Volumes/A/d.md")):
        answers = resolve_path_batch(context_from_security(_ctx("darwin")), [ResolveItem(raw_path=path, write=w)
                                                                             for w in (False, True)])
        assert [a.allowed for a in answers] == [True, True] and answers[0].access_path == place, path
        assert _shell(_ctx("darwin"), f"cat {path}")


def test_a_terminals_folder_is_part_of_the_path_as_it_is_walked():
    policy = dataclasses.replace(context_from_security(_ctx("linux")), work_cwd="/home/dave/project")
    for path in ("../../../proc/self/cwd/a.md", "../../../proc/self/root/../a.md"):
        answer = resolve_path_for_session(policy, path)
        assert not answer.allowed and answer.protected and answer.error == LINUX_NAME_REFUSED
    assert resolve_path_for_session(policy, "../notes/a.md").access_path == "/home/dave/notes/a.md"
    policy = dataclasses.replace(policy, work_cwd="/proc/self")
    for path in ("cwd/a.md", "cwd/../a.md", "task/78/root/../../a.md"):
        assert resolve_path_for_session(policy, path).error == LINUX_NAME_REFUSED, path
    assert resolve_path_for_session(policy, "status").access_path == "/proc/self/status"
    assert resolve_path_for_session(policy, "fd").error == STREAM_REFUSED
    assert resolve_path_for_session(policy, "fd", shell_word=True).allowed


# ───────────────────────── a process's streams ──────────────────────────────


_STREAMS = {
    "darwin": ["/dev/fd", "/dev/fd/", "/dev/fd/3", "/dev/./fd/3", "/dev/stdin", "/dev/stdout", "/dev/stderr"],
    "linux": ["/dev/fd", "/dev/fd/", "/dev/fd/3", "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/./stdout",
              "/proc/self/fd/3", "/proc/thread-self/fd/3", "/proc/77/fd", "/proc/77/fd/", "/proc/77/task/78/fd/3",
              "/proc/77/task/78/fd", "/proc/77/map_files", "/proc/self/fd"],
}


@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
@pytest.mark.parametrize("os_name, path", [(o, p) for o, paths in _STREAMS.items() for p in paths])
def test_a_process_stream_is_no_path_of_a_tools(os_name, path, full):
    for ctx in (_ctx(os_name, full=full), _admin(os_name, full=full)):
        for door, allowed, why in _answers(ctx, path):
            assert not allowed, door
            # Home alone, the policy's own refusal of the place comes first.
            assert STREAM_REFUSED in why or not full, (door, why)


@pytest.mark.parametrize("path", ["/dev/fd", "/dev/fd/3", "/dev/stdin", "/proc/77/fd", "C:/dev/stdin"])
def test_windows_has_no_stream_by_these_names(path):
    for ctx in (_ctx("windows"), _admin("windows")):
        assert STREAM_REFUSED not in check_tool_access("Read", {"file_path": path}, ctx)[0].reason
        assert check_tool_access("Read", {"file_path": path}, ctx)[0].allowed, path
    for door, _allowed, why in _declared(_ctx("windows"), path):
        assert STREAM_REFUSED not in why, (door, why)


def test_a_shell_reads_and_lists_a_process_streams():
    """A manager and an admin: the rule does not turn on the role."""
    for ctx in (_ctx("linux"), _admin("linux")):
        for command in ("ls /proc/77/fd", "ls -l /proc/77/fd/", "find /proc/77/fd -type l", "ls /proc/77/task/78/fd",
                        "ls /proc/77/map_files", "ls /proc/self/fd", "ls /dev/fd", "ls -l /dev/fd/",
                        "echo x | tee /proc/self/fd/2", "echo x > /dev/fd/2", "tail -f /proc/77/fd/1",
                        "cat /dev/stdin", "echo x > /dev/stderr"):
            assert _shell(ctx, command), command
        for command in ("ls /proc/77/root", "cat /proc/77/root/etc/hosts", "readlink /proc/77/cwd", "cat /proc/self/cwd/a.md",
                        "cat /proc/77/map_files/a", "ls /proc/77/fd/3/a", "ls /proc/77/task/78/root",
                        "ls /proc/abc/fd", "ls /proc/abc/map_files", "cat /proc/abc/fd/3", "ls /proc/77/fd/*",
                        "ls /proc/77/fd/../cwd"):
            assert not _shell(ctx, command), command
    for ctx in (_ctx("darwin"), _admin("darwin")):
        for command in ("ls /dev/fd", "ls -l /dev/fd/", "ls /System/Volumes", "ls -lh /System/Volumes/VM",
                        "cat /Volumes/Old/Users/erin/a.md"):
            assert _shell(ctx, command), command
        for command in ("du -sh /System/Volumes/Data", "cat /.vol/1/2", "cat /Users/dave/a.md/..namedfork/rsrc"):
            assert not _shell(ctx, command), command


# The row whose path the check of a supported release does not read in a
# straight line in a shell's command: the command check's private kit holds
# it (tests/auth/test_check_time.py), and the row skips without the kit.
@pytest.mark.parametrize("full", [True, False], ids=["whole-disk", "home-alone"])
def test_a_path_the_private_kit_holds_is_refused_before_it_is_read_again(full, monkeypatch):
    from tests.auth.test_check_time import private
    rows = private()["floor"]["test_second_names"]
    _refused_before_it_is_read_again(["".join(piece * times for piece, times in row["line"]) for row in rows],
                                     full, monkeypatch)
