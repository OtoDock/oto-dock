"""A chat's session files: the engines' rows, the machine program's and the names both accept.

The platform asks its engines for a chat's files, a machine walks the same
tree by ``satellite/host/session_retention.LAYOUTS``, and the move checks a
path's segments on both sides. The engines' rows and the rules of a name are
``core/layout.py``'s, and what each side still spells is held equal to them
here. Where they differ is written down, so neither moves alone.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import config
from core import layout
from core.remote import session_files
from core.session.session_manager import get_all_layers, get_layer_by_path
from satellite.host import auth_paths, session_retention
from satellite.sessions import session_move

SID = "11111111-2222-3333-4444-555555555555"
THREAD = "66666666-7777-8888-9999-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
CLAUDE, CODEX = "claude-code-cli", "codex-cli"

#: The engines' files under a home, by engine: area, the folders between it
#: and a file, the file name's prefix, how much of the stem is the id, whether
#: the folder beside the file is the session's. The program's own rows.
ROWS = {
    CLAUDE: (".claude", "projects", 1, "", None, True),
    CODEX: (".codex", "sessions", None, "rollout-", 36, False),
}


def test_the_programs_rows():
    by_dir = {lay.home_dir: tuple(lay) for lay in session_retention.LAYOUTS}
    assert by_dir == {row[0]: row for row in ROWS.values()}


def test_the_engines_rows_are_the_programs():
    """The engine's own, with its folder before it, as the program lists them."""
    from core.layers.cli import layer as claude
    from core.layers.codex import resume as codex
    mine = {engine: get_layer_by_path(engine).capabilities.runtime.config_dir_name for engine in ROWS}
    assert {CLAUDE: (mine[CLAUDE], *claude.SESSION_FILES), CODEX: (mine[CODEX], *codex.SESSION_FILES)} == ROWS


def test_every_engine_a_machine_runs_has_a_row_in_its_own_folder():
    remote = {path: layer.capabilities.runtime.config_dir_name for path, layer in get_all_layers().items()
              if layer.capabilities.runtime.supports_remote_execution}
    assert remote == {path: row[0] for path, row in ROWS.items()}


# -- the files each side finds -------------------------------------------------------------------------

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path / "agents")
    made = tmp_path / "agents" / "an-agent" / "workspace"
    made.mkdir(parents=True)
    return made


def _write(home: Path, *rels: str) -> None:
    for rel in rels:
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")


#: Every shape a file of the two areas can have.
TREE = (
    f".claude/projects/-a/{SID}.jsonl",                      # the transcript
    f".claude/projects/-b/{SID}.jsonl",                      # the same under another key
    f".claude/projects/-a/{SID}/subagents/one.jsonl",        # beside it
    f".claude/projects/-a/{OTHER}.jsonl",                    # another chat's
    f".claude/projects/{SID}.jsonl",                         # with no key
    f".claude/projects/-a/deep/{SID}.jsonl",                 # a folder too deep
    f".claude/projects/-a/{SID}.json",                       # another ending
    f".claude/projects/-a/x-{SID}.jsonl",                    # an id behind more
    f".codex/sessions/2026/01/02/rollout-2026-{THREAD}.jsonl",
    f".codex/sessions/rollout-2026-{THREAD}.jsonl",          # any depth
    f".codex/sessions/2026/01/02/other-{THREAD}.jsonl",      # no such prefix
    f".codex/sessions/2026/01/02/rollout-2026-{OTHER}.jsonl",
    f".codex/sessions/2026/01/02/rollout-2026-{THREAD}.json",
    f".codex/archived/rollout-2026-{THREAD}.jsonl",          # another area
)

_CLAUDE_MAIN = {f".claude/projects/-a/{SID}.jsonl", f".claude/projects/-b/{SID}.jsonl"}
_CODEX_MAIN = {f".codex/sessions/2026/01/02/rollout-2026-{THREAD}.jsonl",
               f".codex/sessions/rollout-2026-{THREAD}.jsonl"}


def _platform(home: Path, engine: str, sid: str = SID, handle: str = THREAD) -> set[str]:
    return {f.relative_to(home).as_posix()
            for f in get_layer_by_path(engine).chat_session_files(home, sid, handle)}


def _machine(home: Path, engine: str, ref: str) -> set[str]:
    return {f.relative_to(home).as_posix() for f, found, _beside in session_retention.iter_home_session_files(home)
            if found == ref and f.relative_to(home).parts[0] == ROWS[engine][0]}


def test_the_files_of_one_chat(home):
    _write(home, *TREE)
    assert _platform(home, CLAUDE) == _machine(home, CLAUDE, SID) == _CLAUDE_MAIN
    assert _machine(home, CODEX, THREAD) == _CODEX_MAIN
    assert _platform(home, CODEX) == _CODEX_MAIN
    assert _platform(home, CODEX, handle="") == set() and _platform(home, CLAUDE, sid="") == set()


