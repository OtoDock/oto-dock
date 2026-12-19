"""PostgreSQL-backed Workspace Recover Bin store.

One row per file that was removed or overwritten **involuntarily** — a sync
reconcile when an offline satellite reconnects (proxy-wins), or a proxy-wins
overwrite of a satellite's divergent copy — or **deleted via the dashboard**.
The captured pre-change bytes live on disk under
``RECOVER_BIN_DIR/<agent_slug>/<entry_id>``; this table holds the metadata + the
recovery scope so a restore can be authorization-gated:

* ``scope='user'``  → a ``users/<slug>/...`` file; only its owner (or an admin)
  may list / restore it. ``owner_sub`` is the resolved user_sub.
* ``scope='shared'`` → a ``workspace/`` / ``knowledge/`` / ``config/`` file (or a
  ``users/<slug>/`` file whose slug no longer maps to a user); only a manager of
  the agent (or an admin) may list / restore it.

The retention sweep's working-files pass also parks an aged upload here, with
reason ``deleted``, for the same seven days.

Entries expire after 7 days (reaped by ``startup.py``'s sweep loop); the
retention sweep also drops rows whose bytes are gone and bytes no row names
(``prune_missing_blobs``, ``prune_orphan_blobs``). **No version history** — this
is a deletion/overwrite safety net, not a backup system.

Bytes live on disk rather than in a BYTEA column because a recover-bin entry can
be up to ``RECOVER_BIN_MAX_BYTES`` (the sync's own file limit unless set), far
too large to want inside Postgres. ``capture`` is the one door in: it reads a
descriptor, a file staged in the bin's own folder or bytes in hand ``CHUNK`` at a
time, hashing as it goes, so no capture holds a whole file in memory.

All functions are synchronous (called via ``asyncio.to_thread`` from async code).
The pooled connection commits on clean context exit (see ``storage/pg.py``), so
no explicit ``conn.commit()`` is needed.
"""

import contextlib
import errno
import hashlib
import json
import logging
import os
import stat
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config
from auth import roles
from core import layout
from storage.files import disk_floor, folder_limits
from storage.pg import get_conn

logger = logging.getLogger("otodock.recover-bin")

# How long a captured entry stays recoverable before the reaper drops it.
RECOVER_BIN_TTL_DAYS = 7
# An entry that ends within this time answers for no other copy any more.
_ENDS_SOON = timedelta(hours=1)
# At the disk's floor an entry kept within this long neither counts toward what
# the bin holds nor gives way, and a copy gives way only to one kept at least
# this long after it: the copies of one merge, or of one person's run of
# deletes, must not push each other out.
FLOOR_GUARD = timedelta(hours=1)
# The copies held for a change that have not made room yet (``make_room``), by
# entry: what older entries owe them at the floor (nothing when taken above it),
# so two such copies never count the same older bytes. A copy with a claim is
# no older entry: it neither counts nor gives way, however long its change
# lasts. One lock orders the floor's decisions of the process.
_promised: dict[str, tuple[str, int]] = {}
_floor_lock = threading.Lock()
# Bytes a capture reads, hashes and writes at a time.
CHUNK = 1024 * 1024
# A copy on its way in, in its agent's bin folder: the entry takes it by rename.
_STAGED = ".partial"
# Rows checked per query by the missing-blob prune.
_PRUNE_PAGE = 500
# A blob no row names is left this long before the orphan pass deletes it:
# capture() writes the bytes before it inserts the row.
_ORPHAN_GRACE_S = 86400

# The reason a file landed in the bin. Mirrored by the table's inline CHECK.
#   ``deleted``  — pre-delete bytes of a removed file (dashboard delete, a
#                  tombstone-driven satellite delete, or an applied live delete).
#   ``conflict`` — the losing side of a genuine cross-user concurrent edit on a
#                  shared file (the winner is live; the loser stays recoverable).
VALID_REASONS = ("deleted", "conflict")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _entry_path(agent_slug: str, entry_id: str) -> Path:
    """On-disk location of an entry's captured bytes (flat per agent)."""
    return config.RECOVER_BIN_DIR / agent_slug / entry_id


def remove_agent_files(agent_slug: str) -> None:
    """Unlink the whole on-disk recover-bin tree for an agent.

    Called from the agent-delete endpoint after the metadata rows are removed in
    ``agent_store.delete_agent`` — so a deleted agent leaves nothing recoverable
    behind. Best-effort; lives outside the agent folder (under
    ``RECOVER_BIN_DIR/<slug>/``) so it isn't covered by the agent-dir rmtree.
    """
    import shutil

    d = config.RECOVER_BIN_DIR / agent_slug
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)


def _resolve_scope_owner(rel_path: str) -> tuple[str, str]:
    """Derive ``(scope, owner_sub)`` from a virtual ``rel_path``.

    * ``users/<slug>/...`` → ``('user', <resolved user_sub>)`` — or
      ``('shared', '')`` when the slug no longer maps to a user, so the entry is
      never orphaned (a manager/admin can still recover it).
    * everything else (``workspace/``, ``knowledge/``, ``config/``) → ``('shared', '')``.

    The scope is derived server-side here, never trusted from a client.
    """
    parts = rel_path.split("/")
    if len(parts) >= 2 and parts[0] == layout.USERS and parts[1]:
        # Lazy import: storage.database pulls in heavier deps; importing it at
        # module load risks a cycle (mirrors storage/remote_store.py).
        from storage import database
        sub = database.get_user_sub_by_username(parts[1])
        if sub:
            return ("user", sub)
    return ("shared", "")


_NON_RECOVERABLE_SEGMENTS = frozenset({".claude", ".codex", layout.CREDENTIALS_DIR, ".config"})


