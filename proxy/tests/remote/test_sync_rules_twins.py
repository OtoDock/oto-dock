"""One tree fed to both manifest walks, the platform's and the program's: what
one lists and the other does not is read as a delete, so the two agree on every
entry. Both walks run here for real, over the same folder.
"""

import os
import time

import pytest

import config
from core import file_hash
from core.remote import file_sync as platform
from core.remote.sync import paths as platform_paths
from satellite.host import satellite_policy
from satellite.transport import file_sync as program
from tests.remote.sync_rig import REL, sha

RULES = platform.validate_ignore_rules(config.SYNC_IGNORE_RULES)
SIGNED = b"Signature: 8a477f597d28d172789f06886806bc55\n# a tag\n"


@pytest.fixture(autouse=True)
def _the_programs_policy():
    before = dict(satellite_policy._state)
    satellite_policy.set_policy({"sync_ignore_rules": config.SYNC_IGNORE_RULES})
    yield
    satellite_policy._state.clear()
    satellite_policy._state.update(before)


def _tree(root, files) -> None:
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())


# Every kind of name the walks treat apart, and the plain ones beside them.
PLAIN = {
    "README.md": "a file at the agent's root",
    "workspace/notes.md": "plain", "workspace/empty.txt": b"",
    "workspace/.hidden-file": "a hidden file is a file",
    "workspace/Ünïcødé ναι.md": "unicode", "workspace/two words.md": "spaces",
    "workspace/workspace/config/users/deep.md": "protected names, nested",
    "workspace/venv/plain.txt": "a folder merely named venv",
    "workspace/bin/tool.sh": "a folder merely named bin",
    "workspace/target/README.md": "a folder merely named target",
    "workspace/tasks/plan.md": "a folder merely named tasks",
    "workspace/projects/one.md": "a folder merely named projects",
    "knowledge/guide.md": "knowledge", "knowledge/memory/topic.md": "memory",
    "config/agent.md": "the prompt", "config/context/team.md": "context",
    "users/alice/workspace/mine.md": "hers", "users/bob/workspace/mine.md": "his",
    "users/alice/context/about.md": "about",
    # An engine home's own folders.
    "workspace/.claude/skills/one/SKILL.md": "a skill",
    "workspace/.claude/commands/go.md": "a command",
    "workspace/.claude/agents/a.md": "an agent",
    "workspace/.claude/output-styles/s.md": "a style",
    "workspace/.codex/prompts/p.md": "a prompt", "workspace/.codex/skills/s/SKILL.md": "a skill",
    "users/alice/.claude/skills/mine/SKILL.md": "a skill",
    # A repository's checked-in config keeps the general rules.
    "workspace/repo/.claude/notes.md": "checked in",
    "workspace/repo/.claude/hooks/run.sh": "checked in",
    "workspace/repo/.codex/notes.md": "checked in",
    # A build folder whose own top level holds a source manifest.
    "workspace/inner/target/Cargo.toml": "[package]", "workspace/inner/target/src/x.rs": "fn",
    "workspace/inner/pom.xml": "<x/>",
    "workspace/cmake/CMakeLists.txt": "project", "workspace/cmake/CMakeCache.txt": "in tree",
    "workspace/unsigned/CACHEDIR.TAG": "no signature", "workspace/unsigned/x.bin": "kept",
}

