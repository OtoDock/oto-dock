"""Pictures and files an MCP tool returns, kept in the workspace and shown in
the chat.

A manifest names the tools whose results matter to the person
(``result_files: {"tools": [...], "subdir": "maps"}``).
For such a tool each picture (an MCP ``image`` block) and
each embedded resource blob of the result is saved under ``subdir`` of the
session's workspace and shown in the chat the way ``display_images`` and
``send_file`` show theirs, with the result's text as the caption; the agent
gets one line naming the paths. Nothing else is parsed: base64 inside a
server's own JSON text stays the server's business.

The three engines hand the result over in three places, and each calls
``keep`` once per result: the Claude CLI's PostToolUse hook
(``/v1/hooks/tool-result``, whose answer carries the line back to the
agent; the CLI hands a hook pictures only, it saves any other blob itself),
the Codex app-server's completed ``mcpToolCall`` item (the pump's
TOOL_RESULT branch; the agent is not told) and the Direct LLM loop (the line
joins the tool's text; an Anthropic model also sees the pictures).

Every check is here: the opt-in, the caps, the decode check of a picture,
the folder the session's own write rights admit, the file name (the tool's,
never the model's text). ``keep`` never raises to its caller.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import io
import logging
import mimetypes
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import cast
from urllib.parse import unquote, urlsplit

from core import background, plain_words
from ws import wire_events as wire

logger = logging.getLogger("otodock.result-files")

# One file's limit: the figure image-search-mcp's ``save_image`` downloads
# with (its own process; the number is shared, not the constant).
MAX_FILE_BYTES = 15 * 1024 * 1024
# A result's limits: past either, the remaining blocks reach the model only.
MAX_RESULT_BYTES = 30 * 1024 * 1024
MAX_FILES_PER_RESULT = 8
# A picture decoded whole for its chat copy (the pasted-photo rule).
MAX_PICTURE_PIXELS = 50_000_000
# The chat copies ride inline in the chat's history (as display-mcp's do):
# the longest side display-mcp keeps, a small picture as it came (a map's
# text stays sharp), an animation as it came up to its limit, a large copy
# as JPEG, and at most this much of a result's copies in the chat.
CHAT_COPY_MAX_DIM = 1568
CHAT_COPY_AS_IS_BYTES = 1536 * 1024
CHAT_COPY_ANIMATION_BYTES = 3 * 1024 * 1024
CHAT_COPY_PNG_BYTES = 2 * 1024 * 1024
CHAT_INLINE_BUDGET = 8 * 1024 * 1024
# How long ``keep`` waits for a paired machine to take the files; the push
# runs on after that, and a file it could not deliver reaches the machine at
# its next sync (the platform copy is the newer).
PUSH_WAIT_S = 4.0
CAPTION_MAX = 300
LINE_MAX = 2000
# One result decodes at a time per pair: a 50 MP picture is ~200 MB decoded.
_DECODES = asyncio.Semaphore(2)

#: Decoded picture format → (mime, extension). Nothing else is a picture.
PICTURE_FORMATS = {
    "PNG": ("image/png", ".png"),
    "JPEG": ("image/jpeg", ".jpg"),
    "MPO": ("image/jpeg", ".jpg"),
    "WEBP": ("image/webp", ".webp"),
    "GIF": ("image/gif", ".gif"),
}
# MCP content block kinds (the MCP schema's, not the platform's frames).
_TEXT = "text"
_IMAGE = "image"
_RESOURCE = "resource"
_BINARY_KINDS = (_IMAGE, _RESOURCE)
_IMAGE_MIME_PREFIX = "image/"
_MCP_TOOL_PREFIX = "mcp__"


def _split_mcp_tool(tool_name: str) -> tuple[str, str] | None:
    """``(server key, tool)`` of ``mcp__<server key>__<tool>``, the name every
    engine gives an MCP tool: the key ends at the first ``__`` after its
    first character, both halves non-empty. A loop, not a regex: a regex
    with two open-ended groups backtracks over a long run of underscores."""
    if not tool_name.startswith(_MCP_TOOL_PREFIX):
        return None
    rest = tool_name[len(_MCP_TOOL_PREFIX):]
    cut = rest.find("__", 1)
    if cut < 1 or cut + 2 >= len(rest):
        return None
    return rest[:cut], rest[cut + 2:]

# The texts the Claude CLI adds to an MCP result it hands the model (CLI
# 2.1.289): the pointer after an image (``[Image: source: <config dir>/…/
# tool-results/mcp-<server>-blob-….png]``) and the line before a resource's
# picture (``[Resource from <server> at <uri>]``). The CLI's, not the
# server's: never a caption.
_CLI_TEXT_RE = re.compile(
    r"^\[(Image: source: [^\]\n]*tool-results[/\\][^\]\n]*"
    r"|Resource from [^\]\n]* at [^\]\n]*)\]$")
_URL_RE = re.compile(r"https?://[^\s<>\"'`]+")
_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_TOOL_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,8}$")
_WS_RE = re.compile(r"\s+")
# A size group closing a tool's text ("Map generated (67917 bytes, 640x480)"):
# the byte count tells a person nothing, the dimensions stay. Matched within
# the text's last ``_SIZE_TAIL_SPAN`` characters only.
_SIZE_TAIL_RE = re.compile(r"\s*\(\d{1,3}(?:,?\d{3})* bytes(?:, (\d+ ?[x×] ?\d+))?\)$")
_SIZE_TAIL_SPAN = 80
_NAME_TRIES = 20

#: The owner of the pushes and the file hooks of saved results; one still
#: running past ``PUSH_WAIT_S`` goes on as the starter's (``core.background``).
PUSH_OWNER = "result-files"


@dataclass(frozen=True)
class Blob:
    """One binary block of a tool result, engine-neutral. ``data`` is the
    base64 text as delivered, empty for a block the hook script left behind
    (``skipped_bytes`` says how large it was)."""
    kind: str               # "image" | "resource"
    mime: str
    data: str
    name_hint: str = ""
    skipped_bytes: int = 0


@dataclass
class Kept:
    """What ``keep`` did: the line for the agent, the chat copies of the
    pictures (``{"base64", "media_type"}``, for a model that sees them) and
    the saved paths as the session names them."""
    line: str
    vision: list[dict] = field(default_factory=list)
    saved: list[str] = field(default_factory=list)


@dataclass
class _Outcome:
    blob: Blob
    picture: bool = False
    rel: str = ""                 # agents-root relative, when written
    shown_as: str = ""            # the session's own path form
    chat_b64: str = ""
    chat_mime: str = ""
    reason: str = ""              # why it was not kept, or not written
    not_in_chat: str = ""         # why a kept picture is not in the chat
    in_chat: bool = False         # a gallery or card for it reached the chat


# ---------------------------------------------------------------------------
# The engines' shapes
# ---------------------------------------------------------------------------

def blobs_of(blocks) -> list[Blob]:
    """The binary blocks of a tool result, in order. Takes the MCP shapes
    (``{"type": "image", "data", "mimeType"}``, ``{"type": "resource",
    "resource": {"uri", "mimeType", "blob"}}``), the Claude CLI's
    (``{"type": "image", "source": {"type": "base64", "media_type",
    "data"}}``) and the hook script's stand-in for a block it did not send
    (``{"type": …, "skipped_bytes": n}``). A text resource, a link or any
    other block is not a file."""
    out: list[Blob] = []
    for b in blocks or []:
        if not isinstance(b, dict) or b.get("type") not in _BINARY_KINDS:
            continue
        kind = b["type"]
        skipped = b.get("skipped_bytes")
        if isinstance(skipped, int) and skipped > 0:
            out.append(Blob(kind=kind, mime=str(b.get("mime") or ""), data="",
                            skipped_bytes=skipped))
        elif kind == _IMAGE:
            src = b.get("source")
            if isinstance(src, dict) and src.get("type") == "base64":
                data, mime = src.get("data"), src.get("media_type")
            else:
                data, mime = b.get("data"), b.get("mimeType")
            if isinstance(data, str) and data:
                out.append(Blob(kind=kind, mime=str(mime or ""), data=data))
        else:
            res = b.get("resource")
            data = res.get("blob") if isinstance(res, dict) else None
            if isinstance(data, str) and data:
                res = cast("dict", res)
                hint = res.get("name") if isinstance(res.get("name"), str) else ""
                out.append(Blob(kind=kind, mime=str(res.get("mimeType") or ""),
                                data=data, name_hint=hint or str(res.get("uri") or "")))
    return out


def text_of(blocks) -> str:
    """The result's own text: its text blocks, the Claude CLI's own lines
    left out."""
    parts = []
    for b in blocks or []:
        if isinstance(b, dict) and b.get("type") == _TEXT:
            t = b.get(_TEXT)
            if isinstance(t, str) and t and not _CLI_TEXT_RE.match(t.strip()):
                parts.append(t)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# The opt-in
# ---------------------------------------------------------------------------

def opted_in(tool_name: str):
    """``(manifest, tool)`` when ``mcp__<server key>__<tool>`` belongs to an
    MCP whose ``result_files`` names the tool, else None. The server key is
    the manifest's ``server_name`` (Codex's sanitised form of it too); the
    manifest the key names decides, never another MCP's list."""
    named = _split_mcp_tool(tool_name or "")
    if named is None:
        return None
    key, tool = named
    from core.layers.codex.tool_names import sanitized_server_name
    from services.mcp import mcp_registry
    exact = sanitized = None
    for m in mcp_registry.get_all_manifests().values():
        server = m.server_name or m.name
        if server == key:
            exact = m
            break
        if sanitized is None and sanitized_server_name(server) == key:
            sanitized = m
    manifest = exact or sanitized
    decl = getattr(manifest, "result_files", None) if manifest is not None else None
    if decl is None or tool not in decl.tools:
        return None
    return manifest, tool


