"""Remote workspace sync — bridges platform Docker MCPs to satellite files.

Background
----------
Docker MCPs on the platform (file-tools, camoufox) read and write files that
belong to an agent's workspace. On local-sandboxed sessions those files live
on the platform host directly. On a **remote** session the files live on the
satellite, but the Docker MCPs always run on the platform — so we have to
materialize the satellite's copy on the platform side for them to read.

This module bridges that gap by writing pulled files into the actual platform
``agents/<slug>/...`` workspace dir (NOT a separate cache). That means:

- The dashboard's workspace listing reflects what the satellite agent sees in
  real time, not just at end-of-turn.
- ``file-tools`` posts an agents-relative path to ``/v1/hooks/file*``; the
  hooks translate that per-target so the file resolves correctly whether the
  session is local or remote-satellite.
- File survival across the session is automatic — the file is in the same
  place as any locally-generated file.

Host-path additions
-------------------
``pull_through_host_path`` + ``push_back_host_path`` extend the same
pull-cache-push pattern to absolute paths on the satellite (e.g. the
user's ``~/Desktop/foo.png``). These live in ``AGENTS_DIR/.remote-host-cache/``
with a record in the server's own folder (``SESSIONS_DIR/host-cache/``) so
write-back targets the original abs_path. The
per-(machine_id, abs_path) write lock prevents concurrent Docker-MCP
edits from clobbering each other.

Public API
----------
- ``pull_through(session_id, rel_path)`` — fetch the satellite copy and write
  to platform's ``AGENTS_DIR/<slug>/<rel_path>``. Returns the host path. Used
  by hook callbacks (``/v1/hooks/file``, ``/v1/hooks/document-preview``,
  ``/v1/hooks/resolve-path``). Only for a path the session may write back
  (``write_back_allowed``); any other is served from the platform copy.
- ``push_back(session_id, rel_path)`` — flush a platform-side write back to
  the satellite. Used by ``/v1/hooks/file-written`` after a Docker MCP edits
  a file. Pending readers on the same path block until the push completes
  (write-barrier).
- ``pull_through_host_path(session_id, abs_path)`` — lazy-pull
  a satellite-host absolute path into a session-scoped temp dir; a record in
  the server's own folder (``SESSIONS_DIR/host-cache/``) keeps the
  (machine_id, abs_path) for push-back.
- ``push_back_host_path(session_id, cache_path)`` — push the
  cache file's bytes back to the satellite at the recorded abs_path.
- ``is_host_cache_path(host_path)`` — does the path live in
  the satellite-host cache subtree?
- ``is_remote_session(session_id)`` — is the session tracked by the remote
  layer?
- ``cleanup_session(session_id)`` — drop per-session locks/state on close.
- ``_acquire_global_path_lock(agent_slug, rel_path)`` — exposed so other proxy
  code paths that mutate the same workspace file (the ``file_changed`` event
  handler in ``satellite_connection.py`` and the active-session fan-out in
  ``services/remote/workspace_fanout.py``) serialize against pull/push.

The workspace write lock is module-global, keyed by ``(agent_slug, rel_path)``,
so pull/push, the ``file_changed`` applier, and the fan-out all serialize on the
same key ACROSS sessions and machines — two satellites running the same
collaborative agent can't clobber each other on a shared workspace file.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from core import background
from core.remote.remote_file_cache import (  # noqa: F401
    PUSH_ACK_STALE,
    REPUSH_OWNER,
    THIRD,
    UNKEPT,
    UNMOUNTED,
    UNREAD,
    _acquire_global_path_lock,
    _acquire_machine_host_lock,
    _back_off,
    _cache_rel,
    _cached_regular,
    _fanout_locks,
    _get_or_create_lock,
    _global_path_locks,
    _host_cache_paths,
    _host_cache_root,
    _lose_baseline,
    _make_cache_folder,
    _mark_current,
    _normalize_abs_path_for_key,
    _open_platform_copy,
    _pair_locks,
    _PathLock,
    _platform_ahead,
    _platform_digest,
    _probe_baseline,
    _probe_stat,
    _pull_stat_records,
    _read_host_meta,
    _read_old_host_meta,
    _record_agent_stat,
    _repush,
    _same_machine_copy,
    _standing_platform_ahead,
    _stats_match,
    _workspace_path,
    _write_host_meta,
    acquire_fanout_lock,
    clear_platform_ahead,
    delete_stands,
    drop_merge_left,
    drop_unlanded_push,
    end_in_flight,
    end_merged,
    end_unlanded,
    end_unlanded_merged,
    forget_left,
    forget_merges,
    host_cache_entry,
    host_cache_session_root,
    host_meta_matches,
    is_host_cache_path,
    leave,
    left_entry,
    missed_save,
    note_given_up,
    note_merge_left,
    note_merge_left_one,
    note_merged,
    note_platform_ahead,
    note_push_failed,
    note_signed_in,
    note_unlanded,
    platform_copy_unsettled,
    record_committed_stat,
    record_held,
    record_pushed_stat,
    stale_machine_stat,
    stat_of,
    take_push_record,
    unlanded_expect,
    unlanded_hashes,
    unlanded_of,
)
from core.remote.sync import keep, landing
from core.remote.sync.steps import whole

logger = logging.getLogger("otodock.remote-file-flow")


async def pull_through_host_path(
    session_id: str, abs_path: str, *, keep_unsent: bool = False,
) -> Path | None:
    """Lazy-pull a satellite-host absolute path into the proxy cache.

    Returns the cache path on success, ``None`` on failure. Caller (the
    resolve-path hook) returns the cache path to the Docker MCP, which
    reads it locally. Writes to the cache trigger ``push_back_host_path``
    via the ``/v1/hooks/file-written`` hook.

    ``keep_unsent``: the cache is replaced only while it holds the copy its
    record names (the bytes last pulled from the computer or saved there), and
    the pull's commit is judged against that very copy (``replaces``), so bytes
    a tool of the session wrote into the cache that have not reached the
    computer are never pulled over. ``None``, nothing pulled, when the cache
    holds anything else or the record names no hash.
    """
    info = _get_remote_session_info(session_id)
    if info is None:
        return None
    cache_path, meta_path = _host_cache_paths(session_id, info.machine_id, abs_path)
    try:
        await asyncio.to_thread(_make_cache_folder, cache_path.parent)
    except OSError as e:
        logger.warning("pull_through_host_path: the cache folder of session %s refused: %s",
                       session_id[:8], e)
        return None

    lock = await _acquire_machine_host_lock(info.machine_id, abs_path)
    async with lock:
        from core.remote.satellite_connection import get_connection_manager
        from services.path_policy_v2 import PathRef
        cm = get_connection_manager()
        ref = PathRef("satellite_host", abs_path)
        seen = None
        if keep_unsent:
            seen = await asyncio.to_thread(_holds_its_record, cache_path, meta_path)
            if seen is None:
                return None
        meta_now = await asyncio.to_thread(_read_host_meta, meta_path) or {}
        if meta_now.get("unkept") and not await _kept_at_last(meta_path, meta_now):
            # A save the computer refused that the bin could not keep: the cache
            # holds its one copy, and the computer's is never pulled over it.
            return cache_path

        # Revalidation fast path: cached copy + recorded pull-time stat +
        # matching fresh probe → skip the transfer entirely.
        fresh = await _probe_stat(cm, info.machine_id, ref)
        if fresh is not None and await asyncio.to_thread(_cached_regular, cache_path):
            recorded = (await asyncio.to_thread(_read_host_meta, meta_path) or {}).get("stat")
            if _stats_match(recorded, fresh):
                return cache_path

        came: dict = {}
        ok = await cm.pull_file_to_path(info.machine_id, ref, cache_path, hash_out=came, replaces=seen)
        if not ok:
            return None
        # The file itself was already committed atomically (.partial + fsync
        # + rename) by pull_file_to_path. Write the record so a later
        # push-back targets the original abs_path — plus the PRE-pull stat
        # for the next read's revalidation (absent when the probe was
        # unavailable → next read pulls, today's behavior), and the hash of
        # the bytes that came: a tool's save expects that copy there.
        meta = {"machine_id": info.machine_id, "abs_path": abs_path}
        if fresh is not None and fresh.get("exists"):
            meta["stat"] = fresh
        if came.get("hash"):
            meta["hash"] = came["hash"]
        await asyncio.to_thread(_write_host_meta, meta_path, meta)
        return cache_path


def _holds_its_record(cache_path: Path, meta_path: Path) -> tuple[int, ...] | None:
    """The cache file's copy as ``replaces`` names it, when its bytes are the
    ones its record names (the copy last pulled from the computer or saved
    there) and they did not change while they were read; else None. Blocking."""
    from core import file_hash
    from core.remote import remote_file_cache
    from core.remote.satellite_file_verbs import seen_copy
    from services.infra import safe_fs
    known = (_read_host_meta(meta_path) or {}).get("hash")
    if not isinstance(known, str) or not known:
        return None
    try:
        fd, st = safe_fs.open_regular_for_read(remote_file_cache._host_cache_root().parent, _cache_rel(cache_path))
    except OSError:
        return None
    try:
        if file_hash.hash_fd(fd) != known or seen_copy(os.fstat(fd)) != seen_copy(st):
            return None
        return seen_copy(st)
    finally:
        os.close(fd)


@dataclass
class _HostRecord:
    """What a file of a session's own host cache was pulled under."""
    info: Any
    cache: Path
    meta_path: Path
    meta: dict
    abs_path: str
    # Read from beside the file, where an older record lies.
    adopted: bool


