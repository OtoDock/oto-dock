"""What the sync tells a person, and the record of what it told: the names a
computer cannot hold, the folders whose disk is not connected, the saves that
have not reached a computer, the copies kept in the Recover bin. Every notice
of the sync is sent from here.

A kept copy's notice is written with the copy, on its own row of the bin
(``recover_bin_store.capture``'s ``notice``), and told once its change has
ended (``tell_owed``): a cancel, an error, a lost answer or a restart between
the copy and the notice delays it, and loses nothing."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from core import agent_folder, file_commit
from core.remote.sync import landing
from core.session.visibility import SCOPE_AGENT, SCOPE_USER

logger = logging.getLogger("otodock.file-sync")

TELL_AFTER_S = 300.0


# The names a machine's people were told it cannot hold, by machine: (agent, the
# name's fold) in the order told, at most ``TOLD_MAX`` a machine. Beside them, the
# folders whose people were told they are not mounted there: (agent, folder), at
# most ``TOLD_MOUNTS_MAX`` a machine, none evicted. Kept in the platform's data folder
# (``sync-told/<machine>.json``), read at a start, so a restart tells none of them
# again. No table and not in the backup: a lost file tells each once more.
TOLD_MAX = 4096
TOLD_MOUNTS_MAX = 256
_told_names: dict[str, OrderedDict[tuple[str, str], None]] = {}
_told_mounts: dict[str, OrderedDict[tuple[str, str], None]] = {}
_told_files: dict[str, file_commit.StateFile] = {}
# The paths that wait on a machine, by machine: (agent, path) -> the wait. Two
# versions, and the bin could not keep the one that would go, so neither replaced
# the other (``wait``). In the same file ("waits"), read at a start: whether each
# was told, and who wrote the two versions. At most ``TOLD_WAITS_MAX`` a machine,
# none evicted: past it a new wait is not entered, so it still waits at every door
# but is not told, and a delete of it in OtoDock is a delete. One older than
# ``WAIT_KEEP_S`` is dropped, and a delete is a delete again.
TOLD_WAITS_MAX = 4096
WAIT_KEEP_S = 30 * 86400
# A burst of changes to a machine's file (one merge's waits) is one write, encoded
# once: each write encodes the whole file on the loop.
TOLD_SAVE_DELAY_S = 0.5
_waits: dict[str, OrderedDict[tuple[str, str], dict]] = {}


def _told_folder() -> Path:
    import config
    return config.PLATFORM_DATA_DIR / "sync-told"


def _told_file_name(machine_id: str) -> str | None:
    """The machine's file under ``sync-told``, None for an id no file is named by."""
    return f"{machine_id}.json" if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", machine_id) else None


def _told_tables() -> tuple[tuple[str, dict[str, OrderedDict[tuple[str, str], None]], int], ...]:
    return (("names", _told_names, TOLD_MAX), ("mounts", _told_mounts, TOLD_MOUNTS_MAX))


def _encode_told(machine_id: str) -> str:
    kept: dict[str, dict] = {}
    for kind, table, _bound in _told_tables():
        by_agent = kept.setdefault(kind, {})
        for agent_slug, told in table.get(machine_id, {}):
            by_agent.setdefault(agent_slug, []).append(told)
    for (agent_slug, rel_path), entry in _waits.get(machine_id, {}).items():
        kept.setdefault("waits", {}).setdefault(agent_slug, {})[rel_path] = entry
    return json.dumps(kept)


def _told_path(name: str) -> Path:
    """The machine's file. Asked on the loop, so it touches no disk: the start
    makes the folder (``load_told``)."""
    return _told_folder() / name


def _save_told(machine_id: str) -> None:
    name = _told_file_name(machine_id)
    if name is None:
        return
    writer = _told_files.get(machine_id)
    if writer is None:
        writer = _told_files[machine_id] = file_commit.StateFile(
            f"sync-told:{machine_id}", functools.partial(_told_path, name),
            functools.partial(_encode_told, machine_id), fsync=False, delay=lambda: TOLD_SAVE_DELAY_S)
    writer.mark_dirty()


def _note_told(table: dict[str, OrderedDict[tuple[str, str], None]], bound: int, machine_id: str,
               agent_slug: str, told: str) -> None:
    held = table.setdefault(machine_id, OrderedDict())
    held[(agent_slug, told)] = None
    held.move_to_end((agent_slug, told))
    while len(held) > bound:
        held.popitem(last=False)


def _told_now(machine_id: str, agent_slug: str, folded: str) -> None:
    _note_told(_told_names, TOLD_MAX, machine_id, agent_slug, folded)


async def load_told_at_start() -> None:
    """The start's step for the names and the folders told before it, off the
    loop. A read that fails is logged, and each of them is told once more."""
    try:
        await asyncio.to_thread(load_told)
    except Exception:
        logger.exception("the names and folders told before this start were not read (each is told once more)")


