"""The bookkeeping under the machine file flows: the host cache's paths and locks,
the stats a push expects, the platform-ahead table with its re-push, and the path
and fan-out locks.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import stat
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from core.remote.sync import landing, winner

logger = logging.getLogger("otodock.remote-file-flow")


# ---------------------------------------------------------------------------
# Satellite-host path cache + locks
# ---------------------------------------------------------------------------

# Per-(machine_id, abs_path) lock. Held during the satellite-host
# pull→edit→push window so concurrent Docker-MCP edits to the same
# satellite file don't clobber each other.
_machine_host_locks: dict[tuple[str, str], asyncio.Lock] = {}
_machine_host_locks_lock = asyncio.Lock()


async def _acquire_machine_host_lock(
    machine_id: str, abs_path: str,
) -> asyncio.Lock:
    """Return the lock for a (machine_id, abs_path) pair.

    Uses the same normalization as the cache key so equivalent forms
    (case-twin Windows paths, backslash variants, trailing slash) share
    a single lock — without this, concurrent pulls via different case
    forms could clobber each other.
    """
    key = (machine_id, _normalize_abs_path_for_key(abs_path))
    async with _machine_host_locks_lock:
        lock = _machine_host_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _machine_host_locks[key] = lock
        return lock


def _host_cache_root() -> Path:
    """The proxy temp dir for satellite-host pulls. Lives under
    ``AGENTS_DIR/.remote-host-cache/`` so the Docker MCP's ``/agents``
    mount resolves the path without extra mounts.
    """
    import config as _cfg
    return _cfg.AGENTS_DIR / ".remote-host-cache"


def _normalize_abs_path_for_key(abs_path: str) -> str:
    """Normalize a satellite-host path for cache-key purposes.

    Folds backslash → forward-slash, lowercases Windows drive letters,
    strips trailing slash. This makes ``C:\\Users\\...``, ``C:/Users/...``,
    and ``c:/users/...`` all map to the same cache entry — preventing
    concurrent pulls of the "same" file from racing on different cache
    entries.
    """
    s = abs_path.replace("\\", "/")
    if len(s) >= 2 and s[1] == ":":
        s = s[0].lower() + s[1:]
    if len(s) > 1 and s.endswith("/"):
        s = s.rstrip("/")
    return s


def _host_digest(machine_id: str, normalized: str) -> str:
    return hashlib.sha256(f"{machine_id}\x00{normalized}".encode()).hexdigest()[:32]


def _host_basename(normalized: str) -> str:
    return normalized.rsplit("/", 1)[-1] or "_root"


def _host_meta_root() -> Path:
    """Where the host cache's records live: the server's own sessions
    folder, which no session, Docker tool or compute machine writes."""
    import config as _cfg
    return _cfg.SESSIONS_DIR / "host-cache"


def _host_cache_paths(
    session_id: str, machine_id: str, abs_path: str,
) -> tuple[Path, Path]:
    """Return ``(cache_path, meta_path)`` for a satellite-host pull.

    The sha256 of (machine_id, normalized abs_path) namespaces the
    cache so two paths with the same basename don't collide AND two
    case/slash variants of the same path share one cache entry. The
    record (``meta_path``) stores the original (un-normalized) abs_path so
    the push-back targets exactly what the satellite expects. It never
    sits beside the cached file: a session's tools write the cache, and the
    record decides where a write-back lands.
    """
    normalized = _normalize_abs_path_for_key(abs_path)
    digest = _host_digest(machine_id, normalized)
    cache_dir = _host_cache_root() / session_id / digest
    return cache_dir / _host_basename(normalized), _host_meta_root() / session_id / f"{digest}.json"


def _cache_rel(path: Path) -> str:
    """A host cache path as the rel beneath the cache root's parent (the
    path as written, never resolved)."""
    from services.infra import safe_fs
    root = _host_cache_root()
    return safe_fs.rel_under(path, root.parent)


def _make_cache_folder(folder: Path) -> None:
    """The cache folder of one pull, made beneath the cache root's parent
    with no link followed. Blocking."""
    from services.infra import safe_fs
    safe_fs.mkdirs_beneath(_host_cache_root().parent, _cache_rel(folder))


def _cached_regular(cache_path: Path) -> bool:
    """A regular file stands at the cache path, reached with no link."""
    from services.infra import safe_fs
    try:
        return stat.S_ISREG(safe_fs.lstat_beneath(_host_cache_root().parent,
                                                  _cache_rel(cache_path)).st_mode)
    except OSError:
        return False


def host_cache_session_root(session_id: str) -> Path:
    """Root of THIS session's lazy-pull host cache. RBAC carve-outs key on
    it: the cache holds only files this session's own path policy admitted
    at pull time, and other sessions' caches stay invisible."""
    return _host_cache_root() / session_id


# --- Pull-stat revalidation -------------------------------------------------
#
# Over a WAN/tunnel link a full re-transfer of the same unchanged document
# on every read costs seconds. So both pull paths probe the satellite's
# (size, mtime_ns) via the cheap `file_stat` RPC and serve the cached copy
# when it matches the stat RECORDED AT PULL TIME. Both values come from the
# satellite's own clock/filesystem, so no cross-host clock skew is involved.
#
# Fail-open to the transfer, never to staleness: any doubt — probe
# timeout, policy reject, no recorded stat, mismatch, missing cache
# file — falls through to the full pull (the pre-existing behavior). The
# recorded stat is the PRE-pull probe, so a file that changes mid-pull
# mismatches on the next read and re-pulls (wasteful once, never wrong).
# Writes invalidate: push_back drops the record, so a read after a write
# re-pulls (stat-enriched push acks could tighten that).