async def _host_record(session_id: str, cache_path: str) -> _HostRecord | str:
    """The record of a file of the session's own host cache, or why there is
    none: not a file of this session's own cache (by the path as written,
    never resolved), or no record of its machine names it."""
    from core.remote import remote_file_cache
    info = _get_remote_session_info(session_id)
    entry = host_cache_entry(cache_path, session_id)
    if info is None or entry is None:
        return f"{cache_path} is not in session {session_id[:8]}'s own cache"
    digest, name = entry
    cp = Path(cache_path)
    meta_path = remote_file_cache._host_meta_root() / session_id / f"{digest}.json"
    meta = await asyncio.to_thread(_read_host_meta, meta_path)
    adopted = meta is None
    if adopted:
        meta = await asyncio.to_thread(_read_old_host_meta, cp)
    abs_path = host_meta_matches(meta or {}, info.machine_id, digest, name)
    if not abs_path:
        return f"no record of session {session_id[:8]}'s machine names {cache_path}"
    return _HostRecord(info, cp, meta_path, cast(dict, meta), abs_path, adopted)


async def refresh_host_cache(session_id: str, cache_path: str) -> bool:
    """The cache of a host document takes the computer's copy: after the
    computer refused the pane's save as changed, or a save whose document's
    own bytes are not known, so the document opened again is the computer's
    version. Through ``pull_through_host_path``, which never pulls over bytes
    of the session's that have not reached the computer, within its own
    bounds. True when the cache holds the computer's copy now. One that
    fails, by a raise too, answers False, and the caller's own answer
    stands. The platform's own check of the path for the save comes first
    (``_may_write_host_path``), as the save's does."""
    try:
        record = await _host_record(session_id, cache_path)
        if isinstance(record, str):
            logger.info("refresh_host_cache: %s", record)
            return False
        if not _may_write_host_path(session_id, record.abs_path):
            logger.info("refresh_host_cache: session %s may not write %s on its machine, not refreshed",
                        session_id[:8], record.abs_path)
            return False
        return await pull_through_host_path(session_id, record.abs_path, keep_unsent=True) is not None
    except Exception:  # noqa: BLE001  # a refresh that fails costs Discard the computer's copy, never the answer
        logger.warning("refresh_host_cache: %s was not refreshed", cache_path, exc_info=True)
        return False


# What a save of a file on the computer that the computer refused answers: its
# copy there changed after the file was opened, and nothing was written.
HOST_SAVE_REFUSED = "This file was changed on the computer after you opened it, so it was not saved."
# Where a tool's refused save is kept: in the Recover bin, under the session's
# person's own workspace (a host path is no agent path, and the bin holds those).
NOT_SAVED_FOLDER = "Not saved"


async def push_back_host_path(session_id: str, cache_path: str, *, pane: bool = False,
                              base: str | None = None, refused_out: dict | None = None) -> bool:
    """Push a satellite-host cache file's bytes back to the satellite.

    Looks up the (machine_id, abs_path) in the record written at pull time
    (``_host_cache_paths``: the server's own folder, never the cache). Acquires
    the same per-(machine_id, abs_path) lock to serialize concurrent edits.
    Returns True on satellite ack.

    Only a file of this session's own cache counts, by the path as written
    (``<cache>/<session>/<digest>/<name>``, never resolved), only toward its
    own machine, only to the machine path that folder was made for, and only
    where the session may write now. The cached file is opened with no link
    followed and pushed from that descriptor.

    The save expects the copy there by content: a tool's save the copy its
    record names (the pulled or last saved hash, with its stat; a record from
    before that has a stat alone sends the stat; one a save emptied sends
    nothing, once). ``pane``: the document pane's save, which expects the bytes
    its document was built from (``base``, a hash) and never the record, which a
    tool's read of the path writes again; with no base known it is refused as
    changed and nothing is sent. An ``ok`` records the committed stat and the
    pushed hash. A copy there that changed refuses the save: ``refused_out``
    (when given) takes ``changed``, and a tool's refused bytes are kept in the
    Recover bin (``NOT_SAVED_FOLDER``) before any read pulls the computer's
    copy over the cache.
    """
    from core.remote import remote_file_cache
    record = await _host_record(session_id, cache_path)
    if isinstance(record, str):
        logger.warning("push_back_host_path: %s, refused", record)
        return False
    info, cp, meta_path, meta, abs_path = record.info, record.cache, record.meta_path, record.meta, record.abs_path
    if not _may_write_host_path(session_id, abs_path):
        logger.warning("push_back_host_path: session %s may not write %s on its machine, refused",
                       session_id[:8], abs_path)
        return False
    if record.adopted:
        await asyncio.to_thread(_write_host_meta, meta_path, meta)
    machine_id = info.machine_id

    if pane and not base:
        # The bytes the document was built from are not known (a restart, an
        # eviction): nothing tells the copy there from an edit made since.
        logger.info("push_back_host_path: %s not saved, its document's own bytes are not known", abs_path)
        if refused_out is not None:
            refused_out["changed"] = True
        return False
    lock = await _acquire_machine_host_lock(machine_id, abs_path)
    async with lock:
        from core import file_hash
        from core.remote.satellite_connection import get_connection_manager
        from services.infra import safe_fs
        from services.path_policy_v2 import PathRef
        cm = get_connection_manager()
        try:
            src_fd, _st = await asyncio.to_thread(
                safe_fs.open_regular_for_read, remote_file_cache._host_cache_root().parent,
                _cache_rel(cp))
        except OSError as e:
            logger.warning("push_back_host_path: %s not pushed: %s", cache_path, e)
            return False
        stale: dict = {}
        answer: dict = {}
        try:
            pushed_hash = await asyncio.to_thread(file_hash.hash_fd, src_fd)
            # The descriptor's PATH: push_file streams from it.
            ok = await cm.push_file(
                machine_id, PathRef("satellite_host", abs_path), Path(safe_fs.fd_path(src_fd)),
                content_hash=pushed_hash,
                expect=_host_expectation(meta, base if pane else None),
                stale_out=stale, ack_out=answer,
            )
        finally:
            os.close(src_fd)
        if ok:
            # The copy there is the one pushed: its hash, and its stat when the
            # machine said it, are what the next save expects and a read serves.
            meta["hash"] = pushed_hash
            meta.pop("unkept", None)
            committed = answer.get("committed")
            if committed is not None:
                meta["stat"] = {"exists": True, **committed}
            else:
                meta.pop("stat", None)
            try:
                await asyncio.to_thread(_write_host_meta, meta_path, meta)
            except OSError as e:
                logger.warning("push_back_host_path: the record of %s was not written: %s", cache_path, e)
        elif stale:
            logger.info("push_back_host_path: %s on %s not saved: %s", abs_path, machine_id[:8], HOST_SAVE_REFUSED)
            if refused_out is not None:
                refused_out["changed"] = True
            if not pane:
                # The tool wrote the cache before its save: a read would pull the
                # computer's copy over these bytes.
                await _keep_refused_save(session_id, info.agent_name, abs_path, cp, meta_path, meta)
        return ok


