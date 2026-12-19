"""Support and controls: titles, first-prompt persistence, cancelled context,
attachments, permission resolution, and the mode/model/execution-mode/
implement-plan controls.

``ChatSupportMixin`` is one of the mixins ``ws/dashboard_chat.py`` assembles into
``ChatController``; methods run with the connection's full attribute state
and reach the other mixins through ``self``. Nothing here is standalone.
"""

import asyncio
import base64
import functools
import json
import logging
import mimetypes
import os
import re
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, cast

import psycopg

import config
from auth import roles
from auth.providers import acting_role_of
from core import drain, layout, work_gate
from core.events import chat_writer, input_queue
from core.events.common_events import TurnInput, carries_prompt, photos_not_attached
from core.events.stream_pump import (
    ChatStreamPump,
    _active_pumps,
    _pending_permissions,
    shelve_undelivered,
)
from core.execution_layer import (
    ASK_MODE,
    AUTO_REVIEW_MODE,
    PERMISSION_MODES,
    PLAN_MODE,
    STORED_ONLY_MODES,
    offered_mode,
)
from core.session import (
    chat_rebuild,
    interactive_session,
    session_kind,
    visibility as _vis,
)
from core.session.session_manager import (
    alive_holder,
    find_layer_for_session,
    get_layer_capabilities,
    resolve_execution_path,
)
from core.session.session_state import (
    get_meeting_session_info,
    get_permission_request_session,
    get_session_user_tz,
    get_user_tz,
    recorded_session_mode,
    resolve_permission,
    set_session_mode,
)
from services.infra import safe_fs
from services.infra.path_confinement import PATH_MAX_CHARS
from services.notifications import notification_manager
from storage import database as task_store
from storage.agents import agent_store
from storage.chat.chat_titles import title_from_prompt
from storage.pg import run_db
from ws import (
    dashboard_bind,
    dashboard_restart,
    dashboard_turn_lock,
    wire_events as wire,
)
from ws.artifact_interactions import TASK_RUN_GONE

# ws/dashboard.py assembles the connection from the mixins at its end, so
# its helpers are imported inside the functions that call them: this
# module imports first too (tests/core/test_import_layers.py).
from ws.dashboard_chat_text import (
    _provider_switch_blocker,
    interactive_prelude,
    live_model,
)


def chat_mode_for_path(word: str, exec_path: str, *, stored: bool = False) -> str:
    """A chat's mode against the modes its engine offers (``offered_mode``):
    the warm-up's one check. A word a person sends never names the
    unattended or judge mode (read as no word: Auto); a stored one keeps it."""
    caps = get_layer_capabilities(exec_path) if exec_path else None
    if not stored and (word or "") in STORED_ONLY_MODES:
        word = ""
    return offered_mode(word, caps.permission_modes if caps and caps.permission_modes else PERMISSION_MODES)


async def coerce_chat_mode(cid: str, stored: str, exec_path: str) -> str:
    """A resumed chat's mode as its engine offers it; a stored mode the
    engine lacks (Auto on a chat now on Direct LLM) is written over in the
    row, so the next read agrees."""
    mode = chat_mode_for_path(stored, exec_path, stored=True)
    if cid and mode != stored:
        await chat_writer.submit(
            cid, functools.partial(task_store.update_chat, cid, permission_mode=mode),
            label="mode_offered")
    return mode


def _declared_modes(chat: dict) -> set[str]:
    """The permission modes a stored chat's engine declares (the platform's
    list when it declares none): what a pick on the chat may name."""
    caps = get_layer_capabilities(
        resolve_execution_path(chat.get("agent") or "", chat.get("execution_path") or ""))
    return set(caps.permission_modes) if caps and caps.permission_modes else set(PERMISSION_MODES)


def mode_frame(mode: str, cid: str) -> dict:
    """The ``mode_changed`` frame, tagged with its chat when it has one (a
    viewer that switched chats meanwhile drops it)."""
    frame = {"type": wire.MODE_CHANGED, "mode": mode}
    if cid:
        frame["chat_id"] = cid
    return frame


if TYPE_CHECKING:
    from ws.dashboard_host import DashboardHost as _Host
else:
    _Host = object

logger = logging.getLogger("otodock")

# Which chats run as the agent, by id. A chat's owner and agent never
# change, so one read per chat per process answers whether the drive gate
# needs the caller's role at all: an ordinary per-user chat pays no store
# read at its drive frames.
_CHAT_OWNER_CACHE_MAX = 4096
_chat_owner_cache: dict[str, tuple[str, str, str, str]] = {}

# Photos are decoded, resized and re-encoded in a thread (a pasted phone
# photo held the loop for seconds); two at a time across every connection
# bounds the CPU and the transient RAM. One semaphore per running loop: a
# module-level one binds to the first loop that waits on it.
_PHOTO_SLOTS = 2
_PHOTO_WAIT_S = 30.0
_photo_slots: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}




def _remember_chat(chat: dict) -> tuple[str, str, str, str]:
    if len(_chat_owner_cache) >= _CHAT_OWNER_CACHE_MAX:
        _chat_owner_cache.clear()
    entry = (chat.get("user_sub") or "", chat.get("agent") or "", chat.get("source_type") or "",
             chat.get("origin") or "")
    _chat_owner_cache[chat["id"]] = entry
    return entry


def _photo_slot() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _photo_slots.get(loop)
    if sem is None:
        for stale in [l for l in _photo_slots if l.is_closed()]:
            _photo_slots.pop(stale, None)
        sem = _photo_slots[loop] = asyncio.Semaphore(_PHOTO_SLOTS)
    return sem


async def _save_photo_off_loop(fn, *args, late: list | None = None, **kwargs):
    """Run one photo save (or read-back) in a thread under the slot. A cancel
    cannot stop the thread: the slot is held until it ends, and a result it
    still returns goes to ``late`` (when given), so the caller's cleanup
    sees the file it wrote."""
    sem = _photo_slot()
    try:
        async with asyncio.timeout(_PHOTO_WAIT_S):
            await sem.acquire()
    except TimeoutError as exc:
        raise AttachmentsRefused(
            "The server is busy saving other photos right now. Send the message again "
            "in a moment."
        ) from exc
    job = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await _until_done(job)
        if late is not None and not job.cancelled() and job.exception() is None and job.result():
            late.append(job.result())
        raise
    finally:
        sem.release()


async def _until_done(job: asyncio.Future) -> None:
    """Wait for ``job`` to end, through further cancels (the thread behind it
    runs to the end regardless)."""
    while not job.done():
        try:
            await asyncio.wait({job})
        except asyncio.CancelledError:
            continue


class AttachmentsRefused(Exception):
    """The sender's role may not save the attachments where this chat's
    scope puts them; the message is refused whole, with the reason."""


# A saved path or a file name naming a control character is refused (the
# prompt prints it).
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _reattach_saved_photo(agent: str, agent_dir: Path, rel_path: str, expected_prefix: str,
                          *, with_bytes: bool) -> dict | None:
    """A photo already saved in the chat's scope, in the shape
    ``_save_base64_image`` returns — so a re-attached photo flows through the
    same prompt/vision path as a fresh one. ``with_bytes`` reads it back for
    an engine that takes photos inline; the Read-tool engines only need the
    path. The scope check, the open and the read are this one worker-thread
    job: the file is opened beneath the agents root with no link followed at
    any component (``safe_fs``, the files API's own read), so the file
    checked is the file read however long the photo waited for its slot.
    None when the path is outside the scope, not an image, or refused."""
    if not rel_path.startswith(expected_prefix) or _CONTROL_CHARS.search(rel_path):
        return None
    media_type = mimetypes.guess_type(rel_path)[0] or "image/jpeg"
    if not media_type.startswith("image/"):
        return None
    try:
        # An engine that takes the photo inline gets it under the chat's
        # image cap, read from the descriptor (a larger file is left out).
        cap = config.TEMP_IMAGE_MAX_BYTES if with_bytes else None
        fd, _st = safe_fs.open_regular_for_read(config.AGENTS_DIR, f"{agent}/{rel_path}", max_size=cap)
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(cap + 1) if cap is not None else b""
        if cap is not None and len(data) > cap:
            return None
    except OSError:
        return None
    return {
        "path": str(agent_dir / rel_path),
        "base64": base64.b64encode(data).decode("ascii") if with_bytes else "",
        "media_type": media_type,
    }