def is_recoverable_path(rel_path: str) -> bool:
    """True only for real CONTENT worth recovering.

    Excludes session state + secrets — ``.claude`` / ``.codex`` (CLI session
    state + config the platform rewrites every session), ``.config`` (machine
    config), ``.credentials`` (OAuth tokens). Those are regenerated every sync
    and are never the user's work — capturing them would flood the bin AND leak
    credentials. The agent ``config/`` folder (prompt + context) is NOT excluded
    — it's manager-curated content, recoverable like ``knowledge/``.
    """
    parts = rel_path.split("/")
    if not parts:
        return False
    return not any(seg in _NON_RECOVERABLE_SEGMENTS for seg in parts)


def binned_entry(agent_slug: str, rel_path: str, source: "bytes | int | Path | None" = None, *,
                 file_hash: str = "") -> str | None:
    """The entry the bytes of ``source`` (as ``capture`` takes it) of this path
    are recoverable from, read ``CHUNK`` at a time, or the entry of the bytes
    whose ``file_hash`` the caller holds."""
    if not file_hash:
        if source is None:
            raise ValueError("binned_entry needs the bytes or their hash")
        file_hash = ("sha256:" + hashlib.sha256(source).hexdigest() if isinstance(source, bytes)
                     else _hash_of(source)[0])
    return _already_binned(agent_slug, rel_path, file_hash)


def staging_path(agent_slug: str) -> Path:
    """A new name in this agent's bin folder for a copy on its way in (a pull
    from a machine): on the entries' own disk, so ``capture`` takes it by
    rename. A name no row holds goes with the orphan prune after a day."""
    path = _entry_path(agent_slug, uuid.uuid4().hex + _STAGED)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _chunks(fd: int):
    """The bytes of ``fd`` from its start, ``CHUNK`` at a time, one past the
    bin's limit at most: that one says the file is past it."""
    offset, limit = 0, config.RECOVER_BIN_MAX_BYTES
    while offset <= limit:
        chunk = os.pread(fd, min(CHUNK, limit + 1 - offset), offset)
        if not chunk:
            return
        offset += len(chunk)
        yield chunk


def _hash_of(source: "int | Path") -> tuple[str, int]:
    """The hash and the size of a descriptor's bytes, or a staged file's."""
    fd = source if isinstance(source, int) else os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        digest, size = hashlib.sha256(), 0
        for chunk in _chunks(fd):
            digest.update(chunk)
            size += len(chunk)
        return "sha256:" + digest.hexdigest(), size
    finally:
        if fd is not source:
            os.close(fd)