def _host_expectation(meta: dict, base: str | None) -> dict | None:
    """What a host save expects there: the pane's document bytes (``base``), else
    the record's hash and stat, its stat alone for a record from before the
    hash, nothing for a record a save emptied."""
    if base:
        return {"hashes": [base]}
    out: dict = {}
    if isinstance(meta.get("hash"), str) and meta["hash"]:
        out["hashes"] = [meta["hash"]]
    known = stat_of(meta.get("stat"))
    if known is not None:
        out.update(known)
    return out or None


async def _keep_refused_save(session_id: str, agent_slug: str, abs_path: str, cache_path: Path,
                             meta_path: Path, meta: dict) -> None:
    """A tool's refused save into the Recover bin, under the session's person's own
    workspace (``workspace`` for a session with no person), by the file's name. One
    the bin could not keep is marked on its record (``unkept``): no read pulls the
    computer's copy over the cache, and the keep is asked again at the next read
    and at the session's close."""
    from core import layout
    from core.session.session_state import get_session_security
    username = getattr(get_session_security(session_id), "username", "") or ""
    folder = f"{layout.USERS}/{username}/{layout.WORKSPACE}" if username else layout.WORKSPACE
    name = abs_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    kept_as, cache_rel = f"{folder}/{NOT_SAVED_FOLDER}/{name}", _cache_rel(cache_path)
    copy = await keep.keep_host_save(agent_slug, kept_as, cache_rel)
    logger.info("push_back_host_path: the refused save of %s kept in the Recover bin: %s", abs_path,
                copy.kept.value)
    if copy.safe:
        meta.pop("unkept", None)
    else:
        meta["unkept"] = {"agent": agent_slug, "as": kept_as, "cache": cache_rel}
    try:
        await asyncio.to_thread(_write_host_meta, meta_path, meta)
    except OSError as e:
        logger.warning("push_back_host_path: the record of %s was not written: %s", cache_path, e)


async def _kept_at_last(meta_path: Path, meta: dict) -> bool:
    """A refused save the bin could not keep is asked of it again: True once it
    stands there, its mark gone from the record."""
    unkept = meta.get("unkept") or {}
    try:
        copy = await keep.keep_host_save(str(unkept.get("agent")), str(unkept.get("as")), str(unkept.get("cache")))
    except Exception:  # noqa: BLE001  # whatever failed, the save is not kept and its cache stays
        return False
    if not copy.safe:
        return False
    meta.pop("unkept", None)
    with contextlib.suppress(OSError):
        await asyncio.to_thread(_write_host_meta, meta_path, meta)
    return True


def _may_write_host_path(session_id: str, abs_path: str) -> bool:
    """Whether the session may write ``abs_path`` on its machine now: the
    path policy's own answer for a write (a pull admits paths only read)."""
    from core.session.session_state import get_session_security
    from services import path_policy_v2
    ctx = get_session_security(session_id)
    if ctx is None:
        return False
    answer = path_policy_v2.resolve_path_for_session(
        path_policy_v2.context_from_security(ctx), abs_path, writing=True)
    ref = answer.path_ref
    return bool(answer.allowed and ref is not None and ref.kind == "satellite_host"
                and _normalize_abs_path_for_key(ref.value) == _normalize_abs_path_for_key(abs_path))


@dataclass
class _SessionState:
    """Per-session bookkeeping for the file-flow subsystem.

    NOTE: the per-file write lock is NOT here — it's the module-global
    ``_global_path_locks`` keyed by ``(agent_slug, rel_path)`` so writers across
    different sessions / machines serialize. ``pending_push`` stays per-session
    because it's the *same-turn* read-after-write barrier for sequential
    Docker-MCP tool calls within one session.
    """

    # When a push_back is in flight we set this event; subsequent pulls on
    # the same rel_path wait for it to be cleared. Realizes the
    # "Docker MCP A's write is visible to Docker MCP B's read" write-barrier
    # contract for sequential same-turn tool calls.
    pending_push: dict[str, asyncio.Event] = field(default_factory=dict)


# session_id → _SessionState
_sessions: dict[str, _SessionState] = {}
_sessions_lock = asyncio.Lock()


async def _state(session_id: str) -> _SessionState:
    async with _sessions_lock:
        st = _sessions.get(session_id)
        if st is None:
            st = _SessionState()
            _sessions[session_id] = st
        return st


@dataclass
class _SurvivorSessionInfo:
    """Minimal registry stand-in for a remote session that survived a proxy
    restart satellite-side (old session_id, sidecars alive, JWT valid) but is
    absent from the rebuilt in-memory layer registry. Carries exactly the two
    fields the file flows consume — transport goes through the machine-level
    connection manager, which repopulates on satellite reconnect."""

    machine_id: str
    agent_name: str


# Sessions whose registry-miss fallback was already logged (once per session
# per process — the file flows re-look-up on every call).
_fallback_logged: set[str] = set()


