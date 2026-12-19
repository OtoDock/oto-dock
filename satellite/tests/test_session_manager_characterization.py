"""Characterization (golden-master) suite for ``sessions/session_manager.py``
(``SessionManager``) on a paired computer.

It records what the module answers today: the frame types it handles, what every
session-manager name the satellite's own readers reach resolves to, the keys of
the capabilities report, the satellite-host path rules over a corpus of paths,
and the frames ``request_manifest``, ``file_push``, ``file_stat`` and
``check_session_resumable`` send to a fake link. Moving the class's bodies into
modules of their own keeps every answer, so the same goldens pass after the
move. A later change of an answer records its golden again
(``CHARACTERIZATION_WRITE=1``) and says why in its commit. The fakes sit on
other modules' attributes alone (``pathlib``, ``tempfile``, ``shutil``,
``psutil``, ``satellite.config``, the policy cache, the credential exit, the
file sync's open), never on a name the session manager module binds.
"""

import ast
import base64
import copy
import difflib
import hashlib
import inspect
import json
import os
import pathlib
import re
import shutil
import tempfile
import textwrap
from types import SimpleNamespace

import pytest

import satellite
from satellite import config
from satellite._vendored import sync_rules
from satellite.config import SatelliteConfig
from satellite.host import satellite_policy
from satellite.sessions import credential_exit
from satellite.sessions.session_manager import (
    SessionManager,
    _check_satellite_host_policy,
    _validate_satellite_host_path,
)
from satellite.transport import file_sync, ws_client

# -- the golden compare ------------------------------------------------------

GOLD = pathlib.Path(__file__).parent / "fixtures" / "characterization" / "session_manager"
WRITE = os.environ.get("CHARACTERIZATION_WRITE") == "1"


def _dump(value) -> str:
    return json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def check_golden(name: str, got) -> None:
    """``got`` dumped as sorted, indented JSON, compared with ``<name>.json``
    byte for byte; ``CHARACTERIZATION_WRITE=1`` writes it and fails once."""
    path = GOLD / f"{name}.json"
    text = _dump(got)
    if WRITE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        pytest.fail(f"golden {name} written; run again without CHARACTERIZATION_WRITE")
    assert path.exists(), f"no golden for {name}: write it with CHARACTERIZATION_WRITE=1"
    want = path.read_text(encoding="utf-8")
    if want != text:
        diff = "".join(difflib.unified_diff(
            want.splitlines(True), text.splitlines(True), "golden", "live", n=4))
        pytest.fail(f"{name} drifted from its golden. A refactor changes no golden: find what "
                    f"moved. A change you mean: run with CHARACTERIZATION_WRITE=1 and say why "
                    f"in the commit.\n{diff[:30000]}")


# -- the fake world ----------------------------------------------------------

_T_NS = 1_700_000_000 * 10**9  # every fixture file's mtime