# Agent-tree records: (machine_id, agent_slug, rel_path) → stat dict.
# In-memory, bounded. A restart loses them with the lanes and the marks: until
# the pair's next merge a read asks ``platform_copy_unsettled`` before it pulls.
_pull_stat_records: dict[tuple[str, str, str], dict] = {}
# Each machine signed in during this process, with the agents a merge has
# settled on it since.
_merged_agents: dict[str, set[str]] = {}
# The paths left on a machine, by (machine, agent): the machine refused a save
# because it was changing the file, a compare found a third copy, a merge could
# not judge the path, or the path's folder is not mounted there. Nothing of a left
# path is pushed or deleted there before it is settled (``sync.push``), and a read
# serves the platform's copy.
_merge_left: dict[tuple[str, str], dict[str, Left]] = {}

# Why a path was left, and what its last compare said. A path left ``UNMOUNTED``
# is settled by a merge alone, the one after its folder is back.
REFUSED, UNJUDGED = "refused", "unjudged"
THIRD, UNREAD = "a third copy", "cannot be read"
UNMOUNTED = "not mounted"
# Two versions, and the bin could not keep the one that would go: neither
# replaces the other (``sync.told.wait``).
UNKEPT = "no copy kept"


@dataclass
class Left:
    why: str
    made: float = field(default_factory=time.monotonic)
    # The place it was made (``landing.receipt``): a merge whose machine was
    # asked for its list after it ends it.
    at: int = field(default_factory=landing.receipt)
    # The machine's copy as the last compare saw it, and what it said.
    stat: dict | None = None
    verdict: str = ""
    # The copy a refusal named, with its hash (the program hashed it): a probe
    # of that very copy is compared by it, with nothing pulled.
    answered: dict | None = None
    # The person of the save it holds back (a user sub), told once.
    person: str = ""
    told: bool = False
    # Marked told by a drop with nobody told: the next push that finds it left
    # (its machine may hold the file again) makes it tellable again.
    silent: bool = False
    # A merge of the pair said it cannot settle it: told at the next sweep.
    tell_now: bool = False
    # Settlings at once, and the sweep's tries with their pause.
    settled: int = 0
    tries: int = 0
    retry_at: float = 0.0


_PULL_STAT_RECORDS_MAX = 4096

# What a push of the platform's copy that did not land expected there, and the
# hashes such pushes carried, by (machine, agent, path): the next push expects
# what it expected (an edit made since refuses it), and the machine holding one
# of those hashes holds the platform's own bytes. Each push keeps the place it
# went out at (``landing.receipt``) and its link (``SatelliteConnection.link``):
# the program applies the frames of one path in their order, and may apply one
# after the platform stopped waiting for it. Memory, bounded.
_unlanded: OrderedDict[tuple[str, str, str], dict] = OrderedDict()
_UNLANDED_MAX = 4096
_UNLANDED_HASHES = 4
# The frames of the pushes and deletes the platform gave up on with the link up,
# by command id: an answer that still comes is read by ``sync.push.late_answer``.
# An entry stays after its first answer, with the status read (``read``).
_given_up: OrderedDict[str, dict] = OrderedDict()
_GIVEN_UP_MAX = 4096


def _stats_match(recorded: dict | None, fresh: dict | None) -> bool:
    """Exact-match gate for the cache fast path."""
    return (
        isinstance(recorded, dict)
        and isinstance(fresh, dict)
        and bool(fresh.get("exists"))
        and recorded.get("size") == fresh.get("size")
        and recorded.get("mtime_ns") == fresh.get("mtime_ns")
        and recorded.get("size") is not None
        and recorded.get("mtime_ns") is not None
    )


async def _probe_stat(cm, machine_id: str, ref, agent_slug: str = "", *,
                      away: list[str | None] | None = None) -> dict | None:
    """The `file_stat` probe: None means don't trust the cache.

    Strictly best-effort: ANY failure (timeout, disconnect, or a bug in the
    probe path itself) returns None and the caller does the full pull — the
    probe must never be able to break a read. ``away`` (when given) takes the
    folder of a machine's answer that the path's folder is not mounted there
    (``""`` the whole tree, None when the answer names none), and the probe is
    None then too."""
    from core.remote.sync.paths import NotMounted
    try:
        res = await cm.stat_file(machine_id, ref, agent_slug=agent_slug)
        # Type-gate the reply: callers `.get()` it, JSON-serialize it into
        # the pull's record, and store it in `_pull_stat_records` — anything
        # that isn't a plain dict (malformed ack, test double) must degrade
        # to "no probe" instead of breaking the read downstream.
        return res if isinstance(res, dict) else None
    except NotMounted as e:
        if away is not None:
            away.append(e.folder)
        return None
    except (ValueError, TypeError) as e:
        logger.debug("file_stat probe failed (%s) — falling back to pull", e)
        return None


def leave(machine_id: str, agent_slug: str, rel_path: str, why: str, *, person: str = "") -> Left:
    """``rel_path`` is left on ``machine_id``. One left already keeps its age
    (``made``, for its notice) and takes this place (``at``): a merge that leaves
    it again, or did not reach it, does not end it. A newer save's person takes
    its place. A path whose folder is not mounted there is ``UNMOUNTED``
    whatever it was left for, and its last compare says nothing more: what it
    saw there is under a disk that is away. One left ``UNMOUNTED`` and left
    again for another reason, its folder back, takes that reason and its age
    from then. ``UNKEPT`` takes the place of any other reason, and keeps it
    when the path is left again for another."""
    pair = _merge_left.setdefault((machine_id, agent_slug), {})
    entry = pair.get(rel_path)
    if entry is None:
        entry = pair[rel_path] = Left(why)
    else:
        entry.at = landing.receipt()
        if why != entry.why and UNMOUNTED in (why, entry.why):
            if entry.why == UNMOUNTED:
                entry.made = time.monotonic()
            entry.why, entry.verdict = why, ""
        elif why == UNKEPT:
            entry.why = UNKEPT
    if person:
        entry.person = person
    return entry


def left_entry(machine_id: str, agent_slug: str, rel_path: str) -> Left | None:
    return _merge_left.get((machine_id, agent_slug), {}).get(rel_path)