def _get_remote_session_info(session_id: str):
    """Look up the RemoteSessionInfo for a session, or None if not remote.

    Delegates through the session_manager registry to avoid a direct import
    cycle with core.remote.remote_execution. On a registry miss, falls back
    to the disk-persisted SecurityContext: ``target_machine_id`` is only ever
    set for remote sessions, and a properly closed session has its context
    popped (pop persisted) before this module's cleanup runs — so the
    fallback cannot resurrect closed sessions, only post-restart survivors.
    """
    try:
        from core.session.session_manager import _get_remote_layer
        layer = _get_remote_layer()
        info = layer._sessions.get(session_id)
    except ImportError:
        info = None
    if info is not None:
        # A compute machine's session works on the platform's folder: the
        # platform's own flows serve it, as a local session's.
        return info if getattr(info, "files_synced", True) else None
    from core.session.session_state import get_session_security
    ctx = get_session_security(session_id)
    # A machine whose files are its own synced copy: a compute machine works
    # on the platform's folder, where the platform's own flows serve it.
    machine_id = ctx.placement.machine_id if ctx is not None and ctx.placement.files_synced else ""
    if not machine_id:
        return None
    if session_id not in _fallback_logged:
        _fallback_logged.add(session_id)
        logger.info(
            "Registry miss for session %s — serving remote file flows from "
            "the persisted security context (machine %s)",
            session_id[:8], machine_id[:8],
        )
    return _SurvivorSessionInfo(machine_id=machine_id, agent_name=ctx.agent)


def is_remote_session(session_id: str) -> bool:
    """True iff the session is tracked by RemoteExecutionLayer."""
    return _get_remote_session_info(session_id) is not None


def remote_machine_id(session_id: str) -> str:
    """The satellite machine id behind a remote session, '' when local."""
    info = _get_remote_session_info(session_id)
    return info.machine_id if info is not None else ""


def remote_session_agent(session_id: str) -> str:
    """The agent a remote session runs on its machine, '' when local."""
    info = _get_remote_session_info(session_id)
    return info.agent_name if info is not None else ""


async def stat_probe(session_id: str, rel_path: str) -> dict | None:
    """Best-effort ``file_stat`` of an agent-tree path on the session's
    satellite: ``{"exists", "size", "mtime_ns"}`` — ``exists`` is
    False for a directory as well as for an absent path. ``None`` when the
    session is not remote, the path is non-canonical, or the probe failed.
    Callers then fall back to
    ``pull_through`` (which re-probes and never trusts a missing answer).

    A pure read: no lock, no platform-side write, no mkdir — the safe way to
    ask "is this a file over there?" BEFORE ``pull_through`` creates the
    parent chain for a path that may turn out to be a typo or a directory.
    """
    info = _get_remote_session_info(session_id)
    if info is None:
        return None
    from core.remote.file_sync import is_canonical_rel_path
    if not is_canonical_rel_path(rel_path):
        return None
    from core.remote.satellite_connection import get_connection_manager
    from services.path_policy_v2 import PathRef
    cm = get_connection_manager()
    return await _probe_stat(
        cm, info.machine_id, PathRef("agent_tree", rel_path),
        agent_slug=info.agent_name,
    )


async def list_remote_files(session_id: str, rel_prefix: str) -> list[str] | None:
    """Agent-tree-relative paths of the regular files under ``rel_prefix``
    ('' = the whole tree) on the session's satellite, from ONE
    ``request_manifest`` round trip — the initial-sync frame, so symlinks,
    ``.partial`` staging files, runtime state and oversized files are already
    excluded satellite-side. Sorted. ``None`` when the session is not remote
    or the satellite could not answer (not connected, timeout, error) —
    callers fall back to the platform copy.
    """
    entries = await list_remote_entries(session_id, rel_prefix)
    return None if entries is None else [e["path"] for e in entries]


async def list_remote_entries(session_id: str, rel_prefix: str, *,
                              agent: str = "", report_skipped: bool = False) -> list[dict] | None:
    """``list_remote_files`` with each file's size as the machine listed it:
    ``[{"path", "size"}]``, sorted by path, same ``None`` cases. ``agent``
    names the agent the caller authorized the path against: a session held
    for another agent answers ``None``. ``report_skipped`` adds what the
    satellite could not read, as ``{"path", "size": 0, "skipped": <why>}``
    entries, a folder's with ``"dir": True`` (``""`` = the whole tree): a
    caller that removes what the machine lacks keeps those, and the
    unreadable folder's contents."""
    info = _get_remote_session_info(session_id)
    if info is None or (agent and info.agent_name != agent):
        return None
    from core.remote.remote_workspace_sync import manifest_entries, manifest_request
    from core.remote.satellite_connection import get_connection_manager
    cm = get_connection_manager()
    try:
        ack = await cm.send_command(
            info.machine_id,
            manifest_request(info.agent_name, report_skipped=report_skipped),
            timeout=30.0,
        )
    except RuntimeError as e:
        logger.info(
            "list_remote_files: request_manifest failed for %s on %s: %s",
            info.agent_name, info.machine_id[:8], e,
        )
        return None
    entries = manifest_entries(info.machine_id, info.agent_name, ack)
    if entries is None:
        return None
    want = rel_prefix.strip("/") + "/" if rel_prefix.strip("/") else ""
    out: list[dict] = []
    for entry in entries:
        path, skipped = entry["path"], entry.get("skipped")
        if path.endswith(".partial") or (skipped and not report_skipped):
            continue
        if not skipped:
            if not want or path.startswith(want):
                out.append({"path": path, "size": entry["size"]})
            continue
        is_dir = entry["dir"]
        # An unreadable folder above the prefix covers the whole listing.
        inside = not want or path.startswith(want) or (
            is_dir and (not path or want.startswith(path.rstrip("/") + "/")))
        if not inside:
            continue
        row = {"path": path, "size": 0, "skipped": skipped}
        if is_dir:
            row["dir"] = True
        out.append(row)
    return sorted(out, key=lambda e: e["path"])


async def pull_into(session_id: str, rel_path: str, dest: Path, *,
                    agent: str = "", max_bytes: int | None = None) -> bool:
    """Stream one agent-tree file from the session's satellite to ``dest``,
    a platform-owned path OUTSIDE the agents tree (a private snapshot). Never
    the platform copy: no path lock, no pull-stat record, no platform-ahead
    handling, nothing for the sync to reconcile. ``max_bytes`` fails the
    pull at the chunk that would pass it. False when the session is not
    remote or held for another agent than ``agent``, the path is not
    canonical or the pull failed."""
    info = _get_remote_session_info(session_id)
    if info is None or (agent and info.agent_name != agent):
        return False
    from core.remote.file_sync import is_canonical_rel_path
    if not is_canonical_rel_path(rel_path):
        return False
    from core.remote.satellite_connection import get_connection_manager
    from services.path_policy_v2 import PathRef
    try:
        return await get_connection_manager().pull_file_to_path(
            info.machine_id, PathRef("agent_tree", rel_path), dest,
            agent_slug=info.agent_name, max_bytes=max_bytes,
        )
    except (OSError, RuntimeError):
        logger.warning("pull_into: pull of %s failed", rel_path, exc_info=True)
        return False