def _copy_in(fd: int, staged: Path) -> tuple[str, int]:
    """``fd``'s bytes into ``staged``, hashed as they go. A file written while it
    was copied is copied once more, and then raises: the copy would hold bytes
    that never were the file."""
    for tries in range(2):
        before = _written(os.fstat(fd))
        out = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | (os.O_TRUNC if tries else os.O_EXCL),
                      0o600)
        try:
            digest, size = hashlib.sha256(), 0
            for chunk in _chunks(fd):
                digest.update(chunk)
                size += len(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[os.write(out, view):]
        finally:
            os.close(out)
        if _written(os.fstat(fd)) == before:
            return "sha256:" + digest.hexdigest(), size
    raise OSError(errno.EAGAIN, "the file was written while it was copied")


def _written(st: os.stat_result) -> tuple[int, int, int]:
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns


def agent_cap() -> int:
    """What an agent's bin holds: as much as its shared folder may (the storage
    limit set in Setup, System Settings), 0 for no limit."""
    return folder_limits.shared_folder()[0]


def room_left(agent_slug: str) -> int | None:
    """Bytes the retention sweep may still park for this agent, None when the
    bin has no cap. Half the cap is left to what people delete: a sweep that
    filled the bin would make their next delete evict an entry inside its
    seven days."""
    cap = agent_cap()
    if cap <= 0:
        return None
    with get_conn() as conn:
        used = int(conn.execute(
            "SELECT COALESCE(SUM(size), 0) AS total FROM recover_bin WHERE agent_slug=%s",
            (agent_slug,),
        ).fetchone()["total"] or 0)
    return max(0, cap // 2 - used)


def _size_binned(agent_slug: str, rel_path: str, size: int) -> bool:
    """Whether the bin holds a copy of this path of this size."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM recover_bin WHERE agent_slug=%s AND rel_path=%s AND size=%s AND expires_at > %s LIMIT 1",
            (agent_slug, rel_path, size, (_now() + _ENDS_SOON).isoformat()),
        ).fetchone() is not None


def _already_binned(agent_slug: str, rel_path: str, file_hash: str) -> str | None:
    """The entry that holds this exact version (same path + bytes) — makes
    capture idempotent. Collapses the dashboard-delete + reconnect-reconcile
    double-capture of one file, and stops a perpetually-divergent file from
    re-binning (and re-notifying) every sync. A row counts only while its bytes
    are there (it can outlive them, ``read_bytes``) and while it does not end
    within the hour: a file is removed because of this answer.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT entry_id, size FROM recover_bin WHERE agent_slug=%s AND rel_path=%s "
            "AND file_hash=%s AND expires_at > %s ORDER BY expires_at DESC",
            (agent_slug, rel_path, file_hash, (_now() + _ENDS_SOON).isoformat()),
        ).fetchall()
    return next((r["entry_id"] for r in rows if _blob_state(
        _entry_path(agent_slug, r["entry_id"]), int(r["size"] or 0)) == "ok"), None)


def restore_tier(rel_path: str) -> str:
    """The permission tier required to restore a path — mirrors who may WRITE it.

    ``user`` → personal ``users/<slug>/`` (the owner); ``editor`` → shared
    ``workspace/`` (the workspace tier: contributor, editor, manager);
    ``manager`` → ``knowledge/`` + ``config/`` (manager only). Anything else
    falls back to ``manager`` (most restrictive).
    """
    parts = rel_path.split("/")
    if parts and parts[0] == layout.USERS:
        return "user"
    if parts and parts[0] == layout.WORKSPACE:
        return "editor"
    return "manager"


def can_restore(
    entry: dict, requester_sub: str,
    can_edit: bool, can_manage: bool, is_admin: bool,
) -> bool:
    """Whether the requester may list / restore / discard this entry.

    Mirrors the write-permission tier of the path (you can recover what you
    could have written): ``can_edit`` is the requester's workspace-tier
    answer (``UserContext.can_write_workspace``). Admins count as
    manager-tier for the SHARED scopes (workspace/knowledge/config — admins
    manage agents; ``can_edit`` /
    ``can_manage`` already include them, ``is_admin`` is a defensive belt for
    callers passing per-agent-only flags) but get NO bypass for personal
    entries: a ``users/<slug>/`` file is restorable by its owner alone. Used
    by ``list_for`` AND the restore/discard endpoints so the gate is
    identical at both layers.
    """
    manager_tier = can_manage or is_admin
    tier = restore_tier(entry.get("rel_path", ""))
    if tier == roles.MANAGER:
        return manager_tier
    if tier == roles.EDITOR:
        return can_edit or is_admin
    # tier == "user": the owner restores — nobody else, admins included; an
    # orphaned personal file (slug no longer maps to a user → no owner_sub)
    # falls back to manager-tier so it is never left unrecoverable.
    owner = entry.get("owner_sub") or ""
    return (owner == requester_sub) if owner else manager_tier


def make_room(agent_slug: str, spare: str) -> None:
    """Evict this agent's oldest entries until the bin is under its cap again,
    for one that was taken past it (``capture(over_cap=)``). ``spare`` stays. At
    the disk's floor as much as ``spare`` holds goes too, counting what the cap
    took, from the entries older than ``FLOOR_GUARD`` alone (``capture``
    promised them to it): those kept at least that long before ``spare``, so
    the bin does not grow and no copy gives way to one kept within the hour after
    it."""
    with _floor_lock:
        _promised.pop(spare, None)               # its change has ended, whatever follows
    freed = _enforce_agent_cap(agent_slug, 0, spare)
    with _floor_lock:
        if _at_floor(agent_slug, 0):
            with get_conn() as conn:
                row = conn.execute("SELECT size, binned_at FROM recover_bin WHERE entry_id=%s",
                                   (spare,)).fetchone()
            if row is not None:
                before = (datetime.fromisoformat(row["binned_at"]) - FLOOR_GUARD).isoformat()
                _give_way(agent_slug, int(row["size"] or 0), spare, freed=freed, before=before)


def _at_floor(agent_slug: str, incoming: int) -> bool:
    """Whether ``incoming`` more bytes in this agent's bin would go below the
    install's floor of free disk (``disk_floor``)."""
    folder = _entry_path(agent_slug, "x").parent
    try:
        folder.mkdir(parents=True, exist_ok=True)
        return not disk_floor.leaves_floor(folder, incoming)
    except OSError:
        return False


def _older(agent_slug: str, spare: str = "", after: str = "", before: str = "") -> list[dict]:
    """This agent's entries kept before ``before`` (``FLOOR_GUARD`` ago when not
    given) and held for no change (``spare`` excepted), oldest first, a bounded
    round of them past ``after``'s time."""
    claimed = [entry for entry, (agent, _size) in _promised.copy().items() if agent == agent_slug]
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT entry_id, binned_at FROM recover_bin WHERE agent_slug=%s AND entry_id <> %s "
            "AND NOT (entry_id = ANY(%s)) "
            "AND binned_at < %s AND binned_at > %s ORDER BY binned_at ASC LIMIT 200",
            (agent_slug, spare, claimed, before or (_now() - FLOOR_GUARD).isoformat(), after),
        ).fetchall()]


def _held_bytes(agent_slug: str, need: int) -> int:
    """The bytes this agent's entries older than ``FLOOR_GUARD`` hold on the disk,
    counted until ``need``: a row whose bytes are gone frees nothing when it goes.
    Asked at the floor alone."""
    total, after = 0, ""
    while total < need:
        rows = _older(agent_slug, after=after)
        if not rows:
            break
        for r in rows:
            with contextlib.suppress(OSError):
                total += os.lstat(_entry_path(agent_slug, r["entry_id"])).st_size
            if total >= need:
                break
        after = rows[-1]["binned_at"]
    return total


def _promised_bytes(agent_slug: str) -> int:
    # A copy: a claim may end in another thread meanwhile.
    return sum(size for agent, size in _promised.copy().values() if agent == agent_slug)


def end_claim(entry_id: str) -> None:
    """A copy held for a change stays as an entry without making room (another
    copy rests on it): it owes nothing more, and is an older entry from now on."""
    with _floor_lock:
        _promised.pop(entry_id, None)


def _give_way(agent_slug: str, size: int, spare: str = "", *, freed: int = 0, before: str = "") -> int:
    """This agent's entries older than ``FLOOR_GUARD``, or kept before ``before``
    when given (``spare`` excepted), go, oldest first, until ``size`` bytes have
    left the disk, ``freed`` of them already. It ends at an entry whose bytes are
    there and do not leave (a folder that cannot be written): that one keeps its
    row. Returns the bytes freed."""
    while freed < size:
        rows = _older(agent_slug, spare, before=before)
        if not rows:
            return freed
        for r in rows:
            if freed >= size:
                return freed
            path = _entry_path(agent_slug, r["entry_id"])
            try:
                held = os.lstat(path).st_size
            except FileNotFoundError:
                delete(r["entry_id"])            # a row that outlived its bytes frees nothing
                continue
            except OSError:
                return freed
            try:
                path.unlink()
            except OSError:
                return freed
            delete(r["entry_id"])
            freed += held
    return freed


