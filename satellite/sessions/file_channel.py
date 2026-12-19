"""The file channel's verbs on this machine: the agents' fingerprints and the paged
manifest, a push into the agent tree or onto a satellite-host path, a pull and its cancel, a
stat, a chat's session move, and the session files' retention."""

import asyncio
import base64
import contextlib
import logging
import os
from collections.abc import Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import background, config
from .._vendored import file_hash, layout, sync_rules
from ..transport import file_sync, pushed_files, sync_mounts
from .cli_session import rewrite_cli_hooks
from .codex_session import rewrite_codex_hooks
from .host_paths import (
    _check_satellite_host_policy,
    _under_engine_home,
    _validate_satellite_host_path,
)
from .mcp_sync import McpSyncMixin

if TYPE_CHECKING:
    from ..transport.ws_client import SatelliteWSClient

logger = logging.getLogger("satellite")


# The engine-home pushes refused so far (``<slug>/<rel>``): each is said
# once; a platform before 1.9.0 sends them at every merge.
_engine_home_refusals: set[str] = set()


# A manifest page holds at most this many entries and about this much text.
_MANIFEST_PAGE_MIN, _MANIFEST_PAGE_MAX = 256, 8192


_MANIFEST_PAGE_BYTES = 2 * 1024 * 1024


def _manifest_pages(entries: list[dict], page_size: int) -> list[list[dict]]:
    """Split a manifest into pages of at most ``page_size`` entries (clamped
    to the satellite's bounds) and about ``_MANIFEST_PAGE_BYTES`` of
    serialized text; an empty manifest is one empty page."""
    import json as _json
    size = max(_MANIFEST_PAGE_MIN, min(_MANIFEST_PAGE_MAX, int(page_size)))
    pages: list[list[dict]] = []
    page: list[dict] = []
    page_bytes = 0
    for e in entries:
        cost = len(_json.dumps(e, separators=(",", ":"))) + 1
        if page and (len(page) >= size or page_bytes + cost > _MANIFEST_PAGE_BYTES):
            pages.append(page)
            page, page_bytes = [], 0
        page.append(e)
        page_bytes += cost
    pages.append(page)
    return pages


def _close_opened(fut: "asyncio.Future") -> None:
    """Close the descriptor an open finished with after its pull was cancelled."""
    if fut.cancelled() or fut.exception() is not None:
        return
    with contextlib.suppress(OSError):
        os.close(fut.result()[0])