async def write_back_allowed(session_id: str, agent: str, rel_path: str) -> bool:
    """May this session's machine copy of ``rel_path`` replace the platform's?
    The turn-end write-back's own rule (``file_sync.can_write_back``), judged
    on the session's authenticated context exactly as the ``file_changed``
    applier judges it. No context, or one held for another agent: False."""
    from core.session.session_state import get_session_security
    sec = get_session_security(session_id)
    if sec is None or sec.agent != agent:
        return False
    from core.remote import file_sync
    writable_libs: frozenset[tuple[str, str]] | None = None
    if file_sync.library_mirror_source(rel_path) is not None:
        from storage.knowledge import db_knowledge_libraries
        from storage.pg import run_db
        writable_libs = await run_db(db_knowledge_libraries.writable_pairs_for, agent)
    return file_sync.can_write_back(
        rel_path, sec.role or "", sec.username or "",
        mount_username=sec.mount_username,
        writable_libraries=writable_libs,
        knowledge_rw=bool(sec.knowledge_rw),
    )


def _platform_copy(agent_slug: str, rel_path: str) -> Path | None:
    """The platform's copy of a canonical agent-tree path when it is a
    regular file reached with no link on the way, else None. Blocking."""
    import stat

    import config
    from services.infra import safe_fs
    try:
        agent_dir = config.get_agent_dir(agent_slug)
        st = safe_fs.lstat_beneath(config.AGENTS_DIR, f"{agent_slug}/{rel_path}")
    except (OSError, ValueError):
        return None
    return agent_dir / rel_path if stat.S_ISREG(st.st_mode) else None


async def _served(agent_slug: str, rel_path: str) -> Path | None:
    """The file a read serves: the platform copy at the canonical name, when
    it is a regular file reached with no link (``_platform_copy``)."""
    return await asyncio.to_thread(_platform_copy, agent_slug, rel_path)


def held_reason(rel_path: str) -> str:
    """Why a held read found nothing: the path is not on the platform, and
    the session may not bring it there from its machine."""
    return (f"{rel_path} is not on the platform, and this session may not copy "
            "files from its machine into that folder (its role cannot write there)")


# A path whose two versions both stay (``told.wait``), for ``clash_reason``.
CLASH_WAITS = "waits"
# A path a tool may not write, and why: True when two copies were compared, False
# while one is, ``CLASH_WAITS`` when both versions stay. Any: a caller's list of
# booleans is one too.
Clash = tuple[str, Any]


def _note_clash(clash: list[Clash] | None, machine_id: str, agent_slug: str,
                rel_path: str) -> None:
    """The read's refusal of a tool's write: a file that waits by its wait's entry,
    which outlives a restart and a night away (``told.waiting``), or the left entry
    a wait made (a wait past the told file's bound has no entry)."""
    from core.remote.sync import told
    entry = left_entry(machine_id, agent_slug, rel_path)
    waits = told.waits(machine_id, agent_slug, rel_path) or (entry is not None and entry.why == UNKEPT)
    if clash is not None and (waits or entry is not None):
        clash.append((rel_path, CLASH_WAITS if waits else entry is not None and entry.verdict == THIRD))


def clash_reason(raw_path: str, proven: bool | str) -> str:
    """Why a tool may not write a path left on its machine, in a person's words."""
    name = raw_path.rstrip("/").rsplit("/", 1)[-1]
    if proven == CLASH_WAITS:
        return f"{name} has two versions, here and on the computer. It can be written after one of them is deleted."
    if proven:
        return f"{name} was changed here and on the computer. It can be written after the next sync."
    return f"{name} is being compared with the computer's copy. Try again in a minute."


def _owed_by_lane(machine_id: str, agent_slug: str, rel_path: str) -> str:
    from core.remote import machine_push_lane
    return machine_push_lane.owed(machine_id, agent_slug, rel_path)