# ---------------------------------------------------------------------------
# Keep
# ---------------------------------------------------------------------------

async def keep(session_id: str, tool_name: str, blobs: list[Blob], text: str = "", *,
               is_error: bool = False, wait_for_push: bool = True) -> Kept | None:
    """Save and show the binary blocks of one result of ``tool_name``.
    None when the tool is not opted in, the call failed, the result holds
    no binary block, or the session is unknown: the caller then changes
    nothing. ``wait_for_push`` holds the answer up to ``PUSH_WAIT_S`` while
    a paired machine takes the files (the agent reads the line next); a
    caller with no line to answer lets the push run on."""
    if not blobs or is_error:
        return None
    hit = opted_in(tool_name)
    if hit is None:
        return None
    manifest, tool = hit
    from core.session.session_state import get_session_security
    from services.mcp.mcp_manifest_parse import result_files_subdir_ok
    ctx = get_session_security(session_id)
    subdir = manifest.result_files.subdir
    if ctx is None or not result_files_subdir_ok(subdir):
        return None
    try:
        async with _DECODES:
            outcomes = await asyncio.to_thread(_save, ctx, subdir, tool, blobs)
        await _push(session_id, ctx, outcomes, wait=wait_for_push)
        await _show(session_id, ctx, outcomes, text)
        return _kept(outcomes)
    except Exception:
        logger.exception("result files of %s in %s failed", tool_name, session_id[:8])
        return None