LEFT_OUT = {
    "workspace/.git/config": "git", "workspace/node_modules/a/index.js": "js",
    "workspace/pkg/__pycache__/a.pyc": b"pyc", "workspace/.venv/pyvenv.cfg": "venv",
    "workspace/.cache/x": "c", "workspace/.mypy_cache/x": "c", "workspace/.pytest_cache/x": "c",
    "workspace/myenv/pyvenv.cfg": "a venv by its marker", "workspace/myenv/lib/a.py": "py",
    "workspace/.screenshots/a.png": b"png", "workspace/.github/workflows/ci.yml": "ci",
    "users/alice/.credentials/google/token.json": "{}", "knowledge/.credentials/t.json": "{}",
    "workspace/.claude/settings.json": "{}", "workspace/.claude/.claude.json": "{}",
    "workspace/.claude/history.jsonl": "{}", "workspace/.claude/projects/h/s.jsonl": "{}",
    "workspace/.claude/tasks/s/1.json": "{}", "workspace/.claude/plugins/p/a.md": "p",
    "workspace/.claude/own/s/skills/x/SKILL.md": "a session's home",
    "workspace/.claude/bin/gh": "a wrapper", "workspace/.claude/ssh/k.pub": "k",
    "workspace/.codex/config.toml": "x", "workspace/.codex/state_5.sqlite-wal": b"db",
    "workspace/.codex/sessions/2026/rollout-x.jsonl": "{}", "workspace/.codex/auth.json": "{}",
    "users/alice/.codex/models_cache.json": "{}", "users/alice/.claude/state/x": "x",
    # Host-local and runtime names in a repository's own config folder.
    "workspace/repo/.claude/settings.json": "{}", "workspace/repo/.claude/mcp-config.json": "{}",
    "workspace/repo/.claude/agent-0123456789ab-1a2b3c4d-5e6.json": "{}",
    "workspace/repo/.claude/.claude.json.backup.1": "{}",
    "workspace/repo/.claude/x.corrupted.2": "{}", "workspace/repo/.claude/shell-snapshots/s": "s",
    "workspace/repo/.claude/.settings.json.oto-tmp-0a1b": "{}",
    "workspace/repo/bin/.gh.oto-tmp-0a1b": "t",
    "workspace/repo/.codex/goals_1.sqlite": b"db", "workspace/repo/.codex/hooks.json": "{}",
    "workspace/repo/.codex/s-1.session.json": "{}", "workspace/repo/.codex/t-1.text-sha256": "x",
    # A transfer's staging, whoever named it so.
    "workspace/film.mp4.partial": b"half", "workspace/.film.mp4.0123456789abcdef.partial": b"half",
    # Build folders by a sibling, by a marker, by a folder marker.
    "workspace/crate/target/debug/dep.o": "o", "workspace/java/target/a.class": "c",
    "workspace/gradle/build/x.jar": "j", "workspace/dot/obj/p.json": "{}",
    "workspace/out/CMakeCache.txt": "cache", "workspace/out/a.o": "o",
    "workspace/tagged/CACHEDIR.TAG": SIGNED, "workspace/tagged/x.bin": "x",
    "workspace/meson/meson-info/intro.json": "{}", "workspace/meson/a.o": "o",
    "workspace/elixir/_build/dev/x": "x",
}
SIBLINGS = {"workspace/crate/Cargo.toml": "[package]", "workspace/java/pom.xml": "<x/>",
            "workspace/gradle/build.gradle": "x", "workspace/dot/a.csproj": "<x/>",
            "workspace/elixir/mix.exs": "x"}


def _entries(entries) -> dict[str, tuple]:
    out = {}
    for e in entries:
        e = e if isinstance(e, dict) else vars(e)
        out[e["path"]] = (e["hash"], e["size"], e["mtime"])
    return out


def _both(root, *, rules=RULES, **kw) -> tuple[dict, dict]:
    """The platform's list (for a manager's admin machine, unless said) and the program's."""
    kw.setdefault("target_role", "manager")
    return (_entries(platform.compute_manifest(root, ignore_rules=rules, **kw)),
            _entries(program.compute_manifest(root)))


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "agent"
    _tree(root, {**PLAIN, **LEFT_OUT, **SIBLINGS})
    (root / "workspace" / "link.md").symlink_to("notes.md")
    (root / "workspace" / "dangling.md").symlink_to("nowhere")
    (root / "workspace" / "linked-folder").symlink_to(root / "knowledge")
    os.mkfifo(root / "workspace" / "pipe")
    (root / "workspace" / "emptyfolder").mkdir()
    return root


