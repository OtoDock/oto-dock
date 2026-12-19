"""What a machine's filesystem can hold: names Windows refuses, and names a
folding filesystem (Windows, macOS) cannot hold apart.

A name Windows cannot hold (a reserved or control character, a part that ends
in a dot or a space, a device name) is never pushed there and never read as
deleted there, and its person is told once. For two names that are one under
the widest fold (NFD, casefold, the trailing dots and spaces of each part gone)
the machine itself is asked, never its system's word: one stat of each name.
The same size and time there is one file for both. That answer, or "two names
there", holds while the connection lives and neither copy moves there. A question
that gets no answer moves nothing of the names it was about.
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from core import host_os, layout

# What the machine answered for a pair of names that fold together: one file for
# both, two names there, neither name there, or no answer (a stat that did not come).
ONE, TWO, NEITHER, NO_ANSWER = "one", "two", "neither", "no answer"
# (machine, agent, name, name) -> (the connection it was asked on, ONE or TWO, and
# each name's copy there when it was asked: (size, mtime_ns), None for none).
_answers: dict[tuple[str, str, str, str], tuple[object, str, tuple]] = {}
# The platform name a merge found a folding machine holds for names that fold
# together, by (machine, agent, the fold): (the connection, the name).
_holders: dict[tuple[str, str, str], tuple[object, str]] = {}
# One platform folder's names by their fold, by (agent folder, folder, files or
# folders): (the folder's inode and time when listed, the names). A folder
# changed within the last two seconds is not kept: a change in the same tick
# as its listing would not move its time.
_folders: OrderedDict[tuple[str, str, bool], tuple[tuple[int, int], dict[str, list[str]], int]] = OrderedDict()
_FOLDERS_MAX = 512
_NAMES_MAX = 200_000                 # names held across the kept folders
_names_held = [0]
# Every push, delete, read and report asks from a worker thread.
_folders_lock = threading.Lock()
_SETTLED_NS = 2_000_000_000


def fold(rel_path: str) -> str:
    """The widest fold of a path (``layout.fold``), the paired program's too."""
    return layout.fold(rel_path)


def may_fold(cm, machine_id: str) -> bool:
    """Whether the machine's system folds names by default, by its sign-in's word
    (``host_os``): a guess that only spares a question. Whether the machine holds
    two names as one file is asked of it (``ask``)."""
    row = host_os.of(getattr(cm, "satellite_os", lambda _machine: None)(machine_id))
    return bool(row is not None and row.case_insensitive)


def unholdable(os_word: str | None, rel_path: str) -> bool:
    """A name a Windows machine cannot hold under that name (``layout``'s
    rule, which the paired program asks too)."""
    row = host_os.of(os_word)
    if row is None or row.name != host_os.WINDOWS:
        return False
    return layout.windows_refuses(rel_path)


def _copy(probe: dict) -> tuple[int, int] | None:
    return (int(probe.get("size") or 0), int(probe.get("mtime_ns") or 0)) if probe.get("exists") else None


async def ask(cm, machine_id: str, agent_slug: str, a: str, b: str) -> str:
    """Whether ``machine_id`` holds ``a`` and ``b`` as ONE file, as TWO names, as
    NEITHER (no file at either), or NO_ANSWER (a stat did not come). ONE and TWO
    are kept with the two copies they were asked at (``moved``)."""
    from core.remote import remote_file_cache
    from services.path_policy_v2 import PathRef
    conn = cm.get_connection(machine_id)
    low, high = sorted((a, b))
    key = (machine_id, agent_slug, low, high)
    known = _answers.get(key)
    if known is not None and known[0] is conn and conn is not None:
        return known[1]
    first = await remote_file_cache._probe_stat(cm, machine_id, PathRef("agent_tree", low), agent_slug=agent_slug)
    second = await remote_file_cache._probe_stat(cm, machine_id, PathRef("agent_tree", high), agent_slug=agent_slug)
    if first is None or second is None:
        return NO_ANSWER
    if not (first.get("exists") or second.get("exists")):
        return NEITHER
    one = (first.get("exists") and second.get("exists")
           and (first.get("size"), first.get("mtime_ns")) == (second.get("size"), second.get("mtime_ns")))
    answer = ONE if one else TWO
    _answers[key] = (conn, answer, (_copy(first), _copy(second)))
    return answer


def moved(machine_id: str, agent_slug: str, rel_path: str, stat: dict) -> None:
    """The machine's copy of ``rel_path`` as seen now (a probe, a list, a landing):
    an answer about it that was asked at another copy is asked again."""
    from core.remote import remote_file_cache
    for key, (_conn, _answer, copies) in list(_answers.items()):
        if key[0] != machine_id or key[1] != agent_slug or rel_path not in key[2:]:
            continue
        then = copies[key[2:].index(rel_path)]
        before = {"exists": False} if then is None else {"exists": True, "size": then[0], "mtime_ns": then[1]}
        if not remote_file_cache._same_machine_copy(before, stat):
            _answers.pop(key, None)


