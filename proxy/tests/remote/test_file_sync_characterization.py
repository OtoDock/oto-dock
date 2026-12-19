"""Characterization of the file-sync policy in ``core/remote/file_sync.py``:
the zones of an agent's tree (the platform-only trees, the engine homes, a
canonical path, the engines' machinery, a knowledge library's mirror), which
way a path may travel for whom (``can_write_back``, ``should_sync_to_target``)
and the three-way merge ``diff_manifests`` over a corpus of platform,
machine and last-converged manifests, all called directly with no file and
no socket. A module split moves these bodies and every answer stays the same;
the flow through ``remote_workspace_sync`` is pinned by the file-flow suite.
The merge walks a set of paths, so its actions and lists are recorded sorted
by path. A later change of an answer records the golden again and says why.
"""
import dataclasses
import hashlib

from core.remote import file_sync
from core.remote.sync import winner
from tests.fixtures.characterization.golden_master import check_golden

EMPTY = f"sha256:{hashlib.sha256(b'').hexdigest()}"

# Agent-relative paths a sync meets, and the forms a wire or a hook may send.
PATHS = (
    "",
    "README.md",
    "users",
    "users/alice",
    "users/alice/workspace/a.md",
    "users/bob/workspace/b.md",
    "users/alice/.claude",
    "users/alice/.claude/history.jsonl",
    "users/alice/.claude/commands/c.md",
    "users/alice/.claude/projects/h/s.jsonl",
    "users/alice/.codex/prompts/p.md",
    "users/alice/.codex/sessions/t.jsonl",
    "users/alice/.credentials/github-tokens/t.json",
    "users/alice/workspace/.claude/settings.json",
    "workspace/notes.md",
    "workspace/.claude",
    "workspace/.claude/settings.json",
    "workspace/.claude/skills/x/SKILL.md",
    "workspace/.claude/projects/h/s.jsonl",
    "workspace/.codex/config.toml",
    "workspace/.codex/prompts/p.md",
    "workspace/.codex/state_5.sqlite",
    "workspace/repo/.claude/settings.json",
    "workspace/repo/.claude/projects/h/s.jsonl",
    "workspace\\win.md",
    "workspace/x/",
    "/workspace/abs.md",
    "workspace//double.md",
    "workspace/./dot.md",
    "workspace/../config/x.md",
    "workspace/nul\x00.md",
    "C:/Users/a/workspace/x.md",
    "knowledge/facts.md",
    "knowledge/.credentials/sa.json",
    "knowledge/shared",
    "knowledge/shared/lib-src",
    "knowledge/shared/lib-src/guide.md",
    "knowledge/shared/lib-src/marketing/plan.md",
    "knowledge/shared/lib-src/marketing-extra/plan.md",
    "knowledge/shared/other-src/doc.md",
    "config/agent.md",
    "config/context/brief.md",
    "service-accounts/sa.json",
    "externals/caller/x.txt",
    "app-releases/app/1/index.html",
    "app-data/app/db.sqlite",
    "shares/snap/s.json",
)


def _ask(fn, *args, **kwargs):
    """An answer, or the error it raised (its type and sentence)."""
    try:
        return fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001  # a raise is an answer the golden records
        return {"raised": type(e).__name__, "message": str(e)}


