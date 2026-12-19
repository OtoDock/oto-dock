"""``file_updated`` frames: calls coalesced per agent in a short window, then one
audience read per batch and a frame per path to each permitted user's sockets."""

import asyncio
import logging
from dataclasses import dataclass, field

from auth.providers import acting_role_of
from core import background
from services.notifications.audience import resolve_targets
from services.notifications.connections import ConnectionInfo, _user_connections
from services.notifications.notify_queues import _safe_put
from storage.pg import run_db
from ws import wire_events as wire

logger = logging.getLogger("otodock.notifications")


_FILE_UPDATED_WINDOW_S = 0.25


_FILE_UPDATED_MAX_FRAMES = 64


@dataclass
class _FileBatch:
    """One agent's pending ``file_updated`` calls: per path, the merged
    source (``disk`` when any call said so), the OR of the pin flags and the
    users every call excluded (the intersection: an agent's write must
    reach the person who saved the same file)."""
    paths: dict[str, dict] = field(default_factory=dict)
    handle: asyncio.TimerHandle | None = None


_file_batches: dict[str, _FileBatch] = {}


_file_flushes: set[asyncio.Task] = set()


async def broadcast_file_updated(
    agent_slug: str, rel_path: str, *, source: str = "disk",
    exclude_user_sub: str = "", pin: bool = False,
) -> None:
    """Push a lightweight ``file_updated`` event to the active dashboard
    connections of users assigned to ``agent_slug`` who are allowed to see
    ``rel_path`` (per-user isolation), so an open Collabora preview / workspace
    file-tree refreshes.

    NOT a notification — no inbox row, no toast, no sound, no DB write. ``source``
    distinguishes a Collabora save (``"collabora"`` — already live-merged among
    the humans editing it, so a peer's open Collabora session doesn't need a
    reload) from an agent / disk write (``"disk"`` — which a live Collabora
    session doesn't know about). The CLIENT decides whether to reload based on
    ``source`` + its own dirty state, and ignores the event for files it doesn't
    have open. ``exclude_user_sub`` skips the writer (no point refreshing their
    own save). Best-effort; never raises.

    Calls are coalesced per agent: the first opens a window of
    ``_FILE_UPDATED_WINDOW_S``, the ones that follow join it, and the flush
    resolves the audience once for the whole batch (a sync burst of N files
    costs one audience read, not N). The call returns once it is queued;
    ``flush_file_updates`` runs a pending window now."""
    if not agent_slug or not rel_path:
        return
    try:
        batch = _file_batches.get(agent_slug)
        if batch is None:
            batch = _file_batches[agent_slug] = _FileBatch()
            batch.handle = asyncio.get_running_loop().call_later(
                _FILE_UPDATED_WINDOW_S, _flush_file_batch, agent_slug)
        excluded = {exclude_user_sub} if exclude_user_sub else set()
        entry = batch.paths.get(rel_path)
        if entry is None:
            batch.paths[rel_path] = {"source": source, "pin": bool(pin), "exclude": excluded}
        else:
            entry["source"] = "disk" if "disk" in (entry["source"], source) else source
            entry["pin"] = entry["pin"] or bool(pin)
            entry["exclude"] &= excluded
    except RuntimeError:
        logger.debug("broadcast_file_updated failed for %s/%s", agent_slug, rel_path, exc_info=True)


def _flush_file_batch(agent_slug: str) -> None:
    batch = _file_batches.pop(agent_slug, None)
    if batch is None:
        return
    if batch.handle is not None:
        batch.handle.cancel()
    task = background.spawn(_send_file_updates(agent_slug, batch.paths), name="send", owner="file-updates",
                            at_stop=background.FINISH)
    _file_flushes.add(task)
    task.add_done_callback(_file_flushes.discard)


async def flush_file_updates() -> None:
    """Flush every pending window now and wait for the sends (tests, the
    shutdown)."""
    for agent_slug in list(_file_batches):
        _flush_file_batch(agent_slug)
    while _file_flushes:
        await asyncio.gather(*list(_file_flushes), return_exceptions=True)


async def _put_file_frame(conn: ConnectionInfo, msg: dict) -> None:
    """A ``file_updated`` frame rides the connection's LIVE queue: the socket
    drains it during the viewed chat's turn as well as between turns, and for
    an idle or hidden tab too, so a file a machine syncs back mid-turn shows
    in the tree when it lands, not at the turn's end. The notify queue takes
    the frame only for a connection without a live queue or one holding
    nothing but open frames."""
    q = conn.live_queue
    if q is not None and q.put(msg):
        return
    await _safe_put(conn.queue, msg)