def load_told() -> int:
    """At a start: the names and the folders told before it, from each machine's
    file, in place of any held, the folder made first. A file that cannot be read
    tells its own once more. Blocking. Returns how many."""
    count = 0
    for _kind, table, _bound in _told_tables():
        table.clear()
    _waits.clear()
    folder = _told_folder()
    folder.mkdir(parents=True, exist_ok=True)
    for path in sorted(folder.glob("*.json")):
        machine_id = path.name[:-len(".json")]
        if _told_file_name(machine_id) != path.name:
            continue
        try:
            kept = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(kept, dict):
            continue
        # A file of names alone holds the agents' lists at its top.
        by_kind = kept if isinstance(kept.get("names"), dict) else {"names": kept}
        for kind, table, bound in _told_tables():
            by_agent = by_kind.get(kind)
            for agent_slug, told in (by_agent.items() if isinstance(by_agent, dict) else ()):
                for item in told if isinstance(told, list) else ():
                    if isinstance(agent_slug, str) and isinstance(item, str):
                        _note_told(table, bound, machine_id, agent_slug, item)
                        count += 1
        waits = by_kind.get("waits")
        for agent_slug, paths in (waits.items() if isinstance(waits, dict) else ()):
            for rel_path, entry in (paths.items() if isinstance(paths, dict) else ()):
                if (isinstance(agent_slug, str) and isinstance(rel_path, str) and isinstance(entry, dict)
                        and isinstance(entry.get("at"), (int, float)) and time.time() - entry["at"] < WAIT_KEEP_S):
                    _note_wait(machine_id, agent_slug, rel_path, entry)
                    count += 1
    return count


def _note_wait(machine_id: str, agent_slug: str, rel_path: str, entry: dict) -> bool:
    """The wait's entry, or False past the bound for a path with none yet."""
    held = _waits.setdefault(machine_id, OrderedDict())
    if (agent_slug, rel_path) not in held and len(held) >= TOLD_WAITS_MAX:
        return False
    held[(agent_slug, rel_path)] = entry
    return True


async def _pairing_identity(machine_id: str, agent_slug: str) -> tuple[str | None, str] | None:
    from core.remote.remote_execution import get_remote_layer
    return await get_remote_layer().resolve_machine_sync_identity(machine_id, agent_slug)


async def pairing(machine_id: str, agent_slug: str, rel_path: str) -> tuple[bool, bool]:
    """Whether ``rel_path`` may wait on the machine, and whether the merges that run
    there with no person (its pairing's) may write it back. A compute machine on
    another host runs none: each chat's own merge judges there, so it may. A path
    the pairing's merges hold push-only never waits: ``config/`` waits only on a
    person's own computer whose owner manages the agent, since anywhere else a
    merge with no manager puts OtoDock's over it."""
    from core import layout
    from core.remote.sync.policy import can_write_back
    from storage.knowledge import db_knowledge_libraries
    from storage.pg import run_db
    identity = await _pairing_identity(machine_id, agent_slug)
    config = rel_path.split("/", 1)[0] == layout.CONFIG
    if identity is None:
        return not config, True
    username, role = identity
    libraries = await run_db(db_knowledge_libraries.attachments_for_consumer, agent_slug)
    back = can_write_back(rel_path, role, username or "", writable_libraries=frozenset(
        (a["source_agent"], a["subdir"] or "") for a in libraries if a["writable"]))
    return back or not config, back


def wait(machine_id: str, agent_slug: str, rel_path: str, *, stat: dict | None, people: tuple[str, ...],
         kept: str, writes_back: bool, size: int, free_only: bool) -> None:
    """Neither version of ``rel_path`` replaces the other: the bin could not keep
    the one that would go (``kept``, the bin's answer). The path is left on the
    machine at its copy ``stat`` as a third copy (``UNKEPT``), so a read serves the
    platform's copy and runs no push, and it waits until a merge leaves the two
    the same or both gone (``end_waits``). ``people``: the usernames of the two
    versions' writers, either one empty when nobody is known. ``writes_back``:
    the pairing's merges may write the path back (``pairing``), so a delete of
    OtoDock's version chooses the computer's. ``size`` and ``free_only``: the copy
    the bin refused and the room its keep asked for (free room alone for a copy
    that takes no other's place), which the sweep asks again. A wait already there
    keeps its age and whether it was told."""
    from core.remote import remote_file_cache
    entry = remote_file_cache.leave(machine_id, agent_slug, rel_path, remote_file_cache.UNKEPT)
    entry.stat, entry.verdict = stat, remote_file_cache.THIRD
    remote_file_cache.clear_platform_ahead(machine_id, agent_slug, rel_path)
    held = _waits.get(machine_id)
    was = held.get((agent_slug, rel_path)) if held is not None else None
    named = sorted({person for person in people if person} | set((was or {}).get("people") or ()))
    if _note_wait(machine_id, agent_slug, rel_path, {
        "at": (was or {}).get("at") or time.time(), "told": bool((was or {}).get("told")),
        "people": named, "failed": int((was or {}).get("failed") or 0) + (kept == "failed"),
        "kept": kept, "tried_at": time.time(), "writes_back": writes_back, "size": size,
        "free_only": free_only}):
        _save_told(machine_id)