class RecordingLink:
    """The link the handlers answer on: every frame, with its lane."""

    def __init__(self):
        self.sent: list = []

    async def enqueue_send(self, msg):
        self.sent.append(["send", copy.deepcopy(msg)])

    async def enqueue_bulk(self, msg):
        self.sent.append(["bulk", copy.deepcopy(msg)])
        return True


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A home, a temp folder and the OtoDock state under ``tmp_path``, home-only
    policy, and a session manager over them."""
    home = tmp_path / "home"
    systmp = tmp_path / "systmp"
    home.mkdir()
    systmp.mkdir()
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(tempfile, "tempdir", str(systmp))
    monkeypatch.setattr(satellite_policy, "is_full_fs_allowed", lambda: False)
    state = config.otodock_dir()
    cfg = SatelliteConfig(
        machine_id="char-machine", machine_secret="char-secret",
        platform_url="ws://localhost:8400/v1/satellite",
        agents_dir=state / "agents", mcps_dir=state / "mcps",
    )
    uid = f"claude-{os.getuid()}" if hasattr(os, "getuid") else "claude"
    subs = sorted({str(tmp_path.resolve()), str(tmp_path)}, key=len, reverse=True)

    def mask(value):
        if isinstance(value, str):
            for s in subs:
                value = value.replace(s, "<TMP>")
            if hasattr(os, "getuid"):  # the runtime root's account number
                value = re.sub(re.escape(uid) + r"(?![0-9])", "claude-<UID>", value)
            return value
        if isinstance(value, dict):
            return {k: mask(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [mask(v) for v in value]
        return value

    return SimpleNamespace(tmp=tmp_path, home=home, systmp=systmp, state=state,
                           config=cfg, sm=SessionManager(cfg), mask=mask,
                           runtime=systmp / uid)


def _write(path: pathlib.Path, data: bytes) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(_T_NS, _T_NS))
    return path


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


# -- what the frames and the readers reach by name ---------------------------

def _resolution(sm: SessionManager, name: str) -> dict:
    """Where ``name`` resolves (the class, or the instance alone) and what it is."""
    if hasattr(SessionManager, name):
        on = "class"
    elif name in vars(sm):
        on = "instance"
    else:
        return {"on": "absent"}
    value = getattr(sm, name)
    if inspect.iscoroutinefunction(value):
        kind = "coroutine function"
    elif inspect.isroutine(value):
        kind = "function"
    else:
        return {"on": on, "kind": type(value).__name__}
    return {"on": on, "kind": kind, "params": list(inspect.signature(value).parameters)}


def _sm_reads(source: str) -> list:
    """The names read off the session manager (``self.sm.<name>`` or
    ``sm.<name>``) in ``source``, in source order, each once."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Attribute):
            continue
        base = node.value
        if (isinstance(base, ast.Name) and base.id == "sm") or (
                isinstance(base, ast.Attribute) and base.attr == "sm"
                and isinstance(base.value, ast.Name) and base.value.id == "self"):
            found.append((node.lineno, node.col_offset, node.attr))
    return list(dict.fromkeys(name for _, _, name in sorted(found)))


def test_every_frame_reaches_a_handler(world):
    """The types a platform sends are the contract, with whether each runs in the link's loop; which
    method handles one is not, only that it is there and takes the dispatch's call."""
    sm = world.sm
    for frame, (method, with_client) in ws_client._SPAWNED_FRAMES.items():
        res = _resolution(sm, method)
        assert res["on"] != "absent" and "params" in res, (frame, method)
        # The dispatch's call shape binds: ``handler(msg, client)`` or ``handler(msg)``.
        inspect.signature(getattr(sm, method)).bind(*(("msg", "client") if with_client else ("msg",)))
    client = ws_client.SatelliteWSClient
    for frame, client_method in client._INLINE_FRAMES.items():
        source = textwrap.dedent(inspect.getsource(getattr(client, client_method)))
        reaches = [[name, _resolution(sm, name)] for name in _sm_reads(source)]
        assert all(r["on"] != "absent" for _, r in reaches), (frame, reaches)
    check_golden("frame_types", {"spawned": sorted(ws_client._SPAWNED_FRAMES),
                                 "inline": sorted(client._INLINE_FRAMES)})


def test_every_reader_in_the_program_resolves(world):
    """The names every module of the program reads off a session manager."""
    package = pathlib.Path(satellite.__file__).parent
    sources = []
    for folder, dirs, files in os.walk(package):
        dirs[:] = [d for d in dirs if d not in ("tests", "venv", "__pycache__")
                   and not d.startswith(".")]
        sources += [pathlib.Path(folder) / f for f in files if f.endswith(".py")]
    readers = {}
    for path in sorted(sources):
        rel = path.relative_to(package).as_posix()
        text = path.read_text(encoding="utf-8")
        if "sm." not in text:
            continue
        names = _sm_reads(text)
        if names:
            readers[rel] = [[name, _resolution(world.sm, name)] for name in names]
    assert all(r["on"] != "absent" for rows in readers.values() for _, r in rows)
    check_golden("program_readers", readers)


