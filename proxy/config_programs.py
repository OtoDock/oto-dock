"""The programs the platform runs and their bounds: the engine binaries and a turn's timeout and
silence, ffmpeg and the media cache, the phone server and its call limits, the allowed tools."""

import shutil
from pathlib import Path

from config_env import _cfg, _cfg_int

# Claude Code settings. Same resolution ladder as CODEX_BIN below: explicit
# override → PATH → the user-prefix npm bin. The absolute fallback matters
# under systemd (PATH is system-dirs only) AND inside the bwrap sandbox
# (whose PATH never includes user homes — the layers mount the resolved
# binary's directory instead; see cli_install_ro_binds).
CLAUDE_BIN = _cfg(
    "CLAUDE_BIN",
    shutil.which("claude")
    or str(Path.home() / ".npm-global" / "bin" / "claude")
)


# Codex CLI settings
CODEX_BIN = _cfg(
    "CODEX_BIN",
    shutil.which("codex")
    or str(Path.home() / ".npm-global" / "bin" / "codex")
)


CLAUDE_TIMEOUT = _cfg_int("CLAUDE_TIMEOUT", 7200)  # 2 hours — headroom for long tasks; per-deployment override via CLAUDE_TIMEOUT, per-install override via the session_timeout platform setting


# A chat turn with no stream line and nothing keeping it alive (no open tool,
# no prompt waiting on a person, no background work, no recent hook) for this
# long is ended with the ``silent`` ending (core/events/turn_life.py). Env or
# config.env only, like CLAUDE_TIMEOUT, floored so a 0 cannot end every turn.
TURN_SILENCE_S = _cfg_int("TURN_SILENCE_S", 600, minimum=60)


# Audio/video playback transcoding (services/media/media_pipeline.py). ffmpeg/ffprobe
# are PROXY-SIDE ONLY — never mounted into the agent bwrap sandbox, never on
# satellites, never in a bash tier. In production point these at a location
# OUTSIDE the sandbox-mounted system dirs (/usr,/bin,/lib,/sbin), e.g.
# /opt/otodock/bin/ffmpeg, so a sandboxed process can't even see the binary.
# Empty → fall back to a PATH lookup (dev convenience).
FFMPEG_PATH = _cfg("OTO_FFMPEG_PATH", "")


FFPROBE_PATH = _cfg("OTO_FFPROBE_PATH", "")


# Transcode/remux cache. Empty → PLATFORM_DATA_DIR/media-cache (persistent so
# chat-history media still plays after a restart).
MEDIA_CACHE_DIR = _cfg("OTO_MEDIA_CACHE_DIR", "")


# Phone server (phone MCP uses this to initiate calls)
PHONE_SERVER_URL = _cfg("PHONE_SERVER_URL", "http://127.0.0.1:9093")


# Calls agents may place through the relay: per agent and per tied user
# each hour, per agent each day (0 = no cap), and optional E.164 prefixes a
# destination must start with (comma-separated; empty = any number).
PHONE_CALLS_PER_AGENT_PER_HOUR = _cfg_int("PHONE_CALLS_PER_AGENT_PER_HOUR", 10)


PHONE_CALLS_PER_USER_PER_HOUR = _cfg_int("PHONE_CALLS_PER_USER_PER_HOUR", 5)


PHONE_CALLS_PER_AGENT_PER_DAY = _cfg_int("PHONE_CALLS_PER_AGENT_PER_DAY", 50)


PHONE_CALL_ALLOWED_PREFIXES = [
    p.strip() for p in _cfg("PHONE_CALL_ALLOWED_PREFIXES", "").split(",") if p.strip()
]


# Tools the agent is allowed to use automatically
ALLOWED_TOOLS = _cfg("ALLOWED_TOOLS", "").strip()
