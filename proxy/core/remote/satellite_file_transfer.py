"""The satellite's ``file_changed`` lane and shared-workspace conflicts (mixin).

A machine's file changes pass admission, run on one lane per machine and apply
to the platform's copy, with multi-user conflict detection and recoverable
backups on the live write-back path. The transfer verbs (streaming push, stat,
the pull stream) are ``satellite_file_verbs``, this mixin's base. Mixed into
SatelliteConnectionManager.
"""

import asyncio
import base64
import contextlib
import hashlib
import logging
import os
import stat
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from core import layout
from core.background import spawn
from core.remote.satellite_file_verbs import (  # noqa: F401
    SatelliteFileVerbsMixin,
    _PullStream,
    push_ceiling_s,
)
from core.remote.sync import keep, landing, push, winner
from services.infra import path_confinement, safe_fs

logger = logging.getLogger("otodock.satellite")


# The deletes of one machine queued or running at once.
DELETES_MAX_INFLIGHT = 20_000


@dataclass
class _AdmittedFrame:
    """A ``file_changed`` frame past admission: the authenticated context and
    the fields the applier keys on, all from that context or the frame."""
    sec: object
    agent_slug: str
    rel_path: str
    action: str
    session_id: str
    msg: dict
    # Its place among all frames received (``landing.receipt``).
    received: int


@dataclass
class _FileChangedLane:
    """One machine's applier lane: the frames in flight (queued or running)
    and the semaphore that bounds how many run at once. A task keeps the
    record it started on, so a replaced connection's appliers finish on
    their own lane and never touch a fresh one's count."""
    sem: asyncio.Semaphore
    inflight: int = 0
    # How many of those are deletes.
    deletes: int = 0
    last_shed_warning: float | None = None
    shed_since_warning: int = 0


# When a machine last pushed a change of an agent's tree (monotonic), by
# (machine_id, agent_slug): a platform-side judge (``judge_on:
# platform``) waits until the post-turn frames go quiet. Stamped only for
# admitted frames (the agent is the session's authenticated one), bounded at
# ``SAT_FILE_CHANGED_STAMP_MAX`` entries, and evicted with a machine's
# connection unless the machine sits in the reconnect grace (the satellite
# replays its frames on reconnect and the judge must keep waiting).
LAST_FILE_CHANGED: OrderedDict[tuple[str, str], float] = OrderedDict()


def last_file_changed_at(machine_id: str, agent_slug: str) -> float:
    return LAST_FILE_CHANGED.get((machine_id, agent_slug), 0.0)


def _stamp_file_changed(machine_id: str, agent_slug: str) -> None:
    import config
    key = (machine_id, agent_slug)
    if key in LAST_FILE_CHANGED:
        del LAST_FILE_CHANGED[key]
    LAST_FILE_CHANGED[key] = time.monotonic()
    while len(LAST_FILE_CHANGED) > config.SAT_FILE_CHANGED_STAMP_MAX:
        LAST_FILE_CHANGED.popitem(last=False)


def evict_file_changed_stamps(machine_id: str) -> None:
    for key in [k for k in LAST_FILE_CHANGED if k[0] == machine_id]:
        del LAST_FILE_CHANGED[key]


# The frames of a machine and agent that are queued or being applied: kept
# beside the lanes (a lane's record is replaced at every reconnect while
# its appliers finish on the old one). A judge that waits for a turn's
# files to go quiet reads it: a frame still waiting for a slot, or a large
# file still being pulled, is not quiet however old its stamp is.
_IN_FLIGHT: dict[tuple[str, str], int] = {}


def file_changed_in_flight(machine_id: str, agent_slug: str) -> int:
    return _IN_FLIGHT.get((machine_id, agent_slug), 0)


def _in_flight(machine_id: str, agent_slug: str, step: int) -> None:
    key = (machine_id, agent_slug)
    left = _IN_FLIGHT.get(key, 0) + step
    if left > 0:
        _IN_FLIGHT[key] = left
    else:
        _IN_FLIGHT.pop(key, None)


class _FleetSlot:
    """One of the fleet's applier slots, held around platform work only:
    ``released`` gives it back for a wait on the applier's machine (a large
    file's pull) and takes one again after. Taken inside the path lock, so
    a holder of a slot never waits for a path lock."""

    def __init__(self, sem: asyncio.Semaphore) -> None:
        self._sem = sem
        self._held = False

    async def __aenter__(self) -> "_FleetSlot":
        await self._sem.acquire()
        self._held = True
        return self

    async def __aexit__(self, *exc) -> None:
        if self._held:
            self._held = False
            self._sem.release()

    @contextlib.asynccontextmanager
    async def released(self):
        if self._held:
            self._held = False
            self._sem.release()
        try:
            yield
        finally:
            await self._sem.acquire()
            self._held = True


def reported_stat(msg: dict) -> dict | None:
    """The machine's copy as a ``file_changed`` write names it (its ``size`` and
    ``mtime_ns``), in the shape of a stat record. None for a report that names
    none: a program that sends no stat."""
    size, mtime_ns = msg.get("size"), msg.get("mtime_ns")
    if (isinstance(size, int) and isinstance(mtime_ns, int) and not isinstance(size, bool)
            and not isinstance(mtime_ns, bool) and size >= 0):
        return {"exists": True, "size": size, "mtime_ns": mtime_ns}
    return None