# -- the capabilities report -------------------------------------------------

def _shape(value):
    if isinstance(value, dict):
        return {"dict": [[k, _shape(v)] for k, v in value.items()]}
    if isinstance(value, list):
        return {"list": sorted({type(v).__name__ for v in value})}
    return type(value).__name__


# The keys whose value the fakes fix; the others (the system, the account, the
# folders' names, the display) are this box's, recorded by shape alone.
_FIXED_VALUES = (
    "agents_dir", "otodock_dir", "mcps_dir", "home_dir_unresolved", "otodock_dir_unresolved",
    "home_dir", "local_tunnel_port", "exit_port", "exit_ok", "exit_why", "exit_upstream",
    "claude_runtime_root", "installed_clis", "engines", "installed_mcps", "tools_listed",
    "start_context_hook", "between_turns_stream", "session_homes", "session_home_dirs",
    "steps", "mcp_gateway", "paced_transfers", "session_move", "cpu_count", "mem_total_bytes",
    "recommended_max_sessions", "active_sessions",
)


def test_detect_capabilities(world, monkeypatch):
    import psutil

    def which(name, *a, **kw):
        base = os.path.basename(str(name))
        return f"/opt/fake-bin/{base}" if base == "claude" else None

    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setattr(psutil, "cpu_count", lambda *a, **kw: 4)
    monkeypatch.setattr(psutil, "virtual_memory",
                        lambda: SimpleNamespace(total=8 * 1024 ** 3))
    monkeypatch.setattr(credential_exit, "state", lambda: {
        "exit_port": 47123, "exit_ok": True, "exit_why": "", "exit_upstream": False})
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    _write(world.config.mcps_dir / "core" / "fixture-mcp" / "manifest.json",
           json.dumps({"name": "fixture-mcp", "server_name": "fixture_server"}).encode())
    caps = world.sm.detect_capabilities()
    check_golden("capabilities", {
        "keys": [[k, _shape(v)] for k, v in caps.items()],
        "values": world.mask({k: caps[k] for k in _FIXED_VALUES if k in caps}),
    })


# -- the satellite-host path rules -------------------------------------------