def test_both_walks_list_the_same_entries_of_one_tree(tree):
    ours, theirs = _both(tree)
    assert ours == theirs
    assert set(ours) == set(PLAIN) | set(SIBLINGS)
    assert all(ours[rel][0] == sha(data if isinstance(data, bytes) else data.encode())
               for rel, data in PLAIN.items())


def test_the_snapshot_and_the_fingerprint_take_the_manifests_files(tree):
    assert set(program.snapshot_agent_dir(tree)) == set(_both(tree)[1])
    before = program.compute_fingerprint(tree)
    (tree / "workspace" / "crate" / "target" / "debug" / "dep.o").write_bytes(b"another build")
    (tree / "workspace" / ".git" / "config").write_bytes(b"another commit")
    assert program.compute_fingerprint(tree) == before
    (tree / "workspace" / "notes.md").write_bytes(b"another note")
    assert program.compute_fingerprint(tree) != before


def test_both_walks_without_a_rule_table_list_the_same(tree):
    satellite_policy.set_policy({"sync_ignore_rules": None})
    ours, theirs = _both(tree, rules=None)
    assert ours == theirs
    assert "workspace/crate/target/debug/dep.o" in ours


def test_both_walks_leave_a_file_past_the_cap_out(tree, monkeypatch):
    cap = 64
    _tree(tree, {"workspace/at.bin": b"x" * cap, "workspace/over.bin": b"x" * (cap + 1)})
    monkeypatch.setattr(platform, "MAX_FILE_SIZE", cap)
    satellite_policy.set_policy({"sync_max_file_bytes": cap})
    ours, theirs = _both(tree)
    assert ours == theirs
    assert set(ours) == set(PLAIN) | set(SIBLINGS) | {"workspace/at.bin"}


def test_both_walks_read_a_marker_past_a_small_cap_alike(tree, monkeypatch):
    """A marker's first bytes are read with one bound on both sides, its own
    length: a cap below it leaves its folder out on both."""
    cap = 16
    assert len(SIGNED) > cap
    monkeypatch.setattr(platform, "MAX_FILE_SIZE", cap)
    satellite_policy.set_policy({"sync_ignore_rules": config.SYNC_IGNORE_RULES, "sync_max_file_bytes": cap})
    ours, theirs = _both(tree)
    assert ours == theirs
    assert not [rel for rel in ours if rel.startswith("workspace/tagged/")]


@pytest.mark.parametrize("what", ["a file", "a folder"])
def test_what_cannot_be_read_is_left_out_by_both_and_said_by_the_program_alone(tree, what):
    """The platform's walk says nothing of it: an unread file of its own reads as
    one it does not have."""
    rel = REL if what == "a file" else "workspace/tasks"
    target = tree / rel
    mode = target.stat().st_mode
    target.chmod(0)
    try:
        ours, theirs = _both(tree)
        assert ours == theirs and not [p for p in ours if p.startswith(rel)]
        said = {e["path"]: e["skipped"] for e in program.compute_manifest(tree, report_skipped=True)
                if e.get("skipped")}
        assert said == {rel: "unreadable" if what == "a file" else "unreadable_dir"}
    finally:
        target.chmod(mode)


def test_a_folder_moved_behind_a_link_lists_the_same_in_both(tree, tmp_path):
    moved = tmp_path / "elsewhere"
    tree.rename(moved)
    tree.symlink_to(moved)
    ours, theirs = _both(tree)
    assert ours == theirs and set(ours) == set(PLAIN) | set(SIBLINGS)


# -- where the two differ on purpose ----------------------------------------------------------