def _machine_of_session(session_id: str) -> str:
    """The machine the remote layer holds ``session_id`` on, "" when it holds
    no such session (a local session, or one not yet re-adopted)."""
    from core.session.session_manager import live_session
    live = live_session(session_id)
    return live.machine_id if live is not None else ""


def _inline_matches(msg: dict) -> bool:
    """Whether an inline write's bytes are the ones its ``hash`` names.
    Blocking (up to the inline cap of base64 and a sha256)."""
    try:
        data = base64.b64decode(msg.get("content_b64") or "")
    except (ValueError, TypeError):
        return False
    return msg.get("hash") == "sha256:" + hashlib.sha256(data).hexdigest()


def _admit_file_changed(machine_id: str, msg: dict) -> "_AdmittedFrame | None":
    """The gate every ``file_changed`` frame passes before it touches any
    state: the frame names an agent, a path and an action; the claimed
    session has a registered SecurityContext; a context bound to a machine
    is bound to THIS machine; and the context's agent is the frame's. A
    frame that fails costs a dictionary lookup and a log line: no stamp, no
    query, no task. Identity is never read off the payload.
    """
    agent_slug = msg.get("agent_slug", "")
    rel_path = msg.get("path", "")
    action = msg.get("action", "")
    if not agent_slug or not rel_path or not action:
        return None
    session_id = msg.get("session_id", "")
    # A compute machine beside the platform writes the platform's folder
    # itself: a change it reports is one the platform already has, and its
    # process is never a writer of the tree through this door. One on
    # another host reports its sessions' changes as a paired machine does,
    # each judged below with its session's own role.
    from core.remote.satellite_connection import get_connection_manager
    if get_connection_manager().shares_folders(machine_id):
        logger.warning("file_changed: dropped a frame from compute machine %s (%s): "
                       "its files are the platform's own", machine_id[:8], rel_path[:80])
        return None

    from core.remote import file_sync as core_file_sync
    from core.session.session_state import get_session_security
    sec = get_session_security(session_id) if session_id else None
    # Bind the claimed session to the SENDING machine (same rule as
    # transcript_lines / pty_inject_result): a compromised satellite must
    # not inherit another machine's session role by quoting its session id.
    # The machine a session runs on is the remote layer's record of it (a
    # task's or a meeting participant's context names no machine on its
    # placement); a context with a placement machine is judged on it, and a
    # session the remote layer does not hold whose context names none is a
    # mismatch for a frame from a machine.
    _sess_target = _machine_of_session(session_id) or (sec.placement.machine_id if sec else "")
    if sec is not None and _sess_target != machine_id:
        logger.warning(
            "file_changed: session %s is bound to machine %s but the "
            "frame came from %s; dropping the claimed role",
            str(session_id)[:8], str(_sess_target)[:8] or "none", str(machine_id)[:8],
        )
        sec = None
    if sec is None:
        # Engine-internal machinery paths (.claude/.codex/.credentials) with
        # NO registered context are the engine's last write landing after
        # the session's close (Claude stamps `.claude/.last-cleanup` on exit,
        # and a mode-switch close unregisters the context a few ms before):
        # said at info so the close race stays visible
        # without a WARNING. A missing context on a NORMAL path is exactly
        # the anomaly the WARNING exists to surface.
        if core_file_sync.is_engine_machinery_path(rel_path):
            logger.info(
                "write-back skipped (engine machinery, no session context): "
                "session=%s path=%s action=%s",
                (session_id[:8] if session_id else "?"), rel_path, action,
            )
        else:
            logger.warning(
                "write-back denied: session=%s role=no-ctx path=%s action=%s",
                (session_id[:8] if session_id else "?"), rel_path, action,
            )
        return None
    # Agent identity is part of "never trust the satellite payload": the
    # session's AUTHENTICATED agent must be the frame's. A mismatch means a
    # buggy/compromised satellite tried to write into a DIFFERENT agent's
    # tree: reject. This also keeps the lock / fan-out / conflict / stamp
    # keys honest, since fan-out targets are selected by agent_slug.
    sec_agent = getattr(sec, "agent", "") or ""
    if sec_agent != agent_slug:
        logger.warning(
            "write-back agent mismatch: session=%s sec_agent=%s payload=%s path=%s",
            (session_id[:8] if session_id else "?"), sec_agent, agent_slug, rel_path,
        )
        return None
    return _AdmittedFrame(sec=sec, agent_slug=agent_slug, rel_path=rel_path,
                          action=action, session_id=session_id, msg=msg,
                          received=landing.receipt())