async def keep_blocks(session_id: str, tool_name: str, blocks, text: str = "", *,
                      is_error: bool = False) -> Kept | None:
    """``keep`` for a caller holding the raw content blocks and no line to
    answer (the pump on a Codex result): the push to a paired machine runs
    on without holding the stream."""
    return await keep(session_id, tool_name, blobs_of(blocks), text,
                      is_error=is_error, wait_for_push=False)


def _save(ctx, subdir: str, tool: str, blobs: list[Blob]) -> list[_Outcome]:
    """Decode, check, copy for the chat and write (a worker thread). Each
    block gets an outcome; a block past a cap or failing the check is left
    to the model."""
    import config
    from services.mcp.mcp_output_relocation import (
        session_workspace_dir,
        session_workspace_shown,
    )
    agents_root = Path(os.path.realpath(config.AGENTS_DIR))
    dest_dir = agents_root / safe_rel(session_workspace_dir(ctx), config.AGENTS_DIR) / subdir
    shown_dir = f"{session_workspace_shown(ctx)}/{subdir}"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    tool_part = _TOOL_UNSAFE.sub("_", tool)[:64] or "tool"
    no_write = _write_refusal(ctx, dest_dir / f"{tool_part}.bin")
    folder_made = False
    outcomes: list[_Outcome] = []
    total = kept = inline = 0
    for blob in blobs:
        o = _Outcome(blob=blob)
        outcomes.append(o)
        size = blob.skipped_bytes or _decoded_size(blob.data)
        if kept >= MAX_FILES_PER_RESULT:
            o.reason = f"over the {MAX_FILES_PER_RESULT} files a result may keep"
            continue
        if size > MAX_FILE_BYTES:
            o.reason = f"{_mb(size)}, over the {_mb(MAX_FILE_BYTES)} limit"
            continue
        if total + size > MAX_RESULT_BYTES:
            o.reason = f"over the {_mb(MAX_RESULT_BYTES)} a result may keep"
            continue
        raw = _decode(blob.data)
        if raw is None:
            o.reason = "not valid base64"
            continue
        checked = _check_picture(raw) if (
            blob.kind == _IMAGE or blob.mime.lower().startswith(_IMAGE_MIME_PREFIX)) else None
        if isinstance(checked, tuple):
            ext = checked[1]
            o.picture = True
            o.chat_b64, o.chat_mime = _chat_copy(raw, checked[0])
            if inline + len(o.chat_b64) > CHAT_INLINE_BUDGET:
                o.chat_b64 = o.chat_mime = ""
                o.not_in_chat = "past what one result shows in the chat"
            inline += len(o.chat_b64)
            tail = ""
        elif blob.kind == _IMAGE:
            o.reason = checked or "not a png, jpeg, webp or gif picture"
            continue
        else:
            # A blob, an image/* one Pillow does not keep (svg, tiff) too.
            hint = _name_hint(blob.name_hint)
            stem, suffix = os.path.splitext(hint)
            ext = suffix if _EXT_RE.match(suffix) else _ext_for(blob.mime)
            tail = f"-{stem}" if stem else ""
        total += len(raw)
        kept += 1
        if not no_write and not folder_made:
            no_write = _make_folder(agents_root, dest_dir)
            folder_made = True
        if no_write:
            o.reason = no_write
            continue
        written, why = _write_new(agents_root, dest_dir, tool_part, stamp, tail, ext, raw)
        if not written:
            o.reason = why
            continue
        o.rel = safe_rel(dest_dir / written, agents_root)
        o.shown_as = f"{shown_dir}/{written}"
    return outcomes