def left_paths(machine_id: str, agent_slug: str) -> list[str]:
    """The paths of ``agent_slug`` left on ``machine_id`` now."""
    return list(_merge_left.get((machine_id, agent_slug), {}))


def note_merge_left(machine_id: str, agent_slug: str, paths: list[str], why: str = UNREAD) -> None:
    """What a merge's plan could not judge, since the machine could not read it
    (``why``: or its folder is not mounted there): left on the machine."""
    for rel_path in paths:
        leave(machine_id, agent_slug, rel_path, why)


def note_merge_left_one(machine_id: str, agent_slug: str, rel_path: str) -> None:
    """One more for the next merge: a pull that found a save it never planned for."""
    leave(machine_id, agent_slug, rel_path, UNJUDGED)


def drop_merge_left(machine_id: str, agent_slug: str, rel_path: str) -> None:
    """The path is settled on the machine: a push landed, both were found to hold
    the same copy, the machine's own report came."""
    from core.remote.sync import told
    left = _merge_left.get((machine_id, agent_slug))
    if left is not None:
        left.pop(rel_path, None)
        if not left:
            del _merge_left[(machine_id, agent_slug)]
    told.end_waits(machine_id, agent_slug, (rel_path,))


def forget_left(machine_id: str) -> None:
    """The machine has been away past its lane's keep: its left paths go. What its
    copies are is known no better for it: every push there expects the platform's
    own copies by content, so a copy that changed refuses it and is compared then."""
    for key in [k for k in _merge_left if k[0] == machine_id]:
        del _merge_left[key]


def end_merged(machine_id: str, agent_slug: str, seen_at: int, in_scope) -> None:
    """A merge of the pair ran to its end, its machine asked for its list at
    ``seen_at`` (``landing.receipt``): the paths left before that in its scope
    (``in_scope(rel)``) are settled by it. What it left itself, for the first
    time or again, is younger (``leave``)."""
    left = _merge_left.get((machine_id, agent_slug))
    if left is None:
        return
    for rel_path in [p for p, e in left.items() if e.at <= seen_at and in_scope(p)]:
        del left[rel_path]
    if not left:
        del _merge_left[(machine_id, agent_slug)]


def note_unlanded(machine_id: str, agent_slug: str, rel_path: str, expected: dict | None,
                  content_hash: str, *, link: int = 0) -> int:
    """A push that did not land: what it expected (its stat, else nothing new is
    known) and the hash of the bytes it carried, on the link ``link``. Returns
    the place it is noted at."""
    key = (machine_id, agent_slug, rel_path)
    entry = _unlanded.pop(key, None) or {"expect": None, "pushes": []}
    if isinstance(expected, dict) and isinstance(expected.get("size"), int) \
            and isinstance(expected.get("mtime_ns"), int):
        entry["expect"] = {"exists": True, "size": expected["size"], "mtime_ns": expected["mtime_ns"]}
    at = landing.receipt()
    if content_hash:
        entry["pushes"] = [*entry["pushes"], {"hash": content_hash, "at": at, "link": link}][-_UNLANDED_HASHES:]
    entry["at"] = at
    _unlanded[key] = entry
    while len(_unlanded) > _UNLANDED_MAX:
        _unlanded.popitem(last=False)
    return at


def unlanded_expect(machine_id: str, agent_slug: str, rel_path: str) -> dict | None:
    """What the last push of the path that did not land expected there."""
    entry = _unlanded.get((machine_id, agent_slug, rel_path))
    return entry["expect"] if entry else None


def _hashes(entry: dict) -> tuple[str, ...]:
    return tuple(dict.fromkeys(p["hash"] for p in entry["pushes"]))


def unlanded_hashes(machine_id: str, agent_slug: str, rel_path: str) -> tuple[str, ...]:
    entry = _unlanded.get((machine_id, agent_slug, rel_path))
    return _hashes(entry) if entry else ()


def unlanded_of(machine_id: str, agent_slug: str) -> dict[str, tuple[str, ...]]:
    """The hashes of every path of the pair, for a merge to ask."""
    return {rel: _hashes(e) for (m, a, rel), e in list(_unlanded.items())
            if m == machine_id and a == agent_slug and e["pushes"]}


def _settle_row(key: tuple[str, str, str], entry: dict) -> None:
    if not entry["pushes"] and entry["expect"] is None:
        _unlanded.pop(key, None)


def end_unlanded(machine_id: str, agent_slug: str, rel_path: str, *, hashes: bool,
                 upto: int | None = None) -> None:
    """A push landed (``hashes``: what it and the pushes before it carried ends;
    ``upto``: the place a push that landed late went out at, so a push sent after
    it keeps its hash), or the machine's own copy did: its stat is the one known
    now, and the hashes stay, since a report and the ack of a push can be lost
    apart."""
    key = (machine_id, agent_slug, rel_path)
    entry = _unlanded.get(key)
    if entry is None:
        return
    entry["expect"] = None
    if hashes:
        entry["pushes"] = [] if upto is None else [p for p in entry["pushes"] if p["at"] > upto]
    _settle_row(key, entry)


def drop_unlanded_push(machine_id: str, agent_slug: str, rel_path: str, at: int) -> None:
    """The machine dropped the push noted at ``at`` with nothing written: its hash
    ends, unless another push that did not land carried the same bytes."""
    key = (machine_id, agent_slug, rel_path)
    entry = _unlanded.get(key)
    if entry is None:
        return
    entry["pushes"] = [p for p in entry["pushes"] if p["at"] != at]
    _settle_row(key, entry)


