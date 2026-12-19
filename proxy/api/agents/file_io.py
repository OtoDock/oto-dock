"""The blocking filesystem steps the files routes run off the loop, each beneath the agents
root with no link followed: read, write, mkdir, delete, rename, move, copy and the
recover-bin restore write."""

import errno
import json
import logging
import os
import stat
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from fastapi import HTTPException
from fastapi.responses import Response

import config
from api.agents.file_access import (
    _GONE,
    _TAKEN,
    _assert_no_symlink_escape,
    _candidate_names,
    _fs_refusal,
    _sub_of,
)
from api.media.media import FdFileResponse
from services import path_roles
from services.infra import file_bookkeeping, safe_fs

logger = logging.getLogger("otodock.agents")


TEXT_EXTENSIONS = {
    ".md", ".json", ".txt", ".py", ".yaml", ".yml", ".sh",
    ".conf", ".cfg", ".ini", ".toml", ".env", ".log",
}


def text_type(name: str) -> str:
    """The text type a file named ``name`` is read as, "" for none: its
    extension, or for a copy named ``<file>.example`` the one before it
    (``config.env.example`` reads as an ``.env`` file). The one judge of the
    file route and of a file pin (``api/hooks/pins.py``)."""
    path = PurePosixPath(name)
    suffix = path.suffix.lower()
    if suffix == ".example":
        suffix = PurePosixPath(path.stem).suffix.lower()
    return suffix if suffix in TEXT_EXTENSIONS else ""


IMAGE_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}


def _read_agent_file_sync(rel: str, leaf: str, download: bool):
    try:
        fd, st = safe_fs.open_regular_for_read(config.AGENTS_DIR, rel)
    except FileNotFoundError as err:
        raise HTTPException(status_code=404, detail="File not found") from err
    except OSError as exc:
        logger.warning("file read refused for %s: %s", rel, type(exc).__name__)
        raise HTTPException(status_code=404, detail="File not found") from exc
    try:
        headers = {"X-Content-Type-Options": "nosniff"}
        # Binary download mode: any file type
        if download:
            # Detect MIME from filename. Android's DownloadManager uses MIME
            # to decide the file extension when one isn't in
            # Content-Disposition; a blanket `application/octet-stream` makes
            # it save EVERYTHING as `.bin`. `guess_type` returns proper types
            # for `.md`, `.pdf`, etc., and falls back to octet-stream for
            # truly unknown extensions.
            import mimetypes
            mime, _ = mimetypes.guess_type(leaf)
            return FdFileResponse(
                fd, st, filename=leaf, media_type=mime or "application/octet-stream",
                headers=headers,
            )

        suffix = Path(leaf).suffix.lower()

        # Image files: served from the descriptor. ``nosniff`` stops the
        # browser from re-interpreting a mistyped image as HTML. SVG is
        # special: it can embed script and execute when opened as a
        # top-level document, so it is NEVER served inline: forcing a
        # filename sets ``Content-Disposition: attachment`` (an <img> still
        # renders it; a direct navigation downloads it instead).
        if suffix in IMAGE_MIME:
            if suffix == ".svg":
                return FdFileResponse(fd, st, media_type=IMAGE_MIME[suffix],
                                      filename=leaf, headers=headers)
            return FdFileResponse(fd, st, media_type=IMAGE_MIME[suffix], headers=headers)

        # Text files: an inline preview is capped; past the cap the client
        # downloads instead (the JSON encoding of a big file is what stalled
        # the loop, not the read).
        if text_type(leaf):
            cap = config.INLINE_TEXT_MAX_BYTES
            if cap > 0 and st.st_size > cap:
                raise HTTPException(
                    status_code=413,
                    detail=f"This file is {st.st_size / (1024 * 1024):.1f} MB, larger than "
                           f"the {cap // (1024 * 1024)} MB a preview shows. Download it instead.",
                )
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                data = fh.read(cap + 1 if cap > 0 else -1)
            if cap > 0 and len(data) > cap:
                raise HTTPException(
                    status_code=413,
                    detail=f"This file is larger than the {cap // (1024 * 1024)} MB "
                           "a preview shows. Download it instead.",
                )
            try:
                content = data.decode("utf-8")
            except UnicodeDecodeError as err:
                raise HTTPException(
                    status_code=400, detail="File is not valid UTF-8 text"
                ) from err
            body = json.dumps({"content": content, "encoding": "utf-8"},
                              ensure_ascii=False, separators=(",", ":"))
            return Response(body.encode("utf-8"), media_type="application/json")

        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file extension: {suffix}",
        )
    except BaseException:
        if fd >= 0:
            os.close(fd)
        raise