def test_every_file_and_the_id_it_names(home):
    _write(home, *TREE)

    def platform(engine):
        return {(f.relative_to(home).as_posix(), ref) for f, ref in get_layer_by_path(engine).iter_session_files(home)}

    def machine(engine):
        return {(f.relative_to(home).as_posix(), ref) for f, ref, _b in session_retention.iter_home_session_files(home)
                if f.relative_to(home).parts[0] == ROWS[engine][0]}
    claude = {*((rel, SID) for rel in _CLAUDE_MAIN), (f".claude/projects/-a/{OTHER}.jsonl", OTHER),
              (f".claude/projects/-a/x-{SID}.jsonl", f"x-{SID}")}
    assert machine(CLAUDE) == claude
    # A folder with no transcript beside it is named too, for the platform's own sweep.
    assert platform(CLAUDE) == claude | {(".claude/projects/-a/deep", "deep")}
    assert platform(CODEX) == machine(CODEX) == {
        *((rel, THREAD) for rel in _CODEX_MAIN), (f".codex/sessions/2026/01/02/rollout-2026-{OTHER}.jsonl", OTHER)}


def test_the_folder_beside_a_file(home):
    """Claude's, on both sides. The platform also names one whose transcript
    is gone, for its own sweep."""
    _write(home, *TREE)
    beside = {f.relative_to(home).as_posix(): b for f, _ref, b in session_retention.iter_home_session_files(home)}
    main = f".claude/projects/-a/{SID}.jsonl"
    assert beside[main] == home / f".claude/projects/-a/{SID}"
    assert [b for rel, b in beside.items() if rel != main] == [None] * (len(beside) - 1)
    claude, codex = get_layer_by_path(CLAUDE), get_layer_by_path(CODEX)
    assert claude.session_file_companions(home / main) == [beside[main]]
    assert codex.session_file_companions(home / next(iter(_CODEX_MAIN))) == []
    (home / main).unlink()
    assert (home / f".claude/projects/-a/{SID}", SID) in set(claude.iter_session_files(home))
    assert not any(ref == SID and f.parent.name == "-a" for f, ref, _b in
                   session_retention.iter_home_session_files(home))


@pytest.mark.parametrize("rel", TREE)
def test_what_a_machine_takes_as_a_chats_file(rel):
    """``classify``, the move's own question on a machine, agrees with its walk."""
    hit = session_retention.classify(rel.split("/"), {SID, THREAD})
    want = None
    if rel in _CLAUDE_MAIN:
        want = (SID, session_retention.MAIN)
    elif rel in _CODEX_MAIN:
        want = (THREAD, session_retention.MAIN)
    elif f"/{SID}/" in rel:
        want = (SID, session_retention.SIBLING)
    assert hit == want


# -- the names both sides accept ------------------------------------------------------------------------

SEGMENTS = ("a", "A-b_c.9", ".claude", "-home-x", "a.b", "", ".", "..", "...", "a.", "a b", "a\\b", "a:b", "é",
            "con", "CON", "con.txt", "nul.jsonl", "com1", "com10", "lpt9.x", "aux", "prn-x", "x" * 300)


def _accepts(check, rel: str) -> bool:
    try:
        check(rel)
    except (session_files.TransferError, session_move.MoveRefused):
        return False
    return True


@pytest.mark.parametrize("rel", TREE)
def test_a_files_name_by_its_engines_row(rel):
    """The row's answers about a name are the program's."""
    parts = rel.split("/")
    for folder, *row in ROWS.values():
        if parts[0] != folder or parts[1] != row[0]:
            continue
        files = layout.SessionFiles(*row)
        theirs = next(lay for lay in session_retention.LAYOUTS if lay.home_dir == folder)
        assert files.matches(parts[-1]) is (parts[-1].startswith(theirs.prefix) and parts[-1].endswith(".jsonl"))
        if not files.matches(parts[-1]):
            continue
        ref = files.ref_of(parts[-1])
        assert ref == session_retention._ref_of(theirs, parts[-1])
        assert all(Path(parts[-1]).match(p) for p in (files.pattern(ref), files.pattern()))
        assert not Path(parts[-1]).match(files.pattern("another"))


@pytest.mark.parametrize("segment", SEGMENTS)
def test_one_segment_of_a_path(segment):
    """The two checks of a path's shape agree. A machine's asks further
    whether it is a file of the session, so a name is asked as its key."""
    assert layout.is_safe_segment(segment) is _accepts(
        lambda r: session_files.check_rel(session_files.SessionScope("an-agent", CLAUDE, "", SID, ""), r),
        f".claude/{segment}/x")
    here = session_files.SessionScope("an-agent", CLAUDE, "", SID, "")
    there = session_move.parse_scope({"engine": CLAUDE, "agent_slug": "an-agent", "refs": [SID]})
    rel = f".claude/projects/{segment}/{SID}.jsonl"
    assert _accepts(lambda r: session_files.check_rel(here, r), rel) is _accepts(
        lambda r: session_move.check_rel(there, r), rel)