def _plan(spec: dict) -> dict:
    """``diff_manifests`` over one case: ``local`` as ``[path, hash, mtime]``,
    ``remote`` as the machine's dicts, ``base`` as ``{path: [hash, mtime]}``,
    ``authors`` the platform's last writer of a path, ``kwargs`` the rest."""
    local = [file_sync.FileEntry(p, h, 10, m) for p, h, m in spec.get("local", ())]
    remote = [dict(r) for r in spec.get("remote", ())]
    base = spec.get("base")
    kwargs = dict(spec.get("kwargs", {}))
    for name in ("push_only_dirs", "push_only_segments", "scrub_dirs"):
        if name in kwargs:
            kwargs[name] = set(kwargs[name])
    if "writable_libraries" in kwargs and kwargs["writable_libraries"] is not None:
        kwargs["writable_libraries"] = frozenset(tuple(x) for x in kwargs["writable_libraries"])
    authors = spec.get("authors")
    plan = file_sync.diff_manifests(
        local, remote,
        base=None if base is None else {k: tuple(v) for k, v in base.items()},
        tombstones=spec.get("tombstones"), holds=spec.get("holds"),
        author_of=None if authors is None else authors.get, **kwargs)
    return {
        "actions": sorted((dataclasses.asdict(a) for a in plan.actions), key=lambda a: a["rel_path"]),
        "to_scrub": sorted(plan.to_scrub),
        "left_unread": sorted(plan.left_unread),
    }


def _corpus(cases: dict) -> dict:
    return {name: {"case": spec, "plan": _plan(spec)} for name, spec in cases.items()}


def _r(path: str, h: str, mtime: float = 1.0) -> dict:
    return {"path": path, "hash": h, "mtime": mtime}


# A file both sides hold, so the machine's tree counts as alive.
KEEP_L = ["workspace/keep.txt", "sha256:keep", 1.0]
KEEP_R = _r("workspace/keep.txt", "sha256:keep")
KEEP_B = {"workspace/keep.txt": ["sha256:keep", 1.0]}
EDITOR = {"target_role": "editor", "target_username": "alice"}


def test_the_zones_of_the_tree():
    table = {}
    for path in PATHS:
        table[path] = {
            "is_platform_only_tree": _ask(file_sync.is_platform_only_tree, path),
            "is_unsynced_engine_home_path": _ask(file_sync.is_unsynced_engine_home_path, path),
            "is_canonical_rel_path": _ask(file_sync.is_canonical_rel_path, path),
            "is_engine_machinery_path": _ask(file_sync.is_engine_machinery_path, path),
            "library_mirror_source": _ask(file_sync.library_mirror_source, path),
        }
    homes = {d: _ask(file_sync._engine_home_children, d) for d in (
        "workspace/.claude", "workspace/.codex", "workspace/.git", "users/alice/.claude",
        "users/alice/.codex", "users/alice/workspace/.claude", "workspace", ".claude", "")}
    check_golden("file-sync/zones", {"paths": table, "engine_home_children": homes})


def test_the_zone_constants():
    check_golden("file-sync/constants", {
        "INCLUDE_DOTTED_DIRS": file_sync.INCLUDE_DOTTED_DIRS,
        "PLATFORM_ONLY_TREES": file_sync.PLATFORM_ONLY_TREES,
        "SATELLITE_OWNED_SUBPATHS": file_sync.SATELLITE_OWNED_SUBPATHS,
        "_ENGINE_HOME_SYNCED_CHILDREN": file_sync._ENGINE_HOME_SYNCED_CHILDREN,
        "DEFAULT_PUSH_ONLY_PREFIXES": file_sync.DEFAULT_PUSH_ONLY_PREFIXES,
        "DEFAULT_PUSH_ONLY_SEGMENTS": file_sync.DEFAULT_PUSH_ONLY_SEGMENTS,
        "CLOCK_JITTER_MARGIN_SECONDS": winner.CLOCK_JITTER_MARGIN_SECONDS,
    })


def test_the_library_of_a_mirror_path():
    libraries = {
        "none": None,
        "empty": [],
        "whole-folder": [["lib-src", ""]],
        "marketing": [["lib-src", "marketing"]],
        "nested": [["lib-src", "marketing/q3"]],
        "other-source": [["other-src", ""]],
        "both": [["other-src", "x"], ["lib-src", "marketing"], ["lib-src", ""]],
    }
    paths = (
        "knowledge/shared/lib-src/guide.md",
        "knowledge/shared/lib-src/marketing/plan.md",
        "knowledge/shared/lib-src/marketing/q3/plan.md",
        "knowledge/shared/lib-src/marketing-extra/plan.md",
        "knowledge/shared/lib-src",
        "knowledge/shared",
        "knowledge/shared/other-src/doc.md",
        "knowledge/facts.md",
        "workspace/shared/lib-src/x.md",
    )
    table = {
        path: {name: _ask(file_sync.library_for_mirror_rel, path,
                          None if libs is None else [tuple(x) for x in libs])
               for name, libs in libraries.items()}
        for path in paths
    }
    check_golden("file-sync/library-for-mirror", {"libraries": libraries, "answers": table})


