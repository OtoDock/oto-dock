"""A pasted photo kept for a chat: the formats and sizes it may have, the decode bound,
and its bytes landed under a fresh name in the person's photo folder."""

import logging
import uuid
from pathlib import Path

logger = logging.getLogger("otodock")


# Pasted photos: the longest side kept, and the pixel count past which a
# format that must be decoded whole (anything but JPEG, which decodes at a
# reduced scale through draft()) is refused.
_MAX_IMAGE_DIM = 1568


_MAX_FULL_DECODE_PIXELS = 50_000_000


# The picture formats a chat keeps: what a browser hands the chat as a
# picture, less SVG (JPEG's opener also reads a multi-picture JPEG, which
# reports MPO). Each decodes inside the process: Pillow is never asked to
# open another, since one of its decoders starts a program of the host. A
# picture in another format is left out, and the chat says so.
_CHAT_IMAGE_FORMATS = ("JPEG", "PNG", "GIF", "WEBP", "BMP", "TIFF", "AVIF", "ICO")


# Modes a JPEG can hold once converted to RGB; anything deeper (16-bit,
# float) is kept as PNG.
_JPEG_SAFE_MODES = {"RGB", "RGBA", "L", "LA", "1", "CMYK", "YCbCr", "P", "PA"}


def _land_photo(save_dir: Path, scope_dir: Path, ext: str, data: bytes) -> Path:
    """Write ``data`` under a fresh name in ``save_dir`` and answer its path.
    The folder is judged where it resolves: inside the person's own scope
    folder (``scope_dir``, as written) and outside the engines' state and the
    credentials. The bytes go through ``safe_fs`` beneath the agent's real
    folder (``core.agent_folder``: an agent folder that is the operator's
    link is followed there, once), so a link put on the way after the
    judgement refuses the write instead of carrying it elsewhere. Raises
    ``OSError`` when refused. Blocking."""
    import config
    from core import agent_folder
    from services import path_roles
    from services.infra import safe_fs
    agent = agent_folder.agent_holding(scope_dir)
    if not agent:
        raise PermissionError(f"no scope folder for the photo folder {save_dir}")
    root, asked = agent_folder.beneath_agent(save_dir, agent)
    in_agent = safe_fs.canonical_rel(root, asked)
    scope = agent_folder.beneath_agent(scope_dir, agent)[1]
    inside = not scope or in_agent == scope or in_agent.startswith(scope + "/")
    if (not inside or path_roles.in_session_state_dir(in_agent)
            or path_roles.is_protected_credentials_path(in_agent)):
        raise PermissionError(f"the photo folder {save_dir} is not the person's to write")
    for _ in range(3):
        name = f"img_{uuid.uuid4().hex[:8]}.{ext}"
        try:
            safe_fs.atomic_write_beneath(root, f"{in_agent}/{name}" if in_agent else name,
                                         data, mkdirs=True, exclusive=True, fsync=False)
        except FileExistsError:
            continue
        return config.get_agent_dir(agent) / in_agent / name
    raise FileExistsError(f"no free photo name in {save_dir}")