@pytest.mark.parametrize("segment", ["com0", "LPT0", "lpt0.txt", "CONIN$", "conout$.log", "com¹",
                                     "Lpt³.x"])
def test_a_session_move_refuses_every_name_windows_keeps(segment):
    """Every device Windows reserves, the ports 0 and the superscript ones
    among them, is refused by both checks of a move's path and by the
    sync's, which judge it by one set."""
    here = session_files.SessionScope("an-agent", CLAUDE, "", SID, "")
    there = session_move.parse_scope({"engine": CLAUDE, "agent_slug": "an-agent", "refs": [SID]})
    rel = f".claude/projects/{segment}/{SID}.jsonl"
    assert layout.is_windows_device(segment)
    assert not layout.is_safe_segment(segment)
    assert not _accepts(lambda r: session_files.check_rel(here, r), rel)
    assert not _accepts(lambda r: session_move.check_rel(there, r), rel)
    assert layout.windows_refuses(f"workspace/{segment}")


def test_the_rules_of_a_name_are_one_text():
    assert session_files._SEGMENT_RE == session_move._SEGMENT_RE
    assert session_files._UUID_RE == session_move._UUID_RE == session_retention._UUID_RE
    assert session_files._WINDOWS_DEVICES == session_move._WINDOWS_DEVICES
    assert session_files.STAGING_DIR == session_move.STAGING_DIR == layout.MOVE_STAGING == ".session-move"
    assert session_files._WINDOWS_DEVICES == layout._WINDOWS_DEVICES
    # The whole value, where a pattern that ends in a line's end takes one line's end more.
    for mine, theirs in ((layout._SEGMENT, session_files._SEGMENT_RE), (layout._SESSION_REF, session_files._UUID_RE),
                         (layout._AGENT_NAME, auth_paths._SLUG_RE)):
        assert (theirs.pattern, theirs.flags) == (f"^{mine.pattern}$", mine.flags)
    assert (session_files.MAX_FILES, session_files.MAX_MOVE_BYTES, session_files.MAX_SEGMENTS) == (
        session_move.MAX_FILES, session_move.MAX_MOVE_BYTES, session_move.MAX_SEGMENTS)


@pytest.mark.parametrize(("value", "is_id"), [
    (SID, True), (SID.upper().replace("1", "A"), True), (f" {SID}", False), (SID[:-1], False),
    (SID.replace("-", ""), False), ("../" + SID, False), (f"{SID}x", False), ("", False)])
def test_an_id_joined_into_a_path(value, is_id):
    """UUID-shaped, and the same on both sides."""
    assert layout.is_session_ref(value) is is_id
    assert bool(session_files._UUID_RE.match(value)) is is_id and session_move.is_session_id(value) is is_id


#: An agent's name: what the platform takes as one, what a machine does.
NAMES = {
    "an-agent": (True, True), "a": (True, True), "Agent9": (True, True), "with_underscore": (True, True),
    "a" * 64: (True, True), "a" * 65: (False, False), "": (False, False), "-a": (False, False), "_a": (False, False),
    "a/b": (False, False), "..": (False, False), "a..b": (False, False), "a b": (False, False), "a\\b": (False, False),
    # A dot is a name on the platform and none on a machine. Every slug the
    # platform mints has neither (``sanitize_slug``), so no agent is refused.
    "a.b": (True, False), "a.": (True, False),
}


@pytest.mark.parametrize(("name", "here", "there"), [(n, *v) for n, v in NAMES.items()])
def test_an_agents_name(name, here, there):
    assert config.is_safe_agent_name(name) is here
    assert auth_paths.is_safe_slug(name) is layout.is_agent_name(name) is there


@pytest.mark.parametrize("rule", [layout.is_safe_segment, layout.is_session_ref, layout.is_agent_name])
def test_a_name_is_the_whole_value(rule):
    assert rule(SID) and not rule(SID + "\n") and not rule("\n" + SID) and not rule("") and not rule(None)


@pytest.mark.parametrize("display", ["My Agent", "a.b", "Ünïcode", "  x  ", "A_B", "---", "x" * 90, "com1"])
def test_a_minted_name_is_one_on_both_sides(display):
    from storage.agents.agent_store import sanitize_slug
    slug = sanitize_slug(display)
    if slug:
        assert config.is_safe_agent_name(slug) and auth_paths.is_safe_slug(slug)
        assert re.fullmatch(r"[a-z0-9-]+", slug)
