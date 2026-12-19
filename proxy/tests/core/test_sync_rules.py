"""How a manifest's reply is read (``core/sync_rules.reply_entries``)."""

import pytest

from core.sync_rules import (
    RULES,
    is_person_made_engine_file,
    other_rules,
    reply_entries,
)

HASH = "sha256:" + "ab" * 32
FILE = {"path": "workspace/a.md", "hash": HASH, "size": 3, "mtime": 1700000000.5,
        "mtime_ns": 1_700_000_000_500_000_123}
NO_NUMBERS = {"size": 0, "mtime": 0.0, "stat": None}


def test_a_file_is_its_path_hash_numbers_and_stat():
    assert reply_entries({"files": [FILE]}) == [
        {**{k: v for k, v in FILE.items() if k != "mtime_ns"},
         "stat": {"size": 3, "mtime_ns": 1_700_000_000_500_000_123}}]


@pytest.mark.parametrize("mtime_ns", [
    "absent", None, True, 1.7e18, "1700000000500000123", 2 ** 63, -2 ** 63])
def test_a_files_time_is_its_whole_number_of_ns_and_nothing_else(mtime_ns):
    """No time is worked out from the seconds: a file whose ``mtime_ns`` is not a
    whole number in range has no numbers at all, and nobody expects a stat of it."""
    entry = {k: v for k, v in FILE.items() if k != "mtime_ns"}
    if mtime_ns != "absent":
        entry["mtime_ns"] = mtime_ns
    [got] = reply_entries({"files": [entry]})
    assert {k: got[k] for k in NO_NUMBERS} == NO_NUMBERS


@pytest.mark.parametrize(("reply", "other"), [
    ({"files": [], "rules": RULES}, False), ({"files": []}, True), ({"files": [], "rules": None}, True),
    ({"files": [], "rules": 7}, True), ({"files": [], "rules": [RULES]}, True),
    ({"files": [], "rules": RULES + "-next"}, True), ({"files": [], "rules": ""}, True), (None, True)])
def test_a_reply_names_the_rules_it_was_made_by(reply, other):
    """Only the platform's own word reads an absence there as a delete. Any other
    word, a word that is not text and no word at all read it as unknown."""
    assert other_rules(reply) is other


def test_a_tree_with_no_file_says_an_empty_list():
    assert reply_entries({"files": []}) == []


@pytest.mark.parametrize("reply", [
    None, [], "files", {}, {"files": None}, {"more": False, "page": 0}, {"files": "workspace/a.md"}, {"files": {"path": "workspace/a.md"}},
    {"files": [FILE, None]}, {"files": [FILE, "workspace/a.md"]}, {"files": [FILE, ["workspace/a.md"]]},
    {"files": [{"hash": HASH}]}, {"files": [{"path": 7, "hash": HASH}]}, {"files": [{"path": "", "hash": HASH}]},
    {"files": [{"path": "", "skipped": "unreadable"}]}, {"files": [{"path": "", "dir": True}]}])
def test_a_reply_that_cannot_be_read_whole_is_refused(reply):
    """An entry dropped from it would read as a file the machine does not have."""
    assert reply_entries(reply) is None


@pytest.mark.parametrize(("entry", "why", "is_dir"), [
    ({"path": "w/a", "skipped": "unreadable"}, "unreadable", False),
    ({"path": "w", "skipped": "unreadable_dir", "dir": True}, "unreadable_dir", True),
    ({"path": "", "skipped": "unreadable_dir", "dir": True}, "unreadable_dir", True),
    ({"path": "w/a", "skipped": True, "hash": HASH}, "unreadable", False),
    ({"path": "w/a"}, "unreadable", False),
    ({"path": "w/a", "hash": ""}, "unreadable", False),
    ({"path": "w/a", "hash": 7}, "unreadable", False),
    ({"path": "w/a", "dir": True}, "unreadable", False),
    ({"path": "w", "skipped": "unreadable_dir", "dir": 1}, "unreadable_dir", False)])
def test_what_the_machine_could_not_read(entry, why, is_dir):
    assert reply_entries({"files": [entry]}) == [{"path": entry["path"], "skipped": why, "dir": is_dir}]


@pytest.mark.parametrize("numbers", [
    {}, {"size": "3", "mtime": 1.0}, {"size": -1, "mtime": 1.0}, {"size": True, "mtime": 1.0}, {"size": 3},
    {"size": 3, "mtime": "soon"}, {"size": 3, "mtime": True}, {"size": 3, "mtime": float("nan")},
    {"size": 3, "mtime": float("inf")}, {"size": 3.0, "mtime": 1.0},
    {"size": 2 ** 63, "mtime": 1.0}, {"size": 10 ** 400, "mtime": 1.0}, {"size": 3, "mtime": 10 ** 400},
    {"size": 3, "mtime": -10 ** 400}, {"size": 3, "mtime": 1e300}, {"size": 3, "mtime": 2 ** 63 / 1e9}])
