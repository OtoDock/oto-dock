"""The zones of an agent's tree that file sync must tell apart: the platform-only trees
and the subtrees a machine owns. What a sync lists at all is ``core/sync_rules.py``."""

# Agent-tree roots that exist on the proxy host only: external callers'
# trees, app release copies and app databases and chat snapshots.
# Never synced either way, never listed or served by the
# files API — each has its own routes.
PLATFORM_ONLY_TREES = ("externals", "app-releases", "app-data", "shares")


# What a program says of a folder whose disk is not there, as a manifest's
# ``skipped`` and a refusal's ``reason``: not mounted now (nothing under it syncs
# until it is back), or a mount point the person removed (the copies there are lost).
UNMOUNTED, LOST = "unmounted", "lost"


class NotMounted(ValueError):
    """A machine's answer to a look at a path (``file_stat``): the path's folder
    is not mounted there (``folder``, ``""`` the whole tree, None when the answer
    names none). A ValueError, so a reader that does not ask for it reads a look
    that failed, never a file gone."""

    def __init__(self, folder: str | None) -> None:
        super().__init__(f"the folder {folder!r} is not mounted there")
        self.folder = folder


def is_platform_only_tree(rel_path: str) -> bool:
    """True for a path under one of ``PLATFORM_ONLY_TREES`` (agent-root
    relative, forward slashes)."""
    head = (rel_path or "").lstrip("/").split("/", 1)[0]
    return head in PLATFORM_ONLY_TREES


# Path segments whose subtrees are **satellite-authoritative** — they may
# legitimately appear in the satellite manifest without a platform
# counterpart, and ``diff_manifests`` must NOT mark them as ``to_delete``
# even when their parent dir is in ``DEFAULT_PUSH_ONLY_SEGMENTS``. These
# are session-state files written by the CLI on the satellite at run time:
# - ``.claude/projects/<hash>/<sid>.jsonl`` — Claude Code session JSONL
#   that ``--resume`` keys on. If we deleted these on every session start
#   the user would lose chat history every time their session was reaped
#   or aborted.
# - ``.claude/tasks/<sid>/<n>.json`` — Claude Code task store
#   (TaskCreate/TaskUpdate), keyed by the session id ``--resume`` keeps.
#   Scrubbing it as a platform-authoritative extra is what lost the task
#   list on every re-warm (the sync runs exactly at session start).
# - ``.codex/sessions/<thread>.jsonl`` — equivalent for Codex.
# Compared against rel_path with ``parts.endswith(SUBPATH)`` semantics —
# any subtree underneath the listed subpath is protected.
SATELLITE_OWNED_SUBPATHS: tuple[tuple[str, ...], ...] = (
    (".claude", "projects"),
    (".claude", "tasks"),
    (".codex", "sessions"),
)


def _is_satellite_owned(rel_path: str) -> bool:
    """True when ``rel_path`` lies under a satellite-authoritative subtree.

    The diff layer uses this to filter ``to_delete`` so the satellite's
    session-state files survive a re-sync.
    """
    parts = rel_path.split("/")
    for subpath in SATELLITE_OWNED_SUBPATHS:
        # Search for the (seg1, seg2) pair anywhere in the path. e.g.
        # ``users/alice/.claude/projects/foo/bar.jsonl`` contains
        # (".claude", "projects") at index 2-3.
        for i in range(len(parts) - len(subpath) + 1):
            if tuple(parts[i : i + len(subpath)]) == subpath:
                return True
    return False