async def _send_file_updates(agent_slug: str, paths: dict[str, dict]) -> None:
    """One batch's frames: the audience and each connected user's role and
    username read in one job, then one ``file_updated`` per path to each
    user's sockets, active or not (a batch past ``_FILE_UPDATED_MAX_FRAMES``
    sends that many per path and one agent-level frame with an empty
    ``rel_path``, which every tree view refreshes on and no per-path consumer
    matches), and each path handed to the catalog once."""
    try:
        import base64

        from core.remote.file_sync import should_sync_to_target
        from storage import database as task_store

        def _audience() -> tuple[list[str], dict[str, tuple[str, str]]]:
            subs = resolve_targets("agent", agent_slug) or []
            connected = [u for u in subs if _user_connections.get(u)]
            return subs, {u: (acting_role_of(u, agent_slug),
                              task_store.get_username_by_sub(u) or "") for u in connected}

        _, by_user = await run_db(_audience)

        def _file_id(rel_path: str) -> str:
            # base64url of the AGENTS_DIR-relative path == api.media.wopi.encode_file_id,
            # so the client can match this event to an open Collabora preview by its
            # file_id without a path round-trip.
            return base64.urlsafe_b64encode(f"{agent_slug}/{rel_path}".encode()).decode().rstrip("=")

        from services.apps import catalog
        reached: set[str] = set()
        # The pins and the Collabora saves first (a pins list and an open
        # preview match their path; a tree view matches any frame), then
        # the disk writes in order: the cap falls on the writes alone.
        ordered = sorted(paths.items(),
                         key=lambda kv: not (kv[1]["pin"] or kv[1]["source"] != "disk"))
        for n, (rel_path, entry) in enumerate(ordered):
            msg = {
                "type": wire.FILE_UPDATED,
                "agent_slug": agent_slug,
                "rel_path": rel_path,
                "file_id": _file_id(rel_path),
                "source": entry["source"],
            }
            if entry["pin"]:
                # Dock pin membership changed for this path (file pinned or
                # unpinned) — clients refresh the pins list, not just content.
                msg["pin"] = True
            told: list[str] = []
            for user_sub, (role, username) in by_user.items():
                if user_sub in entry["exclude"]:
                    continue
                # Per-user isolation: never tell a user about a path they can't see
                # (another user's users/{u}/ file, or config/ for a non-owner) —
                # the same predicate the workspace fan-out applies.
                if not should_sync_to_target(rel_path, username, role):
                    continue
                told.append(user_sub)
                if n < _FILE_UPDATED_MAX_FRAMES:
                    for c in _user_connections.get(user_sub, []):
                        await _put_file_frame(c, msg)
                else:
                    reached.add(user_sub)
            # The catalog's ``file_changes`` feed, ONE delta per change: frames to
            # the users told above (on the live queue, so an open app hears it
            # mid-turn), and the agent's app servers and handlers take it once,
            # whether or not anyone is watching.
            try:
                catalog.file_changed(told, agent_slug, rel_path,
                                     file_id=msg["file_id"] if entry["source"] == "collabora" else "",
                                     source=entry["source"])
            except Exception as e:  # noqa: BLE001  # the catalog delta is best effort, the broadcast already went out
                logger.debug("catalog file_changes delta: %s", e)
        if reached:
            summary = {"type": wire.FILE_UPDATED, "agent_slug": agent_slug,
                       "rel_path": "", "file_id": "", "source": "disk"}
            for user_sub in reached:
                for c in _user_connections.get(user_sub, []):
                    await _put_file_frame(c, summary)
    except Exception:  # noqa: BLE001  # the batch flush runs as a timer's task: its error would vanish
        logger.debug("file_updated batch for %s failed", agent_slug, exc_info=True)


async def tell_refused_save(user_sub: str, *, file_id: str, wopi_id: str, why: str, kept: bool = False,
                            agent_slug: str = "", rel_path: str = "") -> None:
    """A ``document_refused`` frame to one person's sockets: the document they
    edit (``file_id`` the bare id the pane knows it by, ``wopi_id`` its
    document, and for a file of an agent's folder its agent and path, which
    the workspace preview matches) was not saved, and ``why`` (``changed``,
    ``computer``, ``unknown``: the version it was opened from is not known,
    ``no_room``), with ``kept`` when the Recover bin holds that version; or
    it was saved after such a refusal (``saved``, which takes the pane's bar
    away). Not a ``file_updated``: nothing changed in the file, and every
    reader of those would act. Best-effort; never raises."""
    msg = {"type": wire.DOCUMENT_REFUSED, "file_id": file_id, "wopi_id": wopi_id, "why": why, "kept": kept,
           "agent_slug": agent_slug, "rel_path": rel_path}
    for conn in list(_user_connections.get(user_sub, ())):
        try:
            await _put_file_frame(conn, msg)
        except Exception:  # noqa: BLE001  # one socket's queue failing stops no other
            logger.debug("document_refused to %s failed", user_sub, exc_info=True)