def _write_refusal(ctx, probe: Path) -> str:
    """Why this session may not write its workspace folder, or ""."""
    from auth.path_policy import check_host_path_access
    if getattr(ctx, "read_only", False):
        return "a check's judge keeps no files"
    if not check_host_path_access(probe, ctx, writing=True).allowed:
        return "this session cannot write its workspace"
    return ""


def _decoded_size(data: str) -> int:
    n = len(data)
    return n * 3 // 4 - data[-2:].count("=") if n else 0


def _decode(data: str) -> bytes | None:
    try:
        return base64.b64decode("".join(data.split()), validate=True)
    except (binascii.Error, ValueError):
        return None


def _mb(n: int) -> str:
    return f"{n / (1024 * 1024):.0f} MB" if n >= 1024 * 1024 else f"{max(1, n // 1024)} KB"


def _check_picture(raw: bytes):
    """``(mime, ext)`` of a picture this platform keeps, or the reason it is
    not one: the decoded format decides, never the declared mime."""
    from PIL import Image
    try:
        with Image.open(io.BytesIO(raw)) as img:
            fmt = (img.format or "").upper()
            if fmt not in PICTURE_FORMATS:
                return "not a png, jpeg, webp or gif picture"
            w, h = img.size
            if w * h > MAX_PICTURE_PIXELS:
                return f"{w}x{h} is too many pixels"
            img.verify()
    except Exception:  # noqa: BLE001  # Pillow on a tool's file raises anything from a decoder
        return "not a png, jpeg, webp or gif picture"
    return PICTURE_FORMATS[fmt]