def test_the_platforms_own_trees_are_never_listed_on_the_platform(tree):
    """A machine has no such tree, so the program's walk needs no rule for them."""
    for name in platform_paths.PLATFORM_ONLY_TREES:
        _tree(tree, {f"{name}/x/file.md": "the platform's own"})
    ours, theirs = _both(tree)
    extra = {f"{name}/x/file.md" for name in platform_paths.PLATFORM_ONLY_TREES}
    assert set(theirs) - set(ours) == extra and not set(ours) - set(theirs)


@pytest.mark.parametrize(("kw", "gone"), [
    ({"target_username": "alice", "target_role": "manager"}, ("users/bob/",)),
    ({"target_username": "alice", "target_role": "viewer"}, ("users/bob/", "config/")),
    ({"exclude_user_dirs": True}, ("users/",)),
])
def test_who_may_see_a_file_narrows_the_platforms_list_alone(tree, kw, gone):
    ours, theirs = _both(tree, **kw)
    assert set(theirs) - set(ours) == {rel for rel in theirs if rel.startswith(gone)}


# -- the rules: one module on both sides ------------------------------------------------------

NAMES = sorted({*PLAIN, *LEFT_OUT, *SIBLINGS, "", "."})


def test_the_program_lists_by_the_platforms_own_rules():
    """The program's rules are ``core/sync_rules.py`` itself, a byte copy (the drift test)."""
    from pathlib import Path

    from core import sync_rules as platforms
    from satellite._vendored import sync_rules as programs
    assert program.sync_rules is programs
    assert Path(programs.__file__).read_bytes() == Path(platforms.__file__).read_bytes()


def test_a_codex_files_rule_answers_the_same_on_both_sides():
    """The one rule each side hands its own ``session_text``."""
    assert [platform._is_codex_runtime_state(rel) for rel in NAMES] == [
        program._is_codex_runtime_state(rel) for rel in NAMES]


# -- the hash --------------------------------------------------------------------------------------


@pytest.mark.parametrize("data", [b"", b"x", os.urandom(3 * 1024 * 1024 + 7)], ids=["empty", "one", "large"])
def test_both_sides_hash_a_file_to_one_word(tmp_path, data):
    """One module on both sides: the program's is its byte copy (the drift test)."""
    from satellite._vendored import file_hash as programs
    assert type(program.HASHES) is programs.HashCache
    path = tmp_path / "f.bin"
    path.write_bytes(data)
    assert file_hash.hash_path(path) == programs.hash_path(path) == sha(data)
    with open(path, "rb") as fh:
        assert file_hash.hash_fd(fh.fileno()) == sha(data) and fh.tell() == 0


def test_the_library_projector_hashes_to_the_same_digest_without_its_prefix(tmp_path, monkeypatch):
    """Its stored rows are bare hex."""
    from services.knowledge import library_projector
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    path = tmp_path / "source" / "knowledge" / "guide.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"a guide")
    assert "sha256:" + library_projector._bare_hash(path) == file_hash.hash_path(path)


@pytest.mark.parametrize("side", ["platform", "program"])
def test_a_rewrite_that_keeps_its_size_and_puts_its_time_back(tmp_path, side):
    """Both sides know a file by its change time too, beside its size, mtime and
    inode, and see the rewrite."""
    path = tmp_path / "agent" / "workspace" / "notes.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"one")
    at = time.time() - 60
    os.utime(path, (at, at))

    def listed():
        if side == "platform":
            return _entries(platform.compute_manifest(tmp_path / "agent"))["workspace/notes.md"][0]
        return program.snapshot_agent_dir(tmp_path / "agent")["workspace/notes.md"]

    assert listed() == sha(b"one")
    was = os.lstat(path).st_ctime_ns
    while os.lstat(path).st_ctime_ns == was:      # past the clock's tick
        with open(path, "r+b") as fh:
            fh.write(b"two")
        os.utime(path, (at, at))
    assert listed() == sha(b"two")


# -- the two readers of a manifest's reply -----------------------------------------------------------