# The sessions a write-back is asked for: (role, username, mount_username,
# writable_libraries, knowledge_rw).
WRITE_BACK_CONTEXTS = {
    "manager alice": ("manager", "alice", None, None, False),
    "admin alice, agent-scope mount": ("admin", "alice", "", None, False),
    "editor alice": ("editor", "alice", None, None, False),
    "contributor alice": ("contributor", "alice", None, None, False),
    "viewer alice": ("viewer", "alice", None, None, False),
    "editor alice mounted as bob": ("editor", "alice", "bob", None, False),
    "manager service": ("manager", "", None, None, False),
    "manager service, knowledge_rw": ("manager", "", None, None, True),
    "editor service, knowledge_rw": ("editor", "", None, None, True),
    "manager alice, marketing writable": ("manager", "alice", None, [["lib-src", "marketing"]], False),
    "manager alice, whole library writable": ("manager", "alice", None, [["lib-src", ""]], False),
    "editor alice, whole library writable": ("editor", "alice", None, [["lib-src", ""]], False),
    "unknown role alice": ("", "alice", None, None, False),
}


def test_what_a_machine_may_write_back():
    table = {}
    for path in PATHS:
        row = {}
        for name, (role, username, mount, libs, krw) in WRITE_BACK_CONTEXTS.items():
            row[name] = _ask(
                file_sync.can_write_back, path, role, username, mount,
                writable_libraries=None if libs is None else frozenset(tuple(x) for x in libs),
                knowledge_rw=krw)
        table[path] = row
    check_golden("file-sync/can-write-back", {"contexts": WRITE_BACK_CONTEXTS, "answers": table})


# The targets a push is asked for: (username, role).
SYNC_TARGETS = {
    "admin-shared manager": (None, "manager"),
    "admin-shared viewer": (None, "viewer"),
    "alice editor": ("alice", "editor"),
    "alice manager": ("alice", "manager"),
    "bob admin": ("bob", "admin"),
    "agent-scope manager": ("", "manager"),
    "agent-scope no role": ("", ""),
}


def test_what_a_target_is_sent():
    table = {
        path: {name: _ask(file_sync.should_sync_to_target, path, username, role)
               for name, (username, role) in SYNC_TARGETS.items()}
        for path in PATHS
    }
    check_golden("file-sync/should-sync-to-target", {"targets": SYNC_TARGETS, "answers": table})


def test_the_removed_kept_notice():
    from core.remote.sync.merge import removed_kept_notice
    check_golden("file-sync/removed-kept-notice", {
        str(n): removed_kept_notice([f"file-{i}.md" for i in range(1, n + 1)], "studio-pc") for n in (1, 2, 3, 4, 7)
    })


def test_the_both_stay_notice():
    from core.remote.sync.merge import both_stay_notice
    check_golden("file-sync/both-stay-notice", {
        f"{'writes back' if back else 'may not write back'} {n}": both_stay_notice(
            [f"file-{i}.md" for i in range(1, n + 1)], "ben-laptop", writes_back=back)
        for back in (True, False) for n in (1, 3, 7)
    })


def test_the_kept_notice():
    from core.remote.sync.merge import kept_notice
    check_golden("file-sync/kept-notice", {
        f"{side} {n}": kept_notice([f"file-{i}.md" for i in range(1, n + 1)], "studio-pc", side=side)
        for side in ("platform", "satellite") for n in (1, 2, 3, 4, 7)
    })