def test_a_file_whose_numbers_are_none_has_no_stat_to_expect(numbers):
    entry = {"path": "w/a", "hash": HASH, "mtime_ns": 1, **numbers}
    assert reply_entries({"files": [entry]}) == [{"path": "w/a", "hash": HASH, **NO_NUMBERS}]


@pytest.mark.parametrize(("size", "mtime", "mtime_ns"), [
    (2 ** 63 - 1, 9.2e9, 2 ** 63 - 1), (0, -9.2e9, -2 ** 63 + 1), (0, 0, 0)])
def test_the_largest_numbers_a_file_has_are_read(size, mtime, mtime_ns):
    (entry,) = reply_entries({"files": [
        {"path": "w/a", "hash": HASH, "size": size, "mtime": mtime, "mtime_ns": mtime_ns}]})
    assert entry["stat"] == {"size": size, "mtime_ns": mtime_ns} and entry["size"] == size


@pytest.mark.parametrize(("path", "made"), [
    ("workspace/.claude/commands/go.md", True), ("users/alice/.codex/prompts/p.md", True),
    ("workspace/repo/.claude/agents/rev.md", True), ("workspace/.claude/skills/s/SKILL.md", True),
    ("workspace/.claude/commands", False), ("workspace/.claude/history.jsonl", False),
    ("workspace/.claude/projects/h/s.jsonl", False), ("workspace/.codex/commands/c.md", False),
    ("workspace/commands/go.md", False), ("config/.claudex/commands/go.md", False)])
def test_a_file_a_person_authors_under_an_engine_folder(path, made):
    assert is_person_made_engine_file(path) is made



# -- the rules' word -------------------------------------------------------------------------------

#: Every word the rules have had, with the fingerprint this test printed while it
#: was the platform's word. A table or a predicate that changes takes a NEW word
#: in ``core/sync_rules.py``: add it here with the fingerprint this test prints,
#: and keep the old ones.
WORDS = {
    "r1": "ade8f230ee3344c23dff12adbee9a8317cf56066fc48291b30f57613bf2a437e",
    "r2": "7275158748450452a9e3fdaef407f44523fa0a8782f0872c943f45237f2efc37",
    "r3": "c90f3b5db889acac3ae70e0adac6296d2827b19698129f81df386712c1948f1a",
}
#: Definitions of ``core/sync_rules.py`` that decide nothing a tree lists.
_NOT_RULES = frozenset({
    "RULES", "self_hash", "reply_entries", "other_rules", "_is_size", "_is_time", "_is_whole",
    "_SIZE_END", "_SECONDS_END",
    "_matcher_lock", "_matcher_cache", "is_person_made_engine_file", "is_host_local_config_name",
    "is_session_copy_name", "UNREADABLE_DIR", "LINK"})
_RULES = "proxy/core/sync_rules.py"
#: What the rules read of it (each ``layout.<name>`` in their text) is in the
#: fingerprint, with what that reads of layout in turn.
_LAYOUT = "proxy/core/layout.py"
#: Each side's part of the one walk (a ``sync_rules.WalkSide``) and what it reads
#: of its own file: the folders it refuses, the markers it reads, whether it folds
#: names, which files are a session's. They decide what that side lists as surely
#: as a table does. ``is_session_file`` is both sides' (vendored to the program).
#: Out of the fingerprint, because no word can hold them: the Unicode tables
#: ``layout.fold`` reads (``unicodedata``, ``str.casefold``), which are each
#: interpreter's own. And out because they never make an absence: the unmounted
#: set and the safe reads beneath a side (``sync_mounts``, ``safe_fs``), whose
#: refusals the program lists as skipped, and each side's manifest, which lists
#: or skips each file the walk names.
_SIDES = (("proxy/core/remote/file_sync.py", "_PlatformSide"),
          ("satellite/transport/file_sync.py", "_ProgramSide"),
          ("proxy/core/layers/codex/session_text.py", "is_session_file"))