def _is_recording(path: Path) -> bool:
    """A file the platform names a sound by its extension, or a WebM (a
    recording or a video, which only its streams tell)."""
    from api.media.uploads import FILE_TYPE_LABELS
    ext = path.suffix.lower()
    return ext == ".webm" or FILE_TYPE_LABELS.get(ext, "").endswith(" audio")


def _scoped_files(agent_dir: Path, expected_prefix: str, files: list[dict]) -> list[dict]:
    """The attached files whose path stays inside the chat's scope root once
    resolved and names a regular file or a folder (a folder attached in
    chat, marked ``folder: True``), checked in one worker-thread job. Each
    is listed by its RESOLVED agent-relative path, never the client's text
    (the prompt prints it), and a path with a control character is left
    out. A recording carries its own marks (``sound``,
    ``media_pipeline.sound_facts``): the engine's send decides what it takes
    as sound. Nothing else is read here: the agent opens the file in its own
    sandbox."""
    from services.media import media_pipeline
    valid: list[dict] = []
    try:
        # Both roots resolved: ``relative_to`` against an unresolved one
        # raises ValueError for a resolved path.
        agent_root = agent_dir.resolve()
        expected_root = (agent_dir / expected_prefix).resolve()
    except OSError:
        return valid
    for f in files:
        fpath = f.get("path", "")
        fname = f.get("name", "")
        if not (fpath and fname and len(fpath) <= PATH_MAX_CHARS and fpath.startswith(expected_prefix)):
            continue
        try:
            full = (agent_dir / fpath).resolve()
            if not full.is_relative_to(expected_root) or full == expected_root:
                continue
            rel = full.relative_to(agent_root).as_posix()
            if _CONTROL_CHARS.search(rel) or _CONTROL_CHARS.search(fpath):
                continue
            if full.is_file():
                entry: dict = {"path": rel, "name": fname}
                if _is_recording(full) and (marks := media_pipeline.sound_facts(str(full))) is not None:
                    entry["sound"] = marks
                valid.append(entry)
            elif full.is_dir():
                valid.append({"path": rel, "name": fname, "folder": True})
        except (OSError, ValueError):
            continue
    return valid


def _discard_photos(agent: str, rels: list[str]) -> None:
    """Remove the photos a refused message saved (agent-relative paths),
    beneath the agents root with no link followed; one that cannot be
    removed is logged and the rest still go."""
    for rel in rels:
        try:
            safe_fs.unlink_beneath(config.AGENTS_DIR, f"{agent}/{rel}", missing_ok=True)
        except OSError as exc:
            logger.warning("refused message's photo not removed: %s/%s (%s)",
                           agent, rel, type(exc).__name__)


