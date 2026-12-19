"""Whether an app's next copy fits the storage limit of its bucket."""

from __future__ import annotations

import contextlib
from pathlib import Path

from services.apps import app_db, releases
from services.infra import safe_fs

QUOTA_HEADROOM = 0.95


def _room(row: dict) -> tuple[int, int] | None:
    """``(used, allowed)`` bytes of ``row``'s bucket on the hard tier, with
    the headroom taken off the limit; None on the soft tier, with no limit
    or when the use cannot be read. Synchronous."""
    from services.infra import storage_quota as sq
    if not sq.hard_enabled():
        return None
    username = row.get("username") or ""
    scope_type = "user" if username else "shared"
    limit, _inodes = sq.limits_for(scope_type)
    if not limit:
        return None
    key = sq.user_scope_key(row["agent"], username) if username else sq.shared_scope_key(row["agent"])
    project = sq.get_project_id(key)
    usage = sq.report_usage(project) if project is not None else None
    if usage is None:
        return None
    used, _ = usage
    return used, int(limit * QUOTA_HEADROOM)


def quota_preflight(row: dict, source_dir: Path, release_bytes: int | None = None) -> str:
    """Why the deploy would not fit: on the hard tier the
    release copy plus a database copy must stay under 95 % of the bucket's
    limit. The soft tier and an unlimited scope skip it. Empty = fits."""
    room = _room(row)
    if room is None:
        return ""
    used, allowed = room
    if release_bytes is None:
        release_bytes = releases.tree_bytes(source_dir)
    db = releases.app_data_dir(row) / app_db.DB_NAME
    db_bytes = 0
    with contextlib.suppress(OSError):
        name = safe_fs.kind_beneath(*releases.agents_rel(db))
        db_bytes = name.st.st_size if name.is_file and name.st else 0
    if used + release_bytes + db_bytes > allowed:
        need = (used + release_bytes + db_bytes) // (1024 * 1024)
        return (f"with the release and a database copy, the storage would reach {need} MB of "
                f"the {allowed // (1024 * 1024)} MB allowed. Free space or raise the limit.")
    return ""


def put_refusal(row: dict, size: int) -> str:
    """Why a copy of ``size`` bytes into the app's media would not fit, the
    same headroom as a deploy; "" when it fits, and always off the hard tier
    or with no limit, where the size a file may have is the only bound."""
    room = _room(row)
    if room is None:
        return ""
    used, allowed = room
    if used + size > allowed:
        need = (used + size) // (1024 * 1024)
        return (f"with the copy, the storage would reach {need} MB of the "
                f"{allowed // (1024 * 1024)} MB allowed. Free space or raise the limit.")
    return ""