def test_a_merge_where_both_sides_hold_the_file():
    p = "workspace/doc.md"
    cases = {
        "in sync, no base": {"local": [[p, "sha256:a", 1.0]], "remote": [_r(p, "sha256:a")],
                             "kwargs": EDITOR},
        "in sync, converged": {"local": [[p, "sha256:a", 1.0]], "remote": [_r(p, "sha256:a")],
                               "base": {p: ["sha256:a", 1.0]}, "kwargs": EDITOR},
        "in sync, stale base and a tombstone": {
            "local": [[p, "sha256:a", 1.0]], "remote": [_r(p, "sha256:a")],
            "base": {p: ["sha256:old", 1.0]}, "tombstones": {p: 5.0}, "kwargs": EDITOR},
        "the machine changed it": {"local": [[p, "sha256:a", 1.0]], "remote": [_r(p, "sha256:b")],
                                   "base": {p: ["sha256:a", 1.0]}, "kwargs": EDITOR},
        "the machine changed it, a viewer": {
            "local": [[p, "sha256:a", 1.0]], "remote": [_r(p, "sha256:b")],
            "base": {p: ["sha256:a", 1.0]}, "kwargs": {"target_role": "viewer", "target_username": "alice"}},
        "the platform changed it": {"local": [[p, "sha256:b", 1.0]], "remote": [_r(p, "sha256:a")],
                                    "base": {p: ["sha256:a", 1.0]}, "tombstones": {p: 3.0},
                                    "kwargs": EDITOR},
        "first contact, no clock offset": {
            "local": [[p, "sha256:a", 100.0]], "remote": [_r(p, "sha256:b", 500.0)], "kwargs": EDITOR},
        "both changed, the machine newer": {
            "local": [[p, "sha256:a", 100.0]], "remote": [_r(p, "sha256:b", 200.0)],
            "base": {p: ["sha256:o", 1.0]}, "kwargs": {**EDITOR, "clock_offset": 0.0}},
        "both changed, within the jitter margin": {
            "local": [[p, "sha256:a", 100.0]], "remote": [_r(p, "sha256:b", 101.5)],
            "base": {p: ["sha256:o", 1.0]}, "kwargs": {**EDITOR, "clock_offset": 0.0}},
        "both changed, just past the margin": {
            "local": [[p, "sha256:a", 100.0]], "remote": [_r(p, "sha256:b", 102.5)],
            "base": {p: ["sha256:o", 1.0]}, "kwargs": {**EDITOR, "clock_offset": 0.0}},
        "both changed, the offset makes the machine newer": {
            "local": [[p, "sha256:a", 100.0]], "remote": [_r(p, "sha256:b", 90.0)],
            "base": {p: ["sha256:o", 1.0]}, "kwargs": {**EDITOR, "clock_offset": 20.0}},
        "both changed, the offset makes the platform newer": {
            "local": [[p, "sha256:a", 100.0]], "remote": [_r(p, "sha256:b", 110.0)],
            "base": {p: ["sha256:o", 1.0]}, "kwargs": {**EDITOR, "clock_offset": -20.0}},
        "a mtime given as text": {
            "local": [[p, "sha256:a", 100.0]], "remote": [{"path": p, "hash": "sha256:b", "mtime": "300"}],
            "kwargs": {**EDITOR, "clock_offset": 0.0}},
    }
    check_golden("file-sync/merge-both-held", _corpus(cases))