def end_waits(machine_id: str, agent_slug: str, rel_paths) -> None:
    """The waits of ``rel_paths`` end: a merge left the two copies the same or both
    gone, or a report or a read ended the path's left entry. No left entry is
    needed for it: a restart and a night away forget those, and a wait outlives
    both."""
    held = _waits.get(machine_id)
    if not held:
        return
    ended = [key for key in ((agent_slug, rel) for rel in rel_paths) if held.pop(key, None) is not None]
    if not held:
        del _waits[machine_id]
    if ended:
        _save_told(machine_id)


def _tellable(wait: dict) -> bool:
    """A wait is told once, and one whose copy did not come at its second failure:
    a failure that passes by itself must not ask people to delete a version."""
    return not wait.get("told") and (wait.get("kept") != "failed" or int(wait.get("failed") or 0) >= 2)


async def _tell_waits(connected: set[str]) -> None:
    """One notice for each computer, audience and rule of write back, of the
    files that wait and were not told: both writers, through ``audiences`` (a
    person who wrote both is told once; nobody named, as any loser). Each is
    marked told once every one of its audiences' notices went out; a failed
    send is tried by the next sweep. A restart or a night away tells none again:
    the mark is in the told file."""
    from core.remote.sync import merge
    from services.notifications import notification_manager
    from storage import database, remote_store
    from storage.pg import run_db
    for machine_id in sorted(connected):
        due: dict[tuple[str, bool], list[tuple[str, dict]]] = {}
        for (agent_slug, rel_path), wait in list(_waits.get(machine_id, {}).items()):
            if _tellable(wait):
                due.setdefault((agent_slug, bool(wait.get("writes_back", True))), []).append((rel_path, wait))
        for (agent_slug, writes_back), items in sorted(due.items()):
            try:
                machine = await run_db(remote_store.get_remote_machine, machine_id) or {}
                heard: dict[tuple[str, str], tuple[dict, list[str]]] = {}
                for rel_path, wait in items:
                    for person in wait.get("people") or [""]:
                        sub = (await run_db(database.get_user_sub_by_username, person) if person else None) or ""
                        for whom, rels in await audiences(agent_slug, sub, [rel_path]):
                            key = (str(whom.get("scope")), str(whom.get("target")))
                            heard.setdefault(key, (whom, []))[1].extend(r for r in rels if r not in heard[key][1])
            except Exception:  # a notice that did not go out stops no sweep, and is sent by the next
                logger.exception("the notice of files that wait on %s failed", machine_id[:8])
                continue
            missed: set[str] = set()
            for whom, rels in heard.values():
                try:
                    title, body = merge.both_stay_notice(
                        sorted(rel.rsplit("/", 1)[-1] for rel in rels), machine.get("name") or "a computer",
                        writes_back=writes_back)
                    await notification_manager.fire_notification(
                        title=title, body=body, severity="warning", source="platform", agent_slug=agent_slug,
                        **whom)
                except Exception:  # sent again by the next sweep
                    logger.exception("the notice of files that wait on %s failed", machine_id[:8])
                    missed.update(rels)
            for rel_path, wait in items:
                if rel_path not in missed:
                    wait["told"] = True
            _save_told(machine_id)


def waits(machine_id: str, agent_slug: str, rel_path: str) -> bool:
    """Whether ``rel_path`` waits on the machine: its wait's own entry, the one
    answer every reader asks (a left entry goes with a restart or a night away)."""
    return (agent_slug, rel_path) in _waits.get(machine_id, {})


def waiting(machine_id: str, agent_slug: str) -> dict[str, dict]:
    """The paths of ``agent_slug`` that wait on ``machine_id``, with their waits."""
    return {rel: entry for (agent, rel), entry in _waits.get(machine_id, {}).items() if agent == agent_slug}


async def tell_name(cm, machine_id: str, agent_slug: str, rel_path: str, person: str, *, twin: str) -> None:
    """The person of the save, else the folder's owner or the agent's managers,
    hear once that the file cannot be put on that computer."""
    await tell_names(cm, machine_id, agent_slug, {rel_path: twin}, person)


