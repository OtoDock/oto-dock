"""The three-way merge of a platform and a machine manifest: the manifest entry, each
file's action and the plan, and the words a person reads of what the sync did to
a file. Whose bytes win, and whose copy is kept, is ``winner``'s."""

import dataclasses
import hashlib
from dataclasses import dataclass, field

from core import layout
from core.remote.sync import winner
from core.remote.sync.paths import _is_satellite_owned
from core.remote.sync.policy import (
    DEFAULT_PUSH_ONLY_PREFIXES,
    DEFAULT_PUSH_ONLY_SEGMENTS,
    _is_other_user_or_sensitive,
    _is_push_only,
    can_write_back,
    library_mirror_source,
)
from core.sync_rules import is_person_made_engine_file

# Manifest hash of zero-byte content — merge logic treats empty files
# specially (see the delete-attribution guard in _resolve_merge).
_EMPTY_CONTENT_HASH = f"sha256:{hashlib.sha256(b'').hexdigest()}"


@dataclass
class FileEntry:
    """A single file in a manifest."""
    path: str       # relative to agent dir
    hash: str       # sha256:<hex>
    size: int
    mtime: float


@dataclass
class FileAction:
    """One file's resolution from the 3-way merge. The caller executes ``op``,
    then records/clears the base + tombstone + (optional) recover-bin capture."""
    rel_path: str
    op: str                            # "push" | "pull" | "delete_satellite" | "delete_platform" | "noop"
    base_hash: str | None = None       # record this as the new base (caller stats
                                       # the platform mtime); None = no base write
    clear_base: bool = False           # drop the base row (converged-to-absent)
    drop_tombstone: bool = False       # path is live again → remove its tombstone
    capture_side: str | None = None    # "platform" | "satellite": whose CURRENT
                                       # bytes to copy to the recover-bin first
    capture_reason: str | None = None  # "conflict" | "deleted"
    notify_user: str | None = None     # the loser's writer, a username slug (None:
                                       # nobody named; resolved to its reader at send)
    capture_told: bool = True          # the kept copy owes its notice
    capture_free_only: bool = False    # no common copy known: it takes free room only
    capture_based: bool | None = None  # a version that lost: a common copy was known
                                       # (the bin's mark); None for any other copy
    keep_mtime: float | None = None    # a pull that lands with this mtime (proxy
                                       # clock), not the time of the pull


@dataclass
class MergePlan:
    """Result of the 3-way merge: per-file actions + the isolation/security
    scrub list (satellite files that violate per-user/role isolation — deleted
    on the satellite, never captured, never pulled)."""
    actions: list[FileAction]
    to_scrub: list[str]
    # Platform copies that differ from the base at paths the machine could not
    # read: no side may act on them this time, and no read may take the
    # machine's copy over them (``remote_file_cache.note_merge_left``).
    left_unread: list[str] = field(default_factory=list)


def kept_notice(names: list[str], machine: str, *, side: str) -> tuple[str, str]:
    """The title and the words for copies a clash kept in the Recover bin, by the
    side they were kept from (``platform``: OtoDock's copy, ``satellite``:
    ``machine``'s). True whoever reads them, and whether the other version has
    replaced them yet or not."""
    here, there = {"platform": ("in OtoDock", f"on {machine}")}.get(side, (f"on {machine}", "in OtoDock"))
    if len(names) == 1:
        return ("Recover a file",
                f"The version of “{names[0]}” {here} differed from the one {there}, "
                "so it is kept in the Recover bin.")
    return ("Recover files",
            f"The versions of {len(names)} files {here} differed from the ones {there}, "
            f"so they are kept in the Recover bin: {_named(names)}.")


def not_saved_notice(names: list[str]) -> tuple[str, str]:
    """The title and the words for a person's changes the document editor could
    not save (a save refused while the editor was open, or its last save as it
    closed), kept in the Recover bin. Read by that person alone."""
    if len(names) == 1:
        return ("Recover your changes",
                f"Your changes to “{names[0]}” could not be saved, so they are kept in the Recover bin.")
    return ("Recover your changes",
            f"Your changes to {len(names)} files could not be saved, so they are kept in the Recover bin: "
            f"{_named(names)}.")


