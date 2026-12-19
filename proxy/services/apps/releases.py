"""Release copies of apps.

A viewer is served the copy made at deploy time, never the working tree
the agent edits. Two kinds of row:

* ``file`` — one html: ``app-releases/<bucket>/<row id>/<n>/index.html``;
  ``release_path`` names the file, ``release_sha256`` its hash.
* ``folder`` — a directory: ``app-releases/<bucket>/<row id>/<n>/`` holding
  ``app.json``, ``client/``, ``server/`` and ``manifest.json`` (``{path:
  {sha256, size}}`` over every copied file); ``release_path`` names the
  directory and ``release_sha256`` is the sha256 of ``manifest.json`` — the
  tree hash the client routes address the release by. Every served file is
  verified against the manifest.

The bucket is ``shared`` or ``users/<username>``, so the quota code sees
both. Next to the numbered releases live the copies an app must never
reach: ``<n>/db-before.sqlite`` (the database as it was before release n
went live), ``rollback-<ts>.sqlite`` (the current database at a rollback),
``preview/`` (the working tree started for the owner or an editor, with its
own ``data/``) and ``app.log``. The app's own database lives apart, at
``app-data/<bucket>/<slug>/`` (``app_data_dir``), the only directory an app
process may write. Synchronous helpers, called off the loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import os
import secrets
import stat
import time
from collections.abc import Iterable
from pathlib import Path

import config
from core import agent_folder, layout
from services.apps import app_sandbox
from services.infra import safe_fs
from services.infra.agent_dirs import agent_dirs
from services.infra.path_confinement import join_under
from storage import database as task_store
from storage.apps import db_apps

logger = logging.getLogger("otodock.apps")

RELEASES_DIRNAME = "app-releases"
DATA_DIRNAME = "app-data"
KEEP_RELEASES = 3
MANIFEST_NAME = "manifest.json"
SERVER_PREFIX = "server/"
CLIENT_PREFIX = "client/"
APP_JSON_NAME = "app.json"
DB_BEFORE_NAME = "db-before.sqlite"
PREVIEW_DIRNAME = "preview"
LOG_NAME = "app.log"
# A scratch copy of the working tree a render job judges (app_render.py):
# ``check-<nonce>`` beside the releases, removed when the job ends.
CHECK_DIR_PREFIX = "check-"
# A check instance's own data (``scratch_data_dir``), beside the releases so
# whichever machine runs the check can bind it. Not ``check-*``:
# ``find_release_by_sha`` globs that prefix, and code nobody approved writes
# this folder.
SCRATCH_DATA_PREFIX = "scratch-data-"
STALE_SCRATCH_S = 3600
# One database copy's private folder (``app_db``), beside the releases.
DB_SNAPSHOT_PREFIX = ".db-snapshot-"
# Beside the releases: the numbers of those roll backs brought back with a
# manifest nobody had approved, while nobody has (``rolled_back``).
ROLLED_BACK_NAME = "rolled-back"
# Beside the releases of a folder app: the numbers that went live
# (``served``). A roll back brings back only one of them.
SERVED_NAME = "served"
ROLL_BACK_DAMAGED = "The record of this app's releases is damaged, so it cannot roll back."

# What a release may hold: per file, per tree, per
# count. Enforced before any byte is copied.
MAX_RELEASE_FILE_BYTES = 2 * 1024 * 1024
MAX_RELEASE_BYTES = 32 * 1024 * 1024
MAX_RELEASE_FILES = 500
# A release's manifest (500 entries of a path and a hash) far under this.
MANIFEST_MAX_BYTES = 1024 * 1024
# Never copied into a release: dependencies the platform does not install,
# a stray data directory, dotfiles.
SKIP_DIR_NAMES = frozenset({"node_modules", "data"})
# A single-file app's working file as the release cut and the working-copy
# serve read it (the cap ``/v1/ui`` serves under).
FILE_APP_MAX_BYTES = 8 * 1024 * 1024
# A release copy's files take one mode, never the working file's bits.
RELEASE_FILE_MODE = 0o644


class ReleaseDamaged(Exception):
    """The release copy on disk no longer matches the row's hash."""