def _answer(fn, *args, **kwargs) -> str:
    try:
        fn(*args, **kwargs)
    except ValueError as e:
        return f"ValueError: {e}"
    return "admitted"


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="the corpus is a POSIX box's")
def test_host_path_rules_over_a_corpus(world, monkeypatch):
    home, state, agents = world.home, world.state, world.config.agents_dir
    _write(state / "satellite.conf", b"x")
    for slug in ("a1", "a2"):
        (agents / slug / "workspace").mkdir(parents=True)
    (state / "mcps" / "core" / "fixture-mcp").mkdir(parents=True)
    (home / "Desktop").mkdir()
    os.symlink(agents / "a2", home / "Desktop" / "lnk")
    world.runtime.mkdir(mode=0o700)
    scratch = world.runtime / "-home-x" / "sid-1" / "scratchpad"
    _write(scratch / "notes.txt", b"n")
    _write(world.tmp / "outside-secret.txt", b"s")
    os.symlink(world.tmp / "outside-secret.txt", scratch.parent / "link")
    corpus = [
        ("a home file", str(home / "Documents" / "report.txt"), "a1"),
        ("the home itself", str(home), "a1"),
        ("a sibling of the state root", str(home / ".oto-dock-notes" / "a.md"), "a1"),
        ("outside the home", str(world.tmp / "elsewhere" / "x.txt"), "a1"),
        ("a system file", "/etc/hosts", "a1"),
        ("the filesystem root", "/", "a1"),
        ("the state root", str(state), "a1"),
        ("the machine's configuration", str(state / "satellite.conf"), "a1"),
        ("the browser profiles", str(state / "browser-profiles" / "x"), "a1"),
        ("an installed MCP", str(state / "mcps" / "core" / "fixture-mcp" / "server.py"), "a1"),
        ("the agents root", str(agents), "a1"),
        ("the own agent's tree", str(agents / "a1" / "workspace" / "x.md"), "a1"),
        ("the own agent's engine home",
         str(agents / "a1" / "users" / "alice" / ".claude" / "history.jsonl"), "a1"),
        ("another agent's tree", str(agents / "a2" / "workspace" / "x.md"), "a1"),
        ("the own tree under an unsafe slug", str(agents / "a1" / "workspace" / "x.md"), ".."),
        ("the own tree with no slug", str(agents / "a1" / "workspace" / "x.md"), ""),
        ("a link into another agent's tree", str(home / "Desktop" / "lnk" / "workspace" / "x.md"),
         "a1"),
        ("the runtime tree, a file", str(scratch / "notes.txt"), "a1"),
        ("the runtime tree, a new file", str(scratch / "new.txt"), "a1"),
        ("the runtime tree, a link out of it", str(scratch.parent / "link"), "a1"),
        ("another account's runtime root", str(world.systmp / "claude-99999" / "x" / "f.txt"), "a1"),
        ("a relative path", "relative/x.txt", "a1"),
        ("an empty path", "", "a1"),
        ("a NUL byte", f"{home}/a\x00b", "a1"),
        ("a '..' segment", f"{home}/a/../b", "a1"),
    ]
    rows = []
    for label, raw, own in corpus:
        row = {"path": raw, "own_agent": own, "structure": _answer(_validate_satellite_host_path, raw)}
        if row["structure"] == "admitted":
            # The policy runs after the structural check, as every caller orders them.
            for name, full_fs in (("home_only", False), ("full_fs", True)):
                monkeypatch.setattr(satellite_policy, "is_full_fs_allowed", lambda f=full_fs: f)
                row[name] = _answer(_check_satellite_host_policy, raw, own_agent=own,
                                    agents_dir=agents, mcps_dir=world.config.mcps_dir)
        rows.append([label, row])
    check_golden("host_path_corpus", world.mask(rows))


def test_host_path_structure_by_host_row(monkeypatch):
    corpus = [
        "C:/Users/e/x.txt", "C:\\Users\\e\\x.txt", "d:/data/report.pdf", "/Users/e/x.txt",
        "\\Users\\e\\x.txt", "//server/share/x.txt", "\\\\localhost\\c$\\x.txt",
        "\\\\?\\C:\\Users\\e\\x.txt", "//./C:/x.txt", "C:x.txt", "relative\\x.txt",
        "C:/a/../b", "C:\\a\\..\\b", "/home/e/a/../b", "/home/e/x.txt", "", "C:/a\x00b",
    ]
    out = {}
    for row in (config.LINUX, config.DARWIN, config.WINDOWS):
        monkeypatch.setattr(config, "HOST", config.ROWS[row])
        out[row] = [[raw, _answer(_validate_satellite_host_path, raw)] for raw in corpus]
    check_golden("host_path_structure", out)


# -- the file channel's answer frames ----------------------------------------

def _small_tree(world) -> None:
    a1 = world.config.agents_dir / "a1"
    _write(a1 / "workspace" / "notes.md", b"# notes\n")
    _write(a1 / "workspace" / "sub" / "data.json", b'{"k": 1}\n')
    _write(a1 / "users" / "alice" / ".claude" / "skills" / "x" / "SKILL.md", b"skill\n")
    _write(a1 / "users" / "alice" / ".claude" / "history.jsonl", b"{}\n")


def _named_rules(frame: dict) -> dict:
    """A manifest frame, its rules word held to the rules' own (``RULES``) and
    kept as a placeholder: a new word moves no golden."""
    assert frame.get("rules") == sync_rules.RULES
    return {**frame, "rules": "<RULES>"}