def _canon(node) -> str:
    """A syntax tree as text that no Python version, comment or docstring
    changes: each node's type and its fields that hold something."""
    import ast
    if isinstance(node, list):
        return "[" + ",".join(_canon(n) for n in node) + "]"
    if not isinstance(node, ast.AST):
        return repr(node)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body and (
            isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)):
        node = type(node)(**{**{f: getattr(node, f, None) for f in node._fields}, "body": node.body[1:]})
    fields = [(f, getattr(node, f, None)) for f in node._fields if f not in ("ctx", "type_comment", "kind")]
    return type(node).__name__ + "(" + ",".join(
        f"{f}={_canon(v)}" for f, v in fields if v not in (None, [])) + ")"


def _definitions(text: str) -> dict:
    """Each top-level definition of a module's text: a function's or a class's
    node, an assignment's value."""
    import ast
    out: dict = {}
    for node in ast.parse(text).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            out[node.name] = node
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    out[target.id] = node.value
    return out


def _reached(definitions: dict, start) -> dict[str, str]:
    """``start`` and every definition of the same module they read, in turn,
    each as its canonical text."""
    import ast
    out: dict[str, str] = {}
    todo = list(start)
    while todo:
        name = todo.pop()
        if name in out or name not in definitions:
            continue
        out[name] = _canon(definitions[name])
        todo += [n.id for n in ast.walk(definitions[name]) if isinstance(n, ast.Name)]
    return out


def _fingerprint(texts: dict[str, str] | None = None) -> str:
    """The fingerprint of what decides a listing, each file read from the
    repository unless ``texts`` holds it (by its path there)."""
    import ast
    import hashlib

    from tests._paths import REPO_ROOT

    def defs(rel: str) -> dict:
        return _definitions((texts or {}).get(rel) or (REPO_ROOT / rel).read_text(encoding="utf-8"))

    rules = {k: v for k, v in defs(_RULES).items() if k not in _NOT_RULES}
    read_of_layout = {n.attr for v in rules.values() for n in ast.walk(v) if isinstance(n, ast.Attribute)
                      and isinstance(n.value, ast.Name) and n.value.id == "layout"}
    shown = sorted((k, _canon(v)) for k, v in rules.items())
    shown += sorted((f"layout.{k}", v) for k, v in _reached(defs(_LAYOUT), read_of_layout).items())
    for rel, name in _SIDES:
        shown += sorted((f"{rel}:{k}", v) for k, v in _reached(defs(rel), [name]).items())
    return hashlib.sha256(repr(shown).encode()).hexdigest()


def test_the_rules_word_moves_with_a_table():
    """A manifest names its rules by ``RULES``: a platform with another word
    reads an absence there as unknown. A word that stays while a table, a
    predicate or a side of the walk changes would let two walks that list apart
    read as one."""
    from core.sync_rules import RULES
    now = _fingerprint()
    assert RULES in WORDS, f"a new word: add {RULES!r}: {now!r} to WORDS"
    assert WORDS[RULES] == now, (
        f"the rules changed under the word {RULES!r}: give core/sync_rules.RULES a new word and "
        f"add it to WORDS with {now!r}")
    assert len(set(WORDS.values())) == len(WORDS)


@pytest.mark.parametrize(("rel", "old", "new"), [
    (_RULES, '"plugins",', '"plugins", "caches",'),
    (_LAYOUT, '.casefold().rstrip(". ")', ".casefold()"),
    ("proxy/core/remote/file_sync.py",
     'return None if S_ISDIR(safe_fs.lstat_beneath(self.rootfd, rel_dir).st_mode) else ""', "return None"),
    ("satellite/transport/file_sync.py",
     'return (None, st) if S_ISDIR(st.st_mode) else ("link", None)', "return (None, st)"),
    ("satellite/transport/file_sync.py", "return os.read(fd, size)", "return b\"\""),
    ("proxy/core/layers/codex/session_text.py", r"\.config\.toml|", ""),
], ids=["a table", "layout's fold", "the platform's side", "a folder the program refuses",
        "a marker the program reads", "a session's file"])
def test_the_rules_word_covers_what_either_side_lists_by(rel, old, new):
    """The fingerprint moves with each part that decides what a side lists."""
    from tests._paths import REPO_ROOT
    text = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert text.count(old) == 1
    assert _fingerprint({rel: text.replace(old, new)}) != _fingerprint()


def test_a_comment_or_a_docstring_moves_no_word():
    from tests._paths import REPO_ROOT
    rel = "satellite/transport/file_sync.py"
    text = (REPO_ROOT / rel).read_text(encoding="utf-8")
    old = '''    """This machine's side of the one walk'''
    assert text.count(old) == 1
    said = text.replace(old, '''    # A note.
    """The program's side of the one walk''')
    assert _fingerprint({rel: said}) == _fingerprint()
