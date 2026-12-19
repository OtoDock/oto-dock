"""Platform configuration — config.env parsing, secrets, and derived settings.

The facade every importer reads as ``config.<name>``. The ``configuration``
package holds the model registry and the model a session runs
(``configuration.models``), the system prompt's rendering
(``configuration.prompts``) and the value parsers with the key registry
(``configuration.readers``); this module re-exports their names. A test
patches a moved name in the module whose code reads it. Its runs of settings
sit in the ``config_*`` pieces beside it, each imported where its settings
stood, so everything still runs at import in its order: the config.env
guards, then its load, every key read, the generated secrets, the unknown-key
warning last.
"""

import contextlib
import hmac
import http.client
import os
import re as _re
import secrets
import sys
import zoneinfo
from datetime import datetime
from pathlib import Path

import psycopg

from config_rules import (
    _boot_note as _boot_note,
    _default_audiosocket_public_host as _default_audiosocket_public_host,
    _parse_forced_settings as _parse_forced_settings,
    collabora_bind_ip_for as collabora_bind_ip_for,
    collabora_ssl_termination_for as collabora_ssl_termination_for,
)
from configuration.models import (
    DEFAULT_EFFORT_LEVEL as DEFAULT_EFFORT_LEVEL,
    MODEL_CLI_FLOORS as MODEL_CLI_FLOORS,
    MODEL_DEFAULT_CONTEXT_WINDOW as MODEL_DEFAULT_CONTEXT_WINDOW,
    MODEL_DEFAULT_PRICING as MODEL_DEFAULT_PRICING,
    MODEL_GOOD_AT_MAX_CHARS as MODEL_GOOD_AT_MAX_CHARS,
    MODEL_REGISTRY as MODEL_REGISTRY,
    MODEL_SUCCESSORS as MODEL_SUCCESSORS,
    MODEL_TIER_LABELS as MODEL_TIER_LABELS,
    PROVIDER_DEFAULT_PRICING as PROVIDER_DEFAULT_PRICING,
    WEB_SEARCH_USD_PER_REQUEST as WEB_SEARCH_USD_PER_REQUEST,
    RequestTokens as RequestTokens,
    get_agent_model as get_agent_model,
    get_cli_effort as get_cli_effort,
    get_cli_model as get_cli_model,
    get_layer_models as get_layer_models,
    get_model_context_window as get_model_context_window,
    get_model_layers as get_model_layers,
    get_model_long_context as get_model_long_context,
    get_model_pricing as get_model_pricing,
    get_model_provider as get_model_provider,
    get_model_supports_ultra as get_model_supports_ultra,
    get_model_supports_xhigh as get_model_supports_xhigh,
    get_model_tier as get_model_tier,
    live_model_id as live_model_id,
    model_catalog_sort_key as model_catalog_sort_key,
    model_cli_floor as model_cli_floor,
    model_listens as model_listens,
    model_supports_reasoning as model_supports_reasoning,
    model_supports_server_tools as model_supports_server_tools,
    ordered_layer_models as ordered_layer_models,
    price_requests as price_requests,
    price_usage as price_usage,
    resolve_agent_model as resolve_agent_model,
    resolve_layer_default_model as resolve_layer_default_model,
    resolve_run_model as resolve_run_model,
    successor_model as successor_model,
    sum_requests as sum_requests,
)
from configuration.prompts import (
    StartArgs as StartArgs,
    build_agent_prompt as build_agent_prompt,
    fold_unavailable_mcps as fold_unavailable_mcps,
    persona_is_unconfigured as persona_is_unconfigured,
    start_sections as start_sections,
)
from configuration.readers import (
    DEFAULT_NO_PROXY as DEFAULT_NO_PROXY,
    EGRESS_PROXY_KEYS as EGRESS_PROXY_KEYS,
    FOREIGN_CONFIG_KEYS as FOREIGN_CONFIG_KEYS,
    FOREIGN_CONFIG_PREFIXES as FOREIGN_CONFIG_PREFIXES,
    INTERNAL_CONFIG_KEYS as INTERNAL_CONFIG_KEYS,
    LAZY_CONFIG_KEYS as LAZY_CONFIG_KEYS,
    _parse_bool as _parse_bool,
    _parse_float as _parse_float,
    _parse_int as _parse_int,
    export_egress_proxy as export_egress_proxy,
    unknown_config_keys as unknown_config_keys,
)

# isort: split
# In place, first: where the platform's files are, which everything below reads.
from config_paths import (
    _VERSIONS_MD as _VERSIONS_MD,
    BASE_DIR as BASE_DIR,
    ENVIRONMENT_ONLY as ENVIRONMENT_ONLY,
    PINNED_CLAUDE_CODE_VERSION as PINNED_CLAUDE_CODE_VERSION,
    PINNED_CODEX_VERSION as PINNED_CODEX_VERSION,
    PINNED_OTODOCK_VERSION as PINNED_OTODOCK_VERSION,
    PLATFORM_CONFIG_DIR as PLATFORM_CONFIG_DIR,
    PLATFORM_DATA_DIR as PLATFORM_DATA_DIR,
    PLATFORM_ROOT as PLATFORM_ROOT,
    _config_env as _config_env,
    _default_running_in_docker as _default_running_in_docker,
    _read_pinned_version as _read_pinned_version,
    _reject_directory_config as _reject_directory_config,
    _reject_unreadable_config as _reject_unreadable_config,
    _tighten_config_mode as _tighten_config_mode,
)

_reject_directory_config(_config_env)
_reject_unreadable_config(_config_env)
# In place, after the two guards: config.env loads only once they have passed.
from config_env import (
    _CFG_KEYS_READ as _CFG_KEYS_READ,
    _cfg as _cfg,
    _cfg_bool as _cfg_bool,
    _cfg_float as _cfg_float,
    _cfg_int as _cfg_int,
    _file_cfg as _file_cfg,
)

# Before any client exists: the outbound clients read the egress proxy from
# the environment, which a Docker install's .env never reaches by itself.
export_egress_proxy(_file_cfg)


_running_in_docker_env = _cfg_bool("RUNNING_IN_DOCKER", None)
if _running_in_docker_env is None:
    RUNNING_IN_DOCKER = _default_running_in_docker()
else:
    RUNNING_IN_DOCKER = _running_in_docker_env


def _is_check_worker() -> bool:
    """Whether this process is a reader of the command check: the server
    starts it as ``python -m auth.check_worker`` with its mark in the
    environment. The mark alone counts for nothing, so a line copied into
    the server's own environment never makes the server one."""
    main = sys.modules.get("__main__")
    return (os.environ.get("OTODOCK_CHECK_WORKER") == "1"
            and getattr(getattr(main, "__spec__", None), "name", "") == "auth.check_worker")


#: A reader of the command check loads the settings as the server that
#: started it did. That server's own import made every secret, folder and
#: file mode, so a reader writes nothing and fetches nothing.
CHECK_WORKER = _is_check_worker()


class ConfigNotWritten(OSError):
    """The settings file read back after a write is not the file written: the
    host replaced the file a container's bind mount still holds."""


def _settings_of(text: str) -> dict:
    """The settings a text of config.env holds, read as the loader reads the
    file (``dotenv_values``: the last line of a name wins, quotes dropped)."""
    from io import StringIO

    from dotenv.main import DotEnv
    return DotEnv(dotenv_path=None, stream=StringIO(text), interpolate=True, override=True).dict()


def _first_difference(old: bytes, new: bytes) -> int:
    n = min(len(old), len(new))
    for i in range(n):
        if old[i] != new[i]:
            return i
    return n