def _save_base64_image(data_url: str, save_dir: Path, *, scope_dir: Path) -> dict | None:
    """Decode a base64 data URL, resize if needed, and save to disk.

    The saved format follows the input: a JPEG stays a JPEG (q85); an image
    with transparency or a palette, or one deeper than 8 bits, is saved as a
    PNG (default compression); anything else becomes a JPEG. The re-encode
    drops every metadata block but the colour profile (EXIF, GPS, comments),
    after applying the EXIF orientation to the pixels; the profile goes too
    when the pixels change mode on the way to a JPEG.

    Args:
        data_url: Base64 data URL (data:image/...;base64,...)
        save_dir: Directory to save to. Required — caller picks the
            scope-correct location (user-scoped vs agent-scoped workspace).
        scope_dir: The person's scope folder ``save_dir`` must resolve
            inside (``_land_photo``).

    Returns:
        ``None`` on failure, otherwise a dict::

            {
                "path": str,         # absolute host path on disk
                "base64": str,       # base64 of the (resized/recompressed) saved bytes
                "media_type": str,   # "image/jpeg" or "image/png"
            }

        ``base64`` is the base64 of what we actually persisted (after resize +
        compression), not the original input — sending this through to a
        Direct-LLM agent's vision content block keeps payload small. CLI/Codex
        agents read from disk via their built-in Read tool and use ``path``.

    Raises:
        AttachmentsRefused: a non-JPEG image too large to decode.
    """
    import base64
    import io

    from PIL import Image, ImageOps

    try:
        # Parse: data:image/png;base64,iVBOR...
        header, b64data = data_url.split(",", 1)
        raw_bytes = base64.b64decode(b64data)
        img: Image.Image = Image.open(io.BytesIO(raw_bytes), formats=_CHAT_IMAGE_FORMATS)  # reads the header only
        w, h = img.size
        source_format = img.format
    except Exception as e:  # noqa: BLE001  # Pillow on a user's upload raises anything from a decoder
        logger.warning("Image left out, it could not be read: %s", e)
        return None
    if source_format not in ("JPEG", "MPO") and w * h > _MAX_FULL_DECODE_PIXELS:
        from ws.dashboard_chat_support import AttachmentsRefused
        raise AttachmentsRefused(
            f"This photo is too large to process: {w * h / 1e6:.0f} megapixels, "
            f"the limit is {_MAX_FULL_DECODE_PIXELS // 1_000_000}."
        )
    try:
        original_size = len(raw_bytes)
        # thumbnail() first: on a JPEG it decodes at a reduced scale. The
        # orientation is applied to the small image afterwards.
        if max(w, h) > _MAX_IMAGE_DIM:
            img.thumbnail((_MAX_IMAGE_DIM, _MAX_IMAGE_DIM), Image.LANCZOS)  # type: ignore[attr-defined]  # Pillow serves the old constant at run time; its stubs name only Image.Resampling
            logger.info("Resized image from %sx%s to %sx%s", w, h, img.size[0], img.size[1])
        else:
            img.load()
        img = ImageOps.exif_transpose(img)
        keep_png = source_format not in ("JPEG", "MPO") and (
            img.has_transparency_data or img.mode in ("P", "PA")
            or img.mode not in _JPEG_SAFE_MODES
        )
        # Only the colour profile and a PNG's transparency key survive.
        icc = img.info.get("icc_profile")
        transparency = img.info.get("transparency")
        img.info.clear()
        buf = io.BytesIO()
        if keep_png:
            ext, media_type = "png", "image/png"
            extra = {"icc_profile": icc} if icc else {}
            if transparency is not None:
                extra["transparency"] = transparency
            # PNG holds 16 bits at most and Pillow refuses mode I there: clip it.
            (img.convert("I;16") if img.mode == "I" else img).save(buf, format="PNG", **extra)
        else:
            ext, media_type = "jpg", "image/jpeg"
            if img.mode != "RGB" and img.mode != "L":
                img = img.convert("RGB")
                # The conversion does not use the profile: one written for
                # the old mode (a CMYK profile) would misdescribe the pixels.
                icc = None
            img.save(buf, format="JPEG", quality=85, optimize=True,
                     **({"icc_profile": icc} if icc else {}))
        out_bytes = buf.getvalue()
    except Exception as e:  # noqa: BLE001  # Pillow on a user's upload raises anything from a decoder
        logger.warning("Image left out, it could not be read: %s", e)
        return None
    try:
        filepath = _land_photo(save_dir, scope_dir, ext, out_bytes)
    except Exception as e:  # noqa: BLE001  # the platform's own write: a refused folder or a disk error
        logger.error("Failed to save image: %s", e)
        return None
    logger.info(
        "Saved image: %s (%sx%s -> %sx%s, "
        "%s -> %s bytes)",
        filepath, w, h, img.size[0], img.size[1], original_size, len(out_bytes)
    )
    return {
        "path": str(filepath),
        "base64": base64.b64encode(out_bytes).decode("ascii"),
        "media_type": media_type,
    }