def _by_fold(agent_dir: Path, folder: str, files: bool) -> dict[str, list[str]]:
    """The files (or the folders) of one platform folder by their fold, listed
    beneath the agent's folder with no link followed."""
    from services.infra import safe_fs
    st = os.lstat(agent_dir) if not folder else safe_fs.lstat_beneath(agent_dir, folder)
    key, seen = (os.fspath(agent_dir), folder, files), (st.st_ino, st.st_mtime_ns)
    with _folders_lock:
        known = _folders.get(key)
        if known is not None and known[0] == seen:
            _folders.move_to_end(key)
            return known[1]
    names: dict[str, list[str]] = defaultdict(list)
    count = 0
    for step in safe_fs.walk_beneath(agent_dir, folder):
        for name in step.files if files else step.dirs:
            names[fold(name)].append(name)
            count += 1
        step.dirs.clear()
        break
    if time.time_ns() - st.st_mtime_ns >= _SETTLED_NS and count <= _NAMES_MAX:
        with _folders_lock:
            old = _folders.pop(key, None)
            _names_held[0] += count - (old[2] if old else 0)
            _folders[key] = (seen, names, count)
            while len(_folders) > _FOLDERS_MAX or _names_held[0] > _NAMES_MAX:
                _names_held[0] -= _folders.popitem(last=False)[1][2]
    return names


def platform_twins(agent_dir: Path, rel_path: str) -> list[str]:
    """The other platform files whose paths fold with ``rel_path``, part by part:
    a folder whose name folds with another's holds twins too."""
    parts = rel_path.split("/")
    at = [""]
    try:
        for n, part in enumerate(parts):
            last, want = n == len(parts) - 1, fold(part)
            at = [f"{folder}/{name}" if folder else name
                  for folder in at for name in _by_fold(agent_dir, folder, last).get(want, ())]
            if not at:
                return []
    except (OSError, ValueError):
        return []
    return sorted(p for p in at if p != rel_path)


async def held_name(cm, machine_id: str, agent_slug: str, rel_path: str, twins: list[str],
                    has_base, *, guess: bool = True) -> str | None:
    """Of ``rel_path`` and its platform ``twins``, the one name a folding machine
    holds them under, or None when it holds them apart or cannot say: the one
    the last merge read its file as on this connection, else the one with a base
    row there (``has_base(name)``), else the first in name order. ``guess``
    False: "" in place of those two, and for a question that got no answer, for a
    door that would land the machine's bytes under the name."""
    group = sorted({rel_path, *twins})
    for other in group:
        if other == rel_path:
            continue
        answer = await ask(cm, machine_id, agent_slug, rel_path, other)
        if answer == NO_ANSWER and not guess:
            return ""
        if answer != ONE:
            return None
    known = _holders.get((machine_id, agent_slug, fold(rel_path)))
    if known is not None and known[0] is cm.get_connection(machine_id) and known[1] in group:
        return known[1]
    if not guess:
        return ""
    based = [n for n in group if await has_base(n)]
    return based[0] if based else group[0]


@dataclass
class Plan:
    """What a merge reads under the platform's spelling (``aliases``: a name the
    machine lists -> the platform's), and the platform names the machine cannot
    hold there (``cannot_hold``): no push, never read as deleted."""
    aliases: dict[str, str] = field(default_factory=dict)
    cannot_hold: set[str] = field(default_factory=set)
    # A name of ``cannot_hold`` -> the platform name the machine holds instead
    # ("" for a name its system refuses), for its notice.
    twins: dict[str, str] = field(default_factory=dict)
    # Names of ``cannot_hold`` whose base row the merge ends: the machine holds
    # the holder's file, not theirs.
    unheld: set[str] = field(default_factory=set)
    # Names a question got no answer about: nothing of them moves in this merge,
    # on either side, and nobody is told.
    unanswered: set[str] = field(default_factory=set)
    # A platform name with no base there whose listed bytes are the base of a
    # deleted name of its fold -> that deleted name: the file there is the deleted
    # one, the platform's file goes there and nothing is pulled from it.
    borrowed: dict[str, str] = field(default_factory=dict)
    # Names whose platform copy is kept before the machine's file lands over it:
    # the survivor of two names the machine held as one file matching neither.
    kept_first: set[str] = field(default_factory=set)

    def renamed(self, remote_entries: list[dict]) -> list[dict]:
        return [{**e, "path": self.aliases.get(e["path"], e["path"])} for e in remote_entries]