class FileChannelMixin(McpSyncMixin):
    """Files between the platform and this computer: manifests, pushes, pulls, stats, moves."""

    def compute_agent_fingerprints(self) -> dict[str, str]:
        """Cheap STAT-only tree fingerprint per agent dir this satellite holds, for
        the proxy's idle change-detection. Walks each ``agents_dir/<slug>``
        and returns ``{slug: fingerprint}``; skips non-dirs + internal dot-dirs
        (e.g. ``.satellite-pids``). Synchronous — the heartbeat loop calls it via
        ``asyncio.to_thread`` so a large tree never blocks the loop. Best-effort: a
        dir that errors is omitted."""
        out: dict[str, str] = {}
        base = self.config.agents_dir
        try:
            if not base.is_dir():
                return out
            children = list(base.iterdir())
        except (OSError, PermissionError):
            return out
        for child in children:
            try:
                if not child.is_dir() or child.name.startswith("."):
                    continue
                out[child.name] = file_sync.compute_fingerprint(child)
            except (OSError, PermissionError):
                continue
        return out

    async def request_manifest(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Compute and send file manifest for an agent directory.

        A proxy that asks with ``page_size`` (0.5.130+ on both sides) gets
        the entries in pages, each frame at most that many entries and at
        most ``_MANIFEST_PAGE_BYTES`` of text, ``more`` true on all but the
        last, in order on one lane, so a large tree never needs a frame past
        the socket's cap; a proxy that does not ask gets one frame (an older
        proxy resolves its wait on the first frame it sees).

        ``report_skipped`` (asked by a 0.5.145+ proxy) adds the files and
        folders the walk could not read (``compute_manifest``); an older
        proxy never asks and never sees an entry without a hash.
        ``lost_read`` (``{"list": <the id of an earlier request>, "folders":
        [...]}``) says which list the platform acted on and the lost folders
        it named: only that word ends a folder's lost mark, and the frames
        name the lost folders that still wait for it (``lost_waiting``). A
        platform that sends no ``lost_read`` has its lists name their lost
        folders at their making.

        Every frame names the rules the walk listed by (``rules``,
        ``sync_rules.RULES``): a platform with other rules reads an absence
        as unknown. An older platform reads neither it nor an entry's
        ``mtime_ns``. A slug the path rules refuse is answered with an error
        ack, which the platform reads as no manifest."""
        from ..host import auth_paths

        agent_slug = msg.get("agent_slug", "")
        command_id = msg.get("command_id", "")
        if not isinstance(agent_slug, str) or not auth_paths.is_safe_slug(agent_slug):
            # An error, never ``files: []``: an empty list reads as every file
            # of the agent deleted on this computer.
            logger.warning("request_manifest refused: unsafe agent_slug %r", agent_slug)
            await ws.enqueue_send({"type": "ack", "command_id": command_id, "status": "error",
                                   "error": "path not authorized: unsafe agent_slug"})
            return
        agent_dir = self.config.agents_dir / agent_slug

        page_size = msg.get("page_size")
        paged = isinstance(page_size, int) and not isinstance(page_size, bool) and page_size > 0
        report_skipped = msg.get("report_skipped") is True
        # A platform that says which lists it acted on (``lost_read``) asks by
        # an id of its own: the list is known by it, and its frames name the
        # lost folders that still wait for that word.
        said = msg.get("lost_read")
        word = isinstance(said, dict) and isinstance(command_id, str) and bool(command_id)
        listing = command_id if word else None
        lost_read = None
        if word and isinstance(said.get("list"), str) and isinstance(said.get("folders"), list):
            lost_read = (said["list"], [f for f in said["folders"] if isinstance(f, str)])
        heard: dict = {}

        def _walk() -> list:
            # A big tree's manifest (walk + hash, even cache-warm) and its
            # pages (one serialization per entry to size them) would stall
            # the event loop that heartbeats and PTY frames share.
            manifest = file_sync.compute_manifest(agent_dir, report_skipped=report_skipped,
                                                  listing=listing, lost_read=lost_read)
            if word:
                heard["lost_waiting"] = sync_mounts.waiting(agent_dir) if config.HOST.posix else []
            return _manifest_pages(manifest, page_size) if paged else manifest

        walked = await asyncio.to_thread(_walk)
        if not paged:
            await ws.enqueue_send({
                "type": "file_manifest",
                "agent_slug": agent_slug,
                "command_id": command_id,
                "files": walked,
                "rules": sync_rules.RULES,
                **heard,
            })
            return
        pages = walked
        for i, page in enumerate(pages):
            await ws.enqueue_send({
                "type": "file_manifest",
                "agent_slug": agent_slug,
                "command_id": command_id,
                "files": page,
                "page": i,
                "more": i < len(pages) - 1,
                "rules": sync_rules.RULES,
                **heard,
            })

    def _writer(self) -> pushed_files.Pushes:
        """The program's one writer of pushed files, made at its first frame."""
        pushes = self.__dict__.get("_pushes")
        if pushes is None:
            pushes = self.__dict__["_pushes"] = pushed_files.Pushes(
                self.config.agents_dir, sessions_of=self._baselines_of)
        return pushes

    def _baselines_of(self, agent_slug: str) -> list[dict]:
        """The baselines of every live session of the agent, headless and
        terminal (a scan of each compares against its own), gathered when a
        push claims its path."""
        return [
            s._file_snapshot
            for s in list(self.sessions.values()) + list(self.pty_sessions.values())
            if getattr(s, "agent_slug", "") == agent_slug and hasattr(s, "_file_snapshot")
        ]

    def _judge_push(self, msg: dict) -> pushed_files.Place:
        """The first step of a ``file_push``, on the loop before any await:
        the action, the ``transfer`` word, the slug and the path rules
        (``auth_paths``, which resolves the path: a link at the name that
        points out is refused), a name Windows cannot hold, a folder of the
        unmounted set above the path (``sync_mounts``, from memory alone), the
        engine home, for a write and a delete alike, and a host path's policy.
        Its place, or ``Refused``."""
        from ..host import auth_paths, safe_fs

        path_kind = msg.get("path_kind", "agent_tree")
        agent_slug = msg.get("agent_slug", "")
        rel_path = msg.get("path", "")
        action = msg.get("action", "write")
        if action not in ("write", "write_chunk", "delete", "mkdir"):
            raise pushed_files.Refused(pushed_files.ACTION, f"unknown action: {action!r}")
        if "transfer" in msg and not pushed_files.transfer_word_ok(msg.get("transfer")):
            raise pushed_files.Refused(pushed_files.TRANSFER_WORD, "the transfer is not twelve lowercase hex")
        windows = config.HOST.name == config.WINDOWS
        try:
            if path_kind == "agent_tree":
                if not auth_paths.is_safe_slug(agent_slug):
                    raise ValueError(f"unsafe agent_slug: {agent_slug!r}")
                if windows and layout.windows_refuses(rel_path):
                    raise pushed_files.Refused(pushed_files.NAME, "this computer cannot hold the name")
                auth_paths.assert_agent_path_safe(rel_path, agent_slug, self.config.agents_dir)
                rel = "/".join(safe_fs._components(rel_path))
                if sync_mounts.unmounted_above(self.config.agents_dir / agent_slug, rel) is not None:
                    raise pushed_files.Refused(sync_mounts.UNMOUNTED, sync_mounts.FILE_AWAY)
            elif path_kind == "satellite_host":
                _validate_satellite_host_path(rel_path)
                _check_satellite_host_policy(
                    rel_path, own_agent=agent_slug,
                    agents_dir=self.config.agents_dir, mcps_dir=self.config.mcps_dir,
                )
                name = rel_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
                if windows and layout.windows_refuses(name):
                    raise pushed_files.Refused(pushed_files.NAME, "this computer cannot hold the name")
                rel = rel_path
            else:
                raise ValueError(f"unknown path_kind: {path_kind!r}")
        except pushed_files.Refused:
            raise
        except (ValueError, OSError) as e:
            # An OSError: a name the path split refuses (safe_fs.UnsafePathError).
            raise pushed_files.Refused(pushed_files.PATH, f"path not authorized: {e}") from None
        if _under_engine_home(rel_path, path_kind, self.config.agents_dir):
            # The engine's own files under its home are this machine's: a
            # platform before 1.9.0 still pushes them (history, the command
            # wrappers with its sandbox paths) at every merge. Refused for a
            # write and a delete, and said once per path.
            key = f"{agent_slug}/{rel_path}"
            if key not in _engine_home_refusals and len(_engine_home_refusals) < 256:
                _engine_home_refusals.add(key)
                logger.info(
                    "file push of %s refused: under an engine home only a person's "
                    "own folders sync (skills, commands, agents, output styles, "
                    "prompts); the rest is this machine's", rel_path,
                )
            raise pushed_files.Refused(pushed_files.ENGINE_HOME, "engine home path is host-local")
        if path_kind == "satellite_host":
            return pushed_files.Pushes.host_place(rel)
        return self._writer().agent_place(agent_slug, rel)

    async def file_push(self, msg: dict, ws: "SatelliteWSClient | None" = None) -> None:
        """Apply a file pushed from the platform and wait for its outcome:
        ``queue_push``, then the wait it hands back."""
        await self.queue_push(msg, ws)

    def queue_push(self, msg: dict, ws: "SatelliteWSClient | None" = None) -> Coroutine[Any, Any, None]:
        """A file pushed from the platform, judged (``_judge_push``) and handed
        to the one writer (``transport/pushed_files.py``) in this call, with no
        await: the link's loop calls it before it reads the next frame, so a
        cancel read in the same batch finds the frame queued. The writer keeps
        the frames of one path in the order they came, writes or removes in
        its own threads, moves the live sessions' baselines and queues the ack
        in one step: ``ok`` (a write's committed stat, a delete's
        ``removed``), ``stale`` (the copy here, its ``hash`` when hashed, its
        ``name`` when it stands under another spelling), ``rejected`` with a
        ``reason``, or ``error``. A frame with no ``command_id`` is applied
        and answered with nothing. What it hands back is the rest, to be
        awaited or run as a task: the refusal's ack, or the wait for the
        outcome.

        ``path_kind``:
          * ``"agent_tree"`` (default): agents-relative, the allowlist of
            ``auth_paths.assert_agent_path_safe``.
          * ``"satellite_host"``: an absolute path on this machine, judged by
            the host policy (``host_paths``); the proxy is its authority,
            the check here is the machine's own.
        """
        command_id = msg.get("command_id", "")
        try:
            place = self._judge_push(msg)
        except pushed_files.Refused as no:
            logger.warning(
                "file_push rejected: %s (kind=%r slug=%r path=%r)",
                no.error, msg.get("path_kind", "agent_tree"), msg.get("agent_slug", ""), msg.get("path", ""),
            )
            return self._refuse_push(command_id, no, ws)
        answer = None
        if command_id and ws is not None:
            link = ws

            async def answer(job: pushed_files.Job, outcome: pushed_files.Outcome) -> None:
                await link.enqueue_send(pushed_files.ack_of(job, outcome))

        done = self._writer().submit(msg, place, answer=answer, link=ws)
        return self._push_outcome(msg, place, done)

    @staticmethod
    async def _refuse_push(command_id: str, no: pushed_files.Refused, ws: "SatelliteWSClient | None") -> None:
        if command_id and ws is not None:
            await ws.enqueue_send({
                "type": "ack", "command_id": command_id, "status": "rejected",
                "reason": no.reason, "error": no.error,
            })

    async def _push_outcome(self, msg: dict, place: pushed_files.Place, done: asyncio.Future) -> None:
        """The wait for a queued push's outcome, then what follows it here."""
        outcome = await asyncio.shield(done)
        if outcome.status == pushed_files.STALE:
            logger.info(
                "file push of %s not applied: the file %s on this machine", msg.get("path", ""),
                "is being written" if outcome.fields.get("reason") == "live"
                else "changed since the platform saw it",
            )
        # A push of a hooks-settings file (.claude/settings.json /
        # .codex/hooks.json) just overwrote a LIVE session's spawn-time REAL-path
        # hook commands with the proxy's bwrap-VIRTUAL paths (the reconnect
        # re-sync re-pushes push-only .claude/.codex). A live CLI re-reads settings
        # on change, so its PreToolUse gate + Stop hook would then resolve to
        # non-existent /users/<u>/… paths. Re-assert real paths, after the
        # writer's end.
        if outcome.status == "ok" and msg.get("action", "write") == "write" and not place.host:
            self._reapply_hooks_after_push(msg.get("agent_slug", ""), place.rel)

    def file_push_cancel(self, msg: dict, ws: "SatelliteWSClient | None" = None) -> None:
        """The platform gave up on a push (by its ``transfer``) or a delete
        (by its ``command_id``) with the link up: it is dropped before its
        commit, read in the same batch as the frames it names. Answered once
        on the cancel's ``command_id``: ``dropped`` when nothing was written,
        else the push's own ``ok``."""
        transfer = str(msg.get("transfer") or "")
        command_id = str(msg.get("command_id") or "")
        pushes = self._writer()
        voided = pushes.cancel(transfer=transfer, command_id=command_id)
        if voided or transfer or command_id:
            logger.info("file push %s cancelled by the platform", (transfer or command_id)[:12])
        if command_id and ws is not None:
            background.spawn(self._answer_cancel(pushes, voided, transfer, command_id, ws),
                             name="file_push_cancel", owner="link")

    @staticmethod
    async def _answer_cancel(pushes: pushed_files.Pushes, voided: list, transfer: str, command_id: str,
                             ws: "SatelliteWSClient") -> None:
        wrote: dict | None = None
        for fut in voided:
            with contextlib.suppress(asyncio.CancelledError):
                outcome = await asyncio.shield(fut)
                if outcome.wrote:
                    wrote = dict(outcome.fields)
        if wrote is None:
            wrote = pushes.landed(transfer=transfer, command_id=command_id)
        answer: dict = {"type": "ack", "command_id": command_id}
        if transfer:
            answer["transfer"] = transfer
        if wrote is None:
            answer.update(status=pushed_files.DROPPED, error="")
        else:
            answer.update(status="ok", error="", **wrote)
        await ws.enqueue_send(answer)

    def drop_pushes(self) -> int:
        """The link dropped: every push and delete that came on it is given
        up before its commit (the platform failed them). Returns how many."""
        pushes = self.__dict__.get("_pushes")
        return pushes.drop_link() if pushes is not None else 0

    def _reapply_hooks_after_push(self, agent_slug: str, rel_path: str) -> None:
        """Re-assert REAL-path hook commands for any LIVE session whose hooks-
        settings file was just clobbered by a platform push.

        The proxy ships ``.claude/settings.json`` / ``.codex/hooks.json`` with
        bwrap-VIRTUAL hook paths (``/users/<u>/.claude/…``) — correct for the
        local sandbox, meaningless on a satellite, where ``start()`` rewrites them
        to REAL ``sys.executable`` paths. A reconnect re-sync (or any platform
        push of these push-only files) overwrites that with the virtual version;
        a running CLI re-reads settings on change → its PreToolUse gate + Stop
        hook break. We regenerate via the SAME writer ``start()`` uses (single
        source of truth — no path-translator, forward-compatible with arbitrary
        cwd), then refresh the session snapshot so no phantom ``file_changed``
        echoes the rewrite. Hook SCRIPTS are path-agnostic + identical content →
        not clobbered, not rewritten. Non-live agents need nothing (next spawn
        rewrites). Best-effort; never raises into the push path."""
        base = rel_path.replace("\\", "/").rsplit("/", 1)[-1]
        if base not in ("settings.json", "hooks.json"):
            return
        agent_dir = self.config.agents_dir / agent_slug
        try:
            pushed = (agent_dir / rel_path).resolve()
        except (OSError, RuntimeError):
            return
        for session in (*self.sessions.values(), *self.pty_sessions.values()):
            if getattr(session, "agent_slug", "") != agent_slug:
                continue
            claude_dir = getattr(session, "_claude_dir", None)
            codex_dir = getattr(session, "_codex_dir", None)
            try:
                if base == "settings.json" and claude_dir is not None \
                        and (claude_dir / "settings.json").resolve() == pushed:
                    rewrite_cli_hooks(session)
                    self._refresh_push_snapshot(session, claude_dir / "settings.json", agent_dir)
                    logger.info(
                        "re-applied real-path Claude hooks after settings push (slug=%s)",
                        agent_slug,
                    )
                elif base == "hooks.json" and codex_dir is not None \
                        and (codex_dir / "hooks.json").resolve() == pushed:
                    rewrite_codex_hooks(session)
                    self._refresh_push_snapshot(session, codex_dir / "hooks.json", agent_dir)
                    logger.info(
                        "re-applied real-path Codex hooks after hooks push (slug=%s)",
                        agent_slug,
                    )
            except Exception:
                logger.exception(
                    "hook re-apply failed (slug=%s path=%s)", agent_slug, rel_path,
                )

    @staticmethod
    def _refresh_push_snapshot(session, file_path: Path, agent_dir: Path) -> None:
        """Update a session's ``_file_snapshot`` for ``file_path`` to its on-disk
        hash after we rewrote it, so the next ``detect_changes`` doesn't emit a
        phantom ``file_changed`` (the ``-p`` per-turn scan; harmless for PTY
        sessions that don't scan). Mirrors ``apply_file_push``'s own refresh."""
        snap = getattr(session, "_file_snapshot", None)
        if not isinstance(snap, dict):
            return
        try:
            rel = file_path.relative_to(agent_dir).as_posix()
            snap[rel] = file_hash.hash_path(file_path)
        except (OSError, ValueError) as exc:
            # The next turn-end scan then reports the file once more: the
            # platform receives bytes it already holds.
            logger.debug("push snapshot refresh skipped for %s: %s", file_path, exc)

    async def file_pull(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Read and send a file back to the platform, registered by its
        request id while it runs so ``file_pull_cancel`` and a dropped link
        can stop it."""
        request_id = msg.get("request_id", "")
        task = asyncio.current_task()
        if request_id and task is not None:
            self._pulls[request_id] = task
        try:
            await self._file_pull(msg, ws)
        finally:
            if request_id and self._pulls.get(request_id) is task:
                self._pulls.pop(request_id, None)

    def file_pull_cancel(self, msg: dict, ws: "SatelliteWSClient | None" = None) -> None:
        """The proxy gave up on a pull (a stall, its own refusal, a caller
        that left): stop producing it, and drop its chunks still queued (the
        proxy drops them on arrival). An unknown id is a pull already done."""
        request_id = msg.get("request_id", "")
        task = self._pulls.get(request_id)
        if task is not None and not task.done():
            task.cancel()
            logger.info("file pull %s cancelled by the platform", request_id[:8])
        if ws is not None and request_id:
            ws.drop_bulk(lambda m: m.get("request_id") == request_id)

    def _session_holds(self, refs) -> bool:
        """Whether a live session, headless or terminal, holds one of
        ``refs`` as its session id or its thread id."""
        wanted = set(refs)
        for s in list(self.sessions.values()) + list(self.pty_sessions.values()):
            ids = {getattr(s, "session_id", "") or "", getattr(s, "thread_id", "") or "",
                   getattr(s, "_thread_id", "") or ""}
            if ids & wanted:
                return True
        return False

    async def session_move(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """``session_move`` ``list`` / ``stat`` / ``commit`` / ``discard`` /
        ``delete`` (``sessions.session_move``): acked by command id, the
        result keys beside the status. A refusal is ``rejected`` with its
        reason. ``stat`` and ``discard`` are answered while a live session
        holds an id (the move's proof waits on a transcript still growing)."""
        from . import session_move as mv
        command_id = msg.get("command_id", "")
        op = msg.get("op")
        work = {
            mv.OP_LIST: ("files", mv.list_files),
            mv.OP_STAT: ("files", mv.stat_files),
            mv.OP_COMMIT: ("files", mv.commit),
            mv.OP_DISCARD: ("", mv.discard),
            mv.OP_DELETE: ("deleted", mv.delete),
        }.get(op)  # type: ignore[call-overload]
        answer: dict = {"type": "ack", "command_id": command_id}
        try:
            if work is None:
                raise mv.MoveRefused("unknown op")
            scope = mv.parse_scope(msg, need_move=op in (mv.OP_COMMIT, mv.OP_DISCARD))
            if op not in (mv.OP_DISCARD, mv.OP_STAT) and self._session_holds(scope.refs):
                raise mv.MoveRefused("busy: a live session holds this session")
            key, fn = work
            result = await asyncio.to_thread(fn, self.config.agents_dir, scope)
            answer["status"] = "ok"
            if key:
                answer[key] = result
        except mv.MoveRefused as e:
            logger.info("session move %s refused: %s", op, e)
            answer.update(status="rejected", error=str(e))
        except (OSError, ValueError) as e:
            logger.warning("session move %s failed: %s", op, e)
            answer.update(status="rejected", error=f"{type(e).__name__}: {e}")
        if command_id:
            await ws.enqueue_send(answer)

    def session_move_push(self, msg: dict) -> dict:
        """One pushed chunk of a session file, staged before the caller's
        next await (the chunks arrive in order and are written in order);
        returns the ack."""
        import binascii

        from . import session_move as mv
        answer: dict = {"type": "ack", "command_id": msg.get("command_id", "")}
        try:
            scope = mv.parse_scope(msg, need_move=True)
            data = base64.b64decode(msg.get("content_b64") or "", validate=True)
            mv.write_chunk(
                self.config.agents_dir, scope, msg.get("rel"), data,
                index=int(msg.get("chunk_index", 0)), total=int(msg.get("total_chunks", 1)),
                digest=str(msg.get("hash") or ""), max_file=file_sync.max_file_size(),
            )
            answer["status"] = "ok"
        except (mv.MoveRefused, binascii.Error, TypeError) as e:
            answer.update(status="rejected", error=str(e))
        except (OSError, ValueError) as e:
            logger.warning("session move push failed: %s", e)
            answer.update(status="rejected", error=f"{type(e).__name__}: {e}")
        return answer

    async def session_move_pull(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """One session file sent back in ``file_content`` chunks: the scope,
        the file and the session's idleness checked here, the bytes read by
        ``file_pull`` (beneath the agents root, no link followed, one link)."""
        from . import session_move as mv
        request_id = msg.get("request_id", "")
        try:
            scope = mv.parse_scope(msg)
            path = mv.pull_rel(scope, msg.get("rel"))
            if self._session_holds(scope.refs):
                raise mv.MoveRefused("busy: a live session holds this session")
        except mv.MoveRefused as e:
            await ws.enqueue_send({"type": "file_content", "request_id": request_id,
                                   "path": str(msg.get("rel") or ""), "error": f"refused: {e}"})
            return
        await self.file_pull({"request_id": request_id, "path_kind": "agent_tree",
                              "agent_slug": scope.agent_slug, "path": path,
                              "single_link": True}, ws)

    def cancel_pulls(self) -> int:
        """Stop every running pull (the link dropped). Returns how many."""
        n = 0
        for task in list(self._pulls.values()):
            if not task.done():
                task.cancel()
                n += 1
        return n

    async def _file_pull(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Read and send a file back to the platform.

        ``path_kind``:
          * ``"agent_tree"`` (default) — agents-relative path; allowlist
            enforced via ``auth_paths.assert_agent_path_safe`` so a
            compromised proxy can't fish ``~/.ssh/id_rsa``.
          * ``"satellite_host"`` — absolute path; the proxy already
            policy-gated home-vs-full-FS, the satellite re-validates
            absoluteness + traversal defensively.
        """
        from ..host import auth_paths

        path_kind = msg.get("path_kind", "agent_tree")
        agent_slug = msg.get("agent_slug", "")
        request_id = msg.get("request_id", "")
        rel_path = msg.get("path", "")

        opener = None
        try:
            if path_kind == "agent_tree":
                target = auth_paths.assert_agent_path_safe(
                    rel_path, agent_slug, self.config.agents_dir,
                )
                # The bytes sent are read from a descriptor opened beneath
                # the agents root with no link followed (host.safe_fs), so
                # the file checked is the file sent.
                _agent_rel = auth_paths.agent_rel(rel_path, agent_slug)
                _agents_dir = self.config.agents_dir

                def opener(_rel=_agent_rel, _root=_agents_dir):
                    from ..host import safe_fs
                    return safe_fs.open_regular_for_read(_root, _rel, max_size=file_sync.max_file_size())
            elif path_kind == "satellite_host":
                _validate_satellite_host_path(rel_path)
                # Same local-policy re-check on the
                # read side. A compromised proxy can't exfiltrate
                # ~/.ssh/id_rsa from a home-only machine where the user
                # paired with allow_full_fs=False then disabled the
                # toggle from the dashboard.
                _check_satellite_host_policy(
                    rel_path, own_agent=agent_slug,
                    agents_dir=self.config.agents_dir, mcps_dir=self.config.mcps_dir,
                )
                target = Path(rel_path)
            else:
                raise ValueError(f"unknown path_kind: {path_kind!r}")
        except ValueError as e:
            logger.warning(
                "file_pull rejected: %s (kind=%r slug=%r path=%r)",
                e, path_kind, agent_slug, rel_path,
            )
            await ws.enqueue_send({
                "type": "file_content",
                "request_id": request_id,
                "path": rel_path,
                "error": f"path not authorized: {e}",
            })
            return
        if path_kind == "agent_tree":
            # A read through the platform (``read``) is answered as its stat:
            # under a folder whose copies the platform has not compared yet it
            # is refused too, and the platform serves its own copy.
            away = await asyncio.to_thread(
                sync_mounts.away_now, self.config.agents_dir / agent_slug, _agent_rel.partition("/")[2],
                read=msg.get("read") is True)
            if away is not None:
                # The empty mount point is never read: the platform reads a
                # failed read, never a file that is gone.
                await ws.enqueue_send({
                    "type": "file_content",
                    "request_id": request_id,
                    "path": rel_path,
                    "error": sync_mounts.FILE_AWAY,
                    "reason": sync_mounts.UNMOUNTED,
                    "folder": away,
                })
                return

        # Stream the file back in CHUNK_SIZE blocks so a large file never
        # becomes a single oversized WS frame — the proxy's 16MB ws_max_size
        # would reject it (close 1009), and the reconnect → initial-sync →
        # pull loop would brick the chat. The final chunk carries the sha256
        # as the eof marker (mirrors the write_chunk push convention). Reads
        # one block at a time, off the loop, and hands each to the bounded
        # bulk lane, which waits for room: heartbeats, acks and hook calls
        # go out between the chunks instead of behind the whole file.
        import hashlib

        fh = None
        try:
            if opener is not None:
                from ..host import safe_fs as _sfs
                opening = asyncio.ensure_future(asyncio.to_thread(opener))
                try:
                    fd, st = await asyncio.shield(opening)
                except asyncio.CancelledError:
                    # Cancelled while the thread opens: its descriptor is
                    # closed when it arrives.
                    opening.add_done_callback(_close_opened)
                    raise
                except FileNotFoundError:
                    raise
                except _sfs.FileTooLarge:
                    await ws.enqueue_send({
                        "type": "file_content",
                        "request_id": request_id,
                        "path": rel_path,
                        "error": f"file exceeds {file_sync.max_file_size() // (1024 * 1024)}MB limit",
                    })
                    return
                except _sfs.SafeFsError as e:
                    await ws.enqueue_send({
                        "type": "file_content",
                        "request_id": request_id,
                        "path": rel_path,
                        "error": f"path not authorized: {type(e).__name__}",
                    })
                    return
                if msg.get("single_link") and st.st_nlink != 1:
                    # A session file the move sends must be the file itself,
                    # never a second name of something else on this machine.
                    os.close(fd)
                    await ws.enqueue_send({
                        "type": "file_content",
                        "request_id": request_id,
                        "path": rel_path,
                        "error": "path not authorized: more than one link",
                    })
                    return
                fh = os.fdopen(fd, "rb")
                size = st.st_size
            else:
                if not target.exists():
                    raise FileNotFoundError(rel_path)
                size = target.stat().st_size
                if size > file_sync.max_file_size():
                    await ws.enqueue_send({
                        "type": "file_content",
                        "request_id": request_id,
                        "path": rel_path,
                        "error": f"file exceeds {file_sync.max_file_size() // (1024 * 1024)}MB limit",
                    })
                    return
                fh = open(target, "rb")  # noqa: ASYNC230  # a plain open of a local file: a thread would need a cancel-safe close
        except FileNotFoundError:
            await ws.enqueue_send({
                "type": "file_content",
                "request_id": request_id,
                "path": rel_path,
                "error": "File not found",
            })
            return
        except OSError as e:
            await ws.enqueue_send({
                "type": "file_content",
                "request_id": request_id,
                "path": rel_path,
                "error": f"stat failed: {e}",
            })
            return

        chunk_size = file_sync.CHUNK_SIZE
        total_chunks = max(1, (size + chunk_size - 1) // chunk_size)
        hasher = hashlib.sha256()
        try:
            try:
                for chunk_index in range(total_chunks):
                    block = await asyncio.to_thread(fh.read, chunk_size)
                    hasher.update(block)
                    is_last = chunk_index == total_chunks - 1
                    sent = await ws.enqueue_bulk({
                        "type": "file_content",
                        "request_id": request_id,
                        "path": rel_path,
                        "chunk_index": chunk_index,
                        "total_chunks": total_chunks,
                        "content_b64": base64.b64encode(block).decode(),
                        "hash": f"sha256:{hasher.hexdigest()}" if is_last else "",
                    })
                    if not sent:
                        # The link dropped: the platform failed this pull.
                        return
            finally:
                # Off the loop: a read cancelled in its thread still holds
                # the reader, and a close here would wait for it.
                asyncio.get_running_loop().run_in_executor(None, fh.close)
        except OSError as e:
            await ws.enqueue_send({
                "type": "file_content",
                "request_id": request_id,
                "path": rel_path,
                "error": f"read failed: {e}",
            })
            return

    async def file_stat(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Report a file's (size, mtime_ns) so the proxy can revalidate its
        pull-through cache without re-transferring the bytes (0.5.95+).

        Same path validation as ``file_pull`` — a stat leaks existence, so
        it is gated exactly as hard as a read. Replies as a command ``ack``
        (the proxy correlates via ``send_command``): ``exists`` False for a
        missing file; ``status: error`` for a policy reject (the proxy falls
        back to a full pull, which surfaces the real policy error), and with
        ``reason: "unmounted"`` under a folder whose disk is not mounted: the
        empty mount point is never read, so the file is never said to be gone.
        """
        from ..host import auth_paths

        path_kind = msg.get("path_kind", "agent_tree")
        agent_slug = msg.get("agent_slug", "")
        command_id = msg.get("command_id", "")
        rel_path = msg.get("path", "")

        below = None
        try:
            if path_kind == "agent_tree":
                target = auth_paths.assert_agent_path_safe(
                    rel_path, agent_slug, self.config.agents_dir,
                )
                below = auth_paths.agent_rel(rel_path, agent_slug).partition("/")[2]
            elif path_kind == "satellite_host":
                _validate_satellite_host_path(rel_path)
                _check_satellite_host_policy(
                    rel_path, own_agent=agent_slug,
                    agents_dir=self.config.agents_dir, mcps_dir=self.config.mcps_dir,
                )
                target = Path(rel_path)
            else:
                raise ValueError(f"unknown path_kind: {path_kind!r}")
        except ValueError as e:
            await ws.enqueue_send({
                "type": "ack",
                "command_id": command_id,
                "status": "error",
                "error": f"path not authorized: {e}",
            })
            return
        away = None if below is None else await asyncio.to_thread(
            sync_mounts.away_now, self.config.agents_dir / agent_slug, below, read=True)
        if away is not None:
            await ws.enqueue_send({
                "type": "ack",
                "command_id": command_id,
                "status": "error",
                "reason": sync_mounts.UNMOUNTED,
                "folder": away,
                "error": sync_mounts.FILE_AWAY,
            })
            return

        reply = {
            "type": "ack",
            "command_id": command_id,
            "status": "ok",
            "error": "",
            "exists": False,
            "size": 0,
            "mtime_ns": 0,
        }
        try:
            if path_kind == "agent_tree":
                # The name's own status beneath the agents root, never
                # followed: a link at the name, a missing name and a folder
                # answer "exists: False", a link on the way the error ack. A
                # link that points out of the agent folder was refused above
                # (the path rules resolve it).
                from ..host import auth_paths as _ap, safe_fs as _sfs
                try:
                    st = _sfs.lstat_beneath(
                        self.config.agents_dir, _ap.agent_rel(rel_path, agent_slug))
                except _sfs.SafeFsError as e:
                    reply["status"] = "error"
                    reply["error"] = f"path not authorized: {type(e).__name__}"
                    await ws.enqueue_send(reply)
                    return
                import stat as _stat
                if _stat.S_ISREG(st.st_mode):
                    reply["exists"] = True
                    reply["size"] = st.st_size
                    reply["mtime_ns"] = st.st_mtime_ns
            else:
                st = target.stat()
                if target.is_file():
                    reply["exists"] = True
                    reply["size"] = st.st_size
                    reply["mtime_ns"] = st.st_mtime_ns
        except OSError:
            pass  # exists stays False — the proxy re-pulls and surfaces it
        await ws.enqueue_send(reply)

    async def session_files_retention(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Remove the CLI transcripts under this machine's agent trees that
        no chat and no live session names (0.5.150, the platform's
        retention sweep): ``keep`` is every id the platform's rows still
        reference for this machine, the live ids are this daemon's own
        sessions (by session id and by a Codex thread), and a file younger
        than ``min_age_s`` (never less than an hour; seven days when the
        frame names none) stays. The one irreversible delete on the wire
        fails closed: a frame whose ``keep`` is not a list, or an empty one
        outside a dry run (an install with no row has nothing to sweep, and
        a platform bug that emptied the list must delete nothing), is
        refused with an error ack. The walk and the deletes run off the
        loop; ``dry_run`` lists what would go. Answers an ack with the
        counts (``host/session_retention.py``)."""
        from ..host import session_retention

        command_id = msg.get("command_id", "")

        async def _refuse(why: str) -> None:
            logger.warning("session files retention refused: %s", why)
            await ws.enqueue_send({
                "type": "ack", "command_id": command_id, "status": "error", "error": why,
            })

        raw_keep = msg.get("keep")
        dry_run = bool(msg.get("dry_run"))
        if not isinstance(raw_keep, list):
            await _refuse("keep list missing")
            return
        keep = {ref for ref in raw_keep if isinstance(ref, str)}
        if not keep and not dry_run:
            await _refuse("keep list empty")
            return
        raw_age = msg.get("min_age_s")
        if raw_age is None:
            min_age_s = session_retention.DEFAULT_MIN_AGE_S
        else:
            try:
                min_age_s = max(float(raw_age), session_retention.MIN_AGE_S)
            except (TypeError, ValueError):
                await _refuse("min_age_s is not a number")
                return
        live: set[str] = set()
        for sid, session in list(self.sessions.items()) + list(self.pty_sessions.items()):
            live.add(sid)
            thread = getattr(session, "thread_id", None) or getattr(session, "_thread_id", None)
            if thread:
                live.add(str(thread))
        try:
            stats = await asyncio.to_thread(
                session_retention.apply, self.config.agents_dir, keep, live, min_age_s, dry_run,
            )
        except OSError as e:
            await ws.enqueue_send({
                "type": "ack", "command_id": command_id,
                "status": "error", "error": f"{type(e).__name__}: {e}",
            })
            return
        logger.info(
            "session files retention%s: %d held (%d bytes), %d %s (%d bytes)",
            " (dry run)" if dry_run else "", stats["files"], stats["bytes"],
            stats["deleted"], "would go" if dry_run else "removed", stats["deleted_bytes"],
        )
        await ws.enqueue_send({
            "type": "ack", "command_id": command_id, "status": "ok", "error": "", **stats,
        })