class ReleaseInvalid(Exception):
    """The working tree cannot become a release (a cap, a symlink); the
    reason is worded for the agent."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── opening a tree an agent can rewrite (services/infra/safe_fs.py) ──────


def _join(base: str, rel: str) -> str:
    return f"{base}/{rel}" if base and rel else (base or rel)


def agents_rel(path: Path) -> tuple[str, str]:
    """``(AGENTS_DIR, "<agent>/…")`` for a path joined from an agent's
    folder; ``EscapeRefused`` for anything else. The agent comes from the
    text the caller joined, never from where a link resolves. What makes a
    new release, a preview, a check's copy or a bundle opens here, the
    agent's folder included, as on 1.9.1; what reads and removes the
    releases already there opens beneath the agent's real folder
    (``_beneath``)."""
    root = os.fspath(config.AGENTS_DIR)
    return root, safe_fs.rel_under(os.path.abspath(os.fspath(path)), root)


def _beneath(path: Path) -> tuple[Path, str]:
    """The agent's real folder and ``path``'s parts below it
    (``core/agent_folder.py``: an agent's folder may be the operator's
    link, followed once, and nothing below it is) for a path joined from an
    agent's folder; ``EscapeRefused`` for one in no agent's folder."""
    return agent_folder.beneath_agent(os.path.abspath(os.fspath(path)))


def tree_root(path: Path) -> tuple[str, str]:
    """The root and rel to read ``path`` strictly: the agent's real folder
    and the parts below it (``_beneath``), or, for a directory the platform
    itself made outside the agents tree (an extracted bundle, a template's
    copy), that directory. A path that reaches the agents tree only through
    a link below the agents folder is refused."""
    try:
        root, rel = _beneath(path)
        return os.fspath(root), rel
    except safe_fs.EscapeRefused:
        pass
    real = os.path.realpath(os.fspath(path))
    if Path(real).is_relative_to(os.path.realpath(os.fspath(config.AGENTS_DIR))):
        raise safe_fs.EscapeRefused(errno.EXDEV, "the path reaches the agents tree through a link",
                                    os.fspath(path))
    return real, ""


def read_tree_file(source_dir: Path, rel: str, *, max_size: int) -> bytes:
    """One file of a working tree or a release, read without following any
    link (``safe_fs`` errors are ``OSError``s)."""
    root, base = tree_root(source_dir)
    return safe_fs.read_bytes_beneath(root, _join(base, rel), max_size=max_size)


def write_atomic(target: Path, text: str) -> None:
    """Replace ``target`` with ``text`` in one rename, so a concurrent read
    never sees a truncated file; the temporary name is unpredictable, a link
    at ``target`` is replaced rather than written through, and a linked
    parent is refused. ``target`` is joined from the row's agent folder
    (``config.get_agent_dir(agent) / rel``), never a resolved path."""
    root, rel = agents_rel(target)
    safe_fs.atomic_write_beneath(root, rel, text.encode("utf-8"), mkdirs=True)


def _kind_in_tree(folder: Path, rel: str) -> safe_fs.NameKind:
    """``safe_fs.kind_beneath`` of ``folder/rel`` in a working tree or a
    release; ``"other"`` when the folder cannot be placed beneath a root."""
    try:
        root, base = tree_root(folder)
    except OSError:
        return safe_fs.NameKind("other", None)
    return safe_fs.kind_beneath(root, _join(base, rel))


def is_plain_file(folder: Path, rel: str) -> bool:
    """Whether ``folder/rel`` is a regular file reached with no link."""
    return _kind_in_tree(folder, rel).is_file


def entries(folder: Path) -> tuple[list[str], list[str]]:
    """``(folders, files)`` directly in ``folder``, a path joined from an
    agent's folder: no link is listed, and a folder that is missing, a link
    or under one lists nothing."""
    try:
        root, base = _beneath(folder)
        walk = safe_fs.walk_beneath(root, base)
        try:
            step = next(walk)
            return list(step.dirs), list(step.files)
        finally:
            walk.close()
    except (OSError, StopIteration):
        return [], []


def remove_tree(path: Path) -> bool:
    """Remove a folder of an agent's app trees with no link followed (a link
    at its name or on the way is refused). A refusal is logged and the
    caller goes on: these removals run after a release is live, at a purge
    and at boot. False when refused."""
    try:
        safe_fs.rmtree_beneath(*_beneath(path), missing_ok=True)
    except OSError:
        logger.warning("App folder not removed: %s", path, exc_info=True)
        return False
    return True


def sweep_stale(base: Path, prefix: str, max_age_s: float) -> None:
    """Remove the folders named ``prefix…`` in ``base`` older than
    ``max_age_s``: what a crashed job or a killed copy left beside the
    releases."""
    try:
        root, base_rel = _beneath(base)
        walk = safe_fs.walk_beneath(root, base_rel)
        try:
            step = next(walk)
            now = time.time()
            stale = [n for n in step.dirs if n.startswith(prefix)
                     and now - os.stat(n, dir_fd=step.dirfd, follow_symlinks=False).st_mtime > max_age_s]
        finally:
            walk.close()
    except (OSError, StopIteration):
        return
    for name in stale:
        remove_tree(base / name)


def bucket_root(agent_dir: Path, username: str) -> Path:
    """The release root of a bucket: the shared one, or one user's."""
    base = agent_dir / RELEASES_DIRNAME
    return base / layout.USERS / username if username else base / "shared"


def data_root(agent_dir: Path, username: str) -> Path:
    base = agent_dir / DATA_DIRNAME
    return base / layout.USERS / username if username else base / "shared"


def app_release_dir(row: dict) -> Path:
    """The row's release root. Joined in the shape the scanner recognizes as
    confined (``path_confinement``): the id and the bucket come from the
    row, but a slug-derived check id reaches here from the hooks too."""
    agent_dir = config.get_agent_dir(row["agent"])
    return join_under(bucket_root(agent_dir, row.get("username") or ""), row["id"])


def app_data_dir(row: dict) -> Path:
    """The one directory an app process writes (``/app/data`` inside its
    sandbox). Keyed by slug, so a hard unpin keeps it and a later pin of the
    same slug finds it again."""
    agent_dir = config.get_agent_dir(row["agent"])
    return join_under(data_root(agent_dir, row.get("username") or ""), row["slug"])


def preview_dir(row: dict) -> Path:
    return app_release_dir(row) / PREVIEW_DIRNAME


def scratch_data_dir(row: dict) -> Path:
    """A new data directory for a check instance, removed by its caller;
    one a crashed job left behind is swept first. Synchronous."""
    base = app_release_dir(row)
    safe_fs.mkdirs_beneath(*agents_rel(base))
    sweep_stale(base, SCRATCH_DATA_PREFIX, STALE_SCRATCH_S)
    dest = base / f"{SCRATCH_DATA_PREFIX}{secrets.token_hex(4)}"
    safe_fs.mkdirs_beneath(*agents_rel(dest), exist_ok=False)
    return dest


def log_path(row: dict) -> Path:
    return app_release_dir(row) / LOG_NAME


def db_before_path(row: dict, n: int) -> Path:
    return app_release_dir(row) / str(n) / DB_BEFORE_NAME


def rollback_snapshot_path(row: dict, stamp: str) -> Path:
    return app_release_dir(row) / f"rollback-{stamp}.sqlite"


def _read_numbers(row: dict, name: str, *, max_size: int, empty_ok: bool) -> frozenset[int] | None:
    """The release numbers the record ``name`` beside a row's releases
    holds, one a line: None when the file is missing, ``ReleaseDamaged``
    when it holds anything but numbers (or nothing, unless ``empty_ok``).
    The one reader of ``served`` and ``rolled-back``. Synchronous."""
    base = app_release_dir(row)
    if _kind_in_tree(base, name).kind == "missing":
        return None
    try:
        parts = read_tree_file(base, name, max_size=max_size).decode("ascii").split()
    except (OSError, UnicodeDecodeError) as e:
        raise ReleaseDamaged(name) from e
    if (not parts and not empty_ok) or not all(part.isdigit() for part in parts):
        raise ReleaseDamaged(name)
    return frozenset(int(part) for part in parts)