def test_the_captures_of_a_divergence():
    p = "workspace/shared.md"
    newer = {"local": [[p, "sha256:a", 100.0]], "remote": [_r(p, "sha256:b", 200.0)],
             "base": {p: ["sha256:o", 1.0]}}
    older = {"local": [[p, "sha256:a", 200.0]], "remote": [_r(p, "sha256:b", 100.0)],
             "base": {p: ["sha256:o", 1.0]}}
    on_time = {"target_role": "editor", "target_username": "alice", "satellite_user": "alice",
               "clock_offset": 0.0}
    mine = "users/alice/workspace/own.md"
    cases = {
        "another person, the platform wins": {**older, "authors": {p: "bob"}, "kwargs": on_time},
        "another person, the machine wins": {**newer, "authors": {p: "bob"}, "kwargs": on_time},
        "the same person": {**newer, "authors": {p: "alice"}, "kwargs": on_time},
        "an unknown author": {**newer, "authors": {}, "kwargs": on_time},
        "an agent-scope session": {**older, "authors": {p: "bob"},
                                   "kwargs": {**on_time, "satellite_user": ""}},
        "a personal path": {"local": [[mine, "sha256:a", 100.0]], "remote": [_r(mine, "sha256:b", 200.0)],
                            "base": {mine: ["sha256:o", 1.0]}, "authors": {mine: "bob"}, "kwargs": on_time},
        "the machine wins but may not write": {
            **newer, "authors": {p: "bob"}, "kwargs": {**on_time, "target_role": "viewer"}},
    }
    check_golden("file-sync/merge-captures", _corpus(cases))


def test_a_merge_where_one_side_lost_the_file():
    p = "workspace/gone.md"
    alive = {"remote": [KEEP_R]}
    cases = {
        "the machine deleted it": {
            "local": [KEEP_L, [p, "sha256:v1", 1.0]], **alive,
            "base": {**KEEP_B, p: ["sha256:v1", 1.0]}, "kwargs": EDITOR},
        "the machine's tree is empty": {
            "local": [KEEP_L, [p, "sha256:v1", 1.0]], "remote": [],
            "base": {**KEEP_B, p: ["sha256:v1", 1.0]}, "kwargs": EDITOR},
        "an empty file is never read as deleted": {
            "local": [KEEP_L, [p, EMPTY, 1.0]], **alive,
            "base": {**KEEP_B, p: [EMPTY, 1.0]}, "kwargs": EDITOR},
        "config is never read as deleted": {
            "local": [KEEP_L, ["config/agent.md", "sha256:v1", 1.0]], **alive,
            "base": {**KEEP_B, "config/agent.md": ["sha256:v1", 1.0]},
            "kwargs": {"target_role": "manager", "target_username": "alice", "push_only_dirs": []}},
        "the platform edited it since": {
            "local": [KEEP_L, [p, "sha256:v2", 1.0]], **alive,
            "base": {**KEEP_B, p: ["sha256:v1", 1.0]}, "kwargs": EDITOR},
        "a viewer may not delete it": {
            "local": [KEEP_L, [p, "sha256:v1", 1.0]], **alive,
            "base": {**KEEP_B, p: ["sha256:v1", 1.0]},
            "kwargs": {"target_role": "viewer", "target_username": "alice"}},
        "re-created on the machine after the delete": {
            "local": [KEEP_L], "remote": [KEEP_R, _r(p, "sha256:v3", 200.0)], "base": KEEP_B,
            "tombstones": {p: 100.0}, "kwargs": {**EDITOR, "clock_offset": 0.0}},
        "re-created, but a viewer's": {
            "local": [KEEP_L], "remote": [KEEP_R, _r(p, "sha256:v3", 200.0)], "base": KEEP_B,
            "tombstones": {p: 100.0},
            "kwargs": {"target_role": "viewer", "target_username": "alice", "clock_offset": 0.0}},
        "the delete wins inside the margin": {
            "local": [KEEP_L], "remote": [KEEP_R, _r(p, "sha256:v3", 101.0)], "base": KEEP_B,
            "tombstones": {p: 100.0}, "kwargs": {**EDITOR, "clock_offset": 0.0}},
        "the delete wins with no clock offset": {
            "local": [KEEP_L], "remote": [KEEP_R, _r(p, "sha256:v3", 900.0)], "base": KEEP_B,
            "tombstones": {p: 100.0}, "kwargs": EDITOR},
        "only on the machine, no tombstone": {
            "local": [KEEP_L], "remote": [KEEP_R, _r(p, "sha256:v3")], "base": KEEP_B, "kwargs": EDITOR},
        "only on the machine, a viewer's": {
            "local": [KEEP_L], "remote": [KEEP_R, _r(p, "sha256:v3")], "base": KEEP_B,
            "kwargs": {"target_role": "viewer", "target_username": "alice"}},
        "gone on both sides, a base left": {
            "local": [KEEP_L], **alive, "base": {**KEEP_B, p: ["sha256:v1", 1.0]}, "kwargs": EDITOR},
        "gone on both sides, a tombstone left": {
            "local": [KEEP_L], **alive, "base": KEEP_B, "tombstones": {p: 5.0}, "kwargs": EDITOR},
    }
    check_golden("file-sync/merge-one-side", _corpus(cases))


