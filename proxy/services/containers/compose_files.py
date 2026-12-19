"""A Docker tool's compose files as the platform reads and writes them: the
files a compose run names, the single-quoted ``.env`` value Compose hands a
container literally and the values it reads back, and whether a compose
mounts one file of a volume."""

import re
from io import StringIO
from pathlib import Path

import yaml
from dotenv import dotenv_values

#: The override beside a tool's compose file: OtoDock writes it on bare
#: metal (``compose_rewrite.ensure_t1_override``), and a tool may ship one.
OVERRIDE_NAME = "docker-compose.override.yml"

# A volume ``subpath`` mount (one file of a volume) needs Docker Engine 26,
# API 1.45: an older engine mounts the whole volume, and the service misses
# the file it expects (the file tools' Collabora runs without its WOPI key).
_SUBPATH_MIN_API = (1, 45)


def compose_files(manifest) -> list[Path]:
    """The files a compose run of the tool names, in their order: its
    compose file, then the override beside it when there is one."""
    srv = getattr(manifest, "server", None)
    mcp_dir = Path(manifest.mcp_dir)
    files = [mcp_dir / (getattr(srv, "docker_compose", "") or "docker-compose.yml")]
    if (mcp_dir / OVERRIDE_NAME).is_file():
        files.append(mcp_dir / OVERRIDE_NAME)
    return files


#: A line ``env_values`` reads as compose does: blank, a comment, or
#: ``NAME=value`` (``export`` before it).
_ENV_LINE_RE = re.compile(r"^(?:$|#|(?:export\s+)?[A-Za-z_][A-Za-z0-9_.-]*\s*=)")


def env_values(path: Path) -> dict[str, str] | None:
    """The values of a ``.env`` file, read as compose reads them; a value
    that names another variable stays as written. None when the file holds
    a line this reader does not read as compose does (a byte order mark, a
    ``NAME: value`` line, a value over several lines)."""
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    if text.startswith("\ufeff") or not all(_ENV_LINE_RE.match(line.strip()) for line in text.splitlines()):
        return None
    return {k: v for k, v in dotenv_values(stream=StringIO(text), interpolate=False).items() if v is not None}


def _compose_mounts_subpath(manifest) -> bool:
    """Whether the MCP's compose mounts one file of a volume."""
    try:
        data = yaml.safe_load((manifest.mcp_dir / manifest.server.docker_compose).read_text()) or {}
    except (OSError, ValueError, AttributeError, yaml.YAMLError):
        return False
    services = data.get("services") if isinstance(data, dict) else None
    for svc in (services.values() if isinstance(services, dict) else ()):
        for vol in ((svc.get("volumes") or []) if isinstance(svc, dict) else ()):
            spec = vol.get("volume") if isinstance(vol, dict) else None
            if isinstance(spec, dict) and spec.get("subpath"):
                return True
    return False


def _odd_backslash_run_before_quote(value: str) -> bool:
    """Whether an odd run of backslashes ends ``value`` or precedes a ``'``
    in it (one pass; a regex over a long run of backslashes backtracks)."""
    run = 0
    for ch in value:
        if ch == "\\":
            run += 1
            continue
        if ch == "'" and run % 2:
            return True
        run = 0
    return bool(run % 2)


def dotenv_quote(value: str) -> str | None:
    """``value`` as a single-quoted ``.env`` value Compose's dotenv reader
    hands the container literally: no ``$`` interpolation, backslashes kept,
    each ``'`` written ``\\'``. ``None`` for a value that form cannot carry: a
    control character (a newline ends the line), or an odd run of
    backslashes right before a ``'`` or at the end (Compose reads the quote
    after an odd run as escaped)."""
    if any(ord(c) < 0x20 or c == "\x7f" for c in value):
        return None
    if _odd_backslash_run_before_quote(value):
        return None
    return "'" + value.replace("'", "\\'") + "'"