async def pull_through(session_id: str, rel_path: str, *,
                       fallback: list[str] | None = None,
                       held: list[str] | None = None,
                       clash: list[Clash] | None = None) -> Path | None:
    """Ensure a platform-local copy of a satellite file exists; return host path.

    For remote sessions, fetches the file via WS into the actual platform
    workspace at ``AGENTS_DIR/<slug>/<rel_path>``. Docker MCPs (file-tools,
    camoufox) and the dashboard workspace listing both see the file at this
    canonical location.

    Returns ``None`` if:
      - the session isn't remote (caller should fall back to local resolution)
      - the satellite is unreachable / file doesn't exist
      - the platform copy at the name is not a regular file reached with
        no link at any part (the answer is always that name, never resolved)

    ``cm.pull_file_to_path`` streams the body to a staging file of its own and
    atomically renames it into place, so parallel pull_through calls never
    observe a half-written file.

    ``fallback`` collects ``rel_path`` when the platform copy is served
    because the machine could not provide the file (its caller reports
    that it sent older bytes).

    ``clash`` collects ``(rel_path, proven)`` when the platform copy is served
    for a path left on the machine (``remote_file_cache.leave``): ``proven``
    when a compare found a third copy there, else it is being compared. A
    caller that would write the path refuses (``clash_reason``): its write
    would edit a copy that the machine's change has not met.

    A path the session may not write back (``write_back_allowed``) is never
    read from the machine: the callers only checked that the session may
    READ it, and the pull would land the machine's bytes where the turn-end
    sync refuses them (a viewer's ``knowledge/``, a read-only library
    mirror). The platform's copy, the authoritative one for such a path, is
    returned when it is a regular file reached with no link, else ``None``;
    ``held`` collects the path either way. The gate judges the path as
    written, so the pull is handed the path as written too: its no-follow
    open refuses a link planted in the platform tree (one that would carry
    an allowed path into ``knowledge/``).
    """
    info = _get_remote_session_info(session_id)
    if info is None:
        return None

    # Canonical-form gate: pull_file_to_path eagerly mkdirs the parent chain,
    # so a non-canonical rel_path (e.g. a mistranslated satellite-host
    # absolute like "C:/Users/.../workspace/x") would create a junk dir chain
    # inside the platform agent dir even when the satellite then reports
    # not-found. The relative_to check below can't catch these — they stay
    # in-tree on Linux.
    from core.remote.file_sync import is_canonical_rel_path
    from core.session.session_state import get_session_security
    if not is_canonical_rel_path(rel_path):
        logger.warning(
            "pull_through: rejected non-canonical rel_path %r", rel_path,
        )
        return None

    if not await write_back_allowed(session_id, info.agent_name, rel_path):
        if held is not None:
            held.append(rel_path)
        logger.info(
            "pull_through: %s not read from machine %s, session %s may not "
            "write it back (platform copy served when there is one)",
            rel_path, info.machine_id[:8], session_id[:8],
        )
        return await _served(info.agent_name, rel_path)

    st = await _state(session_id)

    # Wait out any pending push_back for this path so we don't read a stale
    # workspace file that's about to be overwritten by a subsequent push.
    pending = st.pending_push.get(rel_path)
    if pending is not None:
        await pending.wait()

    # A push of the platform copy to this machine is on its way (a fan-out,
    # or a read's re-push that holds the path lock for as long as a slow
    # link takes): the platform copy is the file, with no lock to wait on.
    import config
    try:
        agent_dir = config.get_agent_dir(info.agent_name)
    except ValueError:
        logger.warning("Path refused: session=%s names no agent folder", session_id)
        return None
    # The path is never resolved (the rel is canonical: no `..`), and every
    # file this read serves is the platform copy AT that name, a regular
    # file reached with no link at any part (``_served``): the answer is the
    # very name the caller judged, never where a link put in meanwhile (the
    # wait for the path lock, the machine's probe) would lead.
    early_path = agent_dir / rel_path
    early = _standing_platform_ahead((info.machine_id, info.agent_name, rel_path), early_path)
    if early is not None and time.monotonic() < early["in_flight_until"]:
        return await _served(info.agent_name, rel_path)
    owed = _owed_by_lane(info.machine_id, info.agent_name, rel_path)
    if owed == "delete":
        # The platform removed the file and this machine has not heard
        # yet: its copy is never pulled back.
        return None
    if owed:
        # The platform's copy waits its turn in this machine's lane: it
        # is the file, and the machine's older bytes are never pulled
        # over it.
        served = await _served(info.agent_name, rel_path)
        if served is not None:
            _note_clash(clash, info.machine_id, info.agent_name, rel_path)
            return served

    async with landing.on_path(info.agent_name, rel_path) as road, contextlib.AsyncExitStack() as pair_held:
        host_path = agent_dir / rel_path

        # Stream the body from the satellite straight into the workspace at
        # host_path (a canonical rel, never resolved). pull_file_to_path
        # commits atomically (.partial + fsync + rename), so Docker MCP code
        # paths (`/agents/...` mount) and the dashboard workspace listing see
        # a complete file — never a torn write.
        from core.remote.satellite_connection import get_connection_manager
        cm = get_connection_manager()
        from services.path_policy_v2 import PathRef
        ref = PathRef("agent_tree", rel_path)

        # Revalidation fast path: the workspace copy +
        # the stat recorded at the last pull + a matching fresh probe → the
        # satellite file hasn't changed, serve the workspace copy without
        # re-transferring it.
        key = (info.machine_id, info.agent_name, rel_path)
        ahead = _standing_platform_ahead(key, host_path)
        if ahead is not None and time.monotonic() < ahead["in_flight_until"]:
            # A fan-out is pushing the platform copy there now: it is the file.
            return await _served(info.agent_name, rel_path)
        owed = _owed_by_lane(info.machine_id, info.agent_name, rel_path)
        if owed == "delete":
            return None
        if owed:
            served = await _served(info.agent_name, rel_path)
            if served is not None:
                _note_clash(clash, info.machine_id, info.agent_name, rel_path)
                return served
        # A push of the path to this machine holds the pair's lock: the
        # platform's copy is the file, and nothing is pulled. Else the read
        # holds it from its look at the machine to its landing, so no push
        # crosses its pull.
        from core.remote.sync import push as push_owner
        if await pair_held.enter_async_context(push_owner.pair(
                info.machine_id, info.agent_name, rel_path, wait=0, kind=push_owner.PULLING)) is None:
            return await _served(info.agent_name, rel_path)
        if not await push_owner.lands_as_itself(cm, info.machine_id, info.agent_name, rel_path):
            # The file there may be another platform name's: its merge reads it.
            return await _served(info.agent_name, rel_path)
        # The platform copy this read judges: its pull lands over nothing written after.
        judged = await asyncio.to_thread(landing._copy_now, info.agent_name, rel_path)
        away: list[str | None] = []
        fresh = await _probe_stat(cm, info.machine_id, ref,
                                  agent_slug=info.agent_name, away=away)
        if push_owner.read_serves_ours(cm, info.machine_id, info.agent_name, rel_path,
                                       said=bool(away) or (False if fresh is not None else None)):
            # Its folder is not mounted there: the empty mount point is never
            # read, and the platform's copy is the file until it is back.
            logger.info("pull_through: the folder of %s is not mounted on machine %s, the platform "
                        "copy is served", rel_path, info.machine_id[:8])
            return await _served(info.agent_name, rel_path)
        missed = False                  # a copy the machine never held, and loses to its copy below
        missed_kind = ""                # what the mark said of the save: refused or failed
        common: str | None = None       # the copy the two last held
        moved_since_mark = False        # the machine's copy changed after a missed push: it is pulled
        if ahead is not None:
            machine = ahead["machine"]
            if fresh is not None and machine is not None and not _same_machine_copy(machine, fresh):
                # The machine's copy changed after the missed push: the later
                # write wins, the read pulls it as below. A save that never
                # reached the machine is kept first.
                logger.warning(
                    "pull_through: %s changed on machine %s after a failed push "
                    "of the platform copy, the machine's copy is taken",
                    rel_path, info.machine_id[:8],
                )
                # Kept whenever the machine never held it, whatever the mark said:
                # a platform copy not hashed, or not the one the two last held.
                digest = await asyncio.to_thread(_platform_digest, info.agent_name, rel_path, host_path)
                common = await landing.last_held(info.machine_id, info.agent_name, rel_path)
                missed = isinstance(judged, tuple) and (not digest or digest != common)
                missed_kind = missed_save(info.machine_id, info.agent_name, rel_path, platform_hash=digest,
                                          base_hash=common) if missed else ""
                moved_since_mark = True
                _platform_ahead.pop(key, None)
            else:
                # The machine still holds the older bytes (or cannot tell):
                # the platform copy is the file, and it goes to the machine
                # again, at most once per backoff while it keeps failing. The
                # push runs after this read returns (a slow link may take
                # minutes), marked in flight so reads meanwhile serve the
                # platform copy, and takes the path lock itself.
                if machine is None:
                    logger.warning(
                        "pull_through: no record of %s on machine %s, the platform "
                        "copy is served and pushed there again", rel_path, info.machine_id[:8],
                    )
                if time.monotonic() >= ahead["retry_at"]:
                    from core.remote.satellite_file_transfer import push_ceiling_s
                    note_platform_ahead(info.machine_id, info.agent_name, rel_path,
                                        ahead["size"], ahead["mtime_ns"],
                                        in_flight_s=push_ceiling_s(ahead["size"]),
                                        machine=machine)
                    background.spawn(_repush(cm, info.machine_id, info.agent_name, rel_path, host_path, key),
                                     name=f"repush-{info.machine_id[:8]}", owner=REPUSH_OWNER,
                                     at_stop=background.FINISH)
                _note_clash(clash, info.machine_id, info.agent_name, rel_path)
                return await _served(info.agent_name, rel_path)
        if fresh is not None and _stats_match(_pull_stat_records.get(key), fresh):
            served = await _served(info.agent_name, rel_path)
            if served is not None:
                return served
        if await delete_stands(cm, key, host_path, fresh):
            logger.info("pull_through: %s was deleted here, the copy on machine %s is not "
                        "brought back", rel_path, info.machine_id[:8])
            return None
        left = left_entry(info.machine_id, info.agent_name, rel_path)
        if left is not None and left.verdict == THIRD and fresh is not None and _same_machine_copy(
                left.stat or {}, fresh):
            # Compared at this very copy already: both stay, the merge it owes judges.
            _note_clash(clash, info.machine_id, info.agent_name, rel_path)
            return await _served(info.agent_name, rel_path)
        if left is None and await platform_copy_unsettled(key, host_path):
            logger.info("pull_through: %s on machine %s awaits its merge, the platform "
                        "copy is served", rel_path, info.machine_id[:8])
            _note_clash(clash, info.machine_id, info.agent_name, rel_path)
            return await _served(info.agent_name, rel_path)

        # The gate once more, right before the bytes move: a library
        # attachment may have turned read-only while this read waited for
        # the lock or the probe.
        if not await write_back_allowed(session_id, info.agent_name, rel_path):
            if held is not None:
                held.append(rel_path)
            return await _served(info.agent_name, rel_path)
        # The pull runs while the file moves, however large (its own
        # progress deadline). Its destination is the path as written, never
        # resolved: the pull opens it with no component followed, so a link
        # planted in the platform tree refuses the pull instead of carrying
        # the bytes out of the path the gate judged.
        if not moved_since_mark and (fresh is None or fresh.get("exists")):
            # A platform copy the two did not last hold is never pulled over: the
            # machine's copy is compared first, in a private file. A machine that
            # answers no probe cannot be compared: its lane settles the path.
            digest = await asyncio.to_thread(_platform_digest, info.agent_name, rel_path, host_path)
            common = await landing.last_held(info.machine_id, info.agent_name, rel_path)
            if not digest and isinstance(judged, tuple):
                # A regular platform copy that could not be hashed is never pulled
                # over: it is served, and the path waits as one not read.
                entry = leave(info.machine_id, info.agent_name, rel_path, UNREAD)
                push_owner.to_lane(info.machine_id, info.agent_name, rel_path, person=entry.person)
                _note_clash(clash, info.machine_id, info.agent_name, rel_path)
                return await _served(info.agent_name, rel_path)
            if digest and (digest != common or left is not None):
                if fresh is None:
                    entry = leave(info.machine_id, info.agent_name, rel_path, UNREAD)
                    push_owner.to_lane(info.machine_id, info.agent_name, rel_path, person=entry.person)
                    _note_clash(clash, info.machine_id, info.agent_name, rel_path)
                    return await _served(info.agent_name, rel_path)
                return await _compared(cm, session_id, info, rel_path, fresh, digest, common,
                                       fallback=fallback, clash=clash)
        writer = await landing.machines_person(info.machine_id, get_session_security(session_id))
        if missed:
            from core import layout
            from core.remote.sync import told, winner
            from storage.files import file_author_store
            from storage.pg import run_db
            author = await run_db(file_author_store.get, info.agent_name, rel_path)
            loser = winner.loser_to_keep(author, writer, False, based=common is not None,
                                         personal=layout.is_personal(rel_path), missed_save=missed_kind)
            copy = await keep.keep_platform_copy(
                info.agent_name, rel_path, "conflict", held=road.kept,
                room=keep.Room.NONE if loser.free_only else keep.Room.EVICT,
                notice=told.notice(told.REPLACED, "platform", loser.notify, info.machine_id),
                based=loser.based)
            logger.info(
                "pull_through: machine %s changed %s/%s after the save missed it, the platform "
                "copy in the recover bin: %s", info.machine_id[:8], info.agent_name, rel_path,
                copy.kept.value)
            may_wait, writes_back = (await told.pairing(info.machine_id, info.agent_name, rel_path)
                                     if not copy.may_replace else (False, False))
            if may_wait:
                # Not kept: neither version replaces the other, and the platform's is served.
                told.wait(info.machine_id, info.agent_name, rel_path, stat=fresh,
                          people=(author or "", writer or ""), kept=copy.kept.value, writes_back=writes_back,
                          size=judged[0] if isinstance(judged, tuple) else 0, free_only=loser.free_only)
                _note_clash(clash, info.machine_id, info.agent_name, rel_path)
                return await _served(info.agent_name, rel_path)
        refused: list[str | None] = []
        ok = await road.pull(
            cm, info.machine_id, agent_dir / rel_path, stat=fresh, replaces=judged, writer=writer,
            read=True, away=refused)
        if not ok:
            if refused:
                # The machine refused the read as its stat would: the folder is
                # away there, or its copies are not compared yet. Its word owes
                # the folder's notice and the pair's merge, as a stat's does.
                push_owner.heard_away(cm, info.machine_id, info.agent_name, rel_path)
            # Serve the platform mirror when the satellite can't provide the
            # file — most commonly a file the PLATFORM ITSELF just wrote
            # (file-tools convert/write) whose flush hasn't landed on the
            # satellite yet (write-then-preview race). Availability over
            # freshness: the preview/display/media read paths prefer
            # last-known bytes + a log line over a hard 400.
            served = await _served(info.agent_name, rel_path)
            if served is not None:
                logger.info(
                    "pull_through: satellite pull failed for %s — serving "
                    "the platform mirror", rel_path,
                )
                if fallback is not None:
                    fallback.append(rel_path)
            return served
        # The PRE-pull probe is the next read's revalidation (``OnPath.pull``); one
        # that was unavailable leaves no record (the next read pulls).
        if fresh is None or not fresh.get("exists"):
            _pull_stat_records.pop(key, None)
        return await _served(info.agent_name, rel_path)


