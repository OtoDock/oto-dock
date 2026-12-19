"""The platform's data folders beside the agents tree (the recover bin, preview snapshots, upload
staging, sessions) with the delete tombstones' age, and the tools folder of the checkout."""

import os
from pathlib import Path

from config_paths import PLATFORM_DATA_DIR, PLATFORM_ROOT

# Normalized once (an operator may spell PLATFORM_DATA_DIR with ``..``), so
# ``get_agent_dir``'s normalized answer stays ``AGENTS_DIR / name``.
AGENTS_DIR = Path(os.path.normpath(PLATFORM_DATA_DIR / "agents"))  # persistent — overridable via PLATFORM_DATA_DIR


# Workspace recover-bin (passive trash-can): the pre-change bytes of a deleted
# file or the losing side of a genuine cross-user concurrent conflict are backed
# up here so they stay recoverable. Reaped after 7 days. Sibling of agents/ so it
# sits OUTSIDE any agent tree (never manifested/synced).
RECOVER_BIN_DIR = PLATFORM_DATA_DIR / "recover-bin"


# Version-pinned document-preview snapshots (services/media/preview_snapshots.py):
# proxy-private copies of a file as it was when a preview was pushed, so the
# dashboard's "previous version" block shows trustworthy history. Sibling of
# agents/ so no agent or satellite sync can reach or tamper with it.
PREVIEW_SNAPSHOT_DIR = PLATFORM_DATA_DIR / "preview-snapshots"


# In-flight chunked-upload staging (api/media/uploads.py): each large browser
# upload assembles here as `<upload_id>.partial` + `<upload_id>.json` meta,
# then atomic-renames into the agent tree at complete. Sibling of agents/ —
# SAME filesystem (so the final os.replace stays atomic) but OUTSIDE every
# agent tree, keeping staging invisible to sync manifests, agent shells, and
# the `*.partial` retention reaper that patrols AGENTS_DIR.
UPLOAD_STAGING_DIR = PLATFORM_DATA_DIR / "upload-staging"



# Delete tombstones (storage/files/file_tombstones_store.py) are kept this long so an
# offline satellite that missed a delete still applies it on reconnect. After
# this, a re-created file at the same path is simply re-adopted (the delete is
# assumed long-since propagated). Generous because satellites can be offline for
# weeks; the row is tiny (metadata only, no bytes).
FILE_TOMBSTONE_TTL_DAYS = 30


MCPS_DIR = PLATFORM_ROOT / "mcps"  # code — ships with platform install


# Persistent per-session runtime state (session index, security index, pending
# permissions, sse-mcp-configs, prompt-files). Under PLATFORM_DATA_DIR so it
# survives a container/image replace alongside agents (was BASE_DIR/sessions —
# inside the image, lost on recreate). Defaults to PLATFORM_ROOT/sessions in dev.
SESSIONS_DIR = PLATFORM_DATA_DIR / "sessions"