def test_the_trees_that_never_leave_the_platform_and_other_peoples_files():
    remote = [
        _r("users/alice/workspace/a.md", "sha256:a"),
        _r("users/bob/workspace/b.md", "sha256:b"),
        _r("service-accounts/sa.json", "sha256:sa"),
        _r("knowledge/.credentials/sa.json", "sha256:kc"),
        _r("knowledge/shared/lib-src/.credentials/t.json", "sha256:mc"),
        _r("externals/caller/x.txt", "sha256:ex"),
        _r("shares/snap/s.json", "sha256:sh"),
        _r("app-data/app/db.sqlite", "sha256:ad"),
        _r("workspace/w.md", "sha256:w"),
    ]
    local = [["users/alice/workspace/mine.md", "sha256:m", 1.0],
             ["users/bob/workspace/theirs.md", "sha256:t", 1.0],
             ["workspace/w.md", "sha256:w", 1.0]]
    cases = {
        "alice's own machine": {"local": local, "remote": remote,
                                "kwargs": {"target_role": "editor", "target_username": "alice"}},
        "an admin-shared machine, alice's session": {
            "local": local, "remote": remote,
            "kwargs": {"target_role": "editor", "target_username": None, "session_username": "alice"}},
        "a machine whose owner is gone": {"local": local, "remote": remote,
                                          "kwargs": {"target_role": "editor", "target_username": ""}},
        "a Shared-only agent": {"local": local, "remote": remote,
                                "base": {"users/bob/workspace/old.md": ["sha256:o", 1.0]},
                                "kwargs": {"target_role": "editor", "target_username": "alice",
                                           "exclude_user_dirs": True}},
        "a compute machine many share, alice's session": {
            "local": local, "remote": remote,
            "base": {"users/bob/workspace/old.md": ["sha256:o", 1.0]},
            "kwargs": {"target_role": "editor", "target_username": "alice", "shared_by_many": True}},
        "a compute machine many share, the agent's own run": {
            "local": local, "remote": remote,
            "kwargs": {"target_role": "manager", "target_username": "", "shared_by_many": True}},
    }
    check_golden("file-sync/merge-isolation", _corpus(cases))