def end_unlanded_merged(machine_id: str, agent_slug: str, seen_at: int, in_scope, *, link: int = 0,
                        listed: dict[str, str] | None = None, platform: dict[str, str] | None = None) -> None:
    """A merge of the pair asked for the machine's list at ``seen_at`` on the link
    ``link`` and read its hashes. In its scope, what a push noted before that
    expected ends. The hashes of a push end when it went out on an earlier link
    (the program dropped what that link brought and did not apply), or on this one
    when the list showed one of them or the platform's copy (``listed``, ``platform``:
    each path's hash there and here): a push still queued on the machine may land
    after the list was made."""
    for key in [k for k, e in list(_unlanded.items())
                if k[0] == machine_id and k[1] == agent_slug and e["at"] <= seen_at and in_scope(k[2])]:
        entry = _unlanded[key]
        entry["expect"] = None
        there = (listed or {}).get(key[2])
        seen = bool(there) and (there in _hashes(entry) or there == (platform or {}).get(key[2]))
        entry["pushes"] = [p for p in entry["pushes"]
                           if p["at"] > seen_at or not (p["link"] < link or (p["link"] == link and seen))]
        _settle_row(key, entry)


def note_given_up(command_id: str, facts: dict) -> None:
    """A frame the platform gave up on with the link up (``late_answer`` reads
    what still comes for it)."""
    _given_up[command_id] = facts
    _given_up.move_to_end(command_id)
    while len(_given_up) > _GIVEN_UP_MAX:
        _given_up.popitem(last=False)


def read_given_up(command_id: str, status: str) -> str:
    """The status read before for the frame given up on as ``command_id``
    (``""`` for none), and ``status`` noted as read."""
    facts = _given_up[command_id]
    before = facts.get("read", "")
    facts["read"] = status
    return before


def note_signed_in(machine_id: str) -> None:
    _merged_agents.setdefault(machine_id, set())


def note_merged(machine_id: str, agent_slug: str) -> None:
    _merged_agents.setdefault(machine_id, set()).add(agent_slug)


def forget_merges(machine_id: str) -> None:
    """The machine's lane was forgotten with what it was owed: as after a
    restart, only its next merge settles what the names stood for."""
    _merged_agents[machine_id] = set()


def _platform_digest(agent_slug: str, rel_path: str, host_path: Path) -> str:
    """The platform copy's hash, cached by its stat under ``host_path``'s text
    (a read repeats this under the path lock); ``""`` when no regular file is
    there reached with no link, never waiting on a pipe (``_open_platform_copy``'s
    rule)."""
    import config
    from core.remote.file_sync import _hash_listed
    try:
        st = os.lstat(host_path)
        if not stat.S_ISREG(st.st_mode):
            return ""
        return _hash_listed(config.AGENTS_DIR, f"{agent_slug}/{rel_path}", host_path, st,
                            max_size=None)[0]
    except OSError:
        return ""


async def platform_copy_unsettled(key: tuple[str, str, str], host_path: Path) -> bool:
    """Whether a read must not pull over the platform copy, though no record says
    why: the process restarted, and with it went the names and marks that would
    have told this read a save has not reached the machine, or the last merge
    left this path to the next one (``note_merge_left``). So until the pair's
    next finished merge, a platform copy that differs from the machine's merge
    base (or has none) may hold a change the machine lacks, and the read serves
    it. Nothing is written, on either side: if the machine changed the file too,
    the merge's conflict rule still sees both. A copy that matches the base
    changed nowhere on the platform, so a pull loses nothing."""
    from storage.files import sync_state_store
    from storage.pg import run_db
    machine_id, agent_slug, rel_path = key
    if rel_path not in _merge_left.get((machine_id, agent_slug), ()):
        merged = _merged_agents.get(machine_id)
        if merged is None or agent_slug in merged or key in _pull_stat_records:
            return False
    digest = await asyncio.to_thread(_platform_digest, agent_slug, rel_path, host_path)
    if not digest:
        return False
    base = await run_db(sync_state_store.get_one, machine_id, agent_slug, rel_path)
    return base is None or base[0] != digest


async def delete_stands(cm, key: tuple[str, str, str], host_path: Path, fresh: dict | None) -> bool:
    """Whether a read must not bring back a file deleted here: no platform copy,
    a tombstone stands, and the machine's copy is no file of its own,
    the merge's own rule (``winner.outlives_delete``). The machine can keep a
    copy past the delete, and a pull would make two matching copies, which the
    next merge reads as a reason to retire the tombstone. A hold is not a delete."""
    from storage.files import file_tombstones_store
    from storage.pg import run_db
    machine_id, agent_slug, rel_path = key
    if await asyncio.to_thread(os.path.lexists, host_path):
        return False
    row = await run_db(file_tombstones_store.get, agent_slug, rel_path)
    if row is None or row["origin"] == file_tombstones_store.HOLD_ORIGIN:
        return False
    if not fresh or not fresh.get("exists") or not isinstance(fresh.get("mtime_ns"), int):
        return True
    # Nothing of the copy is read here, so within the margin the delete stands.
    return not winner.outlives_delete(
        None, None, fresh["mtime_ns"] / 1e9, row["deleted_at_mtime"], cm.get_clock_offset(machine_id),
        removed_there=landing.removed_there(machine_id, agent_slug, rel_path))


def _record_agent_stat(key: tuple[str, str, str], stat: dict) -> None:
    from core.remote.sync import names
    if len(_pull_stat_records) >= _PULL_STAT_RECORDS_MAX:
        _pull_stat_records.pop(next(iter(_pull_stat_records)))
    _pull_stat_records[key] = stat
    # What the machine was asked of two names that fold is asked again once a copy moved.
    names.moved(*key, stat)


def record_pushed_stat(machine_id: str, agent_slug: str, rel_path: str,
                       size: int, mtime_ns: int) -> None:
    """A push landed and the machine (0.5.150+) answered the committed
    file's stat: recorded as the machine's copy, so a read fast-paths onto
    it and the next push of the path expects exactly it
    (``take_push_record``), never refused as a live write of the platform's
    own previous push."""
    _record_agent_stat((machine_id, agent_slug, rel_path),
                       {"exists": True, "size": size, "mtime_ns": mtime_ns})


