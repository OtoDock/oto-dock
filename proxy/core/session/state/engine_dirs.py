"""Where a session's files are: the host path of its engine's ``.claude`` folder and its Codex
home (the tailers read them), and the result kept on disk for a client that left mid-stream."""

import json
import logging
import time

import config

logger = logging.getLogger("otodock")


# Per-session persistent .claude/ directory path (host path).
# Read by can_resume_session and the terminal's transcript tailer.
_session_claude_dirs: dict[str, str] = {}  # session_id -> host path to .claude/


def _save_pending_result(
    session_id: str,
    text: str,
    cost_usd: float = 0.0,
    duration_ms: int = 0,
    prompt: str = "",
) -> None:
    """Save a pending result for later retrieval (client disconnected mid-stream)."""
    pending_path = config.SESSIONS_DIR / f"{session_id}_pending.json"
    data = {
        "session_id": session_id,
        "text": text,
        "cost_usd": cost_usd,
        "duration_ms": duration_ms,
        "prompt": prompt,
        "timestamp": time.time(),
    }
    try:
        pending_path.write_text(json.dumps(data, indent=2))
        logger.info("Saved pending result for session %s (%s chars)", session_id, len(text))
    except OSError as e:
        logger.error("Failed to save pending result for %s: %s", session_id, e)


def set_session_claude_dir(session_id: str, host_path: str) -> None:
    """Store the host path to this session's persistent .claude/ directory."""
    _session_claude_dirs[session_id] = host_path


def get_session_claude_dir(session_id: str) -> str | None:
    """Get the host path to this session's .claude/ directory, or None."""
    return _session_claude_dirs.get(session_id)


# ---------------------------------------------------------------------------
# Pending result retrieval / adapter context
# ---------------------------------------------------------------------------

def get_pending_result(session_id: str) -> dict | None:
    """Read and delete a pending result file (one-time retrieval)."""
    pending_path = config.SESSIONS_DIR / f"{session_id}_pending.json"
    if not pending_path.exists():
        return None
    try:
        data = json.loads(pending_path.read_text())
        pending_path.unlink()
        logger.info("Retrieved pending result for session %s", session_id)
        return data
    except (json.JSONDecodeError, OSError) as e:
        logger.error("Failed to read pending result for %s: %s", session_id, e)
        return None