def _reply(world, monkeypatch, files) -> None:
    async def answer(machine_id, msg, timeout=30.0, **kw):
        return {"files": files}

    monkeypatch.setattr(world.cm, "send_command", answer)


GOOD = {"path": "workspace/a.md", "hash": sha(b"a"), "size": 1, "mtime": 1.0}


@pytest.mark.asyncio
@pytest.mark.parametrize(("entry", "listed", "merges"), [
    ({"path": "workspace/x.partial", "hash": sha(b"x"), "size": 1, "mtime": 1.0}, False, True),
    ({"path": "workspace/b.md", "hash": sha(b"b"), "size": -1, "mtime": 1.0}, True, True),
    ({"path": "workspace/b.md", "hash": sha(b"b"), "size": 1, "mtime": "soon"}, True, True),
    ({"path": "workspace/u", "skipped": "unreadable", "size": 0, "mtime": 0}, False, True),
    ({"path": "workspace/h.md", "size": 1, "mtime": 1.0}, False, True),
    ({"path": "", "skipped": "unreadable_dir", "dir": True}, False, True),
    ({"path": "", "hash": sha(b"x"), "size": 1, "mtime": 1.0}, False, False),
    ("not an entry", False, False),
    ({"path": 7, "hash": sha(b"x")}, False, False),
])
async def test_a_listing_and_a_merge_read_a_reply_alike(sync_world, monkeypatch, entry, listed, merges):
    """What neither may read ends both: an entry that names no path could be any file."""
    from core.remote import remote_file_flow
    await sync_world.machine()
    sync_world.hold("s-1")
    _reply(sync_world, monkeypatch, [GOOD, entry])
    entries = await remote_file_flow.list_remote_entries("s-1", "")
    if merges:
        assert [e["path"] for e in entries] == ["workspace/a.md", *([entry["path"]] if listed else [])]
    else:
        assert entries is None and await remote_file_flow.list_remote_files("s-1", "") is None

    async def none(*a, **kw):
        return False

    monkeypatch.setattr(sync_world.cm, "pull_file_to_path", none)
    assert await sync_world.merge() is merges


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", [
    {"path": REL}, {"path": REL, "hash": ""}, {"path": REL, "hash": 7, "size": 1, "mtime": 1.0}])
async def test_a_file_listed_without_its_hash_is_unread_and_never_absent(sync_world, monkeypatch, entry):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, b"one")
    sync_world.in_step(m, "workspace/a.md", b"a")
    _reply(sync_world, monkeypatch, [GOOD, entry])
    await sync_world.merge()
    assert sync_world.holds(REL) == b"one" and sync_world.base(REL) == sha(b"one")


@pytest.mark.asyncio
@pytest.mark.parametrize("files", [["not an entry"], "not a list", [{"path": None}]])
async def test_a_reply_nobody_can_read_changes_nothing_and_is_said_once(sync_world, monkeypatch, caplog, files):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, b"one")
    _reply(sync_world, monkeypatch, files)
    with caplog.at_level("WARNING"):
        assert [await sync_world.merge(), await sync_world.merge()] == [False, False]
    assert sync_world.holds(REL) == b"one" and m.holds(REL) == b"one"
    assert caplog.text.count("cannot be read: nothing is synced by it") == 1
    _reply(sync_world, monkeypatch, [])
    assert await sync_world.merge() is True


@pytest.mark.asyncio
async def test_a_push_expects_no_stat_the_machine_did_not_say(sync_world, monkeypatch):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, b"one")
    sync_world.write(REL, b"two")
    _reply(sync_world, monkeypatch, [{"path": REL, "hash": sha(b"one"), "size": "3", "mtime": 1.0}])
    await sync_world.merge()
    # No stat it did not say: the copy there is expected by its hash alone.
    assert m.pushes(REL)[-1]["expect"] == {"hashes": [sha(b"one")]}