def test_the_push_only_paths():
    local = [["config/agent.md", "sha256:cfg2", 1.0],
             ["workspace/.claude/skills/s/SKILL.md", "sha256:sk", 1.0],
             ["users/alice/.codex/prompts/p.md", "sha256:pr", 1.0],
             ["knowledge/shared/lib-src/guide.md", "sha256:g2", 1.0],
             ["knowledge/shared/lib-src/same.md", "sha256:s2", 1.0],
             ["knowledge/shared/lib-src/new.md", "sha256:n2", 1.0]]
    remote = [_r("config/agent.md", "sha256:cfg1"),
              _r("config/extra.md", "sha256:ex"),
              _r("workspace/.claude/skills/old/SKILL.md", "sha256:old"),
              _r("users/alice/.credentials/github-tokens/t.json", "sha256:tok"),
              _r("knowledge/shared/lib-src/guide.md", "sha256:mine"),
              _r("knowledge/shared/lib-src/same.md", "sha256:s1"),
              _r("knowledge/shared/lib-src/new.md", "sha256:n1"),
              _r("knowledge/shared/lib-src/stray.md", "sha256:st")]
    base = {"config/agent.md": ["sha256:cfg1", 1.0],
            "knowledge/shared/lib-src/guide.md": ["sha256:g1", 1.0],
            "knowledge/shared/lib-src/same.md": ["sha256:s1", 1.0]}
    mirror = ["knowledge/shared/lib-src/"]
    cases = {
        "the defaults, an admin-shared machine": {
            "local": local, "remote": remote, "base": base,
            "kwargs": {"target_role": "viewer", "target_username": None}},
        "the defaults, alice's own machine": {
            "local": local, "remote": remote, "base": base,
            "kwargs": {"target_role": "viewer", "target_username": "alice"}},
        "an owner curates config": {
            "local": local, "remote": remote, "base": base,
            "kwargs": {"target_role": "manager", "target_username": "alice", "push_only_dirs": []}},
        "a read-only library mirror, an admin-shared machine": {
            "local": local, "remote": remote, "base": base,
            "kwargs": {"target_role": "manager", "target_username": None, "session_username": "alice",
                       "push_only_dirs": ["config/", *mirror], "scrub_dirs": mirror}},
        "segments given by the caller": {
            "local": local, "remote": remote, "base": base,
            "kwargs": {"target_role": "manager", "target_username": None, "session_username": "alice",
                       "push_only_dirs": [], "push_only_segments": [".codex"]}},
    }
    check_golden("file-sync/merge-push-only", _corpus(cases))


def test_the_engine_homes_and_the_machines_own_session_state():
    # Each walk lists only the person's own folders under an engine home;
    # the rows stored for the rest (the base, the tombstone) are read as no row.
    local = [["workspace/.claude/commands/c.md", "sha256:p-cmd", 1.0],
             ["users/alice/.codex/skills/k/SKILL.md", "sha256:p-skill", 1.0],
             ["workspace/repo/.claude/settings.json", "sha256:p-repo", 1.0]]
    remote = [_r("workspace/.claude/commands/c.md", "sha256:s-cmd"),
              _r("workspace/.claude/agents/new.md", "sha256:s-agent"),
              _r("users/alice/.codex/skills/k/SKILL.md", "sha256:p-skill"),
              _r("workspace/repo/.claude/projects/h/s.jsonl", "sha256:s-proj"),
              _r("workspace/repo/.claude/tasks/s/1.json", "sha256:s-task"),
              _r("workspace/repo/.codex/sessions/t.jsonl", "sha256:s-rsess"),
              _r("workspace/repo/.claude/local.json", "sha256:s-local")]
    carried = {"base": {"workspace/.claude/history.jsonl": ["sha256:s-hist", 1.0],
                        "workspace/repo/.claude/projects/h/s.jsonl": ["sha256:old", 1.0]},
               "tombstones": {"workspace/.codex/state": 3.0,
                              "workspace/repo/.codex/sessions/t.jsonl": 3.0}}
    cases = {
        "alice's own machine": {"local": local, "remote": remote, **carried,
                                "kwargs": {"target_role": "manager", "target_username": "alice"}},
        "an admin-shared machine": {"local": local, "remote": remote, **carried,
                                    "kwargs": {"target_role": "manager", "target_username": None,
                                               "session_username": "alice"}},
    }
    check_golden("file-sync/merge-engine-homes", _corpus(cases))