def _restore_entry_sync(name: str, sub: str, entry: dict) -> str | None:
    """A Recover bin entry written out (``_restore_write_sync``), its descriptor
    opened and closed in this one thread call. None when its bytes are gone or
    not whole."""
    from storage.files import recover_bin_store
    content = recover_bin_store.open_bytes(entry)
    if content is None:
        return None
    try:
        return _restore_write_sync(name, sub, content)
    finally:
        content.close()


def _restore_write_sync(name: str, sub: str, content: "bytes | Iterable[bytes]") -> str:
    """Write a restored entry at ``sub`` (agent-relative), or at the first free
    `` (recovered)`` / `` (recovered N)`` sibling when the name is taken; each
    candidate is an exclusive atomic write beneath the agents root. Returns
    the agent-relative path written; raises the route's HTTPException."""
    parent, _, leaf = sub.rpartition("/")
    stem, ext = os.path.splitext(leaf)
    for n in range(0, 21):
        tag = "" if n == 0 else (" (recovered)" if n == 1 else f" (recovered {n})")
        cand = f"{parent}/{stem}{tag}{ext}" if parent else f"{stem}{tag}{ext}"
        try:
            safe_fs.atomic_write_beneath(
                config.AGENTS_DIR, f"{name}/{cand}", content, exclusive=True, mkdirs=True,
                fsync=False,
            )
            return cand
        except FileExistsError:
            continue
        except OSError as exc:
            logger.warning("recover-bin restore write refused for %s: %s", cand, type(exc).__name__)
            raise _fs_refusal(exc, name, "restore") from exc
    raise HTTPException(status_code=409, detail="Too many name conflicts in destination")


def _write_sync(name: str, agents_rel: str, content: bytes, *, exclusive: bool) -> None:
    """One atomic write beneath the agents root (a new file with ``exclusive``:
    the name is reserved by the create, never probed). No fsync: the files
    API never flushed a save to disk, and a batch restore of hundreds of
    entries must not pay one per file; the rename keeps the replace atomic."""
    try:
        safe_fs.atomic_write_beneath(
            config.AGENTS_DIR, agents_rel, content, mkdirs=True, exclusive=exclusive,
            fsync=False,
        )
    except FileExistsError as err:
        raise HTTPException(status_code=409, detail=_TAKEN) from err
    except OSError as exc:
        logger.warning("file write refused for %s: %s", agents_rel, type(exc).__name__)
        raise _fs_refusal(exc, name, "save") from exc


def _mkdir_sync(name: str, agents_rel: str) -> None:
    try:
        safe_fs.mkdirs_beneath(config.AGENTS_DIR, agents_rel)
    except (FileExistsError, NotADirectoryError) as err:
        raise HTTPException(status_code=409, detail="A file is in the way of that folder.") from err
    except OSError as exc:
        logger.warning("mkdir refused for %s: %s", agents_rel, type(exc).__name__)
        raise _fs_refusal(exc, name, "new folder") from exc