def _manifest_frame(lane_frame) -> dict:
    lane, frame = lane_frame
    files = frame.get("files")
    head = {k: v for k, v in _named_rules(frame).items() if k != "files"}
    return {"lane": lane, **head, "file_count": len(files),
            "files": sorted(files, key=lambda e: e["path"])}


@pytest.mark.asyncio
async def test_request_manifest_one_frame(world, monkeypatch):
    _small_tree(world)
    real_open = file_sync._open_listed

    def open_listed(root, rel, path, cap):
        # One file the walk lists and cannot read (the sync module's own seam).
        if path.name == "data.json":
            raise PermissionError(13, "locked")
        return real_open(root, rel, path, cap)

    out = []
    # The unreadable file first: once a walk has hashed it, the sync's hash
    # cache answers for it without an open.
    for label, msg, unreadable in (
        ("an unreadable file, skips not asked", {"agent_slug": "a1", "command_id": "m1"}, True),
        ("an unreadable file, skips asked", {"agent_slug": "a1", "command_id": "m2",
                                             "report_skipped": True}, True),
        ("no page size", {"agent_slug": "a1", "command_id": "m3"}, False),
        ("a page size that is not a number", {"agent_slug": "a1", "command_id": "m4",
                                              "page_size": True}, False),
        ("an agent with no folder", {"agent_slug": "nobody", "command_id": "m5"}, False),
    ):
        link = RecordingLink()
        with monkeypatch.context() as m:
            if unreadable:
                m.setattr(file_sync, "_open_listed", open_listed)
            await world.sm.request_manifest(msg, link)
        out.append([label, [_manifest_frame(f) for f in link.sent]])
    check_golden("request_manifest_one_frame", out)


@pytest.mark.asyncio
async def test_request_manifest_pages(world):
    big = world.config.agents_dir / "big" / "workspace"
    names = [f"workspace/f{i:03d}.txt" for i in range(300)]
    for i in range(300):
        _write(big / f"f{i:03d}.txt", str(i).encode())
    out = []
    for label, msg in (
        ("a page size under the floor", {"agent_slug": "big", "command_id": "p1", "page_size": 2}),
        ("a page size over the ceiling", {"agent_slug": "big", "command_id": "p2",
                                          "page_size": 10 ** 9}),
        ("an agent with no folder", {"agent_slug": "nobody", "command_id": "p3", "page_size": 300}),
    ):
        link = RecordingLink()
        await world.sm.request_manifest(msg, link)
        frames = []
        for lane, frame in link.sent:
            frames.append({"lane": lane, **{k: v for k, v in _named_rules(frame).items() if k != "files"},
                           "file_count": len(frame["files"])})
        if msg["agent_slug"] == "big":
            got = sorted(e["path"] for _, f in link.sent for e in f["files"])
            assert got == names
        out.append([label, frames])
    check_golden("request_manifest_pages", out)


def _mtime_masked(frames: list, target: pathlib.Path) -> list:
    """The committed ``mtime_ns`` of an ack is the write's clock: checked
    against the file, then masked."""
    for _, frame in frames:
        if "mtime_ns" in frame and frame.get("status") == "ok":
            assert frame["mtime_ns"] == target.stat().st_mtime_ns
            frame["mtime_ns"] = "<MTIME_NS of the written file>"
    return frames


def _content(path: pathlib.Path):
    return path.read_text() if path.is_file() else None