def _write_numbers(row: dict, name: str, numbers: Iterable[int], *, drop_empty: bool) -> None:
    """Write ``numbers`` as the record ``name``, one a line, sorted; with
    none and ``drop_empty`` the record goes. The one writer of ``served``
    and ``rolled-back``. Synchronous."""
    path = app_release_dir(row) / name
    kept = sorted(set(numbers))
    if kept or not drop_empty:
        write_atomic(path, "".join(f"{n}\n" for n in kept))
        return
    with contextlib.suppress(FileNotFoundError):
        safe_fs.unlink_beneath(*_beneath(path), missing_ok=True)


def rolled_back(row: dict) -> frozenset[int]:
    """The releases roll backs brought back with a manifest nobody had
    approved (``outside_reach.before_roll_back``), empty when none;
    ``ReleaseDamaged`` when the name holds anything but those numbers.
    Synchronous."""
    return _read_numbers(row, ROLLED_BACK_NAME, max_size=1024, empty_ok=False) or frozenset()


def mark_rolled_back(row: dict, numbers: Iterable[int]) -> None:
    """Record ``numbers`` as the releases that came back with a manifest
    nobody approved, or with none that no release did. Synchronous."""
    _write_numbers(row, ROLLED_BACK_NAME, numbers, drop_empty=True)


def drop_db_copies(row: dict) -> int:
    """Remove every older copy of the app's database the platform keeps
    (``<n>/db-before.sqlite``, ``rollback-*.sqlite``, the preview's
    database, a crashed check's seeded copy, each with a ``.tmp`` a killed
    proxy left), so a row the app
    deleted lives on in none of them. Nothing is followed through a link.
    The next rollback runs the older code on the database as it is
    (``rollback_folder``'s branch for a release with no copy). The number
    of files removed; 0 for an app that has none. Runs under the copy's own
    lock (``app_db.copy_lock``), so a copy that runs meanwhile keeps its
    private folder."""
    from services.apps import app_db  # app_db imports this module
    with app_db.copy_lock(row):
        return _drop_db_copies(row)


def _drop_db_copies(row: dict) -> int:
    base = app_release_dir(row)
    root, rel = _beneath(base)
    names: list[str] = []
    folders, files = entries(base)
    for name in sorted(folders + files):
        if name.isdigit():
            names += [f"{name}/{DB_BEFORE_NAME}{suffix}" for suffix in ("", ".tmp")]
        elif name.startswith("rollback-") and name.endswith((".sqlite", ".sqlite.tmp")):
            names.append(name)
        elif name.startswith(SCRATCH_DATA_PREFIX):
            names += [f"{name}/app.db{suffix}" for suffix in ("", "-wal", "-shm")]
        elif name.startswith(DB_SNAPSHOT_PREFIX):
            # A killed copy's private folder holds links to the live database.
            remove_tree(base / name)
    names += [f"{PREVIEW_DIRNAME}/data/app.db{suffix}" for suffix in ("", "-wal", "-shm")]
    removed = 0
    for name in names:
        try:
            safe_fs.unlink_beneath(root, f"{rel}/{name}")
            removed += 1
        except FileNotFoundError:
            continue
        except (OSError, safe_fs.SymlinkRefused):
            logger.warning("App %s: the old copy %s could not be removed", row.get("slug"), name, exc_info=True)
    return removed


def _is_release(row: dict, child: Path) -> bool:
    if not child.name.isdigit():
        return False
    marker = MANIFEST_NAME if db_apps.app_kind_of(row).serves_tree else "index.html"
    return is_plain_file(child, marker)


def _all_numbers(row: dict) -> list[int]:
    d = app_release_dir(row)
    return sorted(int(n) for n in entries(d)[0] if _is_release(row, d / n))


def _numbers_but_pending(row: dict) -> list[int]:
    """Every number on disk but the waiting one: what a row counts that keeps
    no record of what served (a file row, a folder row from before it)."""
    pending = int(row.get("pending_release") or 0)
    return [n for n in _all_numbers(row) if n != pending]


def release_numbers(row: dict) -> list[int]:
    """The releases that were live at some point. A pending copy (waiting
    for approval, never started) is not one of them, and for a folder row
    neither is a copy a deploy cut and never took live: the numbers on disk
    that ``served`` lists, with the live one. A folder row with no record
    counts as 2.0 did; one whose record is damaged answers its live number
    alone."""
    numbers = _numbers_but_pending(row)
    if not db_apps.app_kind_of(row).serves_tree:
        return numbers
    live = current_number(row)
    try:
        known = served(row)
    except ReleaseDamaged:
        return [n for n in numbers if n == live]
    if known is None:
        return numbers
    return [n for n in numbers if n in known or n == live]


def served(row: dict) -> frozenset[int] | None:
    """The releases of a folder row that went live, from ``served`` beside
    them; None when the file is missing (a row from before the record);
    ``ReleaseDamaged`` when it holds anything but those numbers.
    Synchronous."""
    return _read_numbers(row, SERVED_NAME, max_size=64 * 1024, empty_ok=True)


def _write_served(row: dict, numbers: Iterable[int]) -> None:
    # An empty record stays: a seeded app with nothing served yet counts no
    # copy a killed deploy left (a missing record would count every one).
    _write_numbers(row, SERVED_NAME, numbers, drop_empty=False)