# A row the full bin protects: the newest standing copy of its path that lost to
# another version with a copy the two sides last held known (``based``), or a
# change a delete removed from a computer (``deleted`` with its mark): a
# person's version nobody chose to drop.
_PROTECTED_REASONS = ("conflict", "deleted")


def _may_go(agent_slug: str, spare: str = "") -> list[dict]:
    """What this agent's bin may drop to make room under its cap, in the order it
    goes, each oldest first: the copies of deleted files (no mark, ``deleted``),
    then every row that is not protected. It never offers a path's newest
    protected copy (``_PROTECTED_REASONS`` with ``based`` true, among its
    standing rows), nor a copy held for a change (claimed in ``_promised``),
    which never counts as a path's newer copy either: a copy that may yet be
    taken back never unprotects an older one. A row whose ``based`` is NULL (a
    copy from before the mark) counts as one with no base row. The agent's rows
    are read once."""
    claimed = [entry for entry, (agent, _size) in _promised.copy().items() if agent == agent_slug]
    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT entry_id, rel_path, reason, based, size, expires_at FROM recover_bin "
            "WHERE agent_slug=%s AND entry_id <> %s AND NOT (entry_id = ANY(%s)) ORDER BY binned_at ASC, entry_id",
            (agent_slug, spare, claimed),
        ).fetchall()]
    now = _now().isoformat()
    newest: dict[str, str] = {}
    for r in rows:
        if r["based"] is True and r["reason"] in _PROTECTED_REASONS and r["expires_at"] > now:
            newest[r["rel_path"]] = r["entry_id"]
    first = [r for r in rows if r["reason"] == "deleted" and r["based"] is None]
    then = [r for r in rows if not (r["reason"] == "deleted" and r["based"] is None)
            and newest.get(r["rel_path"]) != r["entry_id"]]
    return first + then


def _room_for(agent_slug: str, size: int) -> bool:
    """Whether what may go (``_may_go``) makes room for ``size`` more bytes under
    the cap, the copies held for a change counted with what stands."""
    cap = agent_cap()
    if cap <= 0:
        return True
    with get_conn() as conn:
        total = int(conn.execute(
            "SELECT COALESCE(SUM(size), 0) AS total FROM recover_bin WHERE agent_slug=%s",
            (agent_slug,),
        ).fetchone()["total"] or 0)
    over = total + size - cap
    if over <= 0:
        return True
    for r in _may_go(agent_slug):
        over -= int(r["size"] or 0)
        if over <= 0:
            return True
    return False


def _enforce_agent_cap(agent_slug: str, incoming: int, spare: str = "") -> int:
    """Drop what this agent's bin may drop (``_may_go``, ``spare`` excepted) until
    ``incoming`` more bytes fit under ``agent_cap()`` (0 = unlimited), or nothing
    more may go. Returns the bytes that left the disk.

    The recover-bin sits OUTSIDE the agent quota tree (sibling of agents/), so
    without this aggregate cap an overwrite loop on an over-quota agent could
    grow it without bound and fill the backing filesystem. The bin's door
    refuses a copy what may go cannot make room for (``_capture``)."""
    cap = agent_cap()
    if cap <= 0:
        return 0
    with get_conn() as conn:
        total = int(conn.execute(
            "SELECT COALESCE(SUM(size), 0) AS total FROM recover_bin WHERE agent_slug=%s",
            (agent_slug,),
        ).fetchone()["total"] or 0)
    evicted = freed = 0
    if total + incoming > cap:
        for r in _may_go(agent_slug, spare):
            if total + incoming <= cap:
                break
            freed += delete(r["entry_id"])
            total -= int(r["size"] or 0)
            evicted += 1
    if evicted:
        logger.info(
            "recover-bin: evicted %d oldest entries for %s to stay under cap %d bytes",
            evicted, agent_slug, cap,
        )
    return freed


def enforce_caps() -> int:
    """Every agent's bin under its cap, once at the boot before any machine
    connects (``startup._boot_registrations``). A copy taken past the cap for a
    change makes room when the change ends (``make_room``): a restart in between
    leaves that room unmade, and before any connection no change holds a copy.
    An agent with a copy held for a change is left out all the same: its own
    ``make_room`` keeps the cap, and nothing gives way to a copy before its
    file has gone. Returns the bytes that left the disk."""
    cap = agent_cap()
    if cap <= 0:
        return 0
    with get_conn() as conn:
        over = [r["agent_slug"] for r in conn.execute(
            "SELECT agent_slug FROM recover_bin GROUP BY agent_slug HAVING SUM(size) > %s", (cap,)).fetchall()]
    held = {agent for agent, _size in _promised.copy().values()}
    return sum(_enforce_agent_cap(agent_slug, 0) for agent_slug in over if agent_slug not in held)


def _fits_under_cap(agent_slug: str, incoming: int) -> bool:
    """Whether ``incoming`` more bytes stay under the per-agent cap as it is."""
    cap = agent_cap()
    if cap <= 0:
        return True
    with get_conn() as conn:
        total = int(conn.execute(
            "SELECT COALESCE(SUM(size), 0) AS total FROM recover_bin WHERE agent_slug=%s",
            (agent_slug,),
        ).fetchone()["total"] or 0)
    return total + incoming <= cap


def kept_hash(entry: dict | None, found: dict) -> str:
    """The hash of the bytes a ``capture`` left in the bin: its new entry's, or
    the one it found there already; "" when the bin kept nothing of them."""
    if entry is not None:
        return str(entry.get("file_hash") or "")
    return str(found.get("file_hash") or "") if found.get("entry_id") else ""