def _write_at(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    while view:
        done = os.pwrite(fd, view, offset)
        view, offset = view[done:], offset + done


def _edit_config_env(edit, key: str, *, need_lock: bool = False) -> str:
    """The one writer of ``config.env``, which holds every master secret and
    the key that locks the stored ones. Under an exclusive lock on the file
    (``flock(2)``, the lock ``upgrade.sh`` takes on ``.env``), it reads the
    file again, writes ``edit(text)`` from the first byte that differs and
    cuts the tail last, so a failed write puts the old bytes back and a file
    is never left empty. It syncs, then reads the file back by its path and
    returns ``key``'s value as the loader reads it (the last line of a name).
    A file the host replaced under a container's bind mount (the file written
    has no name left, or the path names another file) raises
    ``ConfigNotWritten``. A file system that refuses the lock: the write goes
    on without it, unless ``need_lock``. A new file is made 0600, and on bare
    metal an existing one is set to 0600; in a container the file is the
    host's ``.env``, whose mode is the operator's (``_tighten_config_mode``
    says when it is too open)."""
    import fcntl

    if CHECK_WORKER:
        raise ConfigNotWritten("a reader of the command check writes no setting")
    fd = os.open(_config_env, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not RUNNING_IN_DOCKER:
            with contextlib.suppress(OSError):  # a file owned by another uid keeps its mode
                os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            if need_lock:
                raise
        size = os.fstat(fd).st_size
        old = os.pread(fd, size, 0) if size else b""
        new = edit(old.decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape")
        if new != old:
            start = _first_difference(old, new)
            try:
                _write_at(fd, new[start:], start)
                if len(new) < len(old):
                    os.ftruncate(fd, len(new))
            except OSError:
                with contextlib.suppress(OSError):
                    _write_at(fd, old[start:], start)
                    os.ftruncate(fd, len(old))
                raise
            os.fsync(fd)
        held, named = os.fstat(fd), os.stat(_config_env)
        if held.st_nlink < 1 or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino):
            raise ConfigNotWritten(f"{_config_env} is no longer the file that was written")
        text = Path(_config_env).read_text(encoding="utf-8", errors="surrogateescape")
        return (_settings_of(text).get(key) or "").strip()
    finally:
        os.close(fd)


def _appended(text: str, key: str, value: str) -> str:
    """``text`` with ``key=value`` added as a line of its own."""
    return text + ("" if not text or text.endswith("\n") else "\n") + f"{key}={value}\n"


def add_config_line(key: str, value: str, *, need_lock: bool = False) -> str:
    """``key=value`` appended to config.env unless the file already holds a
    value for ``key`` (another process wrote it first): the value the file
    holds now, which every caller takes. An empty line of the name is never
    written over: a line appended after it is the one the loader reads.
    OSError when the file was not written."""
    def _add(text: str) -> str:
        if (_settings_of(text).get(key) or "").strip():
            return text
        return _appended(text, key, value)

    now = _edit_config_env(_add, key, need_lock=need_lock)
    if not now:
        raise ConfigNotWritten(f"{key} is not in {_config_env} after it was written")
    _file_cfg[key] = now
    return now


def config_file_value(key: str) -> str:
    """``key``'s value in config.env as the file holds it now (another
    process may have written it since this one loaded the file at import)."""
    if not _config_env.exists():
        return ""
    text = Path(_config_env).read_text(encoding="utf-8", errors="surrogateescape")
    return (_settings_of(text).get(key) or "").strip()


def reread_config_line(key: str) -> str:
    """``key``'s value in config.env now, taken into this process's settings
    when it is set."""
    value = config_file_value(key)
    if value:
        _file_cfg[key] = value
    return value


if not CHECK_WORKER:
    _tighten_config_mode(_config_env, in_container=RUNNING_IN_DOCKER)


def _persist_secret(key: str, value: str) -> str:
    """Persist a secret made at import to config.env; returns the value the
    file holds, which a process that lost a race with another start takes.

    In the containerised (uid 1000) deployment the bind-mounted config.env
    must be writable by the runtime user: the compose init sidecar chowns it
    to 1000 before the proxy starts. If that didn't happen, the write raises
    EACCES before any app code runs; we convert that into an actionable
    error instead.

    A reader of the command check saves nothing: it uses no secret, and its
    server saved every one before it started the reader.
    """
    if CHECK_WORKER:
        return value
    try:
        return add_config_line(key, value)
    except OSError as e:
        _uid = os.getuid() if hasattr(os, "getuid") else "?"
        raise RuntimeError(
            f"Cannot persist generated {key}: config.env at {_config_env} is not "
            f"writable by uid {_uid} ({e}). In Docker, ensure the init sidecar "
            f"chowns config.env to the proxy's uid; or pre-set {key} in the "
            f"environment so no write is needed."
        ) from e


def _set_config_line(key: str, value: str) -> None:
    """Every active ``KEY=`` line of config.env (``export`` too) set to
    ``value``, else one appended line; the other lines are kept as they are."""
    def _set(text: str) -> str:
        lines = text.splitlines(keepends=True)
        found = False
        for i, line in enumerate(lines):
            bare = line.strip()
            if bare.startswith("export "):
                bare = bare[len("export "):].lstrip()
            if "=" in bare and bare.split("=", 1)[0].strip() == key:
                ending = line[len(line.rstrip("\r\n")):] or "\n"
                lines[i] = f"{key}={value}{ending}"
                found = True
        return "".join(lines) if found else _appended(text, key, value)

    _edit_config_env(_set, key)
    _file_cfg[key] = value


def capture_dashboard_public_url(origin: str) -> bool:
    """First-run capture of DASHBOARD_PUBLIC_URL (setup wizard).

    Captures ONLY when the operator never set the value in config.env (the
    FILE is the explicit user setting — compose always injects a localhost
    default via the container environment, so an env check can never read
    "unset") AND the effective value is empty or that localhost default.
    A localhost origin is never captured (it IS the default). Explicit
    config always wins; the new value applies at the next platform restart
    (the proxy sends it to Collabora as the Host; Collabora reads the scheme,
    ``COLLABORA_SSL_TERMINATION``, written beside it, at its start)."""
    origin = (origin or "").strip().rstrip("/")
    _localhost = _re.compile(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$")
    if not _re.match(r"^https?://[^\s/]+$", origin) or _localhost.match(origin):
        return False
    if (_file_cfg.get("DASHBOARD_PUBLIC_URL") or "").strip():
        return False
    effective = _cfg("DASHBOARD_PUBLIC_URL").strip().rstrip("/")
    if effective and not _localhost.match(effective):
        return False
    _persist_secret("DASHBOARD_PUBLIC_URL", origin)
    _set_config_line("COLLABORA_SSL_TERMINATION", collabora_ssl_termination_for(origin))
    return True

# In place: its settings are read here, in the order this module always read them.
from config_folders import (
    AGENTS_DIR as AGENTS_DIR,
    FILE_TOMBSTONE_TTL_DAYS as FILE_TOMBSTONE_TTL_DAYS,
    MCPS_DIR as MCPS_DIR,
    PREVIEW_SNAPSHOT_DIR as PREVIEW_SNAPSHOT_DIR,
    RECOVER_BIN_DIR as RECOVER_BIN_DIR,
    SESSIONS_DIR as SESSIONS_DIR,
    UPLOAD_STAGING_DIR as UPLOAD_STAGING_DIR,
)

# Ensure sessions directory exists
if not CHECK_WORKER:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

# In place, after the sessions folder is made: the listener's settings come next.
from config_server import (
    DRAIN_BOUND_S as DRAIN_BOUND_S,
    HOST as HOST,
    PORT as PORT,
    _warn_untrusted_edge as _warn_untrusted_edge,
    untrusted_edge as untrusted_edge,
)

# The internal listener's port on 127.0.0.1, assigned by app.py at boot once
# its socket is bound (0 = none: tests, scripts, a server not started from
# app.py). Different on every boot: read it when a connection is made, never
# at import. Sandboxes and the satellite tunnel reach the proxy there, where
# forwarding headers are never read (auth/lan_check.py).
INTERNAL_LISTENER_PORT = 0
# A bearer that reads /metrics (a scraper's), beside an admin signed in and
# the master key from this machine. Empty: off. Shorter than 32 characters it
# is ignored, so a guessable value never opens the counters.
METRICS_TOKEN_MIN = 32
METRICS_TOKEN = _cfg("OTODOCK_METRICS_TOKEN")
if METRICS_TOKEN and len(METRICS_TOKEN) < METRICS_TOKEN_MIN:
    _boot_note(f"OTODOCK_METRICS_TOKEN is shorter than {METRICS_TOKEN_MIN} characters: ignored")
    METRICS_TOKEN = ""

# Authentication
API_KEY = _cfg("PROXY_API_KEY")
if not API_KEY:
    API_KEY = _persist_secret("PROXY_API_KEY", secrets.token_urlsafe(32))
    _boot_note(f"Generated PROXY_API_KEY — saved to {_config_env}")


def is_master_key(token: str) -> bool:
    """Constant-time check that ``token`` is the master ``PROXY_API_KEY``.

    The single source of truth for the master-key comparison — guards against an
    empty key matching an empty token, and uses ``hmac.compare_digest`` so the
    check is timing-safe. Use this everywhere instead of ``token == API_KEY``."""
    return bool(API_KEY) and hmac.compare_digest(token, API_KEY)

# Telephony-scoped secret: authenticates the phone server's HTTP API callers
# (phone-mcp on /api/calls, the Asterisk dialplan on /v1/calls/register). Kept
# separate from the master key so the telephony surface never holds it.
PHONE_API_SECRET = _cfg("PHONE_API_SECRET")
if not PHONE_API_SECRET:
    PHONE_API_SECRET = _persist_secret("PHONE_API_SECRET", secrets.token_urlsafe(32))
    _boot_note(f"Generated PHONE_API_SECRET — saved to {_config_env}")

# In place: its settings are read here, in the order this module always read them.
from config_limits import (
    AUTH_HASH_CONCURRENCY as AUTH_HASH_CONCURRENCY,
    AUTH_HASH_MAX_WAITERS as AUTH_HASH_MAX_WAITERS,
    COMMAND_CHECK_LIMIT_S as COMMAND_CHECK_LIMIT_S,
    COMMAND_CHECK_WORKERS as COMMAND_CHECK_WORKERS,
    COPY_MAX_ENTRIES as COPY_MAX_ENTRIES,
    COPY_MAX_INPUT_MB as COPY_MAX_INPUT_MB,
    FILE_COMMIT_WORKERS as FILE_COMMIT_WORKERS,
    FILE_OP_MAX_PATHS as FILE_OP_MAX_PATHS,
    INLINE_TEXT_MAX_BYTES as INLINE_TEXT_MAX_BYTES,
    LOOP_WATCHDOG_REPORT_S as LOOP_WATCHDOG_REPORT_S,
    LOOP_WATCHDOG_THRESHOLD_S as LOOP_WATCHDOG_THRESHOLD_S,
    MAX_AUTH_BODY_BYTES as MAX_AUTH_BODY_BYTES,
    MAX_FILE_BYTES as MAX_FILE_BYTES,
    MAX_FILE_MB as MAX_FILE_MB,
    MAX_JSON_BODY_BYTES as MAX_JSON_BODY_BYTES,
    MAX_PAGE_SIZE as MAX_PAGE_SIZE,
    MAX_REQUEST_BODY_BYTES as MAX_REQUEST_BODY_BYTES,
    MAX_UNAUTH_BODY_BYTES as MAX_UNAUTH_BODY_BYTES,
    MAX_UPLOAD_SIZE_BYTES as MAX_UPLOAD_SIZE_BYTES,
    MAX_WEBHOOK_BODY_BYTES as MAX_WEBHOOK_BODY_BYTES,
    MAX_WEBHOOK_INFLIGHT_BYTES as MAX_WEBHOOK_INFLIGHT_BYTES,
    MAX_WEBHOOK_INFLIGHT_BYTES_PER_CLIENT as MAX_WEBHOOK_INFLIGHT_BYTES_PER_CLIENT,
    MAX_WEBHOOK_KEYED_BODY_BYTES as MAX_WEBHOOK_KEYED_BODY_BYTES,
    MAX_WEBHOOK_SIGNED_BODY_BYTES as MAX_WEBHOOK_SIGNED_BODY_BYTES,
    MCP_ZIP_DECOMPRESSED_MAX as MCP_ZIP_DECOMPRESSED_MAX,
    MIN_FREE_DISK_MB as MIN_FREE_DISK_MB,
    MIN_FREE_DISK_PCT as MIN_FREE_DISK_PCT,
    RATE_LIMIT_MAX_KEYS as RATE_LIMIT_MAX_KEYS,
    RATE_LIMIT_RULES as RATE_LIMIT_RULES,
    RECOVER_BIN_MAX_BYTES as RECOVER_BIN_MAX_BYTES,
    SANDBOX_TMP_SIZE_MB as SANDBOX_TMP_SIZE_MB,
    SAT_FILE_CHANGED_CONCURRENCY_GLOBAL as SAT_FILE_CHANGED_CONCURRENCY_GLOBAL,
    SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE as SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE,
    SAT_FILE_CHANGED_MAX_INFLIGHT_PER_MACHINE as SAT_FILE_CHANGED_MAX_INFLIGHT_PER_MACHINE,
    SAT_FILE_CHANGED_STAMP_MAX as SAT_FILE_CHANGED_STAMP_MAX,
    SYNC_DELTA_ALERT_BYTES as SYNC_DELTA_ALERT_BYTES,
    SYNC_DELTA_ALERT_FILES as SYNC_DELTA_ALERT_FILES,
    SYNC_FANOUT_CONCURRENCY as SYNC_FANOUT_CONCURRENCY,
    SYNC_FANOUT_MIN_MB as SYNC_FANOUT_MIN_MB,
    SYNC_IGNORE_RULES as SYNC_IGNORE_RULES,
    SYNC_MAX_FILE_BYTES as SYNC_MAX_FILE_BYTES,
    TEMP_IMAGE_MAX_BYTES as TEMP_IMAGE_MAX_BYTES,
    TEMP_IMAGE_MAX_PER_SESSION as TEMP_IMAGE_MAX_PER_SESSION,
    TEMP_IMAGE_MAX_TOTAL_BYTES as TEMP_IMAGE_MAX_TOTAL_BYTES,
    TRUSTED_PROXIES as TRUSTED_PROXIES,
    UPLOAD_CHUNK_BYTES as UPLOAD_CHUNK_BYTES,
    UPLOAD_CHUNK_MB as UPLOAD_CHUNK_MB,
    UPLOAD_FIRST_CHUNK_S as UPLOAD_FIRST_CHUNK_S,
    UPLOAD_MAX_OPEN as UPLOAD_MAX_OPEN,
    UPLOAD_MAX_OPEN_TOTAL as UPLOAD_MAX_OPEN_TOTAL,
    UPLOAD_ONE_REQUEST_MAX_BYTES as UPLOAD_ONE_REQUEST_MAX_BYTES,
    UPLOAD_STAGING_USER_MB as UPLOAD_STAGING_USER_MB,
    WEBHOOK_KEY_VERIFY_CONCURRENCY as WEBHOOK_KEY_VERIFY_CONCURRENCY,
    WEBHOOK_KEY_VERIFY_MAX_WAITERS as WEBHOOK_KEY_VERIFY_MAX_WAITERS,
    ZIP_MAX_CONCURRENT as ZIP_MAX_CONCURRENT,
    ZIP_MAX_ENTRIES as ZIP_MAX_ENTRIES,
    ZIP_MAX_INPUT_MB as ZIP_MAX_INPUT_MB,
    ZIP_MAX_PATHS as ZIP_MAX_PATHS,
    _rate_limit_rule as _rate_limit_rule,
)

# Stable per-install identifier (short, NOT a secret). Namespaces the proxy's
# Docker-MCP compose projects + container/volume names so they can't collide
# with the operator's OWN compose projects (a bare `camoufox` project), or with
# a second OtoDock install sharing the same Docker daemon. Generated once and
# persisted so it's stable across restarts — like the secrets above.
INSTALL_ID = _cfg("OTODOCK_INSTALL_ID")
if not INSTALL_ID:
    INSTALL_ID = _persist_secret("OTODOCK_INSTALL_ID", secrets.token_hex(4))  # 8 hex chars
    _boot_note(f"Generated OTODOCK_INSTALL_ID={INSTALL_ID} — saved to {_config_env}")

# In place: its settings are read here, in the order this module always read them.
from config_programs import (
    ALLOWED_TOOLS as ALLOWED_TOOLS,
    CLAUDE_BIN as CLAUDE_BIN,
    CLAUDE_TIMEOUT as CLAUDE_TIMEOUT,
    CODEX_BIN as CODEX_BIN,
    FFMPEG_PATH as FFMPEG_PATH,
    FFPROBE_PATH as FFPROBE_PATH,
    MEDIA_CACHE_DIR as MEDIA_CACHE_DIR,
    PHONE_CALL_ALLOWED_PREFIXES as PHONE_CALL_ALLOWED_PREFIXES,
    PHONE_CALLS_PER_AGENT_PER_DAY as PHONE_CALLS_PER_AGENT_PER_DAY,
    PHONE_CALLS_PER_AGENT_PER_HOUR as PHONE_CALLS_PER_AGENT_PER_HOUR,
    PHONE_CALLS_PER_USER_PER_HOUR as PHONE_CALLS_PER_USER_PER_HOUR,
    PHONE_SERVER_URL as PHONE_SERVER_URL,
    TURN_SILENCE_S as TURN_SILENCE_S,
)

# Empty = all tools allowed (via --dangerously-skip-permissions)

# Agent names are slugs minted by ``agent_store.sanitize_slug`` (``[a-z0-9-]``);
# built-in agents follow the same shape. This allowlist confines every
# ``AGENTS_DIR / <name>`` join so a request-supplied agent name can never
# traverse out of the agent tree (``/``, ``\``, ``..``, NUL are all excluded).
_SAFE_AGENT_NAME = _re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def is_safe_agent_name(name: str) -> bool:
    """True if ``name`` is a filesystem-safe agent slug (no path escape)."""
    return bool(name) and ".." not in name and _SAFE_AGENT_NAME.fullmatch(name) is not None


def get_agent_dir(agent_name: str) -> Path:
    """The root directory of an agent, ``AGENTS_DIR / agent_name``, behind a
    lexical barrier: a name that is empty, absolute, carries a path
    separator or would leave the agents tree raises ``PathOutsideRoot`` (a
    ``ValueError``). No other shape is asked of the name, so every slug a
    released install already has resolves as it always did."""
    from services.infra.path_confinement import PathOutsideRoot, join_under
    if not agent_name or "/" in agent_name or "\\" in agent_name:
        raise PathOutsideRoot(f"{agent_name!r} is not an agent name")
    return join_under(AGENTS_DIR, agent_name)


# Persistent sessions: idle timeout before reaping (seconds)
PERSISTENT_SESSION_TIMEOUT = _cfg_int("PERSISTENT_SESSION_TIMEOUT", 900)
# A Docker tool's container stops after this many minutes without use and
# starts again at its next call (services/containers/idle.py); 0 keeps every
# tool running.
OTODOCK_TOOLS_IDLE_MINUTES = _cfg_int("OTODOCK_TOOLS_IDLE_MINUTES", 15, minimum=0)

# A session with tracked background work (a Bash command left running, a
# background subagent) is not idle: the reapers and the evictor spare it up
# to this ceiling, then close it anyway (a job that never ends must not pin a
# slot forever). Default = the per-turn ceiling.
BACKGROUND_WORK_CEILING_S = _cfg_int("BACKGROUND_WORK_CEILING_S", CLAUDE_TIMEOUT)


def get_session_timeout() -> int:
    """Return the CLI session timeout in seconds (from DB, fallback to env)."""
    with contextlib.suppress(Exception):
        from storage import database as _db
        val = _db.get_platform_setting("session_timeout")
        if val:
            return int(val)
    return CLAUDE_TIMEOUT


def get_idle_timeout() -> int:
    """Return the session idle-reap timeout in seconds (DB, fallback to env).

    ONE admin-editable knob (platform_setting ``session_idle_timeout``) honored by
    EVERY layer's idle reaper — headless CLI / Direct / Codex, remote, the
    orphaned-MCP-manager sweep, and the interactive PTY reaper — so "reap a
    session after N minutes of inactivity" means the same thing everywhere. The
    interactive reaper additionally spares a terminal that's on-screen or in
    satellite reconnect-grace (don't kill visible state) — that's not a longer
    timeout. Distinct from ``session_timeout`` (``get_session_timeout``), which
    is the per-TURN ceiling (CLAUDE_TIMEOUT, 2h)."""
    with contextlib.suppress(Exception):
        from storage import database as _db
        val = _db.get_platform_setting("session_idle_timeout")
        if val:
            return int(val)
    return PERSISTENT_SESSION_TIMEOUT


def get_jwt_expiry_hours() -> int:
    """Return JWT session expiry in hours (from DB, fallback to env)."""
    with contextlib.suppress(Exception):
        from storage import database as _db
        val = _db.get_platform_setting("jwt_expiry_hours")
        if val:
            return int(val)
    return JWT_EXPIRY_HOURS

# Max output tokens for Direct LLM API responses (all providers).
DIRECT_LLM_MAX_TOKENS = _cfg_int("DIRECT_LLM_MAX_TOKENS", 8192)

# The API the OpenAI provider speaks on the Direct LLM path
# (core/layers/providers/openai_adapter.py): "responses" (default) is the
# Responses API — reasoning effort together with function tools, streamed
# reasoning summaries, stateless (store: false); "chat" pins the provider to
# Chat Completions, where OpenAI rejects effort next to tools (the pre-1.5.1
# behaviour — an escape hatch, a restart applies it). A custom base URL on
# the openai provider and the OpenAI-compatible providers (Groq, Ollama,
# LM Studio, …) always use chat completions regardless.
DIRECT_LLM_OPENAI_API = _cfg("DIRECT_LLM_OPENAI_API", "responses").strip().lower()
if DIRECT_LLM_OPENAI_API not in ("responses", "chat"):
    DIRECT_LLM_OPENAI_API = "responses"
# Output budget of a Responses request that carries reasoning: there
# ``max_output_tokens`` INCLUDES the reasoning tokens, so DIRECT_LLM_MAX_TOKENS
# alone would let a high-effort answer exhaust its budget while thinking. The
# larger of the two applies; the hosted relay clamps at its own ceiling.
DIRECT_LLM_OPENAI_REASONING_MAX_TOKENS = _cfg_int("DIRECT_LLM_OPENAI_REASONING_MAX_TOKENS", 32768)

# Deferred tool loading on Direct LLM sessions
# (core/layers/direct/tool_catalog.py). "auto" (default) keeps the MCP tool
# schemas out of the request — behind a client-side `tool_search` tool and a
# compact catalog in the prompt — when the deferrable schemas exceed the
# threshold (≈ tokens, JSON bytes / 4); "on" always defers; "off" sends every
# schema on every request (the pre-1.5.1 behaviour). Manifests opt an MCP out
# of deferral with `always_load: true` (memory-mcp in the bundled set).
DIRECT_LLM_TOOL_SEARCH = _cfg("DIRECT_LLM_TOOL_SEARCH", "auto").strip().lower()
if DIRECT_LLM_TOOL_SEARCH not in ("auto", "on", "off"):
    DIRECT_LLM_TOOL_SEARCH = "auto"
DIRECT_LLM_TOOL_SEARCH_THRESHOLD_TOKENS = _cfg_int("DIRECT_LLM_TOOL_SEARCH_THRESHOLD_TOKENS", 6000)

# Read and acted on nowhere: no caller runs the installer's system-package
# step (`mcp_system_deps.install_system_requirements`), so a missing system
# package (libmagic, libreoffice, etc.) is reported for the admin to install
# by hand, never installed. A released install's config.env may still set it.
MCP_AUTO_INSTALL_SYSTEM_DEPS = _cfg_bool("MCP_AUTO_INSTALL_SYSTEM_DEPS", False)


# Max thinking tokens cap. Used alongside --effort to ensure thinking content
# is streamed (visible in dashboard). The adaptive effort still controls WHEN
# and HOW MUCH to think; this just sets the upper bound and enables streaming.
MAX_THINKING_TOKENS = _cfg_int("MAX_THINKING_TOKENS", 100000)


# Push notifications (VAPID for Web Push, FCM for Android)
def _vapid_in(text: str) -> bool:
    values = _settings_of(text)
    return bool((values.get("VAPID_PUBLIC_KEY") or "").strip() and (values.get("VAPID_PRIVATE_KEY") or "").strip())


VAPID_PUBLIC_KEY = _cfg("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = _cfg("VAPID_PRIVATE_KEY", "")
if (not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY) and not CHECK_WORKER:
    # Any failure here → push notifications will be disabled.
    with contextlib.suppress(Exception):
        import base64

        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        _vk = ec.generate_private_key(ec.SECP256R1())
        _priv_raw = _vk.private_numbers().private_value.to_bytes(32, "big")
        _pub_raw = _vk.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        VAPID_PRIVATE_KEY = base64.urlsafe_b64encode(_priv_raw).rstrip(b"=").decode()
        VAPID_PUBLIC_KEY = base64.urlsafe_b64encode(_pub_raw).rstrip(b"=").decode()
        # One write for the pair: a start that lost the race takes the other's pair whole.
        _pair = (("VAPID_PUBLIC_KEY", VAPID_PUBLIC_KEY), ("VAPID_PRIVATE_KEY", VAPID_PRIVATE_KEY))
        _edit_config_env(lambda text: text if _vapid_in(text) else _appended(
            _appended(text, *_pair[0]), *_pair[1]), "VAPID_PUBLIC_KEY")
        VAPID_PUBLIC_KEY = reread_config_line("VAPID_PUBLIC_KEY")
        VAPID_PRIVATE_KEY = reread_config_line("VAPID_PRIVATE_KEY")
        _boot_note(f"Generated VAPID key pair — saved to {_config_env}")
VAPID_EMAIL = _cfg("VAPID_EMAIL", "admin@localhost")
FCM_SERVICE_ACCOUNT_PATH = _cfg("FCM_SERVICE_ACCOUNT_PATH", "")


# Hooks directory (PreToolUse permission gate, etc.)
HOOKS_DIR = BASE_DIR / "hooks"
if not CHECK_WORKER:
    HOOKS_DIR.mkdir(exist_ok=True)

# In place: its settings are read here, in the order this module always read them.
from config_capacity import (
    ADMISSION_QUEUE_WAIT_S as ADMISSION_QUEUE_WAIT_S,
    ADMISSION_WAKE_WAIT_S as ADMISSION_WAKE_WAIT_S,
    BUDGET_FRACTION as BUDGET_FRACTION,
    BULK_CREDIT_BYTES as BULK_CREDIT_BYTES,
    CONTINUATION_MAX_ACTIVE_PER_AGENT as CONTINUATION_MAX_ACTIVE_PER_AGENT,
    CONTINUATION_MAX_ACTIVE_PER_CHAT as CONTINUATION_MAX_ACTIVE_PER_CHAT,
    DATABASE_URL as DATABASE_URL,
    DB_BULK_LANE_WORKERS as DB_BULK_LANE_WORKERS,
    DB_FAST_LANE_WORKERS as DB_FAST_LANE_WORKERS,
    DB_IDLE_IN_TX_TIMEOUT_S as DB_IDLE_IN_TX_TIMEOUT_S,
    DB_LOOP_BREAKER_S as DB_LOOP_BREAKER_S,
    DB_LOOP_LIVENESS_PROBE_S as DB_LOOP_LIVENESS_PROBE_S,
    DB_LOOP_POOL_TIMEOUT_S as DB_LOOP_POOL_TIMEOUT_S,
    DB_POOL_MAX_SIZE as DB_POOL_MAX_SIZE,
    DB_POOL_TIMEOUT_S as DB_POOL_TIMEOUT_S,
    DB_STATEMENT_TIMEOUT_S as DB_STATEMENT_TIMEOUT_S,
    DEFAULT_EXECUTOR_WORKERS as DEFAULT_EXECUTOR_WORKERS,
    HTTP_LIMIT_CONCURRENCY as HTTP_LIMIT_CONCURRENCY,
    LANE_GATE_CEILING_S as LANE_GATE_CEILING_S,
    MAX_SESSIONS_PER_USER as MAX_SESSIONS_PER_USER,
    OTODOCK_MAX_LOCAL_SESSIONS as OTODOCK_MAX_LOCAL_SESSIONS,
    OTODOCK_SESSION_MEMORY_MAX_MB as OTODOCK_SESSION_MEMORY_MAX_MB,
    OTODOCK_TASK_WAIT_MINUTES as OTODOCK_TASK_WAIT_MINUTES,
    PROXY_INTERNAL_URL as PROXY_INTERNAL_URL,
    PULL_STALL_S as PULL_STALL_S,
    PUSH_STALL_S as PUSH_STALL_S,
    SAT_PUSH_LANE_MAX_NAMES as SAT_PUSH_LANE_MAX_NAMES,
    SAT_SEND_QUEUE_MAX_BYTES as SAT_SEND_QUEUE_MAX_BYTES,
    SCHEDULER_MODE as SCHEDULER_MODE,
    SCHEDULER_SYNC_INTERVAL as SCHEDULER_SYNC_INTERVAL,
    SCHEDULER_TIMEZONE as SCHEDULER_TIMEZONE,
    SESSION_EST_HEAVY_MB as SESSION_EST_HEAVY_MB,
    SESSION_EST_LIGHT_MB as SESSION_EST_LIGHT_MB,
    SESSION_EVICT_FLOOR_S as SESSION_EVICT_FLOOR_S,
    SESSION_INDEX_FLUSH_S as SESSION_INDEX_FLUSH_S,
    SESSION_RESERVE_FLOOR_MB as SESSION_RESERVE_FLOOR_MB,
    SESSION_SPAWN_CONCURRENCY as SESSION_SPAWN_CONCURRENCY,
    SESSION_SWAP_CREDIT_MB as SESSION_SWAP_CREDIT_MB,
    TASK_MAX_ACTIVE_PER_AGENT as TASK_MAX_ACTIVE_PER_AGENT,
    TASK_MAX_ACTIVE_PER_USER as TASK_MAX_ACTIVE_PER_USER,
    TASK_SPAWN_SPACING_SECONDS as TASK_SPAWN_SPACING_SECONDS,
    WS_WRITE_BUFFER_MAX_BYTES as WS_WRITE_BUFFER_MAX_BYTES,
    WS_WRITE_STALL_S as WS_WRITE_STALL_S,
)


def get_platform_timezone() -> str:
    """Return the platform timezone string (e.g. 'Europe/Athens').

    Reads from platform_settings DB first, falls back to SCHEDULER_TIMEZONE env var.
    Result is cached for 60 seconds to avoid DB hits on every message.
    """
    import time
    now = time.monotonic()
    if (_tz_cache["tz"] is not None and now - _tz_cache["at"] < 60):
        return _tz_cache["tz"]
    try:
        from storage import database as _db
        val = _db.get_platform_setting("platform_timezone")
        tz = val or SCHEDULER_TIMEZONE
    except psycopg.Error:
        tz = SCHEDULER_TIMEZONE
    _tz_cache["tz"] = tz
    _tz_cache["at"] = now
    return tz


_tz_cache: dict = {"tz": None, "at": 0.0}


def get_platform_tz() -> zoneinfo.ZoneInfo:
    """Return a ZoneInfo object for the platform timezone."""
    return zoneinfo.ZoneInfo(get_platform_timezone())


def get_platform_public_url() -> str:
    """Return the platform's public WSS endpoint host for satellite install.

    The host part of the public dashboard URL — satellites dial it outbound,
    and the install command embeds it as the WSS endpoint they connect to.
    Sourced solely from ``DASHBOARD_PUBLIC_URL`` (config.env); the old
    DB-backed admin field was removed (deployments already set the public URL
    in their compose env). Returns empty string when unset — the admin must
    set ``DASHBOARD_PUBLIC_URL`` before users can pair satellites.
    """
    val = DASHBOARD_PUBLIC_URL or ""
    # Strip scheme — keep just the host[:port] so callers can prefix wss://
    for prefix in ("https://", "http://", "wss://", "ws://"):
        if val.startswith(prefix):
            val = val[len(prefix):]
            break
    return val.rstrip("/")


def now_local() -> datetime:
    """Return current datetime in the platform's configured timezone."""
    return datetime.now(get_platform_tz())


def format_current_time(user_tz: str | None = None) -> str:
    """Return formatted current time string for agent datetime injection.

    Renders wall-clock now in ``user_tz`` when supplied, else the platform TZ.
    Includes the IANA timezone name AND the UTC offset so the agent has
    unambiguous information about what timezone the wall-clock time is in.
    Without this, agents would see e.g. "07:09" and incorrectly assume it's
    UTC, then send back ISO datetimes with "+00:00" — causing scheduled
    tasks/notifications to fire at the wrong absolute moment (off by the
    UTC offset of the active timezone).

    The 24-hour time is followed by a 12-hour AM/PM gloss in parentheses so
    LLMs cannot drift into reading e.g. "04:02" as 4 PM in dinner-shaped
    contexts. Bare 24-hour numbers in the morning window (00–11) are one
    digit away from a "PM" interpretation; the gloss removes that ambiguity.

    Invalid IANA names fall back silently to the platform TZ — defence in
    depth against bad client_info payloads.
    """
    tz_name = user_tz or get_platform_timezone()
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, TypeError):
        tz_name = get_platform_timezone()
        tz = get_platform_tz()
    now = datetime.now(tz)
    # %z gives "+0300"; reformat to "+03:00" for readability.
    raw_off = now.strftime("%z")
    if raw_off:
        offset = f"{raw_off[:3]}:{raw_off[3:]}"
    else:
        offset = "+00:00"
    h24 = now.strftime("%H:%M")
    h12 = (now.hour % 12) or 12
    ampm = "PM" if now.hour >= 12 else "AM"
    h12_str = f"{h12}:{now.strftime('%M')} {ampm}"
    return f"{now.strftime('%A, %B %d, %Y')} {h24} ({h12_str}) {tz_name} (UTC{offset})"


# DEPRECATED: get_task_mcp_config and get_user_mcp_config removed.
# Use mcp_registry.build_session_mcp_config() instead.


# Dashboard (React SPA served as static files)
DASHBOARD_DIST = BASE_DIR.parent / "dashboard" / "dist"
DASHBOARD_ENABLED = _cfg_bool("DASHBOARD_ENABLED", True)

# Wake-word spotter assets (wasm engine + model .data), committed in-repo.
# Deliberately OUTSIDE dashboard/dist: `cap sync` copies all of dist into the
# APK, and these ~18 MB are runtime-fetched, never bundled.
KWS_ASSETS_DIR = BASE_DIR / "assets" / "kws"

# JWT / Session
_jwt = _cfg("JWT_SECRET")
if not _jwt:
    _jwt = _persist_secret("JWT_SECRET", secrets.token_urlsafe(64))
    _boot_note(f"Generated JWT_SECRET — saved to {_config_env}")
JWT_SECRET = _jwt
JWT_EXPIRY_HOURS = _cfg_int("JWT_EXPIRY_HOURS", 168)
# The shortest JWT_SECRET or credential key a boot accepts as newly set
# (storage.identity.credential_keys.judge_secret_floor).
SECRET_MIN_LENGTH = 32


def credential_key_setting() -> str:
    """The ``CREDENTIAL_ENCRYPTION_KEY`` line: the process environment, then
    config.env (a Docker install bind-mounts the file, so its lines never
    reach the environment). Comma-separated: the first key encrypts, the
    others only decrypt."""
    return _cfg("CREDENTIAL_ENCRYPTION_KEY")
DASHBOARD_PUBLIC_URL = _cfg("DASHBOARD_PUBLIC_URL", "")


def _default_cookie_secure() -> bool:
    """Whether the session cookie should carry the ``Secure`` flag.

    A ``Secure`` cookie is ONLY sent by the browser over HTTPS — so on a plain
    HTTP deploy (localhost / LAN, or before TLS is set up) hardcoding it breaks
    login: setup/login returns 200 + Set-Cookie, but the browser silently drops
    the Secure cookie over http://, so every subsequent authed call 401s and the
    dashboard fails to load. Derive it from the PUBLIC URL scheme: this is correct
    for a direct HTTP/HTTPS deploy AND for a TLS-terminating reverse proxy (where
    the proxy itself sees HTTP but the browser talks HTTPS to the public https://
    URL, so the Secure cookie is delivered + returned). Override with COOKIE_SECURE.
    """
    return (DASHBOARD_PUBLIC_URL or "").strip().lower().startswith("https://")


_cookie_secure_env = _cfg_bool("COOKIE_SECURE", None)
COOKIE_SECURE = _default_cookie_secure() if _cookie_secure_env is None else _cookie_secure_env

# In place: its settings are read here, in the order this module always read them.
from config_deployment import (
    OTODOCK_CLOUD as OTODOCK_CLOUD,
    OTODOCK_COMPUTE_LINK_DIR as OTODOCK_COMPUTE_LINK_DIR,
    OTODOCK_COMPUTE_LINK_FROM as OTODOCK_COMPUTE_LINK_FROM,
    OTODOCK_LICENSE_PUSH_TOKEN as OTODOCK_LICENSE_PUSH_TOKEN,
    OTODOCK_PROXY_IMAGE as OTODOCK_PROXY_IMAGE,
    OTODOCK_REMOTE_COMPUTE_IMAGE as OTODOCK_REMOTE_COMPUTE_IMAGE,
    UNREAD_KEYS_SET as UNREAD_KEYS_SET,
)


def hosted_cookie_secure(cloud: bool | None, secure: bool | None) -> bool:
    """A hosted install answers on https alone: its cookies are Secure, which
    the names another site cannot set need (``auth.providers.session_cookie_name``)."""
    return bool(secure or cloud)


if hosted_cookie_secure(OTODOCK_CLOUD, COOKIE_SECURE) != COOKIE_SECURE:
    COOKIE_SECURE = True
    _boot_note("OTODOCK_CLOUD is on, so COOKIE_SECURE is on whatever the settings say")

LICENSE_PUSH_TOKEN_MIN = 32


def license_push_token_flaw(token: str) -> str:
    """Why ``token`` cannot be the licence push key, or "": another key
    could pass for it. A person's key starts ``otok_``, and the key gate
    judges such a bearer before any route."""
    if len(token) < LICENSE_PUSH_TOKEN_MIN:
        return f"is shorter than {LICENSE_PUSH_TOKEN_MIN} characters"
    if token.startswith("otok_"):
        return "starts as a person's key does (otok_)"
    raw = token.encode("utf-8", "surrogatepass")
    if API_KEY and hmac.compare_digest(raw, API_KEY.encode("utf-8", "surrogatepass")):
        return "is the master key"
    if METRICS_TOKEN and hmac.compare_digest(raw, METRICS_TOKEN.encode("utf-8", "surrogatepass")):
        return "is the metrics key"
    return ""


LICENSE_PUSH_TOKEN = OTODOCK_LICENSE_PUSH_TOKEN
if LICENSE_PUSH_TOKEN and (_push_flaw := license_push_token_flaw(LICENSE_PUSH_TOKEN)):
    _boot_note(f"OTODOCK_LICENSE_PUSH_TOKEN {_push_flaw}: ignored")
    LICENSE_PUSH_TOKEN = ""

# Local-PBX (Asterisk / FreePBX) telephony adapters are AudioSocket-based — they
# only work where the PBX can reach the phone daemon on the LAN. Enabled by default
# on self-host (the 99% case); OFF on OtoDock cloud (a tenant's LAN PBX can't reach
# a hosted install — cloud telephony goes through Twilio instead). On a self-host an
# explicit OTODOCK_LOCAL_PBX_ENABLED wins (a Twilio-only self-host sets it false); on
# a hosted install the flag wins: a PBX there would be dialled on a private address.
_local_pbx_raw = _cfg_bool("OTODOCK_LOCAL_PBX_ENABLED", None)
LOCAL_PBX_ENABLED = (not OTODOCK_CLOUD) if _local_pbx_raw is None else _local_pbx_raw
if OTODOCK_CLOUD and LOCAL_PBX_ENABLED:
    _boot_note("OTODOCK_LOCAL_PBX_ENABLED is ignored on a hosted install: Twilio only")
    LOCAL_PBX_ENABLED = False


_warn_untrusted_edge(RUNNING_IN_DOCKER, DASHBOARD_PUBLIC_URL, TRUSTED_PROXIES)

# In place: its settings are read here, in the order this module always read them.
from config_containers import (
    DOCKER_SOCKET_PROXY_HOST as DOCKER_SOCKET_PROXY_HOST,
    DOCKER_SOCKET_PROXY_PORT as DOCKER_SOCKET_PROXY_PORT,
    OTODOCK_AGENTS_VOLUME as OTODOCK_AGENTS_VOLUME,
    OTODOCK_MCP_ADDRESS_POOL as OTODOCK_MCP_ADDRESS_POOL,
    OTODOCK_MCP_BUILD_LOCAL as OTODOCK_MCP_BUILD_LOCAL,
    OTODOCK_MCP_DEFAULT_MEM_LIMIT as OTODOCK_MCP_DEFAULT_MEM_LIMIT,
    OTODOCK_NETWORK as OTODOCK_NETWORK,
    PROXY_SERVICE_NAME as PROXY_SERVICE_NAME,
)

_FORCED_SETTINGS = _parse_forced_settings(_cfg("OTODOCK_FORCED_SETTINGS", ""))


def forced_settings() -> dict[str, str]:
    """Operator-forced platform settings, immutable by the admin. Empty unless
    ``OTODOCK_FORCED_SETTINGS`` is configured (managed / cloud installs)."""
    return _FORCED_SETTINGS


# The settings OtoDock cloud manages on a hosted install, whether it forces
# their values or not: the dashboard hides them there and the settings PUT
# refuses them (``api/auth/platform.py``). The dashboard's own list of what it
# hides is ``dashboard/src/lib/cloudHidden.json``: every setting it lists is in
# this set (``tests/auth/test_cloud_walls.py``).
CLOUD_MANAGED_KEYS: frozenset[str] = frozenset({
    "require_2fa", "passkey_login_mode", "password_min_score", "password_min_length",
    "smtp_host", "smtp_port", "smtp_user", "smtp_password", "smtp_from", "smtp_tls",
    "turnstile_site_key", "turnstile_secret_key",
    "session_retention_enabled", "session_retention_days",
    "working_files_retention_enabled", "working_files_retention_days",
    "offboarded_retention_enabled", "offboarded_retention_days",
    "quota_shared_folder_mb", "quota_user_folder_mb",
    "quota_shared_folder_inodes", "quota_user_folder_inodes",
})


def managed_keys() -> set[str]:
    """The setting keys an admin may not set on this install: the forced
    ones, and on a hosted install the ones OtoDock cloud manages."""
    keys = set(forced_settings())
    if OTODOCK_CLOUD:
        keys |= CLOUD_MANAGED_KEYS
    return keys


# In place: its settings are read here, in the order this module always read them.
from config_edition import (
    ALLOW_NEWER_DATABASE as ALLOW_NEWER_DATABASE,
    OTODOCK_AIR_GAPPED as OTODOCK_AIR_GAPPED,
    OTODOCK_LICENSE_KEY as OTODOCK_LICENSE_KEY,
    OTODOCK_QUOTA_HELPER as OTODOCK_QUOTA_HELPER,
    OTODOCK_RELAY_BASE as OTODOCK_RELAY_BASE,
    QUOTA_EXTERNAL_FOLDER_MB_DEFAULT as QUOTA_EXTERNAL_FOLDER_MB_DEFAULT,
    QUOTA_SHARED_FOLDER_INODES_DEFAULT as QUOTA_SHARED_FOLDER_INODES_DEFAULT,
    QUOTA_SHARED_FOLDER_MB_DEFAULT as QUOTA_SHARED_FOLDER_MB_DEFAULT,
    QUOTA_USER_FOLDER_INODES_DEFAULT as QUOTA_USER_FOLDER_INODES_DEFAULT,
    QUOTA_USER_FOLDER_MB_DEFAULT as QUOTA_USER_FOLDER_MB_DEFAULT,
    RELEASE_CHECK_DEFAULT_URL as RELEASE_CHECK_DEFAULT_URL,
    RELEASE_CHECK_ENABLED as RELEASE_CHECK_ENABLED,
    RELEASE_CHECK_URL as RELEASE_CHECK_URL,
    STORAGE_QUOTAS_FORCE_SOFT as STORAGE_QUOTAS_FORCE_SOFT,
    TURNSTILE_SECRET_KEY as TURNSTILE_SECRET_KEY,
    TURNSTILE_SITE_KEY as TURNSTILE_SITE_KEY,
)

# --- Auth mode ---
AUTH_PROVIDER_BYPASS = _cfg_bool("AUTH_PROVIDER_BYPASS", False)

# --- OIDC provider ---
OIDC_ENABLED = _cfg_bool("OIDC_ENABLED", False)
OIDC_PROVIDER_NAME = _cfg("OIDC_PROVIDER_NAME", "SSO")
OIDC_DISCOVERY_URL = _cfg("OIDC_DISCOVERY_URL", "")
OIDC_CLIENT_ID = _cfg("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = _cfg("OIDC_CLIENT_SECRET", "")
OIDC_AUTHORIZE_URL = _cfg("OIDC_AUTHORIZE_URL", "")
OIDC_TOKEN_URL = _cfg("OIDC_TOKEN_URL", "")
OIDC_USERINFO_URL = _cfg("OIDC_USERINFO_URL", "")
OIDC_LOGOUT_URL = _cfg("OIDC_LOGOUT_URL", "")
# The ID token's signature keys and issuer (auth/providers/oidc_provider.py
# verify_id_token): the discovery document's unless set; with neither, the
# token's own issuer when it shares the token endpoint's origin.
OIDC_JWKS_URL = _cfg("OIDC_JWKS_URL", "")
OIDC_ISSUER = _cfg("OIDC_ISSUER", "")
# The ID token signing algorithms the provider announces (discovery).
OIDC_ID_TOKEN_ALGS: list[str] = []
OIDC_SCOPES = _cfg("OIDC_SCOPES", "openid profile email groups")
if "openid" not in OIDC_SCOPES.split():
    # The sign-in needs an ID token, which only the openid scope returns.
    OIDC_SCOPES = f"openid {OIDC_SCOPES}".strip()
OIDC_REDIRECT_URI = _cfg("OIDC_REDIRECT_URI", "") or (
    f"{DASHBOARD_PUBLIC_URL.rstrip('/')}/auth/callback" if DASHBOARD_PUBLIC_URL else ""
)
OIDC_ROLE_ADMIN_GROUP = _cfg("OIDC_ROLE_ADMIN_GROUP", "")
OIDC_ROLE_CREATOR_GROUP = _cfg("OIDC_ROLE_CREATOR_GROUP", "")
OIDC_ROLE_MEMBER_GROUP = _cfg("OIDC_ROLE_MEMBER_GROUP", "")
# The identity-provider confirm is a plain login
# round trip by default: the provider says whether the signed-in browser is
# the same account, and a signed-in one answers at once. True asks the
# provider for a new login instead (prompt=login, max_age=0) and refuses an
# answer whose ``auth_time`` is older than the click — only for a provider
# whose flows honour that (Authentik's defaults do not: they land the
# browser on the callback with no answer, or let the old session through).
OIDC_CONFIRM_FRESH_LOGIN = _cfg_bool("OIDC_CONFIRM_FRESH_LOGIN", False)
# With the fresh login on, an ID token without ``auth_time`` passes unless
# this is true (some providers omit the claim).
OIDC_CONFIRM_REQUIRE_AUTH_TIME = _cfg_bool("OIDC_CONFIRM_REQUIRE_AUTH_TIME", False)

# Explicit UA — Authentik (and many WAFs) reject the default Python client
# User-Agents with 403.
OIDC_DISCOVERY_USER_AGENT = "OtoDock/1.0 OIDC-Discovery"


def apply_oidc_discovery(meta: dict) -> None:
    """Fill any OIDC endpoint URL not explicitly set via env from a parsed
    .well-known/openid-configuration document. Explicit env vars always win —
    a URL that already has a value is never overwritten. Shared by the
    import-time fetch below and the lazy re-discovery in
    auth.providers.oidc_provider (for an IdP that boots slower than the proxy).
    """
    global OIDC_AUTHORIZE_URL, OIDC_TOKEN_URL, OIDC_USERINFO_URL, OIDC_LOGOUT_URL
    global OIDC_JWKS_URL, OIDC_ISSUER, OIDC_ID_TOKEN_ALGS
    OIDC_AUTHORIZE_URL = OIDC_AUTHORIZE_URL or meta.get("authorization_endpoint", "")
    OIDC_TOKEN_URL = OIDC_TOKEN_URL or meta.get("token_endpoint", "")
    OIDC_USERINFO_URL = OIDC_USERINFO_URL or meta.get("userinfo_endpoint", "")
    OIDC_LOGOUT_URL = OIDC_LOGOUT_URL or meta.get("end_session_endpoint", "")
    OIDC_JWKS_URL = OIDC_JWKS_URL or meta.get("jwks_uri", "")
    OIDC_ISSUER = OIDC_ISSUER or meta.get("issuer", "")
    algs = meta.get("id_token_signing_alg_values_supported")
    if not OIDC_ID_TOKEN_ALGS and isinstance(algs, list):
        OIDC_ID_TOKEN_ALGS = [a for a in algs if isinstance(a, str) and a.lower() != "none"]


# OIDC discovery: if OIDC_DISCOVERY_URL is set, fetch .well-known and
# populate any of OIDC_{AUTHORIZE,TOKEN,USERINFO,LOGOUT}_URL that
# weren't individually set. Explicit env vars always win. Failures
# log a warning but don't block startup — the endpoints are then
# re-discovered lazily on the next SSO login attempt
# (auth.providers.oidc_provider.ensure_oidc_discovery), so an IdP that
# comes up after the proxy doesn't require a proxy restart.
if OIDC_ENABLED and OIDC_DISCOVERY_URL and not CHECK_WORKER:
    import json as _json
    import urllib.request as _urllib_request
    try:
        _req = _urllib_request.Request(
            OIDC_DISCOVERY_URL,
            headers={"User-Agent": OIDC_DISCOVERY_USER_AGENT},
        )
        with _urllib_request.urlopen(_req, timeout=5) as _resp:
            _meta = _json.loads(_resp.read())
        apply_oidc_discovery(_meta)
    except (OSError, ValueError, AttributeError, http.client.HTTPException) as _e:
        _boot_note(f"WARN: OIDC discovery failed for {OIDC_DISCOVERY_URL}: {_e}")

# Group → role mapping, built only from explicitly-set env vars. An OIDC
# deployment that wants role mapping MUST set the three OIDC_ROLE_*_GROUP
# env vars; there is intentionally no implicit default group naming.
OIDC_ROLE_GROUPS: dict[str, str] = {}
if OIDC_ROLE_ADMIN_GROUP:
    OIDC_ROLE_GROUPS[OIDC_ROLE_ADMIN_GROUP] = "admin"
if OIDC_ROLE_CREATOR_GROUP:
    OIDC_ROLE_GROUPS[OIDC_ROLE_CREATOR_GROUP] = "creator"
if OIDC_ROLE_MEMBER_GROUP:
    OIDC_ROLE_GROUPS[OIDC_ROLE_MEMBER_GROUP] = "member"


# WOPI / Collabora
WOPI_SECRET = _cfg("WOPI_SECRET", JWT_SECRET)
# Accept a WOPI call that carries no signature of Collabora (api/media/wopi_proof):
# for an older Collabora, or an operator's own one, that has no proof key yet. It
# takes effect only while Collabora advertises no key; off unless set. While it
# does, the editor's save with a pass that ran out is not kept (an unsigned
# call names no sender once its pass has run out).
WOPI_ACCEPT_UNSIGNED = _cfg_bool("WOPI_ACCEPT_UNSIGNED", False)
# COLLABORA_URL auto-derives to sub-path mode (the default): the platform proxy
# reverse-proxies /collabora/* internally, so users get a working preview just
# by setting DASHBOARD_PUBLIC_URL. Override explicitly for:
#   - subdomain mode: COLLABORA_URL=https://collabora.example.com
#   - central cloud: COLLABORA_URL=https://office.example.com
# With both DASHBOARD_PUBLIC_URL and COLLABORA_URL empty (an unconfigured
# platform) there is no Office editor: a PDF or a picture still shows in the
# dashboard's viewer. With the Collabora container stopped the proxy returns
# 502 on iframe load.
def _default_collabora_url() -> str:
    if not DASHBOARD_PUBLIC_URL:
        return ""
    return f"{DASHBOARD_PUBLIC_URL.rstrip('/')}/collabora"

COLLABORA_URL = _cfg("COLLABORA_URL", _default_collabora_url())
# Internal URL that Collabora (inside Docker) uses to reach proxy WOPI endpoints.
# Must bypass Cloudflare/Authentik — direct to proxy on the host network.
#
# Auto-derived from the deployment shape. A proxy in Docker Compose
# (RUNNING_IN_DOCKER) is reached by service DNS, the PROXY_SERVICE_NAME host
# on the proxy's port (the shipped compose names the proxy service
# `otodock-proxy`). A proxy on the host (a native install with the Docker
# Collabora of file-tools-mcp) is reached as host.docker.internal on the
# proxy's port, which works on Linux because the file-tools-mcp compose
# already declares `extra_hosts: host.docker.internal:host-gateway`.
#
# Same deployment split (and the same proxy service-DNS name) as the Docker-MCP
# callback host in ``core/config/deployment.proxy_callback_host`` — keyed on
# RUNNING_IN_DOCKER + PROXY_SERVICE_NAME so WOPI and
# ``${platform.proxy_url_for_docker}`` always resolve to the SAME proxy host.
# K8s and unusual setups override `WOPI_BASE_URL` via `config.env` to point at
# the cluster service DNS (e.g. http://otodock-proxy.otodock.svc.cluster.local:8400).
def _default_wopi_base_url() -> str:
    if RUNNING_IN_DOCKER:
        return f"http://{PROXY_SERVICE_NAME}:{PORT}"
    return f"http://host.docker.internal:{PORT}"

WOPI_BASE_URL = _cfg("WOPI_BASE_URL", _default_wopi_base_url())


AUDIOSOCKET_PUBLIC_HOST = _cfg("OTO_AUDIOSOCKET_PUBLIC_HOST", _default_audiosocket_public_host())
# True when the operator never set the key and the fallback autodetect ran —
# the phone adapters use this to warn when that autodetect happened inside a
# container (the detected IP is the container's own, unreachable by the PBX).
AUDIOSOCKET_PUBLIC_HOST_AUTODETECTED = not _cfg("OTO_AUDIOSOCKET_PUBLIC_HOST")

# Whether TLS terminates in front of Collabora (drives the scheme of its
# origin check and generated self-URLs). Plain-http installs (LAN T1 on
# :8400) need false or the WS origin check expects https and rejects the
# editor socket. Docker installs carry it in config.env, which the T2 compose
# file reads (upgrade.sh, install.sh and the wizard write it, scripts/compose.sh
# exports it); a native install gets it in the file-tools .env from here.
def sync_collabora_scheme() -> str | None:
    """Keep config.env's ``COLLABORA_SSL_TERMINATION`` on the scheme of the
    ``DASHBOARD_PUBLIC_URL`` the same file sets, as Collabora's entrypoint
    derived it at every start before 26.04 (whose image has no shell): the
    line is written when it is missing or disagrees, and the boot log says
    the editor follows at the next ``docker compose up -d``. Left alone when
    the file sets no ``DASHBOARD_PUBLIC_URL``, or sets ``COLLABORA_URL`` (a
    Collabora on its own address keeps the operator's value). Returns the
    value written, or None."""
    url = (_file_cfg.get("DASHBOARD_PUBLIC_URL") or "").strip()
    if not url or (_file_cfg.get("COLLABORA_URL") or "").strip():
        return None
    want = collabora_ssl_termination_for(url)
    have = (_file_cfg.get("COLLABORA_SSL_TERMINATION") or "").strip().lower()
    if have and (have in ("1", "true", "yes", "on")) == (want == "true"):
        return None
    try:
        _set_config_line("COLLABORA_SSL_TERMINATION", want)
    except OSError as e:
        _boot_note(f"WARNING: COLLABORA_SSL_TERMINATION should be {want} for "
                   f"DASHBOARD_PUBLIC_URL={url}, and config.env could not be written "
                   f"({type(e).__name__}): set it by hand, then run docker compose up -d")
        return None
    _boot_note(f"COLLABORA_SSL_TERMINATION={want} written to config.env (the scheme of "
               "DASHBOARD_PUBLIC_URL): a Docker install's document editor follows at the "
               "next docker compose up -d")
    return want


if not CHECK_WORKER:
    sync_collabora_scheme()
COLLABORA_SSL_TERMINATION = _cfg(
    "COLLABORA_SSL_TERMINATION", collabora_ssl_termination_for(DASHBOARD_PUBLIC_URL),
)

# Path prefix Collabora is mounted under on the dashboard's domain. Empty for
# subdomain deployments (e.g. https://collabora.example.com); set to e.g.
# "/collabora" for same-domain sub-path deployments where the reverse proxy
# routes ${DASHBOARD_PUBLIC_URL}/collabora/* to the Collabora container WITHOUT
# stripping the prefix (Collabora's own service_root awareness handles the
# routing internally). Auto-derived from the URL path of COLLABORA_URL so a
# user only sets COLLABORA_URL and everything downstream lines up.
def _default_service_root() -> str:
    if not COLLABORA_URL:
        return ""
    try:
        from urllib.parse import urlparse
        return urlparse(COLLABORA_URL).path.rstrip("/") or ""
    except ValueError:
        return ""

COLLABORA_SERVICE_ROOT = _cfg("COLLABORA_SERVICE_ROOT", _default_service_root())

# Where the platform proxy reaches the Collabora container internally for
# sub-path reverse-proxying (api/media/collabora_proxy.py). Default suits native
# install / dev (host port 9981); Docker-compose deployments override to
# `http://collabora:9980` (service DNS) when the proxy itself runs in compose.
# Only consulted in sub-path mode (COLLABORA_URL on the dashboard's host);
# ignored in subdomain / central-cloud modes where the proxy doesn't intercept
# /collabora/* at all.
COLLABORA_BACKEND_URL = _cfg("COLLABORA_BACKEND_URL", "http://localhost:9981")


_collabora_bind_raw = _cfg("COLLABORA_BIND_IP", "")
COLLABORA_BIND_IP = collabora_bind_ip_for(_collabora_bind_raw)
if _collabora_bind_raw.strip() and COLLABORA_BIND_IP != _collabora_bind_raw.strip():
    _boot_note(f"WARNING: COLLABORA_BIND_IP={_collabora_bind_raw!r} is not an IP address: the document "
               "editor's port 9981 stays on 127.0.0.1")

# Google Workspace OAuth
GOOGLE_OAUTH_CLIENT_ID = _cfg("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET = _cfg("GOOGLE_OAUTH_CLIENT_SECRET", "")
_google_redirect_default = (
    f"{DASHBOARD_PUBLIC_URL.rstrip('/')}/v1/oauth/google/callback"
    if DASHBOARD_PUBLIC_URL else ""
)
GOOGLE_OAUTH_REDIRECT_URI = _cfg(
    "GOOGLE_OAUTH_REDIRECT_URI", _google_redirect_default
)


_unknown_keys = unknown_config_keys(
    _file_cfg.keys(), _CFG_KEYS_READ | LAZY_CONFIG_KEYS | FOREIGN_CONFIG_KEYS,
)
if _unknown_keys:
    _boot_note(
        f"WARNING: {_config_env} sets keys no OtoDock component reads: "
        f"{', '.join(_unknown_keys)} (a misspelt key is silently ignored; "
        f"config.env.example lists every key)."
    )