def take_push_record(machine_id: str, agent_slug: str, rel_path: str) -> dict | None:
    """The machine's copy of ``rel_path`` as last pulled, probed or pushed,
    taken off the records before a push of the path: the push expects its
    stat (``stat_of``), the ack re-records the committed copy, a failed push
    leaves the next read to pull (the caller keeps it as the mark's fallback
    baseline, ``note_push_failed``)."""
    return _pull_stat_records.pop((machine_id, agent_slug, rel_path), None)


def stat_of(record: dict | None) -> dict | None:
    """The ``{size, mtime_ns}`` a stat record names, None for a record without
    both."""
    if (isinstance(record, dict) and isinstance(record.get("size"), int)
            and isinstance(record.get("mtime_ns"), int) and not isinstance(record.get("size"), bool)):
        return {"size": record["size"], "mtime_ns": record["mtime_ns"]}
    return None


def stale_machine_stat(stale: dict) -> dict | None:
    """The machine's copy as a stale ack reported it (``push_file``'s
    ``stale_out``), in the shape of a pull-stat record: the baseline of a
    platform-ahead mark. None when the ack carried no stat."""
    size, mtime_ns = stale.get("size"), stale.get("mtime_ns")
    if isinstance(size, int) and isinstance(mtime_ns, int) and not isinstance(size, bool):
        return {"exists": True, "size": size, "mtime_ns": mtime_ns}
    return None


# Platform-ahead markers: the machine holds older bytes than the platform,
# because a push of the platform copy to it failed (``push_back``, a
# fan-out) or is on its way (a fan-out in flight, which runs outside the
# path lock). Without one, ``pull_through`` on that machine could pull the
# older bytes over the platform copy and revert the write (the agent's
# file-tools edit, a person's save). Keyed (machine_id, agent_slug,
# rel_path) and read only for the reading session's own machine: the push
# missed one machine, the others may hold the bytes. Each records the
# platform copy's size and mtime_ns (a later platform write drops it) and
# the machine's stat before the push, as last pulled or probed at the
# failure, None when unknown (a machine whose copy changed since wins: a
# native edit, a merge push, a lost ack). In memory, bounded: a restart
# forgets them and the next merge reconciles.
_platform_ahead: OrderedDict[tuple[str, str, str], dict] = OrderedDict()
_PLATFORM_AHEAD_MAX = 4096
# A failing re-push from a read waits this long before the next read tries.
_REPUSH_BACKOFF_S = 30.0
# The baseline probe at a failure: the machine just missed a push.
_BASELINE_PROBE_S = 3.0


def note_platform_ahead(machine_id: str, agent_slug: str, rel_path: str,
                        size: int, mtime_ns: int, *, in_flight_s: float = 0.0,
                        machine: dict | None = None, stale: bool = False, failed: bool = False,
                        person: str = "") -> None:
    """Mark the platform copy (``size``, ``mtime_ns``) ahead on
    ``machine_id``: a push of it failed, or (``in_flight_s``) one is on its
    way for at most that long. ``machine`` is the machine's stat before the
    push when the caller probed it, else the one last pulled. ``stale``: the
    machine refused the push because it is changing the file, or the file's
    folder is not mounted there. ``failed``: the
    push did not get there. Either way, should the machine's copy win later,
    the platform copy (a person's save) is kept in the recover bin first. A mark of a newer platform copy on the same machine
    stands (``_mark_current``). A mark of the same copy is updated in place:
    its window, and its baseline only when the caller probed one (the mark
    may already know the machine holds bytes its record does not name,
    ``clear_platform_ahead``)."""
    key = (machine_id, agent_slug, rel_path)
    if not _mark_current(key, (size, mtime_ns)):
        return
    standing = _platform_ahead.get(key)
    if standing is not None and (standing["size"], standing["mtime_ns"]) == (size, mtime_ns):
        if machine is not None:
            standing["machine"] = machine
        if stale:
            standing["stale"] = True
        if failed:
            if not standing.get("failed"):
                standing["failed_at"] = time.monotonic()
            standing["failed"] = True
        if person:
            standing["person"] = person
        standing["in_flight_until"] = time.monotonic() + in_flight_s if in_flight_s else 0.0
        _platform_ahead.move_to_end(key)
        return
    if standing is not None and left_entry(*key) is not None:
        # A newer save while the path is left takes over what the standing mark
        # knew: the machine's copy, and that a save was refused there. Reads and
        # the merge go by it, never a push.
        machine = machine if machine is not None else standing["machine"]
        stale = stale or standing["stale"]
    _platform_ahead[key] = {
        "size": size, "mtime_ns": mtime_ns,
        "machine": machine if machine is not None else _pull_stat_records.get(key),
        "in_flight_until": time.monotonic() + in_flight_s if in_flight_s else 0.0,
        "retry_at": 0.0,
        "stale": stale,
        "failed": failed,
        # When the save first did not get there: it is told by this age.
        "failed_at": time.monotonic() if failed else 0.0,
        "person": person or (standing or {}).get("person", ""),
        "tries": 0,
    }
    _platform_ahead.move_to_end(key)
    while len(_platform_ahead) > _PLATFORM_AHEAD_MAX:
        _platform_ahead.popitem(last=False)


def missed_save(machine_id: str, agent_slug: str, rel_path: str, *,
                platform_hash: str, base_hash: str | None) -> str:
    """Whether the platform copy of ``rel_path`` is a save ``machine_id`` never
    held: ``winner.REFUSED`` (it was changing the file, or the file's folder was
    not mounted there), ``winner.FAILED`` (the push did not get there) or ``""``. The merge or the live write that then
    takes the machine's copy keeps the platform's in the recover bin first
    (``winner.loser_to_keep``), as a read that takes it does (``pull_through``).
    The mark is in memory
    and outlives the push it was made for: a merge that finds both copies
    equal, or the machine's own write reaching the platform, brings the two
    sides together and leaves it. So the save stands only while the
    platform copy (``platform_hash``) is not the machine's merge base
    (``base_hash``, the copy they last held in common): a copy that is the
    base reached the machine before its change, the two saves followed each
    other, and nothing is lost. With no base, or a platform hash that could
    not be read (``""``), the save stands."""
    marker = _platform_ahead.get((machine_id, agent_slug, rel_path))
    if not marker or (platform_hash and platform_hash == base_hash):
        return ""
    return winner.REFUSED if marker.get("stale") else winner.FAILED if marker.get("failed") else ""