async def _compared(cm, session_id: str, info, rel_path: str, fresh: dict, digest: str,
                    common: str | None, *, fallback: list[str] | None,
                    clash: list[Clash] | None) -> Path | None:
    """A read's compare and what it decides, as one step a cancel cannot cut: the
    platform's copy is served whatever the machine holds."""
    from core.remote import machine_push_lane
    from core.remote.sync import push as push_owner
    machine_id, agent_slug = info.machine_id, info.agent_name
    key = (machine_id, agent_slug, rel_path)

    async def _decide() -> None:
        seen_at = landing.receipt()
        verdict, probe = await push_owner.compare_for_read(cm, machine_id, agent_slug, rel_path, fresh,
                                                           digest, common)
        if verdict == push_owner.SAME:
            mtime = await asyncio.to_thread(landing.file_mtime, agent_slug, rel_path)
            if mtime is not None:
                await landing.record_base(machine_id, agent_slug, rel_path, digest, mtime, seen_at=seen_at)
            _record_agent_stat(key, probe)
            drop_merge_left(*key)
            return
        if verdict == push_owner.OURS:
            # Nothing of a person is there: the platform's copy goes there,
            # expecting the copy that was compared.
            drop_merge_left(*key)
            _record_agent_stat(key, probe)
            machine_push_lane.mark(machine_id, agent_slug, rel_path)
            return
        entry = leave(machine_id, agent_slug, rel_path, UNREAD if verdict == push_owner.UNREAD else THIRD)
        if verdict == push_owner.THIRD_COPY:
            entry.verdict, entry.stat = THIRD, probe
            machine_push_lane.owe_settle(machine_id, agent_slug)
            if fallback is not None:
                fallback.append(rel_path)
        else:
            push_owner.to_lane(machine_id, agent_slug, rel_path, person=entry.person)

    await whole(_decide())
    _note_clash(clash, machine_id, agent_slug, rel_path)
    return await _served(agent_slug, rel_path)


