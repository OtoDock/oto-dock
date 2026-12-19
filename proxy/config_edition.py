"""What this install is and may reach: the license seed, the sign-up captcha, air-gapped mode, the
relay's address, the release check, a database newer than the code, and the storage quotas over
the local agents tree (the forced soft tier, the privileged helper, the default limits)."""

from config_env import _cfg, _cfg_bool
from config_paths import BASE_DIR

# Bootstrap license key for a managed self-hosted install. Seeded ONCE at
# startup into the encrypted credential store when none is on file
# (``auth/license.seed_license_key``); the ``license_check_worker`` then owns
# updates via the relay re-issue (adopt-on-check). NOT an override — a stale
# value never clobbers a worker-adopted key. A hosted install never reads it.
OTODOCK_LICENSE_KEY = _cfg("OTODOCK_LICENSE_KEY", "").strip()


# --- Cloudflare Turnstile (login bot-protection) ---
# When BOTH are set (OtoDock-managed / cloud installs) they take precedence over the
# DB platform-settings, and the admin sees only a read-only "managed" badge — these
# keys are OtoDock infra and are never exposed in any API response. Self-hosters leave
# these blank and set their own keys in Setup → Security (the secret is stored
# Fernet-encrypted in the DB). Resolution precedence: env (both keys) > DB > disabled.
# NOTE: do NOT put turnstile_* keys in OTODOCK_FORCED_SETTINGS — that mechanism *shows*
# the locked value to the admin; these dedicated vars exist precisely to hide the secret.
TURNSTILE_SITE_KEY = _cfg("OTODOCK_TURNSTILE_SITE_KEY", "").strip()


TURNSTILE_SECRET_KEY = _cfg("OTODOCK_TURNSTILE_SECRET_KEY", "").strip()


# Air-gapped mode: this install makes NO outbound calls to OtoDock at all — not
# to the hosted relay, not to the license server. Default false = "connected"
# (hosted relay offered + subscription license phone-home). Set true for isolated
# enterprise installs (they bring their own OAuth apps and use an `offline_term`
# license that validates purely by signature, never phoning home). This is a
# NO-OUTBOUND switch, NOT a license-mode switch: the KEY's signed `license_mode`
# decides licensing; this flag only governs outbound. `OTODOCK_CLOUD=true` forces
# it false (the control plane manages connectivity). The relay holds every OtoDock
# secret — no install does. See `services/billing/relay_client.relay_offered()`.
OTODOCK_AIR_GAPPED = _cfg_bool("OTODOCK_AIR_GAPPED", False)


# Relay base URL. Defaults to the live OtoDock relay so a connected install
# works out of the box (native push, hosted OAuth, license activation/liveness)
# with zero config. Outbound is still fully gated: OTODOCK_AIR_GAPPED=true makes
# this install reach OtoDock NOT AT ALL, and a signed `offline_term` license
# disables the relay regardless of any flag (see relay_offered()). Override for
# staging / a private relay. Kept server-side — never exposed to clients (only
# the derived booleans are).
OTODOCK_RELAY_BASE = _cfg("OTODOCK_RELAY_BASE", "https://api.otodock.io")


# The daily release check (services/infra/release_check.py): admins are told
# when a newer OtoDock release exists. Off under OTODOCK_AIR_GAPPED and on the
# cloud whatever this says; the URL is GitHub's releases/latest answer, and an
# operator-set one may point at a private mirror.
RELEASE_CHECK_ENABLED = _cfg_bool("OTODOCK_RELEASE_CHECK", True)


RELEASE_CHECK_DEFAULT_URL = "https://api.github.com/repos/OtoDock/oto-dock/releases/latest"


RELEASE_CHECK_URL = _cfg("OTODOCK_RELEASE_CHECK_URL", RELEASE_CHECK_DEFAULT_URL).strip()


# A database last migrated by a NEWER release refuses the boot
# (storage/schema.py::platform_version_preflight); this lets it through.
ALLOW_NEWER_DATABASE = _cfg_bool("OTODOCK_ALLOW_NEWER_DATABASE", False)


# --- Sandbox network isolation (local agents) ---
# ALWAYS ON (no toggle): every local sandboxed process (CLI / Codex sessions,
# Direct-LLM stdio MCPs) runs inside a pasta-managed network namespace — NAT'd
# outbound internet, but RFC1918 + the host's own subnet + cloud-metadata
# blackholed, with egress carved ONLY to the proxy hook port + the session's
# configured MCP / docker-MCP / local-LLM targets (registry-derived at spawn;
# see services/mcp/mcp_registry.resolve_sandbox_egress). There is no un-isolated
# mode — genuinely un-isolated execution is a paired computer. Requires `pasta`
# (passt) + `ip` (iproute2) + unprivileged user namespaces on the machine that
# runs the sessions: a compute machine checks them at its start and refuses
# to serve sessions without them (core/sandbox/sandbox_render.py::preflight).
# A paired computer is unaffected (no bwrap there: its own boundary is trusted).

# --- Storage quotas ---
# Per-agent disk limits over the LOCAL agent tree (AGENTS_DIR). Two buckets per
# agent (XFS project IDs): shared (workspace+knowledge+config) + per-user
# (users/{u}/). Remote satellites are NOT enforced — they inherit the boundary
# because a sync-back into a full local folder fails. Two tiers:
#   - Soft tier (always on once a limit is set): measures usage + fires the
#     90/95/100% WARNING notifications + powers the admin UI. Any filesystem, no
#     privilege. This is the baseline everywhere.
#   - Hard tier (XFS project quotas): over-limit writes fail with EDQUOT.
#     AUTO-enabled when the agents dir is on an XFS mount with project quota
#     active (mount option `prjquota`); otherwise the soft tier runs and a single
#     line is logged (never bricks boot). Put the data dir on a project-quota XFS
#     volume to get it — we never create an image or reconfigure a host fs. See
#     services/infra/storage_quota.py::quotas_preflight.
# Set OTODOCK_STORAGE_QUOTAS=off to force the soft tier even on a capable fs.
STORAGE_QUOTAS_FORCE_SOFT = _cfg("OTODOCK_STORAGE_QUOTAS", "auto").lower() in (
    "off", "false", "0", "no", "disabled",
)


# Absolute path to the privileged helper that drives `xfs_quota` (project assign
# / limit / report — it neither creates nor mounts anything). Called directly
# when the proxy runs as root (privileged Docker), else via `sudo -n` (bare-metal;
# allowlisted in /etc/sudoers.d/otodock-quota).
OTODOCK_QUOTA_HELPER = _cfg("OTODOCK_QUOTA_HELPER", str(BASE_DIR / "scripts" / "oto-quota"))


# Default per-bucket limits when the admin hasn't set the platform_settings keys
# (quota_shared_folder_mb / quota_user_folder_mb / *_inodes). MB; 0 = unlimited
# (accounting continues, no enforcement). Inode caps ship but default OFF.
QUOTA_SHARED_FOLDER_MB_DEFAULT = 51200   # 50 GB — workspace + knowledge + config


QUOTA_USER_FOLDER_MB_DEFAULT = 10240     # 10 GB — each users/{username}/


QUOTA_EXTERNAL_FOLDER_MB_DEFAULT = 1024  # 1 GB  — externals/ (every caller's tree of one agent)


QUOTA_SHARED_FOLDER_INODES_DEFAULT = 0   # 0 = unlimited (file-count cap default off)


QUOTA_USER_FOLDER_INODES_DEFAULT = 0