def overwritten_notice(names: list[str]) -> tuple[str, str]:
    """The title and the words for newer versions the document editor's
    Overwrite replaced, kept in the Recover bin first: true for the person who
    overwrote and for an agent's managers alike."""
    if len(names) == 1:
        return ("Recover a file",
                f"A save replaced a newer version of “{names[0]}”, so that version is kept in the Recover bin.")
    return ("Recover files",
            f"Saves replaced newer versions of {len(names)} files, so those versions are kept in the Recover bin: "
            f"{_named(names)}.")


def removed_kept_notice(names: list[str], machine: str) -> tuple[str, str]:
    """The title and the words for copies on ``machine`` a delete removed, kept in
    the Recover bin first: true whether the computer removed them yet or not,
    and of an old copy nobody changed there too."""
    if len(names) == 1:
        return ("Recover a file",
                f"The version of “{names[0]}” on {machine} is kept in the Recover bin, "
                "because the file was deleted or moved.")
    return ("Recover files",
            f"{len(names)} files on {machine} were deleted or moved. Their versions are kept "
            f"in the Recover bin: {_named(names)}.")


def still_there_notice(names: list[str], machine: str) -> tuple[str, str]:
    """The title and the words for deleted files a merge left on ``machine``: true
    of an edit, of an old copy nobody changed and of one that could not be read."""
    if len(names) == 1:
        return ("Still on a computer",
                f"{names[0]} was deleted, but {machine} still has a copy the Recover bin does not hold. "
                "The copy was left there. Delete it on that computer, or save it there again to bring it back.")
    preview = ", ".join(names[:3])
    more = f" +{len(names) - 3} more" if len(names) > 3 else ""
    return ("Still on a computer",
            f"{len(names)} files were deleted, but {machine} still has copies the Recover bin does not "
            "hold. The copies were left there. Delete them on that computer, or save one there again "
            f"to bring it back. The files: {preview}{more}.")


def removed_notice(count: int, folder: str, machine: str) -> tuple[str, str]:
    """The title and the words for files a merge removed because they were gone
    from ``machine``, in the shape of a lost folder. ``folder``: the folder's name
    as its reader knows it."""
    if count == 1:
        return ("File removed",
                f"1 file was removed from {folder} because it was gone from {machine}. "
                "It is in the Recover bin for up to seven days.")
    return ("Files removed",
            f"{count} files were removed from {folder} because they were gone from {machine}. "
            "They are in the Recover bin for up to seven days.")


def _disk_away(folder: str, machine: str) -> str:
    """That ``folder`` (its path, ``""`` the agent's whole folder) on ``machine``
    is on a disk that is not connected, in the words a person reads."""
    name = f"The folder {folder.rsplit('/', 1)[-1]}" if folder else "The agent's folder"
    return f"{name} on {machine} is on a disk that is not connected."


def start_refused(folder: str, machine: str) -> str:
    """What a chat refused at its start says: the folder the computer named,
    on that computer, and what to do."""
    return f"{_disk_away(folder, machine)} Connect the disk and try again."


def mount_notice(folder: str, count: int, machine: str) -> tuple[str, str]:
    """The title and the words for a folder whose disk is not mounted on ``machine``
    (``folder`` its path, ``""`` the agent's whole folder), of which OtoDock keeps
    ``count`` files."""
    gone = _disk_away(folder, machine)
    again = "Sync starts again when the disk is connected."
    if count == 0:
        return ("Disk not connected", f"{gone} {again}")
    kept = "OtoDock keeps its 1 file." if count == 1 else f"OtoDock keeps its {count} files."
    return ("Disk not connected", f"{gone} {kept} {again}")


def _named(names: list[str]) -> str:
    if len(names) == 1:
        return names[0]
    if len(names) <= 3:
        return f"{', '.join(names[:-1])} and {names[-1]}"
    return f"{', '.join(names[:3])} and {len(names) - 3} more"


def both_stay_notice(names: list[str], machine: str, *, writes_back: bool) -> tuple[str, str]:
    """The notice of files whose two versions both stay, since the bin could not
    keep the one that would go (``told.wait``). ``writes_back``: the computer may
    write them back, so a delete on either side chooses. True when it is sent;
    followed late, after the wait ended by itself, a delete would remove the one
    version both hold, hence "if they still differ". Where the computer may not
    write them back no delete is asked of anyone: OtoDock syncs them once it can
    keep a copy (a version newer there comes too: the merge the sweep owes
    compares a waiting path of a person's folder as that person)."""
    if len(names) == 1:
        lead = (f"“{names[0]}” is different in OtoDock and on {machine}. OtoDock could not keep a copy, so it "
                "replaced neither.")
        if writes_back:
            return "Two versions of a file", f"{lead} If they still differ, delete the version you do not want."
        return "Two versions of a file", f"{lead} OtoDock will sync it once it can keep a copy."
    lead = (f"{len(names)} files are different in OtoDock and on {machine}: {_named(names)}. OtoDock could not "
            "keep copies, so it replaced none of them.")
    if writes_back:
        return "Two versions of files", f"{lead} If they still differ, delete the versions you do not want."
    return "Two versions of files", f"{lead} OtoDock will sync them once it can keep copies."