def capture(
    agent_slug: str,
    rel_path: str,
    content: "bytes | int | Path",
    reason: str,
    ttl_days: int = RECOVER_BIN_TTL_DAYS,
    *,
    evict: bool = True,
    over_cap: bool = False,
    size: int | None = None,
    file_hash: str = "",
    found: dict | None = None,
    notice: dict | None = None,
    based: bool | None = None,
    held: bool = False,
) -> dict | None:
    """Back up the pre-change bytes of a removed/overwritten file.

    ``content`` is bytes in hand, a descriptor read from its start, or a file
    staged in this agent's bin folder (``staging_path``), which the entry takes
    by rename and which is gone when this returns, kept or not. ``size`` is what
    the caller saw (a descriptor's or a staged file's): the bin's limits and the
    disk's floor are asked with it before a byte is copied. ``file_hash`` is a
    staged file's hash when the caller has it. ``found`` gets the hash of what
    was read and, when exactly these bytes of this path are in the bin already,
    ``entry_id``.

    Returns the entry metadata, or ``None`` when nothing was binned — empty
    content, content over ``RECOVER_BIN_MAX_BYTES``, or a disk/DB failure.
    What ``None`` allows is the caller's rule: a person's own delete goes on
    regardless, the retention sweep keeps the file, and the sync asks through
    ``core/remote/sync/keep.py``. ``evict=False`` (the sweep and an inferred delete) refuses
    rather than make room: its files must never push out what a person
    deleted, or the copy before it. ``over_cap`` takes the copy past the cap
    for now (``make_room``): one that may be taken back pushes nothing out.
    ``held``: the copy is held for a change, claimed until it ends (``end_claim``,
    ``make_room``): never offered to make room, never a path's newer copy.
    ``notice``: what the person who may recover the copy is owed
    (``core/remote/sync/told.py``), written with the row, so a copy that
    stands is never untold; when these bytes are there already, the entry
    they rest on takes it if it owes none (``hand_on``). ``based``: the copy is a
    version that lost, and a copy the two sides last held was known (True) or
    none was (False); None for every other copy (a person's own delete, the
    sweep's parked uploads, a library's revert).
    """
    if reason not in VALID_REASONS:
        raise ValueError(f"recover-bin: invalid reason {reason!r}")
    staged = content if isinstance(content, Path) else None
    try:
        found = found if found is not None else {}
        entry = _capture(agent_slug, rel_path, content, reason, ttl_days, evict, over_cap,
                         len(content) if isinstance(content, bytes) else size or 0, file_hash,
                         found, notice, based, held)
        if entry is None and found.get("entry_id"):
            hand_on(found["entry_id"], notice, based=based, ttl_days=ttl_days)
        return entry
    finally:
        if staged is not None:
            with contextlib.suppress(OSError):
                staged.unlink()                  # taken by rename, or not kept


def _capture(agent_slug: str, rel_path: str, content: "bytes | int | Path", reason: str, ttl_days: int,
             evict: bool, over_cap: bool, size: int, file_hash: str, found: dict,
             notice: dict | None = None, based: bool | None = None, held: bool = False) -> dict | None:
    if size <= 0:
        return None  # nothing to recover (empty / zero-byte file)
    if not is_recoverable_path(rel_path):
        return None  # session state / generated config / secrets — never binned
    if not _under_the_limit(agent_slug, rel_path, size):
        found["too_large"] = True
        return None
    # A staged copy is on the bin's disk already: it adds nothing there.
    on_disk = isinstance(content, Path)
    if _floor_refuses(agent_slug, rel_path, size, evict, over_cap, incoming=0 if on_disk else size):
        # Refused before a byte is copied. These bytes may be in the bin already:
        # they are read for their hash alone.
        try:
            known = file_hash or ("sha256:" + hashlib.sha256(content).hexdigest() if isinstance(content, bytes)
                                  else _hash_of(content)[0])
        except OSError:
            return None
        found["file_hash"] = known
        existing = _already_binned(agent_slug, rel_path, known)
        if existing:
            found["entry_id"] = existing
        return None
    if not _fits_under_cap(agent_slug, size) and (
            (not evict and not over_cap) or not _room_for(agent_slug, size)):
        # A copy that may make no room, or for which what may go does not make it
        # (``_may_go``), refused before a byte is copied. These bytes may be in
        # the bin already: they are read for their hash alone.
        found["no_room"] = True
        try:
            known = file_hash or ("sha256:" + hashlib.sha256(content).hexdigest() if isinstance(content, bytes)
                                  else _hash_of(content)[0])
        except OSError:
            return None
        found["file_hash"] = known
        existing = _already_binned(agent_slug, rel_path, known)
        if existing:
            found["entry_id"] = existing
        return None
    if isinstance(content, int) and not file_hash and _size_binned(agent_slug, rel_path, size):
        # A copy of this size is there: the bytes are hashed before any is
        # copied, so a divergence that lasts copies nothing at every merge.
        try:
            known = _hash_of(content)[0]
        except OSError:
            return None
        existing = _already_binned(agent_slug, rel_path, known)
        if existing:
            found.update(file_hash=known, entry_id=existing)
            return None
    copied: Path | None = None
    body: bytes | Path
    try:
        try:
            if isinstance(content, bytes):
                body, file_hash = content, "sha256:" + hashlib.sha256(content).hexdigest()
            elif isinstance(content, Path):
                body = content
                if file_hash:
                    size = os.lstat(content).st_size
                else:
                    file_hash, size = _hash_of(content)
            else:
                body = copied = staging_path(agent_slug)
                file_hash, size = _copy_in(content, copied)
        except OSError:
            # The bin's folder or the disk failed: nothing kept, and the caller's
            # rule for that holds (a person's own delete goes on).
            logger.warning("recover-bin: not binning %s/%s, its copy could not be made",
                           agent_slug, rel_path, exc_info=True)
            return None
        if size <= 0 or not _under_the_limit(agent_slug, rel_path, size):
            return None
        found["file_hash"] = file_hash
        existing = _already_binned(agent_slug, rel_path, file_hash)
        if existing:
            found["entry_id"] = existing
            return None  # idempotent — this exact version is already recoverable

        entry_id = uuid.uuid4().hex
        # The disk's floor is asked again before any room is made, so no older
        # copy goes for nothing. At the floor the bin does not grow: this agent's
        # entries older than FLOOR_GUARD give way for a copy that may make room,
        # at least as much as comes, less what they owe the copies held for a
        # change already.
        with _floor_lock:
            at_floor = _at_floor(agent_slug, 0 if on_disk or copied is not None else size)
            if at_floor:
                need = size + _promised_bytes(agent_slug)
                if not (evict or over_cap) or _held_bytes(agent_slug, need) < need:
                    logger.warning("recover-bin: not binning %s/%s, the disk is at the install's floor",
                                   agent_slug, rel_path)
                    return None
                if not over_cap and _give_way(agent_slug, size) < size:
                    logger.warning("recover-bin: not binning %s/%s, the bin's older copies did not leave "
                                   "the disk", agent_slug, rel_path)
                    return None
            if over_cap or held:
                _promised[entry_id] = (agent_slug, size if at_floor and over_cap else 0)
        # Make room under the per-agent cap before writing (evict oldest-first).
        if at_floor:
            pass
        elif over_cap:
            pass  # the caller makes room once the file this copy is of has gone
        elif evict:
            _enforce_agent_cap(agent_slug, size)
        elif not _fits_under_cap(agent_slug, size):
            return None

        entry = None
        try:
            entry = _write_entry(agent_slug, rel_path, body, size, reason, ttl_days, file_hash, entry_id,
                                 notice, based)
            return entry
        finally:
            if entry is None:
                _promised.pop(entry_id, None)            # no copy: it owes nothing
    finally:
        if copied is not None:
            with contextlib.suppress(OSError):
                copied.unlink()                          # taken by rename, or not kept