def _delete_kind_sync(agents_rel: str) -> str:
    """``"file"``, ``"dir"`` or ``"other"`` for the entry at ``agents_rel``
    itself (never followed); a missing entry is the route's 404."""
    try:
        st = safe_fs.lstat_beneath(config.AGENTS_DIR, agents_rel)
    except FileNotFoundError as err:
        raise HTTPException(status_code=404, detail=_GONE) from err
    except OSError as exc:
        raise _fs_refusal(exc, agents_rel.partition("/")[0], "delete") from exc
    if stat.S_ISREG(st.st_mode):
        return "file"
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    return "other"


def _rmdir_empty_sync(name: str, agents_rel: str) -> None:
    """Remove an EMPTY directory with ``rmdir`` from its parent's handle: a
    child that lands between the listing and the removal keeps it (ENOTEMPTY
    is the route's 400), and nothing is ever captured or tombstoned here."""
    parent_rel, _, leaf = agents_rel.rpartition("/")
    try:
        pfd = safe_fs.open_dir_beneath(config.AGENTS_DIR, parent_rel)
    except OSError as exc:
        raise _fs_refusal(exc, name, "delete") from exc
    try:
        os.rmdir(leaf, dir_fd=pfd)
    except OSError as exc:
        if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
            raise HTTPException(status_code=400, detail="The folder is not empty.") from exc
        raise _fs_refusal(exc, name, "delete") from exc
    finally:
        os.close(pfd)


def _delete_tree_sync(name: str, agents_rel: str, scope_rel: str,
                      kept_out: dict[str, str] | None = None) -> tuple[int, list[str]]:
    """The recursive delete beneath the agents root: the escape walk, then per
    regular file the recover-bin capture (copied from the walk's handle a chunk
    at a time) and the tombstone, then the tree removal that never follows a link.
    ``kept_out`` (when given) takes, by agent-relative path, the hash of the copy
    the bin kept of each file. Returns (files with bytes the bin kept no copy
    of, past its size or with no room for them, agent-relative paths
    tombstoned)."""
    from storage.files import recover_bin_store
    _assert_no_symlink_escape(agents_rel, f"{name}/{scope_rel}")
    cap = config.RECOVER_BIN_MAX_BYTES
    skipped = 0
    tombstoned: list[str] = []
    try:
        for step in safe_fs.walk_beneath(config.AGENTS_DIR, agents_rel):
            base = _sub_of(name, step.rel)
            for fname in step.files:
                crel = f"{base}/{fname}" if base else fname
                try:
                    fd, st = safe_fs.open_regular_for_read(step.dirfd, fname)
                except OSError:
                    continue  # vanished, or no longer a regular file: nothing to capture
                try:
                    if st.st_size > cap:
                        skipped += 1
                    elif st.st_size:
                        found: dict = {}
                        entry = recover_bin_store.capture(name, crel, fd, "deleted", size=st.st_size, found=found)
                        kept = recover_bin_store.kept_hash(entry, found)
                        skipped += not kept
                        if kept_out is not None:
                            kept_out[crel] = kept
                finally:
                    os.close(fd)
                file_bookkeeping.tombstone_path_sync(name, crel)
                tombstoned.append(crel)
        safe_fs.rmtree_beneath(config.AGENTS_DIR, agents_rel)
    except HTTPException:
        raise
    except OSError as exc:
        logger.warning("recursive delete refused for %s: %s", agents_rel, type(exc).__name__)
        raise _fs_refusal(exc, name, "delete") from exc
    return skipped, tombstoned


def _rename_sync(name: str, old_rel: str, new_rel: str, scope_rel: str) -> list[str]:
    """The rename beneath the agents root: the escape walk on a directory
    source, the tombstones of every file under the source (an idle satellite
    removes the old paths instead of resurrecting them), then one rename that
    refuses an existing target. Returns the agent-relative paths tombstoned."""
    _assert_no_symlink_escape(old_rel, f"{name}/{scope_rel}")
    tombstoned = file_bookkeeping.tombstone_subtree_sync(name, config.AGENTS_DIR / name, _sub_of(name, old_rel))
    try:
        safe_fs.rename_beneath(config.AGENTS_DIR, old_rel, new_rel)
    except FileExistsError as err:
        raise HTTPException(status_code=409, detail=_TAKEN) from err
    except FileNotFoundError as err:
        raise HTTPException(status_code=404, detail=_GONE) from err
    except OSError as exc:
        logger.warning("rename refused for %s: %s", old_rel, type(exc).__name__)
        raise _fs_refusal(exc, name, "rename") from exc
    return tombstoned


