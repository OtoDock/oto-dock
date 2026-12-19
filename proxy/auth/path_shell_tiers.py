"""What a Bash command is before its arguments are read: the command names of each
permission tier, the order a pipeline's highest tier is taken by, the raise of an
allow to the tier that asks, and the commands that are destructive whatever their tier.
The combined name-to-tier lookup is built from these sets in ``auth.path_shell``."""

import dataclasses

from auth.path_policy import PathDecision

# ---------------------------------------------------------------------------
# Bash tool — tiered command security
# ---------------------------------------------------------------------------

# Tier "read": safe, read-only / inspection commands.
# Auto-approved in "default" mode (like Read/Glob/Grep). All roles.
_BASH_TIER_READ: set[str] = {
    "ls", "find", "cat", "head", "tail", "grep", "egrep", "fgrep",
    "wc", "diff", "stat", "file", "tree", "du", "df",
    "echo", "printf", "date", "pwd", "which", "whoami", "hostname", "id",
    "sort", "uniq", "cut", "tr", "awk", "sed", "jq", "column",
    "less", "more",
    "basename", "dirname", "realpath", "readlink",
    "md5sum", "sha256sum", "sha1sum",
    "test", "true", "false", "sleep", "seq", "expr", "bc",
    "cd",
    "rg", "nl", "tac",
    # `uv`/`uvx` (run arbitrary Python) and `xargs` (run an arbitrary command
    # per input line) are command RUNNERS, not readers — in the extended
    # tier so they prompt in default mode instead of auto-approving code
    # execution. Same bypass class as the deliberately-excluded `env`.
    # `printenv` is purpose-only (print env vars) — safe.
    # `env` is intentionally NOT in the allowlist: `env <cmd> <args>` runs
    # <cmd> with modified env, and our parser would classify the whole
    # invocation as `env` (read tier) — letting any admin-tier command
    # through. The `VAR=value <cmd>` form already covers legitimate
    # env-modified execution natively (parser skips KEY=value tokens).
    "printenv",
    # System / process / network INTROSPECTION (read-only, no file-path args of
    # concern) — expanded so the useful long tail auto-approves in default mode
    # instead of prompting. `env` is deliberately excluded (it's a wrapper that
    # runs another command — handled by the wrapper-unwrap, see _PREFIX_WRAPPERS).
    "ps", "pgrep", "pidof", "free", "vmstat", "uptime", "uname", "arch",
    "nproc", "getconf", "locale", "tty", "groups", "users", "who", "w",
    "lscpu", "lsblk", "lsusb", "lspci", "lsof", "getent", "cal", "type",
    "command", "ping", "ping6", "dig", "host", "nslookup",
    # File-content readers / transforms (their positional args ARE read paths —
    # also in path_shell_paths._READ_PATH_COMMANDS so cross-user reads are gated).
    "base64", "base32", "xxd", "od", "hexdump", "strings",
    "cmp", "comm", "join", "paste", "fold", "fmt", "rev",
    # PDF inspection (poppler-utils, Tier 2 baseline).
    "pdftotext", "pdfinfo", "pdfimages", "pdftohtml",
}


# Tier "edit": file-modifying commands.
# Auto-approved in "acceptEdits" mode (like Write/Edit). All roles
# (paths still restricted by bwrap to the role's writable scope).
# `git`/`gh` are edit-tier: `git push` and `gh pr create` mutate remote
# state. Per-subcommand granularity (read/edit/admin inside git/gh)
# would need a deeper parser — out of scope for v1.
_BASH_TIER_EDIT: set[str] = {
    "rm", "cp", "mv", "mkdir", "rmdir", "touch",
    "tee", "tar", "zip", "unzip", "gzip", "gunzip",
    "bzip2", "bunzip2", "xz",
    "chmod", "ln", "patch", "rsync", "install",
    "git", "gh",
    # Document processing (poppler-utils + sqlite3, Tier 2 baseline).
    # Office / PDF / image editing go through file-tools-mcp.
    "pdfseparate", "pdfunite",              # poppler-utils write variants
    "sqlite3",                              # CLI is read-or-write depending on args
}