def seed_served(row: dict) -> None:
    """Before a folder row's first cut since the record exists: the record
    holds what 2.0 counted then, every number on disk but the waiting one, so
    a copy this deploy cuts is never taken in. Nothing when the record exists
    or is damaged, and nothing for a file row. Under the deploy lock.
    Synchronous."""
    if not db_apps.app_kind_of(row).serves_tree:
        return
    try:
        if served(row) is not None:
            return
    except ReleaseDamaged:
        return
    _write_served(row, _numbers_but_pending(row))


def mark_served(row: dict, n: int, before: int = 0) -> None:
    """Release ``n`` of a folder row went live: the one writer of
    ``served``, called right after the row points at it, under the deploy
    lock. ``before``, the release that served until now (0: none), is
    recorded beside it every time: a release that went live and missed its
    record (a stop between the row's pointing and this write) is still one a
    person may roll back to, and ``prune`` keeps its copy. A row that was
    never seeded keeps what 2.0 counted beside it. A damaged record is
    written again with those two, and the log says the history before them
    was dropped. Only the numbers still on disk are kept, so a long life of
    releases never grows the record past what ``served`` reads.
    Synchronous."""
    if not db_apps.app_kind_of(row).serves_tree:
        return
    try:
        known = served(row)
    except ReleaseDamaged:
        logger.warning("App %s: its record of served releases was damaged; it starts again at %d",
                       row.get("slug"), n)
        known = frozenset()
    if known is None:
        known = frozenset(_numbers_but_pending(row))
    on_disk = set(_all_numbers(row))
    _write_served(row, (known & on_disk) | {n} | ({before} if before else set()))


def highest_number(row: dict) -> int:
    """The highest release number on disk, a pending copy included (0 when
    none): what a copy that follows a source compares with the number it
    was taken at."""
    numbers = _all_numbers(row)
    return numbers[-1] if numbers else 0


def current_number(row: dict) -> int:
    """The release the row serves (0 = not deployed yet: the working tree)."""
    rel = row.get("release_path") or ""
    parts = rel.rstrip("/").split("/")
    if db_apps.app_kind_of(row).serves_tree:
        return int(parts[-1]) if parts and parts[-1].isdigit() else 0
    if len(parts) >= 2 and parts[-1] == "index.html" and parts[-2].isdigit():
        return int(parts[-2])
    return 0


def previous_number(row: dict) -> int | None:
    cur = current_number(row)
    older = [n for n in release_numbers(row) if n < cur]
    return max(older) if older else None


def _release_rel(row: dict, n: int) -> str:
    agent_dir = config.get_agent_dir(row["agent"])
    return (app_release_dir(row) / str(n) / "index.html").relative_to(agent_dir).as_posix()


def _release_dir_rel(row: dict, n: int) -> str:
    agent_dir = config.get_agent_dir(row["agent"])
    return (app_release_dir(row) / str(n)).relative_to(agent_dir).as_posix()


def prune(row: dict, keep: int = KEEP_RELEASES) -> None:
    """Remove the oldest live releases beyond ``keep``. A file row prunes at
    the cut (cut and live are one step); a folder row prunes when a release
    goes live, so a pending copy (never counted here) leaves the older
    releases alone until it is approved. A folder row with a record of what
    served also loses each copy that never did, but the waiting and the live
    one; a damaged record makes it remove nothing it cannot judge."""
    numbers = release_numbers(row)
    for old in numbers[:-keep] if len(numbers) > keep else []:
        remove_tree(app_release_dir(row) / str(old))
    if not db_apps.app_kind_of(row).serves_tree:
        return
    try:
        known = served(row)
    except ReleaseDamaged:
        return
    if known is None:
        return
    # A copy a deploy cut and never took live, which a killed process left:
    # not on the record, not waiting and not the live one.
    pending, live = int(row.get("pending_release") or 0), current_number(row)
    for n in _all_numbers(row):
        if n not in known and n not in (pending, live):
            remove_tree(app_release_dir(row) / str(n))


def read_working_file(row: dict) -> bytes:
    """A single-file app's working file, read as a regular file inside the
    agent's tree (``FileNotFoundError`` when it is gone, another ``OSError``
    when it is a link, a special file or over the cap)."""
    root, rel = agents_rel(config.get_agent_dir(row["agent"]) / (row.get("rel_path") or ""))
    return safe_fs.read_bytes_beneath(root, rel, max_size=FILE_APP_MAX_BYTES)


def cut_release(row: dict, source: Path) -> tuple[str, str]:
    """Copy the working file into the next release slot and prune the old
    ones. Returns the agent-dir-relative path and the sha256 of the copy.
    ``ReleaseInvalid`` when the working file is over ``FILE_APP_MAX_BYTES``
    or is not a regular file inside the agent's tree."""
    try:
        root, rel = agents_rel(source)
        data = safe_fs.read_bytes_beneath(root, rel, max_size=FILE_APP_MAX_BYTES)
    except safe_fs.FileTooLarge as e:
        raise ReleaseInvalid(
            f"{source.name} is larger than {FILE_APP_MAX_BYTES // (1024 * 1024)} MB") from e
    except OSError as e:
        if agent_folder.is_link(row["agent"]):
            raise ReleaseInvalid(agent_folder.LINKED_FOLDER) from e
        raise ReleaseInvalid(f"{source.name} is not a regular file in the workspace") from e
    numbers = _all_numbers(row)
    n = (numbers[-1] + 1) if numbers else 1
    root, rel = agents_rel(app_release_dir(row) / str(n) / "index.html")
    safe_fs.atomic_write_beneath(root, rel, data, mode=RELEASE_FILE_MODE, mkdirs=True, fsync=False)
    prune(row)
    return _release_rel(row, n), _sha256(data)


def walk_tree(source_dir: Path) -> list[tuple[str, Path]]:
    """The files a release takes from a working tree, as ``(relative path,
    file)`` pairs in walk order: no ``node_modules``, no ``data/``, no
    dotfiles, no root file of a name the platform writes into a release
    (``PLATFORM_FILES``: skipped, never refused), no symlinks (a link to a file refused, not skipped, since it could
    point outside the tree; a link to a directory skipped), and within the
    caps. Walked from descriptors beneath the tree's root
    (``services/infra/safe_fs.py``), so a directory swapped for a link while
    it runs is never followed. A missing folder is empty; anything else that
    cannot be read is ``ReleaseInvalid``."""
    return [(rel, source_dir / rel) for rel, _size in _walk_sized(source_dir)]