async def tell_names(cm, machine_id: str, agent_slug: str, names: dict[str, str], person: str = "") -> None:
    """The same for several names at once (a merge's): ``names`` maps each to the
    platform name the computer holds instead, "" for a name its system refuses.
    Of the names not told yet on that computer, one notice goes to each person
    for each of the two reasons."""
    from core.remote.sync import names as sync_names
    from core.remote.sync.merge import name_notice
    from services.notifications import notification_manager
    from storage import remote_store
    from storage.pg import run_db
    groups: dict[bool, list[tuple[str, str]]] = {}
    told = _told_names.get(machine_id, OrderedDict())
    claimed: set[tuple[str, str]] = set()
    for rel_path, twin in sorted(names.items()):
        key = (agent_slug, sync_names.fold(rel_path))
        if key in told and key not in claimed:
            continue
        # Claimed before the notice: a merge and a push at once tell once. Two
        # names of one fold in one notice are both named.
        claimed.add(key)
        _told_now(machine_id, *key)
        told = _told_names[machine_id]
        logger.info("%s/%s is not sent to %s: it cannot hold that name%s", agent_slug, rel_path, machine_id[:8],
                    f" beside {twin}" if twin else "")
        groups.setdefault(bool(twin), []).append((rel_path, twin))
    # A notice that did not go out (it raised, or its caller was cancelled) gives
    # its names back: they are told at the next push or merge of them.
    untold = {(agent_slug, sync_names.fold(rel)) for items in groups.values() for rel, _ in items}
    try:
        for items in groups.values():
            twins = dict(items)
            try:
                machine = await run_db(remote_store.get_remote_machine, machine_id) or {}
                heard = await audiences(agent_slug, person, list(twins))
            except Exception:
                logger.exception("the notice of names %s cannot hold failed", machine_id[:8])
                continue
            told_here = set(twins) - {rel for _whom, rels in heard for rel in rels}   # nobody may hear of them
            for whom, rels in heard:
                try:
                    title, body = name_notice([_apart(rel, twins[rel]) for rel in rels],
                                              machine.get("name") or "a computer", own=whom["scope"] == SCOPE_USER)
                    await notification_manager.fire_notification(
                        title=title, body=body, severity="warning", source="platform", agent_slug=agent_slug,
                        **whom)
                except Exception:
                    logger.exception("the notice of names %s cannot hold failed", machine_id[:8])
                    continue
                told_here.update(rels)
            untold.difference_update((agent_slug, sync_names.fold(rel)) for rel in told_here)
    finally:
        for key in untold:
            _told_names.get(machine_id, OrderedDict()).pop(key, None)
        if groups:
            _save_told(machine_id)


async def tell_mounts(machine_id: str, agent_slug: str, away: tuple[str, ...], platform_paths: list[str], *,
                      folds: bool = False) -> None:
    """The folders a merge's list names as not mounted on the machine (``away``,
    as ``merge.folder_prefixes`` gives them): each is told once, with how many of
    its files OtoDock keeps (of ``platform_paths``), to the agent's managers and
    to the owner of a personal folder too (``_mount_told``). A folder the list no longer
    names so is back there, and is told again when it leaves again. ``folds``:
    the machine folds names, and a folder counts the platform files of its fold."""
    from core import layout
    from core.remote.sync import merge
    from services.notifications import notification_manager
    from storage import remote_store
    from storage.pg import run_db
    folders = {prefix.rstrip("/"): prefix for prefix in away}
    told = _told_mounts.setdefault(machine_id, OrderedDict())
    # A folder under one that is away now (the whole tree, say) is not back:
    # its disk's return is not known, and it is not told again.
    away_now = tuple(layout.name_on(prefix, folds=folds) for prefix in away)
    back = [key for key in told if key[0] == agent_slug and key[1] not in folders
            and not merge.under_folders(key[1], away_now, folds=folds)]
    for key in back:
        del told[key]
    new = [folder for folder in sorted(folders) if (agent_slug, folder) not in told]
    # A folder told stays told while it is away: past the bound a new one is not
    # told at all, never told again at each merge in an older one's place.
    room = max(0, TOLD_MOUNTS_MAX - len(told))
    if len(new) > room:
        logger.warning("%d folders not mounted on %s are not told: %d are told there already",
                       len(new) - room, machine_id[:8], len(told))
        new = new[:room]
    # Claimed before the notice. One that did not go out (it raised, or its caller
    # was cancelled) gives its claim back: the next merge tells it.
    for folder in new:
        _note_told(_told_mounts, TOLD_MOUNTS_MAX, machine_id, agent_slug, folder)
    untold = set(new)
    try:
        for folder in new:
            try:
                machine = await run_db(remote_store.get_remote_machine, machine_id) or {}
                under = (layout.name_on(folders[folder], folds=folds),)
                count = sum(1 for rel in platform_paths if merge.under_folders(rel, under, folds=folds))
                title, body = merge.mount_notice(folder, count, machine.get("name") or "a computer")
                for whom in await _mount_told(agent_slug, folder):
                    await notification_manager.fire_notification(
                        title=title, body=body, severity="warning", source="platform", agent_slug=agent_slug,
                        **whom)
            except Exception:
                logger.exception("the notice of a folder not mounted on %s failed", machine_id[:8])
                continue
            untold.discard(folder)
    finally:
        for folder in untold:
            _told_mounts.get(machine_id, OrderedDict()).pop((agent_slug, folder), None)
        if back or new:
            _save_told(machine_id)