async def push_back(session_id: str, rel_path: str) -> bool:
    """Flush a platform-side write to the satellite.

    Called after a Docker MCP edits a file in the platform workspace (via
    ``/v1/hooks/file-written``) — pushes the new bytes to the satellite so
    the agent CLI on the satellite sees the update.

    Returns True iff the satellite acked the write. Pending readers on the
    same rel_path block until this completes (write-barrier).
    """
    info = _get_remote_session_info(session_id)
    if info is None:
        return False

    # Same canonical-form gate as pull_through (drive-letter junk etc.): the
    # path stays beneath the agent's folder with no `..` (rel_path comes
    # from POST /v1/hooks/file-written).
    from core.remote.file_sync import is_canonical_rel_path
    if not is_canonical_rel_path(rel_path):
        logger.warning("push_back: rejected non-canonical rel_path %r", rel_path)
        return False

    import config
    try:
        host_path = config.get_agent_dir(info.agent_name) / rel_path
    except ValueError:
        logger.warning("push_back: session %s names no agent folder", session_id[:8])
        return False
    st = await _state(session_id)
    lock = await _acquire_global_path_lock(info.agent_name, rel_path)
    event = st.pending_push.setdefault(rel_path, asyncio.Event())
    event.clear()  # block readers until the session's own satellite holds the bytes
    fanout_lock, fanout_held = None, False   # held = ours: a cancel in acquire() releases nothing
    try:
        async with lock:
            from core.remote import machine_push_lane
            from core.remote.satellite_connection import get_connection_manager
            from core.remote.sync import push
            from core.session.session_state import get_session_security
            from storage import database
            from storage.pg import run_db
            cm = get_connection_manager()
            # The bytes pushed are those of the file at the path as written,
            # opened under the pair's lock with no component followed: a link
            # swapped in after the hook judged the path refuses the push
            # instead of sending another file. The other machines keep theirs
            # until the fan-out below lands: a read there meanwhile still
            # matches the older copy and is served the platform's.
            # Whose save it is: told when it cannot reach the machine.
            username = getattr(get_session_security(session_id), "username", "") or ""
            person = (await run_db(database.get_user_sub_by_username, username) or "") if username else ""
            pushed = await push.push_platform_copy(
                cm, info.machine_id, info.agent_name, rel_path, door=push.TOOL, person=person,
                gate=False, pair_wait=push.PAIR_WAIT_S)
            ok = pushed.outcome is push.Outcome.LANDED
            if pushed.outcome is push.Outcome.GONE:
                logger.warning("push_back: %s not pushed: no regular file at the name", rel_path)
                return False
            if pushed.outcome in (push.Outcome.BUSY, push.Outcome.STOPPED):
                # Another push of the path to this machine runs, or a report of it
                # stopped this one: the name goes to the machine's lane, which sends
                # the copy as it is then, and a read there serves the platform's
                # copy meanwhile.
                machine_push_lane.mark(info.machine_id, info.agent_name, rel_path, person=person)
            elif pushed.outcome is push.Outcome.UNHOLDABLE:
                logger.info("push_back: machine %s cannot hold the name %s", info.machine_id[:8], rel_path)
            elif pushed.outcome is push.Outcome.UNMOUNTED:
                logger.info("push_back: the folder of %s is not mounted on machine %s, the save waits "
                            "for the merge after it is back", rel_path, info.machine_id[:8])
            elif pushed.outcome in (push.Outcome.STALE, push.Outcome.LEFT):
                logger.info(
                    "push_back: %s is being changed on machine %s, the platform "
                    "copy stays ahead there until the next merge compares both",
                    rel_path, info.machine_id[:8],
                )
            elif not ok:
                logger.warning(
                    "push_back: %s did not reach machine %s, the platform copy "
                    "stays ahead there until a push lands",
                    rel_path, info.machine_id[:8],
                )

            # Readers of the path wait for the session's OWN satellite to hold
            # the bytes, not for the other machines.
            event.set()
            # Cross-satellite fan-out: the same bytes to every OTHER satellite
            # running this agent, so collaborators see a file-tools edit
            # live (not just at their next session start). Its targets are
            # marked in flight before the path lock is released (a read
            # there with no pull record would otherwise pull the older bytes
            # before the fan-out marks them). The fan-out lock is taken
            # INSIDE the path lock (fan-outs of this path keep apply order
            # with the file_changed applier's) and the push runs after the
            # path lock is released, so a slow target never holds the next
            # writer of the path back; best-effort (never raises) and
            # excludes the source machine.
            from services.remote import workspace_fanout
            marked = await workspace_fanout.mark_fan_out_targets(
                info.agent_name, rel_path, exclude_machine_id=info.machine_id)
            fanout_lock = await acquire_fanout_lock(info.agent_name, rel_path)
            await fanout_lock.acquire()
            fanout_held = True
        try:
            await workspace_fanout.fan_out_write(
                info.agent_name, rel_path, host_path,
                exclude_machine_id=info.machine_id, marked=marked,
            )
        finally:
            fanout_held = False
            fanout_lock.release()
        return ok
    finally:
        event.set()
        if fanout_held:
            cast("_PathLock", fanout_lock).release()


def cleanup_session(session_id: str) -> None:
    """Drop per-session lock state and purge the satellite-host pull cache.
    Called on session close.

    Safe to call multiple times. WORKSPACE files are NOT removed — they belong
    to the agent across sessions. The ``.remote-host-cache/{session_id}/`` dir,
    however, holds throwaway copies of satellite-host files (e.g. a user's
    ``~/Desktop/foo.png`` pulled in for a Docker MCP this session) and must be
    removed or it leaks a copy per session. The folder is removed off the
    event loop (``file_commit.behind``); the next start of the id waits for it.
    """
    _sessions.pop(session_id, None)
    _fallback_logged.discard(session_id)
    from core import file_commit
    file_commit.behind(_remove_host_cache, session_id,
                       name="host_cache_removal", key=session_id)


def _remove_host_cache(session_id: str) -> None:
    """The session's host cache and its records, each removed beneath its
    root with no link followed (a link in their place is refused, logged). A
    refused save the bin could not keep is asked of it once more first: the
    cache is its one copy."""
    import config
    from core.remote import remote_file_cache
    from services.infra import safe_fs
    records = f"{remote_file_cache._host_meta_root().name}/{session_id}"
    with contextlib.suppress(OSError):
        metas = [config.SESSIONS_DIR / step.rel / name for step in safe_fs.walk_beneath(config.SESSIONS_DIR, records)
                 for name in sorted(step.files) if name.endswith(".json")]
        for meta_path in metas:
            unkept = (_read_host_meta(meta_path) or {}).get("unkept")
            if not isinstance(unkept, dict):
                continue
            try:
                copy = keep.keep_host_save_now(str(unkept.get("agent")), str(unkept.get("as")),
                                               str(unkept.get("cache")))
            except Exception:  # noqa: BLE001  # the close goes on: the save is lost, and the log says so
                copy = keep.Copy(keep.Kept.FAILED)
            if not copy.safe:
                logger.warning("host cache of session %s: a refused save of %s goes with it, the recover bin "
                               "could not keep it (%s)", session_id[:8], unkept.get("as"), copy.kept.value)
    for root, rel in ((_host_cache_root().parent, _cache_rel(host_cache_session_root(session_id))),
                      (config.SESSIONS_DIR, f"{remote_file_cache._host_meta_root().name}/{session_id}")):
        try:
            safe_fs.rmtree_beneath(root, rel, missing_ok=True)
        except OSError as e:
            logger.warning("host cache of session %s left in place: %s", session_id[:8], e)
