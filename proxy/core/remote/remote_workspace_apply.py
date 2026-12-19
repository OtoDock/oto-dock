"""Applying a workspace sync's plan: each action (push, pull, the two deletes),
the windowed run over them, the losers' capture and notice. ``RemoteWorkspaceSyncMixin``
keeps what decides the plan and has this mixin as its base.
"""

import asyncio
import logging
import os
import time
from collections import OrderedDict, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from core.remote.sync import keep, landing, push, winner
from services.infra import path_confinement

if TYPE_CHECKING:
    from core.remote.file_sync import FileEntry, MergePlan
    from core.remote.remote_host import RemoteLayerHost as _Host
else:
    _Host = object

logger = logging.getLogger("remote-layer")


# Initial-sync PULLS (satellite→platform) at or above this size are deferred to a
# background task so they don't block the CLI from starting.
# Only pulls defer — a deferred PUSH could clobber a concurrent agent edit, but a
# pull only refreshes the platform/dashboard view and never touches the agent's
# disk, so deferring it is clobber-free. Small pulls stay foreground (cheap, and
# keeps the dashboard immediately fresh).
_DEFER_PULL_MIN_BYTES = 4 * 1024 * 1024  # 4 MB
# A scrub's deletes are queued in a loop: every so many the writer gets its turn,
# and the loop waits while the connection holds more than a healthy reader takes
# in the slow-reader grace, or a large scrub would cut the machine it cleans.
_SCRUB_YIELD_FRAMES = 256
_SCRUB_HOLD_FRAMES = 5000

# A deleted file's copy on a machine that could not be captured, by (machine,
# agent, path), with the time (monotonic) it may be pulled again and how often
# it failed.
_CAPTURE_AGAIN_S = 3600.0
_CAPTURE_FAILED_MAX = 4096
_capture_failed: OrderedDict[tuple[str, str, str], tuple[float, int]] = OrderedDict()
# A delete's record with less left than this does not wait for the second try.
_RECORD_ENDS_SOON = timedelta(days=7)


def _partition_deferred_pulls(actions: list, remote_size: dict) -> tuple[list, list]:
    """Split merge actions into ``(foreground, deferred_pulls)`` for Part 2
    (Option A). A pull is deferred iff it is conflict-free (``capture_side is
    None``) AND the satellite copy is ``>= _DEFER_PULL_MIN_BYTES``; every other
    action — all pushes, deletes, scrubs, noops, conflict-capture pulls, and
    small pulls — stays foreground (run before the CLI starts)."""
    deferred = [
        a for a in actions
        if a.op == "pull" and a.capture_side is None
        and remote_size.get(a.rel_path, 0) >= _DEFER_PULL_MIN_BYTES
    ]
    if not deferred:
        return list(actions), []
    deferred_ids = {id(a) for a in deferred}
    foreground = [a for a in actions if id(a) not in deferred_ids]
    return foreground, deferred


@dataclass
class _SyncRun:
    """One merge past its inputs: the plan and the manifests' facts the
    actions read, the counters and the one window every action
    shares (the fields past ``satellite_user``: ``_sync_apply``'s)."""
    machine_id: str
    agent_slug: str
    agent_dir: Path
    progress_cb: Callable[[float, int], Awaitable[None]] | None
    plan: "MergePlan"
    local_entries: "list[FileEntry]"
    remote_size: dict[str, int]
    remote_stat: dict[str, dict]
    satellite_user: str
    # The place (``landing.receipt``) before which the machine was asked for its list.
    seen_at: int = 0
    # The deletes and holds recorded for the agent when the plan was made, by their time.
    deleted: dict[str, float] = field(default_factory=dict)
    remote_hash: dict[str, str] = field(default_factory=dict)
    base: dict[str, tuple[str, float]] = field(default_factory=dict)
    # The hashes of the platform's pushes that got no answer, by path.
    unlanded: dict[str, tuple[str, ...]] = field(default_factory=dict)
    local_mtime: dict[str, float] = field(init=False)
    local_size: dict[str, int] = field(init=False)
    still_there: list[str] = field(default_factory=list)
    # What the machine's absence removed here.
    removed_here: list[str] = field(default_factory=list)
    # The machine's copies this merge's deletes removed there.
    deleted_there: list[str] = field(default_factory=list)
    n: dict[str, int] = field(init=False)
    total: int = field(init=False)
    last_tick: dict[str, float] = field(init=False)
    partial: dict[str, float] = field(init=False)
    window: asyncio.Semaphore = field(init=False)

    def planned_stat(self, rp: str) -> tuple[int, float] | None:
        """The platform copy the plan saw, None when it saw none."""
        return (self.local_size[rp], self.local_mtime[rp]) if rp in self.local_size else None

    def listed_copy(self, rp: str) -> dict | None:
        """The machine's copy as it listed it, in a probe's shape."""
        return {"exists": True, **self.remote_stat[rp]} if rp in self.remote_stat else None

    def machine_size(self, rp: str) -> int | None:
        """The size the machine listed, None when it said none."""
        return self.remote_stat[rp]["size"] if rp in self.remote_stat else None

    def holds_ours(self, rp: str) -> bool:
        """The machine's copy is the platform's own (``winner.machine_holds_ours``)."""
        return winner.machine_holds_ours(self.remote_hash.get(rp), self.base.get(rp, (None, 0.0))[0],
                                         self.unlanded.get(rp, ()))


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def _as_planned(path: Path, planned: tuple[int, float] | None) -> tuple[int, ...] | str | None:
    """The platform copy as a pull's ``replaces`` names it, when it is the one
    the plan saw (``_SyncRun.planned_stat``). None when a save landed after the
    manifest: the plan judged other bytes, so a pull over them would lose them
    with no capture. Both copies stay as they are and the next merge's rule
    sees both. A pull handed this look lands over nothing written after it.
    The plan saw a size and a time alone (the manifest carries no more)."""
    from core.remote.satellite_file_verbs import ABSENT, seen_copy
    st = _lstat(path)
    if (None if st is None else (st.st_size, st.st_mtime)) != planned:
        return None
    return ABSENT if st is None else seen_copy(st)