# The push ack's third answer beside ``ok`` and ``error`` (0.5.150): the
# machine left the file alone because it changed under the platform.
PUSH_ACK_STALE = "stale"


def record_committed_stat(machine_id: str, agent_slug: str, rel_path: str, ack: dict) -> None:
    """The committed file's stat a 0.5.150 satellite puts on a write's
    ``ok`` ack becomes the machine's copy on record; an older satellite's
    bare ack records nothing."""
    size, mtime_ns = ack.get("size"), ack.get("mtime_ns")
    if not (isinstance(size, int) and isinstance(mtime_ns, int)) or isinstance(size, bool):
        return
    record_pushed_stat(machine_id, agent_slug, rel_path, size, mtime_ns)


async def record_held(machine_id: str, agent_slug: str, rel_path: str,
                      content_hash: str, mtime: float) -> None:
    """A tool's write or a read's second push was acked: ``machine_id`` holds
    the ``content_hash`` it carried (the machine checks the bytes against it
    before its ack). That copy becomes the pair's merge base
    (``landing.record_pushed``), so a change the machine makes after it reads
    as one that followed it, not as a clash. A push that was refused, failed or
    lost its ack proves nothing and records nothing.

    Best effort: a store that does not answer leaves the base to the next
    merge."""
    import psycopg
    try:
        await landing.record_pushed(machine_id, agent_slug, rel_path, content_hash, mtime)
    except psycopg.Error as e:
        logger.warning("the merge base of %s on machine %s was not recorded: %s",
                       rel_path, machine_id[:8], e)


async def note_push_failed(cm, machine_id: str, agent_slug: str, rel_path: str,
                           size: int, mtime_ns: int, *, fallback: dict | None = None,
                           person: str = "") -> None:
    """A push of the platform copy to ``machine_id`` failed: the marker,
    with the machine's stat probed once (the baseline that tells a machine
    still behind from one changed since), the last pulled one when the
    machine does not answer (a record can be older than a change applied
    since; ``fallback`` is the record the push took, ``take_push_record``).
    The save is kept should the machine's copy win later.
    A newer write's mark standing there loses its baseline
    (``_lose_baseline``)."""
    if not _mark_current((machine_id, agent_slug, rel_path), (size, mtime_ns)):
        _lose_baseline((machine_id, agent_slug, rel_path))
        return
    machine = await _probe_baseline(cm, machine_id, agent_slug, rel_path)
    if machine is None:
        machine = fallback
    note_platform_ahead(machine_id, agent_slug, rel_path, size, mtime_ns, machine=machine,
                        failed=True, person=person)


def _mark_current(key: tuple[str, str, str], stat: tuple[int, int]) -> bool:
    """Whether a mark write for the platform copy ``stat`` may replace the
    mark standing for ``key``: no mark stands, the standing one is of the
    same copy, or the platform copy is now the one of ``stat`` (the standing
    mark is of an older write). A fan-out of older bytes that is still on
    its way, acks or fails after a newer write marked the machine must not
    overwrite or clear that mark: the next read would pull the machine's
    older bytes over the newer write."""
    marker = _platform_ahead.get(key)
    if marker is None or (marker["size"], marker["mtime_ns"]) == stat:
        return True
    try:
        st = _workspace_path(key[1], key[2]).stat()
    except (OSError, ValueError):
        return False
    return (st.st_size, st.st_mtime_ns) == stat


async def _probe_baseline(cm, machine_id: str, agent_slug: str, rel_path: str) -> dict | None:
    try:
        from services.path_policy_v2 import PathRef
        res = await cm.stat_file(machine_id, PathRef("agent_tree", rel_path),
                                 agent_slug=agent_slug, timeout=_BASELINE_PROBE_S)
        return res if isinstance(res, dict) else None
    except (ImportError, ValueError, TypeError) as e:
        logger.debug("baseline probe failed (%s)", e)
        return None


def clear_platform_ahead(machine_id: str, agent_slug: str, rel_path: str, *,
                         stat: tuple[int, int] | None = None) -> None:
    """A push of the file to ``machine_id`` landed: of the platform copy
    ``stat`` when the caller knows which (a fan-out), which leaves a newer
    write's mark standing, else of the copy as it is (a merge push, a read's
    re-push, under the path lock). Also when no push goes there any more (the
    lane drops a name the machine may no longer hold)."""
    key = (machine_id, agent_slug, rel_path)
    if stat is not None and not _mark_current(key, stat):
        _lose_baseline(key)
        return
    _platform_ahead.pop(key, None)


def _lose_baseline(key: tuple[str, str, str]) -> None:
    """A push of older bytes than the standing mark's acked or failed on the
    machine (an ack can be lost): the machine may hold those bytes now, which
    no baseline names, so a read there serves the platform copy and pushes
    it again instead of taking the machine's copy as a later edit."""
    marker = _platform_ahead.get(key)
    if marker is not None:
        marker["machine"] = None


def end_in_flight(machine_id: str, agent_slug: str, rel_path: str,
                  stat: tuple[int, int]) -> None:
    """A mark of the platform copy ``stat`` set in flight before a fan-out
    that will not push there (the machine left its targets, the fan-out
    ended early): its window ends and the failure's rules apply. A mark of
    another copy is a later write's, left as it is."""
    marker = _platform_ahead.get((machine_id, agent_slug, rel_path))
    if marker is not None and (marker["size"], marker["mtime_ns"]) == stat:
        marker["in_flight_until"] = 0.0