# Tier "extended": scripting + network fetch + builds + package install.
# Scoped by the bwrap sandbox to the agent's allowed paths. Available to
# ALL roles — the platform deliberately installs the dev toolchain
# (Python, Node, build tools, network utilities) so agents can do real
# development inside their sandbox. The bwrap kernel namespace is the
# security boundary: an agent running ``python3 evil.py`` can only
# touch the dirs its role mounts, can only network out (no SSRF), and
# cannot escape the sandbox. The bash allowlist gates command TYPES —
# role gates filesystem ACCESS via bwrap, not command runners.
_BASH_TIER_EXTENDED: set[str] = {
    # Network fetch. WebFetch has its own URL-level SSRF gate; raw
    # curl/wget are covered by the sandbox network namespace instead
    # (pasta --block-private blackholes cloud-metadata + private/LAN
    # ranges, so they can only reach public internet destinations).
    "curl", "wget",
    # Script runtimes — bounded by bwrap filesystem scope
    "python3", "python", "node", "deno",
    # Command runners (NOT read-tier): `uv run` / `uvx` execute arbitrary
    # Python; `xargs <cmd>` runs an arbitrary command. A read-tier
    # classification would auto-approve that code execution.
    "uv", "uvx", "xargs",
    # Package installers — write to scope-allowed dirs (./venv, ./node_modules)
    "pip", "pip3", "npm", "npx", "yarn", "pnpm",
    # pnpm 12's short names: `pn` is pnpm, `pnx` its download-and-run (npx's).
    "pn", "pnx",
    # Build tooling
    "make", "cmake", "go", "cargo", "gcc", "g++",
}


# Tier "admin": host-touching ops — containers, host services, remote SSH,
# system package installation. In a compute machine's sandbox a platform admin's, and
# a manager's or editor's for ssh/scp/sftp/rsync to the hosts the agent's ssh-hosts
# instances name (``path_shell_hosts``); on a paired machine the editor tier's.
# rsync joins the tier when an operand is on another host.
_BASH_TIER_ADMIN: set[str] = {
    "docker", "docker-compose", "podman",
    "systemctl", "journalctl",
    "ssh", "scp", "sftp", "ssh-copy-id",
    "apt", "apt-get",
}


# Tier ordering for "max tier across segments"
# "ask" ties "extended": both prompt in default/acceptEdits and run in
# dontAsk/auto (Pass-2). The ordering only picks the pipeline's max for the
# prompt decision, so a read+ask pipeline → "ask" (prompts), extended+ask →
# stays extended (also prompts). Destructiveness is tracked separately
# (PathDecision.destructive), NOT as a tier level.
_TIER_ORDER: dict[str, int] = {"": 0, "read": 1, "edit": 2, "extended": 3, "ask": 3, "admin": 4}


# Destructive commands — prompt EVEN in acceptEdits (PathDecision.destructive,
# a separate boolean, NOT a tier). Catastrophic forms (``rm -rf /``,
# ``dd of=/dev/…``) are ALSO hard-denied by _DANGEROUS_PATTERNS.
_DESTRUCTIVE_COMMANDS: set[str] = {
    "rm", "rmdir", "shred", "truncate", "dd", "mkfs", "mke2fs", "mkswap", "wipefs",
    "blkdiscard", "fdisk", "sgdisk", "parted",
}


# ``mkfs.<type>`` (``mkfs.ext4``, ``mkfs.vfat``): the per-filesystem builders.
_DESTRUCTIVE_PREFIXES = ("mkfs.",)


def _is_destructive_command(cmd_name: str) -> bool:
    return cmd_name in _DESTRUCTIVE_COMMANDS or cmd_name.startswith(_DESTRUCTIVE_PREFIXES)


def _tier_at_least(decision: PathDecision, tier: str) -> PathDecision:
    """``decision`` with its tier raised to ``tier``, when it is an allow
    below it."""
    if (not decision.allowed
            or _TIER_ORDER.get(decision.permission_tier or "read", 0) >= _TIER_ORDER[tier]):
        return decision
    return dataclasses.replace(decision, permission_tier=tier)


def _asks_at_least(decision: PathDecision) -> PathDecision:
    """``decision`` with its tier raised to the one that asks, when it is an
    allow below it (a read, an edit)."""
    return _tier_at_least(decision, "ask")