def _link_is_dir(dirfd: int, name: str) -> bool:
    """Whether a link names a directory (metadata only: the link is never
    opened)."""
    try:
        return stat.S_ISDIR(os.stat(name, dir_fd=dirfd, follow_symlinks=True).st_mode)
    except OSError:
        return False


def _walk_sized(source_dir: Path) -> list[tuple[str, int]]:
    try:
        root, base = tree_root(source_dir)
    except safe_fs.SafeFsError as exc:
        raise ReleaseInvalid("the app folder is reached through a link: make it a real folder") from exc
    out: list[tuple[str, int]] = []
    total = 0
    started = False
    try:
        for step in safe_fs.walk_beneath(root, base):
            started = True
            rel_root = step.rel[len(base):].lstrip("/") if base else step.rel
            step.dirs[:] = [d for d in step.dirs if not d.startswith(".") and d not in SKIP_DIR_NAMES]
            for name in step.symlinks:
                if name.startswith(".") or _link_is_dir(step.dirfd, name):
                    continue
                raise ReleaseInvalid(f"symlink not allowed in an app: {_join(rel_root, name)}")
            for name in step.files:
                # A root file of a platform name stays in the folder: the
                # release holds only what the platform writes under it.
                if name.startswith(".") or (not rel_root and name in PLATFORM_FILES):
                    continue
                size = os.stat(name, dir_fd=step.dirfd, follow_symlinks=False).st_size
                if size > MAX_RELEASE_FILE_BYTES:
                    raise ReleaseInvalid(
                        f"{name} is larger than {MAX_RELEASE_FILE_BYTES // (1024 * 1024)} MB")
                total += size
                if total > MAX_RELEASE_BYTES:
                    raise ReleaseInvalid(
                        f"the app is larger than {MAX_RELEASE_BYTES // (1024 * 1024)} MB")
                out.append((f"{rel_root}/{name}" if rel_root else name, size))
                if len(out) > MAX_RELEASE_FILES:
                    raise ReleaseInvalid(f"the app has more than {MAX_RELEASE_FILES} files")
    except FileNotFoundError as exc:
        if not started:
            return []
        raise ReleaseInvalid("the app folder changed while it was read; try again") from exc
    except safe_fs.SymlinkRefused as exc:
        raise ReleaseInvalid("the app folder is reached through a link: make it a real folder") from exc
    except OSError as e:
        raise ReleaseInvalid(f"the app folder could not be read ({e.strerror or 'error'})") from e
    return out


def tree_bytes(source_dir: Path) -> int:
    """The bytes a release of the working tree takes (the walk's sizes)."""
    return sum(size for _rel, size in _walk_sized(source_dir))


def copy_tree(source_dir: Path, dest_dir: Path, *, replace: bool = False) -> str:
    """Copy the files a release takes (``walk_tree``) from a working tree
    into ``dest_dir`` under the agents tree, each read beneath its root
    without following a link and written with ``RELEASE_FILE_MODE``, then
    ``manifest.json`` and the empty ``data/`` mount point; returns the
    manifest text. ``replace`` clears ``dest_dir`` first (after the walk: a
    refused tree touches nothing). A file that turned into a link, vanished
    or outgrew a cap after the walk is ``ReleaseInvalid``."""
    files = walk_tree(source_dir)
    src_root, src_base = tree_root(source_dir)
    dst_root, dst_base = agents_rel(dest_dir)
    if replace:
        safe_fs.rmtree_beneath(dst_root, dst_base, missing_ok=True)
    entries: dict[str, dict] = {}
    total = 0
    for rel, _path in files:
        digest = hashlib.sha256()
        try:
            size = safe_fs.copy_file_beneath(
                src_root, _join(src_base, rel), dst_root, _join(dst_base, rel),
                max_size=MAX_RELEASE_FILE_BYTES, mode=RELEASE_FILE_MODE, mkdirs=True,
                on_chunk=digest.update)
        except safe_fs.FileTooLarge as exc:
            raise ReleaseInvalid(f"{rel.rsplit('/', 1)[-1]} is larger than "
                                 f"{MAX_RELEASE_FILE_BYTES // (1024 * 1024)} MB") from exc
        except OSError as e:
            if e.errno in (errno.ENOSPC, errno.EDQUOT):
                raise ReleaseInvalid("the disk or the storage quota is full") from e
            raise ReleaseInvalid(f"{rel} changed while it was copied, deploy again") from e
        total += size
        if total > MAX_RELEASE_BYTES:
            raise ReleaseInvalid(f"the app is larger than {MAX_RELEASE_BYTES // (1024 * 1024)} MB")
        entries[rel] = {"sha256": digest.hexdigest(), "size": size}
    text = manifest_text(entries)
    safe_fs.atomic_write_beneath(dst_root, _join(dst_base, MANIFEST_NAME), text.encode("utf-8"),
                                 mode=RELEASE_FILE_MODE, mkdirs=True, fsync=False)
    # The mount point of the app's data (bwrap cannot create one under the
    # read-only release bind); empty, never listed in the manifest. A file
    # of that name in the tree is the app's mistake, not a server error.
    try:
        safe_fs.mkdirs_beneath(dst_root, _join(dst_base, "data"))
    except (FileExistsError, NotADirectoryError) as exc:
        raise ReleaseInvalid("data is reserved for the app's database, it cannot be a file") from exc
    return text


def tree_hash(source_dir: Path) -> str:
    """The hash a release cut from this working tree would carry
    (``cut_folder_release``: the manifest text over the walked files), read
    without copying; equal to the row's ``release_sha256`` while the working
    tree is the one its latest release took."""
    entries: dict[str, dict] = {}
    for rel, _path in walk_tree(source_dir):
        data = read_tree_file(source_dir, rel, max_size=MAX_RELEASE_FILE_BYTES)
        entries[rel] = {"sha256": _sha256(data), "size": len(data)}
    return _sha256(manifest_text(entries).encode("utf-8"))