def _apart(rel_path: str, twin: str) -> tuple[str, str]:
    """Two names as a person tells them apart: from the first part where they
    differ (``reports/a.md`` and ``Reports/a.md``), the file's name alone when
    that is where."""
    if not twin:
        return rel_path.rsplit("/", 1)[-1], ""
    a, b = rel_path.split("/"), twin.split("/")
    n = 0
    while n < min(len(a), len(b)) - 1 and a[n] == b[n]:
        n += 1
    return "/".join(a[n:]), "/".join(b[n:])


async def _tell(cm, connected: set[str], now: float) -> None:
    """One notice for each computer, person and reason, of the saves that have not
    reached it ``TELL_AFTER_S`` after they were left or first failed (or whose
    merge said it cannot settle them), and whose platform copy is not the one the
    two last held. Each is marked told
    once its notice went out (or nobody can be told): a notice that failed is
    sent by the next sweep."""
    from core.remote import remote_file_cache
    from core.remote.sync import merge
    from services.notifications import notification_manager
    from storage import remote_store
    from storage.pg import run_db
    # (machine, agent, person, why) -> [(path, what to mark told)]
    due: dict[tuple[str, str, str, str], list[tuple[str, Callable[[], None]]]] = {}
    for (machine_id, agent_slug), left in list(remote_file_cache._merge_left.items()):
        for rel_path, entry in list(left.items()):
            # A path that waits is told by its wait alone (``_tell_waits``).
            if (machine_id in connected and not entry.told and not waits(machine_id, agent_slug, rel_path)
                    and entry.why not in (remote_file_cache.UNMOUNTED, remote_file_cache.UNKEPT)
                    and (now - entry.made >= TELL_AFTER_S or entry.tell_now)):
                mark = remote_file_cache._platform_ahead.get((machine_id, agent_slug, rel_path))
                changed = _changed_there(entry)
                # A path whose save keeps failing is told by its mark alone, unless the
                # copy there changed too: the entry's words are the true ones then.
                if (changed or not (mark or {}).get("failed")) and await _ahead(machine_id, agent_slug, rel_path):
                    if changed:
                        kind = merge.CHANGED
                    elif entry.why == remote_file_cache.UNREAD:
                        kind = merge.UNREAD
                    else:
                        kind = merge.FAILED          # a merge left it: its save goes at the next sync
                    due.setdefault((machine_id, agent_slug, entry.person, kind), []).append(
                        (rel_path, functools.partial(_told_with, entry, mark)))
    await _tell_waits(connected)
    for (machine_id, agent_slug, rel_path), mark in list(remote_file_cache._platform_ahead.items()):
        there = remote_file_cache.left_entry(machine_id, agent_slug, rel_path)
        if (machine_id in connected and mark.get("failed") and not mark.get("told")
                and not waits(machine_id, agent_slug, rel_path)
                and not (there is not None and (_changed_there(there)
                                                or there.why == remote_file_cache.UNMOUNTED))
                and now - mark.get("failed_at", now) >= TELL_AFTER_S):
            due.setdefault((machine_id, agent_slug, mark.get("person", ""), merge.FAILED), []).append(
                (rel_path, functools.partial(mark.__setitem__, "told", True)))
    for (machine_id, agent_slug, person, why), items in due.items():
        marks: dict[str, list[Callable[[], None]]] = {}
        for rel, told in items:
            marks.setdefault(rel, []).append(told)
        try:
            machine = await run_db(remote_store.get_remote_machine, machine_id) or {}
            heard = await audiences(agent_slug, person, list(marks))
        except Exception:  # a notice that did not go out stops no sweep, and is sent by the next
            logger.exception("the notice of saves not on %s failed", machine_id[:8])
            continue
        reached = {rel for _whom, rels in heard for rel in rels}
        # Nobody may hear of these: told. Each audience's files are told once its
        # own notice went out, so a failed send repeats that notice alone.
        done = [rel for rel in marks if rel not in reached]
        for whom, rels in heard:
            try:
                title, body = merge.not_on_computer_notice(
                    [rel.rsplit("/", 1)[-1] for rel in rels], machine.get("name") or "a computer",
                    kind=why, own=whom["scope"] == SCOPE_USER)
                await notification_manager.fire_notification(
                    title=title, body=body, severity="warning", source="platform",
                    agent_slug=agent_slug, **whom)
            except Exception:  # sent again by the next sweep, to this audience alone
                logger.exception("the notice of saves not on %s failed", machine_id[:8])
                continue
            done.extend(rels)
        for rel in done:
            for told in marks[rel]:
                told()


