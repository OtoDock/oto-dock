"""Where the platform's files are, read first at import: the code's folder and the checkout above
it, the engine versions VERSIONS.md pins, the data and config folders, config.env's path, the
two guards a broken config.env meets, whether the proxy runs in a container, and the tightening
of a config.env other accounts can read. Lives beside config.py: BASE_DIR is this file's folder."""

import os
import re as _re
import stat
from pathlib import Path

from config_rules import _boot_note

# Paths (needed early for config.env resolution)
BASE_DIR = Path(__file__).parent


PLATFORM_ROOT = BASE_DIR.parent  # oto-dock/


# ---------------------------------------------------------------------------
# Pinned CLI versions — VERSIONS.md is the single source of truth.
# ---------------------------------------------------------------------------
# The platform pins the EXACT Claude Code / Codex CLI versions it runs against.
# Satellites reconcile their installed CLIs to these on every WS auth, and the
# CLIs' own auto-update is disabled (see core/sandbox/sandbox.py + env_builder.py), so a
# fleet machine can't drift off the pin. We read the values straight out of
# VERSIONS.md so a one-line edit there propagates everywhere (install scripts
# read the same file). Missing/garbled VERSIONS.md → empty string → the
# reconcile becomes a no-op (fail-open), never a crash.
_VERSIONS_MD = PLATFORM_ROOT / "VERSIONS.md"


def _read_pinned_version(key: str) -> str:
    """Parse ``KEY=x.y.z`` out of VERSIONS.md. Returns "" if absent/unreadable."""
    try:
        text = _VERSIONS_MD.read_text(encoding="utf-8")
    except OSError:
        return ""
    m = _re.search(rf"^\s*{_re.escape(key)}\s*=\s*([^\s#]+)\s*$", text, _re.MULTILINE)
    return m.group(1).strip() if m else ""


PINNED_CLAUDE_CODE_VERSION = _read_pinned_version("CLAUDE_CODE_VERSION")


PINNED_CODEX_VERSION = _read_pinned_version("CODEX_VERSION")


PINNED_OTODOCK_VERSION = _read_pinned_version("OTODOCK_VERSION")  # platform version (VERSIONS.md)


# Production deploys split persistent data (agents, db, sessions) and config (.env)
# from the application code. Set PLATFORM_DATA_DIR and PLATFORM_CONFIG_DIR to
# override (e.g. /var/lib/otodock and /etc/otodock). In dev (env unset) both
# default to PLATFORM_ROOT so behavior is unchanged from the current layout.
PLATFORM_DATA_DIR = Path(os.environ.get("PLATFORM_DATA_DIR") or str(PLATFORM_ROOT))


PLATFORM_CONFIG_DIR = Path(os.environ.get("PLATFORM_CONFIG_DIR") or str(PLATFORM_ROOT))


#: The settings read from the environment alone, never from config.env, each
#: with the value it resolved to: a reader of the command check is handed
#: them as they are here (``check_pool.reader_environment``, through ``config``).
ENVIRONMENT_ONLY: tuple[tuple[str, Path], ...] = (
    ("PLATFORM_DATA_DIR", PLATFORM_DATA_DIR), ("PLATFORM_CONFIG_DIR", PLATFORM_CONFIG_DIR))


# Shared platform config is read by parsing config.env directly (config_env.py,
# which never writes os.environ). os.environ is checked first so Docker/systemd env
# overrides win — note the shipped proxy.service ALSO loads config.env via
# EnvironmentFile= (needed for pre-config keys like PLATFORM_DATA_DIR above),
# so under systemd the keys do sit in the proxy's process env. Agent
# subprocesses never inherit them either way: the sandbox builds a curated
# env from scratch (core/sandbox/env_builder.py).
# Lives in PLATFORM_CONFIG_DIR (e.g. /etc/otodock/config.env) — defaults to
# PLATFORM_ROOT so dev + the bundled compose (which bind-mount config.env at the
# platform root) are unchanged.
_config_env = PLATFORM_CONFIG_DIR / "config.env"