class SatelliteFileTransferMixin(SatelliteFileVerbsMixin):

    def _fc_lane(self, machine_id: str) -> _FileChangedLane:
        import config
        lane = self._fc_lanes.get(machine_id)
        if lane is None:
            lane = self._fc_lanes[machine_id] = _FileChangedLane(
                sem=asyncio.Semaphore(config.SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE))
        return lane

    def _reset_file_changed_lane(self, machine_id: str) -> None:
        """A fresh lane for a (re)connecting or leaving machine: appliers still
        running hold the old record and finish on it."""
        self._fc_lanes.pop(machine_id, None)

    def _dispatch_file_changed(self, machine_id: str, msg: dict) -> bool:
        """Admit, bound and schedule one ``file_changed`` frame from the WS
        receive loop. False when the frame was dropped or shed.

        Bounds: at most ``SAT_FILE_CHANGED_MAX_INFLIGHT_PER_MACHINE`` writes
        of one machine queued or running (0 = no shedding; past it the frame
        is shed with a rate-limited WARNING: file sync is best-effort and the
        next merge reconciles). A delete carries no bytes and the machine never
        says it again, so it has a bound of its own (``DELETES_MAX_INFLIGHT``):
        shed, an agent's own delete would be an absence nobody explained.
        ``SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE``
        running per machine, and ``SAT_FILE_CHANGED_CONCURRENCY_GLOBAL``
        doing platform work across machines. The order is the machine's own
        lane, then the path lock, then a fleet slot inside it, given back
        while the applier waits on its machine (``_FleetSlot``): a machine
        that sends slowly holds its own lane, never the fleet's slots.
        """
        import config
        frame = _admit_file_changed(machine_id, msg)
        if frame is None:
            return False
        lane = self._fc_lane(machine_id)
        # Every admitted frame stamps the quiet window, shed ones included: a
        # platform-side judge must not read a turn as quiet while its mirror
        # is incomplete.
        _stamp_file_changed(machine_id, frame.agent_slug)
        ceiling = config.SAT_FILE_CHANGED_MAX_INFLIGHT_PER_MACHINE
        delete = frame.action == "delete"
        if ceiling > 0 and (lane.deletes >= DELETES_MAX_INFLIGHT if delete
                            else lane.inflight - lane.deletes >= ceiling):
            lane.shed_since_warning += 1
            now = time.monotonic()
            if lane.last_shed_warning is None or now - lane.last_shed_warning >= 10.0:
                logger.warning(
                    "file_changed: machine %s has %d frame(s) in flight; %d frame(s) "
                    "shed (the next merge reconciles them)",
                    machine_id[:8], lane.inflight, lane.shed_since_warning,
                )
                lane.last_shed_warning = now
                lane.shed_since_warning = 0
            return False
        lane.inflight += 1
        lane.deletes += delete
        _in_flight(machine_id, frame.agent_slug, +1)
        spawn(self._run_applier(machine_id, lane, frame),
              name="run_applier", owner="satellite_file_transfer")
        return True

    async def _run_applier(self, machine_id: str, lane: _FileChangedLane,
                           frame: _AdmittedFrame) -> None:
        holding = False

        def give_back() -> None:
            nonlocal holding
            if holding:
                holding = False
                lane.sem.release()

        try:
            await lane.sem.acquire()
            holding = True
            await self._apply_admitted(machine_id, frame, give_back=give_back)
        except Exception:
            logger.exception(
                "_apply_file_changed: failed for %s/%s", frame.agent_slug, frame.rel_path,
            )
        finally:
            give_back()
            lane.inflight -= 1
            lane.deletes -= frame.action == "delete"
            _in_flight(machine_id, frame.agent_slug, -1)
            # A long-queued frame keeps the judge's quiet window open until
            # it is applied.
            _stamp_file_changed(machine_id, frame.agent_slug)

    async def _apply_file_changed(self, machine_id: str, msg: dict) -> None:
        """Admit and apply one ``file_changed`` frame: the direct entry (the
        receive loop goes through ``_dispatch_file_changed``, which admits
        once and runs the body under the lanes)."""
        frame = _admit_file_changed(machine_id, msg)
        if frame is None:
            return
        _stamp_file_changed(machine_id, frame.agent_slug)
        await self._apply_admitted(machine_id, frame)

    async def _apply_admitted(self, machine_id: str, frame: _AdmittedFrame, *,
                              give_back=lambda: None) -> None:
        """``_apply_in_turn``, for a path in a library's mirror in the path's
        turn from the start: its gate asks the store, and two reports of one
        path keep their order only while nothing awaits before the path lock."""
        from core.remote import file_sync as core_file_sync
        if core_file_sync.library_mirror_source(frame.rel_path) is None:
            await self._apply_in_turn(machine_id, frame, give_back=give_back)
            return
        async with landing.on_path(frame.agent_slug, frame.rel_path) as road:
            await self._apply_in_turn(machine_id, frame, give_back=give_back, road=road)

    async def _apply_in_turn(self, machine_id: str, frame: _AdmittedFrame, *,
                             give_back=lambda: None, road: "landing.OnPath | None" = None) -> None:
        """Apply an admitted satellite-side file change to the platform's
        agent_dir, then fan it out to every OTHER satellite running the same
        agent.

        - Small files (≤ 1 MB) carry ``content_b64`` inline → write directly.
        - Large files (> 1 MB) carry only ``size`` + ``hash`` → pull explicitly,
          then write.
        - Deletes have no body — apply atomically. A delete that repeats a
          recorded one (``_delete_recorded``) changes nothing.

        Idempotent if the platform already has the same hash. Errors are
        logged and swallowed — file sync is best-effort during a turn; if
        it fails the user will see stale state until the next session start.

        The role gate (``can_write_back``) runs here, after admission; a
        knowledge-mirror path costs one query for the consumer's RW pairs.
        Apply + conflict-detect run UNDER the global per-(agent, rel_path)
        lock so concurrent same-file writers converge on a consistent byte
        sequence (last writer wins, never a torn interleave). The fan-out
        runs AFTER the lock is released, under the per-path fan-out lock
        taken inside it, with the applied bytes (an inline write) or the
        file's path (a pulled one) as its source: same-path fan-outs stay in
        apply order, a slow target no longer holds the next writer of the
        path back, and each machine's lane hashes the very descriptor it
        pushes, so a later same-path write cannot change what the recorded
        merge base names. Every store call runs on the DB lane (``run_db``).

        A report judged to land takes the pair's lock of its path on its machine
        (``_take_pair``) for its landing, and gives it back before the fan-out:
        a push of the path there stops, or is waited for.
        """
        import config as _cfg
        from core.remote import file_sync as core_file_sync
        from storage.pg import run_db

        sec = frame.sec
        agent_slug, rel_path, action = frame.agent_slug, frame.rel_path, frame.action
        session_id, msg = frame.session_id, frame.msg

        # Role-aware write-back guard (SECURITY). The satellite→platform write
        # direction must obey the same per-role write matrix as native tools.
        # The role is the AUTHENTICATED session's, NEVER the payload's.
        # Fail-closed. This is the ONLY filesystem-write gate for Codex remote
        # sessions (Codex has no per-tool permission hooks).
        _role = getattr(sec, "role", "") or ""
        _uname = getattr(sec, "username", "") or ""
        # MOUNT identity for the per-user-dir rule (Shared-only human chats
        # blank it); the REAL username above keeps owner config/knowledge
        # curation working. None (a ctx without the property) falls back to
        # username inside can_write_back.
        _mount = getattr(sec, "mount_username", None)
        # Knowledge-library mirror paths need the consumer's RW-attachment
        # (source, subdir) pairs for can_write_back's segment-wise subtree
        # rule (one indexed SELECT, only for mirror paths — plain writes
        # never pay it, and a frame that failed admission never reached it).
        _lib_src = core_file_sync.library_mirror_source(rel_path)
        _writable_libs: frozenset[tuple[str, str]] | None = None
        if _lib_src is not None:
            from storage.knowledge import db_knowledge_libraries
            _writable_libs = await run_db(
                db_knowledge_libraries.writable_pairs_for, agent_slug)
        if not core_file_sync.can_write_back(
                rel_path, _role, _uname, mount_username=_mount,
                writable_libraries=_writable_libs,
                knowledge_rw=bool(getattr(sec, "knowledge_rw", False))):
            # Engine-internal machinery paths (.claude/.codex/.credentials)
            # are denied for EVERY role by design, and engines rewrite their
            # own runtime state each turn (codex: models_cache.json) — that
            # denial is routine, not a signal. Keep WARNING for everything
            # else: a role/scope denial on a NORMAL path is exactly the
            # anomaly this log exists to surface.
            if core_file_sync.is_engine_machinery_path(rel_path):
                logger.debug(
                    "write-back skipped (engine machinery): session=%s path=%s action=%s",
                    (session_id[:8] if session_id else "?"), rel_path, action,
                )
            else:
                logger.warning(
                    "write-back denied: session=%s role=%s path=%s action=%s",
                    (session_id[:8] if session_id else "?"), _role, rel_path, action,
                )
            # Its copy moved there all the same: a left path is settled again.
            push.report_came(machine_id, agent_slug, rel_path, frame.received, ends=False)
            return

        # Satellite-side delete inside a library mirror. The satellite only
        # sends ``action=delete`` for a live watcher event (never inferred
        # from absence), so on a WRITABLE attachment it is the agent's
        # explicit intent — route it through the projector's explicit-delete
        # channel (capture at the source, delete at the source, propagate to
        # every mirror; 2026-09-03). A read-only mirror keeps the old rule:
        # ignored, the projector heals the file back from the source.
        # Applying the delete locally would just churn a tombstone against
        # the heal. Content writes above already passed the RW gate.
        if _lib_src is not None and action == "delete":
            try:
                _mirror_dir = _cfg.get_agent_dir(agent_slug)
            except ValueError:
                return
            lands, _seen = await self._delete_lands(machine_id, _mirror_dir, agent_slug, rel_path,
                                                    frame.received)
            if not lands:
                return
            _parts = rel_path.split("/")
            _sub_rel = "/".join(_parts[3:]) if len(_parts) >= 4 else ""
            _propagated = False
            if _sub_rel:
                from services.knowledge import library_projector
                try:
                    _propagated = await library_projector.propagate_mirror_delete(
                        agent_slug, _lib_src, _sub_rel)
                except Exception:
                    logger.exception(
                        "library-mirror delete propagation failed: %s/%s",
                        agent_slug, rel_path)
            if _propagated:
                logger.info(
                    "library-mirror delete propagated to source %s: %s/%s",
                    _lib_src, agent_slug, rel_path,
                )
            else:
                logger.info(
                    "library-mirror delete ignored (heals from source): %s/%s",
                    agent_slug, rel_path,
                )
            return
        try:
            agent_dir = _cfg.get_agent_dir(agent_slug)
        except ValueError:
            logger.warning("file_changed from %s refused: %r names no agent folder",
                           machine_id[:8], agent_slug)
            return

        # Sync-delta telemetry (alert-only, post-gate): count authorized
        # satellite-authored writes in a rolling window — a per-turn flood
        # usually means a build tree the sync-ignore table doesn't cover.
        if action == "write":
            try:
                from core.remote import sync_delta_alerts
                _sz = msg.get("size") or (
                    len(msg.get("content_b64") or "") * 3 // 4)
                _crossed = sync_delta_alerts.record_turn_write(
                    machine_id, agent_slug, rel_path, int(_sz or 0))
                if _crossed is not None:
                    spawn(sync_delta_alerts.maybe_alert(
                        machine_id, agent_slug, source="per-turn",
                        new_files=_crossed[0], new_bytes=_crossed[1],
                        subtree_counts=_crossed[2]),
                          name="maybe_alert", owner="satellite_file_transfer")
            except (ImportError, ValueError, TypeError):
                logger.debug("sync-delta turn counter failed", exc_info=True)

        # All platform-side writes to this agent file serialize on the global
        # per-(agent, rel_path) lock (``landing.on_path``) — across sessions and
        # machines — so pull_through / push_back / this applier / the fan-out never
        # interleave a torn write. agent_slug is guaranteed non-empty past admission.
        # What lands is there with all that follows it (the base, the author, the
        # tombstone), and the other machines, the dashboard and the libraries hear
        # of it after the lock.
        from core.remote import machine_push_lane
        from services.remote import workspace_fanout
        try:
            async with (landing.on_path(agent_slug, rel_path) if road is None
                        else contextlib.nullcontext(road) as road,
                        _FleetSlot(self._fc_global_sem) as slot,
                        contextlib.AsyncExitStack() as pair_held):
                from storage.files import file_author_store

                if not await push.lands_as_itself(self, machine_id, agent_slug, rel_path):
                    # The file there may be another platform name's (two names that
                    # fold together): nothing lands, and a merge reads it. Asked
                    # under the path lock: two reports of a path keep their order.
                    logger.info("file_changed from %s: %s not applied, the machine may hold another "
                                "file under that name", machine_id[:8], rel_path)
                    push.report_came(machine_id, agent_slug, rel_path, frame.received, ends=False)
                    machine_push_lane.owe_settle(machine_id, agent_slug)
                    return
                if winner.report_is_older(
                        frame.received,
                        landing.push_landed_at(machine_id, agent_slug, rel_path)):
                    await self._older_report(machine_id, agent_dir, agent_slug, rel_path, msg, sec)
                    push.report_came(machine_id, agent_slug, rel_path, frame.received, ends=True)
                    return
                if action == "delete" and await self._delete_recorded(
                        machine_id, agent_dir, agent_slug, rel_path):
                    # The same delete again (a second session on the machine,
                    # the echo of a delete the platform made, a file already
                    # gone): the record keeps the time, the origin and the age
                    # it has, and nothing is sent on.
                    logger.info("file_changed from %s: the delete of %s/%s is already recorded",
                                machine_id[:8], agent_slug, rel_path)
                    return
                if action == "delete":
                    lands, seen = await self._delete_lands(
                        machine_id, agent_dir, agent_slug, rel_path, frame.received, slot)
                    if not lands:
                        push.report_came(machine_id, agent_slug, rel_path, frame.received, ends=True)
                        return
                    if not await self._take_pair(pair_held, machine_id, agent_slug, rel_path, frame.received,
                                                 slot, give_back):
                        await self._older_report(machine_id, agent_dir, agent_slug, rel_path, msg, sec)
                        push.report_came(machine_id, agent_slug, rel_path, frame.received, ends=True)
                        return
                    await self._keep_platform(road, machine_id, "deleted", keep.Room.DELETE, slot)
                    done = await road.remove(machine_id, agent_dir, origin="live-delete", seen=seen)
                    if done is landing.Removal.MOVED:
                        # Saved since it was judged: a copy the machine never had.
                        machine_push_lane.mark(machine_id, agent_slug, rel_path)
                    return
                if "content_b64" in msg and msg.get("hash") and \
                        not await asyncio.to_thread(_inline_matches, msg):
                    # The frame's hash becomes the merge base: an inline write
                    # applies only when it is the hash of the bytes it carries
                    # (checked under the lock, so writes keep their order). A
                    # file that changed between a machine's hash and its read
                    # is reported again at its next turn's end.
                    logger.warning("file_changed from %s: %s not applied, its bytes are not "
                                   "the ones its hash names", machine_id[:8], rel_path)
                    push.report_came(machine_id, agent_slug, rel_path, frame.received, ends=False)
                    return
                held, last = "", None
                judged: tuple[int, ...] | str | None = None
                verdict = winner.LANDS
                if msg.get("hash"):
                    # The platform copy this report is judged against, looked at
                    # before its hash: the write lands over nothing written after.
                    judged = await asyncio.to_thread(landing._copy_now, agent_slug, rel_path)
                    held, last = await self._both_hold(machine_id, agent_slug, agent_dir, rel_path, slot)
                    verdict = await self._write_lands(machine_id, agent_slug, rel_path, msg, held, last,
                                                      judged, frame.received)
                    if verdict not in (winner.LANDS, winner.CROSSED):
                        # The machine holds the platform's copy or the one the two last held.
                        push.report_came(machine_id, agent_slug, rel_path, frame.received, ends=True)
                        return
                # The platform's copy is not the one the two last held: changed, made
                # or deleted since (a delete there refused for this write).
                moved = not winner.machine_delete_removes(held or None, last)
                crossed = {**(reported_stat(msg) or {}), "hash": msg["hash"]} if verdict == winner.CROSSED else None
                if moved and push.waits_for_compare(
                        machine_id, agent_slug, rel_path, crossed=crossed,
                        copy=(judged[0], judged[1]) if held and isinstance(judged, tuple) else None):
                    return
                if not await self._take_pair(pair_held, machine_id, agent_slug, rel_path, frame.received,
                                             slot, give_back):
                    await self._older_report(machine_id, agent_dir, agent_slug, rel_path, msg, sec)
                    push.report_came(machine_id, agent_slug, rel_path, frame.received, ends=True)
                    return
                # Asked again under the pair's lock: the push it waited for may have
                # been refused meanwhile, and the path lock kept the platform's copy.
                if moved and push.waits_for_compare(machine_id, agent_slug, rel_path):
                    return
                writer = await landing.machines_person(machine_id, sec)
                # The copy that is about to go is in the recover bin first.
                if winner.overwrites_unseen(held, last):
                    # Clobber check: the platform copy changed since THIS machine's
                    # last-converged base → the satellite is overwriting an edit it
                    # never saw. The satellite wins (the live write applies), so the
                    # platform's prior bytes are the loser.
                    author = await run_db(file_author_store.get, agent_slug, rel_path)
                    # The clocks put the write after a copy it never held: the machine
                    # changed the file as that copy came, which is kept whoever saved it.
                    loser = winner.loser_to_keep(author, writer, False, based=last is not None,
                                                 personal=layout.is_personal(rel_path), missed_save=winner.REFUSED)
                    from core.remote.sync import told
                    copy = await self._keep_platform(
                        road, machine_id, loser.reason, keep.Room.NONE if loser.free_only else keep.Room.EVICT,
                        slot, notice=told.notice(told.REPLACED, loser.side, loser.notify, machine_id),
                        based=loser.based)
                    may_wait, writes_back = (await told.pairing(machine_id, agent_slug, rel_path)
                                             if not copy.may_replace else (False, False))
                    if may_wait:
                        # The bin could not keep it: neither version replaces the other.
                        logger.warning("file_changed from %s: %s/%s waits, the recover bin could not keep the "
                                    "platform's copy (%s)", machine_id[:8], agent_slug, rel_path, copy.kept.value)
                        told.wait(machine_id, agent_slug, rel_path, stat=reported_stat(msg),
                                  people=(author or "", writer or ""), kept=copy.kept.value,
                                  writes_back=writes_back, size=judged[0] if isinstance(judged, tuple) else 0,
                                  free_only=loser.free_only)
                        return

                if not await self._land_write(road, agent_dir, msg, machine_id, writer, slot=slot,
                                              replaces=judged):
                    # The write never landed (its pull failed, its path was
                    # refused, the frame had no body): the platform is as it
                    # was, so nothing is recorded, kept or sent on, and the
                    # next merge compares both copies, as a merge's own failed
                    # pull leaves them.
                    return
                # Given back before the fan-out lock: the two are never held together.
                await pair_held.aclose()

                # Fan out the applied change to every OTHER satellite of this
                # agent (isolation-filtered inside). The one store read a
                # personal path needs runs on the DB lane, never here.
                if workspace_fanout.fanout_targets(
                    agent_slug, rel_path, exclude_machine_id=machine_id,
                    shared_only=await workspace_fanout.shared_only_of(agent_slug, rel_path),
                ):
                    # The applied bytes for an inline write, the file's path for
                    # a pulled one (push_file streams per chunk, so memory stays
                    # O(chunk) even for a 1GB file).
                    source: bytes | Path | None
                    if "content_b64" in msg:
                        source = await asyncio.to_thread(
                            base64.b64decode, msg.get("content_b64") or "")
                    else:
                        source = await self._workspace_path_checked(agent_dir, rel_path)
                    if source is not None:
                        await road.fan_out(source, exclude_machine_id=machine_id)
        except Exception:
            logger.exception(
                "_apply_file_changed: failed for %s/%s", agent_slug, rel_path,
            )
            return


    async def _take_pair(self, pair_held: contextlib.AsyncExitStack, machine_id: str, agent_slug: str,
                         rel_path: str, received: int, slot: "_FleetSlot", give_back) -> bool:
        """The pair's lock for the landing of a report that was judged to land. A
        push or a settling of the path that holds it is told to stop (a push whose
        last frame has gone is waited for). A report that has to wait gives its
        machine slot back for good, so the reports behind one push never hold every
        slot, and the fleet's slot while it waits. False: a push landed meanwhile,
        and the report is older than it."""
        if push.pair_lock(machine_id, agent_slug, rel_path).locked():
            push.stop_for_report(machine_id, agent_slug, rel_path)
            give_back()
        async with slot.released():
            await pair_held.enter_async_context(push.pair(machine_id, agent_slug, rel_path, kind=push.APPLYING))
        return not winner.report_is_older(received, landing.push_landed_at(machine_id, agent_slug, rel_path))

    async def _both_hold(self, machine_id: str, agent_slug: str, agent_dir: Path, rel_path: str,
                         slot: "_FleetSlot | None" = None) -> tuple[str, str | None]:
        """The platform copy's hash (``""`` for none) and that of the copy the
        machine and the platform last held in common. The fleet's slot is given
        back for the hash: a large file is read for it."""
        from core.remote import remote_file_cache
        async with (slot.released() if slot is not None else contextlib.nullcontext()):
            held = await asyncio.to_thread(remote_file_cache._platform_digest, agent_slug, rel_path,
                                           agent_dir / rel_path)
        return held, await landing.last_held(machine_id, agent_slug, rel_path)

    async def _write_lands(self, machine_id: str, agent_slug: str, rel_path: str, msg: dict,
                           held: str, last: str | None, judged: tuple[int, ...] | str | None,
                           received: int) -> str:
        """What a reported write is to the platform's copy (``winner.live_write``), by
        the time the report names and the copy's as it was judged (``judged``), or for
        a deleted copy the delete's record (a hold is no delete). One that both sides
        hold is recorded as that. One that is the copy the two last held says
        nothing: a second session's scan or a start's listing can report it over a
        save made since."""
        named = reported_stat(msg)
        deleted_at = None
        if not held:
            from storage.files import file_tombstones_store
            from storage.pg import run_db
            row = await run_db(file_tombstones_store.get, agent_slug, rel_path)
            if row is not None and row["origin"] != file_tombstones_store.HOLD_ORIGIN:
                deleted_at = row["deleted_at_mtime"]
        verdict = winner.live_write(
            msg["hash"], held or None, last, machine_mtime=named["mtime_ns"] / 1e9 if named else None,
            platform_mtime=judged[1] / 1e9 if isinstance(judged, tuple) else 0.0,
            deleted_at=deleted_at, clock_offset=self.get_clock_offset(machine_id),
            removed_there=landing.removed_there(machine_id, agent_slug, rel_path))
        if verdict == winner.IN_STEP:
            await landing.note_in_step(machine_id, agent_slug, rel_path, msg["hash"], seen_at=received)
        elif verdict == winner.ECHO:
            logger.info("file_changed from %s: %s/%s is the copy the two last held, not applied over "
                        "the platform's newer one", machine_id[:8], agent_slug, rel_path)
        return verdict

    async def _keep_platform(self, road: landing.OnPath, machine_id: str, reason: str,
                             room: keep.Room, slot: "_FleetSlot", *, notice: dict | None = None,
                             based: bool | None = None) -> keep.Copy:
        """The platform's copy a machine's write or delete is about to take away,
        into the recover bin. Best effort: the machine's change goes on without
        it, with a line in the log."""
        async with slot.released():
            copy = await keep.keep_platform_copy(road.agent_slug, road.rel_path, reason, room=room,
                                                 held=road.kept, notice=notice, based=based)
        if not copy.safe:
            logger.warning("file_changed from %s: the platform's copy of %s/%s goes with none in the recover "
                           "bin (%s)", machine_id[:8], road.agent_slug, road.rel_path, copy.kept.value)
        return copy

    async def _delete_lands(self, machine_id: str, agent_dir: Path, agent_slug: str, rel_path: str,
                            received: int, slot: "_FleetSlot | None" = None,
                            ) -> tuple[bool, os.stat_result | None]:
        """Whether a reported delete removes the platform's copy: it is the one
        the machine last held, or none is there. A copy the machine never had
        stands, and goes to the machine again. What is no regular file is not the
        file the machine removed, and stands too. With it, that copy as it was
        judged."""
        from core.remote import machine_push_lane
        if winner.report_is_older(received, landing.push_landed_at(machine_id, agent_slug, rel_path)):
            return False, None
        agent = Path(agent_dir)
        try:
            seen = await asyncio.to_thread(safe_fs.lstat_beneath, agent.parent, f"{agent.name}/{rel_path}")
        except FileNotFoundError:
            return True, None
        except OSError as e:
            logger.info("file_changed from %s: the delete of %s/%s is not applied: %s",
                        machine_id[:8], agent_slug, rel_path, e)
            return False, None
        if not stat.S_ISREG(seen.st_mode):
            logger.info("file_changed from %s: the delete of %s/%s is not applied, no regular file is "
                        "there", machine_id[:8], agent_slug, rel_path)
            return False, None
        held, last = await self._both_hold(machine_id, agent_slug, agent_dir, rel_path, slot)
        if winner.machine_delete_removes(held or None, last):
            return True, seen
        logger.info("file_changed from %s: the delete of %s/%s is not applied, the platform's copy is "
                    "one the machine never had and goes there again", machine_id[:8], agent_slug, rel_path)
        machine_push_lane.mark(machine_id, agent_slug, rel_path)
        return False, None

    async def _older_report(self, machine_id: str, agent_dir: Path, agent_slug: str, rel_path: str,
                            msg: dict, sec=None) -> None:
        """A report made before the machine was given the platform's copy: the
        machine holds that copy, so nothing is applied. The bytes of a write that
        are neither copy were replaced on the machine by the push, and the frame
        may be the only place left that has them: they go to the recover bin,
        without making room there (one frame, up to each report of a reconnect),
        and their reader is told, as of any copy that loses."""
        logger.info("file_changed from %s: the report of %s/%s was made before the platform's copy "
                    "landed there, not applied", machine_id[:8], agent_slug, rel_path)
        if "content_b64" not in msg or not await asyncio.to_thread(_inline_matches, msg):
            return
        held, last = await self._both_hold(machine_id, agent_slug, agent_dir, rel_path)
        if msg["hash"] in (held, last):
            return
        from core.remote.sync import told
        content = await asyncio.to_thread(base64.b64decode, msg.get("content_b64") or "")
        writer = await landing.machines_person(machine_id, sec)
        copy = await keep.keep_bytes(agent_slug, rel_path, content, "conflict",
                                     notice=told.notice(told.REPLACED, "satellite", writer, machine_id),
                                     based=last is not None)
        if not copy.safe:
            logger.warning("file_changed from %s: the bytes of %s/%s it reported did not reach the recover "
                           "bin (%s)", machine_id[:8], agent_slug, rel_path, copy.kept.value)

    async def _workspace_path_checked(self, agent_dir, rel_path: str) -> Path | None:
        """The named path of a workspace file (post-apply) for streaming
        fan-out, never resolved: None when it is missing, not a regular
        file, or reached through a link at any component (checked beneath
        the agents root, nothing followed)."""
        def _check() -> Path | None:
            agent = Path(agent_dir)
            try:
                st = safe_fs.lstat_beneath(agent.parent, f"{agent.name}/{rel_path}")
                dest = path_confinement.join_under(agent, rel_path)
            except (ValueError, OSError):
                return None
            return dest if stat.S_ISREG(st.st_mode) else None
        return await asyncio.to_thread(_check)

    async def _delete_recorded(self, machine_id: str, agent_dir, agent_slug: str,
                               rel_path: str) -> bool:
        """Whether a reported delete is of a file the platform has no more, with a
        delete or a hold of it recorded (a folder gone with it counts): the record
        stands as it is, and the machine holds nothing of the path. The others were
        told when it was made. A file that came back is there, and its delete is one
        of its own."""
        from storage.files import file_tombstones_store
        from storage.pg import run_db
        agent = Path(agent_dir)
        name = await asyncio.to_thread(
            safe_fs.kind_beneath, agent.parent, f"{agent.name}/{rel_path}")
        if name.kind != "missing":
            return False
        row = await run_db(file_tombstones_store.get, agent_slug, rel_path)
        if row is None:
            return False
        await landing.clear_base(machine_id, agent_slug, rel_path)
        landing.note_removed_there(machine_id, agent_slug, rel_path, row["deleted_at_mtime"])
        return True

    async def _land_write(self, road: landing.OnPath, agent_dir, msg: dict, machine_id: str,
                          writer: str, *, slot: "_FleetSlot | None" = None,
                          replaces: tuple[int, ...] | str | None = None) -> bool:
        """The bytes of a reported write onto the platform, with what follows them.
        ``slot``: the caller's fleet slot, given back while a large file is
        pulled from the machine. ``replaces``: the platform copy the report was
        judged against. False when they did not land: a pull that failed, a path
        refused, a frame with no body or no stat, a platform copy written since.
        Each says so in the log."""
        from core.remote import file_sync as core_file_sync

        # Routing: an inline write carries the content key (possibly "" — a
        # ZERO-BYTE file is a real write, not an absence); a large-file
        # notification carries no content key but a size, and is pulled.
        # The machine's own size and time of the copy it wrote, which every
        # write report names: the next push there expects them.
        named = reported_stat(msg)
        if named is None:
            logger.warning("file_changed from %s: a write of %s names no size and time, not applied",
                           machine_id[:8], msg.get("path"))
            return False
        if "content_b64" in msg:
            if await road.write(machine_id, agent_dir, msg.get("content_b64") or "",
                                msg.get("hash") or "", writer=writer, replaces=replaces, stat=named):
                return True
            logger.info("file_changed from %s: %s not applied, the platform copy was saved since",
                        machine_id[:8], msg.get("path"))
            return False

        if msg.get("size", 0) > 0:
            # Large file — stream the body straight to disk (chunked pull),
            # never holding the whole file in memory, at the named path,
            # never resolved: the pull opens it by components and refuses a
            # link at any one.
            if not core_file_sync.is_canonical_rel_path(msg["path"]):
                logger.warning(
                    "file_changed pull traversal blocked: %s", msg["path"],
                )
                return False
            dest = path_confinement.join_under(agent_dir, msg["path"])
            async with (slot.released() if slot is not None else contextlib.nullcontext()):
                # The copy the report names is the one the next push there
                # expects: the machine is asked nothing before the pull. The
                # applier hands the bytes on itself, from the path it checks.
                ok = await road.pull(self, machine_id, dest, writer=writer,
                                     listed_hash=msg.get("hash"), stat=named, replaces=replaces,
                                     fans_out=False)
            if not ok:
                logger.warning(
                    "file_changed pull failed for %s", msg.get("path"),
                )
            return ok
        logger.warning("file_changed from %s: a write of %s carries no body and no size, not applied",
                       machine_id[:8], msg.get("path"))
        return False