def _under_the_limit(agent_slug: str, rel_path: str, size: int) -> bool:
    """Within the bin's file limit, and no larger than the agent's whole bin: a
    copy that could only be kept by removing every other one is not kept."""
    if size > config.RECOVER_BIN_MAX_BYTES:
        logger.info("recover-bin: not binning %s/%s (%d bytes > cap %d)",
                    agent_slug, rel_path, size, config.RECOVER_BIN_MAX_BYTES)
        return False
    cap = agent_cap()
    if cap and size > cap:
        logger.info("recover-bin: not binning %s/%s (%d bytes > the agent's bin of %d)",
                    agent_slug, rel_path, size, cap)
        return False
    return True


def room_refuses(agent_slug: str, rel_path: str, size: int, *, file_hash: str = "",
                 evict: bool = True) -> tuple[str, str | None]:
    """Before a copy is pulled: ``("already", entry_id)`` when these bytes of this
    path (``file_hash``) are in the bin, ``("too large", None)`` past the bin's
    file limit or the agent's whole bin, ``("no room", None)`` when it does not
    fit under the cap, for a copy that makes room (``evict``) when what may go
    does not make it either (``_may_go``), ``("", None)`` when it does."""
    existing = _already_binned(agent_slug, rel_path, file_hash) if file_hash else None
    if existing:
        return "already", existing
    if not _under_the_limit(agent_slug, rel_path, size):
        return "too large", None
    if not _fits_under_cap(agent_slug, size) and (not evict or not _room_for(agent_slug, size)):
        return "no room", None
    return "", None


def floor_refuses(agent_slug: str, rel_path: str, size: int, *, evict: bool, over_cap: bool) -> bool:
    """Whether the bin would refuse ``size`` bytes at the disk's floor: asked
    before a machine's copy is pulled onto the bin's disk."""
    return _floor_refuses(agent_slug, rel_path, size, evict, over_cap, incoming=size)


def _floor_refuses(agent_slug: str, rel_path: str, size: int, evict: bool, over_cap: bool, *,
                   incoming: int) -> bool:
    """At the disk's floor, whether older copies could not make room for ``size``
    bytes at all, ``incoming`` of them still to come onto the disk: asked before
    a byte is copied."""
    with _floor_lock:
        if not _at_floor(agent_slug, incoming):
            return False
        need = size + _promised_bytes(agent_slug)
        if (evict or over_cap) and _held_bytes(agent_slug, need) >= need:
            return False
    logger.warning("recover-bin: not binning %s/%s, the disk is at the install's floor", agent_slug, rel_path)
    return True