#: The owner of the re-pushes a read starts (``core.background``).
REPUSH_OWNER = "file-repush"


async def _repush(cm, machine_id: str, agent_slug: str, rel_path: str,
                  host_path: Path, key: tuple[str, str, str]) -> None:
    """Push the platform copy a read found ahead on ``machine_id``, under the
    path lock and a transfer slot, if the marker still stands then. An ack
    drops the marker and the machine's stat record, a failure keeps the
    marker and backs off."""
    try:
        lock = await _acquire_global_path_lock(agent_slug, rel_path)
        async with lock:
            ahead = _standing_platform_ahead(key, host_path)
            if ahead is None:
                return
            from core.remote.sync import push

            def _still(st: os.stat_result) -> bool:
                return (st.st_size, st.st_mtime_ns) == (ahead["size"], ahead["mtime_ns"])

            # The copy is opened under the pair's lock with no component followed
            # (push_back's rule), and pushed while the mark still names it. The
            # push expects the machine's record, else the baseline the mark knows:
            # a copy changed since is refused as stale and wins at the next read.
            # A push of the path already under way there is enough.
            pushed = await push.push_platform_copy(
                cm, machine_id, agent_slug, rel_path, door=push.READ, gate_size=ahead["size"],
                in_flight=True,
                mark_baseline=True, pair_wait=0, still=_still, mark_failures=False)
            if pushed.outcome is push.Outcome.GONE:
                _platform_ahead.pop(key, None)
            elif pushed.outcome not in (push.Outcome.LANDED, push.Outcome.BUSY, push.Outcome.MOVED,
                                        push.Outcome.STOPPED, push.Outcome.LEFT, push.Outcome.UNHOLDABLE,
                                        push.Outcome.UNMOUNTED):
                _back_off(key, ahead)
    except Exception:  # noqa: BLE001  # a re-push task nobody awaits: a raise would vanish unlogged
        logger.warning("re-push of %s to machine %s failed", rel_path, machine_id[:8],
                       exc_info=True)
        _back_off(key, _platform_ahead.get(key))


def _back_off(key: tuple[str, str, str], pushed: dict | None) -> None:
    """A re-push of the copy ``pushed`` names failed: the mark standing for
    that copy waits its backoff, out of flight (a mark of another copy is a
    later write's, left as it is)."""
    marker = _platform_ahead.get(key)
    if marker is None or pushed is None or (
            (marker["size"], marker["mtime_ns"]) != (pushed["size"], pushed["mtime_ns"])):
        return
    marker["in_flight_until"] = 0.0
    marker["retry_at"] = time.monotonic() + _REPUSH_BACKOFF_S


def _standing_platform_ahead(key: tuple[str, str, str], host_path: Path, *,
                             st: os.stat_result | None = None) -> dict | None:
    """The marker for ``key`` while the platform copy still has the size and
    mtime it had at the push, else None (a later platform write, or the copy
    gone, drops it). ``st``: the copy's stat when the caller holds it open."""
    marker = _platform_ahead.get(key)
    if marker is None:
        return None
    if st is None:
        try:
            st = host_path.stat()
        except OSError:
            st = None
    if st is None or (st.st_size, st.st_mtime_ns) != (marker["size"], marker["mtime_ns"]):
        _platform_ahead.pop(key, None)
        return None
    return marker


def _same_machine_copy(before: dict, now: dict) -> bool:
    """The machine's copy is the one it held before the push: both absent,
    or both there with the same size and mtime (satellite-clock facts). Each
    side is the machine's own stat in whole ns (a probe, an ack, a report, a
    manifest entry), so a rewrite of the same size a nanosecond later is
    another copy."""
    if not now.get("exists") or not before.get("exists"):
        return not now.get("exists") and not before.get("exists")
    return (before.get("size"), before.get("mtime_ns")) == (now.get("size"), now.get("mtime_ns"))


def is_host_cache_path(host_path: str) -> bool:
    """Does ``host_path`` live in the satellite-host cache subtree?"""
    root = str(_host_cache_root())
    return host_path == root or host_path.startswith(root + "/")


#: A host cache record is a few hundred bytes.
_META_MAX_BYTES = 64 * 1024


def _write_host_meta(meta_path: Path, meta: dict) -> None:
    """A pull's record, written in one rename beneath the sessions folder.
    Blocking."""
    import config as _cfg
    from services.infra import safe_fs
    safe_fs.atomic_write_beneath(_cfg.SESSIONS_DIR, safe_fs.rel_under(meta_path, _cfg.SESSIONS_DIR),
                                 json.dumps(meta).encode(), mkdirs=True, fsync=False)


def _read_host_meta(meta_path: Path) -> dict | None:
    """A pull's record, None when there is none to read. Blocking."""
    import config as _cfg
    from services.infra import safe_fs
    try:
        meta = json.loads(safe_fs.read_bytes_beneath(
            _cfg.SESSIONS_DIR, safe_fs.rel_under(meta_path, _cfg.SESSIONS_DIR),
            max_size=_META_MAX_BYTES))
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def _read_old_host_meta(cache_path: Path) -> dict | None:
    """The record a release before this one kept beside the cached file
    (``_meta.json``), read once with no link followed. The caller accepts it
    only when it names this folder's own machine path. Blocking."""
    from services.infra import safe_fs
    try:
        meta = json.loads(safe_fs.read_bytes_beneath(
            _host_cache_root().parent, _cache_rel(cache_path.parent / "_meta.json"),
            max_size=_META_MAX_BYTES))
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def host_cache_entry(cache_path: str, session_id: str) -> tuple[str, str] | None:
    """``(digest, name)`` when ``cache_path``, as written, is a file of this
    session's own host cache (``<root>/<session>/<digest>/<name>``); None
    for anything else, a path that climbs out included."""
    try:
        rel = _cache_rel(Path(cache_path))
    except (OSError, ValueError):
        return None
    parts = rel.split("/")
    if len(parts) != 4 or parts[0] != _host_cache_root().name or parts[1] != session_id:
        return None
    return parts[2], parts[3]