# Why saves are not on a computer yet, for their notice.
CHANGED, UNREAD, FAILED = "changed", "unread", "failed"


def not_on_computer_notice(names: list[str], machine: str, *, kind: str, own: bool) -> tuple[str, str]:
    """The title and the words for saves that did not reach ``machine``: the copy
    there was changed too (``CHANGED``), it could not be read to be compared
    (``UNREAD``), or the push did not get there (``FAILED``). ``own``: told to
    the person whose save or folder it is."""
    one = len(names) == 1
    what = ("Your " if own else "") + _named(names)
    if kind == CHANGED:
        return ("Not on a computer yet",
                f"{what} {'was' if one else 'were'} not put on {machine} because "
                f"{'the file there was' if one else 'the files there were'} changed too. "
                f"{'It waits' if one else 'They wait'} until the two copies are compared.")
    if kind == UNREAD:
        return ("Not on a computer yet",
                f"{what} {'was' if one else 'were'} not put on {machine} because "
                f"{'its copy there' if one else 'their copies there'} could not be read. "
                f"{'It waits' if one else 'They wait'} until the two copies can be compared.")
    return ("Not on a computer yet", f"{what} did not reach {machine} and {'goes' if one else 'go'} "
            "there at its next sync.")


def name_notice(names: list[tuple[str, str]], machine: str, *, own: bool) -> tuple[str, str]:
    """The title and the one sentence for files a computer cannot hold under their
    names, each ``(name, twin)``: its system refuses the names (``twin`` ""), or it
    holds another file under the same name (``twin``, named when there is one)."""
    what = ("Your " if own else "") + _named([name for name, _ in names])
    twin = names[0][1]
    if len(names) == 1:
        if twin:
            return ("Not on a computer", f"{what} cannot be put on {machine} because it cannot keep it apart "
                                         f"from {twin}.")
        return ("Not on a computer", f"{what} cannot be put on {machine} because Windows does not allow that name.")
    if twin:
        return ("Not on a computer", f"{what} cannot be put on {machine} because it cannot keep each one apart "
                                     "from another file of the same name.")
    return ("Not on a computer", f"{what} cannot be put on {machine} because Windows does not allow those names.")


def _captures(keep: winner.Keep | None) -> dict:
    """A kept loser as the fields of its action."""
    if keep is None:
        return {}
    return {"capture_side": keep.side, "capture_reason": keep.reason, "notify_user": keep.notify,
            "capture_free_only": keep.free_only, "capture_based": keep.based}


def _no_missed_save(path: str, platform_hash: str, base_hash: str | None) -> str:
    return ""


def _not_removed_there(path: str) -> float | None:
    return None


def _no_unlanded(path: str) -> tuple[str, ...]:
    return ()


def folder_prefixes(remote: list[dict], skipped: str = "", *, folds: bool = False) -> tuple[str, ...]:
    """The folders a machine's manifest names as skipped whole, as path prefixes
    (``""`` the whole tree): every one, or those it skipped for ``skipped`` alone.
    ``folds``: as a machine whose system folds names tells them apart
    (``layout.name_on``), for ``under_folders`` with the same word."""
    return tuple(
        layout.name_on(f"{str(r.get('path', '')).rstrip('/')}/", folds=folds) if str(r.get("path", "")).strip("/")
        else "" for r in remote
        if r.get("skipped") and r.get("dir") and (not skipped or r.get("skipped") == skipped))


def under_folders(path: str, prefixes: tuple[str, ...], *, folds: bool = False) -> bool:
    """Whether ``path`` lies under one of ``prefixes`` (``folder_prefixes``'s, of
    the same ``folds``): on a machine that folds names, a folder covers every
    platform path of its fold."""
    return bool(prefixes) and layout.name_on(path, folds=folds).startswith(prefixes)


