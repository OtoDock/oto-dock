"""The sizes and counts a request, a file, an upload, a sync, an archive and an image are held to,
the trusted proxy hops, the loop watchdog, the hashing and webhook-check concurrency, and the
keyed rate limits."""

import os

from config_env import _cfg, _cfg_float, _cfg_int

# ---------------------------------------------------------------------------
# Rate limiting + request-size + pagination limits (centralized, env-overridable)
# ---------------------------------------------------------------------------
# Trusted reverse-proxy hops. EMPTY (default) → the X-Forwarded-For header is NOT
# trusted: the real socket peer is used for rate-limiting + the LAN gate, so a
# client cannot spoof its source IP. Behind a reverse proxy / load balancer, set
# this to the proxy's address(es) (comma-separated IPs or CIDRs) so XFF is
# honoured ONLY from those hops.
TRUSTED_PROXIES = [s.strip() for s in _cfg("TRUSTED_PROXY", "").split(",") if s.strip()]


# Event-loop stall watchdog (core/loop_watchdog.py): a daemon thread logs the
# loop thread's stack when the loop stops ticking for longer than this many
# seconds, and counts stalls for the ``loop`` block of GET /v1/admin/health. 0 disables it. Added
# after the 2026-09-03 stall, whose blocking frame had to be reconstructed
# from health-probe gaps because nothing in the frozen window was logged.
LOOP_WATCHDOG_THRESHOLD_S = _cfg_float("LOOP_WATCHDOG_THRESHOLD_S", 2.0)


# Shorter stalls, from this long up, are logged once with the stalled stack
# and counted in the ``loop`` histogram. 0 disables them.
LOOP_WATCHDOG_REPORT_S = _cfg_float("LOOP_WATCHDOG_REPORT_S", 0.25)


# The command check (auth/check_call.py) reads every tool call in a reader
# process (core/check_pool.py), never on the event loop. A reading is stopped
# and its call refused after this many seconds of the reader's own processor
# time, from 1 to 60. A machine too slow for honest long commands raises it.
COMMAND_CHECK_LIMIT_S = min(60.0, _cfg_float("COMMAND_CHECK_LIMIT_S", 10.0, minimum=1.0))