@pytest.mark.asyncio
async def test_file_push_agent_tree(world):
    a1 = world.config.agents_dir / "a1"
    pushed = a1 / "workspace" / "pushed.txt"
    gh = a1 / "users" / "alice" / ".claude" / "bin" / "gh"
    history = _write(a1 / "users" / "alice" / ".claude" / "history.jsonl", b"{}\n")
    cases = [
        ("a write", pushed, {"agent_slug": "a1", "path": "workspace/pushed.txt", "action": "write",
                             "content_b64": _b64(b"pushed"), "command_id": "f1"}),
        ("a write with no command id", a1 / "workspace" / "quiet.txt",
         {"agent_slug": "a1", "path": "workspace/quiet.txt", "action": "write",
          "content_b64": _b64(b"quiet")}),
        ("a refused engine-home path", gh,
         {"agent_slug": "a1", "path": "users/alice/.claude/bin/gh", "action": "write",
          "content_b64": _b64(b"#!/bin/sh\n"), "command_id": "f2"}),
        ("the same engine-home path again", gh,
         {"agent_slug": "a1", "path": "users/alice/.claude/bin/gh", "action": "write",
          "content_b64": _b64(b"#!/bin/sh\n"), "command_id": "f3"}),
        ("a skill under the engine home", a1 / "users" / "alice" / ".claude" / "skills" / "s"
         / "SKILL.md", {"agent_slug": "a1", "path": "users/alice/.claude/skills/s/SKILL.md",
                        "action": "write", "content_b64": _b64(b"skill"), "command_id": "f4"}),
        ("a '..' path", world.config.agents_dir / "escape.txt",
         {"agent_slug": "a1", "path": "../escape.txt", "action": "write",
          "content_b64": _b64(b"x"), "command_id": "f5"}),
        ("a delete under an unsafe slug", None,
         {"agent_slug": "../a1", "path": "workspace/pushed.txt", "action": "delete",
          "command_id": "f6"}),
        ("a delete", pushed, {"agent_slug": "a1", "path": "workspace/pushed.txt",
                              "action": "delete", "command_id": "f7"}),
        ("a delete under the engine home", history,
         {"agent_slug": "a1", "path": "users/alice/.claude/history.jsonl", "action": "delete",
          "command_id": "f7b"}),
        ("an unknown path kind", None, {"agent_slug": "a1", "path": "workspace/x.txt",
                                        "path_kind": "elsewhere", "command_id": "f8"}),
    ]
    out = []
    for label, target, msg in cases:
        link = RecordingLink()
        await world.sm.file_push(msg, link)
        frames = _mtime_masked(link.sent, target) if target is not None else link.sent
        out.append([label, {"frames": frames,
                            "file_after": _content(target) if target is not None else None}])
    check_golden("file_push_agent_tree", world.mask(out))


@pytest.mark.asyncio
async def test_file_push_satellite_host(world):
    home, agents = world.home, world.config.agents_dir
    (agents / "a1").mkdir(parents=True)
    _write(world.state / "satellite.conf", b"secret")
    landed = home / "Downloads" / "in.txt"
    chunked = home / "Downloads" / "big.bin"
    whole = b"part-one|part-two"
    digest = "sha256:" + hashlib.sha256(whole).hexdigest()

    def host(path, cid, **extra):
        return {"path_kind": "satellite_host", "agent_slug": "a1", "path": str(path),
                "command_id": cid, **extra}

    cases = [
        ("a write in the home", landed, host(landed, "h1", action="write",
                                             content_b64=_b64(b"landed"))),
        ("a write whose hash is wrong", home / "Downloads" / "bad.txt",
         host(home / "Downloads" / "bad.txt", "h2", action="write", content_b64=_b64(b"x"),
              hash="sha256:" + "0" * 64)),
        ("a first chunk", chunked, host(chunked, "h3", action="write_chunk",
                                        content_b64=_b64(b"part-one|"), chunk_index=0,
                                        total_chunks=2)),
        ("the last chunk", chunked, host(chunked, "h4", action="write_chunk",
                                         content_b64=_b64(b"part-two"), chunk_index=1,
                                         total_chunks=2, hash=digest)),
        ("a delete in the home", landed, host(landed, "h5", action="delete")),
        ("an unknown action", home / "x.txt", host(home / "x.txt", "h6", action="rename")),
        ("the machine's configuration", world.state / "satellite.conf",
         host(world.state / "satellite.conf", "h7", action="write", content_b64=_b64(b"x"))),
        ("outside the home", world.tmp / "elsewhere.txt",
         host(world.tmp / "elsewhere.txt", "h8", action="write", content_b64=_b64(b"x"))),
        ("a relative path", None, host("relative/x.txt", "h9", action="write",
                                       content_b64=_b64(b"x"))),
        ("the own agent's engine home", agents / "a1" / "users" / "alice" / ".claude"
         / "history.jsonl", host(agents / "a1" / "users" / "alice" / ".claude" / "history.jsonl",
                                 "h10", action="write", content_b64=_b64(b"{}"))),
    ]
    out = []
    for label, target, msg in cases:
        link = RecordingLink()
        await world.sm.file_push(msg, link)
        frames = _mtime_masked(link.sent, target) if target is not None else link.sent
        out.append([label, {"frames": frames,
                            "file_after": _content(target) if target is not None else None}])
    check_golden("file_push_satellite_host", world.mask(out))