def _changed_there(entry) -> bool:
    """A left path whose copy on the computer changed too (refused, or a third
    copy): it is told by the entry, never as a save on its way."""
    from core.remote import remote_file_cache
    return (entry.why in (remote_file_cache.REFUSED, remote_file_cache.THIRD)
            or entry.verdict == remote_file_cache.THIRD)


def _told_with(entry, mark: dict | None) -> None:
    entry.told = True
    if mark is not None:
        mark["told"] = True


async def _ahead(machine_id: str, agent_slug: str, rel_path: str) -> bool:
    """The platform's copy is there and is not the one the two last held."""
    from core.remote import remote_file_cache
    host = agent_folder.agent_root(agent_slug) / rel_path
    digest = await asyncio.to_thread(remote_file_cache._platform_digest, agent_slug, rel_path, host)
    return bool(digest) and digest != await landing.last_held(machine_id, agent_slug, rel_path)


async def _mount_told(agent_slug: str, folder: str) -> list[dict]:
    """Who hears of a folder whose disk is away: the agent's managers, who can
    connect the disk on a computer many people share, and the owner of a
    personal folder too, once, while they may open the agent (``audiences``)."""
    from auth import roles
    from services.notifications import notification_manager
    from storage.pg import run_db
    managers = {"scope": SCOPE_AGENT, "target": agent_slug, "audience": roles.MANAGER}
    owners = [whom for whom, _rels in await audiences(agent_slug, "", [folder]) if whom["scope"] == SCOPE_USER]
    if not owners:
        return [managers]
    subs = await run_db(notification_manager.resolve_targets, SCOPE_AGENT, agent_slug, roles.MANAGER)
    return [managers] + [whom for whom in owners if whom["target"] not in subs]


def _members(agent_slug: str) -> dict[str, str]:
    """The agent's users by sub, with their role there, platform admins included:
    who may open the agent."""
    from storage.automation import notification_store
    return dict(notification_store.get_agent_members(agent_slug))


async def audiences(agent_slug: str, person: str, rels: list[str], *,
                    entries: dict[str, tuple[str, str]] | None = None) -> list[tuple[dict, list[str]]]:
    """Who hears of each of ``rels``, one audience with its files, in the order
    first met: the reader the Recover bin lets recover it (``can_restore``), by the
    entry of its copy (``entries``: the scope and owner its row holds) or the one
    the bin would make for it. A copy kept as a person's is its owner's alone,
    while they may open the agent: never the managers'. A shared one goes to
    ``person`` (a user sub) when the bin lets them recover it, else to the agent's
    managers. A file nobody may hear of is left out."""
    from auth import roles
    from storage.files import recover_bin_store
    from storage.pg import run_db
    members = await run_db(_members, agent_slug)
    managers = {"scope": SCOPE_AGENT, "target": agent_slug, "audience": roles.MANAGER}
    groups: dict[tuple[str, str], tuple[dict, list[str]]] = {}
    for rel in rels:
        scope, owner = (entries or {}).get(rel) or await run_db(recover_bin_store._resolve_scope_owner, rel)
        entry = {"rel_path": rel, "scope": scope, "owner_sub": owner}
        whom: dict | None
        if owner:
            # Kept as a person's: the bin names an owner for such an entry alone.
            whom = {"scope": SCOPE_USER, "target": owner} if members.get(owner) is not None else None
        else:
            role = members.get(person) if person else None
            whom = managers
            if role is not None and recover_bin_store.can_restore(
                    entry, person, roles.can_write_workspace(role), roles.can_manage(role), roles.is_admin(role)):
                whom = {"scope": SCOPE_USER, "target": person}
        if whom is None:
            continue
        key = (whom["scope"], str(whom["target"]))
        groups.setdefault(key, (whom, []))[1].append(rel)
    return list(groups.values())


# -- what a merge removed or left ---------------------------------------------

# The folders a computer seems to have lost whose people were not told yet, by
# (machine, agent): what each merge removed from each, summed.
_untold_lost: dict[tuple[str, str], dict[str, int]] = {}


def owe_lost_folder(machine_id: str, agent_slug: str, scope: str, count: int) -> None:
    """``count`` files a merge removed from ``scope`` in the shape of a lost folder."""
    untold = _untold_lost.setdefault((machine_id, agent_slug), {})
    untold[scope] = untold.get(scope, 0) + count