def test_unread_paths_and_held_files():
    held = "workspace/held.docx"
    cases = {
        "a file the machine could not read": {
            "local": [KEEP_L, ["workspace/locked.docx", "sha256:p", 1.0],
                      ["workspace/locked-same.docx", "sha256:same", 1.0]],
            "remote": [KEEP_R, {"path": "workspace/locked.docx", "skipped": True},
                       {"path": "workspace/locked-same.docx", "skipped": True}],
            "base": {**KEEP_B, "workspace/locked-same.docx": ["sha256:same", 1.0]}, "kwargs": EDITOR},
        "a folder the machine could not list": {
            "local": [KEEP_L, ["workspace/big/a.bin", "sha256:a", 1.0], ["workspace/bigger.md", "sha256:b", 1.0]],
            "remote": [KEEP_R, {"path": "workspace/big/", "skipped": True, "dir": True},
                       _r("workspace/big/sat-only.bin", "sha256:s")],
            "base": KEEP_B, "kwargs": EDITOR},
        "the whole tree unread": {
            "local": [KEEP_L, ["workspace/x.md", "sha256:x", 1.0]],
            "remote": [{"path": "", "skipped": True, "dir": True}],
            "base": {**KEEP_B, "workspace/x.md": ["sha256:old", 1.0]}, "kwargs": EDITOR},
        "a held file, another machine": {
            "local": [KEEP_L], "remote": [KEEP_R, _r(held, "sha256:h", 50.0)], "base": KEEP_B,
            "holds": {held: 10.0}, "kwargs": {**EDITOR, "clock_offset": 5.0}},
        "a held file, a Windows machine": {
            "local": [KEEP_L], "remote": [KEEP_R, _r(held, "sha256:h", 50.0)], "base": KEEP_B,
            "holds": {held: 10.0}, "kwargs": {**EDITOR, "clock_offset": 5.0, "restore_holds": True}},
        "a held file, a Windows machine, a viewer": {
            "local": [KEEP_L], "remote": [KEEP_R, _r(held, "sha256:h", 50.0)], "base": KEEP_B,
            "holds": {held: 10.0},
            "kwargs": {"target_role": "viewer", "target_username": "alice", "clock_offset": 5.0,
                       "restore_holds": True}},
        "a held file the platform has again": {
            "local": [KEEP_L, [held, "sha256:new", 60.0]], "remote": [KEEP_R, _r(held, "sha256:new", 50.0)],
            "base": KEEP_B, "holds": {held: 10.0}, "kwargs": EDITOR},
        "a held file only the platform holds": {
            "local": [KEEP_L, [held, "sha256:new", 60.0]], "remote": [KEEP_R],
            "base": KEEP_B, "holds": {held: 10.0}, "kwargs": EDITOR},
    }
    check_golden("file-sync/merge-unread-and-holds", _corpus(cases))


def test_knowledge_and_library_write_backs():
    facts = "knowledge/facts.md"
    plan = "knowledge/shared/lib-src/marketing/plan.md"
    extra = "knowledge/shared/lib-src/marketing-extra/plan.md"
    changed = {"local": [[facts, "sha256:f1", 1.0], [plan, "sha256:p1", 1.0], [extra, "sha256:e1", 1.0]],
               "remote": [_r(facts, "sha256:f2"), _r(plan, "sha256:p2"), _r(extra, "sha256:e2")],
               "base": {facts: ["sha256:f1", 1.0], plan: ["sha256:p1", 1.0], extra: ["sha256:e1", 1.0]}}
    marketing = [["lib-src", "marketing"]]
    cases = {
        "a manager, no library writable": {**changed, "kwargs": {
            "target_role": "manager", "target_username": "alice"}},
        "a manager, marketing writable": {**changed, "kwargs": {
            "target_role": "manager", "target_username": "alice", "writable_libraries": marketing}},
        "a service session": {**changed, "kwargs": {
            "target_role": "manager", "target_username": "", "writable_libraries": marketing}},
        "a service session with manager provenance": {**changed, "kwargs": {
            "target_role": "manager", "target_username": "", "writable_libraries": marketing,
            "knowledge_rw": True}},
        "an editor, marketing writable": {**changed, "kwargs": {
            "target_role": "editor", "target_username": "alice", "writable_libraries": marketing}},
        "an admin-shared machine, the session's manager": {**changed, "kwargs": {
            "target_role": "manager", "target_username": None, "session_username": "alice",
            "writable_libraries": marketing}},
    }
    check_golden("file-sync/merge-knowledge", _corpus(cases))