def manifest_text(entries: dict[str, dict]) -> str:
    """The canonical manifest: sorted, compact, nothing but the files — so
    an identical tree always hashes the same."""
    return json.dumps({"files": entries}, sort_keys=True, separators=(",", ":"))


def cut_folder_release(row: dict, source_dir: Path, *, after: int = 0) -> tuple[str, str, int]:
    """Copy the working tree into the next release slot (written as
    ``<n>.tmp`` and renamed) with its manifest. Returns the agent-dir-
    relative directory, the tree hash and the number. Raises
    ``ReleaseInvalid`` before copying anything. The caller prunes once the
    release is live (``prune``): a copy cut for approval must not evict a
    release that still serves. ``after`` is a number that must never be
    handed out again (a waiting copy just replaced: an approval card still
    showing it names it, and a new tree under that number would ride it)."""
    walk_tree(source_dir)   # a refused tree writes nothing, not even the tmp slot
    numbers = _all_numbers(row)
    n = max(numbers[-1] if numbers else 0, after) + 1
    base = app_release_dir(row)
    root, base_rel = agents_rel(base)
    tmp_rel = _join(base_rel, f"{n}.tmp")
    safe_fs.rmtree_beneath(root, tmp_rel, missing_ok=True)
    try:
        text = copy_tree(source_dir, base / f"{n}.tmp")
        safe_fs.rename_beneath(root, tmp_rel, _join(base_rel, str(n)), replace=True)
    except BaseException:
        safe_fs.rmtree_beneath(root, tmp_rel, missing_ok=True)
        raise
    return _release_dir_rel(row, n), _sha256(text.encode("utf-8")), n


_manifest_cache: dict[str, tuple[tuple[int, int], dict]] = {}


def read_manifest(release_dir: Path) -> dict | None:
    """The parsed manifest of one release directory (cached by mtime and
    size); None when the directory holds none."""
    path = release_dir / MANIFEST_NAME
    try:
        root, base = tree_root(release_dir)
    except OSError:
        return None
    st = safe_fs.kind_beneath(root, _join(base, MANIFEST_NAME)).st
    if st is None or not stat.S_ISREG(st.st_mode):
        return None
    key = str(path)
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _manifest_cache.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        doc = json.loads(read_tree_file(release_dir, MANIFEST_NAME, max_size=MANIFEST_MAX_BYTES))
    except (OSError, ValueError):
        return None
    files = doc.get("files") if isinstance(doc, dict) else None
    if not isinstance(files, dict):
        return None
    _manifest_cache[key] = (stamp, doc)
    return doc


def tree_sha(release_dir: Path) -> str:
    try:
        return _sha256(read_tree_file(release_dir, MANIFEST_NAME, max_size=MANIFEST_MAX_BYTES))
    except OSError:
        return ""


def code_sha(release_dir: Path) -> str:
    """The hash of a release's files with app.json left out, in the form a
    template's record keeps for the tree its consent names: the importer
    rewrites app.json, every other file travels as the template shipped it.
    "" when the release holds no manifest."""
    doc = read_manifest(release_dir)
    if doc is None:
        return ""
    entries = {rel: e for rel, e in (doc.get("files") or {}).items() if rel != "app.json"}
    return _sha256(manifest_text(entries).encode("utf-8"))


def find_release_by_sha(row: dict, sha: str) -> Path | None:
    """The release directory (live, older, pending, the preview copy or a
    check copy a render job holds) whose tree hash is ``sha``; the client
    routes address releases this way. None when no copy of this row hashes
    so."""
    if not sha or not db_apps.app_kind_of(row).serves_tree:
        return None
    base = app_release_dir(row)
    folders = entries(base)[0]
    if not folders:
        return None
    candidates = [base / str(n) for n in _all_numbers(row)]
    candidates.append(preview_dir(row))
    candidates.extend(base / n for n in sorted(folders) if n.startswith(CHECK_DIR_PREFIX))
    for d in candidates:
        if is_plain_file(d, MANIFEST_NAME) and tree_sha(d) == sha:
            return d
    return None


def read_release_file(release_dir: Path, rel: str) -> bytes | None:
    """One file of a release, verified against the manifest; None when the
    manifest does not list it, ``ReleaseDamaged`` when the bytes changed."""
    manifest = read_manifest(release_dir)
    if manifest is None:
        return None
    entry = manifest["files"].get(rel)
    if not isinstance(entry, dict):
        return None
    try:
        data = read_tree_file(release_dir, rel, max_size=MAX_RELEASE_FILE_BYTES)
    except safe_fs.FileTooLarge as e:
        raise ReleaseDamaged(rel) from e
    except OSError:
        return None
    if _sha256(data) != (entry.get("sha256") or ""):
        raise ReleaseDamaged(rel)
    return data


def point_to(row: dict, n: int) -> tuple[str, str]:
    """The path and hash of an existing release (for rollback)."""
    if db_apps.app_kind_of(row).serves_tree:
        d = app_release_dir(row) / str(n)
        sha = tree_sha(d)
        if not sha:
            raise ReleaseDamaged(str(n))
        return _release_dir_rel(row, n), sha
    data = read_tree_file(app_release_dir(row) / str(n), "index.html", max_size=FILE_APP_MAX_BYTES)
    return _release_rel(row, n), _sha256(data)


def live_release_dir(row: dict) -> Path | None:
    """The directory of a folder row's live release, verified against the
    row's tree hash; None when the row has no release or the copy is gone,
    ``ReleaseDamaged`` when the manifest changed."""
    rel = row.get("release_path") or ""
    if not rel or not db_apps.app_kind_of(row).serves_tree:
        return None
    d = config.get_agent_dir(row["agent"]) / rel
    if not is_plain_file(d, MANIFEST_NAME):
        return None
    if tree_sha(d) != (row.get("release_sha256") or ""):
        raise ReleaseDamaged(rel)
    return d