async def tell_still_there(machine_id: str, agent_slug: str, paths: list[str]) -> None:
    """Deleted files the machine still has: each is told to whom ``audiences``
    names. Its row opens nothing: the Recover bin (a ``file_conflict`` row's
    button) holds none of them, and no page opens at a folder. A path's record is
    renewed once its notice went out, or when nobody may hear of it."""
    from core.remote.sync.merge import still_there_notice
    from services.notifications import notification_manager
    from storage import remote_store
    from storage.files import file_tombstones_store
    from storage.pg import run_db

    async def _told(rels: list[str]) -> None:
        for rel in rels:
            await run_db(file_tombstones_store.keep, agent_slug, rel)

    try:
        machine = await run_db(remote_store.get_remote_machine, machine_id) or {}
        heard = await audiences(agent_slug, "", paths)
    except Exception:
        logger.exception("still-there notice failed for %s", agent_slug)
        return
    await _told([rel for rel in paths if all(rel not in rels for _whom, rels in heard)])
    for whom, rels in heard:
        try:
            title, body = still_there_notice([rel.rsplit("/", 1)[-1] for rel in rels],
                                             machine.get("name") or "a computer")
            await notification_manager.fire_notification(
                title=title, body=body, severity="info", source="platform", agent_slug=agent_slug, **whom)
            await _told(rels)
        except Exception:
            logger.exception("still-there notice failed for %s", agent_slug)


async def tell_lost_folders(machine_id: str, agent_slug: str) -> None:
    """The lost folders nobody was told of yet, under the pair's sync lock. A
    count leaves the list before its notice and is put back when the notice
    failed or the teller was cancelled: the next merge of the pair sends it,
    with what was added since. The folder's word follows whom it is told to."""
    from core.remote.sync.merge import removed_notice
    from services.notifications import notification_manager
    from storage import remote_store
    from storage.pg import run_db

    untold = _untold_lost.get((machine_id, agent_slug))
    if not untold:
        return
    for scope in list(untold):
        count = untold.pop(scope)
        try:
            machine = await run_db(remote_store.get_remote_machine, machine_id) or {}
            for whom, _rels in await audiences(agent_slug, "", [scope]):
                folder = "your personal folder" if whom["scope"] == SCOPE_USER else f"the {scope} folder"
                title, body = removed_notice(count, folder, machine.get("name") or "a computer")
                await notification_manager.fire_notification(
                    title=title, body=body, severity="warning", source="file_conflict",
                    agent_slug=agent_slug, **whom)
        except asyncio.CancelledError:
            # The notice may not have gone out: told twice is the lesser harm.
            untold[scope] = untold.get(scope, 0) + count
            raise
        except Exception:
            logger.exception("lost-folder notice failed for %s", agent_slug)
            untold[scope] = untold.get(scope, 0) + count
    if not untold:
        _untold_lost.pop((machine_id, agent_slug), None)


# -- the copies kept in the Recover bin ---------------------------------------

# What a kept copy owes, by its kind: a version a clash replaced, a copy on a
# computer a delete removed, a person's changes the document editor could not
# save, a newer version the editor's Overwrite replaced.
REPLACED, REMOVED, NOT_SAVED, OVERWRITTEN = "replaced", "removed", "not saved", "overwritten"
# A copy's notice waits this long after the last copy its agent kept, so a
# merge's copies, or a burst of reports, are one notice.
TELL_SOON_S = 2.0
_soon: dict[str, float] = {}
_tellers: dict[str, asyncio.Task] = {}
_locks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


def notice(kind: str, side: str, person: str | None, machine_id: str) -> dict:
    """What a copy kept from ``side`` (``platform`` or ``satellite``) of
    ``machine_id``'s pair owes ``person`` (a username slug, "" for nobody named),
    written with the copy."""
    return {"kind": kind, "side": side, "person": person or "", "machine": machine_id}


def tell_soon(agent_slug: str) -> None:
    """The agent's bin may owe notices now: they go ``TELL_SOON_S`` after the last
    copy, in a task of their own, which a cancel of the door does not reach."""
    from core.background import spawn
    _soon[agent_slug] = time.monotonic()
    task = _tellers.get(agent_slug)
    if task is None or task.done():
        _tellers[agent_slug] = spawn(_tell_when_quiet(agent_slug), name="tell-owed", owner="sync.told")


async def _tell_when_quiet(agent_slug: str) -> None:
    while (wait := _soon.get(agent_slug, 0.0) + TELL_SOON_S - time.monotonic()) > 0:  # noqa: ASYNC110  # a deadline each copy moves
        await asyncio.sleep(wait)
    await tell_owed(agent_slug)