def _chat_copy(raw: bytes, mime: str) -> tuple[str, str]:
    """The picture as the chat carries it (base64 inline, as display-mcp's
    ``_resize_and_encode`` does): small ones and short animations as they
    came, else the first frame with its longest side cut to 1568, PNG with
    transparency (JPEG when that is still large), JPEG q85 without."""
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(raw)) as img:
        w, h = img.size
        animated = bool(getattr(img, "is_animated", False))
        if animated and len(raw) <= CHAT_COPY_ANIMATION_BYTES:
            return base64.b64encode(raw).decode("ascii"), mime
        if not animated and max(w, h) <= CHAT_COPY_MAX_DIM and len(raw) <= CHAT_COPY_AS_IS_BYTES:
            return base64.b64encode(raw).decode("ascii"), mime
        img.seek(0)
        frame = ImageOps.exif_transpose(img)
        if max(frame.size) > CHAT_COPY_MAX_DIM:
            frame.thumbnail((CHAT_COPY_MAX_DIM, CHAT_COPY_MAX_DIM), Image.LANCZOS)  # type: ignore[attr-defined]  # Pillow sets its module-level resampling aliases with setattr at import; its annotations declare Image.Resampling.LANCZOS only
        buf = io.BytesIO()
        if frame.mode in ("RGBA", "LA", "PA") or "transparency" in frame.info:
            frame.convert("RGBA").save(buf, format="PNG", optimize=True)
            if buf.tell() <= CHAT_COPY_PNG_BYTES:
                return base64.b64encode(buf.getvalue()).decode("ascii"), "image/png"
            buf = io.BytesIO()
        frame.convert("RGB").save(buf, format="JPEG", quality=85, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"


def _name_hint(value: str) -> str:
    """A resource's own name for its file: the last segment of its uri
    path (or its ``name``), cut to safe characters, no leading dot, at most
    80 characters with its extension kept."""
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.netloc:
        path = parts.path if parts.path.strip("/") else parts.netloc
    else:
        path = value
    last = ""
    for seg in re.split(r"[/\\]", unquote(path)):
        if seg.strip():
            last = seg.strip()
    last = _NAME_UNSAFE.sub("_", last).lstrip("._-")
    if len(last) > 80:
        suffix = os.path.splitext(last)[1]
        suffix = suffix if _EXT_RE.match(suffix) else ""
        last = last[:80 - len(suffix)] + suffix
    return last


def _ext_for(mime: str) -> str:
    ext = mimetypes.guess_extension((mime or "").split(";")[0].strip().lower()) or ""
    return ext if _EXT_RE.match(ext) else ".bin"


def safe_rel(path: Path, root: Path) -> str:
    from services.infra import safe_fs
    return safe_fs.rel_under(str(path), str(root))


def _make_folder(root: Path, dest_dir: Path) -> str:
    """Make the result's folder once; "" or the reason no file goes there."""
    from services.infra import safe_fs
    rel_dir = safe_rel(dest_dir, root)
    try:
        safe_fs.mkdirs_beneath(root, rel_dir)
    except OSError as e:
        logger.warning("result files folder %s not made: %s", rel_dir, e)
        return f"the folder {dest_dir.name} could not be made"
    return ""


def _write_new(root: Path, dest_dir: Path, tool: str, stamp: str, tail: str,
               ext: str, raw: bytes) -> tuple[str, str]:
    """Write ``raw`` into ``dest_dir`` as ``<tool>-<stamp>[-n]<tail><ext>``,
    never over an existing name (probed first, the write itself exclusive).
    ``(name, "")``, or ``("", reason)``."""
    from services.infra import safe_fs
    rel_dir = safe_rel(dest_dir, root)
    for n in range(1, _NAME_TRIES + 1):
        name = f"{tool}-{stamp}{'' if n == 1 else f'-{n}'}{tail}{ext}"
        try:
            safe_fs.lstat_beneath(root, f"{rel_dir}/{name}")
            continue
        except FileNotFoundError:
            pass
        except OSError:
            continue
        try:
            safe_fs.atomic_write_beneath(root, f"{rel_dir}/{name}", raw, exclusive=True)
            return name, ""
        except FileExistsError:
            continue
        except OSError as e:
            logger.warning("result file %s/%s not written: %s", rel_dir, name, e)
            return "", "the file could not be written"
    return "", "no free file name"


async def _push(session_id: str, ctx, outcomes: list[_Outcome], *, wait: bool) -> None:
    """A paired machine's session gets the files in its synced folder."""
    rels = [o.rel for o in outcomes if o.rel]
    if not rels:
        return
    from core.remote import remote_file_flow
    if not remote_file_flow.is_remote_session(session_id):
        return
    prefix = f"{ctx.agent}/"
    tasks = []
    for rel in rels:
        if not rel.startswith(prefix):
            continue
        tasks.append(background.spawn(remote_file_flow.push_back(session_id, rel[len(prefix):]),
                                      name="push-back", owner=PUSH_OWNER, at_stop=background.FINISH))
    if tasks and wait:
        await asyncio.wait(tasks, timeout=PUSH_WAIT_S)


async def _show(session_id: str, ctx, outcomes: list[_Outcome], text: str) -> None:
    """One gallery for the result's pictures, one card per other file, on
    the queue of the pump that renders the session (a meeting
    participant's goes to the meeting's)."""
    from core.session.session_state import (
        get_meeting_session_info,
        get_permission_queue,
    )
    from services.sharing.chat_snapshot import redact_tokens
    info = get_meeting_session_info(session_id)
    queue = get_permission_queue(info["pump_session_id"] if info else session_id)
    clean = redact_tokens(text)
    caption, link = _caption(clean), _link(clean)
    pictures = [o for o in outcomes if o.picture and o.chat_b64]
    if pictures:
        await queue.put({"event_type": wire.IMAGES, "images": [{
            "url": "", "image_data": o.chat_b64, "mime_type": o.chat_mime,
            "caption": caption if i == 0 else "",
            "attribution": f"Saved as {o.shown_as}" if o.shown_as else "",
            "link_url": link, "download_url": "",
        } for i, o in enumerate(pictures)]})
        for o in pictures:
            o.in_chat = True
    for o in outcomes:
        if o.picture or not o.rel:
            continue
        card = await _file_card(session_id, ctx, o, caption, info)
        if card is not None:
            await queue.put(card)
            o.in_chat = True
        else:
            o.not_in_chat = "this session's client shows no files"


async def _file_card(session_id: str, ctx, o: _Outcome, caption: str, info) -> dict | None:
    """The card ``/v1/hooks/file`` puts in the chat: a durable media token
    for the saved file when the session's adapter serves downloads."""
    import secrets

    import config
    from adapters import get_adapter, get_session_adapter
    from core.session import session_kind
    from storage import database as task_store
    from storage.pg import run_db
    adapter = get_adapter(session_kind.DASHBOARD.name) if info else get_session_adapter(session_id)
    if adapter is None:
        return None
    path = Path(await asyncio.to_thread(os.path.realpath, config.AGENTS_DIR)) / o.rel
    download_url = ""
    if getattr(adapter, "serves_file_downloads", False):
        chat_id = (info or {}).get("parent_chat_id") or ""
        if not chat_id:
            chat = await run_db(task_store.get_chat_by_session, session_id)
            chat_id = chat["id"] if chat else ""
        token = secrets.token_urlsafe(32)
        await run_db(
            task_store.create_media_token, token, str(path),
            media_kind="file", chat_id=chat_id or None, session_id=session_id,
            cache_owned=False, expires_at="", agent=ctx.agent,
        )
        download_url = f"/v1/media/{token}?download=1"
    return await adapter.handle_file_display(session_id, path, path.name, caption, download_url)


def _caption(text: str) -> str:
    one = _WS_RE.sub(" ", text or "").strip()
    head, tail = one[:-_SIZE_TAIL_SPAN], one[-_SIZE_TAIL_SPAN:]
    one = (head + _SIZE_TAIL_RE.sub(lambda m: f" ({m.group(1)})" if m.group(1) else "", tail)).strip()
    return one if len(one) <= CAPTION_MAX else one[:CAPTION_MAX - 1].rstrip() + "…"


def _link(text: str) -> str:
    m = _URL_RE.search(text or "")
    if not m:
        return ""
    url = m.group(0).rstrip(".,;:!?)]}")
    return url if len(url) <= 2048 else ""


def _kept(outcomes: list[_Outcome]) -> Kept:
    """The line the agent reads: what was saved where and shown, and why
    any other block of the result was not."""
    kept_outcomes = [o for o in outcomes if o.shown_as]
    saved = [o.shown_as for o in kept_outcomes]
    shown = sum(1 for o in kept_outcomes if o.in_chat)
    vision = [{"base64": o.chat_b64, "media_type": o.chat_mime}
              for o in outcomes if o.picture and o.chat_b64]
    parts = []
    if saved:
        one = len(saved) == 1
        # "showed" only for what reached the chat: a block line below says
        # why the rest did not.
        if shown == len(saved):
            tail = (" and showed it" if one else " and showed them") + " to the user in the chat."
        elif shown:
            tail = f" and showed {shown} of them to the user in the chat."
        else:
            tail = "."
        parts.append("The platform saved this result's "
                     + ("file as " if one else f"{len(saved)} files as ")
                     + ", ".join(saved) + tail)
    for i, o in enumerate(outcomes, 1):
        what = "picture" if o.picture or o.blob.kind == _IMAGE else "file"
        if o.reason and o.picture and o.chat_b64:
            parts.append(f"Block {i} ({what}) is shown in the chat but not saved: {o.reason}.")
        elif o.reason:
            parts.append(f"Block {i} ({what}) is not kept: {o.reason}.")
        elif o.not_in_chat:
            parts.append(f"Block {i} ({what}) is saved but not shown: {o.not_in_chat}.")
    line = " ".join(parts)
    if len(line) > LINE_MAX:
        line = line[:LINE_MAX - 1] + "…"
    return Kept(line=line, vision=vision, saved=saved)


# ---------------------------------------------------------------------------
# A Docker tool's declared files (``server.jobs``, ``services/containers/door_jobs``)
# ---------------------------------------------------------------------------

#: The files one answer may declare.
DECLARED_MAX = 8
_DECLARED_PATH_MAX = 1024

NOT_SAVED_GONE = "The file {name} was not saved, because {person} no longer has this agent."
NOT_SAVED_PLACE = "The file {name} was not saved, because {person} may not save files in that place now."
NOT_SAVED_SHARED = "The file {name} was not saved, because {person} may not save files from this shared chat."
NOT_SAVED_REMOVED = "The file {name} was not saved, because its job was removed."
NOT_SAVED_LEFT = "The file {name} was not saved, because the tool did not leave it where it said."
NOT_SAVED_KEPT = ("The file {name} was not saved, because OtoDock could not save it. "
                  "Its hidden copy stays in that folder for at least an hour.")

#: The wait before a save that failed by OtoDock's own fault is tried again.
SAVE_RETRY_S = 2.0

# What follows a saved file (the ``file-written`` hook's road,
# ``api/hooks/lifecycle.after_written``), handed in by that module when it
# loads: a service never imports the API layer.
_after_written = None


def on_written(fn) -> None:
    """Take the road a saved file follows (``api/hooks/lifecycle``)."""
    global _after_written
    _after_written = fn


@dataclass(frozen=True)
class _Declared:
    """One declared file: its name and its hidden temp beside it, both
    relative to the agents tree and in the call's agent."""

    path: str
    staged: str

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


def _parts_ok(rel: object) -> bool:
    from auth.request_path import has_traversal
    if (not isinstance(rel, str) or not rel or len(rel) > _DECLARED_PATH_MAX or "\\" in rel or "\x00" in rel
            or has_traversal(rel) or not _is_text(rel)):
        return False
    parts = rel.split("/")
    return len(parts) >= 2 and all(p not in ("", ".") for p in parts)


def _is_text(value: str) -> bool:
    """A lone surrogate (a name that is no text, sent as a JSON escape) has
    no UTF-8 form: no file is saved under it and no row stores it."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _shown(entry: object) -> str:
    """A declared file's name as a sentence of OtoDock's quotes it."""
    path = entry.get("path") if isinstance(entry, dict) else None
    name = path.rsplit("/", 1)[-1] if isinstance(path, str) else ""
    return plain_words.one_line(name, 120) or "a file"


def _shaped(entries: list, agent: str) -> tuple[list[_Declared], list[str]]:
    """The entries that keep the shape rule (both paths in the call's agent,
    the temp beside its file under the platform's own temp name for it), and
    the names of those that do not. Read before any identity: a name that
    breaks it is never removed."""
    from services.infra import safe_fs
    good: list[_Declared] = []
    broken: list[str] = []
    for i, entry in enumerate(entries):
        path = entry.get("path") if isinstance(entry, dict) else None
        staged = entry.get("staged") if isinstance(entry, dict) else None
        if i >= DECLARED_MAX or not _parts_ok(path) or not _parts_ok(staged):
            broken.append(_shown(entry))
            continue
        assert isinstance(path, str) and isinstance(staged, str)
        folder, _, file_name = path.rpartition("/")
        staged_folder, _, staged_name = staged.rpartition("/")
        if (not agent or path.split("/", 1)[0] != agent or folder != staged_folder
                or not safe_fs.is_partial_of(staged_name, file_name)):
            broken.append(_shown(entry))
            continue
        good.append(_Declared(path, staged))
    return good, broken


def _remove_staged(files: list[_Declared]) -> None:
    """The hidden temps of files that are not saved go (a temp that kept the
    shape rule only)."""
    import config
    from services.infra import safe_fs
    for f in files:
        try:
            safe_fs.unlink_beneath(config.AGENTS_DIR, f.staged, missing_ok=True)
        except OSError as e:
            logger.info("result files: the hidden file %s could not be removed: %s", f.staged, type(e).__name__)


def _rename_all(files: list[_Declared], ctx, who: str, done: list[str]) -> list[str]:
    """Give each declared file its name, judged for ``ctx`` now (a worker
    thread): the temp a regular file with one link, the name missing or a
    regular file, the path rule for writing (``check_host_path_access``),
    one rename with no link followed, the name read again after it. A file
    not saved loses its temp. Each saved name (agents-relative) joins
    ``done`` the moment it is saved, so a try that fails later keeps it;
    one sentence for each file not saved."""
    import stat

    import config
    from auth.path_policy import check_host_path_access
    from services.infra import safe_fs
    root = config.AGENTS_DIR
    sentences: list[str] = []
    for f in files:
        staged = safe_fs.kind_beneath(root, f.staged)
        if not staged.is_file or staged.st is None or staged.st.st_nlink != 1:
            sentences.append(NOT_SAVED_LEFT.format(name=f.name))
            _remove_staged([f])
            continue
        agent, _, rel = f.path.partition("/")
        try:
            target = (config.get_agent_dir(agent) / rel).resolve()
        except ValueError:
            target = None
        dest = safe_fs.kind_beneath(root, f.path)
        if (target is None or dest.kind not in ("missing", "file")
                or not check_host_path_access(target, ctx, writing=True).allowed):
            sentences.append(NOT_SAVED_PLACE.format(name=f.name, person=who))
            _remove_staged([f])
            continue
        try:
            safe_fs.rename_beneath(root, f.staged, f.path, replace=True)
        except OSError as e:
            logger.info("result files: %s could not take its name: %s", f.path, type(e).__name__)
            sentences.append(NOT_SAVED_LEFT.format(name=f.name))
            _remove_staged([f])
            continue
        after = safe_fs.kind_beneath(root, f.path)
        if not after.is_file or after.st is None or after.st.st_nlink != 1 or not stat.S_ISREG(after.st.st_mode):
            # The temp changed between its check and its rename.
            with contextlib.suppress(OSError):
                safe_fs.unlink_beneath(root, f.path, missing_ok=True)
            sentences.append(NOT_SAVED_LEFT.format(name=f.name))
            continue
        done.append(f.path)
    return sentences


def _refusal(why: str) -> str:
    """The sentence for each reason nobody may save
    (``tool_jobs.jobs.wake_context``)."""
    from services.tool_jobs import jobs
    return {jobs.SAVE_NO_AGENT: NOT_SAVED_GONE, jobs.SAVE_SHARED: NOT_SAVED_SHARED,
            jobs.SAVE_REMOVED: NOT_SAVED_REMOVED}.get(why, NOT_SAVED_PLACE)


async def _written(agent: str, saved: list[str], session_id: str) -> None:
    """Each saved name takes the ``file-written`` hook's road (``on_written``)."""
    if not saved or _after_written is None:
        return
    prefix = f"{agent}/"
    tasks = []
    for rel in saved:
        tasks.append(background.spawn(_after_written(agent, rel[len(prefix):], session_id=session_id),
                                      name="written", owner=PUSH_OWNER, at_stop=background.FINISH))
    await asyncio.wait(tasks, timeout=PUSH_WAIT_S)
    logger.info("result files: %d declared file(s) saved for agent %s", len(saved), agent)


async def _land(entries: list, ctx, *, agent: str, session_id: str, who: str, why: str = "",
                done: list[str] | None = None) -> tuple[list[str], list[str]]:
    """The one save of a Docker tool's declared files, for the identity
    ``ctx`` (None: nobody may save, ``why`` says which refusal it is). A
    name in ``done`` was saved by an earlier try of the same save."""
    if not entries:
        return [], []
    done = [] if done is None else done
    files, broken = _shaped(entries, agent)
    files = [f for f in files if f.path not in done]
    sentences = [NOT_SAVED_LEFT.format(name=n) for n in broken]
    if ctx is None or getattr(ctx, "read_only", False) or getattr(ctx, "agent", "") != agent:
        await asyncio.to_thread(_remove_staged, files)
        sentence = _refusal(why)
        sentences += [sentence.format(name=f.name, person=who) for f in files]
    else:
        sentences += await asyncio.to_thread(_rename_all, files, ctx, who, done)
    await _written(agent, done, session_id)
    return list(done), sentences


async def land_for_session(entries: list, *, session_id: str,
                           done: list[str] | None = None) -> tuple[list[str], list[str]]:
    """A Docker tool's declared files when its call answers inside its call:
    saved as the session that made it, by its own path rule."""
    from core.session.session_state import get_session_security
    if not entries:
        return [], []
    ctx = get_session_security(session_id)
    if ctx is None:
        # The session ended inside its call: no identity to save as and no
        # agent to read the shape by, so nothing is saved and nothing removed.
        named = set(done or ())
        names = [_shown(e) for e in entries[:DECLARED_MAX] if not isinstance(e, dict) or e.get("path") not in named]
        return list(done or ()), [NOT_SAVED_PLACE.format(name=n, person="this chat") for n in names]
    who = getattr(ctx, "display_name", "") or getattr(ctx, "username", "") or "this chat"
    return await _land(entries, ctx, agent=getattr(ctx, "agent", ""), session_id=session_id, who=who,
                       done=done)


async def land_for_job(entries: list, *, row: dict,
                       done: list[str] | None = None) -> tuple[list[str], list[str]]:
    """A Docker tool's declared files when its job answers after its hand-on:
    saved as the job's wake will run, read now (``tool_jobs.jobs.wake_context``)."""
    from services.tool_jobs import jobs
    from storage import database as task_store
    from storage.pg import run_db
    if not entries:
        return [], []
    chat = await run_db(task_store.get_chat, row["chat_id"]) if row.get("chat_id") else None
    ctx, why = await jobs.wake_context(row, chat)
    who = row.get("person_name") or row.get("set_up_by_name") or "this chat"
    return await _land(entries, ctx, agent=row["agent"], session_id=row.get("session_id") or "",
                       who=who, why=why, done=done)


async def land_declared(entries: list, *, session_id: str,
                        row: dict | None = None) -> tuple[list[str], list[str]]:
    """A Docker tool's declared files saved: as the job's wake for ``row``
    (``land_for_job``), else as the session (``land_for_session``). A save
    that fails by OtoDock's own fault is tried once more, and a file named in
    the first try counts as saved. When the second try fails too, nothing is
    removed: each hidden file stays where the tool wrote it, and the daily
    retention removes it once it is an hour old
    (``retention.PARTIAL_ORPHAN_AGE_S``); its sentence says so. The removals
    are for a refusal alone."""
    if not entries:
        return [], []
    done: list[str] = []
    for attempt in (1, 2):
        try:
            if row is not None:
                return await land_for_job(entries, row=row, done=done)
            return await land_for_session(entries, session_id=session_id, done=done)
        except Exception:
            logger.exception("result files: the save of %d declared file(s) failed (try %d)",
                             len(entries), attempt)
            if attempt == 1:
                await asyncio.sleep(SAVE_RETRY_S)
    if row is not None:
        agent, sid = row["agent"], row.get("session_id") or ""
    else:
        from core.session.session_state import get_session_security
        agent, sid = getattr(get_session_security(session_id), "agent", "") or "", session_id
    with contextlib.suppress(Exception):
        await _written(agent, done, sid)
    return list(done), kept_declared(entries, agent=agent, done=done)


def kept_declared(entries: list, *, agent: str, done: list[str] | tuple = ()) -> list[str]:
    """One sentence for each declared file a failed save left as the tool
    wrote it (a name in ``done`` was saved). A declaration that broke the
    shape rule says so; with no agent to read the shape by, each is kept."""
    if agent:
        files, broken = _shaped(entries, agent)
        return ([NOT_SAVED_LEFT.format(name=n) for n in broken]
                + [NOT_SAVED_KEPT.format(name=f.name) for f in files if f.path not in done])
    return [NOT_SAVED_KEPT.format(name=_shown(e))
            for e in entries[:DECLARED_MAX] if isinstance(e, dict) and e.get("path") not in done]


async def drop_declared(entries: list, *, agent: str, why: str = "") -> list[str]:
    """Declared files that are not saved: work a person stopped, a job that
    was removed. Their temps go (those that keep the shape rule), and with
    ``why`` one sentence each says so."""
    files, broken = _shaped(entries, agent)
    await asyncio.to_thread(_remove_staged, files)
    if not why:
        return []
    return ([NOT_SAVED_LEFT.format(name=n) for n in broken]
            + [_refusal(why).format(name=f.name, person="") for f in files])