def _resolve_merge(
    path: str, P: str | None, S: str | None, Pm: float, Sm: float,
    B: str | None, T: float | None, *,
    clock_offset: float | None, author_of, satellite_user: str,
    target_role: str, target_username: str,
    satellite_tree_present: bool = True,
    writable_libraries: frozenset[tuple[str, str]] | None = None,
    knowledge_rw: bool = False,
    held: bool = False,
    restore_holds: bool = False,
    missed_save=_no_missed_save,
    removed_there=_not_removed_there,
    unlanded=_no_unlanded,
    waits_back: bool | None = None,
) -> FileAction | None:
    """The 3-way merge for one path (after push-only / isolation filtering).

    ``P/S/B`` = platform/satellite/base hash (``None`` = absent); ``T`` =
    tombstone ``deleted_at_mtime`` or ``None``. Returns the ``FileAction`` to take,
    or ``None`` when nothing needs doing. Every **pull** is gated by
    ``can_write_back`` — an unauthorized satellite→platform write becomes a
    no-op (leave the satellite's copy), never a clobber.

    ``held``: the path's platform copy went with the Windows hash bug
    (``windows-hash-hold``); it is never deleted on a machine, and only a
    ``restore_holds`` merge (a Windows satellite) brings the machine's copy
    back.

    ``waits_back``: the path waits (``told.wait``), and whether the machine's
    pairing may write it back; None for a path that does not wait.
    """
    def cwb() -> bool:
        return can_write_back(path, target_role, target_username,
                              writable_libraries=writable_libraries,
                              knowledge_rw=knowledge_rw)

    # --- both present ---
    if P is not None and S is not None:
        if P == S:
            # In sync. Heal a stale/absent base; retire an obsolete tombstone.
            if B != P or T is not None:
                return FileAction(path, "noop", base_hash=P, drop_tombstone=(T is not None))
            return None
        # Both present, hashes differ.
        if winner.machine_holds_ours(S, B, unlanded(path)):
            # The machine holds the platform's own copy: the one the two last
            # held, or the bytes of a push that got no answer. Nothing of the
            # machine's is there to keep, and the platform's goes there.
            return FileAction(path, "push", base_hash=P, drop_tombstone=(T is not None))
        if B is not None and P == B and S != B:
            # Only the satellite changed since base → adopt it.
            if cwb():
                return FileAction(path, "pull", base_hash=S, drop_tombstone=(T is not None))
            return None  # no write authority → leave the satellite's divergent copy
        # Both changed since base, or first-contact (no base) → divergence.
        if winner.platform_wins(Pm, Sm, clock_offset):
            keep = winner.loser_to_keep(author_of(path), satellite_user, True, based=B is not None,
                                        personal=layout.is_personal(path), missed_save=missed_save(path, P, B))
            return FileAction(path, "push", base_hash=P, drop_tombstone=(T is not None), **_captures(keep))
        if cwb():
            keep = winner.loser_to_keep(author_of(path), satellite_user, False, based=B is not None,
                                        personal=layout.is_personal(path), missed_save=missed_save(path, P, B))
            return FileAction(path, "pull", base_hash=S, drop_tombstone=(T is not None), **_captures(keep))
        # Satellite "won" on time but can't write back → nothing changes → no capture.
        return None

    # --- platform only ---
    if P is not None and S is None:
        # The satellite lacks a platform file. If it CONVERGED on this exact version
        # (B == P), its tree is still ALIVE (non-empty manifest — not a wipe), AND the
        # session has write authority for the path, then the satellite DELETED it
        # out-of-turn → propagate the delete to the platform (delete-attribution:
        # B == P is the "the satellite had THIS file and removed it" signal — no delete
        # timestamp needed). Capture the platform bytes to the recover-bin first (7-day
        # undo). Otherwise RE-PUSH, never delete from absence: a brand-new file
        # (no base), an edit-vs-delete where the platform changed it since (B != P →
        # edit wins), a viewer with no write-back authority, or a wiped/empty satellite.
        # ZERO-BYTE files are never delete-attributed: historically the
        # satellite acked-ok while silently skipping empty writes, so a
        # poisoned base (B == hash-of-empty, satellite never had the file)
        # is indistinguishable from a real satellite delete — deleting here
        # would destroy the platform's file. Re-push instead; the worst case
        # is a deliberately-deleted empty file resurrecting (safe direction).
        # CONFIG/ paths are never delete-attributed from absence either: the
        # blast radius of a wrong inference (poisoned base, satellite
        # restored from backup, tree partially lost) is the agent's prompt /
        # behavior files. A deliberate satellite-side config delete arrives
        # as a live file_changed frame DURING a session — absence at initial
        # sync is not that signal. Re-push; worst case a config file deleted
        # on an OFFLINE satellite resurrects (delete it via the dashboard or
        # in-session instead).
        if (winner.machine_delete_removes(P, B) and satellite_tree_present and cwb()
                and P != _EMPTY_CONTENT_HASH
                and path.split("/", 1)[0] != layout.CONFIG):
            return FileAction(
                path, "delete_platform", clear_base=True,
                capture_side="platform", capture_reason="deleted",
            )
        return FileAction(path, "push", base_hash=P, drop_tombstone=(T is not None))

    # --- satellite only ---
    if S is not None and P is None and held:
        # Only a Windows machine restores: its copy may hold edits the
        # platform never received, which an idle machine's older bytes must
        # not beat. The restored copy keeps that machine's mtime, so a newer
        # copy elsewhere (another Windows machine, an edit made meanwhile)
        # still wins the next divergence instead of losing to the pull's time.
        if restore_holds and cwb():
            return FileAction(path, "pull", base_hash=S, drop_tombstone=True,
                              keep_mtime=winner.platform_clock(Sm, clock_offset))
        return None
    if S is not None and P is None:
        if T is not None and waits_back and not winner.machine_holds_ours(S, B, unlanded(path)):
            # OtoDock's version of a path that waits was deleted: the computer's is
            # chosen. A merge that may not write it back leaves it as it is, and
            # never carries the delete there.
            return FileAction(path, "pull", base_hash=S, drop_tombstone=True) if cwb() else None
        if T is not None:
            if winner.outlives_delete(S, B, Sm, T, clock_offset, removed_there=removed_there(path),
                                      unlanded=unlanded(path)):
                # Re-created on the satellite AFTER the platform's delete → re-create
                # wins → adopt it and retire the tombstone.
                if cwb():
                    return FileAction(path, "pull", base_hash=S, drop_tombstone=True)
                return None
            # Delete not yet applied here (or un-orderable) → the platform's delete
            # wins: capture the satellite's bytes silently, then delete on the
            # satellite. Keep the tombstone (other idle machines still need it).
            return FileAction(
                path, "delete_satellite", clear_base=True,
                capture_side="satellite", capture_reason="deleted",
            )
        # No tombstone → never a delete → adopt the satellite-authored file.
        if cwb():
            return FileAction(path, "pull", base_hash=S)
        return None  # satellite-authored but not writable-back → leave it

    # --- both absent on this machine (reached via a stale base/tombstone key) ---
    if B is not None:
        return FileAction(path, "noop", clear_base=True)  # keep the shared tombstone
    return None