def _lock(agent_slug: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    held = _locks.get(agent_slug)
    if held is None or held[0] is not loop:
        held = _locks[agent_slug] = (loop, asyncio.Lock())
    return held[1]


def _merging(machine_id: str, agent_slug: str) -> bool:
    """A merge of the pair runs now: its copies are told at its end, not one a
    minute while it runs."""
    from core.remote.satellite_connection import get_connection_manager
    lock = get_connection_manager()._sync_locks.get((machine_id, agent_slug))
    return lock is not None and lock.locked()


async def tell_owed(agent_slug: str | None = None) -> None:
    """Every notice the bin owes (of one agent, or of all: the sweep's round), but
    for the copies whose change runs (``keep.changing``) and those of a pair that
    merges. One notice for each person, kind and computer, of the copies that
    stand when it is sent. Once it went out the rows are told. A notice that did
    not go out leaves them owed: the next round sends it. A stop between the send
    and the mark sends it twice."""
    from storage.files import recover_bin_store
    from storage.pg import run_db
    try:
        rows = await run_db(recover_bin_store.owed, agent_slug)
    except Exception:  # noqa: BLE001  # a notice stops no sync: the next round asks again
        logger.warning("the notices the Recover bin owes were not read", exc_info=True)
        return
    for agent in sorted({row["agent_slug"] for row in rows}):
        async with _lock(agent):
            try:
                await _tell_agent(agent)
            except Exception:  # noqa: BLE001  # the same: what stays owed is sent by the next round
                logger.warning("the notices the Recover bin owes %s were not sent", agent, exc_info=True)


async def _tell_agent(agent_slug: str) -> None:
    from core.remote.sync import keep
    from core.remote.sync.merge import (
        kept_notice,
        not_saved_notice,
        overwritten_notice,
        removed_kept_notice,
    )
    from services.notifications import notification_manager
    from storage import database, remote_store
    from storage.files import recover_bin_store
    from storage.pg import run_db
    changing = keep.changing()
    rows = [row for row in await run_db(recover_bin_store.owed, agent_slug)
            if row["entry_id"] not in changing and not _merging(row["notice"].get("machine", ""), agent_slug)]
    if not rows:
        return
    # Who hears is asked now, not when the copy was made: the row keeps a name.
    by_person: dict[str, list[dict]] = {}
    for row in rows:
        person = str(row["notice"].get("person") or "")
        sub = (await run_db(database.get_user_sub_by_username, person) if person else None) or ""
        by_person.setdefault(sub, []).append(row)
    told: list[str] = []
    groups: dict[tuple, tuple[dict, list[dict]]] = {}
    for sub, items in by_person.items():
        by_rel: dict[str, list[dict]] = {}
        for row in items:
            by_rel.setdefault(row["rel_path"], []).append(row)
        heard = await audiences(agent_slug, sub, list(by_rel),
                                entries={row["rel_path"]: (row["scope"], row["owner_sub"]) for row in items})
        reached = {rel for _whom, rels in heard for rel in rels}
        # Nobody may hear of these: told, never asked again at each round.
        told.extend(row["entry_id"] for rel, rs in by_rel.items() if rel not in reached for row in rs)
        for whom, rels in heard:
            for rel in rels:
                for row in by_rel[rel]:
                    notice = row["notice"]
                    key = (whom["scope"], str(whom["target"]), notice.get("kind"), notice.get("side"),
                           notice.get("machine"))
                    groups.setdefault(key, (whom, []))[1].append(row)
    await run_db(recover_bin_store.mark_told, told)
    machines: dict[str, str] = {}
    # The bin's own order is the order the copies came: a reader gets one order.
    for (_scope, _target, kind, side, machine_id), (whom, items) in sorted(
            groups.items(), key=lambda group: tuple(str(part) for part in group[0])):
        try:
            if machine_id not in machines:
                machine = await run_db(remote_store.get_remote_machine, machine_id) if machine_id else None
                machines[machine_id] = (machine or {}).get("name") or "a computer"
            names = sorted(dict.fromkeys(row["original_name"] for row in items), key=str.casefold)
            if kind == REMOVED:
                title, body = removed_kept_notice(names, machines[machine_id])
            elif kind == NOT_SAVED:
                title, body = not_saved_notice(names)
            elif kind == OVERWRITTEN:
                title, body = overwritten_notice(names)
            else:
                title, body = kept_notice(names, machines[machine_id], side=side)
            await notification_manager.fire_notification(
                title=title, body=body, severity="info", source="file_conflict", agent_slug=agent_slug, **whom)
        except Exception:  # a notice that did not go out stops no sync, and is sent by the next round
            logger.exception("the notice of copies kept for %s failed", agent_slug)
            continue
        await run_db(recover_bin_store.mark_told, [row["entry_id"] for row in items])