def _write_entry(agent_slug: str, rel_path: str, content: "bytes | Path", size: int, reason: str,
                 ttl_days: int, file_hash: str, entry_id: str, notice: dict | None = None,
                 based: bool | None = None) -> dict | None:
    scope, owner_sub = _resolve_scope_owner(rel_path)
    original_name = rel_path.rsplit("/", 1)[-1]
    now = _now()
    binned_at = now.isoformat()
    expires_at = (now + timedelta(days=ttl_days)).isoformat()

    # Write bytes FIRST so a committed row always points at recoverable content.
    # On any disk failure, bail out — never insert a row with missing bytes.
    dest = _entry_path(agent_slug, entry_id)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, Path):
            os.replace(content, dest)
        else:
            dest.write_bytes(content)
    except OSError:
        logger.exception("recover-bin: failed writing bytes for %s/%s",
                         agent_slug, rel_path)
        return None

    try:
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO recover_bin
                       (entry_id, agent_slug, rel_path, original_name, reason,
                        scope, owner_sub, binned_at, file_hash, size, expires_at, notice, based)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)""",
                (entry_id, agent_slug, rel_path, original_name, reason,
                 scope, owner_sub, binned_at, file_hash, size, expires_at,
                 _owed(notice), based),
            )
    except Exception:
        # Roll back the on-disk bytes so we don't leak an orphan file.
        logger.exception("recover-bin: insert failed for %s/%s",
                         agent_slug, rel_path)
        with contextlib.suppress(OSError):
            dest.unlink()
        return None

    return {
        "entry_id": entry_id,
        "agent_slug": agent_slug,
        "rel_path": rel_path,
        "original_name": original_name,
        "reason": reason,
        "scope": scope,
        "owner_sub": owner_sub,
        "binned_at": binned_at,
        "file_hash": file_hash,
        "size": size,
        "expires_at": expires_at,
    }


def _owed(notice: dict | None) -> str | None:
    return None if notice is None else json.dumps({**notice, "told": False})


def hand_on(entry_id: str, notice: dict | None, *, based: bool | None = None,
            ttl_days: int = RECOVER_BIN_TTL_DAYS) -> None:
    """A later copy rests on the entry, which holds its very bytes. The entry
    takes the copy's ``notice`` when it owes none yet (a copy kept with nobody
    owed a notice, a database from before notices), so the copy is told by
    it. A version that lost (``based`` not None) also gives the entry its mark
    and its times: a base row known for either copy is known for the bytes, and
    they are the newest loser's, kept their days from now. A copy with neither
    changes nothing of the entry: a laptop that held a person's deleted copy
    never makes that delete's row a version that lost."""
    if notice is None and based is None:
        return
    with get_conn() as conn:
        if based is None:
            conn.execute("UPDATE recover_bin SET notice=%s::jsonb WHERE entry_id=%s AND notice IS NULL",
                         (_owed(notice), entry_id))
            return
        now = _now()
        conn.execute(
            "UPDATE recover_bin SET notice=COALESCE(notice, %s::jsonb), based=(COALESCE(based, false) OR %s), "
            "binned_at=%s, expires_at=%s WHERE entry_id=%s",
            (_owed(notice), based, now.isoformat(), (now + timedelta(days=ttl_days)).isoformat(), entry_id),
        )


def owed(agent_slug: str | None = None) -> list[dict]:
    """The entries that owe their notice, of one agent or of all, oldest
    first. One that ended is no copy to tell of."""
    query = ("SELECT entry_id, agent_slug, rel_path, original_name, reason, scope, owner_sub, notice "
             "FROM recover_bin WHERE notice IS NOT NULL AND (notice->>'told') = 'false' AND expires_at > %s")
    args: list = [_now().isoformat()]
    if agent_slug is not None:
        query += " AND agent_slug=%s"
        args.append(agent_slug)
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(query + " ORDER BY binned_at", args).fetchall()]


def mark_told(entry_ids: list[str]) -> None:
    """Their notices went out (or nobody may hear of them): told once."""
    if not entry_ids:
        return
    with get_conn() as conn:
        conn.execute(
            "UPDATE recover_bin SET notice = jsonb_set(notice, '{told}', 'true') "
            "WHERE entry_id = ANY(%s) AND notice IS NOT NULL",
            (list(entry_ids),),
        )


def list_for(
    agent_slug: str,
    requester_sub: str,
    can_edit: bool,
    can_manage: bool,
    is_admin: bool,
) -> list[dict]:
    """Return the non-expired entries the requester may restore, newest first.

    The restore tier mirrors the WRITE permission of each path: a member sees
    only their own ``users/<self>/`` files; an editor additionally sees the
    shared ``workspace/``; a manager additionally sees ``knowledge/`` + ``config/``;
    an admin sees everything. No cross-user leak — a member never sees another
    user's personal files.
    """
    now_iso = _now().isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT entry_id, agent_slug, rel_path, original_name, reason,
                      scope, owner_sub, binned_at, file_hash, size, expires_at
                 FROM recover_bin
                WHERE agent_slug=%s AND expires_at > %s
                ORDER BY binned_at DESC""",
            (agent_slug, now_iso),
        ).fetchall()

    out: list[dict] = []
    for row in rows:
        d = dict(row)
        if can_restore(d, requester_sub, can_edit, can_manage, is_admin):
            out.append(d)
    return out


def get(entry_id: str) -> dict | None:
    """Return an entry's metadata row, or ``None`` if it doesn't exist."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM recover_bin WHERE entry_id=%s", (entry_id,),
        ).fetchone()
    return dict(row) if row is not None else None


class EntryBytes:
    """An entry's bytes, read ``CHUNK`` at a time from its descriptor each time
    they are iterated: a restore writes them out without holding the file in
    memory, and can start again at another name. The caller closes it."""

    def __init__(self, fd: int, size: int) -> None:
        self.fd, self.size = fd, size

    def __iter__(self):
        offset = 0
        while offset < self.size:
            chunk = os.pread(self.fd, min(CHUNK, self.size - offset), offset)
            if not chunk:
                raise OSError(errno.EIO, "the entry's bytes were cut short")
            offset += len(chunk)
            yield chunk

    def close(self) -> None:
        os.close(self.fd)