def diff_manifests(
    local: list[FileEntry],
    remote: list[dict],
    *,
    base: dict[str, tuple[str, float]] | None = None,
    tombstones: dict[str, float] | None = None,
    clock_offset: float | None = None,
    author_of=None,
    satellite_user: str = "",
    push_only_dirs: set[str] | None = None,
    push_only_segments: set[str] | None = None,
    target_username: str | None = None,
    target_role: str = "",
    session_username: str = "",
    exclude_user_dirs: bool = False,
    writable_libraries: frozenset[tuple[str, str]] | None = None,
    scrub_dirs: set[str] | None = None,
    knowledge_rw: bool = False,
    holds: dict[str, float] | None = None,
    restore_holds: bool = False,
    shared_by_many: bool = False,
    missed_save=_no_missed_save,
    removed_there=_not_removed_there,
    unlanded=_no_unlanded,
    cannot_hold: frozenset[str] = frozenset(),
    kept_first: frozenset[str] = frozenset(),
    rules_differ: bool = False,
    folds: bool = False,
    as_owner: frozenset[str] = frozenset(),
    waiting: dict[str, bool] | None = None,
) -> MergePlan:
    """Resolve a 3-way merge (platform vs satellite vs last-converged base) into a
    per-file action plan — **newest-version-wins**, not proxy-always-wins.

    Args:
        local: Platform manifest (``FileEntry`` with hash + mtime).
        remote: Satellite manifest (dicts with ``path``/``hash``/``mtime``).
            An entry with ``skipped`` (asked with ``report_skipped``)
            is there but could not be read: a file, or with ``dir`` every path
            at or under a folder (``""`` = the whole tree). Nothing is done to
            an unknown path, and it does not make the tree count as alive.
        base: ``{rel_path: (base_hash, base_mtime)}`` from ``sync_state`` — the
            hash last converged with this machine. Empty = first sync.
        tombstones: ``{rel_path: deleted_at_mtime}`` of LIVE platform tombstones —
            the only thing that authorizes deleting a satellite copy.
        clock_offset: signed ``proxy_utc − satellite_utc`` (from the heartbeat) to
            adjust satellite mtimes into the proxy clock; ``None`` = unknown →
            divergences are un-orderable → platform-wins.
        author_of: ``callable(rel_path) -> user_sub | None`` (``file_author``) for
            cross-user conflict detection.
        satellite_user: the username slug of the satellite session driving this
            sync (the satellite-side writer), for cross-user comparison. With
            ``shared_by_many`` it only found the machine's copies: nobody knows
            who wrote them.
        push_only_dirs / push_only_segments: platform-authoritative paths
            (``config/``, ``.claude``, ``.codex``, ``.credentials``) — always
            pushed, never pulled/conflicted.
        target_username / target_role: per-user/role isolation. A user-paired
            target scrubs other users' satellite files; ``can_write_back`` gates
            every pull by role.
        session_username: the SESSION's authenticated human (SecurityContext
            slug; ``""`` for service sessions) — the ``can_write_back`` identity
            on ADMIN-SHARED machines, where ``target_username`` is ``None`` by
            design (it is the machine-pairing filter, not a person). A
            user-paired machine keeps using its owner (``target_username``); an
            orphaned-owner machine (``target_username == ""``) stays
            fail-closed with no substitution.
        exclude_user_dirs: True for SHARED-ONLY agents — ``users/`` paths are
            dropped from BOTH manifests before merging (never pushed, never
            pulled, never scrubbed: a stray satellite-side copy is simply
            ignored rather than deleted from the user's disk).
        knowledge_rw: the SESSION's manager-provenance flag
            (``SecurityContext.knowledge_rw``), threaded into every
            ``can_write_back`` pull gate so the initial-sync merge and the
            per-turn ``file_changed`` applier agree on knowledge/ writes
            from agent-scope task fires. Machine-pairing merges (reconnect,
            idle sweep, presync) carry no session and pass False.
        holds: ``{rel_path: deleted_at_mtime}`` of the ``windows-hash-hold``
            tombstones (left out of ``tombstones``): never a delete on a
            machine; ``restore_holds`` (a Windows satellite) pulls a
            held file the machine has, and a held path the platform has
            again merges as usual and drops the hold.
        shared_by_many: the machine is a compute machine with its own copy,
            which many people's sessions share. ``target_username`` is then
            the session's person (``""`` for the agent's own run), and the
            other people's folders there are theirs: left out of every input,
            they are neither scrubbed, pulled nor read as deleted, and a
            ``config/`` extra stays for a manager's merge. What never leaves
            the platform is still scrubbed.
        rules_differ: the machine's list was made by other rules than the
            platform's (its ``rules`` word): a path it does not list may be a
            file its rules hide, so it is unknown there, as a path it could not
            read is. What it lists merges as any file.
        folds: the machine's system folds names (``names.may_fold``): a folder it
            skipped covers the platform paths of its fold.
        as_owner: paths of a person's folder that a merge with no person of its
            own compares as that person (``layout.user_of``): the pull gate's
            identity and the machine copy's writer. The left paths the lane's
            compare is owed.

    Returns a ``MergePlan`` (per-file ``FileAction`` list + the ``to_scrub``
    isolation deletes). Pure / side-effect-free — the caller executes it.
    """
    # NB: explicit `is not None` (NOT `or`) so a caller can pass an EMPTY set to
    # drop config/ from push-only (owner-tier config write-back) — `set() or X`
    # would wrongly fall back to the default.
    push_only_p = (
        push_only_dirs if push_only_dirs is not None
        else set(DEFAULT_PUSH_ONLY_PREFIXES)
    )
    push_only_s = (
        push_only_segments if push_only_segments is not None
        else set(DEFAULT_PUSH_ONLY_SEGMENTS)
    )
    scrub_p = scrub_dirs or set()
    base = base or {}
    tombstones = tombstones or {}
    holds = holds or {}
    if author_of is None:
        author_of = lambda _p: None

    if exclude_user_dirs:
        # Drop users/ from EVERY input (manifests + carried state) so the
        # union loop below can never manufacture an action for one.
        local = [e for e in local if not layout.is_personal(e.path)]
        remote = [r for r in remote
                  if not layout.is_personal(str(r.get("path", "")))]
        base = {k: v for k, v in base.items() if not layout.is_personal(k)}
        tombstones = {k: v for k, v in tombstones.items()
                      if not layout.is_personal(k)}
        holds = {k: v for k, v in holds.items() if not layout.is_personal(k)}
    if shared_by_many and target_username is not None:
        # Another person's folder on a machine many people share: the
        # single-owner scrub below would delete it there, and its owner's
        # next merge would then read it as deleted and delete it on the
        # platform. Only that person's own sessions merge it.
        def _theirs(p: str) -> bool:
            return layout.is_personal(p) and layout.user_of(p) != target_username
        local = [e for e in local if not _theirs(e.path)]
        remote = [r for r in remote if not _theirs(str(r.get("path", "")))]
        base = {k: v for k, v in base.items() if not _theirs(k)}
        tombstones = {k: v for k, v in tombstones.items() if not _theirs(k)}
        holds = {k: v for k, v in holds.items() if not _theirs(k)}
    unknown_files = {str(r.get("path", "")) for r in remote
                     if r.get("skipped") and not r.get("dir")}
    unknown_dirs = folder_prefixes(remote, folds=folds)
    remote = [r for r in remote if not r.get("skipped")]
    local_map = {e.path: e for e in local}
    remote_map = {r["path"]: r for r in remote}
    # The satellite tree is "alive" iff it reported ANY file. An EMPTY manifest with
    # a non-empty base = a wiped / re-imaged satellite (or a delete-EVERYTHING) → the
    # wipe-guard: never attribute deletes from absence, re-push instead. A partial
    # delete (even a big subtree) still leaves the rest of the tree reporting, so it
    # is correctly attributed — no volume heuristic.
    sat_tree_present = bool(remote_map)

    actions: list[FileAction] = []
    to_scrub: list[str] = []
    left_unread: list[str] = []

    # Iterate the union of all known keys so a both-absent file with only a stale
    # base/tombstone row still gets cleaned up.
    all_paths = set(local_map) | set(remote_map) | set(base) | set(tombstones) | set(holds)
    for path in all_paths:
        # There on the machine but unread (locked, denied, past the cap, in
        # a folder it could not list): no side may act on it this time.
        if (path in unknown_files or under_folders(path, unknown_dirs, folds=folds)
                or (rules_differ and path not in remote_map)):
            unread = local_map.get(path)
            if unread is not None and (path not in base or base[path][0] != unread.hash):
                left_unread.append(path)
            continue
        lentry = local_map.get(path)
        rentry = remote_map.get(path)
        P = lentry.hash if lentry else None
        S = rentry.get("hash") if rentry else None
        Pm = lentry.mtime if lentry else 0.0
        Sm = float(rentry.get("mtime") or 0.0) if rentry else 0.0
        brow = base.get(path)
        B = brow[0] if brow else None
        T = tombstones.get(path)  # deleted_at_mtime or None
        held = path in holds and P is None
        if path in holds and P is not None:
            T = holds[path]  # the platform has it again: the hold is obsolete

        # 1. Satellite-authoritative session state (.claude/projects, .codex/
        #    sessions) — the platform owns none of it: never push/pull/delete.
        if _is_satellite_owned(path):
            continue

        # A name the machine cannot hold there (``sync.names``): nothing is pushed,
        # push-only or not, and its absence there is never a delete.
        if path in cannot_hold:
            continue

        # 2. Platform-authoritative push-only paths — push on mismatch, scrub
        #    satellite-only extras; never pull / conflict / tombstone. The set is
        #    caller-controlled: `.claude`/`.codex`/`.credentials` (regenerated /
        #    minted by the platform) are always here; `config/` is here EXCEPT for
        #    owner-tier sessions, which curate it on the remote and sync it back.
        if _is_push_only(path, push_only_p, push_only_s):
            if P is not None:
                if S is None or P != S:
                    # A satellite copy of a READ-ONLY library mirror that
                    # differs from its base is someone's local edit about to
                    # be reverted: honor revert-to-trash, capture the
                    # satellite bytes before the platform push clobbers them.
                    # A copy equal to its base is the copy the platform last
                    # gave this machine: the library moved on while it was
                    # away, nobody changed it there, and it is pushed with no
                    # capture. No base row: kept, as nothing proves it old.
                    # A config file is kept below; the machinery's own files
                    # are pushed over with no copy.
                    capture = (S is not None and S != B
                               and library_mirror_source(path) is not None)
                    if S is not None and S != B and path.split("/", 1)[0] == layout.CONFIG:
                        # A config file edited on the computer, which a merge with no
                        # manager pushes over: kept first, as any version that loses,
                        # and its managers told.
                        actions.append(FileAction(path, "push", base_hash=P, **_captures(winner.loser_to_keep(
                            author_of(path), "" if shared_by_many else satellite_user, True, based=B is not None,
                            personal=False, first_keep=True))))
                        continue
                    actions.append(FileAction(
                        path, "push", base_hash=P,
                        capture_side="satellite" if capture else None,
                        capture_reason="conflict" if capture else None,
                        capture_told=False,
                    ))
            # A command, agent, skill or prompt file made on a person's own
            # computer, which OtoDock never gave it and never deleted, is theirs
            # and stays there. It does not travel either: no report of it is applied.
            elif S is not None and not (B is None and T is None and target_username is not None
                                        and not shared_by_many and is_person_made_engine_file(path)):
                # Satellite-only extra under a push-only path. Scrubbing is an
                # ISOLATION measure, so it applies where holding the file is an
                # anomaly: USER-paired machines (config/ never syncs to
                # non-owners) and the platform-regenerated SEGMENTS
                # (.claude/.codex/.credentials) everywhere. On an ADMIN-SHARED
                # machine (target_username None) a prefix extra (config/) is
                # legitimate pending curation — e.g. just written by an
                # owner-tier session whose identity THIS merge doesn't carry
                # (idle fingerprint sweep, reconnect catch-up, a concurrent
                # non-owner warmup) — so leave it for a merge with a real
                # owner-tier identity to pull. Scrubbing here deleted
                # owner-written config/context files.
                # ``scrub_p`` extends the everywhere-scrub set beyond the
                # regenerated segments: read-only library-mirror extras are
                # an anomaly on ANY pairing (the projector owns mirror
                # content), unlike config/ pending-curation extras.
                if ((target_username is not None and not shared_by_many)
                        or _is_push_only(path, scrub_p, push_only_s)):
                    to_scrub.append(path)
            continue

        # 3. Isolation scrub: another user's data / agent-scope creds that leaked
        #    onto a user-paired satellite — delete it there, NEVER pull (it would
        #    be a cross-user write). The local manifest already excludes these, so
        #    they only ever appear satellite-side.
        if (S is not None and target_username is not None
                and _is_other_user_or_sensitive(path, target_username)):
            to_scrub.append(path)
            continue

        # 4. The 3-way merge. The pull gate's ``can_write_back`` identity: the
        #    machine owner on user-paired targets; the session's authenticated
        #    human on admin-shared targets (``target_username is None``). An
        #    orphaned owner ("") substitutes nothing — fail-closed. A path of
        #    ``as_owner`` is compared as its folder's person.
        owner = layout.user_of(path) if path in as_owner else ""
        action = _resolve_merge(
            path, P, S, Pm, Sm, B, T,
            clock_offset=clock_offset, author_of=author_of,
            satellite_user=owner or ("" if shared_by_many else satellite_user),
            target_role=target_role,
            target_username=owner or (
                target_username if target_username is not None else session_username
            ) or "",
            satellite_tree_present=sat_tree_present,
            writable_libraries=writable_libraries,
            knowledge_rw=knowledge_rw,
            held=held,
            restore_holds=restore_holds,
            missed_save=missed_save,
            removed_there=removed_there,
            unlanded=unlanded,
            waits_back=(waiting or {}).get(path),
        )
        if action is not None and action.op == "pull" and action.capture_side is None and path in kept_first:
            # The survivor of two names the machine held as one file: the
            # platform's copy may be the other file's own, kept before it is replaced.
            action = dataclasses.replace(action, **_captures(winner.loser_to_keep(
                author_of(path), owner or ("" if shared_by_many else satellite_user), False, based=B is not None,
                personal=layout.is_personal(path))))
        if action is not None:
            actions.append(action)

    return MergePlan(actions=actions, to_scrub=to_scrub, left_unread=left_unread)