async def plan(cm, machine_id: str, agent_slug: str, os_word: str | None, local_paths: list[str],
               remote_entries: list[dict], base: dict[str, tuple[str, float]], *,
               local_hashes: dict[str, str] | None = None, deleted: set[str] | frozenset[str] = frozenset()
               ) -> Plan:
    """A merge's names: nearly every tree has no candidate, and then nothing is
    asked. ``local_hashes``: the platform files' hashes, by name. ``deleted``: the
    names the platform holds a delete of."""
    out = Plan(cannot_hold={p for p in local_paths if unholdable(os_word, p)})
    local = set(local_paths)
    listed = {e["path"]: e.get("hash") for e in remote_entries}
    for e in remote_entries:
        if e.get("stat"):
            moved(machine_id, agent_slug, e["path"], {"exists": True, **e["stat"]})
    hashes = local_hashes or {}
    by_fold: dict[str, list[str]] = defaultdict(list)
    for p in local_paths:
        by_fold[fold(p)].append(p)
    listed_by_fold: dict[str, list[str]] = defaultdict(list)
    for p in listed:
        listed_by_fold[fold(p)].append(p)
    for remote in sorted(set(listed) - local):
        group = by_fold.get(fold(remote), [])
        # A listed name still holding the copy its own base names, other bytes
        # than the platform file's, is that file, deleted here: not the other
        # name. (A rename by case made here lists the platform file's bytes.)
        deleted_here = bool(listed[remote]) and base.get(remote, ("",))[0] == listed[remote] \
            and group and hashes.get(group[0]) != listed[remote]
        if len(group) == 1 and group[0] not in listed and not deleted_here:
            answer = await ask(cm, machine_id, agent_slug, remote, group[0])
            if answer == ONE:
                out.aliases[remote] = group[0]
            elif answer == NO_ANSWER:
                out.unanswered.update((remote, group[0]))
    seen = {out.aliases.get(r, r): h for r, h in listed.items()}
    conn = cm.get_connection(machine_id)

    def based(name: str) -> str:
        return base.get(name, ("",))[0]

    for key, group in by_fold.items():
        if len(group) < 2:
            continue
        group = sorted(group)
        answers = [await ask(cm, machine_id, agent_slug, group[0], other) for other in group[1:]]
        if NO_ANSWER in answers:
            out.unanswered.update(group, listed_by_fold.get(key, ()))
            continue
        if any(answer != ONE for answer in answers):
            continue
        shown = [p for p in group if p in seen]
        held = seen[shown[0]] if shown else None
        # The machine holds the name whose base is the hash it lists: the listed
        # name's own, else the other one's (an older release pushed both, and the
        # second landed in the first one's file: the others' bases end). Else the
        # one name with a base, else the first when none has one. Several bases
        # and none listed: which file it is cannot be told, and nothing of the
        # group moves, on either side.
        match = next((p for p in shown if based(p) == held), None) \
            or next((p for p in group if held and based(p) == held), None)
        with_base = [p for p in group if p in base]
        holder = match or (with_base[0] if len(with_base) == 1 else None if with_base else group[0])
        if holder is None:
            for p in group:
                out.cannot_hold.add(p)
                out.twins[p] = next(o for o in group if o != p)
            continue
        for p in shown:
            if p != holder:
                out.aliases[p] = holder                 # it lists the holder's file under that name
        if conn is not None:
            _holders[(machine_id, agent_slug, key)] = (conn, holder)
        for other in group:
            if other == holder:
                continue
            # The machine lists the holder's own name with the other's bytes: a
            # rename by case, and the old name goes as any file the machine removed.
            if holder in shown and held and based(other) == held:
                continue
            out.cannot_hold.add(other)
            out.twins[other] = holder
            if match and other in base:
                # Its base says the machine holds its own copy: it holds the
                # holder's file, and a later connection must not read it as this.
                out.unheld.add(other)
    _after_a_delete_of_a_twin(out, local, {out.aliases.get(r, r): h for r, h in listed.items()}, base, deleted)
    return out


def _after_a_delete_of_a_twin(out: Plan, local: set[str], listed: dict[str, str | None],
                              base: dict[str, tuple[str, float]], deleted: set[str] | frozenset[str]) -> None:
    """A platform name the machine lists (``listed``: read under the platform's
    spelling), and a deleted name of its fold that it does not: the machine holds
    one file for the two (2.0.0 pushed both). Its
    bytes are the deleted name's base, and the listed name has no base of its own:
    the file is the deleted one, so the platform's file goes there and nothing is
    pulled from it. Its bytes are neither name's base, both had one: the two
    were stuck, and the survivor's platform copy is kept before the machine's
    file lands over it."""
    gone: dict[str, list[str]] = defaultdict(list)
    for name in deleted:
        if name in base and name not in local and name not in listed:
            gone[fold(name)].append(name)
    if not gone:
        return
    for name, there in listed.items():
        twins = gone.get(fold(name), []) if name in local and there else []
        if len(twins) != 1:
            continue
        twin = twins[0]
        if name not in base and base[twin][0] == there:
            out.borrowed[name] = twin
        elif name in base and there not in (base[name][0], base[twin][0]):
            out.kept_first.add(name)