def _reject_directory_config(path: Path) -> None:
    """Fail fast (clear message, no traceback) when the config path is a
    directory instead of a file.

    The bundled compose bind-mounts ``${OTODOCK_ENV_FILE:-./.env}`` onto this
    path — and when that host file doesn't exist at ``docker compose up``,
    Docker silently creates an empty *directory* in its place. dotenv then
    reads a directory as "no config" (every key falls back to its default) and
    the proxy only dies later, at the first secret persist, with a bare
    IsADirectoryError crash-loop that says nothing about the cause. Upgrades
    from installs that kept their settings in ``config.env`` (the pre-1.2.0
    name) hit exactly this.
    """
    if not path.is_dir():
        return
    raise SystemExit(
        f"FATAL: the OtoDock config file at {path} is a directory, not a file.\n"
        "Docker creates an empty directory at a bind-mount source that does not\n"
        "exist — the compose file mounts ${OTODOCK_ENV_FILE:-./.env} here, so this\n"
        "means there was no .env file next to docker-compose.yml at compose up.\n"
        "Fix it on the Docker host, in the directory with docker-compose.yml:\n"
        "    docker compose down     # release the mount so the dir can be removed\n"
        "    rmdir .env              # remove the empty directory Docker created\n"
        "    mv config.env .env      # upgrading and your settings live in config.env\n"
        "    # fresh install instead: cp config.env.example .env  (then edit it)\n"
        "    docker compose up -d\n"
        "(Source checkouts use scripts/compose.sh, which points the mount at\n"
        "config.env via OTODOCK_ENV_FILE and is not affected.)"
    )


def _reject_unreadable_config(path: Path) -> None:
    """Fail fast with the fix when ``config.env`` exists but this account
    cannot read it (a tightened file owned by another account)."""
    if path.exists() and not os.access(path, os.R_OK):
        raise SystemExit(
            f"FATAL: the OtoDock config file at {path} is not readable by uid {os.getuid()}.\n"
            "It holds every secret: make it owned by the account the proxy runs as, mode 600."
        )


# Is the PROXY ITSELF running inside a container? Distinct from OTODOCK_CLOUD
# (which is the multi-tenant SaaS axis): RUNNING_IN_DOCKER is the bare-metal
# (T1) vs Docker-Compose (T2) split. Drives how the proxy reaches the Docker
# daemon and Docker-MCP service URLs (the T2 socket-proxy backend).
# Explicit env wins; ``/.dockerenv`` is only a fallback (absent in some k8s
# runtimes). No-op on bare-metal (env unset + no /.dockerenv → False), so the
# live native install is unaffected.
def _default_running_in_docker() -> bool:
    import os
    return os.path.exists("/.dockerenv")


def _tighten_config_mode(path: Path, *, in_container: bool) -> None:
    """Close a ``config.env`` other accounts can read (the umask left 0664
    on bare-metal installs). On bare metal a file this process owns is set
    to 0600; one owned by another account (``root:otodock 0640`` is a valid
    layout) is only reported when everyone can read it. In a container the
    host fixes it. Never fatal: a read-only mount is a valid layout."""
    try:
        st = path.stat()
    except OSError:
        return
    if not stat.S_ISREG(st.st_mode):
        return
    mode = stat.S_IMODE(st.st_mode)
    if in_container:
        if mode & 0o077:
            _boot_note(f"WARNING: the .env mounted at {path} is readable by other accounts "
                       f"(mode {mode:o}); it holds every secret. On the Docker host: chmod 600 .env "
                       "(keep it owned by the account that runs docker compose)")
        return
    if st.st_uid == os.geteuid():
        if mode & 0o077:
            try:
                os.chmod(path, 0o600)
                _boot_note(f"config.env at {path} was readable by other accounts; set to 0600")
                return
            except OSError:
                pass
        else:
            return
    elif not mode & 0o007:
        return
    _boot_note(f"WARNING: config.env at {path} is readable by other accounts (mode {mode:o}); "
               "it holds every secret: make it owned by the account the proxy runs as with "
               "mode 600 (or 640 with a group only the proxy's services share)")