def live_runs_server(row: dict) -> bool:
    """Whether the row's live release has a server entry. False for a row
    with no release live, and for a live copy that is gone or damaged: what
    cannot be read counts as no server (``adds_server``)."""
    try:
        live = live_release_dir(row)
    except ReleaseDamaged:
        return False
    return live is not None and bool(app_sandbox.server_entry(live))


def adds_server(row: dict, tree_dir: Path, live_serves: bool | None = None) -> bool:
    """Whether the code in ``tree_dir`` brings a server where the row's live
    release has none: such code waits for a person before it goes live, and
    runs before that on empty data with no outside host. ``live_serves`` is
    ``live_runs_server(row)`` when the caller read it earlier (a deploy reads
    it before the cut, which can take a gone live copy's number)."""
    if not app_sandbox.server_entry(tree_dir):
        return False
    return not (live_runs_server(row) if live_serves is None else live_serves)


#: What the platform writes into a release itself: never the app's program,
#: and the walk takes no root file of either name from an app's folder.
PLATFORM_FILES = frozenset({MANIFEST_NAME, DB_BEFORE_NAME})


def is_program_file(rel: str) -> bool:
    """Whether ``rel``, a path of a release's own file list, is of the app's
    program: a file the app's server can load. That is every file outside
    ``client/``, but ``app.json`` (the manifest's signature holds its lines)
    and the files the platform writes itself (``PLATFORM_FILES``). The one
    answer to what the program is (``server_changes``)."""
    return not rel.startswith(CLIENT_PREFIX) and rel != APP_JSON_NAME and rel not in PLATFORM_FILES


def server_changes(row: dict, tree_dir: Path) -> list[str]:
    """The files of the app's program (``is_program_file``) in which
    ``tree_dir`` differs from the row's live release: added, changed or
    removed, sorted. A release of an app that holds secrets waits for a
    person when this is not empty, so a key a manager set never reaches code
    nobody looked at. The whole program counts as changed when the live
    release's list cannot be read, and when the live release, as the
    platform cut it, declared no secret: a key never comes to a program no
    person was shown with one. Empty when the live release runs no server
    (``adds_server`` judges that case) or ``tree_dir`` runs none (no key
    reaches code that is gone)."""
    try:
        live = live_release_dir(row)
    except ReleaseDamaged:
        return []
    if live is None or not app_sandbox.server_entry(live) or not app_sandbox.server_entry(tree_dir):
        return []
    new = (read_manifest(tree_dir) or {}).get("files") or {}
    old_doc = read_manifest(live)
    if old_doc is None or not holds_secrets(live):
        return sorted(p for p in new if is_program_file(p)) or [SERVER_PREFIX]
    old = old_doc.get("files") or {}
    paths = {p for p in (*new, *old) if is_program_file(p)}
    return sorted(p for p in paths if (new.get(p) or {}).get("sha256") != (old.get(p) or {}).get("sha256"))


def declared_secrets(tree_dir: Path) -> frozenset[str]:
    """The names of the secrets the copy in ``tree_dir`` declares, read by
    the one reader of a copy (``app_json.copy_declaration``); none when it
    cannot be read. A release is given no other secret's value
    (``app_supervisor.start``, the egress route)."""
    from services.apps.app_json import copy_declaration
    decl = copy_declaration(tree_dir)
    return frozenset(s["name"] for s in decl.secrets) if decl else frozenset()


def holds_secrets(tree_dir: Path) -> bool:
    """Whether the ``app.json`` in ``tree_dir`` declares a secret."""
    return bool(declared_secrets(tree_dir))


#: Why a copy would take the app's secrets to a program no person approved
#: with them (``secrets_reason``): it brings a server the live release has
#: not, it gives secrets to an app whose live release holds none, it changes
#: the program, or it changes how the secrets reach the program.
SECRETS_SERVER = "server"
SECRETS_GIVEN = "given"
SECRETS_PROGRAM = "program"
SECRETS_DECLARED = "declared"


def _use(secret: dict) -> tuple:
    """How a declared secret reaches the program: its environment, the calls
    to one host under one header, or neither (the platform alone)."""
    return bool(secret.get("env")), tuple(sorted((secret.get("sends_to") or {}).items()))


def secrets_reason(row: dict, tree_dir: Path, live_serves: bool | None = None) -> str:
    """Why the code in ``tree_dir`` would take the app's secrets to a program
    no person approved with them, "" when it would not: it declares a
    secret, runs a server, and brings that server (``adds_server``, with its
    ``live_serves``), gives secrets to an app whose live release holds none
    (or whose live copy cannot be read), changes the program
    (``server_changes``), or declares a secret otherwise than the live copy:
    a new name, another use, or, for a secret the program reads itself
    (``env``), a host the live copy has not (that key can reach every host of
    the list). A secret it drops, its ``required`` flag and its description
    take no key anywhere new. A manager of the agent approves
    such a release, the owner a personal app's
    (``outside_reach.manager_refusal``). The one answer for a release and for
    a roll back."""
    from services.apps.app_json import copy_declaration
    decl = copy_declaration(tree_dir)
    if decl is None or not decl.secrets or not app_sandbox.server_entry(tree_dir):
        return ""
    if adds_server(row, tree_dir, live_serves):
        return SECRETS_SERVER
    try:
        live = live_release_dir(row)
    except ReleaseDamaged:
        live = None
    before = copy_declaration(live) if live is not None else None
    if before is None or not before.secrets:
        return SECRETS_GIVEN
    if server_changes(row, tree_dir):
        return SECRETS_PROGRAM
    uses = {s["name"]: _use(s) for s in before.secrets}
    if any(uses.get(s["name"]) != _use(s) for s in decl.secrets):
        return SECRETS_DECLARED
    if any(s.get("env") for s in decl.secrets) and set(decl.egress) - set(before.egress):
        return SECRETS_DECLARED
    return ""