class ChatSupportMixin(_Host):
    """Support and controls: titles, first-prompt persistence, cancelled context,"""

    # The connection state this mixin assigns, declared where it assigns it:
    # the type checker reads an attribute a mixin assigns from the mixin
    # first. Annotations only (strings), no class attributes.
    _history_floors: "tuple[str, dict[str, int]] | None"
    deferred_for: "str"
    deferred_mode: "str"
    deferred_model: "str"
    session_id: "str | None"
    promised_pump_chat: "str | None"
    _resume_live: "dict | None"
    _resume_cards: "ChatStreamPump | None"

    def _deterministic_title(self, text: str) -> str:
        """The chat's title at send time, before any model titles it: the
        first words a person wrote (``storage/chat/chat_titles``), the
        injected preludes and the platform's wrappers dropped. "" when
        nothing a person wrote remains (a photo alone, a wrapper alone): the
        title writes skip an empty title, so the chat stays untitled and its
        next real message titles it."""
        return title_from_prompt(text)

    def _interactive_prelude(self, text: str, *, session_id: str = "",
                             focus_line: str = "") -> str:
        """``interactive_prelude`` for this connection's user: the session's
        browser zone when a session exists, else the user's last-known one
        (what the spawn stamps onto the session a moment later)."""
        user_tz = (get_session_user_tz(session_id) if session_id else None) or get_user_tz(self.user_sub)
        return interactive_prelude(text, user_tz=user_tz, focus_line=focus_line)

    async def _with_pending_notes(self, chat_id: str, text: str) -> str:
        """``text`` behind the notes waiting for this chat's next typed
        message (a concluded meeting's, ``WAKE_NOTE``), claimed. Each is one
        line the prelude matchers strip, so the person's row, the title and
        the tailers' duplicate skip see the typed text alone. Best effort: a
        failed claim leaves the notes stored and the text as typed."""
        if not chat_id:
            return text
        try:
            from core.session import chat_rebuild
            take = await run_db(chat_rebuild.wake_taker, chat_id, self.session_id or "")
            notes = await run_db(functools.partial(task_store.claim_pending_notes, chat_id,
                                                   take=take))
        except psycopg.Error:
            logger.warning("chat=%s: its notes were not claimed", chat_id[:8], exc_info=True)
            return text
        return "\n\n".join([*notes, text]) if notes else text

    async def _persist_first_prompt(self, cid: str, msg: dict) -> None:
        """Persist the first user prompt + a deterministic title at send-time so
        the chat is durable during the spawn window and the sidebar shows a
        stable name immediately. The turn is server-kicked after
        warmup_ready via _handle_chat(_server_kick=True), which skips re-persist.

        ``msg`` is the warm-up frame. Its photos are saved and its files
        checked HERE (``_first_prompt_attachments``), so the row carries their
        meta like any other send's and a dropped photo's notice follows it;
        the frame then names the saved photos by path, so the kick and the
        terminal's first prompt read the same files (no second copy).

        ONE chat-lane job (row + notice + conditional title): awaited, so the
        tailer's duplicate-skip note below never precedes the row it refers to."""
        prompt_text = msg.get("text", "")
        if not cid or not carries_prompt(msg):
            return
        meta, dropped = await self._first_prompt_attachments(msg)
        if not meta and not prompt_text:
            # Photos or files alone, refused or none of them readable: no
            # empty row, and the kick refuses the message with the reason.
            return
        _sub = self.user_sub
        title = self._deterministic_title(prompt_text)
        event_data = json.dumps(meta) if meta else ""

        def _job() -> dict | None:
            task_store.add_chat_message(cid, "user", prompt_text, event_data=event_data,
                                        author_sub=_sub)
            if dropped:
                task_store.add_chat_message(
                    cid, "event", "", event_type=wire.SYSTEM,
                    event_data=json.dumps(wire.photos_not_attached_block(dropped)))
            # A title that already landed (rename, LLM upgrade) wins: this
            # method re-runs on every cold re-send of an already-titled chat.
            if task_store.set_chat_title_if_unset(cid, title):
                return task_store.get_chat(cid) or {}
            return None

        rec = await chat_writer.submit(cid, _job, label="first_prompt")
        # Interactive spawns: the CLI journals this exact text and the tailer
        # would re-insert it — note it so the tailer skips that one row (a
        # duplicated first user row). Harmless for headless (nothing consumes
        # the note; TTL-pruned).
        from core.session.transcript_tool_events import note_sent_prompt
        note_sent_prompt(cid, prompt_text)
        # Route the end-of-turn alert to the device that sent this prompt.
        notification_manager.set_chat_turn_origin(self.user_sub, cid, self.notify_connection_id)
        if rec is not None:
            # Only the one send that actually wrote the title fans out — so
            # OTHER tabs/users' sidebars + Active-now widgets title the row
            # during the warmup window; the SENDING socket's copy rides its
            # notify queue, which drains between turns — its own tab already
            # renders the prompt it just typed.
            try:
                notification_manager.broadcast_chat_title(
                    rec.get("user_sub") or "", cid, title,
                    agent=rec.get("agent") or "",
                )
            except Exception:  # noqa: BLE001  # the title broadcast is best effort, the turn goes on
                logger.debug("first-prompt title broadcast failed for %s",
                             cid, exc_info=True)

    async def _first_prompt_attachments(self, msg: dict) -> tuple[dict | None, int]:
        """Save a warm-up's photos and check its files: the row's meta and how
        many photos did not reach the agent. Engine-neutral (no bytes; the
        kick reads them back as its engine needs) and pushed to no machine
        (the chat's session does not exist yet). The frame's photos become
        the saved ones by path, its files the checked ones, and the drop
        count rides it to the kick (``_photos_dropped``). ``(None, 0)``,
        the frame untouched, when nothing could be saved here: a refusal (the
        kick refuses with the reason), a missing agent or username (the kick's
        own checks answer), or a message of no text none of whose photos and
        files survived (the kick finds the same and refuses it)."""
        images = msg.get("images") or []
        files = msg.get("files") or []
        if not images and not files:
            return {}, 0
        agent = self.agent_name or ""
        username = self.user.get("username") or ""
        is_agent_scoped = _vis.is_shared_only(agent)
        if not agent or (not is_agent_scoped and not username):
            return None, 0
        try:
            if not await run_db(agent_store.agent_exists, agent):
                return None, 0
            _cli, _imgs, image_meta, valid_files = await self._process_attachments(
                "", images, files, agent=agent, agent_dir=config.get_agent_dir(agent),
                is_agent_scoped=is_agent_scoped, username=username,
                is_direct_llm=False, push=False,
            )
        except AttachmentsRefused:
            return None, 0
        except Exception:  # noqa: BLE001  # the kick saves them as it always did
            logger.warning("chat=%s: the first message's attachments were left to its turn",
                           (self.chat_id or "")[:8], exc_info=True)
            return None, 0
        if not image_meta and not valid_files and not msg.get("text"):
            return None, 0
        dropped = photos_not_attached(images, image_meta)
        msg["images"] = [{"path": m["path"], "name": m["name"]} for m in image_meta]
        msg["files"] = valid_files
        msg["_photos_dropped"] = dropped
        return TurnInput(text="", image_meta=image_meta, files=valid_files).event_meta, dropped

    def _keep_unsent(self, cid: str, consumed: dict | None, taken: list, turn_input: TurnInput,
                     artifact_framed: bool) -> None:
        """A send whose rows are written (the waiting messages it took with
        this one included) and whose turn never started: the abort flags it
        read go back to the chat, and one card keeps every message of the
        batch for a re-send (an interaction's turn keeps its own row)."""
        self._restore_abort_flags(cid, consumed)
        input_queue.end_items(taken, input_queue.RETURNED, reason=input_queue.TURN_FAILED)
        if not artifact_framed:
            shelve_undelivered(cid, [qi.item for qi in taken] + [turn_input],
                               reason=wire.UNDELIVERED_QUEUED)

    async def _refuse_input(self, message: str, queue_id: str = "", *,
                            turn_for: dict | None = None, chat_id: str = "", ends_on: str = "",
                            plan_path: str = "") -> None:
        """A message refused before any turn: the bare error frame, or, for
        a message the page drew no bubble for (a queue-only send during
        "Getting ready", a busy send), the frame naming its ``queue_id`` so
        the page keeps its warmup and hands the text back. ``turn_for``: the
        turn rule's refusal names whose turn runs on ``chat_id``. ``ends_on``:
        the chat an idle send was refused for, named so the page puts that
        chat's composer back to Send. ``plan_path``: a plan's Implement
        refused, named so the page offers it again and says why."""
        frame: dict = {"type": wire.ERROR, "message": message}
        if queue_id:
            frame["queue_id"] = queue_id
        if plan_path:
            frame["plan_path"] = plan_path
        if turn_for:
            frame.update(turn_for=turn_for, turn_chat=chat_id)
        if ends_on:
            frame["chat_id"] = ends_on
        await self._send(frame)

    async def _prepare_turn_input(self,
        text: str, images: list[dict], files: list[dict], *,
        session_id: str | None = None, queue_id: str = "",
    ) -> TurnInput | None:
        """The turn's input as the engine and the row each see it — ONE
        derivation for an idle send, a steer into the live turn and a queued
        message, so a message sent while the agent works carries exactly
        what an idle send carries. None after an error frame (naming
        ``queue_id`` when the caller passes one: a message the page drew no
        bubble for).

        Shared-only agent dashboard chats and a chat the agent works in as
        itself run as agent-scoped (``visibility.lands_in_agents_folder``: the
        sandbox mounts only `/workspace/`, no `/users/{u}/`);
        every other agent's chats are user-scoped (`/users/{u}/` mounted,
        `/workspace/` too for managers) — the same derivation as the
        ``pump_scope`` in ``_start_new_stream``. ``session_id`` names the
        session whose engine takes the photos: the pump's on a busy send (an
        attach viewer may hold a different id than the streaming turn)."""
        if not self.agent_name or not await run_db(agent_store.agent_exists, self.agent_name):
            await self._refuse_input("Unknown agent", queue_id)
            return None
        is_agent_scoped = await run_db(_vis.lands_in_agents_folder, self.agent_name, self.chat_id or "")
        agent_dir = config.get_agent_dir(self.agent_name)
        username = self.user.get("username") or ""
        if not is_agent_scoped and not username:
            # A user-scoped chat without a username slug is a provisioning
            # gap (every account gets a slug on first login).
            await self._refuse_input("User has no username configured.", queue_id)
            return None
        # Photos: CLI/Codex open the saved file with their built-in Read tool
        # (the sandbox-virtual path rides the prompt); Direct LLM has no Read
        # tool and takes the image as a provider-native vision block (see
        # `run_direct_stream(images=...)`). The ENGINE's descriptor, read per
        # session: a remote chat's layer is a placement, and an engine that
        # takes photos inline is never remote, so the placement default reads
        # False there too.
        sid = session_id or self.session_id or ""
        is_direct_llm = bool(
            sid and self.layer
            and self.layer.capabilities_for(sid).behaviour.attach_images_inline
        )
        try:
            cli_text, attached_images, image_meta, valid_files = await self._process_attachments(
                text, images, files,
                agent=self.agent_name, agent_dir=agent_dir,
                is_agent_scoped=is_agent_scoped, username=username,
                is_direct_llm=is_direct_llm,
            )
        except AttachmentsRefused as e:
            await self._refuse_input(str(e), queue_id)
            return None
        return TurnInput(text=text, cli_text=cli_text, images=attached_images,
                         image_meta=image_meta, files=valid_files,
                         photos_dropped=photos_not_attached(images, image_meta))

    async def _require_shared_photo_authority(self, agent: str) -> None:
        """Saving a pasted photo into the shared workspace needs the
        workspace tier — the per-agent role read live, like the upload
        endpoint's gate; a viewer's text still sends, their photos do not."""
        role = await run_db(acting_role_of, self.user_sub, agent, fallback_user=self.user)
        if not roles.can_write_workspace(role):
            raise AttachmentsRefused(
                "Photos in this chat go to the agent's shared workspace, and your "
                "role cannot write there. It takes the contributor role or above."
            )

    async def _process_attachments(self,
        text: str, images: list[dict], files: list[dict], *,
        agent: str, agent_dir, is_agent_scoped: bool, username: str,
        is_direct_llm: bool, push: bool = True,
    ) -> tuple[str, list[dict], list[dict], list[dict]]:
        """Save chat-attached photos/files to the agent's scope-correct
        workspace and build the turn payload.

        Returns ``(cli_text, attached_images, image_meta, valid_files)``:
        ``cli_text`` is the prompt with sandbox-virtual paths injected for
        CLI/Codex (their built-in Read tool opens them); ``attached_images`` are
        base64 vision blocks for Direct LLM (no Read tool). Shared by the normal
        user turn (``_handle_chat``) and the headless first-turn server-kick
        (when the user navigated away during the spawn) so both save to the SAME
        agent workspace and inject identical paths. The agent only ever sees
        sandbox-virtual paths (`/users/{u}/...` or `/workspace/...`) — local
        sandboxes resolve them via bwrap mounts, remote satellites translate
        them via `satellite/path_translator.translate_paths_in_text`.

        An image entry is either ``{data, name}`` (a fresh base64 photo, saved
        now) or ``{path, name}`` (a photo this chat's scope already holds —
        one the composer got back from a cancelled queued message): the path
        entry is scope-checked and read in one worker-thread job and used in
        place, so a re-send never writes a second copy. No attachment path
        touches the filesystem on the event loop. A message refused part-way
        (a photo over the size limit, the slot wait) keeps none of the photos
        it saved. ``push=False`` leaves the machines alone (a warm-up's save,
        before the chat's session exists: the turn pushes what it reads)."""
        from ws.dashboard import _save_base64_image
        image_meta: list[dict] = []
        attached_images: list[dict] = []  # for Direct LLM content blocks
        cli_text = text  # text sent to CLI (may include image paths for CLI/Codex)
        # Attached paths arrive agent-relative (`users/alice/workspace/…` for
        # user-scoped, `workspace/…` for agent-scoped — set by the upload
        # endpoint from `is_shared_only(agent)`). The prefix check alone would
        # let `..` segments escape and turn is_file() into a host-file
        # existence oracle: the path must stay inside the scope root, checked
        # in a worker thread (`_reattach_saved_photo`, `_scoped_files`).
        if is_agent_scoped:
            expected_prefix = f"{layout.WORKSPACE}/"
        else:
            expected_prefix = f"{layout.user_rel(username)}/{layout.WORKSPACE}/"

        if images:
            # Dedicated subfolder for chat-attached photos so the workspace
            # root stays tidy. Mirrors image-gen-mcp's `generated-assets/` and
            # the chat-file path's `uploads/files/`. Made on first use by
            # `_save_base64_image`'s write.
            if is_agent_scoped:
                # A photo pasted into a Shared-only chat lands in the shared
                # workspace: the same workspace-tier gate as the upload
                # endpoint, else a viewer writes the team's tree by pasting.
                if any(img.get("data") for img in images):
                    await self._require_shared_photo_authority(agent)
                scope_dir = agent_dir / layout.WORKSPACE
            else:
                scope_dir = layout.user_dir(agent_dir, username) / layout.WORKSPACE
            # The photo folder must resolve inside the person's own scope
            # folder, the same one the re-attach check reads (_land_photo).
            img_dir = scope_dir / "uploads" / "photos"
            # each: ({"path", "base64", "media_type"}, agent-relative path)
            saved_images: list[tuple[dict, str]] = []
            # The photos this message wrote: a refusal or a cancel part-way
            # removes them (a re-attached photo is an earlier message's file).
            fresh: list[str] = []
            late: list[dict] = []  # a save whose thread ended after a cancel
            try:
                for img in images:
                    data_url = img.get("data", "")
                    saved: dict | None = None
                    if data_url:
                        # Ensure data URL format
                        if not data_url.startswith("data:"):
                            data_url = f"data:image/jpeg;base64,{data_url}"
                        # In order, one after another: the paths ride the prompt
                        # in the order the photos were attached.
                        saved = await _save_photo_off_loop(
                            _save_base64_image, data_url, save_dir=img_dir, scope_dir=scope_dir,
                            late=late)
                    elif img.get("path"):
                        saved = await _save_photo_off_loop(
                            _reattach_saved_photo, agent, agent_dir, str(img["path"]),
                            expected_prefix, with_bytes=is_direct_llm)
                    if saved:
                        # Both kinds of path are built from agent_dir, so the
                        # agent-relative form needs no filesystem call.
                        rel = Path(saved["path"]).relative_to(agent_dir).as_posix()
                        if data_url:
                            fresh.append(rel)
                        saved_images.append((saved, rel))
                        image_meta.append({
                            "name": img.get("name", "photo.jpg"),
                            # agent-relative saved path — after a reload the
                            # frontend renders the photo via
                            # GET /v1/agents/<agent>/files/<path> (the base64
                            # data URL only exists on the live send).
                            "path": rel,
                        })
            except BaseException:
                fresh += [Path(s["path"]).relative_to(agent_dir).as_posix() for s in late]
                if fresh:
                    # Shielded: a second cancel must not drop the job before
                    # its thread starts.
                    await asyncio.shield(asyncio.to_thread(_discard_photos, agent, fresh))
                raise

            if saved_images and push:
                # Push freshly-saved photos to any active remote satellite
                # session for this agent. Mirrors api/media/uploads.py — without
                # this, the satellite-side CLI tries to Read the path before
                # end-of-turn sync ever runs and sees ENOENT.
                from api.media.uploads import _push_upload_to_active_remote_sessions
                for s, rel in saved_images:
                    try:
                        await _push_upload_to_active_remote_sessions(
                            agent, rel, Path(s["path"]),
                        )
                    except Exception:
                        logger.exception("Photo push to satellite failed: %s", s["path"])

            if saved_images:
                if is_direct_llm:
                    # Direct LLM agents have no Read tool — attach images as
                    # native vision content blocks via `images` kwarg into
                    # `send_message` / `run_direct_stream`. Skip path-injection
                    # text entirely; the LLM sees the image in the message body.
                    for s, _rel in saved_images:
                        attached_images.append({
                            "base64": s["base64"],
                            "media_type": s["media_type"],
                        })
                else:
                    # CLI / Codex: inject the sandbox-virtual path (the
                    # agent-relative path with a leading `/`) so the agent's
                    # built-in Read tool can open the file from disk.
                    cli_text += f"\n\nThe user has attached {len(saved_images)} image(s). Read and analyze them using the Read tool:\n"
                    for _s, rel in saved_images:
                        cli_text += f"- /{rel}\n"

        # Validate and inject attached files as sandbox-virtual paths
        # (leading `/`).
        valid_files: list[dict] = []
        if files:
            from api.media.uploads import FILE_TYPE_LABELS
            valid_files = await asyncio.to_thread(_scoped_files, agent_dir, expected_prefix, files)
            if valid_files:
                folders = sum(1 for vf in valid_files if vf.get("folder"))
                cli_text += f"\n\nThe user has attached {len(valid_files)} file(s):\n"
                for vf in valid_files:
                    if vf.get("folder"):
                        cli_text += f"- /{vf['path']}/ (Folder)\n"
                        continue
                    ext = Path(vf["name"]).suffix.lower()
                    label = FILE_TYPE_LABELS.get(ext, "File")
                    cli_text += f"- /{vf['path']} ({label})\n"
                cli_text += "\nRead the file(s) using the Read tool to see their contents.\n"
                if folders:
                    cli_text += "List a folder's contents first, then read what the task needs.\n"
        return cli_text, attached_images, image_meta, valid_files

    async def _flush_pending_control_requests(self):
        """Send queued control requests via the execution layer after a streaming turn ends."""
        if not self.pending_control_requests:
            return
        waiting = dashboard_bind.take_requests(self, self.chat_id)
        # Another chat's, left from a turn this socket is no longer on.
        dashboard_bind.leave_requests(self)
        if not waiting or not self.session_id or not self.layer:
            return
        # Filter to only commands this session's ENGINE supports (per session:
        # a remote chat's layer is a placement, its engine answers here).
        caps = self.layer.capabilities_for(self.session_id)
        supported = set(caps.control_commands) if caps.supports_control_commands else set()
        try:
            async with self.layer.session_lock(self.session_id):
                for _chat, _sid, subtype, kwargs in waiting:
                    if subtype not in supported:
                        logger.debug("Skipping unsupported control_request %s for %s", subtype, caps.name)
                        continue
                    try:
                        await self.layer.send_control_request(self.session_id, subtype, **kwargs)
                    except Exception as e:  # noqa: BLE001  # one deferred control request must not stop the others
                        logger.warning("Deferred control_request %s error: %s", subtype, e)
        except Exception as e:  # noqa: BLE001  # the deferred requests are gone whatever the flush met
            logger.warning("Failed to flush control requests: %s", e)

    async def _may_resolve_permission(self, request_id: str) -> bool:
        """Whether THIS connection may answer a permission/plan prompt.

        A permission response drives the agent (approves tool execution /
        flips session mode), so it must come from the connection actually
        viewing the session the request is bound to — attaching to a chat
        already passed the per-chat access gates — and never for a task run
        the user can't continue (viewers of an agent-scoped run may watch
        the stream but not advance it). A meeting agent-session's prompts
        are shown on its pump chat, so those resolve against the meeting's
        pump/parent session ids. Requests recorded without a session (or
        unknown ids) have nothing to bind against, but still pass the task
        gate and the terminal identity rule: the handlers act on this
        connection's own session.
        """
        bound_sid = get_permission_request_session(request_id)
        meeting = None
        if bound_sid is not None:
            allowed_sids = {bound_sid}
            meeting = get_meeting_session_info(bound_sid)
            if meeting:
                allowed_sids.add(meeting.get("pump_session_id") or "")
                allowed_sids.add(meeting.get("parent_session_id") or "")
            if self.session_id not in allowed_sids:
                logger.warning(
                    "WS dashboard: dropped permission response for request %s — "
                    "bound to a different session than this connection views",
                    request_id[:8],
                )
                return False
        if await self._deny_task_continue(self.chat_id):
            return False
        # Interactive identity gate: answering a prompt EXECUTES a tool under
        # the session controller's identity, so a read-only viewer of someone
        # else's terminal must not be able to approve one. Blocking keystrokes
        # while allowing a click on "Allow" would be no boundary at all.
        refuses = interactive_session.terminal_refuses(self.chat_id, self.session_id, self.user_sub)
        if refuses is not None:
            await self._send_pty_read_only(refuses)
            return False
        # A card a shared chat's turn raised is answered by its person alone
        # (a meeting's by its convener): the page opens it again.
        return not await self._refuse_card(request_id)

    async def _refuse_card(self, request_id: str) -> bool:
        """Whether this person may not answer ``request_id`` because another
        person's turn runs on the viewed chat: told with ``card_refused``."""
        sentence = await dashboard_turn_lock.card_refusal(self, self.chat_id)
        if sentence:
            await self._send({"type": wire.CARD_REFUSED, "chat_id": self.chat_id or "",
                              "request_id": request_id, "message": sentence})
        return bool(sentence)

    async def _deny_task_continue(self, cid: str | None, chat: dict | None = None,
                                  *, quiet: bool = False) -> str:
        """The drive gate: the chats every assigned user may open but only
        some may drive. Returns the refusal's sentence (and sends it as an
        error unless ``quiet``) when this user may not drive ``cid``, "" when
        they may; every entry point that (re)warms or drives a session stops
        on a refusal. A read frame never asks.

        The rule is ``visibility.drive_refusal``, which every door that drives
        a chat asks (a task run's chat, a pool chat and its workers, a phone
        call's conversation, a wrap-up's record). This door's own extras:
        before the rule (a task run's chat aside), the placement lock: a chat
        whose live session sits on another person's computer is read-only for
        this person (``ws/dashboard_chat_move.drive_refusal``), so a live
        turn's prompt answers, picks and terminal keys, the mid-stream
        artifact and app actions and ``cancel_queued`` stop here; a person's
        own chat is answered for its owner from the cached owner, with no
        read on every frame; and a task run's chat whose run is gone is
        refused.

        ``chat`` is the row a caller already read; without it the owner is
        read once per chat per process.
        """
        if not cid:
            return ""
        task_chat = session_kind.is_task_chat_id(cid)
        if not task_chat:
            # The placement lock (ws/dashboard_chat_move.py): a chat whose live
            # session sits on another person's computer is read-only for this
            # person, its prompt answers, picks and terminal keys included.
            from ws import dashboard_chat_move
            lock = await dashboard_chat_move.drive_refusal(self, cid)
            if lock:
                if not quiet:
                    await self._send_error(lock)
                return lock
        entry = _chat_owner_cache.get(cid)
        if entry is None:
            if chat is None:
                chat = await run_db(task_store.get_chat, cid)
            if not chat and not task_chat:
                return ""  # nothing to protect; the caller's write is a no-op
            entry = _remember_chat(chat or {"id": cid})
        owner, agent, source_type, origin = entry
        row = {"id": cid, "user_sub": owner, "agent": agent, "source_type": source_type, "origin": origin}
        if (not task_chat and owner and owner == self.user_sub
                and not _vis.is_synthetic_owner(owner) and origin != "delegated"
                and _vis.runs_as_chat(row)):
            # A person's own chat: the rule answers "" for its owner, so it
            # is not read on every frame. A worker they delegated has a run
            # whose rule holds its owner too (the tier its scope takes).
            # Anybody else, an admin who opened it, is asked the rule below:
            # a person's ordinary chat is an admin's to drive, a run of
            # theirs is not.
            return ""
        _sub, _fb = self.user_sub, self.user

        def _gate_job() -> str:
            # A task run's chat with no run is refused here (nothing says who
            # may continue it); the effective role and the rule read the
            # store: one job.
            ag = agent
            if task_chat:
                run = task_store.get_run(session_kind.run_id_of_chat(cid))
                if not run:
                    return TASK_RUN_GONE
                ag = ag or (run.get("agent") or "")
            role = acting_role_of(_sub, ag, fallback_user=_fb)
            return _vis.drive_refusal({**row, "agent": ag}, _sub or "", role)

        refusal = await run_db(_gate_job)
        if refusal and not quiet:
            await self._send_error(refusal)
        return refusal

    async def _may_drive_terminal(self, isess) -> bool:
        """Whether this connection may DRIVE a live terminal (type, resize,
        abort, change its mode): the terminal's identity rule
        (``may_drive``) and, for a task run's terminal, which ``may_drive``
        leaves to the run's own authorization, the task continue-gate. A
        refusal is already answered."""
        if not isess.may_drive(self.user_sub):
            await self._send_pty_read_only(isess)
            return False
        return not await self._deny_task_continue(isess.chat_id)

    async def _open_chat_by_id(self, cid: str, *, echo: str = "") -> dict | None:
        """The row of a chat a frame names that this socket is NOT bound to,
        or None (the refusal already answered) when it is refused. The gate
        is the one ``resume_chat`` applies before binding (``can_access_chat``)
        plus the task continue-gate: a frame must never reach a chat by id
        that this user could not open and drive. A missing row answers
        ``{}``: there is nothing to protect and the caller's write is a no-op.

        A picker frame passes ``echo`` (the setting it changes): a drive-gate
        refusal on a chat this person MAY open then answers with the chat's
        stored value (``_echo_pick``) instead of an error. A chat they may
        not open always answers "Access denied" alone: its settings are not
        theirs to read."""
        chat = await run_db(task_store.get_chat, cid)
        if not chat:
            return {}
        # Imported here: the agents API package imports this module's assembly.
        from core.session.visibility import can_access_chat
        if not await run_db(can_access_chat, self._viewer_context(), chat):
            await self._send_error("Access denied")
            return None
        if echo:
            if await self._deny_task_continue(cid, chat, quiet=True):
                await self._echo_pick(cid, echo, chat)
                return None
        elif await self._deny_task_continue(cid, chat):
            return None
        return chat

    async def _echo_pick(self, cid: str, setting: str, chat: dict | None = None, *,
                         refusal: str = "") -> None:
        """Answer a refused pick with the chat's stored value, so the picker
        shows what the chat really runs with. Only after a drive-gate refusal
        on a chat this person may open (``_open_chat_by_id``)."""
        if chat is None:
            chat = await run_db(task_store.get_chat, cid) or {}
        if setting == "mode":
            frame = {"type": wire.MODE_CHANGED, "chat_id": cid,
                     "mode": chat.get("permission_mode") or ASK_MODE}
            if refusal:
                frame["refusal"] = refusal  # a pick a live terminal refused (ws/dashboard_restart.py)
            await self._send(frame)
        elif setting == "model":
            await self._send({"type": wire.MODEL_CHANGED, "chat_id": cid,
                              "model": chat.get("model", "")})
        else:
            await self._send({"type": wire.EXECUTION_MODE_CHANGED, "chat_id": cid,
                              "execution_mode": chat.get("execution_mode") or ""})

    async def _run_keeps_its_mode(self, cid: str) -> bool:
        """A task chat whose run is in progress keeps its mode (the model
        pick's rule): the pick is answered with what the run uses."""
        if not session_kind.is_task_chat_id(cid):
            return False
        from ws.dashboard import task_run_active_async
        if not await task_run_active_async(cid):
            return False
        await self._echo_pick(cid, "mode")
        return True

    async def _mode_pick_for_another(self, sid: str, cid: str, new_mode: str) -> bool:
        """A mode pick on a headless session that acts for someone else. On
        one a wake built for nobody (``runs_for_nobody``, a lane's chat
        aside), whose word is never relabelled, the pick goes to the chat's
        row, the session is closed when no turn runs on it (a running wake's
        turn ends it by itself), and the person's next start takes the pick.
        On another person's (``_acts_for_another``) the row alone takes it:
        that session keeps its mode and stays open. True when handled here."""
        from core.session.session_state import runs_for_nobody
        if runs_for_nobody(sid, cid):
            row = await run_db(task_store.get_chat, cid) or {}
            if row.get("origin") == "delegated":
                return False
        elif await self._acts_for_another(sid):
            # Another person's session keeps its mode and stays open: the row
            # takes the pick, which the next session of the chat starts in.
            await chat_writer.submit(
                cid, functools.partial(task_store.update_chat, cid, permission_mode=new_mode),
                label="mode_change")
            await self._send(mode_frame(new_mode, cid))
            return True
        else:
            return False
        pump = _active_pumps.get(cid)
        idle = pump is None or pump.is_done
        if idle and (said := await dashboard_turn_lock.work_line(self, cid, pick=True, session_id=sid)):
            # Its close would end another person's background work.
            await self._echo_pick(cid, "mode", refusal=said)
            return True
        await chat_writer.submit(
            cid, functools.partial(task_store.update_chat, cid, permission_mode=new_mode),
            label="mode_change")
        pump = _active_pumps.get(cid)
        if pump is None or pump.is_done:
            await chat_rebuild.close_chat_session(
                {"id": cid, "session_id": sid}, reason="mode pick", require_idle=False, lock=False,
                headless_only=True, drop_away=True)
            if cid == self.chat_id:
                self.session_id = None
        self.deferred_mode = new_mode
        self.deferred_for = cid
        await self._send(mode_frame(new_mode, cid))
        return True

    async def _handle_mode_change(self, msg: dict):
        new_mode = msg.get("mode", "")
        # The frame names its chat. No chat_id = the dashboard's new-chat
        # state: nothing exists yet but an eager pre-warm, and the socket is
        # still bound to the PREVIOUS chat — whose row and live session the
        # pick must never reach (it did, until 2026-09-24). A chat_id this
        # socket is not bound to (a pick that raced a reconnect's resume_chat)
        # gets the row write only, never the bound session.
        cid = msg.get("chat_id") or ""
        theme = msg.get("theme") or ""
        bound = bool(cid) and cid == self.chat_id
        if bound and await self._deny_task_continue(cid, quiet=True):
            await self._echo_pick(cid, "mode")
            return
        if cid and not bound:
            if new_mode not in PERMISSION_MODES:
                await self._send_error(f"Invalid mode: {new_mode}")
                return
            chat = await self._open_chat_by_id(cid, echo="mode")
            if chat is None or await self._run_keeps_its_mode(cid):
                return
            if chat and new_mode not in await run_db(_declared_modes, chat):
                await self._send_error(f"Invalid mode: {new_mode}")
                return
            if await dashboard_restart.pick_on_live_terminal(self, cid, new_mode, theme):
                return
            await chat_writer.submit(
                cid,
                functools.partial(task_store.update_chat, cid, permission_mode=new_mode),
                label="mode_change",
            )
            await self._send({"type": wire.MODE_CHANGED, "mode": new_mode, "chat_id": cid})
            return
        if bound and await self._run_keeps_its_mode(cid):
            return
        # New-chat state: the pre-warmed session (if any) belongs to the chat
        # being composed; the warmup that mints it consumes the deferral.
        sid = self.session_id if bound else self._pre_warmed_sid
        # Validate against the engine's declared permission modes: the live
        # session's, read where it is held, else (a bound chat with no
        # session) the chat's stored engine, else the platform's list.
        valid_modes = set(PERMISSION_MODES)
        if self.layer and sid:
            caps = (find_layer_for_session(sid) or self.layer).capabilities_for(sid)
            if caps.permission_modes:
                valid_modes = set(caps.permission_modes)
        elif bound:
            chat = await run_db(task_store.get_chat, cid) or {}
            if chat:
                valid_modes = await run_db(_declared_modes, chat)
        elif self.layer:
            caps = self.layer.capabilities_for("")
            if caps.permission_modes:
                valid_modes = set(caps.permission_modes)
        if new_mode not in valid_modes:
            await self._send_error(f"Invalid mode: {new_mode}")
            return
        # The chat's live terminal, whichever socket holds it: a pick starts
        # it again in the mode (ws/dashboard_restart.py).
        if bound and await dashboard_restart.pick_on_live_terminal(self, cid, new_mode, theme):
            return
        if not bound:
            self.deferred_mode = new_mode
            self.deferred_for = ""
        if not sid or not self.layer:
            # No session yet. A bound chat's row takes the pick now (the next
            # start, headless or a terminal, reads it, and a socket that drops
            # loses its deferral, never the pick); the deferral reaches the
            # engine of the session the next warmup starts.
            if bound:
                await chat_writer.submit(
                    cid,
                    functools.partial(task_store.update_chat, cid, permission_mode=new_mode),
                    label="mode_change",
                )
            self.deferred_mode = new_mode
            self.deferred_for = cid if bound else ""
            await self._send(mode_frame(new_mode, cid if bound else ""))
            return
        # The hook keeps a stored mode over the terminal's own: switching a
        # colleague's live terminal to dontAsk would approve every tool call
        # it makes, so only whoever may drive it may change it.
        if bound and not await self._may_drive_here():
            return
        if bound and await self._mode_pick_for_another(sid, cid, new_mode):
            return
        old_mode = recorded_session_mode(sid)
        if bound and not old_mode:
            # The chat's own, before the pick writes it: a review that waits
            # under a chat in Plan is answered by a pick that leaves it.
            old_mode = (await run_db(task_store.get_chat, cid) or {}).get("permission_mode") or ASK_MODE

        # Always update session mode in memory — meeting agents' hooks
        # check get_session_mode(parent_session_id) and need this even
        # when the parent CLI process is dead.
        set_session_mode(sid, new_mode)
        if bound:
            await chat_writer.submit(
                cid,
                functools.partial(task_store.update_chat, cid, permission_mode=new_mode),
                label="mode_change",
            )

        holder = await alive_holder(sid)
        if holder is None:
            # The session is away (its machine reconnecting, or gone): the
            # session's record holds the pick, and the engine's side takes it
            # at its next reply's start (``RemoteExecutionLayer.change_mode``).
            self.deferred_mode = new_mode
            self.deferred_for = cid if bound else ""
            await self._send(mode_frame(new_mode, cid if bound else ""))
            return
        if bound:
            if self.deferred_for == cid and self.deferred_mode:
                self.deferred_mode = ""
                if not self.deferred_model:
                    self.deferred_for = ""
        await self._send(mode_frame(new_mode, cid if bound else ""))
        logger.info("WS dashboard mode changed: session=%s, mode=%s, old=%s, streaming=%s", sid, new_mode, old_mode, self.streaming)

        # Exiting plan mode via dropdown: approve any pending ExitPlanMode
        # permission so the CLI actually exits plan mode internally
        if bound and old_mode == PLAN_MODE and new_mode != PLAN_MODE:
            if self.session_id in _pending_permissions:
                pd = _pending_permissions[self.session_id]
                if pd.get("event_type") == wire.ITEM_PLAN_REVIEW:
                    resolve_permission(pd["request_id"], True)
                    del _pending_permissions[self.session_id]
                    pump = _active_pumps.get(cast("str", self.chat_id))
                    if pump:
                        await pump.resolve_active_permission()
                    logger.info("WS dashboard: auto-approved ExitPlanMode for mode change to %s", new_mode)

        # Apply mode change via the engine's control channel (if supported —
        # the ENGINE's descriptor, read per session so a remote chat's placement
        # layer cannot hide the command), also while the agent works: the
        # layer sends it at once where the engine takes it then, else at the
        # engine's next reply's start (``RemoteExecutionLayer.change_mode``).
        caps = holder.capabilities_for(sid)
        if "set_permission_mode" in (caps.control_commands if caps.supports_control_commands else []):
            try:
                await holder.change_mode(sid, new_mode)
            except Exception as e:  # noqa: BLE001  # a change the engine refuses is logged, the chat keeps its session
                logger.warning("Mode change error: %s", e)
        # Note: session_state mode is always set (above) regardless of control
        # support — the hook system uses session_state, not CLI's internal mode.

    async def _handle_model_change(self, msg: dict):
        from ws.dashboard import _model_allowed_for_path, task_run_active_async
        new_model = await live_model(msg.get("model", ""))
        if not new_model:
            await self._send_error("Model required")
            return

        # The frame names its chat (see _handle_mode_change): no chat_id is
        # the new-chat state — deferred for the warmup that mints the chat,
        # never applied to the chat this socket is still bound to; a chat_id
        # this socket is not bound to gets the validated row write only.
        cid = msg.get("chat_id") or ""
        bound = bool(cid) and cid == self.chat_id
        if not cid:
            self.deferred_model = new_model
            self.deferred_for = ""
            await self._send({"type": wire.MODEL_CHANGED, "model": new_model})
            logger.info("WS dashboard model deferred: model=%s (new-chat state)", new_model)
            return
        if not bound and await self._open_chat_by_id(cid, echo="model") is None:
            return

        # The persisted model drives every follow-up turn AND the pump's
        # usage attribution at record time: the bound chat passes the drive
        # gate (a task chat's continue tier, a pooled chat's editor tier),
        # and an in-flight run is never re-attributed mid-stream from a
        # picker click.
        if bound and await self._deny_task_continue(cid, quiet=True):
            await self._echo_pick(cid, "model")
            return
        # Another person's live session keeps its model: the row takes the
        # pick for the next session.
        row_only = bound and await self._acts_for_another(self.session_id or "")
        if session_kind.is_task_chat_id(cid):
            if await task_run_active_async(cid):
                chat_rec = await run_db(task_store.get_chat, cid) or {}
                await self._send({
                    "type": wire.MODEL_CHANGED,
                    "model": chat_rec.get("model", ""),
                    "chat_id": cid,
                })
                return

        # Refuse a model foreign to this chat's execution layer (see
        # _model_allowed_for_path) and resync the client's selector to the
        # chat's real model instead of applying/persisting the poison. The
        # read → validate → write is ONE chat-lane job, so a pump starting
        # meanwhile binds after the write, and nothing interleaves between
        # the check and the persist.
        if cid:
            _mcid, _magent = cid, self.agent_name or ""
            _msid = (self.session_id or "") if bound else ""

            def _model_job() -> tuple[dict, str, bool, str]:
                rec = task_store.get_chat(_mcid) or {}
                path = rec.get("execution_path") or resolve_execution_path(
                    rec.get("agent") or _magent
                )
                if not _model_allowed_for_path(new_model, path):
                    return rec, path, False, ""
                # An engine that pins its model provider at session start
                # (Codex: model_provider in config.toml) cannot cross from a
                # local endpoint to the vendor or back on a live session —
                # refuse and keep the chat's model.
                _pcaps = get_layer_capabilities(path)
                if _msid and _pcaps and _pcaps.behaviour.provider_pinned_per_session:
                    blocker = _provider_switch_blocker(_msid, new_model, layer=path)
                    if blocker:
                        return rec, path, False, blocker
                task_store.update_chat(_mcid, model=new_model)  # persisted even before a session exists
                return rec, path, True, ""

            chat_rec, chat_path, applied, blocker = await chat_writer.submit(
                _mcid, _model_job, label="model_change",
            )
            if not applied:
                logger.warning(
                    "WS dashboard model change REFUSED: model=%s "
                    "(%s) "
                    "(chat=%s) — keeping %r",
                    new_model, blocker or 'not a ' + chat_path + ' model', cid,
                    chat_rec.get('model', '')
                )
                if blocker:
                    await self._send_error(blocker)
                await self._send({
                    "type": wire.MODEL_CHANGED,
                    "model": chat_rec.get("model", ""),
                    "chat_id": cid,
                })
                return
        if not bound or row_only:
            # Persist-only: the named chat is not the one this socket's
            # session belongs to, or that session acts for another person.
            await self._send({"type": wire.MODEL_CHANGED, "model": new_model, "chat_id": cid})
            return
        await self._send({"type": wire.MODEL_CHANGED, "model": new_model})

        if not self.session_id or not self.layer:
            # No session yet — store for when session is created via warmup
            self.deferred_model = new_model
            self.deferred_for = cid
            logger.info("WS dashboard model deferred: model=%s (no session yet)", new_model)
            return

        holder = await alive_holder(self.session_id)
        if holder is None:
            self.deferred_model = new_model
            self.deferred_for = cid
            logger.info("WS dashboard model deferred: model=%s (session not found)", new_model)
            return

        logger.info("WS dashboard model changed: session=%s, model=%s, streaming=%s", self.session_id, new_model, self.streaming)

        # Apply model change via execution layer (the engine's descriptor, per session)
        caps = holder.capabilities_for(self.session_id)
        if "set_model" in (caps.control_commands if caps.supports_control_commands else []) and self.streaming:
            # CLI path while streaming — queue for control channel
            dashboard_bind.queue_request(self, "set_model", model=new_model)
        else:
            # Direct change: CLI (not streaming) or direct-llm (always)
            try:
                await holder.change_model(self.session_id, new_model)
            except Exception as e:  # noqa: BLE001  # a change the engine refuses is logged, the chat keeps its session
                logger.warning("Model change error: %s", e)

    async def _handle_execution_mode_change(self, msg: dict):
        """Persist the per-chat interactive toggle.

        This handler is persist-only: it writes ``chats.execution_mode``
        ('interactive' or '' for headless ``-p``) so the choice survives a
        reload/resume before the next send (the warmup then spawns the chosen
        mode). It deliberately does NOT touch a live session — switching an
        already-running chat is the kill+rewarm, and the dashboard locks
        the toggle while a session is live. ``chat_id`` names the chat and a
        frame without one persists nothing: the dashboard sends none for a
        brand-new chat (its mode rides the first warmup), and the
        connection's bound chat_id is the LAST chat opened on this socket,
        not the one being viewed — falling back to it rewrote the previous
        chat's mode."""
        # Accepted: "interactive" (on), "-p" (explicit headless — OVERRIDES an
        # interactive per-agent default, which "" cannot, since "" falls through to
        # the agent default in the resolver), "" (unset → follow the default).
        new_mode = msg.get("execution_mode", "") or ""
        if new_mode not in ("", "interactive", "-p"):
            await self._send_error(f"Invalid execution_mode: {new_mode}")
            return
        cid = msg.get("chat_id")
        if cid:
            if await self._open_chat_by_id(cid, echo="execution_mode") is None:
                return
            # A lane job, awaited before the ack: a warmup reading the row
            # after the ack must see the new mode.
            await chat_writer.submit(
                cid, functools.partial(task_store.update_chat, cid, execution_mode=new_mode),
                label="exec_mode_persist",
            )
            await self._send({"type": wire.EXECUTION_MODE_CHANGED, "execution_mode": new_mode,
                              "chat_id": cid})
            return
        await self._send({"type": wire.EXECUTION_MODE_CHANGED, "execution_mode": new_mode})

    async def _handle_switch_execution_mode(self, msg: dict):
        """Live toggle: switch a LIVE chat
        between interactive and headless ``-p``. Kills the current session
        (keeping the JSONL → resumable), reloads the conversation into the client,
        then re-warms in the target mode resuming the same conversation. The
        dashboard confirms first + defers while a ``-p`` turn streams; the
        interactive ``close()`` tails the transcript so the swapped-in ``-p``
        history is populated. Falls back to persist-only when nothing is live."""
        # Accepted: "interactive" (on) + "-p" (explicit headless — what the toggle
        # sends for OFF, to override an interactive per-agent default; "" can't,
        # it resolves back to the agent default) + "" (unset). Without "-p"
        # here the OFF switch was rejected (WS error, no re-warm) → the terminal
        # stayed and nothing happened — for BOTH Claude and Codex.
        new_mode = msg.get("execution_mode", "") or ""
        if new_mode not in ("", "interactive", "-p"):
            await self._send_error(f"Invalid execution_mode: {new_mode}")
            return
        # The frame names its chat; the connection's bound chat_id is the last
        # chat opened on the socket, never a substitute (see the persist handler).
        cid = msg.get("chat_id")
        chat = await self._open_chat_by_id(cid, echo="execution_mode") if cid else {}
        if chat is None:
            return
        if not cid or not chat:
            await self._handle_execution_mode_change(msg)  # nothing live → just persist
            return
        old_sid = chat.get("session_id") or (self.session_id if cid == self.chat_id else None)
        # Killing a live terminal drives it: a read-only viewer of someone
        # else's terminal may not (the rule a permission answer follows). The
        # close below ends every terminal of the chat, so the chat's live
        # terminal is the one judged, whatever id the row holds.
        live = interactive_session.find_live_for_chat(cid)
        if live is not None and not live.may_drive(self.user_sub):
            await self._send_pty_read_only(live)
            await self._echo_pick(cid, "execution_mode", chat)
            return
        # The warm-up below would start another person's own chat as this one.
        if said := self._not_theirs_to_start(chat):
            await self._send_error(said)
            await self._echo_pick(cid, "execution_mode", chat)
            return
        # The close below would end another person's background work.
        if said := await dashboard_turn_lock.work_line(self, cid, pick=True):
            await dashboard_turn_lock.refuse(self, cid, said, None)
            await self._echo_pick(cid, "execution_mode", chat)
            return

        # Persist the target so the re-warm resolves to it.
        await chat_writer.submit(
            cid, functools.partial(task_store.update_chat, cid, execution_mode=new_mode),
            label="exec_mode",
        )

        # Close the live session where it runs, keeping the conversation
        # resumable: a terminal's close tails its transcript into the rows, a
        # headless process goes with its turn (the dashboard's confirm says
        # the switch stops the current response).
        if old_sid:
            try:
                await chat_rebuild.close_chat_session(
                    {**chat, "session_id": old_sid}, reason="mode-switch",
                    require_idle=False, lock=False)
            except Exception:  # noqa: BLE001  # the old session's teardown on a switch that already happened
                logger.warning("switch: closing the session failed for chat=%s", cid, exc_info=True)
            if cid == self.chat_id:
                self.session_id = None
        self._detach_pty_viewer()

        # The history (the interactive close() tailed it), then the warm-up in
        # the target mode, resuming the conversation.
        await dashboard_restart.history_and_rewarm(
            self, cid, chat, execution_mode=new_mode, theme=msg.get("theme", ""))

    def _not_theirs_to_start(self, chat: dict | None) -> str:
        """Why a door that closes ``chat``'s session and starts its next one
        may not, for this person: the warm-up's own rule
        (``_rewarm_chat_allowed``), in words that hold while the session
        still runs, "" when it may."""
        from ws.dashboard import _rewarm_chat_allowed
        from ws.dashboard_session_rules import not_theirs_to_change
        if not chat or _rewarm_chat_allowed(chat, chat.get("id") or "", self.user_sub or "", self.user_agents,
                                            admin=roles.is_admin(self.user_role)):
            return ""
        return not_theirs_to_change(chat)

    async def _handle_implement_plan(self, msg: dict):

        plan_path = msg.get("plan_path", "")
        mode = msg.get("mode") or AUTO_REVIEW_MODE
        if not plan_path:
            await self._send_error("plan_path required")
            return
        if mode not in PERMISSION_MODES:
            await self._send_error(f"Invalid mode: {mode}")
            return
        # It closes the chat's session on purpose and starts one: from its
        # first await to the new session's bind it holds the chat for its
        # person, as a press does, so no turn starts in between. The claim is
        # refused while any turn runs on the chat, the person's own included
        # (a second tab), and while another starter holds it.
        held: tuple | None = None
        if self.chat_id:
            held, why = await dashboard_turn_lock.claim_for_press(self, self.chat_id)
            if held is None:
                await self._send_error(why)
                return
        try:
            await self._implement_plan_held(plan_path, mode)
        finally:
            if held is not None:
                held[0].release(held[1])

    async def _implement_plan_held(self, plan_path: str, mode: str) -> None:
        """``_handle_implement_plan`` under the chat's claim."""
        # It closes the bound session and starts one in the chosen mode: the
        # same authority as driving the chat.
        if await self._deny_task_continue(self.chat_id):
            return
        # Refused before the close: nothing is lost, and the plan waits.
        if refused := work_gate.refusal(self.agent_name or ""):
            await self._refuse_input(refused, plan_path=plan_path)
            return
        if drain.holding():
            await self._refuse_input(drain.refusal(wire.PLATFORM_UPDATING), plan_path=plan_path)
            return
        # The close below ends every terminal of the chat: the chat's live
        # terminal is the one judged, whatever id the socket is bound to.
        live = interactive_session.find_live_for_chat(self.chat_id or "")
        if live is not None and not await self._may_drive_terminal(live):
            return
        # The start below would build another person's own chat as this one,
        # and the close would end another person's background work.
        if self.chat_id:
            if said := self._not_theirs_to_start(await run_db(task_store.get_chat, self.chat_id)):
                await self._send_error(said)
                return
            if said := await dashboard_turn_lock.work_line(self, self.chat_id, press=True):
                await dashboard_turn_lock.refuse(self, self.chat_id, said, None)
                return

        # Close the bound session: a live terminal of the chat through its own
        # close, anything else through the layer that holds it, and what a
        # dead id still holds (its seat and its slot) is given back.
        if self.session_id and self.layer:
            await chat_rebuild.close_chat_session(
                {"id": self.chat_id or "", "session_id": self.session_id},
                reason="implement-plan", require_idle=False, lock=False,
                drop_away=True, unheld_too=True)

        # Preserve model from current chat (the row and the agent's default
        # read in one job, off the loop)
        _pcid, _pagent = self.chat_id, self.agent_name

        def _chat_and_model() -> tuple[dict | None, str]:
            rec = task_store.get_chat(_pcid) if _pcid else None
            return rec, (rec or {}).get("model", "") or config.get_cli_model(_pagent)

        chat_rec, chat_model = await run_db(_chat_and_model)

        # Create new session via _create_or_resume_session (acquires slot)
        chat_exec_path = (chat_rec or {}).get("execution_path", "")
        # The picked mode as the chat's engine offers it (Auto on Direct LLM
        # implements in Ask).
        mode = chat_mode_for_path(mode, resolve_execution_path(self.agent_name, chat_exec_path))
        new_session_id = str(uuid.uuid4())
        try:
            await self._create_or_resume_session(
                new_session_id, self.agent_name, mode, resume=False,
                model=chat_model, exec_path=chat_exec_path,
                chat_id=cast("str", self.chat_id),
            )
        except Exception as e:  # noqa: BLE001  # the client gets the error whatever the session start raised
            await self._send_error(f"Failed to create implementation session: {e}")
            return
        _icid = cast("str", self.chat_id)
        await chat_writer.submit(
            _icid,
            functools.partial(task_store.update_chat, _icid, session_id=self.session_id,
                              permission_mode=mode),
            label="implement_plan",
        )

        await self._send({
            "type": wire.WARMUP_READY,
            "session_id": self.session_id,
            "chat_id": self.chat_id,
            "mode": mode,
            "model": chat_model,
        })
        logger.info("WS dashboard implement plan: new session=%s, plan=%s, model=%s", self.session_id, plan_path, chat_model)