def _cores() -> int:
    """The cores this process may run on."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


# How many reader processes check commands, from 1 to 8: two, and one where
# the server has one core. The count is no defence against slow commands: a
# session's allowance is.
COMMAND_CHECK_WORKERS = min(8, _cfg_int("COMMAND_CHECK_WORKERS", 2 if _cores() > 1 else 1, minimum=1))


# Per-sandbox cap on the RAM-backed ``/tmp`` tmpfs (bwrap ``--size``), in MB.
# ``/tmp`` is the agent's HOME (package caches, model downloads) and the CLI's
# runtime root; every local sandbox has its own, so an uncapped fleet can
# commit N × RAM/2. Bounded by half the host's RAM at use (never looser than
# the kernel default); 0 disables; ignored where bubblewrap lacks ``--size``
# (0.6.1). See core/sandbox/sandbox_render.py::effective_tmp_cap_mb.
SANDBOX_TMP_SIZE_MB = _cfg_int("SANDBOX_TMP_SIZE_MB", 4096)


# Universal per-file size cap: ONE knob for the satellite sync engine (manifest
# + push/pull legs) AND every dashboard/chat upload (both hit POST /v1/upload).
# Satellites learn the sync cap via the auth_result policy handshake: the proxy
# config is the single source of truth.
MAX_FILE_MB = _cfg_int("OTODOCK_MAX_FILE_MB", 2048)


MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024


# The largest body read in one request, whatever the file limit: a one-request
# upload (spooled to the proxy's temp folder, then copied), the transcription's
# upload and the document editor's save (held in memory). A bigger file travels
# in pieces (the chunked upload), as the dashboard sends every file over a chunk.
# No setting: it bounds what one request may hold, not what a file may be.
UPLOAD_ONE_REQUEST_MAX_BYTES = min(MAX_FILE_BYTES, 1024 * 1024 * 1024)


# Files larger than this are NOT backed up to the recover-bin. A person's delete
# and an overwrite still proceed. A paired machine's absence at a merge removes
# no such file, and a merge's delete there leaves an edit of it
# (core/remote/sync/keep.py). The sync's own file limit unless set: a file that
# can travel can be kept. The bin's cap is the agent's shared folder limit, and
# a copy is copied a chunk at a time, never held whole.
RECOVER_BIN_MAX_BYTES = _cfg_int("RECOVER_BIN_MAX_MB", MAX_FILE_MB) * 1024 * 1024


SYNC_MAX_FILE_BYTES = MAX_FILE_BYTES  # alias read by core/remote/file_sync.py


MAX_UPLOAD_SIZE_BYTES = MAX_FILE_BYTES  # alias read live by api/media/uploads.py


# Sync-ignore rule table: marker-confirmed generated/build-dir exclusion for
# satellite workspace sync (1.5). Shipped to every satellite in the
# auth_result policy handshake and applied to the proxy's own per-machine
# manifest walk (core/remote/file_sync.py holds the engine
# + full semantics; from the 1.5 sync-ignore design round).
#
# EVOLUTION CONTRACT — read before editing:
#   * ADDITIVE data edits (new named rule, new marker, new veto entry) are
#     safe proxy-only changes: every satellite applies whatever v1 table
#     the handshake carries, no satellite release needed.
#   * Any FORMAT/semantic change requires version=2 + a NEW satellite
#     capability gate (satellites reject unknown versions → legacy walk, so
#     the proxy would have to compute legacy manifests for them or the diff
#     misattributes whole trees as deletes).
#   * A named rule WITHOUT sibling evidence is refused by validation — bare
#     dir-name exclusion is exactly the false-positive class this design
#     forbids (a project root merely NAMED `target` must keep syncing).
#   * Veto entries must be files that THEMSELVES SYNC (never `.git` — the
#     platform copy lacks it and the two walks would disagree → churn).
SYNC_IGNORE_RULES: dict = {
    "version": 1,
    "in_dir_markers": [
        # Cache Directory Tagging spec (bford.info/cachedir) — cargo>=1.46
        # target/, uv caches+venvs, pytest/ruff/mypy caches write it. Only
        # honored with the spec signature (first 43 bytes).
        {"file": "CACHEDIR.TAG", "signed": True},
        {"file": "CMakeCache.txt"},       # any CMake build tree, any name
        {"file": "project.assets.json"},  # NuGet obj dir, any name
        {"dir": "meson-info"},            # Meson builddir (never in-tree)
    ],
    "named": [
        {"dir": "target", "siblings": ["Cargo.toml", "pom.xml", "build.sbt"]},
        {"dir": "build", "siblings": ["build.gradle", "build.gradle.kts",
                                      "settings.gradle", "settings.gradle.kts",
                                      "pubspec.yaml"]},
        {"dir": "obj", "sibling_globs": ["*.csproj", "*.fsproj", "*.vbproj"]},
        {"dir": "Pods", "siblings": ["Podfile"]},
        {"dir": "_build", "siblings": ["mix.exs"]},
        {"dir": "dist-newstyle", "siblings": ["cabal.project"],
         "sibling_globs": ["*.cabal"]},
        {"dir": "zig-out", "siblings": ["build.zig"]},
    ],
    "veto_files": ["CMakeLists.txt", "Cargo.toml", "package.json",
                   "pyproject.toml", "setup.py", "go.mod", "pom.xml",
                   "build.gradle", "build.gradle.kts", "mix.exs",
                   "composer.json", "Gemfile", "pubspec.yaml", "build.sbt",
                   "build.zig", "meson.build"],
    "veto_globs": ["*.csproj", "*.cabal"],
}


# Sync-delta telemetry (alert-only — sync NEVER pauses): an admin
# notification fires when one reconcile plans more than this many new
# pull-side files / bytes, or the per-turn inbound write counter crosses it
# within its rolling window. Signal for extending SYNC_IGNORE_RULES, never a
# decision point.
SYNC_DELTA_ALERT_FILES = _cfg_int("OTODOCK_SYNC_DELTA_ALERT_FILES", 2000)


SYNC_DELTA_ALERT_BYTES = _cfg_int("OTODOCK_SYNC_DELTA_ALERT_MB", 500) * 1024 * 1024


# Chunk size handed to browsers by POST /v1/upload/chunked/init. Files bigger
# than one chunk upload as N sequential ≤chunk-size requests, so CDN/gateway
# request-body caps (Cloudflare ~100MB Free/Pro, nginx client_max_body_size)
# never see the whole file. The default keeps a 1GB file at 32 requests while
# clearing common edge caps with a 3× margin. The server DICTATES this value —
# clients slice strictly by what init returns (a client-chosen size would
# invite silent offset corruption).
UPLOAD_CHUNK_MB = _cfg_int("OTODOCK_UPLOAD_CHUNK_MB", 32)


UPLOAD_CHUNK_BYTES = UPLOAD_CHUNK_MB * 1024 * 1024


# Chunked-upload staging bounds: open uploads per user (429) and in total
# (503), staged MB per user (429; never below one file's cap), and how long
# an upload may wait for its FIRST chunk before the sweep drops it (one
# with chunks keeps the 24 h resume window). 0 = no cap for the counts.
UPLOAD_MAX_OPEN = _cfg_int("OTODOCK_UPLOAD_MAX_OPEN", 4)


UPLOAD_MAX_OPEN_TOTAL = _cfg_int("OTODOCK_UPLOAD_MAX_OPEN_TOTAL", 256)


UPLOAD_STAGING_USER_MB = _cfg_int("OTODOCK_UPLOAD_STAGING_USER_MB", 2 * MAX_FILE_MB, minimum=MAX_FILE_MB)


UPLOAD_FIRST_CHUNK_S = _cfg_int("OTODOCK_UPLOAD_FIRST_CHUNK_S", 3600)


# Free space a new upload must leave on the data disk: the larger of the two
# (507 below it).
MIN_FREE_DISK_MB = _cfg_int("OTODOCK_MIN_FREE_DISK_MB", 5120)


MIN_FREE_DISK_PCT = _cfg_float("OTODOCK_MIN_FREE_DISK_PCT", 5)


# Global cap on CONCURRENT LARGE outbound (proxy→satellite) workspace pushes,
# across ALL machines and both push paths (live fan-out + initial-sync push
# branch). Per-machine pacing already exists (windowed acks + the two-lane
# writer); this bounds the AGGREGATE — default 3 ≈ max 24MB in-flight
# regardless of machine count. 0 = unlimited (gate disabled).
SYNC_FANOUT_CONCURRENCY = _cfg_int("OTODOCK_SYNC_FANOUT_CONCURRENCY", 3)


# Pushes SMALLER than this bypass the gate entirely (no slot, no queued row):
# a small file is a handful of 512KB frames already bounded by the bulk queue,
# and gating it would head-of-line-block live edits behind bulk transfers.
SYNC_FANOUT_MIN_MB = _cfg_int("OTODOCK_SYNC_FANOUT_MIN_MB", 4)


# A satellite's file_changed frames: appliers in flight per machine (frames
# past it are dropped with a rate-limited warning; 0 = no shedding),
# appliers running at once per machine and in total, and the size of the
# last-change stamp map.
SAT_FILE_CHANGED_MAX_INFLIGHT_PER_MACHINE = _cfg_int("SAT_FILE_CHANGED_MAX_INFLIGHT_PER_MACHINE", 64)


SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE = _cfg_int("SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE", 4, minimum=1)


SAT_FILE_CHANGED_CONCURRENCY_GLOBAL = _cfg_int("SAT_FILE_CHANGED_CONCURRENCY_GLOBAL", 8, minimum=1)


SAT_FILE_CHANGED_STAMP_MAX = _cfg_int("SAT_FILE_CHANGED_STAMP_MAX", 4096, minimum=1)


# Threads that write, fsync and rename uploaded and pulled files.
FILE_COMMIT_WORKERS = _cfg_int("FILE_COMMIT_WORKERS", 4, minimum=1)


# Global BACKSTOP cap on request body size (bytes), enforced by an ASGI
# middleware via Content-Length. Defaults to what one request may carry plus
# a margin: no route reads more whole, and a larger file travels in pieces
# (→ 413); finer per-endpoint caps still apply underneath.
MAX_REQUEST_BODY_BYTES = _cfg_int("MAX_REQUEST_BODY_BYTES", UPLOAD_ONE_REQUEST_MAX_BYTES + 64 * 1024 * 1024)


# Tiered body caps under that backstop, counted on the streamed bytes: the
# login routes, the webhook receivers, a request with no valid credential (a
# dashboard session cookie, the service key or a session token as the bearer,
# or a WOPI access token on the WOPI and Collabora routes; one that is
# presented but does not validate gets 401), and every other route off the
# upload allowlist (which keeps the backstop). 0 turns a tier off (the
# backstop still applies).
MAX_AUTH_BODY_BYTES = _cfg_int("MAX_AUTH_BODY_BYTES", 64 * 1024)


MAX_WEBHOOK_BODY_BYTES = _cfg_int("MAX_WEBHOOK_BODY_BYTES", 2 * 1024 * 1024)


# The webhook caps a route lifts to once its sender is checked
# (api/events/webhook_body.py): a signed delivery of a large-event provider
# (GitHub, GitLab, Jira) and a trigger fire whose API key verified. Never
# below MAX_WEBHOOK_BODY_BYTES; 0 is the backstop.
MAX_WEBHOOK_SIGNED_BODY_BYTES = _cfg_int("MAX_WEBHOOK_SIGNED_BODY_BYTES", 25 * 1024 * 1024)


MAX_WEBHOOK_KEYED_BODY_BYTES = _cfg_int("MAX_WEBHOOK_KEYED_BODY_BYTES", 25 * 1024 * 1024)


# Webhook bodies being read at once, in bytes: in all (half of it for
# unchecked senders) and per client address. 0 turns a bound off.
MAX_WEBHOOK_INFLIGHT_BYTES = _cfg_int("MAX_WEBHOOK_INFLIGHT_BYTES", 128 * 1024 * 1024)


MAX_WEBHOOK_INFLIGHT_BYTES_PER_CLIENT = _cfg_int("MAX_WEBHOOK_INFLIGHT_BYTES_PER_CLIENT", 32 * 1024 * 1024)


MAX_UNAUTH_BODY_BYTES = _cfg_int("MAX_UNAUTH_BODY_BYTES", 64 * 1024)


MAX_JSON_BODY_BYTES = _cfg_int("MAX_JSON_BODY_BYTES", 8 * 1024 * 1024)


# Hard ceiling for any paginated list endpoint's page size.
MAX_PAGE_SIZE = _cfg_int("MAX_PAGE_SIZE", 500)


# A text file larger than this is not read inline by the files API (413):
# the client downloads it instead.
INLINE_TEXT_MAX_BYTES = _cfg_int("INLINE_TEXT_MAX_BYTES", 5 * 1024 * 1024)


# Workspace zip downloads: builds at once, paths in one request, files in
# one archive and the total input size (413 past the last three).
ZIP_MAX_CONCURRENT = _cfg_int("ZIP_MAX_CONCURRENT", 2, minimum=1)


ZIP_MAX_PATHS = _cfg_int("ZIP_MAX_PATHS", 500)


ZIP_MAX_ENTRIES = _cfg_int("ZIP_MAX_ENTRIES", 100000)


ZIP_MAX_INPUT_MB = _cfg_int("ZIP_MAX_INPUT_MB", 4096)


# Workspace copies through the files API: the bytes and the files one
# request may copy across all its sources (a source past either fails;
# 0 = no cap).
COPY_MAX_INPUT_MB = _cfg_int("COPY_MAX_INPUT_MB", 4096)


COPY_MAX_ENTRIES = _cfg_int("COPY_MAX_ENTRIES", 100000)


# Workspace moves and copies through the files API: the paths one request
# names (413 past it, counted before any is read; 0 = no cap).
FILE_OP_MAX_PATHS = _cfg_int("FILE_OP_MAX_PATHS", 500)


# Temporary public image URLs (/v1/images/temp): the mint copies the image,
# so each copy is capped, and so are the copies one session and all
# sessions hold at once.
TEMP_IMAGE_MAX_BYTES = _cfg_int("TEMP_IMAGE_MAX_MB", 20) * 1024 * 1024


TEMP_IMAGE_MAX_PER_SESSION = _cfg_int("TEMP_IMAGE_MAX_PER_SESSION", 20)


TEMP_IMAGE_MAX_TOTAL_BYTES = _cfg_int("TEMP_IMAGE_MAX_TOTAL_MB", 256) * 1024 * 1024


# Password hashes (bcrypt, about a core for 250 ms each) computed at once;
# the rest wait their turn off the event loop.
AUTH_HASH_CONCURRENCY = _cfg_int("AUTH_HASH_CONCURRENCY", 4, minimum=1)


# Password hashes waiting their turn; past this a login or a password change
# is answered 503 with Retry-After instead of queueing.
AUTH_HASH_MAX_WAITERS = _cfg_int("AUTH_HASH_MAX_WAITERS", 64)


# Webhook-fire key checks (bcrypt) at once, and how many may wait before
# further fires are refused (503).
WEBHOOK_KEY_VERIFY_CONCURRENCY = _cfg_int("WEBHOOK_KEY_VERIFY_CONCURRENCY", 2, minimum=1)


WEBHOOK_KEY_VERIFY_MAX_WAITERS = _cfg_int("WEBHOOK_KEY_VERIFY_MAX_WAITERS", 16)


# Max total DECOMPRESSED size of an uploaded community-MCP zip (zip-bomb guard).
MCP_ZIP_DECOMPRESSED_MAX = _cfg_int("MCP_ZIP_DECOMPRESSED_MAX", 500 * 1024 * 1024)


def _rate_limit_rule(prefix: str, mx: int, window: int, base_block: int, max_block: int) -> dict:
    """One keyed-rate-limit bucket config, each field env-overridable as
    ``RATE_LIMIT_<PREFIX>_{MAX,WINDOW,BLOCK,MAX_BLOCK}``."""
    return {
        "max": _cfg_int(f"RATE_LIMIT_{prefix}_MAX", mx),
        "window": _cfg_int(f"RATE_LIMIT_{prefix}_WINDOW", window),
        "base_block": _cfg_int(f"RATE_LIMIT_{prefix}_BLOCK", base_block),
        "max_block": _cfg_int(f"RATE_LIMIT_{prefix}_MAX_BLOCK", max_block),
    }


# bucket → {max, window, base_block, max_block} (seconds, except ``max`` = count
# within the window). Consumed by ``auth/rate_limiter.py``. ``login`` preserves
# the historical thresholds; the rest gate previously-unlimited surfaces.
# Keys one rate-limit bucket keeps at most (auth/rate_limiter.py).
RATE_LIMIT_MAX_KEYS = _cfg_int("RATE_LIMIT_MAX_KEYS", 50000, minimum=100)


RATE_LIMIT_RULES = {
    "login":   _rate_limit_rule("LOGIN", 10, 900, 900, 14400),
    # Wrong passwords from a trusted-device browser (the device cookie skips
    # the account tarpit), per device: past it that browser is an unknown one.
    "login_device": _rate_limit_rule("LOGIN_DEVICE", 5, 900, 900, 3600),
    "2fa":     _rate_limit_rule("2FA", 10, 900, 900, 3600),
    "forgot":  _rate_limit_rule("FORGOT", 5, 3600, 3600, 14400),
    "reset":   _rate_limit_rule("RESET", 10, 3600, 1800, 14400),
    "invite":  _rate_limit_rule("INVITE", 10, 3600, 1800, 14400),
    # Passkey login ceremony: each attempt = options + verify (2 hits).
    "passkey": _rate_limit_rule("PASSKEY", 30, 900, 900, 3600),
    # Per-trigger SUCCESS throttle — generous (10/s sustained) so a legitimately
    # busy integration isn't dropped; only a runaway/leaked-key flood trips it.
    "webhook": _rate_limit_rule("WEBHOOK", 600, 60, 30, 600),
    # Per-address webhook AUTH-FAILURE throttle — strict, to rate-limit key brute force.
    "webhook_auth": _rate_limit_rule("WEBHOOK_AUTH", 20, 300, 300, 3600),
    # Per-USER password-confirm throttle (change-password/change-email/
    # TOTP-disable/passkey management): these re-verify the account password
    # on an already-authed session, so without a cap a stolen session cookie
    # is an unbounded online password oracle.
    "confirm": _rate_limit_rule("CONFIRM", 10, 900, 900, 3600),
    # An agent opening one of its apps on a user's screen: a few per minute,
    # never a stream of interruptions.
    "app_open": _rate_limit_rule("APP_OPEN", 3, 60, 60, 300),
    # Shares created per user: a share is an exfiltration channel, so a
    # burst of them is never legitimate.
    "share_create": _rate_limit_rule("SHARE_CREATE", 10, 3600, 1800, 7200),
    # Reports of an agent's reply per user, repeats included (the route also
    # caps new reports at 20 an hour in the database).
    "reply_report": _rate_limit_rule("REPLY_REPORT", 60, 3600, 600, 3600),
    # SSO sign-ins started per address: each one holds a state the callback
    # needs, so a flood of anonymous starts must not push others out.
    "sso_start": _rate_limit_rule("SSO_START", 60, 300, 300, 3600),
    # Wrong passwords on an external link, per client address and per link
    # (failures only, like the login bucket).
    "share_unlock_ip": _rate_limit_rule("SHARE_UNLOCK_IP", 10, 300, 300, 3600),
    "share_unlock_share": _rate_limit_rule("SHARE_UNLOCK_SHARE", 10, 300, 300, 3600),
    # Wrong keys on the cloud's licence push, per address (failures only).
    "license_push": _rate_limit_rule("LICENSE_PUSH", 10, 300, 300, 3600),
    # An app's inbound hooks: the one
    # unauthenticated write path into the platform — counted per client IP
    # once the app row is found (a malformed or unknown id is a 404 that
    # counts nothing), skipped when the resolver says the address is shared
    # by every client, and per app (a vendor's honest burst passes; a flood
    # trips it).
    "app_inbound_ip": _rate_limit_rule("APP_INBOUND_IP", 120, 60, 60, 600),
    "app_inbound_app": _rate_limit_rule("APP_INBOUND_APP", 600, 60, 30, 600),
    # Failed inbound-hook signatures, per hook (and per client address for a
    # distinct client), checked right before the next verification.
    "app_inbound_fail": _rate_limit_rule("APP_INBOUND_FAIL", 20, 300, 300, 3600),
    # Webhook-fire key failures per key prefix, checked before bcrypt runs.
    "webhook_prefix": _rate_limit_rule("WEBHOOK_PREFIX", 10, 300, 300, 3600),
    # A person's API key on the public routes: calls per verified key, and
    # unknown keys per client address (met only by a token with no cached
    # verdict, counted only for a token that matches no key).
    "api_key_call": _rate_limit_rule("API_KEY_CALL", 600, 60, 60, 600),
    "api_key_fail": _rate_limit_rule("API_KEY_FAIL", 20, 300, 300, 3600),
    # Vendor and relay webhook receivers, per client IP (unauthenticated).
    "webhook_receive_ip": _rate_limit_rule("WEBHOOK_RECEIVE_IP", 120, 60, 60, 600),
    # Chunked uploads started per user.
    "upload_init": _rate_limit_rule("UPLOAD_INIT", 120, 3600, 600, 3600),
    # Engine connects started per person: each ChatGPT start spawns a host
    # process; the Claude form restarts its flow after a refused paste.
    "oauth_start_openai": _rate_limit_rule("OAUTH_START_OPENAI", 10, 900, 900, 3600),
    "oauth_start_claude": _rate_limit_rule("OAUTH_START_CLAUDE", 20, 900, 900, 3600),
}