def brings_secrets(row: dict, tree_dir: Path, live_serves: bool | None = None) -> bool:
    """Whether :func:`secrets_reason` names a reason."""
    return bool(secrets_reason(row, tree_dir, live_serves))


def held_for_a_person(row: dict, tree_dir: Path) -> bool:
    """Whether the code in ``tree_dir`` waits for a person because of its
    server: it brings one the live release has not (``adds_server``), or it
    brings the app's secrets to a changed program (``brings_secrets``).
    Such code runs before then on empty data and reaches no outside host."""
    return adds_server(row, tree_dir) or brings_secrets(row, tree_dir)


def pending_secrets_reason(row: dict) -> str:
    """``secrets_reason`` for the row's waiting release; "" when none waits."""
    pending = int(row.get("pending_release") or 0)
    return secrets_reason(row, app_release_dir(row) / str(pending)) if pending else ""


def pending_brings_secrets(row: dict) -> bool:
    """``brings_secrets`` for the row's waiting release; False when none waits."""
    return bool(pending_secrets_reason(row))


def rollback_adds_server(row: dict) -> bool:
    """Whether a rollback brings a server back: the previous release has a
    server entry and the live one has none (``adds_server``). The agent's
    ``rollback_app`` is refused then."""
    prev = previous_number(row)
    return prev is not None and adds_server(row, app_release_dir(row) / str(prev))


def pending_adds_server(row: dict) -> bool:
    """``adds_server`` for the row's waiting release; False when none waits."""
    pending = int(row.get("pending_release") or 0)
    return bool(pending) and adds_server(row, app_release_dir(row) / str(pending))


def read_release(row: dict) -> bytes | None:
    """The bytes the row's release names — the html of a file row, the
    ``client/index.html`` of a folder row — verified against the hash; None
    when the copy is gone (a file row's caller falls back to the working
    file)."""
    if db_apps.app_kind_of(row).serves_tree:
        d = live_release_dir(row)
        return None if d is None else read_release_file(d, "client/index.html")
    rel = row.get("release_path") or ""
    if not rel:
        return None
    path = config.get_agent_dir(row["agent"]) / rel
    try:
        data = safe_fs.read_bytes_beneath(*_beneath(path), max_size=FILE_APP_MAX_BYTES)
    except safe_fs.FileTooLarge as e:
        raise ReleaseDamaged(rel) from e
    except OSError:
        return None
    if _sha256(data) != (row.get("release_sha256") or ""):
        raise ReleaseDamaged(rel)
    return data


def read_waiting_page(row: dict) -> bytes | None:
    """A single-file row's page that waits for a person (``pending_release``):
    the copy its approval takes live. None when none waits or it is gone."""
    n = int(row.get("pending_release") or 0)
    if not n or db_apps.app_kind_of(row).serves_tree:
        return None
    try:
        return safe_fs.read_bytes_beneath(*_beneath(app_release_dir(row) / str(n) / "index.html"),
                                          max_size=FILE_APP_MAX_BYTES)
    except OSError:
        return None


def remove_release_dir(row: dict) -> None:
    remove_tree(app_release_dir(row))


def remove_data_dir(row: dict) -> None:
    remove_tree(app_data_dir(row))


def reconcile() -> dict[str, int]:
    """Boot pass: a row whose release copy is missing falls back to the
    working tree (the column is cleared and logged); a release directory
    with no row is removed. ``app-data`` is never touched here (a hard
    unpin keeps it on purpose). The shared apps whose scripts wait for a
    manager's approval are named (``app_steps.say_waiting``). Returns the
    counts."""
    cleared = reaped = 0
    rows = task_store.list_released_apps()
    for row in rows:
        if safe_fs.kind_beneath(agent_folder.agent_root(row["agent"]), "").kind != "dir":
            # The agent's own folder not there (a link whose target is away):
            # nothing about its releases is known, the row keeps its release.
            logger.warning("App release not looked at, kept: app=%s path=%s",
                           row.get("slug"), row["release_path"])
            continue
        target = config.get_agent_dir(row["agent"]) / row["release_path"]
        folder, name = ((target, MANIFEST_NAME) if db_apps.app_kind_of(row).serves_tree
                        else (target.parent, target.name))
        found = _kind_in_tree(folder, name)
        if found.kind == "other":
            # Not looked at (a link on the way): never read as missing, the
            # row keeps its release.
            logger.warning("App release not looked at, kept: app=%s path=%s",
                           row.get("slug"), row["release_path"])
            continue
        if not found.is_file:
            task_store.clear_app_release(row["id"])
            cleared += 1
            logger.warning(
                "App release missing on disk, serving the working tree: app=%s path=%s",
                row.get("slug"), row["release_path"],
            )
    live_ids = {r["id"] for r in task_store.list_all_app_ids()}
    agents_dir = Path(config.AGENTS_DIR)
    if agents_dir.is_dir():
        for agent_dir in agent_dirs(agents_dir):
            base = agent_dir / RELEASES_DIRNAME
            buckets = [base / "shared"] + [base / layout.USERS / u for u in entries(base / layout.USERS)[0]]
            for bucket in buckets:
                for name in entries(bucket)[0]:
                    if name not in live_ids and remove_tree(bucket / name):
                        reaped += 1
    if cleared or reaped:
        logger.info("App releases reconciled: %d row(s) fell back, %d orphan dir(s) removed",
                    cleared, reaped)
    from services.apps import app_steps
    app_steps.say_waiting()
    return {"cleared": cleared, "reaped": reaped}


# One lock per row: a deploy is a copy plus one UPDATE of the pointer; two
# pins of the same app a moment apart must not interleave them.
_deploy_locks: dict[str, asyncio.Lock] = {}


def _deploy_lock(app_id: str) -> asyncio.Lock:
    return _deploy_locks.setdefault(app_id, asyncio.Lock())