def host_meta_matches(meta: dict, machine_id: str, digest: str, name: str) -> str:
    """The record's machine path when it belongs to this cache file: its
    machine is ``machine_id`` and its path is the one the folder's digest
    and the file's name were made from; ``""`` otherwise."""
    abs_path = meta.get("abs_path")
    if meta.get("machine_id") != machine_id or not isinstance(abs_path, str) or not abs_path:
        return ""
    normalized = _normalize_abs_path_for_key(abs_path)
    if _host_digest(machine_id, normalized) != digest or _host_basename(normalized) != name:
        return ""
    return abs_path


# ---------------------------------------------------------------------------
# Global per-(agent_slug, rel_path) workspace write lock
# ---------------------------------------------------------------------------

# Serializes ALL platform-side writes to a given agent-tree file ACROSS sessions
# and machines: pull_through, push_back, the per-turn file_changed applier
# (core/remote/satellite_connection.py), and the active-session fan-out
# (services/remote/workspace_fanout.py) all take this lock keyed by
# (agent_slug, rel_path). Two different sessions (e.g. satellite-A and
# satellite-B running the same collaborative agent) editing the same workspace
# file therefore serialize against each other — last writer wins on a consistent
# byte sequence, never a torn interleave.
#
# Lifecycle: the registry grows by the number of DISTINCT files ever written for
# the life of the process (one tiny asyncio.Lock each) — bounded and acceptable
# for v1; there is no per-session cleanup hook (these locks are NOT session-scoped,
# unlike the pending_push events in _SessionState).
class _PathLock(asyncio.Lock):
    """An asyncio.Lock that can say whether anyone is using it: held, or with
    a waiter (a woken waiter stays in ``_waiters`` until its task resumes, so
    a lock in hand-off is never idle)."""

    def idle(self) -> bool:
        return not self.locked() and not self._waiters


# One lock per distinct (agent_slug, rel_path) written through the platform,
# insertion-ordered and bounded: past the bound the oldest IDLE entries are
# evicted. Eviction is safe because of the shape every caller keeps (pinned
# by tests/remote/test_remote_file_flow.py): the lock handed out by
# ``_acquire_global_path_lock`` is entered on the caller's next statement
# with no await in between, and the acquire itself never suspends, so a lock
# that is idle here is referenced by nobody about to enter it. A second map
# with the same rule serializes fan-outs per path (``acquire_fanout_lock``);
# the lock order is the path lock, then the fan-out lock, then the transfer
# gate, and no caller takes them the other way round.
_PATH_LOCKS_MAX = 4096
_global_path_locks: OrderedDict[tuple[str, str], _PathLock] = OrderedDict()
_fanout_locks: OrderedDict[tuple[str, str], _PathLock] = OrderedDict()
# One path on one machine, by (machine, agent, path): every push and delete of
# it there (``sync.push.pair_lock``). Innermost: taken past the transfer gate.
_pair_locks: OrderedDict[tuple[str, str, str], _PathLock] = OrderedDict()


def _get_or_create_lock(table: OrderedDict, key: tuple) -> _PathLock:
    lock = table.get(key)
    if lock is None:
        lock = _PathLock()
    else:
        del table[key]
    table[key] = lock
    if len(table) > _PATH_LOCKS_MAX:
        # A bounded scan from the oldest end: idle entries go until the table
        # fits; an entry in use stays whatever its age.
        for old_key in list(table.keys())[:64]:
            if len(table) <= _PATH_LOCKS_MAX:
                break
            if old_key != key and table[old_key].idle():
                del table[old_key]
    return lock


async def _acquire_global_path_lock(agent_slug: str, rel_path: str) -> _PathLock:
    """Get-or-create the global per-(agent_slug, rel_path) workspace write lock.

    The SINGLE serialization point for platform-side writes to an agent-tree
    file. Cross-module + cross-session: pull_through / push_back (this module),
    the ``file_changed`` applier (core/remote/satellite_file_transfer.py), and
    the fan-out (services/remote/workspace_fanout.py) all serialize on the same
    key so concurrent writers to one shared workspace file can't clobber each
    other mid-write. Never suspends (the map belongs to the loop thread); the
    caller enters the lock on its next statement (see the note on the map).
    """
    return _get_or_create_lock(_global_path_locks, (agent_slug, rel_path))


async def acquire_fanout_lock(agent_slug: str, rel_path: str) -> _PathLock:
    """The per-(agent_slug, rel_path) lock that serializes fan-outs of one
    file to the other machines. Taken INSIDE the path lock and kept after it
    is released, so same-path fan-outs run in apply order while a slow
    target no longer holds the next writer of the path back. Same shape rule
    as the path lock."""
    return _get_or_create_lock(_fanout_locks, (agent_slug, rel_path))


def _workspace_path(agent_slug: str, rel_path: str) -> Path:
    """Compute the platform's host path for (agent, rel_path): the agent's
    folder (``config.get_agent_dir``, which refuses a name that is no agent
    folder with ``PathOutsideRoot``) / ``rel_path``, resolved."""
    import config
    return (config.get_agent_dir(agent_slug) / rel_path).resolve()


def _open_platform_copy(agent_slug: str, rel_path: str) -> tuple[int, os.stat_result]:
    """``(fd, stat)`` of the platform copy of a canonical agent-tree path,
    a regular file reached with no component followed (``OSError``
    otherwise). The caller closes the descriptor. Blocking."""
    import config
    from services.infra import safe_fs
    return safe_fs.open_regular_for_read(config.AGENTS_DIR, f"{agent_slug}/{rel_path}")