class RemoteWorkspaceApplyMixin(_Host):
    async def _apply_scrubs(self, run) -> None:
        from core.remote.sync.policy import library_mirror_source

        # A file somebody left in a read-only library folder is kept first, as a
        # change of the library's own file is. Nothing else a scrub removes is.
        await asyncio.gather(*(
            self._keep_extra(run, rp) for rp in run.plan.to_scrub
            if library_mirror_source(rp) is not None and not run.holds_ours(rp)))
        for n, rp in enumerate(run.plan.to_scrub, 1):
            if n % _SCRUB_YIELD_FRAMES == 0:
                await self._scrub_room(run.machine_id)
            # A push of the path there now: the next merge scrubs it.
            if await push.send_delete(self._cm, run.machine_id, run.agent_slug, rp, door=push.SCRUB,
                                      pair_wait=0) is push.Outcome.SENT:
                run.n["scrub"] += 1

    async def _keep_extra(self, run: _SyncRun, rp: str) -> None:
        """The machine's file goes to the recover bin before its scrub. Best
        effort, and it takes no other entry's place: the scrub goes on."""
        async with run.window:
            copy = await keep.keep_machine_copy(
                self._cm, run.machine_id, run.agent_slug, rp, "deleted",
                size=run.machine_size(rp), room=keep.Room.NONE, listed_hash=run.remote_hash.get(rp) or "")
        if copy.entry is not None:
            run.n["capture"] += 1
        elif not copy.safe:
            logger.warning("scrub: %s/%s is removed from %s with no copy in the recover bin (%s)",
                           run.agent_slug, rp, run.machine_id[:8], copy.kept.value)

    async def _scrub_room(self, machine_id: str) -> None:
        """Until the machine's queue is short again, or that connection is gone."""
        await asyncio.sleep(0)
        conn = self._cm.get_connection(machine_id)
        while (conn is not None and conn.queued_frames > _SCRUB_HOLD_FRAMES  # noqa: ASYNC110  # nothing signals a queue's length in frames
               and self._cm.get_connection(machine_id) is conn):
            await asyncio.sleep(0.05)

    async def _sync_apply(self, run: _SyncRun) -> list:
        """The plan's foreground actions through the window, the scrubs and the
        notices; the deferred pulls, for the caller to kick once the sync lock
        is released."""
        import asyncio as _asyncio

        # Defer large, conflict-free PULLS to a background
        # task so the CLI starts without waiting for satellite-side bulk content
        # (e.g. a big media file the satellite holds). Pulls never touch the
        # agent's disk → safe to defer. Everything else — ALL pushes, deletes,
        # scrubs, noops, conflict-capture pulls, and small pulls — stays
        # foreground (awaited before start_session).
        foreground_actions, deferred_pulls = _partition_deferred_pulls(
            run.plan.actions, run.remote_size,
        )

        run.local_mtime = {e.path: e.mtime for e in run.local_entries}
        run.local_size = {e.path: e.size for e in run.local_entries}
        run.n = {"push": 0, "pull": 0, "delete": 0, "scrub": 0, "capture": 0,
                 "stale": 0, "wait": 0, "done": 0}

        # W2 (sync-performance): throttled progress ticks → progress_cb
        # (the warmup wires it to the dashboard install bar; background
        # sweeps pass None). Always fire the FINAL tick so the bar lands
        # on 100% even under throttle.
        run.total = len(foreground_actions)
        run.last_tick = {"t": 0.0}
        # The share of each push still on its way: a large file moves
        # the row by its bytes, not only when it lands.
        run.partial = {}

        # W1 (sync-performance): WINDOWED PIPELINING. The satellite applies
        # frames serially on its event loop either way — but awaiting each
        # per-file ack before SENDING the next serialized the WIRE, so a
        # 1,500-file first sync cost RTT × N (the 25-minute first-turn
        # report). A bounded window keeps the wire full while preserving
        # every correctness property: per-path ordering rides the global
        # path lock INSIDE _apply, failures still log-and-continue (same
        # as the old loop), and counters/lists only mutate on the loop
        # thread. Big chunked pushes may interleave with small files —
        # the writer lanes already order control frames ahead.
        run.window = _asyncio.Semaphore(8)

        await _asyncio.gather(
            *(self._sync_apply_windowed(run, a) for a in foreground_actions)
        )
        await self._sync_progress_tick(run, final=True)

        # Isolation scrubs (another user's data / agent-scope creds that leaked
        # onto the satellite) — delete there, never captured, never base-tracked.
        await self._apply_scrubs(run)

        logger.info(
            "Initial workspace sync for %s: pushed=%d pulled=%d deleted=%d "
            "scrubbed=%d captured=%d stale=%d waiting=%d",
            run.agent_slug, run.n["push"], run.n["pull"], run.n["delete"],
            run.n["scrub"], run.n["capture"], run.n["stale"], run.n["wait"],
        )

        from core.remote.sync import told
        if run.still_there:
            await told.tell_still_there(run.machine_id, run.agent_slug, run.still_there)
        if run.removed_here:
            self._note_lost_folders(run)
        await told.tell_lost_folders(run.machine_id, run.agent_slug)
        return deferred_pulls

    async def _sync_progress_tick(self, run: _SyncRun, final: bool = False) -> None:
        """A throttled tick to the run's progress_cb; a final tick always fires."""
        import time as _time_mod

        if run.progress_cb is None or run.total == 0:
            return
        now = _time_mod.monotonic()
        if not final and now - run.last_tick["t"] < 0.5:
            return
        run.last_tick["t"] = now
        try:
            done = run.n["done"] + (0.0 if final else sum(run.partial.values()))
            await run.progress_cb(done, run.total)
        except Exception:  # noqa: BLE001  # a caller's progress callback must not fail the sync
            logger.debug("sync progress_cb failed", exc_info=True)

    async def _sync_capture_loser(self, run: _SyncRun, action, held: keep.Held) -> keep.Copy | None:
        """Copy the LOSING side's current bytes to the recover-bin, ``held`` until
        they are replaced, with the notice its reader is owed. A copy with no
        common one known takes free room only. Best-effort — the op proceeds
        regardless."""
        from core.remote.sync import told
        if action.capture_side not in ("satellite", "platform"):
            return None
        notice = (told.notice(told.REPLACED, action.capture_side, action.notify_user, run.machine_id)
                  if action.capture_told and action.capture_reason == "conflict" else None)
        room = keep.Room.NONE if action.capture_free_only else keep.Room.EVICT
        if action.capture_side == "satellite":
            return await keep.keep_machine_copy(
                self._cm, run.machine_id, run.agent_slug, action.rel_path, action.capture_reason,
                size=run.machine_size(action.rel_path), room=room, held=held,
                listed_hash=run.remote_hash.get(action.rel_path) or "", notice=notice,
                based=action.capture_based)
        return await keep.keep_platform_copy(run.agent_slug, action.rel_path, action.capture_reason,
                                             room=room, held=held, notice=notice, based=action.capture_based)

    async def _moved_since_listed(self, run: _SyncRun, rp: str) -> bool:
        """The machine's copy is not the one its list named any more (an agent
        writing it): it is not pulled to be kept, and a push would be refused."""
        from core.remote import remote_file_cache
        from services.path_policy_v2 import PathRef
        listed = run.listed_copy(rp)
        if listed is None:
            return False
        now = await remote_file_cache._probe_stat(
            self._cm, run.machine_id, PathRef("agent_tree", rp), agent_slug=run.agent_slug)
        return now is not None and not remote_file_cache._same_machine_copy(listed, now)

    async def _sync_waits(self, run: _SyncRun, action, copy: keep.Copy | None) -> bool:
        """The version that would lose stays where it is when the bin could not keep
        it, and so does the other: the path waits (``told.wait``). True then."""
        if copy is None or copy.may_replace or not action.capture_told:
            return False
        from core.remote.sync import told
        from storage.files import file_author_store
        from storage.pg import run_db
        may_wait, writes_back = await told.pairing(run.machine_id, run.agent_slug, action.rel_path)
        if not may_wait:
            return False
        author = await run_db(file_author_store.get, run.agent_slug, action.rel_path)
        size = (run.machine_size(action.rel_path) if action.capture_side == "satellite"
                else run.local_size.get(action.rel_path)) or 0
        told.wait(run.machine_id, run.agent_slug, action.rel_path, stat=run.listed_copy(action.rel_path),
                  people=(author or "", run.satellite_user or ""), kept=copy.kept.value, writes_back=writes_back,
                  size=size, free_only=action.capture_free_only)
        run.n["wait"] += 1
        logger.info("%s of %s waits on %s: the recover bin could not keep the version that would go (%s)",
                    action.op.capitalize(), action.rel_path, run.machine_id[:8], copy.kept.value)
        return True

    async def _end_settled_waits(self, machine_id: str, agent_slug: str, run: "_SyncRun | None", facts: dict,
                                 in_scope) -> None:
        """The waits of this merge's scope (``in_scope``) that it left the same on
        both sides, or gone from both, end (``told.end_waits``). A path it did not
        act on is judged by the lists it read (``facts``). Gone from both is read
        only from a list that could have named the file: a folder the computer
        could not read, or whose disk is away, names nothing."""
        from core.remote import remote_file_cache
        from core.remote.sync import merge, told
        waiting = [rp for rp in told.waiting(machine_id, agent_slug) if in_scope(rp)]
        if not waiting:
            return
        actions = {a.rel_path: a for a in run.plan.actions} if run is not None else {}
        listed, platform, names = facts.get("listed") or {}, facts.get("platform") or {}, facts["names"]
        unread, folds = tuple(facts.get("unread") or ()), bool(facts.get("folds"))
        settled = []
        for rp in waiting:
            gone = rp not in names and not merge.under_folders(rp, unread, folds=folds)
            action = actions.get(rp)
            if action is None:
                if (platform.get(rp) and platform.get(rp) == listed.get(rp)) or gone:
                    settled.append(rp)
                continue
            if run is None:
                continue
            here = await asyncio.to_thread(remote_file_cache._platform_digest, agent_slug, rp, run.agent_dir / rp)
            if action.op == "delete_satellite":
                done = not here and rp in run.deleted_there
            elif not here:
                done = gone and action.op in ("delete_platform", "noop")
            else:
                done = here == action.base_hash and await landing.last_held(
                    run.machine_id, run.agent_slug, rp) == here
            if done:
                settled.append(rp)
        told.end_waits(machine_id, agent_slug, settled)

    def _sync_replaced(self, run: _SyncRun, action, copy: keep.Copy | None) -> None:
        """The loser was replaced: its copy counts. Its owner is told by the
        notice its entry owes (``told.tell_owed``)."""
        if copy is not None and copy.entry is not None:
            run.n["capture"] += 1

    async def _sync_apply_action(self, run: _SyncRun, action) -> None:
        """One action under the global path lock (serialized against the live
        write-back path and other warmups on the same file, cross-machine). What
        lands on the platform tree, a pull or a delete_platform, is told after the
        lock (``landing.on_path``); a push and a delete_satellite change nothing there."""
        rp = action.rel_path
        async with landing.on_path(run.agent_slug, rp) as road:
            if action.op == "push":
                await self._sync_push(run, action, rp)
            elif action.op == "pull":
                await self._sync_pull(run, action, rp, road)
            elif action.op == "delete_satellite":
                await self._sync_delete_satellite(run, action, rp)
            elif action.op == "delete_platform":
                await self._sync_delete_platform(run, action, rp, road)
            elif action.op == "noop":
                await self._sync_noop(run, action, rp)

    async def _sync_push(self, run: _SyncRun, action, rp: str) -> None:
        """The push op. The platform's copy is opened under the pair's lock beneath
        the agent's folder with no link followed, and pushed from that descriptor,
        pinned to the hash the merge planned on (the base it records): bytes
        changed since the manifest fail the push, and the failure drops the
        cached hash of the path. Whatever stands at the name now that is no
        regular file is nothing to push, and the next merge reads it again. A
        push of the path to the machine already under way is waited for a while,
        then the path is left to it and to the next merge."""
        from core.remote import file_sync, remote_file_cache, remote_file_flow
        from services.path_policy_v2 import PathRef

        async def _bytes(sent: int, total: int, _rp=rp) -> None:
            run.partial[_rp] = sent / max(total, 1)
            await self._sync_progress_tick(run)

        # With the link down the probe after a failure gets no answer, and what
        # the manifest listed is the baseline that tells a later edit there.
        listed = run.listed_copy(rp)
        if action.capture_side == "satellite" and await self._moved_since_listed(run, rp):
            logger.info("Push of %s left to the next merge: the copy on %s changed since its list", rp,
                        run.machine_id[:8])
            remote_file_flow.note_merge_left_one(run.machine_id, run.agent_slug, rp)
            return
        async with keep.Held() as held:
            captured = await self._sync_capture_loser(run, action, held)
            if await self._sync_waits(run, action, captured):
                return
            # From the push's first frame on, the machine's copy may be replaced:
            # the kept copy is taken back on a proof alone that it stands (nothing
            # sent, a stale refusal, or the probe that finds it as listed). A
            # cancel or a raise keeps it.
            stands = False
            try:
                # It expects the copy the manifest listed (its stat and its hash),
                # or none there for a path the machine did not list.
                listed_hash = run.remote_hash.get(rp)
                pushed = await push.push_platform_copy(
                    self._cm, run.machine_id, run.agent_slug, rp, door=push.MERGE,
                    planned_hash=action.base_hash or None,
                    expect=run.remote_stat.get(rp, {}), also=(listed_hash,) if listed_hash else (),
                    gate_size=run.local_size.get(rp, 0),
                    pair_wait=push.PAIR_WAIT_S, fallback=listed or {"exists": False}, progress=_bytes)
                if pushed.outcome is push.Outcome.GONE:
                    stands = True
                    logger.info("Push of %s left out during initial sync: no regular file at the name", rp)
                    return
                if pushed.outcome in (push.Outcome.UNHOLDABLE, push.Outcome.UNMOUNTED):
                    # The machine cannot hold its name, or its folder there is not
                    # mounted (left for the merge after it is back): nothing was written.
                    stands = True
                    return
                if pushed.outcome in (push.Outcome.BUSY, push.Outcome.STOPPED):
                    # Nothing was written there: another push holds the path, or a
                    # report of it stopped this one.
                    stands = True
                    logger.info("Push of %s left to the next merge on %s (%s)", rp, run.machine_id[:8],
                                pushed.outcome.value)
                    remote_file_flow.note_merge_left_one(run.machine_id, run.agent_slug, rp)
                    return
                if pushed.outcome is push.Outcome.STALE:
                    # Nothing replaced, the hash kept: the platform copy is as the
                    # manifest saw it, the machine's too (so the capture is taken back).
                    stands = True
                    run.n["stale"] += 1
                    logger.info(
                        "Push of %s held: the file %s on the machine; the next merge "
                        "compares both copies", rp,
                        "changed since the manifest" if pushed.stale.get("reason") == "changed"
                        else "is being written",
                    )
                    return
                if pushed.outcome is not push.Outcome.LANDED:
                    # A push pinned to a stale cached hash fails at every sync until
                    # the next merge hashes it again. The merge finishes all the same:
                    # the mark tells a read the machine still lacks this.
                    file_sync.HASHES.forget(run.agent_dir / rp)
                    logger.warning("Push failed during initial sync: %s", rp)
                    # Left: what it expected may be the machine's changed copy,
                    # which only the copy kept here let it replace. The next
                    # push compares first.
                    remote_file_flow.note_merge_left_one(run.machine_id, run.agent_slug, rp)
                    if captured is not None and captured.entry is not None:
                        # The machine's copy may be replaced all the same. Only one
                        # that is still there as it was listed is not.
                        now = await remote_file_cache._probe_stat(
                            self._cm, run.machine_id, PathRef("agent_tree", rp), agent_slug=run.agent_slug)
                        if listed is None or now is None or not remote_file_cache._same_machine_copy(listed, now):
                            held.gone()
                            self._sync_replaced(run, action, captured)
                        else:
                            stands = True
                    return
                held.gone()
                self._sync_replaced(run, action, captured)
            finally:
                if not stands:
                    held.gone()
        run.n["push"] += 1
        # A delete since: its record stands, and takes the machine's copy at
        # its next merge.
        if action.drop_tombstone:
            await landing.end_record(run.agent_slug, rp, run.deleted.get(rp))

    async def _sync_pull(self, run: _SyncRun, action, rp: str, road: landing.OnPath) -> None:
        """The pull op."""
        import asyncio as _asyncio

        from core.remote import file_sync, remote_file_flow

        # The named path, never resolved: the pull opens it
        # by components and refuses a link at any one.
        if not file_sync.is_canonical_rel_path(rp):
            logger.warning("initial-sync pull traversal blocked: %s", rp)
            return
        dest = path_confinement.join_under(run.agent_dir, rp)
        judged = await _asyncio.to_thread(_as_planned, dest, run.planned_stat(rp))
        if judged is None:
            logger.info("Pull of %s left to the next merge: the platform copy moved", rp)
            remote_file_flow.note_merge_left_one(run.machine_id, run.agent_slug, rp)
            return
        # The pair's lock from the look at the machine to the landing: no push of
        # the path crosses the pull. One under way is waited for a while.
        async with push.pair(run.machine_id, run.agent_slug, rp, wait=push.PAIR_WAIT_S,
                             kind=push.PULLING) as held:
            if held is None:
                logger.info("Pull of %s left to the push of it under way on %s", rp, run.machine_id[:8])
                remote_file_flow.note_merge_left_one(run.machine_id, run.agent_slug, rp)
                return
            captured = await self._sync_capture_loser(run, action, road.kept)
            if await self._sync_waits(run, action, captured):
                return
            if await road.pull(
                    self._cm, run.machine_id, dest, writer=run.satellite_user, listed_hash=action.base_hash,
                    stat=run.listed_copy(rp), keep_mtime=action.keep_mtime, replaces=judged):
                run.n["pull"] += 1
                self._sync_replaced(run, action, captured)
            else:
                # Left: the machine's copy was not compared, and the next push
                # compares first.
                logger.warning("Pull failed during initial sync: %s", rp)
                remote_file_flow.note_merge_left_one(run.machine_id, run.agent_slug, rp)

    async def _run_deferred_pulls(
        self, machine_id: str, agent_slug: str, actions: list, satellite_user: str,
        planned: dict[str, tuple[int, float] | None], listed: dict[str, dict | None],
    ) -> None:
        """Background runner for large conflict-free PULLS deferred off the warmup
        path (Part 2, Option A). Mirrors the foreground pull branch of
        ``_sync_pull`` MINUS capture/notify (deferred pulls are
        ``capture_side is None`` by construction): per file, under the global
        per-(agent, rel_path) lock, stream the satellite's bytes to the platform
        agent dir, with all that follows (``landing.OnPath.pull``). Best-effort —
        a failure (incl. a WS drop →
        ``pull_file_to_path`` returns False) is logged and reconciles at the next
        warmup / reconnect-sync. Does NOT hold the per-(machine, agent) warmup lock,
        so a back-to-back session's warmup isn't blocked behind it. ``planned``:
        each path's platform copy as the plan saw it (``_as_planned``); a
        large pull runs long after the manifest. ``listed``: the machine's, as it
        listed it."""
        import asyncio as _asyncio

        import config as _cfg
        from core.remote import file_sync, remote_file_flow

        try:
            agent_dir = _cfg.get_agent_dir(agent_slug)
        except ValueError:
            logger.warning("deferred pulls skipped: %r names no agent folder", agent_slug)
            return
        pulled = 0
        for action in actions:
            rp = action.rel_path
            try:
                async with landing.on_path(agent_slug, rp) as road:
                    # The named path, never resolved: the pull opens it by
                    # components and refuses a link at any one.
                    if not file_sync.is_canonical_rel_path(rp):
                        logger.warning("deferred-sync pull traversal blocked: %s", rp)
                        continue
                    dest = path_confinement.join_under(agent_dir, rp)
                    judged = await _asyncio.to_thread(_as_planned, dest, planned.get(rp))
                    if judged is None:
                        logger.info("Pull of %s left to the next merge: the platform copy moved", rp)
                        remote_file_flow.note_merge_left_one(machine_id, agent_slug, rp)
                        continue
                    async with push.pair(machine_id, agent_slug, rp, wait=push.PAIR_WAIT_S,
                                         kind=push.PULLING) as held:
                        if held is None:
                            logger.info("Pull of %s left to the push of it under way on %s",
                                        rp, machine_id[:8])
                            remote_file_flow.note_merge_left_one(machine_id, agent_slug, rp)
                            continue
                        if not await road.pull(
                                self._cm, machine_id, dest, writer=satellite_user,
                                listed_hash=action.base_hash, stat=listed.get(rp),
                                keep_mtime=action.keep_mtime, replaces=judged):
                            logger.warning(
                                "deferred-sync pull failed for %s/%s", agent_slug, rp,
                            )
                            remote_file_flow.note_merge_left_one(machine_id, agent_slug, rp)
                            continue
                    pulled += 1
            except Exception:
                logger.exception(
                    "deferred-sync pull errored for %s/%s", agent_slug, rp,
                )
                remote_file_flow.note_merge_left_one(machine_id, agent_slug, rp)
        if pulled:
            logger.info(
                "Deferred workspace sync for %s: pulled %d large file(s) in background",
                agent_slug, pulled,
            )

    async def _sync_delete_satellite(self, run: _SyncRun, action, rp: str) -> None:
        """The delete_satellite op. The machine's copy goes when nothing is lost
        with it: it is in the recover bin, or it is the copy the two sides last
        held and somebody asked for the delete. It is the one the machine listed
        then, asked right before the frame: one changed since is left to the next
        merge."""
        import asyncio as _asyncio

        from core.remote import remote_file_cache

        # A delete nobody asked for (the end-of-turn scan inferred it, or the
        # sweep aged the file out): its copy takes no other's place in the bin.
        from core.remote.sync import told
        from services.path_policy_v2 import PathRef
        from storage.files import file_tombstones_store
        tomb = await _asyncio.to_thread(file_tombstones_store.get, run.agent_slug, rp)
        unasked = (tomb or {}).get("origin") in file_tombstones_store.UNASKED_ORIGINS
        # A copy that is no copy of the platform's is a version made there: once it
        # stands in the bin, its reader is told why, and it is marked as a version
        # that lost. The platform's own copy is the person's delete: no mark.
        ours = run.holds_ours(rp)
        notice = None if ours else told.notice(told.REMOVED, "satellite", run.satellite_user, run.machine_id)
        async with keep.Held() as held:
            copy = await self._keep_before_delete(run, rp, keep.Room.NONE if unasked else keep.Room.EVICT, held,
                                                  notice=notice, based=None if ours else rp in run.base)
            listed = run.listed_copy(rp)
            now = await remote_file_cache._probe_stat(
                self._cm, run.machine_id, PathRef("agent_tree", rp), agent_slug=run.agent_slug)
            if now is None or now.get("exists"):
                if listed is None or now is None or not remote_file_cache._same_machine_copy(listed, now):
                    logger.info("delete-sync: %s/%s is left to the next merge, the copy on %s is not the "
                                "one it listed", run.agent_slug, rp, run.machine_id[:8])
                    return
                if winner.machine_copy_stays(copy.safe, not unasked, run.holds_ours(rp)):
                    await self._delete_stays(run, rp, copy, tomb)
                    return
                # It expects the copy the bin kept, else (asked, the platform's own
                # copy) the copy the two last held: any other copy there stays.
                listed_hash = run.remote_hash.get(rp)
                kept_hash = (copy.entry or {}).get("file_hash") or (listed_hash if copy.safe else None)
                try:
                    sent = await push.send_delete(self._cm, run.machine_id, run.agent_slug, rp, door=push.MERGE,
                                                  pair_wait=push.PAIR_WAIT_S, stat=run.remote_stat.get(rp),
                                                  also=(kept_hash,) if kept_hash else ())
                except asyncio.CancelledError:
                    held.gone()             # the frame may be out: the copy stays
                    raise
                if sent is not push.Outcome.GONE:
                    if sent in (push.Outcome.CUT, push.Outcome.FAILED):
                        # The frame may be out (a send that raised included): the copy
                        # stays, the base waits for the next merge.
                        held.gone()
                    logger.info("delete-sync: %s/%s on %s is left to the next merge (%s)",
                                run.agent_slug, rp, run.machine_id[:8], sent.value)
                    return
                run.n["delete"] += 1
            # Sent, or gone there since: what was pulled may be the only copy.
            run.deleted_there.append(rp)
            held.gone()
            run.n["capture"] += copy.entry is not None
            # Before the kept copies are settled: a cancel there leaves no base
            # of a copy the machine no longer has.
            if action.clear_base:
                await landing.clear_base(run.machine_id, run.agent_slug, rp)

    async def _keep_before_delete(self, run: _SyncRun, rp: str, room: keep.Room,
                                  held: keep.Held, *, notice: dict | None = None,
                                  based: bool | None = None) -> keep.Copy:
        """The machine's copy into the recover bin. One that did not come, or that
        the bin did not take, is pulled again after ``_CAPTURE_AGAIN_S``."""
        key = (run.machine_id, run.agent_slug, rp)
        again, tries = _capture_failed.get(key, (0.0, 0))
        if tries and time.monotonic() < again:
            return keep.Copy(keep.Kept.FAILED)
        copy = await keep.keep_machine_copy(
            self._cm, run.machine_id, run.agent_slug, rp, "deleted",
            size=run.machine_size(rp), room=room, held=held, listed_hash=run.remote_hash.get(rp) or "",
            notice=notice, based=based)
        _capture_failed.pop(key, None)
        if copy.kept is keep.Kept.FAILED:
            _capture_failed[key] = (time.monotonic() + _CAPTURE_AGAIN_S, tries + 1)
            while len(_capture_failed) > _CAPTURE_FAILED_MAX:
                _capture_failed.popitem(last=False)
        return copy

    async def _delete_stays(self, run: _SyncRun, rp: str, copy: keep.Copy, tomb: dict | None) -> None:
        """The machine's copy is the only one, so it stays. A delete somebody
        asked for does not end while a merge leaves it, or the file would come
        back by itself. They are told once, and of a copy that failed to come
        only when it failed twice: the next try may take it. The record's renewal
        is what says they were told, so it is written once the notice went out."""
        import asyncio as _asyncio

        from storage.files import file_tombstones_store

        logger.warning("delete-sync: %s/%s stays on %s: its copy did not reach the Recover bin (%s)",
                       run.agent_slug, rp, run.machine_id[:8], copy.kept.value)
        if tomb is None or tomb["origin"] in file_tombstones_store.UNASKED_ORIGINS:
            return
        left = datetime.fromisoformat(tomb["expires_at"]) - datetime.now(UTC)
        _again, tries = _capture_failed.get((run.machine_id, run.agent_slug, rp), (0.0, 0))
        if copy.kept is keep.Kept.FAILED and tries < 2 and left > _RECORD_ENDS_SOON:
            return
        if await _asyncio.to_thread(file_tombstones_store.untold, run.agent_slug, rp):
            run.still_there.append(rp)
        else:
            await _asyncio.to_thread(file_tombstones_store.keep, run.agent_slug, rp)

    async def _sync_delete_platform(self, run: _SyncRun, action, rp: str, road: landing.OnPath) -> None:
        """The delete_platform op: the satellite DELETED a file it had converged on,
        out-of-turn, with its tree still alive (delete-attribution). The platform
        bytes go to the recover-bin (7-day undo) FIRST (a copy the bin cannot keep
        is not deleted), then the platform copy goes, tombstoned so OTHER idle
        satellites drop it too (``landing.OnPath.remove``). A link at the name, a
        link above it or a directory at it refuses, and a refused delete claims
        nothing: no tombstone, the author kept, no fan-out, no dashboard refresh."""
        import asyncio as _asyncio

        from core.remote import file_sync, remote_file_flow

        if not file_sync.is_canonical_rel_path(rp):
            logger.warning("delete_platform traversal blocked: %s", rp)
            return
        # A save since the manifest is a copy the machine never had: looked
        # for before the capture and once more right before the removal.
        seen = await _asyncio.to_thread(_lstat, path_confinement.join_under(run.agent_dir, rp))
        planned = run.planned_stat(rp)
        copy, done = None, landing.Removal.MOVED
        if (None if seen is None else (seen.st_size, seen.st_mtime)) == planned:
            copy = await keep.keep_platform_copy(
                run.agent_slug, rp, action.capture_reason, room=keep.Room.DELETE, held=road.kept)
            if not copy.safe:
                await self._sync_removal_refused(run, rp, copy)
                return
            done = await road.remove(run.machine_id, run.agent_dir, origin="satellite-idle-delete", seen=seen)
        if done is landing.Removal.REMOVED:
            run.n["delete"] += 1
            run.n["capture"] += copy is not None and copy.entry is not None
            run.removed_here.append(rp)
            return
        if done is landing.Removal.MOVED:
            logger.info("Removal of %s left to the next merge: the platform copy moved", rp)
            remote_file_flow.note_merge_left_one(run.machine_id, run.agent_slug, rp)

    async def _sync_removal_refused(self, run: _SyncRun, rp: str, copy: keep.Copy) -> None:
        """The platform's copy would be gone with none in the recover bin, and
        nobody asked for the delete: it stays. The machine no longer holds the
        base, and gets the file again."""

        from core.remote.sync.merge import FileAction

        logger.warning("Removal of %s/%s, gone from %s, left out: its copy did not reach the Recover bin (%s). "
                       "The file goes back there", run.agent_slug, rp, run.machine_id[:8], copy.kept.value)
        await landing.clear_base(run.machine_id, run.agent_slug, rp)
        held = run.base.get(rp)
        await self._sync_push(
            run, FileAction(rp, "push", base_hash=held[0] if held else None), rp)

    async def _sync_noop(self, run: _SyncRun, action, rp: str) -> None:
        """The noop op: the base and tombstone bookkeeping only."""
        import asyncio as _asyncio


        # The manifests are older than this action: a file deleted since has a
        # record of its own and no base, and one written since (a machine's own
        # report landed) has the base its writer recorded.
        if action.base_hash and await _asyncio.to_thread(
                _as_planned, run.agent_dir / rp, run.planned_stat(rp)) is not None:
            await landing.record_base(run.machine_id, run.agent_slug, rp, action.base_hash,
                                      run.local_mtime.get(rp, 0.0), seen_at=run.seen_at)
        if action.clear_base:
            await landing.clear_base(run.machine_id, run.agent_slug, rp)
        if action.drop_tombstone:
            await landing.end_record(run.agent_slug, rp, run.deleted.get(rp))

    async def _sync_apply_windowed(self, run: _SyncRun, action) -> None:
        """One action inside the run's window; a failure logs, the tick counts it."""
        async with run.window:
            try:
                await self._sync_apply_action(run, action)
            except Exception:
                logger.exception(
                    "initial-sync action failed for %s/%s",
                    run.agent_slug, action.rel_path,
                )
            finally:
                # The push's share leaves as its file counts done, so
                # the row never steps back.
                run.partial.pop(action.rel_path, None)
                run.n["done"] += 1
                await self._sync_progress_tick(run)

    def _note_lost_folders(self, run: _SyncRun) -> None:
        """Files the machine's absence removed here, in the shape of a lost folder
        (``winner.looks_like_a_lost_folder``): the agent's managers are told once
        for the folder, the owner for a personal one. The row opens the Recover
        bin, which holds every one of them. A notice that waited says the sum of
        what each merge removed, each in the bin for up to seven days from its removal."""
        lost: dict[str, int] = defaultdict(int)
        for rp in run.removed_here:
            lost[winner.scope_of(rp)] += 1
        for scope, count in lost.items():
            tracked = [p for p in run.base if winner.scope_of(p) == scope]
            left = sum(1 for p in tracked if p in run.remote_hash)
            if winner.looks_like_a_lost_folder(count, len(tracked), left):
                from core.remote.sync import told
                told.owe_lost_folder(run.machine_id, run.agent_slug, scope, count)