def _move_one_sync(name: str, src_rel: str, dest_rel: str, scope_rel: str) -> tuple[str, list[str]]:
    """Move one source into ``dest_rel`` beneath the agents root: the escape
    walk, the tombstones, then ``move_beneath`` onto the first free candidate
    name (reserved by the rename itself; across a filesystem boundary a copy
    that is removed only when whole). Returns (destination agents rel,
    tombstoned agent-relative paths)."""
    _assert_no_symlink_escape(src_rel, f"{name}/{scope_rel}")
    tombstoned = file_bookkeeping.tombstone_subtree_sync(name, config.AGENTS_DIR / name, _sub_of(name, src_rel))
    leaf = src_rel.rsplit("/", 1)[-1]
    for cand in _candidate_names(leaf):
        target = f"{dest_rel}/{cand}"
        try:
            safe_fs.move_beneath(config.AGENTS_DIR, src_rel, target)
            return target, tombstoned
        except FileExistsError:
            continue
    raise HTTPException(status_code=409, detail="Too many name conflicts in destination")


def _copy_budget() -> safe_fs.CopyBudget:
    """The entries (files, directories, links) and bytes one copy request
    may copy across all its sources (a cap of 0 is no cap)."""
    return safe_fs.CopyBudget(
        max_entries=config.COPY_MAX_ENTRIES if config.COPY_MAX_ENTRIES > 0 else None,
        max_bytes=config.COPY_MAX_INPUT_MB * 1024 * 1024 if config.COPY_MAX_INPUT_MB > 0 else None,
    )


def _copy_one_sync(name: str, src_rel: str, dest_rel: str, scope_rel: str,
                   budget: safe_fs.CopyBudget) -> str:
    """Copy one source into ``dest_rel`` beneath the agents root: the escape
    walk, then the copy onto the first free candidate name (a file with an
    exclusive write; a directory with ``copytree_beneath``, which recreates a
    link only where its text stays inside the tree and leaves a ``.git``
    folder out), charged to the request's
    ``budget``; a copy past it fails whole and leaves nothing (413). Returns
    the destination agents rel."""
    _assert_no_symlink_escape(src_rel, f"{name}/{scope_rel}")
    st = safe_fs.lstat_beneath(config.AGENTS_DIR, src_rel)
    leaf = src_rel.rsplit("/", 1)[-1]
    try:
        for cand in _candidate_names(leaf):
            target = f"{dest_rel}/{cand}"
            try:
                if stat.S_ISDIR(st.st_mode):
                    with safe_fs.open_root(config.AGENTS_DIR, name) as rootfd:
                        safe_fs.copytree_beneath(
                            rootfd, _sub_of(name, src_rel), rootfd, _sub_of(name, target),
                            symlinks="copy", budget=budget, ignore=path_roles.git_parts_of,
                        )
                else:
                    copied = safe_fs.copy_file_beneath(
                        config.AGENTS_DIR, src_rel, config.AGENTS_DIR, target, exclusive=True,
                        max_size=budget.take(_sub_of(name, src_rel)),
                    )
                    budget.charge(copied)
                return target
            except FileExistsError:
                continue
    except safe_fs.FileTooLarge as exc:
        raise HTTPException(
            status_code=413, detail=f"the copy is larger than {config.COPY_MAX_INPUT_MB} MB",
        ) from exc
    except safe_fs.TooManyEntries as exc:
        raise HTTPException(
            status_code=413, detail=f"the copy has more than {config.COPY_MAX_ENTRIES} entries",
        ) from exc
    raise HTTPException(status_code=409, detail="Too many name conflicts in destination")