def open_bytes(entry: dict) -> EntryBytes | None:
    """An entry's bytes to write out, or ``None`` as ``read_bytes`` answers it:
    gone, or another size than the row says."""
    try:
        fd = os.open(_entry_path(entry["agent_slug"], entry["entry_id"]), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size != int(entry.get("size") or -1):
        os.close(fd)
        return None
    return EntryBytes(fd, st.st_size)


def read_bytes(entry: dict) -> bytes | None:
    """Read an entry's captured bytes, or ``None`` if the file is gone or
    shorter or longer than the row says (a copy cut short must never be
    restored as the file).

    The metadata row can outlive its bytes (a container recreated without the
    bin's volume, manual cleanup, partial disk loss); callers treat ``None``
    as "unrecoverable" and skip the restore. ``prune_missing_blobs`` removes
    such rows.
    """
    try:
        data = _entry_path(entry["agent_slug"], entry["entry_id"]).read_bytes()
    except OSError:
        return None
    size = entry.get("size")
    if size is not None and len(data) != int(size):
        return None
    return data


def delete(entry_id: str) -> int:
    """Remove an entry's DB row and on-disk bytes (idempotent). Returns the bytes
    that left the disk: none for bytes already gone or an unlink that failed."""
    _promised.pop(entry_id, None)
    entry = get(entry_id)
    with get_conn() as conn:
        conn.execute("DELETE FROM recover_bin WHERE entry_id=%s", (entry_id,))
    if entry is None:
        return 0
    path = _entry_path(entry["agent_slug"], entry_id)
    try:
        size = os.lstat(path).st_size
        path.unlink()
    except OSError:
        return 0
    return size


def _blob_state(path: Path, size: int) -> str:
    """``ok``, ``gone`` (missing, not a regular file, or not ``size`` bytes)
    or ``unknown`` (any other stat error: never a reason to drop a row)."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        return "gone" if exc.errno in (errno.ENOENT, errno.ENOTDIR) else "unknown"
    if not stat.S_ISREG(st.st_mode) or st.st_size != size:
        return "gone"
    return "ok"


def prune_missing_blobs(dry_run: bool = False) -> int:
    """Delete the rows whose bytes are gone or cut short, so the bin never
    lists an entry it cannot restore. Returns the rows removed (in a dry run,
    the rows that would be).

    Nothing is pruned unless ``RECOVER_BIN_DIR`` is an existing directory: a
    moved data dir must never empty the bin. Order makes this safe against
    the live flows: ``capture()`` writes the bytes before the row,
    ``delete()`` removes the row before the bytes, and a restore reads the
    bytes before it deletes the row. The count is what the DELETE removed, so
    a row a restore or a discard took meanwhile is not reported as lost.
    """
    root = config.RECOVER_BIN_DIR
    if not root.is_dir():
        return 0
    removed = 0
    unknown = 0
    after = ""
    while True:
        with get_conn() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT entry_id, agent_slug, size FROM recover_bin "
                "WHERE entry_id > %s ORDER BY entry_id LIMIT %s",
                (after, _PRUNE_PAGE),
            ).fetchall()]
        if not rows:
            break
        after = rows[-1]["entry_id"]
        gone = []
        for r in rows:
            state = _blob_state(_entry_path(r["agent_slug"], r["entry_id"]), int(r["size"] or 0))
            if state == "gone":
                gone.append(r["entry_id"])
            elif state == "unknown":
                unknown += 1
        if gone:
            if dry_run:
                removed += len(gone)
            else:
                with get_conn() as conn:
                    cur = conn.execute("DELETE FROM recover_bin WHERE entry_id = ANY(%s)", (gone,))
                    removed += cur.rowcount or 0
        if len(rows) < _PRUNE_PAGE:
            break
    if unknown:
        logger.warning("recover-bin: %d entries could not be checked (left as they are)", unknown)
    if removed and not dry_run:
        logger.warning("recover-bin: removed %d entries whose bytes were gone or incomplete", removed)
    return removed


def prune_orphan_blobs(dry_run: bool = False) -> int:
    """Delete blob files no row names, older than a day (a capture that died
    between its write and its insert, a database restored to an earlier
    point), and remove an emptied agent directory. A row's blob is never
    touched. Returns the files removed (in a dry run, that would be)."""
    root = config.RECOVER_BIN_DIR
    if not root.is_dir():
        return 0
    now = time.time()
    removed = 0
    for agent_dir in sorted(root.iterdir()):
        try:
            if agent_dir.is_symlink() or not agent_dir.is_dir():
                continue
            names = os.listdir(agent_dir)
        except OSError:
            continue
        if not names:
            continue
        with get_conn() as conn:
            known = {r["entry_id"] for r in conn.execute(
                "SELECT entry_id FROM recover_bin WHERE agent_slug=%s", (agent_dir.name,),
            ).fetchall()}
        for name in names:
            if name in known:
                continue
            path = agent_dir / name
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or now - st.st_mtime < _ORPHAN_GRACE_S:
                continue
            if not dry_run:
                try:
                    path.unlink()
                except OSError:
                    continue
            removed += 1
        if not dry_run:
            with contextlib.suppress(OSError):
                agent_dir.rmdir()
    return removed


def delete_expired() -> int:
    """Drop entries past their TTL — both DB rows and on-disk bytes.

    ``expires_at`` and the comparison value are both
    ``datetime.now(utc).isoformat()`` (fixed ``+00:00`` offset), so the
    lexicographic TEXT comparison matches the chronological one — the same
    ISO-string convention the rest of the schema uses. Returns rows removed.
    """
    now_iso = _now().isoformat()
    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT entry_id, agent_slug FROM recover_bin WHERE expires_at <= %s",
            (now_iso,),
        ).fetchall()]
        if rows:
            conn.execute(
                "DELETE FROM recover_bin WHERE expires_at <= %s", (now_iso,),
            )

    touched_dirs = set()
    for row in rows:
        path = _entry_path(row["agent_slug"], row["entry_id"])
        with contextlib.suppress(OSError):
            path.unlink()
        touched_dirs.add(path.parent)
    # Prune now-empty per-agent dirs (rmdir only succeeds when empty).
    for d in touched_dirs:
        with contextlib.suppress(OSError):
            d.rmdir()
    return len(rows)