@pytest.mark.asyncio
async def test_file_stat(world):
    _small_tree(world)
    a1 = world.config.agents_dir / "a1"
    os.symlink(a1 / "workspace" / "notes.md", a1 / "workspace" / "alias.md")
    os.symlink(a1 / "workspace" / "sub", a1 / "workspace" / "alias-dir")
    _write(world.home / "Documents" / "report.txt", b"report body")
    _write(world.state / "satellite.conf", b"secret")

    def tree(path, cid, slug="a1"):
        return {"path_kind": "agent_tree", "agent_slug": slug, "path": path, "command_id": cid}

    def host(path, cid):
        return {"path_kind": "satellite_host", "agent_slug": "a1", "path": str(path),
                "command_id": cid}

    cases = [
        ("an agent-tree file", tree("workspace/notes.md", "s1")),
        ("an agent-tree file that is missing", tree("workspace/none.md", "s2")),
        ("an agent-tree folder", tree("workspace/sub", "s3")),
        ("an agent-tree link", tree("workspace/alias.md", "s4")),
        ("a link on the way", tree("workspace/alias-dir/data.json", "s4b")),
        ("an agent-tree '..' path", tree("../../etc/passwd", "s5")),
        ("an unsafe slug", tree("workspace/notes.md", "s6", slug="../a1")),
        ("a home file", host(world.home / "Documents" / "report.txt", "s7")),
        ("a home file that is missing", host(world.home / "Documents" / "none.txt", "s8")),
        ("the machine's configuration", host(world.state / "satellite.conf", "s9")),
        ("a relative host path", host("relative/x.txt", "s10")),
        ("an unknown path kind", {"path_kind": "elsewhere", "agent_slug": "a1",
                                  "path": "x", "command_id": "s11"}),
    ]
    out = []
    for label, msg in cases:
        link = RecordingLink()
        await world.sm.file_stat(msg, link)
        out.append([label, link.sent])
    check_golden("file_stat", world.mask(out))


@pytest.mark.asyncio
async def test_check_session_resumable_for_a_missing_session(world):
    (world.config.agents_dir / "agent-1").mkdir(parents=True)
    out = []
    for label, msg in (
        ("a session with no transcript", {"command_id": "r1", "session_id": "sess-missing",
                                          "agent_slug": "agent-1", "username": "alice"}),
        ("the workspace home", {"command_id": "r2", "session_id": "sess-missing",
                                "agent_slug": "agent-1", "username": ""}),
        ("an agent with no folder", {"command_id": "r3", "session_id": "sess-missing",
                                     "agent_slug": "nobody", "username": "alice"}),
        ("an unsafe slug", {"command_id": "r4", "session_id": "sess-missing",
                            "agent_slug": "../agent-1", "username": "alice"}),
        ("an unsafe session id", {"command_id": "r5", "session_id": "../sess",
                                  "agent_slug": "agent-1", "username": "alice"}),
        ("no session id", {"command_id": "r6", "agent_slug": "agent-1", "username": "alice"}),
    ):
        link = RecordingLink()
        await world.sm.check_session_resumable(msg, link)
        out.append([label, link.sent])
    check_golden("check_session_resumable", out)
